"""GsCoder 文件列表与内容检索工具（集成 gsuid_core 根层级只读直达、敏感过滤与 /data 单次审批）。"""

from __future__ import annotations

from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.workspace import _is_inside

from .common import is_reviewer_context, visible_to_coder_nodes, ensure_session_workspace
from ..utils.ledger import WorkspaceSessionState, get_or_create_ledger
from ..utils.permissions import (
    AccessDecision,
    AccessCheckResult,
    get_data_root,
    gate_or_run_once,
    get_ceiling_root,
    get_artifacts_root,
    resolve_coder_path,
    check_coder_operator,
    evaluate_read_access,
    format_rel_to_ceiling,
    record_coder_violation,
)
from ..utils.search_engine import grep_workspace_files, list_workspace_files
from ..gscoder_config.config import get_int_cfg, get_permission_mode


def _cap_search_output(raw: str, max_chars: int) -> str:
    if len(raw) <= max_chars:
        return raw
    return (
        raw[:max_chars].rstrip()
        + f"\n…[共 {len(raw)} 字符，已内联展示前 {max_chars} 字符；请缩小 `path`、`glob_pattern` 或正则范围]"
    )


async def _prepare_search_scope(
    path: str,
    ev: Event | None,
) -> tuple[WorkspaceSessionState, Path, Path, AccessCheckResult, Path, str, tuple[Path, ...]]:
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    art_root, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    target = resolve_coder_path(path, ws_root, for_write=False, ceiling=ceiling, is_master=caller_is_master)
    verdict = evaluate_read_access(target, ws_root, raw_path=path, ceiling=ceiling, is_master=caller_is_master)
    data_root = get_data_root(ceiling)
    art_task_root = (
        art_root.parent.resolve() if _is_inside(art_root.parent.resolve(), get_artifacts_root(ceiling)) else art_root
    )

    if _is_inside(target, ws_root):
        s_root, s_rel, excl = ws_root, ("." if target == ws_root else target.relative_to(ws_root).as_posix()), ()
    elif _is_inside(target, art_task_root):
        s_root = art_task_root
        s_rel = "." if target == art_task_root else target.relative_to(art_task_root).as_posix()
        excl = ()
    else:
        s_root = ceiling
        s_rel = "." if target == ceiling else target.relative_to(ceiling).as_posix()
        excl = (data_root,) if (get_permission_mode() != "turbo" and not _is_inside(target, data_root)) else ()
    return state, ceiling, target, verdict, s_root, s_rel, excl


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_list_files(
    ctx: RunContext[ToolContext],
    path: str = ".",
    glob_pattern: str = "",
) -> str:
    """递归列出工作区或 `@host/...`（gsuid_core 根层级）下的文件路径（支持 glob 过滤）。

    Args:
        ctx: 工具执行上下文
        path: 工作区相对路径，或 `@host/<路径>` 访问宿主机 gsuid_core 根下目录，默认 "."
        glob_pattern: 可选通配过滤模式，例如 "*.py" 或 "**/test_*.py"
    """
    state, ceiling, target, verdict, s_root, s_rel, excl = await _prepare_search_scope(path, ctx.deps.ev)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason
    if blocked := state.check_read_explore_limit(is_reviewer=is_reviewer_context()):
        return blocked

    async def _do_list() -> str:
        res = await list_workspace_files(s_root, rel_path=s_rel, glob_pattern=glob_pattern, exclude_dirs=excl)
        return _cap_search_output(res, get_int_cfg("max_read_chars", 3600)) + state.note_read_op(
            is_reviewer=is_reviewer_context()
        )

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(target, ceiling)
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_list_files",
            target_desc=f"list:{target}:{glob_pattern}",
            title=f"申请单次列出受限目录 {rel_disp}",
            effect=f"列出目录 `{rel_disp}` 下文件列表",
            run_once=_do_list,
        )
    return await _do_list()


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_grep(
    ctx: RunContext[ToolContext],
    pattern: str,
    path: str = ".",
    glob_pattern: str = "",
    context_lines: int = 2,
    literal: bool = False,
    ignore_case: bool = False,
) -> str:
    """在工作区或 `@host/...`（gsuid_core 根层级）源码中快速搜索正则或字面量。

    Args:
        ctx: 工具执行上下文
        pattern: 正则表达式（literal=True 时为纯文本子串）
        path: 工作区相对路径或 `@host/<路径>`，默认 "."
        glob_pattern: 可选文件名 glob 过滤，如 "*.py"
        context_lines: 前后附带的上下文行数（0–20，默认 2）
        literal: 是否将 pattern 当作字面量字符串而非正则，默认 False
        ignore_case: 是否忽略大小写，默认 False
    """
    state, ceiling, target, verdict, s_root, s_rel, excl = await _prepare_search_scope(path, ctx.deps.ev)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason
    if blocked := state.check_read_explore_limit(is_reviewer=is_reviewer_context()):
        return blocked

    async def _do_grep() -> str:
        res = await grep_workspace_files(
            s_root,
            pattern=pattern,
            rel_path=s_rel,
            glob_pattern=glob_pattern,
            context_lines=context_lines,
            literal=literal,
            ignore_case=ignore_case,
            exclude_dirs=excl,
        )
        return _cap_search_output(res, get_int_cfg("max_read_chars", 3600)) + state.note_read_op(
            is_reviewer=is_reviewer_context()
        )

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(target, ceiling)
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_grep",
            target_desc=f"grep:{target}:{pattern}:{glob_pattern}",
            title=f"申请单次检索受限数据路径 {rel_disp}",
            effect=f"在 `{rel_disp}` 中搜索模式 `{pattern[:60]}`",
            run_once=_do_grep,
        )
    return await _do_grep()
