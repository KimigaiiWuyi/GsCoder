"""GsCoder GitHub 协同工具集：PAT 权限探测、隔离检出审阅、白名单门禁与强制审批写操作。"""

from __future__ import annotations

import json
import asyncio
import hashlib

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master, check_high_risk_operator
from gsuid_core.ai_core.planning.workspace import _is_inside

from .common import (
    is_reviewer_context,
    visible_to_coder_nodes,
    ensure_session_workspace,
    visible_to_master_coder_nodes,
)
from ..utils.ledger import get_or_create_ledger
from .deliver_tools import _maybe_cleanup_worktree, _check_verification_gate
from ..utils.worktree import compute_git_repo_fingerprint
from ..utils.permissions import (
    AccessDecision,
    gate_or_run_once,
    get_ceiling_root,
    get_artifacts_root,
    resolve_coder_path,
    check_coder_operator,
    evaluate_read_access,
    evaluate_write_access,
    record_coder_violation,
)
from ..utils.github_client import (
    ReviewEvent,
    InlineReviewComment,
    clean_repo_slug,
    is_valid_git_branch_name,
    post_pull_request_review,
    fetch_pr_context_and_checkout,
    push_git_branch_and_create_pr,
    inspect_github_connection_and_repo,
)
from ..gscoder_config.config import is_github_repo_write_allowed
from ..utils.history_archive import (
    sync_ledger_checkpoint,
    capture_and_archive_diff,
    capture_and_archive_session_trace,
)


