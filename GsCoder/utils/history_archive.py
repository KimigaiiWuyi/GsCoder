"""GsCoder 跨会话持久化归档器：Kanban 同步、Unified Diff 归档、会话轨迹持久化与看板态势。"""

from __future__ import annotations

import os
import json
import asyncio
from typing import TypedDict
from pathlib import Path
from datetime import datetime

from gsuid_core.models import Event
from gsuid_core.ai_core.resource import AI_SESSION_LOGS_PATH, AI_SUBAGENT_LOGS_PATH
from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentTaskLog
from gsuid_core.ai_core.planning.runtime import get_plan_context
from gsuid_core.ai_core.session_registry import get_ai_session_registry
from gsuid_core.ai_core.planning.workspace import _is_inside, put_artifact

from .ledger import WorkspaceSessionState
from .resource import HISTORY_DIR, atomic_write_text_sync
from .worktree import export_workspace_patch
from ..database.models import RunRecordPatch, GsCoderRunRecord, ensure_run_record_table

_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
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
    }
)
_SCAN_SKIP_EXTS: frozenset[str] = frozenset({".pyc", ".pyo", ".pyd", ".so", ".dll", ".zip", ".patch"})
_TRACE_KINDS: frozenset[str] = frozenset(
    {"user_input", "thinking", "tool_call", "tool_return", "text_output", "error", "result"}
)


class TraceEntryRecord(TypedDict):
    seq: int
    time: str
    kind: str
    tool_name: str
    body: str


class TraceArchiveDocument(TypedDict):
    record_uid: str
    task_id: str
    session_id: str
    parent_session_id: str
    agent_profile: str
    target_name: str
    archived_at: str
    source_log_file: str
    entries: list[TraceEntryRecord]


def parse_dirty_files_json(raw: str) -> list[str]:
    if not raw.strip():
        return []
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return []
    return [str(x) for x in parsed if isinstance(x, str) and x.strip()] if isinstance(parsed, list) else []


def _fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts > 0 else "-"


async def sync_ledger_checkpoint(
    state: WorkspaceSessionState,
    *,
    ev: Event | None = None,
    status: str | None = None,
    summary: str | None = None,
    log_event: str = "",
    log_message: str = "",
) -> GsCoderRunRecord:
    """将当前 GsCoder 状态账本同步至 GsCoderRunRecord 与已存在的 Kanban 任务节点。"""
    await ensure_run_record_table()

    if ev is not None:
        if not state.operator_id and ev.user_id:
            state.operator_id = str(ev.user_id)
        if not state.parent_session_id and ev.session_id:
            state.parent_session_id = str(ev.session_id)

    lookup_tid = state.kanban_task_id or state.key
    ktask = await AIAgentTask.get_by_id(lookup_tid) if len(lookup_tid) <= 36 else None
    if ktask is not None:
        state.kanban_task_id = ktask.id
        if not state.root_task_id or state.root_task_id.startswith("adhoc_"):
            state.root_task_id = ktask.root_task_id or ktask.id
        state.goal = state.goal or ktask.goal
        state.operator_id = state.operator_id or ktask.owner_user_id
        state.parent_session_id = state.parent_session_id or ktask.session_id
        state.agent_profile = state.agent_profile or ktask.agent_profile

    if state.kanban_task_id and log_event and log_message:
        await AIAgentTaskLog.add_log(task_id=state.kanban_task_id, event_type=log_event, content=log_message[:3800])

    eff_task_id = state.kanban_task_id or state.key
    patch = RunRecordPatch(
        root_task_id=state.root_task_id or eff_task_id,
        kanban_ordinal=ktask.ordinal if ktask is not None else None,
        session_id=state.session_id or None,
        parent_session_id=state.parent_session_id or None,
        operator_id=state.operator_id or None,
        agent_profile=state.agent_profile or None,
        workspace_mode=state.mode if state.initialized else None,
        target_name=state.target_name or None,
        goal=state.goal or None,
        status=status,
        dirty_files_json=json.dumps(sorted(state.dirty_files), ensure_ascii=False) if state.initialized else None,
        verify_cmd=state.last_verify_cmd or state.verify_cmd or None,
        verify_ok=state.last_verify_ok if state.initialized else None,
        delivery_kind=state.delivery_kind or None,
        delivery_ref=state.delivery_ref or None,
        summary=summary,
    )
    row = await GsCoderRunRecord.upsert_for_task(eff_task_id, patch)
    state.record_uid = row.record_uid
    return row


