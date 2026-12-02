"""GsCoder 生命周期钩子：审查写工具双保险、状态账本绑定、持久归档与按任务回收进程树。"""

from __future__ import annotations

import asyncio

from gsuid_core.server import on_core_shutdown
from gsuid_core.ai_core.hooks import (
    AgentHookPoint,
    AgentHookContext,
    on_agent_hook,
    drop_hooks_for_kit,
)
from gsuid_core.ai_core.planning.models import AIAgentTask
from gsuid_core.ai_core.capability_agents.runner import is_capability_error_text

from .agent import sync_coder_nodes_access_scope
from ..utils.ledger import (
    reset_ledger,
    get_or_create_ledger,
    terminate_all_bg_jobs,
    save_ledger_checkpoint_sync,
)
from ..gscoder_tools.common import ensure_session_workspace
from ..utils.history_archive import (
    sync_ledger_checkpoint,
    capture_and_archive_diff,
    capture_and_archive_session_trace,
)

_HARNESS_KIT_ID = "GsCoder.harness"
drop_hooks_for_kit(_HARNESS_KIT_ID)

_REVIEWER_WRITE_DENY: tuple[str, ...] = (
    "coder_write_file",
    "coder_edit_file",
    "coder_shell",
    "coder_finalize",
    "coder_install_plugin",
    "coder_merge_worktree",
    "coder_github_push",
    "run_code",
    "run_skill_script",
)


def _match_gscoder_profile(session_id: str) -> str:
    if session_id.startswith("capagent_code_reviewer_agent_"):
        return "code_reviewer_agent"
    if session_id.startswith("capagent_coder_agent_"):
        return "coder_agent"
    return ""


@on_agent_hook(
    AgentHookPoint.ASSEMBLE_TOOLS,
    priority=450,
    include_subagent=True,
    timeout_ms=500,
    kit_id=_HARNESS_KIT_ID,
)
async def _sync_coder_scope_before_assemble(ctx: AgentHookContext) -> None:
    _ = ctx
    sync_coder_nodes_access_scope()


@on_agent_hook(
    AgentHookPoint.AFTER_ASSEMBLE_TOOLS,
    priority=450,
    create_by=("CapabilityAgent",),
    include_subagent=True,
    timeout_ms=2000,
    kit_id=_HARNESS_KIT_ID,
)
async def _bind_coder_session(ctx: AgentHookContext) -> None:
    """绑定会话账本与看板状态；对审查节点叠加只读写工具防线（主隔离已由 allow_task_backfill=False 保证）。"""
    profile = _match_gscoder_profile(ctx.session_id)
    if not profile:
        return
    if profile == "code_reviewer_agent":
        ctx.drop_tools(*_REVIEWER_WRITE_DENY)

    state = get_or_create_ledger(ev=ctx.ev)
    first_bind = not state.session_id
    state.session_id = ctx.session_id
    state.agent_profile = profile
    if ctx.ev is not None and ctx.ev.session_id and not state.parent_session_id:
        state.parent_session_id = str(ctx.ev.session_id)
    if ctx.user_id and not state.operator_id:
        state.operator_id = ctx.user_id
    if ctx.query and not state.goal:
        state.goal = ctx.query
    if first_bind:
        await sync_ledger_checkpoint(state, ev=ctx.ev, status="running")


@on_agent_hook(
    AgentHookPoint.AFTER_RUN,
    priority=450,
    create_by=("CapabilityAgent",),
    include_subagent=True,
    timeout_ms=5000,
    kit_id=_HARNESS_KIT_ID,
)
async def _settle_coder_run_archive(ctx: AgentHookContext) -> None:
    """子代理收尾：持久化 Diff 与轨迹快照，保存待审批断点或仅回收本任务后台进程树。"""
    profile = _match_gscoder_profile(ctx.session_id)
    if not profile:
        return

    state = get_or_create_ledger(ev=ctx.ev)
    state.session_id = ctx.session_id
    state.agent_profile = profile
    if ctx.query and not state.goal:
        state.goal = ctx.query

    lookup_tid = state.kanban_task_id or state.key
    held = await AIAgentTask.get_by_id(lookup_tid) if len(lookup_tid) <= 36 else None
    from gsuid_core.ai_core.approval.models import session_has_pending

    is_waiting = session_has_pending(ctx.session_id) or (held is not None and held.status == "waiting_approval")

    if state.initialized:
        _, ws_root = await ensure_session_workspace(state)
        await capture_and_archive_diff(state, ws_root)

    await capture_and_archive_session_trace(state, result_text=ctx.result_text)

    if is_waiting:
        await asyncio.to_thread(save_ledger_checkpoint_sync, state)
        await sync_ledger_checkpoint(
            state,
            ev=ctx.ev,
            status="waiting_approval",
            summary=ctx.result_text[:1000] if ctx.result_text else None,
            log_event="approval",
            log_message=f"[GsCoder `{state.record_uid}`] 等待主人确认码审批（已持久化工作区断点）",
        )
        return

    if (
        not state.initialized
        and not state.dirty_files
        and not state.record_uid
        and held is not None
        and held.status in ("completed", "failed", "cancelled")
    ):
        reset_ledger(state.key, remove_disk_checkpoint=False)
        return

    stripped_res = (ctx.result_text or "").strip()
    is_err = (
        not stripped_res
        or is_capability_error_text(stripped_res)
        or (held is not None and held.status in ("failed", "cancelled"))
    )
    final_status = "failed" if is_err else "completed"
    await sync_ledger_checkpoint(
        state,
        ev=ctx.ev,
        status=final_status,
        summary=ctx.result_text[:2000] if ctx.result_text else None,
        log_event="step_failed" if is_err else "step_done",
        log_message=(
            f"[GsCoder `{state.record_uid}`] 会话结束 status={final_status} "
            f"target={state.target_name or '-'} files={len(state.dirty_files)}"
        ),
    )
    await terminate_all_bg_jobs(state.key)
    reset_ledger(state.key, remove_disk_checkpoint=True)


@on_core_shutdown
async def _cleanup_gscoder_processes() -> None:
    await terminate_all_bg_jobs()
