"""GsCoder 工作区绑定与可见性公共辅助（fail-closed 仅向主人触发的编码/审查节点开放）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.runtime import get_plan_context
from gsuid_core.ai_core.planning.workspace import _is_inside, task_workspace_root

from ..utils.ledger import WorkspaceSessionState
from ..utils.permissions import get_ceiling_root, is_coder_operator_allowed
from ..utils.repo_registry import build_toolchain_env

CODER_NODE_IDS: frozenset[str] = frozenset({"coder_agent", "code_reviewer_agent"})


def visible_to_coder_nodes(ctx: RunContext[ToolContext]) -> bool:
    """严格 fail-closed：仅在允许的调用范围且处于 CODER_NODE_IDS 时展示 Schema。"""
    ev = ctx.deps.ev if ctx.deps is not None else None
    if not is_coder_operator_allowed(ev):
        return False
    plan_ctx = get_plan_context()
    return bool(plan_ctx is not None and plan_ctx.agent_profile in CODER_NODE_IDS)


def visible_to_master_coder_nodes(ctx: RunContext[ToolContext]) -> bool:
    """宿主机高危交付工具：仅主人触发的 CODER_NODE_IDS 可见。"""
    ev = ctx.deps.ev if ctx.deps is not None else None
    if not event_is_master(ev):
        return False
    plan_ctx = get_plan_context()
    return bool(plan_ctx is not None and plan_ctx.agent_profile in CODER_NODE_IDS)


def visible_to_allowed_operator(ctx: RunContext[ToolContext]) -> bool:
    """主代理与子代理共享工具（如 coder_search_history）的按范围可见门控。"""
    ev = ctx.deps.ev if ctx.deps is not None else None
    return is_coder_operator_allowed(ev)


def is_reviewer_context() -> bool:
    plan_ctx = get_plan_context()
    return bool(plan_ctx is not None and plan_ctx.agent_profile == "code_reviewer_agent")


def _prepare_workspace_dirs_sync(base_root: Path, subdir: str) -> tuple[Path, Path]:
    art_root = base_root.resolve()
    clean_sub = subdir.strip().strip("/\\")
    work_path = (art_root / clean_sub).resolve() if clean_sub else art_root
    if not _is_inside(work_path, art_root):
        work_path = art_root
    art_root.mkdir(parents=True, exist_ok=True)
    work_path.mkdir(parents=True, exist_ok=True)
    return art_root, work_path


async def ensure_session_workspace(state: WorkspaceSessionState) -> tuple[Path, Path]:
    """返回当前任务绑定的 (artifact_root, working_path) 并确保工具链环境变量就绪。"""
    if not state.initialized:
        state.mode = "scratch"
        state.subdir = ""
        state.extra_env = build_toolchain_env(pythonpath_root=get_ceiling_root())
        state.initialized = True
    elif not state.extra_env:
        state.extra_env = build_toolchain_env(pythonpath_root=get_ceiling_root())

    plan_ctx = get_plan_context()
    base = (
        plan_ctx.artifact_workspace
        if (plan_ctx is not None and plan_ctx.artifact_workspace is not None)
        else task_workspace_root(state.root_task_id or "adhoc", state.key)
    )
    return await asyncio.to_thread(_prepare_workspace_dirs_sync, base, state.subdir)