def _collect_workspace_rel_files_sync(work_root: Path, explicit_dirty: set[str]) -> list[str]:
    found: set[str] = {p.strip().replace("\\", "/").lstrip("/") for p in explicit_dirty if p.strip()}
    if not work_root.is_dir() or (work_root.resolve() / ".git").exists():
        return sorted(found)
    root_res = work_root.resolve()
    for dirpath, dirnames, filenames in os.walk(str(root_res)):
        dirnames[:] = sorted(d for d in dirnames if d not in _SCAN_SKIP_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in _SCAN_SKIP_EXTS:
                continue
            try:
                if fpath.stat().st_size <= 262144:
                    found.add(fpath.resolve().relative_to(root_res).as_posix())
            except (OSError, ValueError):
                continue
    return sorted(found)


async def capture_and_archive_diff(state: WorkspaceSessionState, work_root: Path | None) -> str:
    """导出完整 Unified Diff 并归档至 data/GsCoder/history/（Kanban 任务同时登记为 patch 工件）。"""
    await ensure_run_record_table()
    eff_task_id = state.kanban_task_id or state.key
    row = await GsCoderRunRecord.get_by_task_id(eff_task_id) or await sync_ledger_checkpoint(state)
    if work_root is None or not await asyncio.to_thread(work_root.exists):
        return row.diff_archive_path

    rel_files = await asyncio.to_thread(_collect_workspace_rel_files_sync, work_root, state.dirty_files)
    patch_text, _ = await export_workspace_patch(
        work_root, base_ref=state.base_ref or "HEAD", extra_dirty_files=rel_files
    )
    if not patch_text.strip():
        return row.diff_archive_path

    diff_file = (HISTORY_DIR / f"{row.record_uid}.diff").resolve()
    await asyncio.to_thread(atomic_write_text_sync, diff_file, patch_text)
    plan_ctx = get_plan_context()
    if plan_ctx is not None and plan_ctx.root_task_id and not plan_ctx.root_task_id.startswith("adhoc"):
        await put_artifact(
            payload=patch_text,
            summary=f"GsCoder patch {row.record_uid} ({state.target_name or state.mode})",
            mime="text/plain",
            artifact_kind="patch",
            plan_ctx=plan_ctx,
        )
    updated = await GsCoderRunRecord.upsert_for_task(
        eff_task_id,
        RunRecordPatch(
            dirty_files_json=json.dumps(rel_files, ensure_ascii=False),
            diff_archive_path=str(diff_file),
        ),
    )
    return updated.diff_archive_path


def _locate_session_log_sync(session_id: str) -> Path | None:
    """定位子代理 session_log：匹配 AISessionLogger 真实前缀 `{safe_sid}_*.json` 及兼容中缀。"""
    if not session_id:
        return None
    live_agent = get_ai_session_registry().get_ai_session(session_id)
    if live_agent is not None:
        log_path = live_agent._session_logger._file_path
        if isinstance(log_path, Path) and log_path.is_file():
            return log_path.resolve()

    safe_sid = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in session_id)[:80]
    seen: dict[Path, float] = {}
    for log_dir in (AI_SUBAGENT_LOGS_PATH, AI_SESSION_LOGS_PATH):
        if not log_dir.is_dir():
            continue
        for pat in (f"{safe_sid}_*.json", f"*_{safe_sid}*.json"):
            for item in log_dir.glob(pat):
                if not item.is_file():
                    continue
                try:
                    res = item.resolve()
                    seen[res] = item.stat().st_mtime
                except OSError:
                    continue
    if not seen:
        return None
    return max(seen.items(), key=lambda pair: pair[1])[0]