def _parse_inline_comments(raw_json: str) -> tuple[list[InlineReviewComment], str]:
    if not raw_json.strip():
        return [], ""
    try:
        parsed: object = json.loads(raw_json)
    except ValueError as exc:
        return [], f"`comments_json` 不是合法 JSON：{exc}"
    if not isinstance(parsed, list):
        return [], '`comments_json` 必须为数组 `[{"path": "a.py", "line": 10, "body": "..."}]`'
    out: list[InlineReviewComment] = []
    for idx, item in enumerate(parsed, start=1):
        if not isinstance(item, dict) or "path" not in item or "line" not in item or "body" not in item:
            return [], f"`comments_json` 第 {idx} 项缺少 `path`、`line` 或 `body`"
        p_val, l_val, b_val = item["path"], item["line"], item["body"]
        if not isinstance(p_val, str) or not isinstance(b_val, str):
            return [], f"`comments_json` 第 {idx} 项 `path` 与 `body` 必须为字符串"
        if not isinstance(l_val, int) or isinstance(l_val, bool) or l_val <= 0:
            return [], f"`comments_json` 第 {idx} 项 `line` 必须为正整数"
        out.append(InlineReviewComment(path=p_val, line=l_val, body=b_val))
    return out, ""


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_github_status(ctx: RunContext[ToolContext], repo: str = "") -> str:
    """查看 GsCoder 配置的 `github_pat` 状态及对指定 `owner/repo` 的读写与白名单状态。

    Args:
        ctx: 工具执行上下文
        repo: 可选目标 GitHub 仓库（格式 `owner/repo`），留空则仅检查 `github_pat` 认证状态
    """
    info = await inspect_github_connection_and_repo(repo, ev=ctx.deps.ev)
    if not info.ok:
        return f"⚠️ {info.error}"
    scopes_str = ", ".join(info.scopes) if info.scopes else "（Fine-Grained PAT 或未返回 scopes 头）"
    if not info.full_name:
        return f"✅ `github_pat` 认证有效，身份：`{info.login}`\n- Scopes：`{scopes_str}`"
    vis_label = "私有 (private)" if info.private else "公开 (public)"
    wl_ok, _ = is_github_repo_write_allowed(info.full_name)
    return (
        f"✅ GitHub 身份 `{info.login}` 对 `{info.full_name}` 的权限状态：\n"
        f"- 仓库类型：{vis_label} | 默认分支：`{info.default_branch}`\n"
        f"- Scopes：`{scopes_str}`\n"
        f"- 可拉取/审阅 (pull)：`{info.can_pull}` | 远端可推送 (push)：`{info.can_push}`\n"
        f"- 本地写白名单 (`github_write_enabled` + `allowed_github_repos`)：`{wl_ok}`"
    )


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    timeout=240.0,
    code_callable=True,
)
async def coder_github_fetch_pr(
    ctx: RunContext[ToolContext],
    repo: str,
    pr_number: int,
    checkout_code: bool = False,
) -> str:
    """拉取指定 PR 的变更文件与补丁至隔离目录 `_pr_review/`（公开 PR 免 PAT，私有仓使用 `github_pat`）。

    Args:
        ctx: 工具执行上下文
        repo: 目标仓库，格式 `owner/repo`
        pr_number: Pull Request 编号（正整数）
        checkout_code: 是否同时将 PR 浅检出至 `_pr_review/pr_src_<N>/`，默认 False
    """
    state = get_or_create_ledger(ev=ctx.deps.ev)
    cleaned = clean_repo_slug(repo)
    state.target_name = f"{cleaned}#{pr_number}"
    art_root, _ = await ensure_session_workspace(state)
    all_arts = await asyncio.to_thread(get_artifacts_root)
    pr_parent = art_root.parent if (art_root.parent != all_arts and _is_inside(art_root.parent, all_arts)) else art_root
    ok, msg = await fetch_pr_context_and_checkout(
        cleaned, pr_number, pr_parent, checkout_code=checkout_code, ev=ctx.deps.ev
    )
    if ok:
        await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            status="running",
            log_event="decision",
            log_message=f"拉取 GitHub PR `{state.target_name}` (checkout={checkout_code})",
        )
    return msg if ok else f"❌ {msg}"


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_github_review_pr(
    ctx: RunContext[ToolContext],
    repo: str,
    pr_number: int,
    event: str = "COMMENT",
    body: str = "",
    comments_json: str = "",
) -> str:
    """向白名单内的 GitHub PR 提交正式 Code Review（任何模式下永远强制主人单次审批）。

    Args:
        ctx: 工具执行上下文
        repo: 目标仓库，格式 `owner/repo`（须在 `allowed_github_repos` 白名单内）
        pr_number: Pull Request 编号（正整数）
        event: 审查结论，可选 "COMMENT" / "APPROVE" / "REQUEST_CHANGES"
        body: 总体审查总结正文（Markdown）
        comments_json: 可选行级评论 JSON 数组，元素为 {"path": "文件路径", "line": 行号, "body": "评论"}
    """
    if not event_is_master(ctx.deps.ev):
        return "🚫 权限拒绝：仅 Bot 主人可提交远端 GitHub PR Review。"
    cleaned = clean_repo_slug(repo)
    wl_ok, wl_err = is_github_repo_write_allowed(cleaned)
    if not wl_ok:
        return wl_err

    norm_ev = event.strip().upper() or "COMMENT"
    if norm_ev not in ("COMMENT", "APPROVE", "REQUEST_CHANGES"):
        return f'错误：不支持的审查类型 `{event}`，可选 "COMMENT" / "APPROVE" / "REQUEST_CHANGES"。'
    typed_ev: ReviewEvent = (
        "APPROVE" if norm_ev == "APPROVE" else ("REQUEST_CHANGES" if norm_ev == "REQUEST_CHANGES" else "COMMENT")
    )

    inline_comments, c_err = _parse_inline_comments(comments_json)
    if c_err:
        return f"错误：{c_err}"
    if not body.strip() and not inline_comments:
        return "错误：`body` 与 `comments_json` 不能同时为空。"

    state = get_or_create_ledger()
    state.target_name = f"{cleaned}#{pr_number}"

    async def _do_review() -> str:
        ok, msg = await post_pull_request_review(cleaned, pr_number, typed_ev, body, inline_comments, ev=ctx.deps.ev)
        if ok:
            state.delivery_kind = "github_review"
            state.delivery_ref = f"{cleaned}#{pr_number}:{typed_ev}"
            await sync_ledger_checkpoint(
                state, ev=ctx.deps.ev, log_event="decision", log_message=f"提交 GitHub PR 审查 `{state.delivery_ref}`"
            )
            await capture_and_archive_session_trace(state, result_text=msg)
        return f"✅ {msg}" if ok else f"❌ {msg}"

    sig = hashlib.sha256(f"{cleaned}#{pr_number}:{typed_ev}:{body}:{comments_json}".encode("utf-8")).hexdigest()[:10]
    body_preview = " ".join(body.split())[:80]
    return await gate_or_run_once(
        ctx.deps.ev,
        tool_name="coder_github_review_pr",
        target_desc=f"gh_review:{cleaned}#{pr_number}:{sig}",
        title=f"申请单次向 GitHub {cleaned}#{pr_number} 提交 {typed_ev} 审查",
        effect=(
            f"向 `{cleaned}` PR #{pr_number} 发表 `{typed_ev}` 审查"
            f"（{len(inline_comments)} 条行级评论，摘要：`{body_preview}`）"
        ),
        run_once=_do_review,
    )


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_coder_nodes,
    hide_from_main=True,
    timeout=240.0,
    code_callable=False,
)
async def coder_github_push(
    ctx: RunContext[ToolContext],
    repo: str,
    branch: str,
    commit_message: str = "",
    repo_dir: str = ".",
    create_pr: bool = True,
    base_branch: str = "",
    pr_title: str = "",
    pr_body: str = "",
    allow_default_branch: bool = False,
) -> str:
    """将已验证代码推送到白名单内的 GitHub 仓库分支并可选创建 PR（强制审批 + TOCTOU 复核）。

    Args:
        ctx: 工具执行上下文
        repo: 目标 GitHub 仓库，格式 `owner/repo`（须在 `allowed_github_repos` 白名单内）
        branch: 要推送到的远端分支名（如 `gscoder/feat-topic`）
        commit_message: 若工作区有未提交改动，自动提交时使用的 commit message
        repo_dir: 本地 Git 仓库相对路径（默认 "."，支持 `@host/...`）
        create_pr: 推送成功后是否自动发起 Pull Request，默认 True
        base_branch: 创建 PR 时的目标基准分支，留空默认使用远端默认分支
        pr_title: 创建 PR 时的标题，留空默认使用 commit_message
        pr_body: 创建 PR 时的正文说明（Markdown）
        allow_default_branch: 是否显式允许直接推送到默认主分支，默认 False
    """
    if not event_is_master(ctx.deps.ev):
        return "🚫 权限拒绝：仅 Bot 主人可向远端 GitHub 推送分支或发起 PR。"
    if is_reviewer_context():
        return "错误：代码审查代理为只读模式，禁止调用 `coder_github_push`。"

    cleaned_repo = clean_repo_slug(repo)
    wl_ok, wl_err = is_github_repo_write_allowed(cleaned_repo)
    if not wl_ok:
        return wl_err

    clean_branch = branch.strip()
    if not is_valid_git_branch_name(clean_branch):
        return f"错误：目标远端分支名不合法：`{branch}`。"

    state = get_or_create_ledger()
    state.target_name = cleaned_repo
    gate_err = _check_verification_gate(state, "")
    if gate_err:
        return gate_err

    _, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    local_dir = resolve_coder_path(repo_dir, ws_root, for_write=False, ceiling=ceiling)
    read_verdict = evaluate_read_access(local_dir, ws_root, raw_path=repo_dir, ceiling=ceiling)
    if read_verdict.decision == AccessDecision.DENY:
        await record_coder_violation(read_verdict.reason)
        return read_verdict.reason
    if not await asyncio.to_thread(lambda: (local_dir / ".git").exists()):
        return f"错误：目录 `{repo_dir}` 不是有效的 Git 仓库。"

    frozen_head, changed_files, frozen_repo_sig = await compute_git_repo_fingerprint(local_dir)
    if changed_files:
        write_verdict = evaluate_write_access(local_dir, ws_root, raw_path=repo_dir, ceiling=ceiling)
        if write_verdict.decision == AccessDecision.DENY:
            await record_coder_violation(write_verdict.reason)
            return write_verdict.reason
        if not commit_message.strip():
            return "错误：本地仓库存在未提交改动，请提供非空的 `commit_message` 后再推送。"

    async def _do_push() -> str:
        cur_head, _, cur_repo_sig = await compute_git_repo_fingerprint(local_dir)
        if cur_head != frozen_head or cur_repo_sig != frozen_repo_sig:
            return (
                "⛔ 安全中止（TOCTOU 防掉包拦截）：本地仓库代码在等待审批期间发生变化"
                f"（期望 `{frozen_repo_sig}`，当前 `{cur_repo_sig}`），已拒绝推送！"
            )
        await capture_and_archive_diff(state, local_dir)
        ok, msg = await push_git_branch_and_create_pr(
            local_repo_dir=local_dir,
            repo_full_name=cleaned_repo,
            branch_name=clean_branch,
            commit_message=commit_message,
            create_pr=create_pr,
            base_branch=base_branch,
            pr_title=pr_title,
            pr_body=pr_body,
            allow_default_branch=allow_default_branch,
            ev=ctx.deps.ev,
        )
        if not ok:
            return f"❌ {msg}"
        state.delivery_kind = "github_push"
        state.delivery_ref = f"{cleaned_repo}:{clean_branch}"
        rec_row = await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            log_event="decision",
            log_message=f"推送 GitHub 分支 `{state.delivery_ref}` (create_pr={create_pr})",
        )
        await capture_and_archive_session_trace(state, result_text=msg)
        cleanup_note = await _maybe_cleanup_worktree(state)
        return f"✅ {msg}（归档号：`{rec_row.record_uid}`）{cleanup_note}"

    sig = hashlib.sha256(
        f"{cleaned_repo}:{clean_branch}:{frozen_head}:{frozen_repo_sig}:{int(create_pr)}:{int(allow_default_branch)}".encode(
            "utf-8"
        )
    ).hexdigest()[:10]
    eff_title = (pr_title.strip() or commit_message.strip() or clean_branch)[:80]
    pr_hint = f" 并向 `{base_branch or '默认分支'}` 创建 PR（标题：`{eff_title}`）" if create_pr else ""
    return await gate_or_run_once(
        ctx.deps.ev,
        tool_name="coder_github_push",
        target_desc=f"gh_push:{cleaned_repo}:{clean_branch}:{sig}",
        title=f"申请单次推送分支 {clean_branch} 至 GitHub {cleaned_repo}",
        effect=(
            f"推送 HEAD `{frozen_head[:8]}`（指纹 `{frozen_repo_sig}`，"
            f"未提交 {len(changed_files)} 文件：{changed_files[:8]}）"
            f"至 `https://github.com/{cleaned_repo}` 分支 `{clean_branch}`{pr_hint}"
        ),
        run_once=_do_push,
    )
