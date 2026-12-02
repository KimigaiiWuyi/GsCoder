"""GsCoder 看板态势感知、历史任务检索与会话/Diff 深度审阅工具。"""

from __future__ import annotations

import time
from datetime import datetime

from pydantic_ai import RunContext

from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.runtime import get_plan_context

from .common import CODER_NODE_IDS, visible_to_coder_nodes, visible_to_allowed_operator
from ..utils.ledger import get_or_create_ledger
from ..database.models import GsCoderRunRecord, ensure_run_record_table
from ..utils.permissions import check_coder_operator
from ..utils.history_archive import render_board_view, render_run_inspection, parse_dirty_files_json


def _operator_filter_for(ev: Event | None) -> str | None:
    if event_is_master(ev):
        return None
    return str(ev.user_id).strip() if ev is not None else ""


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_inspect_board(
    ctx: RunContext[ToolContext],
    view: str = "overview",
    limit: int = 12,
) -> str:
    """查看编码看板实时态势：正在运行的并发编码任务及脏文件锁、后续排队节点与近期历史变更。

    Args:
        ctx: 工具执行上下文
        view: 视图范围，可选 "overview" / "active" / "queued" / "recent"
        limit: 每个分区最多展示的任务条数，默认 12
    """
    ev = ctx.deps.ev
    state = get_or_create_ledger(ev=ev)
    cur_tid = state.kanban_task_id or state.key
    return await render_board_view(
        current_task_id=cur_tid if not cur_tid.startswith("adhoc_") else "",
        current_target=state.target_name,
        current_dirty=state.dirty_files,
        view=view,
        limit=limit,
        compact_for_init=False,
        operator_filter=_operator_filter_for(ev),
    )


@ai_tools(
    category="default",
    capability_domain="代码工程",
    covers=[
        "查找历史代码开发任务与会话记录",
        "追查之前编码任务的变更与Bug原因",
        "查看编码任务看板历史与修改文件",
    ],
    aliases=["GsCoder·编码历史", "GsCoder·查找代码改动", "GsCoder·历史开发会话", "GsCoder·代码看板历史"],
    check_func=check_coder_operator,
    visible_when=visible_to_allowed_operator,
    hide_from_main=False,
    code_callable=True,
)
async def coder_search_history(
    ctx: RunContext[ToolContext],
    query: str = "",
    target_name: str = "",
    status: str = "",
    days: int = 30,
    limit: int = 10,
) -> str:
    """按关键词、目标插件/仓库名、状态或时间范围检索历史编码任务记录（支持跨周找回会话与 Diff）。

    Args:
        ctx: 工具执行上下文
        query: 搜索关键词（匹配任务需求、目标名、变更文件名、交付路径或结论摘要），留空列最近记录
        target_name: 可选目标插件名或仓库名过滤
        status: 可选状态过滤，如 `completed` / `failed` / `running` / `waiting_approval`
        days: 回溯最近多少天内的记录（默认 30 天，传 0 表示不限时间）
        limit: 返回最大记录条数（默认 10，最大 50）
    """
    op_filter = _operator_filter_for(ctx.deps.ev)
    await ensure_run_record_table()
    since_ts = int(time.time()) - days * 86400 if days > 0 else 0
    rows = await GsCoderRunRecord.search_records(
        keyword=query,
        target_name=target_name,
        status=status,
        operator_id=op_filter if op_filter is not None else "",
        since_ts=since_ts,
        limit=max(1, min(limit, 50)),
    )
    if not rows:
        cond = f"query=`{query}` target=`{target_name}` status=`{status}` days={days}"
        return f"未检索到符合条件的历史编码记录（{cond}）。可放宽关键词或将 `days` 设为 0 重试。"

    lines: list[str] = [f"🔎 共找到 {len(rows)} 条匹配的编码任务记录："]
    for row in rows:
        t_str = datetime.fromtimestamp(row.updated_at).strftime("%Y-%m-%d %H:%M") if row.updated_at > 0 else "-"
        ord_s = f"#{row.kanban_ordinal}" if row.kanban_ordinal > 0 else row.task_id[:8]
        d_files = parse_dirty_files_json(row.dirty_files_json)
        deliv = f" | 交付: `{row.delivery_kind}:{row.delivery_ref[:40]}`" if row.delivery_kind else ""
        goal_brief = " ".join((row.goal or row.summary).split())[:72]
        lines.append(
            f"- `{row.record_uid}` (看板 {ord_s}, {t_str}) [{row.status}] "
            f"profile=`{row.agent_profile or '-'}` target=`{row.target_name or '-'}` "
            f"verify_ok=`{row.verify_ok}` files({len(d_files)})={d_files[:4]}{deliv}\n"
            f"  摘要：{goal_brief}"
        )

    plan_ctx = get_plan_context()
    if plan_ctx is not None and plan_ctx.agent_profile in CODER_NODE_IDS:
        lines.append(
            '\n下一步：调用 `coder_inspect_run(ref_id="<record_uid>", '
            'section="diff" | "session" | "overview")` 审阅补丁与轨迹。'
        )
    else:
        lines.append(
            "\n提示：如需深入核查会话细节与 Diff，请委派 `code_reviewer_agent` 或 `coder_agent` 并附上 `record_uid`。"
        )
    return "\n".join(lines)


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_inspect_run(
    ctx: RunContext[ToolContext],
    ref_id: str,
    section: str = "overview",
    path_filter: str = "",
    offset: int = 1,
    limit: int = 80,
) -> str:
    """查询历史或在途编码任务的详细概览、代码 Diff 补丁、完整会话轨迹或看板事件日志。

    Args:
        ctx: 工具执行上下文
        ref_id: 目标任务的 `record_uid`、Kanban `task_id`、`#ordinal` 或 `session_id`
        section: 审阅分节，可选 "overview" / "diff" / "session" / "kanban_logs"
        path_filter: 仅当 `section="diff"` 时可选按文件路径子串过滤补丁块
        offset: 分页起始行号或起始轨迹条数（从 1 开始），默认 1
        limit: 单次最多返回行数或条数，默认 80
    """
    if not ref_id.strip():
        return "错误：`ref_id` 不能为空，请先调用 `coder_search_history` 或 `coder_inspect_board` 获取任务标识。"
    return await render_run_inspection(
        ref_id=ref_id,
        section=section,
        path_filter=path_filter,
        offset=offset,
        limit=limit,
        operator_filter=_operator_filter_for(ctx.deps.ev),
    )
