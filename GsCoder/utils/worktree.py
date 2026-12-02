"""Git Worktree 隔离工作区创建、只读审阅、安全暂存过滤、状态指纹与分支合并。"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
from pathlib import Path
from collections.abc import Sequence

from gsuid_core.ai_core.planning.workspace import _is_inside

from .proc import run_git as run_git, git_safety_config_args as git_safety_config_args
from .resource import rmtree_force_sync
from .permissions import get_ceiling_root, get_artifacts_root, check_secret_or_git_guard

_POLLUTION_PATH_PREFIXES: tuple[str, ...] = (".coder_logs/", "_pr_review/", "pr_src_")


def _ensure_empty_parent(dest_dir: Path) -> None:
    if dest_dir.exists() or dest_dir.is_symlink():
        rmtree_force_sync(dest_dir)
    dest_dir.parent.mkdir(parents=True, exist_ok=True)


def _is_polluted_git_rel_path(rel_posix: str) -> bool:
    norm = rel_posix.strip().replace("\\", "/").lstrip("/")
    if not norm:
        return True
    if any(norm == p.rstrip("/") or norm.startswith(p) for p in _POLLUTION_PATH_PREFIXES):
        return True
    fname = Path(norm).name
    return fname.startswith("pr_") and fname.endswith(".diff")


def _parse_safe_porcelain_entries(porcelain: str, repo_dir: Path, ceiling: Path) -> list[tuple[str, str]]:
    """解析 git status --porcelain 输出，返回过滤污染与敏感路径后的 [(xy_code, norm_rel)]。"""
    entries: list[tuple[str, str]] = []
    art_scope = repo_dir.resolve() if _is_inside(repo_dir, get_artifacts_root(ceiling)) else None
    for raw_ln in sorted(porcelain.splitlines()):
        if len(raw_ln) < 4:
            continue
        rel = raw_ln[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if len(rel) >= 2 and rel[0] == '"' and rel[-1] == '"':
            rel = rel[1:-1]
        norm_rel = rel.replace("\\", "/")
        if _is_polluted_git_rel_path(norm_rel):
            continue
        if check_secret_or_git_guard((repo_dir / norm_rel).resolve(), ceiling, for_write=True, artifact_root=art_scope):
            continue
        entries.append((raw_ln[:2], norm_rel))
    return entries


async def stage_safe_repo_changes(repo_dir: Path) -> tuple[bool, list[str], str]:
    """安全暂存工作树变更：排除日志、PR 缓存与敏感文件，绝不执行 git add -A。"""
    s_code, s_out, s_err = await run_git(["status", "--porcelain", "-uall"], cwd=repo_dir)
    if s_code != 0:
        return False, [], f"git status 检查失败：{s_err.strip()}"
    safe_rels = [rel for _, rel in _parse_safe_porcelain_entries(s_out, repo_dir, get_ceiling_root())]
    for start in range(0, len(safe_rels), 80):
        a_code, _, a_err = await run_git(["add", "--", *safe_rels[start : start + 80]], cwd=repo_dir)
        if a_code != 0:
            return False, [], f"git add 失败：{a_err.strip()}"
    return True, safe_rels, ""


async def compute_git_repo_fingerprint(repo_dir: Path) -> tuple[str, list[str], str]:
    """计算仓库 HEAD SHA + 未提交文件内容的防篡改指纹，用于审批前后 TOCTOU 复核。"""
    h_code, h_out, _ = await run_git(["rev-parse", "--verify", "HEAD"], cwd=repo_dir)
    head_sha = h_out.strip() if h_code == 0 else "UNBORN"
    s_code, s_out, _ = await run_git(["status", "--porcelain", "-uall"], cwd=repo_dir)
    changed_files: list[str] = []
    hasher = hashlib.sha256()
    hasher.update(f"HEAD:{head_sha}\n".encode("utf-8"))

    if s_code == 0 and s_out.strip():
        for xy, rel in _parse_safe_porcelain_entries(s_out, repo_dir, get_ceiling_root()):
            changed_files.append(rel)
            hasher.update(f"FILE:{xy}:{rel}\n".encode("utf-8"))
            full = (repo_dir / rel).resolve()
            if await asyncio.to_thread(full.is_file):
                try:
                    hasher.update(hashlib.sha256(await asyncio.to_thread(full.read_bytes)).digest())
                except OSError:
                    hasher.update(b"ERR")
    return head_sha, changed_files, hasher.hexdigest()[:16]


async def create_git_worktree(
    origin_repo: Path,
    dest_dir: Path,
    branch_name: str,
    base_ref: str = "HEAD",
) -> tuple[bool, str]:
    """在任务工作区子目录创建独立分支的 Git Worktree（不触碰原仓工作区）。"""
    await asyncio.to_thread(_ensure_empty_parent, dest_dir)
    await run_git(["worktree", "prune"], cwd=origin_repo)
    target_ref = base_ref.strip() or "HEAD"
    code, out, err = await run_git(
        ["worktree", "add", "-B", branch_name, str(dest_dir), target_ref],
        cwd=origin_repo,
        timeout=120.0,
    )
    if code != 0:
        return False, f"创建 Git Worktree 失败（exit={code}）：{err.strip() or out.strip()}"
    return True, f"已挂载隔离 Worktree 分支 `{branch_name}`（基线 `{target_ref}`）-> `{dest_dir}`"


async def remove_git_worktree(origin_repo: Path, worktree_dir: Path, branch_name: str = "") -> None:
    """安全摘除临时 Git Worktree 并释放磁盘目录。"""
    await run_git(["worktree", "remove", "--force", str(worktree_dir)], cwd=origin_repo)
    if await asyncio.to_thread(lambda: worktree_dir.exists() or worktree_dir.is_symlink()):
        await asyncio.to_thread(rmtree_force_sync, worktree_dir)
    await run_git(["worktree", "prune"], cwd=origin_repo)
    if branch_name:
        await run_git(["branch", "-D", branch_name], cwd=origin_repo)


async def inspect_git_repo(repo_dir: Path, action: str, ref: str = "", path_filter: str = "") -> str:
    """只读执行 git status / diff / log / show。"""
    act = action.strip().lower()
    clean_ref = ref.strip() if (ref.strip() and not ref.strip().startswith("-")) else ""
    if act == "status":
        args = ["status", "--short", "--branch"]
    elif act == "diff":
        args = ["diff", "--no-ext-diff", "--no-textconv", *([clean_ref] if clean_ref else [])]
    elif act == "log":
        args = ["log", "--oneline", "-n", "20", *([clean_ref] if clean_ref else [])]
    elif act == "show":
        args = ["show", "--no-ext-diff", "--no-textconv", "--stat", "--patch", clean_ref or "HEAD"]
    else:
        return f"不支持的 git 审阅动作 `{action}`，可选：status / diff / log / show"
    if path_filter.strip():
        args.extend(["--", path_filter.strip()])

    code, out, err = await run_git(args, cwd=repo_dir)
    if code != 0:
        return f"git {act} 执行失败（exit={code}）：{err.strip() or out.strip()}"
    text = out.strip()
    if not text:
        return f"git {act} 无输出（当前无差异或记录为空）"
    if len(text) > 36000:
        return text[:36000] + f"\n…[git {act} 输出过长已截断，总长 {len(text)} 字符，请传 path 限定范围]"
    return text


def _build_untracked_file_diff(repo_dir: Path, rel_path: str) -> str:
    if _is_polluted_git_rel_path(rel_path):
        return ""
    full = (repo_dir / rel_path).resolve()
    if not full.is_file() or full.is_symlink():
        return ""
    try:
        text = full.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return f"diff --git a/{rel_path} b/{rel_path}\nBinary or unreadable new file {rel_path}\n"
    diff_lines = difflib.unified_diff([], text.splitlines(keepends=True), fromfile="/dev/null", tofile=f"b/{rel_path}")
    return f"diff --git a/{rel_path} b/{rel_path}\nnew file mode 100644\n" + "".join(diff_lines)


async def export_workspace_patch(
    repo_dir: Path,
    base_ref: str = "HEAD",
    extra_dirty_files: Sequence[str] = (),
) -> tuple[str, int]:
    """导出包含已跟踪改动与未跟踪新文件的完整 unified patch（自动过滤日志与临时文件）。"""
    is_git = await asyncio.to_thread(lambda: (repo_dir / ".git").exists())
    chunks: list[str] = []
    seen_untracked: set[str] = set()

    if is_git:
        code, tracked_diff, _ = await run_git(["diff", base_ref.strip() or "HEAD"], cwd=repo_dir)
        if code == 0 and tracked_diff.strip():
            chunks.append(tracked_diff.rstrip() + "\n")
        u_code, u_out, _ = await run_git(["ls-files", "--others", "--exclude-standard"], cwd=repo_dir)
        if u_code == 0:
            for line in u_out.splitlines():
                rel = line.strip().replace("\\", "/")
                if rel and not _is_polluted_git_rel_path(rel):
                    seen_untracked.add(rel)

    for dirty in extra_dirty_files:
        norm_rel = dirty.strip().replace("\\", "/").lstrip("/")
        if norm_rel and not _is_polluted_git_rel_path(norm_rel) and norm_rel not in seen_untracked:
            if not is_git or norm_rel not in (chunks[0] if chunks else ""):
                seen_untracked.add(norm_rel)

    if seen_untracked:
        patches = await asyncio.to_thread(
            lambda: [_build_untracked_file_diff(repo_dir, rel) for rel in sorted(seen_untracked)]
        )
        chunks.extend(p.rstrip() + "\n" for p in patches if p.strip())

    combined = "\n".join(chunks).strip()
    return (combined + "\n" if combined else ""), len(chunks)


async def merge_worktree_branch(
    origin_repo: Path,
    worktree_dir: Path,
    worktree_branch: str,
    target_branch: str,
    commit_message: str,
) -> tuple[bool, str]:
    """校验原仓干净后，在 Worktree 安全提交并合并至原仓目标分支。"""
    st_code, st_out, st_err = await run_git(["status", "--porcelain"], cwd=origin_repo)
    if st_code != 0:
        return False, f"检查原仓库状态失败：{st_err.strip()}"
    if st_out.strip():
        return False, "原仓库存在未提交改动，拒绝自动切换分支或合并，请先清理原仓库工作区后再重试。"

    msg = commit_message.strip() or f"chore(gscoder): apply changes from {worktree_branch}"
    st_ok, staged_files, stage_err = await stage_safe_repo_changes(worktree_dir)
    if not st_ok:
        return False, stage_err
    if staged_files:
        c_commit, _, err_commit = await run_git(
            ["commit", "-m", msg],
            cwd=worktree_dir,
            extra_env={
                "GIT_AUTHOR_NAME": "GsCoder",
                "GIT_COMMITTER_NAME": "GsCoder",
                "GIT_AUTHOR_EMAIL": "gscoder@local",
                "GIT_COMMITTER_EMAIL": "gscoder@local",
            },
        )
        if c_commit != 0:
            return False, f"Worktree 提交失败：{err_commit.strip()}"

    dest_branch = target_branch.strip()
    if dest_branch and dest_branch != "HEAD":
        if dest_branch.startswith("-"):
            return False, f"非法目标分支名：`{dest_branch}`"
        c_chk, _, err_chk = await run_git(["checkout", dest_branch], cwd=origin_repo)
        if c_chk != 0:
            return False, f"原仓库切换目标分支 `{dest_branch}` 失败：{err_chk.strip()}"

    c_merge, merge_out, err_merge = await run_git(["merge", "--no-edit", worktree_branch], cwd=origin_repo)
    if c_merge != 0:
        await run_git(["merge", "--abort"], cwd=origin_repo)
        return False, f"合并回原仓库冲突或失败，已自动回滚 merge：{err_merge.strip() or merge_out.strip()}"

    await remove_git_worktree(origin_repo, worktree_dir, worktree_branch)
    return True, f"已成功将分支 `{worktree_branch}` 合并至 `{origin_repo}` 并清理临时 Worktree。"
