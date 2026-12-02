"""GsCoder 成果验证收口、ZIP/Patch 打包、可回滚插件安装热加载与 Worktree 合并工具。"""

from __future__ import annotations

import os
import re
import uuid
import shutil
import asyncio
import hashlib
import zipfile
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master, check_high_risk_operator
from gsuid_core.ai_core.planning.workspace import _is_inside, put_artifact

from .common import (
    is_reviewer_context,
    visible_to_coder_nodes,
    ensure_session_workspace,
    visible_to_master_coder_nodes,
)
from ..utils.ledger import WorkspaceSessionState, get_or_create_ledger
from ..utils.resource import STAGING_DIR, rmtree_force_sync
from ..utils.worktree import (
    remove_git_worktree,
    merge_worktree_branch,
    export_workspace_patch,
    compute_git_repo_fingerprint,
)
from ..utils.permissions import (
    AccessDecision,
    gate_or_run_once,
    get_ceiling_root,
    check_coder_operator,
    evaluate_write_access,
    format_rel_to_ceiling,
    record_coder_violation,
    validate_raw_path_syntax,
    check_secret_or_git_guard,
)
from ..gscoder_config.config import get_bool_cfg
from ..utils.history_archive import (
    sync_ledger_checkpoint,
    capture_and_archive_diff,
    capture_and_archive_session_trace,
)

_ZIP_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".coder_logs",
        "_pr_review",
    }
)
_SENSITIVE_CODE_RE = re.compile(r"\b(subprocess|os\.system|os\.popen|eval|exec|ctypes|shutil\.rmtree)\b")


def _existing_plugin_dirname_sync(plugins_root: Path, plugin_name: str) -> str:
    """按磁盘真实目录名大小写归一插件名，避免 Windows 覆盖安装改坏大小写。"""
    low = plugin_name.lower()
    if not plugins_root.is_dir():
        return plugin_name
    try:
        for entry in plugins_root.iterdir():
            if entry.is_dir() and entry.name.lower() == low:
                return entry.name
    except OSError:
        pass
    return plugin_name


def _check_verification_gate(state: WorkspaceSessionState, skip_reason: str) -> str:
    if not get_bool_cfg("require_verification", True) or not state.dirty_since_verify or skip_reason.strip():
        return ""
    dirty_preview = ", ".join(sorted(state.dirty_files)[:8])
    cmd_hint = (
        f"（推荐：`{state.verify_cmd}`）" if state.verify_cmd else "（如 `pytest -q` 或 `python -m py_compile ...`）"
    )
    return (
        f"⛔ [改后必验门拦截] 本轮已修改文件 [{dirty_preview}]，"
        f"但自上次编辑后尚未运行任何退出码为 0 的真实校验命令{cmd_hint}。\n"
        "请先调用 `coder_shell` 运行单元测试或语法检查确认无误后再交付。"
    )


def _walk_deliverable_files(src_res: Path, *, for_write: bool) -> list[tuple[Path, str]]:
    ceiling = get_ceiling_root()
    out: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(str(src_res), followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _ZIP_SKIP_DIRS and not (Path(dirpath) / d).is_symlink())
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            fpath = Path(dirpath) / fname
            if fpath.is_symlink():
                continue
            f_res = fpath.resolve()
            if not _is_inside(f_res, src_res) or check_secret_or_git_guard(f_res, ceiling, for_write=for_write):
                continue
            out.append((f_res, f_res.relative_to(src_res).as_posix()))
    return out