def _trim_str(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[:cap] + f" …[总长 {len(text)} 字]"


def _extract_trace_entries_from_log_sync(log_file: Path) -> list[TraceEntryRecord]:
    try:
        raw: object = json.loads(log_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or "entries" not in raw or not isinstance(raw["entries"], list):
        return []

    records: list[TraceEntryRecord] = []
    for item in raw["entries"]:
        if not isinstance(item, dict) or "type" not in item:
            continue
        etype = str(item["type"])
        if etype not in _TRACE_KINDS:
            continue
        ts_val = item["timestamp"] if "timestamp" in item else 0.0
        ts_f = float(ts_val) if isinstance(ts_val, (int, float)) else 0.0
        t_str = datetime.fromtimestamp(ts_f).strftime("%H:%M:%S") if ts_f > 0 else "-"
        data = item["data"] if ("data" in item and isinstance(item["data"], dict)) else {}

        t_name = str(data["tool_name"]) if etype in ("tool_call", "tool_return") and "tool_name" in data else ""
        if etype in ("user_input", "thinking", "text_output"):
            body = _trim_str(str(data["content"]) if "content" in data else "", 1600 if etype == "user_input" else 1000)
        elif etype == "tool_call":
            body = _trim_str(str(data["args"]) if "args" in data else "", 1200)
        elif etype == "tool_return":
            body = _trim_str(str(data["content"]) if "content" in data else "", 1600)
        elif etype == "error":
            err_t = str(data["error_type"]) if "error_type" in data else "Error"
            body = f"[{err_t}] {str(data['message']) if 'message' in data else ''}"[:1200]
        else:
            body = _trim_str(str(data["output"]) if "output" in data else "", 1600)
        records.append(TraceEntryRecord(seq=len(records) + 1, time=t_str, kind=etype, tool_name=t_name, body=body))
    return records


def _build_synthetic_trace_entries(state: WorkspaceSessionState, result_text: str) -> list[TraceEntryRecord]:
    now_str = datetime.now().strftime("%H:%M:%S")
    rows: list[tuple[str, str, str]] = []
    if state.goal:
        rows.append(("user_input", "", state.goal[:1600]))
    rows.append(
        (
            "tool_call",
            "workspace_summary",
            f"mode={state.mode}, target={state.target_name or '-'}, dirty={sorted(state.dirty_files)}",
        )
    )
    if state.last_verify_cmd or state.verify_cmd:
        rows.append(
            (
                "tool_return",
                "coder_shell",
                f"verify_cmd={state.last_verify_cmd or state.verify_cmd}, verify_ok={state.last_verify_ok}",
            )
        )
    if state.delivery_kind or result_text:
        rows.append(("result", state.delivery_kind, (result_text or state.delivery_ref)[:1600]))
    return [TraceEntryRecord(seq=i, time=now_str, kind=k, tool_name=tn, body=b) for i, (k, tn, b) in enumerate(rows, 1)]


async def capture_and_archive_session_trace(state: WorkspaceSessionState, *, result_text: str = "") -> tuple[str, str]:
    """定位子代理 session_log 并生成跨 8 天保留期的永久 .trace.json 轨迹归档。"""
    await ensure_run_record_table()
    eff_task_id = state.kanban_task_id or state.key
    row = await GsCoderRunRecord.get_by_task_id(eff_task_id) or await sync_ledger_checkpoint(state)
    sid = state.session_id or row.session_id
    log_path = await asyncio.to_thread(_locate_session_log_sync, sid)
    entries = await asyncio.to_thread(_extract_trace_entries_from_log_sync, log_path) if log_path is not None else []
    if not entries:
        entries = _build_synthetic_trace_entries(state, result_text)

    doc = TraceArchiveDocument(
        record_uid=row.record_uid,
        task_id=eff_task_id,
        session_id=sid,
        parent_session_id=state.parent_session_id or row.parent_session_id,
        agent_profile=state.agent_profile or row.agent_profile,
        target_name=state.target_name or row.target_name,
        archived_at=datetime.now().isoformat(timespec="seconds"),
        source_log_file=str(log_path) if log_path is not None else "",
        entries=entries,
    )
    trace_file = (HISTORY_DIR / f"{row.record_uid}.trace.json").resolve()
    await asyncio.to_thread(atomic_write_text_sync, trace_file, json.dumps(doc, ensure_ascii=False, indent=2))
    updated = await GsCoderRunRecord.upsert_for_task(
        eff_task_id,
        RunRecordPatch(
            session_log_path=str(log_path) if log_path is not None else (row.session_log_path or None),
            trace_archive_path=str(trace_file),
            summary=result_text[:4000] if result_text.strip() else None,
        ),
    )
    return updated.session_log_path, updated.trace_archive_path


async def render_board_view(
    *,
    current_task_id: str = "",
    current_target: str = "",
    current_dirty: set[str] | None = None,
    view: str = "overview",
    limit: int = 12,
    compact_for_init: bool = False,
    operator_filter: str | None = None,
) -> str:
    """渲染实时编码看板态势：续作断点、并发冲突、在途/排队任务与近期历史。"""
    await ensure_run_record_table()
    norm_view = view.strip().lower() or "overview"
    eff_limit = max(1, min(limit, 40))

    raw_live = await AIAgentTask.list_by_status("running", "waiting_approval", "pending", "paused")
    kanban_live = (
        [kt for kt in raw_live if kt.owner_user_id == operator_filter] if operator_filter is not None else raw_live
    )
    active_runs = await GsCoderRunRecord.list_active(
        exclude_task_id=current_task_id,
        operator_id=operator_filter or "",
        limit=30,
    )
    run_by_tid = {r.task_id: r for r in active_runs}
    self_prev = await GsCoderRunRecord.get_by_task_id(current_task_id) if current_task_id else None
    if self_prev is not None and operator_filter is not None and self_prev.operator_id != operator_filter:
        self_prev = None
    sections: list[str] = []

    if self_prev is not None:
        prev_dirty = parse_dirty_files_json(self_prev.dirty_files_json)
        if prev_dirty or self_prev.verify_ok or self_prev.delivery_kind:
            sections.append(
                f"🔄 【当前任务断点续作】`{self_prev.record_uid}` | 目标 `{self_prev.target_name or '-'}` "
                f"| 已改：{prev_dirty[:8]} | verify_ok={self_prev.verify_ok} (`{self_prev.verify_cmd or '-'}`)\n"
                "- 若工作区改动已就绪且验证通过，请核对后直接继续剩余交付步骤。"
            )

    conflicts: list[str] = []
    cur_dirty_set = current_dirty if current_dirty is not None else set()
    for other in active_runs:
        other_dirty = set(parse_dirty_files_json(other.dirty_files_json))
        same_target = bool(current_target and other.target_name and current_target.lower() == other.target_name.lower())
        overlap = sorted(cur_dirty_set & other_dirty)
        if same_target or overlap:
            ord_tag = f"#{other.kanban_ordinal}" if other.kanban_ordinal > 0 else other.task_id[:8]
            detail = f"重叠脏文件：{overlap[:6]}" if overlap else f"其脏文件：{sorted(other_dirty)[:6]}"
            conflicts.append(
                f"- ⚠️ `{ord_tag}` (`{other.record_uid}`, {other.status}) "
                f"正在操作 `{other.target_name or '-'}`，{detail}"
            )
    if conflicts:
        sections.append("🚨 【多任务并发冲突预警】\n" + "\n".join(conflicts))

    if norm_view in ("overview", "active", "all"):
        active_lines: list[str] = []
        seen_tids: set[str] = set()
        for kt in kanban_live:
            if kt.id == current_task_id or kt.status not in ("running", "waiting_approval"):
                continue
            seen_tids.add(kt.id)
            rec = run_by_tid[kt.id] if kt.id in run_by_tid else None
            ord_s = f"#{kt.ordinal}" if kt.ordinal > 0 else kt.id[:8]
            extra = ""
            if rec is not None:
                d_prev = parse_dirty_files_json(rec.dirty_files_json)[:5]
                extra = f" | ref=`{rec.record_uid}` target=`{rec.target_name or '-'}` dirty={d_prev}"
            goal_brief = " ".join((kt.display_name or kt.goal).split())[:56]
            active_lines.append(f"- [{kt.status}] {ord_s} ({kt.agent_profile or 'root'})：{goal_brief}{extra}")
        for rec in active_runs:
            if rec.task_id in seen_tids:
                continue
            ord_s = f"#{rec.kanban_ordinal}" if rec.kanban_ordinal > 0 else rec.task_id[:8]
            d_prev = parse_dirty_files_json(rec.dirty_files_json)[:5]
            goal_brief = " ".join(rec.goal.split())[:56]
            active_lines.append(
                f"- [{rec.status}] {ord_s} ({rec.agent_profile or 'coder'})：{goal_brief} "
                f"| ref=`{rec.record_uid}` target=`{rec.target_name or '-'}` dirty={d_prev}"
            )
        if active_lines:
            sections.append("🟢 【在途 / 待审批任务】\n" + "\n".join(active_lines[:eff_limit]))
        elif not compact_for_init:
            sections.append("🟢 【在途 / 待审批任务】当前无其它在途任务。")

    if norm_view in ("overview", "queued", "all"):
        queued_lines: list[str] = []
        for kt in kanban_live:
            if kt.id == current_task_id or kt.status not in ("pending", "paused"):
                continue
            ord_s = f"#{kt.ordinal}" if kt.ordinal > 0 else kt.id[:8]
            kind_s = "子任务" if kt.node_kind == "subtask" else "根任务"
            deps = [str(d)[:8] for d in kt.dependency_task_ids] if isinstance(kt.dependency_task_ids, list) else []
            dep_note = f" (依赖: {deps})" if deps else ""
            queued_lines.append(
                f"- [{kt.status}/{kind_s}] {ord_s} ({kt.agent_profile or '待派发'}){dep_note}："
                f"{' '.join((kt.display_name or kt.goal).split())[:60]}"
            )
        if queued_lines:
            sections.append("⏳ 【排队 / 计划任务】\n" + "\n".join(queued_lines[:eff_limit]))
        elif not compact_for_init:
            sections.append("⏳ 【排队 / 计划任务】当前无排队待执行任务。")

    if norm_view in ("overview", "recent", "all"):
        rec_cap = min(eff_limit, 5) if compact_for_init else eff_limit
        recent_lines: list[str] = []
        for r in await GsCoderRunRecord.search_records(operator_id=operator_filter or "", limit=rec_cap + 5):
            if r.task_id == current_task_id or r.status in ("running", "waiting_approval"):
                continue
            ord_s = f"#{r.kanban_ordinal}" if r.kanban_ordinal > 0 else r.task_id[:8]
            deliv = f" -> `{r.delivery_kind}:{r.delivery_ref[:36]}`" if r.delivery_kind else ""
            recent_lines.append(
                f"- `{r.record_uid}` ({ord_s}, {_fmt_ts(r.updated_at)}) [{r.status}] "
                f"target=`{r.target_name or '-'}` files={len(parse_dirty_files_json(r.dirty_files_json))} "
                f"verify={r.verify_ok}{deliv} | {' '.join((r.summary or r.goal).split())[:52]}"
            )
            if len(recent_lines) >= rec_cap:
                break
        if recent_lines:
            sections.append("📜 【近期历史变更（可用 `coder_inspect_run` 查详情）】\n" + "\n".join(recent_lines))
        elif not compact_for_init:
            sections.append("📜 【近期历史变更】暂无历史归档。")

    return "\n\n".join(sections) if sections else "【编码看板态势】当前无其它在途任务或历史归档。"


def _filter_diff_by_path(diff_text: str, path_filter: str) -> str:
    needle = path_filter.strip().replace("\\", "/").lower()
    if not needle:
        return diff_text
    blocks: list[str] = []
    cur: list[str] = []
    header = ""
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if cur and needle in header.lower():
                blocks.append("".join(cur))
            cur, header = [line], line
        else:
            if not cur:
                header = line
            cur.append(line)
    if cur and needle in header.lower():
        blocks.append("".join(cur))
    return "".join(blocks)


def _is_trusted_archive_file(fpath: Path) -> bool:
    res = fpath.resolve()
    return (
        _is_inside(res, HISTORY_DIR.resolve())
        or _is_inside(res, AI_SESSION_LOGS_PATH.resolve())
        or _is_inside(res, AI_SUBAGENT_LOGS_PATH.resolve())
    )


def _load_session_entries_sync(session_log_path: str, trace_archive_path: str) -> tuple[list[TraceEntryRecord], str]:
    if session_log_path:
        lp = Path(session_log_path)
        if lp.is_file() and _is_trusted_archive_file(lp):
            live_entries = _extract_trace_entries_from_log_sync(lp)
            if live_entries:
                return live_entries, f"原始子代理日志 (`{lp.name}`)"
    if trace_archive_path:
        tp = Path(trace_archive_path)
        if tp.is_file() and _is_trusted_archive_file(tp):
            try:
                raw: object = json.loads(tp.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict) and "entries" in raw and isinstance(raw["entries"], list):
                archived = [
                    TraceEntryRecord(
                        seq=int(it["seq"]) if ("seq" in it and isinstance(it["seq"], int)) else idx,
                        time=str(it["time"]) if "time" in it else "-",
                        kind=str(it["kind"]) if "kind" in it else "event",
                        tool_name=str(it["tool_name"]) if "tool_name" in it else "",
                        body=str(it["body"]) if "body" in it else "",
                    )
                    for idx, it in enumerate(raw["entries"], start=1)
                    if isinstance(it, dict)
                ]
                if archived:
                    return archived, f"永久轨迹归档 (`{tp.name}`)"
    return [], "未找到会话日志或轨迹归档"


async def render_run_inspection(
    ref_id: str,
    *,
    section: str = "overview",
    path_filter: str = "",
    offset: int = 1,
    limit: int = 80,
    operator_filter: str | None = None,
) -> str:
    """按 record_uid / task_id / #ordinal / session_id 审阅概览、Diff、会话轨迹或看板日志。"""
    await ensure_run_record_table()
    rec = await GsCoderRunRecord.resolve_by_ref(ref_id)
    norm_sec = section.strip().lower() or "overview"
    start, page_len = max(1, offset), max(1, min(limit, 300))

    if rec is None:
        kt = await AIAgentTask.get_by_id(ref_id.strip())
        if kt is None:
            return f"未找到匹配 `{ref_id}` 的编码记录或 Kanban 任务，请先调用 `coder_search_history` 查询。"
        if operator_filter is not None and kt.owner_user_id != operator_filter:
            return "⛔ 权限隔离：无权查看其他用户的编码任务记录。"
        logs = await AIAgentTaskLog.get_for_task(kt.id, limit=page_len)
        log_lines = [f"- [{lg.timestamp.strftime('%Y-%m-%d %H:%M:%S')}] ({lg.event_type}) {lg.content}" for lg in logs]
        return (
            f"【Kanban 任务 #{kt.ordinal}】task_id=`{kt.id}` | profile=`{kt.agent_profile}` | status=`{kt.status}`\n"
            f"- goal: {kt.goal[:600]}" + ("\n【看板日志】\n" + "\n".join(log_lines) if log_lines else "")
        )

    if operator_filter is not None and rec.operator_id != operator_filter:
        return "⛔ 权限隔离：无权查看其他用户的编码任务记录。"

    dirty_list = parse_dirty_files_json(rec.dirty_files_json)
    ord_label = f"#{rec.kanban_ordinal}" if rec.kanban_ordinal > 0 else "-"

    if norm_sec == "overview":
        has_diff = bool(rec.diff_archive_path and await asyncio.to_thread(Path(rec.diff_archive_path).is_file))
        has_live = bool(rec.session_log_path and await asyncio.to_thread(Path(rec.session_log_path).is_file))
        has_trace = bool(rec.trace_archive_path and await asyncio.to_thread(Path(rec.trace_archive_path).is_file))
        return (
            f"📋 【编码任务 `{rec.record_uid}`】看板 `{ord_label}` (task=`{rec.task_id}`, root=`{rec.root_task_id}`)\n"
            f"- 画像 `{rec.agent_profile or '-'}` | 模式 `{rec.workspace_mode}` "
            f"| 状态 `{rec.status}` | 目标 `{rec.target_name or '-'}`\n"
            f"- 时间：`{_fmt_ts(rec.created_at)}` -> `{_fmt_ts(rec.updated_at)}` | 会话 `{rec.session_id or '-'}`\n"
            f"- 验证：`verify_ok={rec.verify_ok}` (`{rec.verify_cmd or '-'}`) "
            f"| 交付 `{rec.delivery_kind or '无'}` -> `{rec.delivery_ref or '-'}`\n"
            f"- 归档：Diff=`{has_diff}` | SessionLog=`{has_live}` "
            f"| Trace=`{has_trace}` | 涉及文件({len(dirty_list)})：{dirty_list[:40]}\n"
            f"- 需求：\n{rec.goal[:1200]}\n"
            + (f"- 摘要：\n{rec.summary[:1200]}\n" if rec.summary else "")
            + '提示：传 `section="diff"` / `"session"` / `"kanban_logs"` 查看详情。'
        )

    if norm_sec == "diff":
        if not rec.diff_archive_path:
            return f"任务 `{rec.record_uid}` 未归档代码 Diff（涉及文件：{dirty_list}）。"
        dp = Path(rec.diff_archive_path)
        if not _is_trusted_archive_file(dp) or not await asyncio.to_thread(dp.is_file):
            return f"任务 `{rec.record_uid}` 的 Diff 归档不存在或不可访问。"
        raw_diff = await asyncio.to_thread(dp.read_text, "utf-8", "replace")
        filtered = _filter_diff_by_path(raw_diff, path_filter) if path_filter.strip() else raw_diff
        if not filtered.strip():
            return f"任务 `{rec.record_uid}` 的 Diff 未匹配 `{path_filter}`（已记录文件：{dirty_list}）。"
        all_lines = filtered.splitlines()
        if start > len(all_lines):
            return f"起始行 offset={start} 超出 Diff 总行数 {len(all_lines)}。"
        end = min(len(all_lines), start + page_len - 1)
        body = "\n".join(f"{n:5d} | {all_lines[n - 1]}" for n in range(start, end + 1))
        if len(body) > 3500:
            body = body[:3500] + "\n…[单页已截断，请调小 limit 或推进 offset]"
        more = f"\n[尚余 {len(all_lines) - end} 行，请传 offset={end + 1}]" if end < len(all_lines) else ""
        return f"🧩 【`{rec.record_uid}` Diff · 第 {start}–{end} / {len(all_lines)} 行】\n{body}{more}"

    if norm_sec == "session":
        entries, src_label = await asyncio.to_thread(
            _load_session_entries_sync, rec.session_log_path, rec.trace_archive_path
        )
        if not entries:
            return f"任务 `{rec.record_uid}` 暂无会话轨迹（{src_label}）。"
        if start > len(entries):
            return f"起始条目 offset={start} 超出总条数 {len(entries)}。"
        end = min(len(entries), start + min(page_len, 25) - 1)
        lines = [f"🔍 【`{rec.record_uid}` 会话轨迹 · 第 {start}–{end} / {len(entries)} 条 | {src_label}】"]
        used, actual_end = len(lines[0]), start - 1
        for it in entries[start - 1 : end]:
            tag = f"{it['kind']}:{it['tool_name']}" if it["tool_name"] else it["kind"]
            snip = it["body"][:700] + (" …[截断]" if len(it["body"]) > 700 else "")
            block = f"[{it['seq']:03d} {it['time']} {tag}]\n{snip}"
            if actual_end >= start and used + len(block) + 2 > 3500:
                break
            lines.append(block)
            used += len(block) + 2
            actual_end = it["seq"]
        if actual_end < len(entries):
            lines.append(f"[尚余 {len(entries) - actual_end} 条，请传 offset={actual_end + 1}]")
        return "\n\n".join(lines)

    if norm_sec == "kanban_logs":
        logs = await AIAgentTaskLog.get_for_task(rec.task_id, limit=200)
        if not logs:
            return f"任务 `{rec.record_uid}` 暂无 Kanban 事件日志。"
        if start > len(logs):
            return f"offset={start} 超出日志总条数 {len(logs)}。"
        end = min(len(logs), start + page_len - 1)
        out = [f"🗂️ 【`{rec.record_uid}` Kanban 日志 · 第 {start}–{end} / {len(logs)} 条】"]
        for idx in range(start, end + 1):
            lg = logs[idx - 1]
            ts_s = lg.timestamp.strftime("%Y-%m-%d %H:%M:%S")
            out.append(f"{idx:03d}. [{ts_s}] `{lg.event_type}`: {lg.content[:400]}")
        return "\n".join(out)

    return f"错误：不支持的 `section` `{section}`，可选 `overview` / `diff` / `session` / `kanban_logs`。"
