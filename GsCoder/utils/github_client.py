"""GsCoder GitHub API 与零 argv 内存认证客户端（使用插件专属 Fine-Grained PAT，支持公开 PR 免令牌审阅）。"""

from __future__ import annotations

import re
import asyncio
from typing import Literal, Sequence, TypedDict
from pathlib import Path
from dataclasses import dataclass

import httpx

from gsuid_core.models import Event
from gsuid_core.ai_core.tool_risk import event_is_master

from .proc import run_git
from .resource import rmtree_force_sync, atomic_write_text_sync
from .worktree import stage_safe_repo_changes
from ..gscoder_config.config import get_str_cfg

_API_BASE = "https://api.github.com"
_HTTP_TIMEOUT = 30.0
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_INVALID_GIT_REF_CHARS_RE = re.compile(r"[\x00-\x1f\x7f ~^:?*\[\\]")

ReviewEvent = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]


class InlineReviewComment(TypedDict):
    path: str
    line: int
    body: str


@dataclass(frozen=True)
class RepoAccessSummary:
    ok: bool
    login: str
    scopes: list[str]
    full_name: str = ""
    private: bool = False
    default_branch: str = "main"
    can_pull: bool = False
    can_push: bool = False
    can_admin: bool = False
    error: str = ""


def clean_repo_slug(raw_repo: str) -> str:
    s = raw_repo.strip()
    if s.lower().endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def is_valid_repo_name(repo_slug: str) -> bool:
    return bool(_REPO_SLUG_RE.match(repo_slug.strip()))


def is_valid_git_branch_name(branch: str) -> bool:
    """严格遵循 git-check-ref-format 规则校验远端分支名。"""
    b = branch.strip()
    if not b or len(b) > 120:
        return False
    if b.startswith(("-", "/", ".")) or b.endswith(("/", ".", ".lock")):
        return False
    if ".." in b or "@{" in b or "//" in b or ":" in b or _INVALID_GIT_REF_CHARS_RE.search(b):
        return False
    return all(part and not part.startswith(".") and not part.endswith((".lock", ".")) for part in b.split("/"))


def _jstr(obj: dict[str, object], key: str, default: str = "") -> str:
    val = obj[key] if key in obj else None
    return val if isinstance(val, str) else default


def _jbool(obj: dict[str, object], key: str, default: bool = False) -> bool:
    val = obj[key] if key in obj else None
    return val if isinstance(val, bool) else default


def _jint(obj: dict[str, object], key: str, default: int = 0) -> int:
    val = obj[key] if key in obj else None
    return val if isinstance(val, int) and not isinstance(val, bool) else default


def _jdict(obj: dict[str, object], key: str) -> dict[str, object]:
    val = obj[key] if key in obj else None
    return val if isinstance(val, dict) else {}


def _get_github_pat() -> str:
    return get_str_cfg("github_pat").strip()


def _api_headers(token: str = "") -> dict[str, str]:
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gsuid-core-gscoder",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_scopes_header(resp: httpx.Response) -> list[str]:
    raw = resp.headers["X-OAuth-Scopes"] if "X-OAuth-Scopes" in resp.headers else ""
    return [s.strip() for s in raw.replace(",", " ").split() if s.strip()]


def _extract_gh_err(resp: httpx.Response) -> str:
    try:
        data: object = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        msg = _jstr(data, "message")
        errs = data["errors"] if ("errors" in data and isinstance(data["errors"], list)) else []
        details = [
            _jstr(item, "message") if isinstance(item, dict) else item
            for item in errs[:3]
            if (isinstance(item, dict) and _jstr(item, "message")) or isinstance(item, str)
        ]
        if msg and details:
            return f"{msg} ({'; '.join(details)})"
        if msg:
            return msg
    return f"HTTP {resp.status_code}"