def _pack_directory_to_zip_sync(work_root: Path, source_rel: str, dest_zip: Path) -> tuple[int, str]:
    root_res = work_root.resolve()
    clean_rel = source_rel.strip() or "."
    syn_err = validate_raw_path_syntax(clean_rel)
    if syn_err:
        return 0, syn_err
    src = (root_res / os.path.normpath(clean_rel)).resolve()
    if not _is_inside(src, root_res):
        return 0, f"打包源路径越界：{source_rel}"
    if not src.exists() or src.is_symlink():
        return 0, f"打包源路径不存在或为符号链接：{source_rel}"

    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    dest_res = dest_zip.resolve()
    count = 0
    with zipfile.ZipFile(str(dest_zip), "w", zipfile.ZIP_DEFLATED) as zf:
        if src.is_file():
            if check_secret_or_git_guard(src, get_ceiling_root(), for_write=False):
                return 0, f"禁止将敏感凭据文件打包：{src.name}"
            zf.write(str(src), src.name)
            return 1, ""
        arc_base = src.parent.resolve() if src != root_res else root_res
        for f_res, _ in _walk_deliverable_files(src, for_write=False):
            if f_res == dest_res:
                continue
            zf.write(str(f_res), f_res.relative_to(arc_base).as_posix())
            count += 1
    return count, ""


def _compute_dir_digest_sync(src_dir: Path) -> tuple[int, list[str], list[str], str]:
    """计算插件目录指纹，同时收集 .py 列表与敏感调用标签供审批卡片展示。"""
    h = hashlib.sha256()
    total = 0
    py_files: list[str] = []
    risk_hits: set[str] = set()
    for f_res, rel in _walk_deliverable_files(src_dir.resolve(), for_write=True):
        try:
            data = f_res.read_bytes()
        except OSError:
            continue
        h.update(rel.encode("utf-8") + b"\x00" + hashlib.sha256(data).digest())
        total += 1
        if rel.endswith(".py"):
            py_files.append(rel)
            risk_hits.update(_SENSITIVE_CODE_RE.findall(data.decode("utf-8", errors="ignore")))
    return total, py_files, sorted(risk_hits), h.hexdigest()[:16]


def _atomic_copy_plugin_sync(src_dir: Path, dest_dir: Path) -> tuple[int, Path | None, str]:
    """在 staging 外置暂存与备份后替换至 plugins/<Name>；保留 backup 待热加载成功再清理。"""
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    tag = f"{dest_dir.name}_{uuid.uuid4().hex[:8]}"
    staging = STAGING_DIR / f"_stage_{tag}"
    backup = STAGING_DIR / f"_bak_{tag}"
    rmtree_force_sync(staging)
    rmtree_force_sync(backup)

    copied = 0
    backup_used: Path | None = None
    try:
        for s_res, rel in _walk_deliverable_files(src_dir.resolve(), for_write=True):
            d_file = staging / rel
            d_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s_res, d_file)
            copied += 1
        if dest_dir.exists():
            shutil.move(str(dest_dir), str(backup))
            backup_used = backup
        shutil.move(str(staging), str(dest_dir))
    except OSError as exc:
        rmtree_force_sync(staging)
        if not dest_dir.exists() and backup.exists():
            shutil.move(str(backup), str(dest_dir))
        return 0, None, f"复制插件目录失败：{exc}"
    return copied, backup_used, ""


def _finalize_plugin_backup_sync(dest_dir: Path, backup: Path | None, *, rollback: bool) -> None:
    if rollback:
        rmtree_force_sync(dest_dir)
        if backup is not None and backup.exists():
            shutil.move(str(backup), str(dest_dir))
    elif backup is not None:
        rmtree_force_sync(backup)


