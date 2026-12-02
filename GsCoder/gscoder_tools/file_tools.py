"""GsCoder 文件读取、精确替换编辑与原子安全写入工具（OOM 大小守卫 + 严格 UTF-8 + 乐观锁账本）。"""

from __future__ import annotations

import json
import asyncio
import difflib
import hashlib
from typing import TypedDict
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.workspace import _is_inside, sync_workspace_file

from .common import is_reviewer_context, visible_to_coder_nodes, ensure_session_workspace
from ..utils.ledger import WorkspaceSessionState, get_or_create_ledger
from ..utils.resource import atomic_write_bytes_sync
from ..utils.permissions import (
    HOST_PREFIX,
    AccessDecision,
    gate_or_run_once,
    get_ceiling_root,
    resolve_coder_path,
    check_coder_operator,
    evaluate_read_access,
    evaluate_write_access,
    format_rel_to_ceiling,
    record_coder_violation,
)
from ..utils.repo_context import discover_subdir_instruction_sync
from ..gscoder_config.config import get_int_cfg
from ..utils.history_archive import sync_ledger_checkpoint

_MAX_READ_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB 硬上限，防大文件全量读入导致 OOM


class EditReplacement(TypedDict):
    old_text: str
    new_text: str


def _stat_size_mtime_sync(target: Path) -> tuple[int, int] | None:
    try:
        st = target.stat()
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def _closest_snippet_hint(lines: list[str], needle: str) -> str:
    needle_lines = needle.splitlines()
    win = max(1, min(len(needle_lines), len(lines)))
    if not lines:
        return "（目标文件当前为空）"
    best_ratio, best_start = 0.0, 0
    step = 1 if len(lines) <= 800 else max(1, win // 2)
    target_norm = "\n".join(ln.strip() for ln in needle_lines)
    for start in range(0, max(1, len(lines) - win + 1), step):
        cand_norm = "\n".join(ln.strip() for ln in lines[start : start + win])
        ratio = difflib.SequenceMatcher(None, target_norm, cand_norm).quick_ratio()
        if ratio > best_ratio:
            best_ratio, best_start = ratio, start
    if best_ratio < 0.35:
        return "（文件中未发现相似片段，请调用 `coder_grep` 或 `coder_read_file` 重新核实）"
    preview = "\n".join(
        f"{idx + 1:5d} | {lines[idx]}" for idx in range(max(0, best_start - 2), min(len(lines), best_start + win + 2))
    )
    return (
        f"最相近片段位于第 {best_start + 1}–{min(len(lines), best_start + win)} 行"
        f"（相似度 {best_ratio:.0%}）：\n{preview}"
    )


def _apply_single_replacement(content: str, old_text: str, new_text: str, label: str) -> tuple[str | None, str]:
    if not old_text:
        return None, f"{label}：`old_text` 不能为空（新建文件请用 `coder_write_file`）"
    if old_text == new_text:
        return None, f"{label}：`old_text` 与 `new_text` 完全相同，无需替换"

    use_crlf = "\r\n" in content and "\r\n" not in old_text
    eff_old = old_text.replace("\n", "\r\n") if use_crlf else old_text
    eff_new = new_text.replace("\n", "\r\n") if (use_crlf and "\r\n" not in new_text) else new_text
    count = content.count(eff_old)
    if count == 0:
        return None, f"{label}：未找到精确匹配的 `old_text`。\n{_closest_snippet_hint(content.splitlines(), old_text)}"
    if count > 1:
        hit_lines: list[int] = []
        pos = 0
        while (idx := content.find(eff_old, pos)) != -1:
            hit_lines.append(content.count("\n", 0, idx) + 1)
            pos = idx + len(eff_old)
        return None, f"{label}：`old_text` 匹配了 {count} 次（行号：{hit_lines}），请补充更多上下文以唯一匹配。"
    return content.replace(eff_old, eff_new, 1), ""


def _parse_replacements(old_text: str, new_text: str, replacements_json: str) -> tuple[list[EditReplacement], str]:
    if replacements_json.strip():
        try:
            parsed: object = json.loads(replacements_json)
        except ValueError as exc:
            return [], f"`replacements_json` 不是合法 JSON：{exc}"
        if not isinstance(parsed, list) or not parsed:
            return [], '`replacements_json` 必须是非空数组 `[{"old_text": "...", "new_text": "..."}]`'
        items: list[EditReplacement] = []
        for idx, entry in enumerate(parsed, start=1):
            if not isinstance(entry, dict) or "old_text" not in entry or "new_text" not in entry:
                return [], f"`replacements_json` 第 {idx} 项缺少 `old_text` 或 `new_text`"
            ot, nt = entry["old_text"], entry["new_text"]
            if not isinstance(ot, str) or not isinstance(nt, str):
                return [], f"`replacements_json` 第 {idx} 项字段必须为字符串"
            items.append(EditReplacement(old_text=ot, new_text=nt))
        return items, ""
    if not old_text:
        return [], "请提供 `old_text` 与 `new_text`，或提供 `replacements_json` 批量替换列表"
    return [EditReplacement(old_text=old_text, new_text=new_text)], ""


async def _write_and_sync_file(
    state: WorkspaceSessionState,
    art_root: Path,
    ws_root: Path,
    resolved_path: Path,
    new_bytes: bytes,
    ceiling: Path,
) -> str:
    await asyncio.to_thread(atomic_write_bytes_sync, resolved_path, new_bytes)
    in_ws = _is_inside(resolved_path, ws_root)
    if in_ws and state.key != "adhoc_default" and state.root_task_id:
        await sync_workspace_file(
            resolved_path,
            artifact_root=art_root,
            root_task_id=state.root_task_id,
            task_id=state.kanban_task_id or state.key,
            agent_profile=state.agent_profile or "coder_agent",
            synced_mtimes=state.synced_mtimes,
        )
    after_meta = await asyncio.to_thread(_stat_size_mtime_sync, resolved_path)
    rel_record = (
        resolved_path.relative_to(ws_root).as_posix()
        if in_ws
        else f"{HOST_PREFIX}/{format_rel_to_ceiling(resolved_path, ceiling)}"
    )
    state.mark_dirty(rel_record, resolved_path, new_bytes, after_meta[1] if after_meta is not None else 0)
    return rel_record


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_read_file(
    ctx: RunContext[ToolContext],
    path: str,
    offset: int = 1,
    limit: int = 120,
) -> str:
    """分页读取工作区或 `gsuid_core` 根层级下的代码/文档文件（含 2MB 体积保护与乐观锁快照）。

    Args:
        ctx: 工具执行上下文
        path: 工作区相对路径，或 `@host/<路径>`
        offset: 起始行号（从 1 开始计数），默认 1
        limit: 本次最多读取行数（默认 120，上限 4000）
    """
    if not path.strip():
        return "错误：`path` 不能为空"
    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    _, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    resolved_path = resolve_coder_path(path, ws_root, for_write=False, ceiling=ceiling, is_master=caller_is_master)
    verdict = evaluate_read_access(resolved_path, ws_root, raw_path=path, ceiling=ceiling, is_master=caller_is_master)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason
    if blocked := state.check_read_explore_limit(is_reviewer=is_reviewer_context()):
        return blocked

    async def _do_read() -> str:
        if await asyncio.to_thread(resolved_path.is_dir):
            return f"错误：`{path}` 是目录而非文件，请改用 `coder_list_files`"
        meta = await asyncio.to_thread(_stat_size_mtime_sync, resolved_path)
        if meta is None:
            return f"错误：文件不存在 `{path}`"
        f_size, mtime_ns = meta
        if f_size > _MAX_READ_FILE_BYTES:
            return f"错误：文件 `{path}` 超过 2MB 上限（{f_size} 字节），请改用 `coder_grep` 定位。"
        try:
            raw_bytes = await asyncio.to_thread(resolved_path.read_bytes)
        except OSError as exc:
            return f"错误：读取 `{path}` 失败：{exc}"

        state.record_read(resolved_path, raw_bytes, mtime_ns)
        if b"\x00" in raw_bytes[:2048]:
            return f"二进制文件 `{path}`（大小 {len(raw_bytes)} 字节，前 32 字节 hex: {raw_bytes[:32].hex()}）"

        all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        total = len(all_lines)
        if total == 0:
            return f"文件 `{path}` 为空（0 行，0 字节）。"
        start_line = max(1, offset)
        if start_line > total:
            return f"错误：请求起始行 offset={start_line} 超出文件总行数 {total}（`{path}`）。"

        eff_limit = max(1, min(limit, 4000))
        char_cap = get_int_cfg("max_read_chars", 3600)
        rendered: list[str] = []
        used_chars = 0
        last_shown = start_line - 1
        for line_no in range(start_line, min(total, start_line + eff_limit - 1) + 1):
            raw_ln = all_lines[line_no - 1]
            if len(raw_ln) > 4000:
                raw_ln = raw_ln[:4000] + f" …[单行总长 {len(raw_ln)} 字符已截断]"
            formatted = f"{line_no:5d} | {raw_ln}"
            if rendered and used_chars + len(formatted) + 1 > char_cap:
                break
            rendered.append(formatted)
            used_chars += len(formatted) + 1
            last_shown = line_no

        footer = (
            f"\n[尚余 {total - last_shown} 行未展示，继续阅读请传 offset={last_shown + 1}]"
            if last_shown < total
            else ""
        )
        body = f"[{path} · 第 {start_line}–{last_shown} 行 / 共 {total} 行]\n" + "\n".join(rendered) + footer
        sub_note = ""
        reviewer = is_reviewer_context()
        if not reviewer and _is_inside(resolved_path, ws_root):
            raw_sub = await asyncio.to_thread(
                discover_subdir_instruction_sync, ws_root, resolved_path, state.seen_agent_md_dirs
            )
            budget = max(0, 3850 - len(body))
            if raw_sub and budget >= 200:
                sub_note = raw_sub if len(raw_sub) <= budget else raw_sub[: budget - 20] + "\n…[已截断]"
        return body + sub_note + state.note_read_op(is_reviewer=reviewer)

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(resolved_path, ceiling)
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_read_file",
            target_desc=f"read:{resolved_path}",
            title=f"申请单次读取受限数据文件 {rel_disp}",
            effect=f"读取文件 `{rel_disp}`（第 {offset} 行起）",
            run_once=_do_read,
        )
    return await _do_read()


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_write_file(
    ctx: RunContext[ToolContext],
    path: str,
    content: str,
) -> str:
    """新建文件或在已读前提下完整覆写文件（裸相对路径仅写工作区，写宿主文件须显式传 `@host/`）。

    Args:
        ctx: 工具执行上下文
        path: 相对于当前工作区的文件路径（或显式 `@host/<路径>`）
        content: 完整文件文本内容（UTF-8）
    """
    if is_reviewer_context():
        return "错误：代码审查代理为只读模式，禁止调用 `coder_write_file`。"
    if not path.strip():
        return "错误：`path` 不能为空"

    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    art_root, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    resolved_path = resolve_coder_path(path, ws_root, for_write=True, ceiling=ceiling, is_master=caller_is_master)
    verdict = evaluate_write_access(resolved_path, ws_root, raw_path=path, ceiling=ceiling, is_master=caller_is_master)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    async def _do_write() -> str:
        try:
            async with state.lock_for(resolved_path):
                existed = await asyncio.to_thread(resolved_path.exists)
                if existed:
                    meta = await asyncio.to_thread(_stat_size_mtime_sync, resolved_path)
                    if meta is not None and meta[0] > _MAX_READ_FILE_BYTES:
                        return f"错误：已有文件 `{path}` 超过 2MB 上限，禁止直接全量覆写。"
                    cur_bytes = await asyncio.to_thread(resolved_path.read_bytes)
                    if cur_bytes and meta is not None:
                        stale_err = state.check_stale_before_edit(resolved_path, cur_bytes, meta[1])
                        if stale_err:
                            return f"错误：{stale_err}（局部改动优先使用 `coder_edit_file`）"
                new_bytes = content.encode("utf-8")
                await _write_and_sync_file(state, art_root, ws_root, resolved_path, new_bytes, ceiling)
        except OSError as exc:
            return f"错误：写入 `{path}` 失败：{exc}"

        await sync_ledger_checkpoint(state, ev=ctx.deps.ev, status="running")
        return (
            f"✅ {'已覆写' if existed else '已新建'} `{path}`（{len(content.splitlines())} 行，{len(new_bytes)} 字节）"
        )

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(resolved_path, ceiling)
        sig = hashlib.sha256(content.encode("utf-8")).hexdigest()[:10]
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_write_file",
            target_desc=f"write:{resolved_path}:{sig}",
            title=f"申请单次写入工作区外文件 {rel_disp}",
            effect=f"写入文件 `{rel_disp}`（{len(content)} 字符）",
            run_once=_do_write,
        )
    return await _do_write()


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_edit_file(
    ctx: RunContext[ToolContext],
    path: str,
    old_text: str = "",
    new_text: str = "",
    replacements_json: str = "",
) -> str:
    """对已读取的 UTF-8 文件做精确唯一替换（裸相对路径严格限定在工作区内，修改宿主文件须显式写 `@host/`）。

    Args:
        ctx: 工具执行上下文
        path: 工作区相对路径或显式 `@host/<路径>`
        old_text: 单处修改时要替换的原文本片段（必须在文件中精确唯一出现 1 次）
        new_text: 单处修改时替换后的新文本片段（传空串表示删除该片段）
        replacements_json: 多处原子修改时的 JSON 数组字符串，元素为 {"old_text": "...", "new_text": "..."}
    """
    if is_reviewer_context():
        return "错误：代码审查代理为只读模式，禁止调用 `coder_edit_file`。"
    if not path.strip():
        return "错误：`path` 不能为空"

    edits, parse_err = _parse_replacements(old_text, new_text, replacements_json)
    if parse_err:
        return f"错误：{parse_err}"

    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    art_root, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    resolved_path = resolve_coder_path(path, ws_root, for_write=True, ceiling=ceiling, is_master=caller_is_master)
    verdict = evaluate_write_access(resolved_path, ws_root, raw_path=path, ceiling=ceiling, is_master=caller_is_master)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    async def _do_edit() -> str:
        async with state.lock_for(resolved_path):
            meta = await asyncio.to_thread(_stat_size_mtime_sync, resolved_path)
            if meta is None:
                hint = (
                    f"（若意在修改宿主机文件，请显式传 `{HOST_PREFIX}/{path.strip().lstrip('/')}`）"
                    if not path.strip().startswith(HOST_PREFIX)
                    else ""
                )
                return f"错误：工作区文件 `{path}` 不存在，新建请用 `coder_write_file`{hint}。"
            f_size, orig_mtime = meta
            if f_size > _MAX_READ_FILE_BYTES:
                return f"错误：文件 `{path}` 超过 2MB 上限，拒绝加载修改。"

            try:
                orig_bytes = await asyncio.to_thread(resolved_path.read_bytes)
            except OSError as exc:
                return f"错误：读取 `{path}` 失败：{exc}"

            stale_err = state.check_stale_before_edit(resolved_path, orig_bytes, orig_mtime)
            if stale_err:
                return f"错误：{stale_err}"

            try:
                orig_text = orig_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return f"错误：文件 `{path}` 非有效 UTF-8 编码，拒绝替换编辑以免破坏原始字符集。"

            working = orig_text
            for idx, item in enumerate(edits, start=1):
                updated, err = _apply_single_replacement(
                    working, item["old_text"], item["new_text"], f"第 {idx}/{len(edits)} 处替换"
                )
                if updated is None:
                    return f"错误（未写入任何改动）：{err}"
                working = updated

            try:
                await _write_and_sync_file(state, art_root, ws_root, resolved_path, working.encode("utf-8"), ceiling)
            except OSError as exc:
                return f"错误：写入 `{path}` 失败：{exc}"

        await sync_ledger_checkpoint(state, ev=ctx.deps.ev, status="running")
        diff_lines = list(
            difflib.unified_diff(
                orig_text.splitlines(), working.splitlines(), fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=2
            )
        )
        preview = "\n".join(diff_lines[:80])
        if len(diff_lines) > 80:
            preview += f"\n…[diff 其余 {len(diff_lines) - 80} 行已省略]"
        return f"✅ 已更新 `{path}`（应用 {len(edits)} 处替换）：\n```diff\n{preview}\n```"

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(resolved_path, ceiling)
        sig = hashlib.sha256(f"{old_text}->{new_text}|{replacements_json}".encode("utf-8")).hexdigest()[:10]
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_edit_file",
            target_desc=f"edit:{resolved_path}:{sig}",
            title=f"申请单次修改工作区外文件 {rel_disp}",
            effect=f"在 `{rel_disp}` 应用 {len(edits)} 处代码修改",
            run_once=_do_edit,
        )
    return await _do_edit()