async def run_authenticated_git(
    token: str,
    args: Sequence[str],
    cwd: Path,
    timeout: float = 120.0,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """兼容包装：转发至统一 proc.run_git（内存 GIT_CONFIG_COUNT 认证，零 argv 暴露）。"""
    return await run_git(args, cwd=cwd, timeout=timeout, extra_env=extra_env, auth_token=token)


async def _fetch_token_login(client: httpx.AsyncClient, token: str) -> tuple[str, list[str], str]:
    u_resp = await client.get(f"{_API_BASE}/user", headers=_api_headers(token))
    if u_resp.status_code != 200:
        return "", [], f"GitHub PAT 校验失败：{_extract_gh_err(u_resp)}"
    u_data: object = u_resp.json()
    login = _jstr(u_data, "login") if isinstance(u_data, dict) else ""
    return login, _parse_scopes_header(u_resp), ""


async def inspect_github_connection_and_repo(
    repo_full_name: str = "",
    *,
    ev: Event | None = None,
) -> RepoAccessSummary:
    """检查 GsCoder 配置的 `github_pat` 与目标 `owner/repo` 权限（非主人或无 PAT 时仅匿名查询公开仓）。"""
    token = _get_github_pat() if event_is_master(ev) else ""
    cleaned_repo = clean_repo_slug(repo_full_name)

    if not token and not cleaned_repo:
        return RepoAccessSummary(
            ok=False,
            login="",
            scopes=[],
            error=(
                "未配置 GsCoder 插件项 `github_pat`（推荐使用最小权限的 Fine-Grained PAT）。"
                "公开仓库的 PR 拉取可免令牌直接读取；推送分支/发 PR/提交 Review 需配置 `github_pat`。"
            ),
        )
    if cleaned_repo and not is_valid_repo_name(cleaned_repo):
        return RepoAccessSummary(
            ok=False,
            login="",
            scopes=[],
            error=f"非法的仓库标识 `{repo_full_name}`，请使用 `owner/repo` 格式。",
        )

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
            login = "(anonymous)"
            scopes: list[str] = []
            if token:
                login, scopes, u_err = await _fetch_token_login(client, token)
                if u_err:
                    return RepoAccessSummary(ok=False, login="", scopes=[], error=u_err)
                if not cleaned_repo:
                    return RepoAccessSummary(ok=True, login=login, scopes=scopes)

            r_resp = await client.get(f"{_API_BASE}/repos/{cleaned_repo}", headers=_api_headers(token))
            resp_scopes = _parse_scopes_header(r_resp) or scopes
            if r_resp.status_code == 404:
                hint = "（私有仓需配置具备该仓权限的 `github_pat`）" if not token else ""
                return RepoAccessSummary(
                    ok=False,
                    login=login,
                    scopes=resp_scopes,
                    full_name=cleaned_repo,
                    error=f"未找到仓库 `{cleaned_repo}` 或无访问权限{hint}。",
                )
            if r_resp.status_code != 200:
                return RepoAccessSummary(
                    ok=False,
                    login=login,
                    scopes=resp_scopes,
                    full_name=cleaned_repo,
                    error=f"查询仓库 `{cleaned_repo}` 失败：{_extract_gh_err(r_resp)}",
                )
            data: object = r_resp.json()
            if not isinstance(data, dict):
                return RepoAccessSummary(ok=False, login=login, scopes=resp_scopes, error="仓库响应非 JSON 对象")

            priv = _jbool(data, "private")
            perms = _jdict(data, "permissions")
            can_admin = _jbool(perms, "admin")
            can_push = bool(token) and (_jbool(perms, "push") or _jbool(perms, "maintain") or can_admin)
            can_pull = _jbool(perms, "pull", default=True) or can_push
            # Classic PAT 存在 X-OAuth-Scopes 时校验 scope；Fine-Grained PAT 无此头则尊重 permissions
            if resp_scopes:
                if not priv and "public_repo" not in resp_scopes and "repo" not in resp_scopes:
                    can_push = False
                if priv and "repo" not in resp_scopes:
                    can_push = False

            return RepoAccessSummary(
                ok=True,
                login=login,
                scopes=resp_scopes,
                full_name=_jstr(data, "full_name", cleaned_repo),
                private=priv,
                default_branch=_jstr(data, "default_branch", "main"),
                can_pull=can_pull,
                can_push=can_push,
                can_admin=can_admin,
            )
    except httpx.HTTPError as exc:
        return RepoAccessSummary(ok=False, login="", scopes=[], error=f"GitHub 网络请求异常：{exc}")


async def fetch_pr_context_and_checkout(
    repo_full_name: str,
    pr_number: int,
    artifact_root: Path,
    *,
    checkout_code: bool = False,
    ev: Event | None = None,
) -> tuple[bool, str]:
    """分页拉取 PR 补丁并隔离落盘至 `artifact_root/_pr_review/`（非主人或公开 PR 免 PAT 读取）。"""
    cleaned = clean_repo_slug(repo_full_name)
    if not is_valid_repo_name(cleaned) or pr_number <= 0:
        return False, "参数无效：请提供合法 `owner/repo` 与正整数 `pr_number`。"

    token = _get_github_pat() if event_is_master(ev) else ""
    all_files: list[dict[str, object]] = []
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
            pr_resp = await client.get(f"{_API_BASE}/repos/{cleaned}/pulls/{pr_number}", headers=_api_headers(token))
            if pr_resp.status_code != 200:
                return False, f"获取 PR #{pr_number} 失败：{_extract_gh_err(pr_resp)}"
            pr_data: object = pr_resp.json()
            if not isinstance(pr_data, dict):
                return False, "PR 响应格式异常"

            for page in range(1, 6):
                files_resp = await client.get(
                    f"{_API_BASE}/repos/{cleaned}/pulls/{pr_number}/files",
                    params={"per_page": 100, "page": page},
                    headers=_api_headers(token),
                )
                if files_resp.status_code != 200:
                    return False, f"获取 PR #{pr_number} 变更文件列表失败：{_extract_gh_err(files_resp)}"
                page_data: object = files_resp.json()
                if not isinstance(page_data, list):
                    break
                all_files.extend(item for item in page_data if isinstance(item, dict))
                if len(page_data) < 100:
                    break
    except httpx.HTTPError as exc:
        return False, f"GitHub API 请求失败：{exc}"

    title = _jstr(pr_data, "title")
    state = _jstr(pr_data, "state")
    body = _jstr(pr_data, "body")
    author = _jstr(_jdict(pr_data, "user"), "login", "unknown")
    head_obj = _jdict(pr_data, "head")
    base_obj = _jdict(pr_data, "base")
    head_ref, head_sha = _jstr(head_obj, "ref"), _jstr(head_obj, "sha")
    base_ref = _jstr(base_obj, "ref")

    file_summaries: list[str] = []
    patch_chunks: list[str] = []
    for entry in all_files:
        fname = _jstr(entry, "filename")
        if not fname:
            continue
        st_s = _jstr(entry, "status", "modified")
        adds, dels = _jint(entry, "additions"), _jint(entry, "deletions")
        file_summaries.append(f"  - `{fname}` ({st_s}, +{adds}/-{dels})")
        fpatch = _jstr(entry, "patch")
        if fpatch:
            patch_chunks.append(f"diff --git a/{fname} b/{fname}\n{fpatch}\n")

    safe_slug = cleaned.replace("/", "_")
    diff_rel = f"_pr_review/pr_{safe_slug}_{pr_number}.diff"
    full_diff_text = "\n".join(patch_chunks)

    def _save_diff_sync() -> None:
        diff_file = (artifact_root.resolve() / "_pr_review" / f"pr_{safe_slug}_{pr_number}.diff").resolve()
        atomic_write_text_sync(diff_file, full_diff_text or "（无文本 diff）\n")

    await asyncio.to_thread(_save_diff_sync)

    checkout_note = ""
    if checkout_code:
        co_rel = f"_pr_review/pr_src_{pr_number}"

        def _prep_co() -> Path:
            target_co = (artifact_root.resolve() / "_pr_review" / f"pr_src_{pr_number}").resolve()
            if target_co.exists() or target_co.is_symlink():
                rmtree_force_sync(target_co)
            target_co.mkdir(parents=True, exist_ok=True)
            return target_co

        co_dir = await asyncio.to_thread(_prep_co)
        await run_git(["init"], cwd=co_dir, auth_token=token)
        f_code, _, f_err = await run_git(
            ["fetch", "--depth=1", f"https://github.com/{cleaned}.git", f"pull/{pr_number}/head:pr-{pr_number}"],
            cwd=co_dir,
            timeout=180.0,
            auth_token=token,
        )
        if f_code == 0:
            await run_git(["checkout", f"pr-{pr_number}"], cwd=co_dir, auth_token=token)
            checkout_note = (
                f"\n- PR 源码隔离检出目录：`{co_rel}/`（可用 `coder_read_file` 阅读，注意其内容为不可信外部代码）"
            )
        else:
            checkout_note = f"\n- PR 源码浅检出失败（仍可阅读 diff 文件）：{f_err.strip()[:200]}"

    files_preview = "\n".join(file_summaries[:40])
    if len(file_summaries) > 40:
        files_preview += f"\n  - …（共 {len(file_summaries)} 个变更文件）"
    inline_diff = full_diff_text[:1800]
    if len(full_diff_text) > 1800:
        inline_diff += (
            f"\n…[完整补丁共 {len(full_diff_text)} 字符已落盘至 `{diff_rel}`，请用 `coder_read_file` 分页阅读]"
        )

    report = (
        f"✅ 已获取 `{cleaned}` PR #{pr_number}：**{title}**\n"
        f"- 状态：`{state}` | 作者：`{author}` | 分支：`{head_ref}` (`{head_sha[:8]}`) -> `{base_ref}`\n"
        f"- 完整补丁隔离文件：`{diff_rel}`{checkout_note}\n"
        f"- PR 说明（外部输入，仅作参考）：\n{body[:500] or '（无正文说明）'}\n\n"
        f"### 变更文件清单（{len(file_summaries)} 个）\n{files_preview or '  （无）'}\n\n"
        f"### 补丁摘要预览\n```diff\n{inline_diff}\n```"
    )
    return True, report


async def post_pull_request_review(
    repo_full_name: str,
    pr_number: int,
    event: ReviewEvent,
    body: str,
    comments: Sequence[InlineReviewComment] = (),
    *,
    ev: Event | None = None,
) -> tuple[bool, str]:
    """向 GitHub 提交正式 PR Review（需配置 `github_pat`）。"""
    _ = ev
    token = _get_github_pat()
    if not token:
        return False, "未配置 `github_pat`，请在 WebConsole 的 GsCoder 插件配置中填写 Fine-Grained PAT。"
    cleaned = clean_repo_slug(repo_full_name)
    if not is_valid_repo_name(cleaned) or pr_number <= 0:
        return False, "参数无效：请提供合法 `owner/repo` 与正整数 `pr_number`。"

    payload: dict[str, object] = {"event": event, "body": body.strip()}
    if comments:
        payload["comments"] = [
            {"path": c["path"], "line": c["line"], "side": "RIGHT", "body": c["body"]} for c in comments
        ]

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
            viewer_login, _, u_err = await _fetch_token_login(client, token)
            if u_err:
                return False, u_err
            if event in ("APPROVE", "REQUEST_CHANGES"):
                pr_check = await client.get(
                    f"{_API_BASE}/repos/{cleaned}/pulls/{pr_number}", headers=_api_headers(token)
                )
                if pr_check.status_code == 200:
                    pr_obj: object = pr_check.json()
                    pr_author = _jstr(_jdict(pr_obj, "user"), "login") if isinstance(pr_obj, dict) else ""
                    if pr_author and pr_author.lower() == viewer_login.lower():
                        return (
                            False,
                            f"GitHub 不允许对本人（`{viewer_login}`）创建的 PR 提交 `{event}`，"
                            '请改传 `event="COMMENT"`。',
                        )
            resp = await client.post(
                f"{_API_BASE}/repos/{cleaned}/pulls/{pr_number}/reviews",
                headers=_api_headers(token),
                json=payload,
            )
    except httpx.HTTPError as exc:
        return False, f"提交 PR Review 网络异常：{exc}"

    if resp.status_code not in (200, 201):
        return False, f"提交 PR Review 失败：{_extract_gh_err(resp)}"
    r_data: object = resp.json()
    html_url = (
        _jstr(r_data, "html_url") if isinstance(r_data, dict) else ""
    ) or f"https://github.com/{cleaned}/pull/{pr_number}"
    return True, f"已以 `{viewer_login}` 身份向 `{cleaned}#{pr_number}` 提交 `{event}` 审查：{html_url}"


async def _repo_touches_github_workflows(token: str, local_repo_dir: Path) -> bool:
    code_unp, out_unp, _ = await run_git(
        ["log", "--name-only", "--pretty=format:", "HEAD", "--not", "--remotes"],
        cwd=local_repo_dir,
        auth_token=token,
    )
    lines = out_unp.splitlines() if (code_unp == 0 and out_unp.strip()) else []
    if not lines:
        code_all, out_all, _ = await run_git(
            ["log", "-n", "30", "--name-only", "--pretty=format:", "HEAD"],
            cwd=local_repo_dir,
            auth_token=token,
        )
        if code_all == 0:
            lines = out_all.splitlines()
    return any(ln.strip().replace("\\", "/").startswith(".github/workflows/") for ln in lines if ln.strip())


async def push_git_branch_and_create_pr(
    *,
    local_repo_dir: Path,
    repo_full_name: str,
    branch_name: str,
    commit_message: str = "",
    create_pr: bool = True,
    base_branch: str = "",
    pr_title: str = "",
    pr_body: str = "",
    allow_default_branch: bool = False,
    ev: Event | None = None,
) -> tuple[bool, str]:
    """安全暂存并推送本地 Git 提交至白名单 GitHub 仓库分支，可选发起 Pull Request。"""
    token = _get_github_pat()
    if not token:
        return False, "未配置 `github_pat`，请在 WebConsole 的 GsCoder 插件配置中填写 Fine-Grained PAT。"
    access = await inspect_github_connection_and_repo(repo_full_name, ev=ev)
    if not access.ok:
        return False, access.error
    if not access.can_push:
        return False, f"当前 PAT 账号 `{access.login}` 对 `{access.full_name}` 无 push 权限。"

    clean_branch = branch_name.strip()
    if not is_valid_git_branch_name(clean_branch):
        return False, f"目标远端分支名不合法：`{branch_name}`"
    if clean_branch == access.default_branch and not allow_default_branch:
        return (
            False,
            f"安全拦截：目标分支 `{clean_branch}` 是 `{access.full_name}` 的默认主分支，请改推特性分支并发起 PR。",
        )
    if not await asyncio.to_thread(lambda: (local_repo_dir / ".git").exists()):
        return False, f"目录 `{local_repo_dir}` 不是有效的 Git 仓库。"

    st_ok, staged_files, st_err = await stage_safe_repo_changes(local_repo_dir)
    if not st_ok:
        return False, st_err
    if staged_files:
        if not commit_message.strip():
            return False, "工作区尚有未提交修改，请提供非空的 `commit_message` 后再推送。"
        c_code, _, c_err = await run_git(
            ["commit", "-m", commit_message.strip()],
            cwd=local_repo_dir,
            extra_env={
                "GIT_AUTHOR_NAME": access.login,
                "GIT_COMMITTER_NAME": access.login,
                "GIT_AUTHOR_EMAIL": f"{access.login}@users.noreply.github.com",
                "GIT_COMMITTER_EMAIL": f"{access.login}@users.noreply.github.com",
            },
            auth_token=token,
        )
        if c_code != 0:
            return False, f"git commit 失败：{c_err.strip()}"

    if (
        access.scopes
        and "workflow" not in access.scopes
        and await _repo_touches_github_workflows(token, local_repo_dir)
    ):
        return False, "待推送提交包含 `.github/workflows/` 改动，但当前 Classic PAT 缺少 `workflow` scope。"

    p_code, p_out, p_err = await run_git(
        ["push", f"https://github.com/{access.full_name}.git", f"HEAD:refs/heads/{clean_branch}"],
        cwd=local_repo_dir,
        timeout=180.0,
        auth_token=token,
    )
    if p_code != 0:
        return False, f"git push 失败（exit={p_code}）：{p_err.strip() or p_out.strip()}"

    push_summary = f"已以 `{access.login}` 身份推送至 `https://github.com/{access.full_name}/tree/{clean_branch}`。"
    if not create_pr or clean_branch == access.default_branch:
        return True, push_summary

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
            pr_resp = await client.post(
                f"{_API_BASE}/repos/{access.full_name}/pulls",
                headers=_api_headers(token),
                json={
                    "title": pr_title.strip() or commit_message.strip() or f"chore: updates from {clean_branch}",
                    "head": clean_branch,
                    "base": base_branch.strip() or access.default_branch,
                    "body": pr_body.strip(),
                },
            )
    except httpx.HTTPError as exc:
        return True, f"{push_summary}\n⚠️ 分支已推送成功，但创建 PR 请求异常：{exc}"
    if pr_resp.status_code not in (200, 201):
        return True, f"{push_summary}\n⚠️ 分支已推送成功，但创建 PR 返回：{_extract_gh_err(pr_resp)}"
    pr_json: object = pr_resp.json()
    pr_url = (
        _jstr(pr_json, "html_url") if isinstance(pr_json, dict) else ""
    ) or f"https://github.com/{access.full_name}/pulls"
    return True, f"{push_summary}\n🎉 已发起 Pull Request：{pr_url}"