async def _maybe_cleanup_worktree(state: WorkspaceSessionState) -> str:
    if not get_bool_cfg("auto_cleanup_worktree", True):
        return ""
    if state.mode != "worktree" or state.origin_repo is None or state.worktree_dir is None:
        return ""
    await remove_git_worktree(state.origin_repo, state.worktree_dir, state.worktree_branch)
    state.mode = "scratch"
    state.subdir = ""
    state.worktree_dir = None
    state.worktree_branch = ""
    return "（已自动卸载并回收临时 Git Worktree 磁盘空间）"


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_finalize(
    ctx: RunContext[ToolContext],
    action: str = "pack_zip",
    source_dir: str = ".",
    archive_name: str = "deliverable",
    skip_verify_reason: str = "",
) -> str:
    """过改后必验门并将工程成果打包为 ZIP 或导出 Git Patch，登记为可交付的 res_ 产物句柄。

    Args:
        ctx: 工具执行上下文
        action: 交付动作，可选 "pack_zip"（打包目录为 zip 产物）或 "export_patch"（导出补丁产物）
        source_dir: action="pack_zip" 时相对于工作区根的源目录或文件，默认 "."
        archive_name: 输出压缩包或补丁基名（不含扩展名），默认 "deliverable"
        skip_verify_reason: 仅当环境确实无法运行测试时填写跳过必验门的具体原因，常规留空
    """
    if is_reviewer_context():
        return "错误：代码审查代理无需调用 `coder_finalize`，请直接返回结构化审查报告。"

    state = get_or_create_ledger(ev=ctx.deps.ev)
    gate_err = _check_verification_gate(state, skip_verify_reason)
    if gate_err:
        return gate_err

    art_root, ws_root = await ensure_session_workspace(state)
    safe_stem = "".join(c if (c.isalnum() or c in ("_", "-")) else "_" for c in (archive_name.strip() or "deliverable"))
    act = action.strip().lower() or "pack_zip"

    if act == "pack_zip":
        zip_path = art_root / f"{safe_stem}.zip"
        file_cnt, z_err = await asyncio.to_thread(_pack_directory_to_zip_sync, ws_root, source_dir, zip_path)
        if z_err:
            return f"错误：{z_err}"
        if file_cnt == 0:
            return f"错误：`{source_dir}` 下没有任何可打包的有效文件。"
        await capture_and_archive_diff(state, ws_root)
        art = await put_artifact(
            file_path=zip_path, summary=f"GsCoder 打包 {safe_stem}.zip（{file_cnt} 文件）", mime="application/zip"
        )
        state.delivery_kind = "pack_zip"
        state.delivery_ref = art.id if art is not None else str(zip_path)
        state.target_name = state.target_name or safe_stem
        rec_row = await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            log_event="decision",
            log_message=f"打包交付 `{safe_stem}.zip` -> `{state.delivery_ref}`",
        )
        await capture_and_archive_session_trace(state, result_text=f"打包完成 {safe_stem}.zip ({state.delivery_ref})")
        cleanup_note = await _maybe_cleanup_worktree(state)
        handle_info = (
            f'产物句柄：`{art.id}`（上游可用 `file_ids=["{art.id}"]` 发送；落盘：`{zip_path}`）'
            if art is not None
            else f"文件路径：`{zip_path}`"
        )
        verify_info = (
            f"已通过验证：`{state.last_verify_cmd}`"
            if state.last_verify_ok
            else f"跳过验证：{skip_verify_reason.strip() or '无脏文件变更'}"
        )
        return (
            f"✅ 已生成压缩包 `{safe_stem}.zip`（{file_cnt} 文件，归档号：`{rec_row.record_uid}`）{cleanup_note}。\n"
            f"{handle_info}\n{verify_info}"
        )

    if act == "export_patch":
        patch_text, patch_cnt = await export_workspace_patch(
            ws_root, base_ref=state.base_ref or "HEAD", extra_dirty_files=sorted(state.dirty_files)
        )
        if not patch_text.strip():
            return "当前工作区没有任何未提交的代码变更或新增文件可导出补丁。"
        await capture_and_archive_diff(state, ws_root)
        patch_path = art_root / f"{safe_stem}.patch"
        await asyncio.to_thread(patch_path.write_text, patch_text, "utf-8")
        art = await put_artifact(
            file_path=patch_path, summary=f"GsCoder 补丁 {safe_stem}.patch（{patch_cnt} 块）", mime="text/plain"
        )
        state.delivery_kind = "export_patch"
        state.delivery_ref = art.id if art is not None else patch_path.name
        rec_row = await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            log_event="decision",
            log_message=f"导出补丁 `{safe_stem}.patch` -> `{state.delivery_ref}`",
        )
        await capture_and_archive_session_trace(state, result_text=f"导出补丁 {safe_stem}.patch ({state.delivery_ref})")
        cleanup_note = await _maybe_cleanup_worktree(state)
        handle_info = f"补丁句柄：`{art.id}`" if art is not None else f"文件路径：`{patch_path.name}`"
        return f"✅ 已导出补丁 `{safe_stem}.patch`（归档号：`{rec_row.record_uid}`）{cleanup_note}。\n{handle_info}"

    return f"错误：未知的 action `{action}`，可选 `pack_zip` 或 `export_patch`。"


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_install_plugin(
    ctx: RunContext[ToolContext],
    plugin_name: str,
    source_dir: str = "",
    hot_reload: bool = True,
) -> str:
    """将工作区 `<source_dir>`（默认 `<plugin_name>/`）原子复制到 `gsuid_core/plugins/<plugin_name>/` 并热加载。

    热加载失败时自动回滚原目录并返回失败状态；若目标含 `.git` 则拒绝直装（改走 worktree）。

    Args:
        ctx: 工具执行上下文
        plugin_name: 插件目录名称（仅允许字母、数字、下划线，不能以下划线开头）
        source_dir: 相对于当前工作区的插件源目录，留空默认使用 `<plugin_name>`
        hot_reload: 安装后是否调用框架 `reload_plugin_async` 热加载生效，默认 True
    """
    if not event_is_master(ctx.deps.ev):
        return "🚫 权限拒绝：仅 Bot 主人可执行宿主机插件安装与热加载。"
    if is_reviewer_context():
        return "错误：代码审查代理为只读模式，禁止调用 `coder_install_plugin`。"

    clean_name = plugin_name.strip()
    if not clean_name or len(clean_name) > 64:
        return "错误：`plugin_name` 长度须在 1–64 字符之间。"
    if clean_name.startswith("_") or not all(ch.isalnum() or ch == "_" for ch in clean_name):
        return "错误：`plugin_name` 仅允许字母、数字与下划线，且不得以下划线开头。"
    if clean_name.lower() == "gscoder":
        return "错误：安全红线禁止覆盖运行中的 GsCoder 宿主插件自身。"

    state = get_or_create_ledger()
    gate_err = _check_verification_gate(state, "")
    if gate_err:
        return gate_err

    _, ws_root = await ensure_session_workspace(state)
    rel_src = source_dir.strip() or clean_name
    syn_err = validate_raw_path_syntax(rel_src)
    if syn_err:
        return syn_err

    def _resolve_paths_sync() -> tuple[Path, Path, Path, str, bool, bool]:
        s_path = (ws_root / os.path.normpath(rel_src)).resolve()
        c_root = get_ceiling_root()
        plugins_root = c_root / "gsuid_core" / "plugins"
        canon = _existing_plugin_dirname_sync(plugins_root, clean_name)
        d_dir = (plugins_root / canon).resolve()
        existed = d_dir.exists()
        return s_path, c_root, d_dir, canon, existed, existed and (d_dir / ".git").exists()

    src_path, ceiling, dest_dir, clean_name, existed_before, dest_has_git = await asyncio.to_thread(_resolve_paths_sync)
    if not _is_inside(src_path, ws_root):
        return f"错误：插件源目录越界 `{rel_src}`。"
    if not await asyncio.to_thread(src_path.is_dir):
        return f"错误：工作区内未找到插件目录 `{rel_src}`。"
    if dest_has_git:
        return (
            f"⛔ 安全拦截：已安装插件 `{clean_name}` 包含 `.git` 版本库，禁止直装覆盖！\n"
            f'请改用 `coder_init_workspace(mode="worktree", repo_alias="{clean_name}")` '
            "后经 `coder_merge_worktree` 合入。"
        )

    total_cnt, py_files, risk_hits, frozen_sig = await asyncio.to_thread(_compute_dir_digest_sync, src_path)
    if not py_files:
        return f"错误：目录 `{rel_src}` 下没有任何 `.py` 源码文件，无法作为插件安装。"

    verdict = evaluate_write_access(dest_dir, ws_root, ceiling=ceiling)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    state.target_name = clean_name
    op_word = "覆盖更新" if existed_before else "新建安装"

    async def _do_install() -> str:
        _, cur_py, _, cur_sig = await asyncio.to_thread(_compute_dir_digest_sync, src_path)
        if not cur_py or cur_sig != frozen_sig:
            return (
                f"⛔ 安全中止（TOCTOU 防掉包拦截）：工作区插件 `{rel_src}` 在等待审批期间内容变化"
                f"（期望 `{frozen_sig}`，当前 `{cur_sig}`），已拒绝安装！"
            )
        if await asyncio.to_thread(lambda: (dest_dir / ".git").exists()):
            return f"⛔ 安全中止：目标 `{clean_name}` 已变为 Git 仓库，拒绝覆盖。"

        await capture_and_archive_diff(state, ws_root)
        copied_cnt, backup_dir, cp_err = await asyncio.to_thread(_atomic_copy_plugin_sync, src_path, dest_dir)
        if cp_err:
            return f"❌ {cp_err}"

        reload_note = ""
        if hot_reload:
            from gsuid_core.utils.plugins_update.reload_plugin import reload_plugin_async

            reload_res = await reload_plugin_async(clean_name)
            if reload_res.lstrip().startswith(("❌", "⛔", "错误")):
                await asyncio.to_thread(_finalize_plugin_backup_sync, dest_dir, backup_dir, rollback=True)
                if backup_dir is not None:
                    await reload_plugin_async(clean_name)
                return f"❌ 插件 `{clean_name}` 热加载失败，已自动回滚原目录：{reload_res}"
            reload_note = f"\n热加载结果：{reload_res}"

        await asyncio.to_thread(_finalize_plugin_backup_sync, dest_dir, backup_dir, rollback=False)
        rel_dest = format_rel_to_ceiling(dest_dir, ceiling)
        state.delivery_kind = "install_plugin"
        state.delivery_ref = rel_dest
        rec_row = await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            log_event="decision",
            log_message=f"{op_word}插件 `{clean_name}` 至 `{rel_dest}`（{copied_cnt} 文件, sig={frozen_sig}）",
        )
        await capture_and_archive_session_trace(state, result_text=f"{op_word}插件 {clean_name} -> {rel_dest}")
        cleanup_note = await _maybe_cleanup_worktree(state)
        return (
            f"✅ 已{op_word}插件 `{clean_name}` -> `{rel_dest}`"
            f"（共 {copied_cnt} 文件，指纹 `{frozen_sig[:8]}`，"
            f"归档号：`{rec_row.record_uid}`）{cleanup_note}。{reload_note}"
        )

    rel_dest = format_rel_to_ceiling(dest_dir, ceiling)
    warn_prefix = "⚠️ 覆盖已有插件警告：" if existed_before else ""
    hot_suffix = " 并热加载进 GsCore" if hot_reload else ""
    risk_note = f"；含敏感调用 {risk_hits[:6]}" if risk_hits else ""
    return await gate_or_run_once(
        ctx.deps.ev,
        tool_name="coder_install_plugin",
        target_desc=f"install:{clean_name}:{frozen_sig}:{int(hot_reload)}",
        title=f"申请单次{op_word}插件 {clean_name} 至 {rel_dest}",
        effect=(
            f"{warn_prefix}将工作区 `{rel_src}`（{total_cnt} 文件，.py={py_files[:6]}，"
            f"指纹 `{frozen_sig}`{risk_note}）{op_word}到 `{rel_dest}`{hot_suffix}"
        ),
        run_once=_do_install,
    )


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_high_risk_operator,
    visible_when=visible_to_master_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_merge_worktree(
    ctx: RunContext[ToolContext],
    commit_message: str,
    target_branch: str = "",
) -> str:
    """合并已验证通过的 Git Worktree 分支回原宿主机仓库（含 TOCTOU 工作树指纹复核）。

    Args:
        ctx: 工具执行上下文
        commit_message: 提交说明（如 "fix: 修复某模块解析异常"）
        target_branch: 要合并回的原仓库目标分支名，留空则合并回原仓库当前检出分支
    """
    if not event_is_master(ctx.deps.ev):
        return "🚫 权限拒绝：仅 Bot 主人可执行宿主机仓库 Worktree 合并。"
    if is_reviewer_context():
        return "错误：代码审查代理为只读模式，禁止调用 `coder_merge_worktree`。"

    state = get_or_create_ledger()
    if state.mode != "worktree" or state.origin_repo is None or state.worktree_dir is None:
        return "错误：当前不处于 `worktree` 模式（插件请用 `coder_install_plugin`，独立工程用 `coder_finalize`）。"

    gate_err = _check_verification_gate(state, "")
    if gate_err:
        return gate_err

    _, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    origin_repo = state.origin_repo.resolve()
    wt_dir = state.worktree_dir.resolve()
    wt_branch = state.worktree_branch

    verdict = evaluate_write_access(origin_repo, ws_root, ceiling=ceiling)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    frozen_head, changed_files, frozen_wt_sig = await compute_git_repo_fingerprint(wt_dir)

    async def _do_merge() -> str:
        cur_head, _, cur_wt_sig = await compute_git_repo_fingerprint(wt_dir)
        if cur_head != frozen_head or cur_wt_sig != frozen_wt_sig:
            return (
                "⛔ 安全中止（TOCTOU 防掉包拦截）：Worktree 代码在等待审批期间发生变化"
                f"（期望 `{frozen_wt_sig}`，当前 `{cur_wt_sig}`），已拒绝合并！"
            )
        await capture_and_archive_diff(state, wt_dir)
        ok, msg = await merge_worktree_branch(origin_repo, wt_dir, wt_branch, target_branch, commit_message)
        if not ok:
            return f"❌ {msg}"
        rel_repo_ok = format_rel_to_ceiling(origin_repo, ceiling)
        state.delivery_kind = "merge_worktree"
        state.delivery_ref = f"{rel_repo_ok}@{target_branch or 'HEAD'}"
        rec_row = await sync_ledger_checkpoint(
            state,
            ev=ctx.deps.ev,
            log_event="decision",
            log_message=f"合并分支 `{wt_branch}` 至 `{rel_repo_ok}` (`{commit_message[:60]}`)",
        )
        await capture_and_archive_session_trace(state, result_text=msg)
        state.mode = "scratch"
        state.subdir = ""
        state.worktree_dir = None
        state.worktree_branch = ""
        return f"✅ {msg}（归档号：`{rec_row.record_uid}`）"

    rel_repo = format_rel_to_ceiling(origin_repo, ceiling)
    sig = hashlib.sha256(f"{wt_branch}:{target_branch}:{commit_message}:{frozen_wt_sig}".encode("utf-8")).hexdigest()[
        :10
    ]
    return await gate_or_run_once(
        ctx.deps.ev,
        tool_name="coder_merge_worktree",
        target_desc=f"merge:{origin_repo}:{sig}",
        title=f"申请单次合并分支 {wt_branch} 回宿主机仓库 {rel_repo}",
        effect=(
            f"HEAD `{frozen_head[:8]}`（指纹 `{frozen_wt_sig}`，改动 {len(changed_files)} 文件：{changed_files[:6]}）"
            f"提交（`{commit_message[:60]}`）并合并至 `{rel_repo}` 分支 `{target_branch or '当前分支'}`"
        ),
        run_once=_do_merge,
    )
