"""GsCoder 受控终端执行工具（shell=False 静态白名单直跑、隔离 python -I、进程树回收与外置日志）。"""

from __future__ import annotations

import time
import uuid
import shutil
import asyncio
import hashlib
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.workspace import (
    _is_inside,
    register_workspace_artifacts,
    default_sanitized_workspace_env,
    diff_filtered_workspace_snapshot,
    take_filtered_workspace_snapshot,
)

from .common import is_reviewer_context, visible_to_coder_nodes, ensure_session_workspace
from ..utils.proc import run_isolated_process, spawn_background_process
from ..utils.ledger import (
    get_bg_job,
    stop_bg_job,
    register_bg_job,
    check_bg_job_quota,
    get_or_create_ledger,
)
from ..utils.resource import LOGS_DIR, prune_disk_artifacts_sync
from ..utils.permissions import (
    AccessDecision,
    gate_or_run_once,
    get_ceiling_root,
    check_coder_operator,
    evaluate_shell_access,
    format_rel_to_ceiling,
    record_coder_violation,
    is_genuine_verification_command,
)
from ..gscoder_config.config import get_int_cfg
from ..utils.history_archive import sync_ledger_checkpoint


def _task_log_dir(task_key: str) -> Path:
    safe_key = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in task_key)[:64] or "default"
    d = LOGS_DIR / safe_key
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_cmd_log_sync(task_key: str, prefix: str, body: str) -> Path:
    prune_disk_artifacts_sync()
    fpath = _task_log_dir(task_key) / f"{prefix}_{time.time_ns()}_{uuid.uuid4().hex[:6]}.log"
    fpath.write_text(body, encoding="utf-8")
    return fpath


def _read_log_tail_sync(log_path: Path, max_chars: int) -> str:
    if not log_path.is_file():
        return "（日志文件尚无输出）"
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"（读取日志失败：{exc}）"
    if not text:
        return "（无输出）"
    if len(text) <= max_chars:
        return text
    return f"…[头部已省略 {len(text) - max_chars} 字符，以下保留末尾 {max_chars} 字符]\n" + text[-max_chars:]


def _format_tail_output(stdout: str, stderr: str, exit_code: int, max_chars: int, log_name: str) -> str:
    sections = [
        s
        for s in (
            f"[stdout]\n{stdout.rstrip()}" if stdout.strip() else "",
            f"[stderr]\n{stderr.rstrip()}" if stderr.strip() else "",
        )
        if s
    ]
    combined = "\n\n".join(sections) if sections else "（无标准输出与错误输出）"
    if len(combined) > max_chars:
        combined = (
            f"…[输出超长已截掉前 {len(combined) - max_chars} 字符，日志快照 `{log_name}`]\n" + combined[-max_chars:]
        )
    return f"{combined}\n[exit_code: {exit_code}]"


def _resolve_whitelist_exe(bin_name: str, env: dict[str, str]) -> tuple[str | None, str]:
    cand = Path(bin_name)
    exe = str(cand) if cand.is_file() else shutil.which(bin_name, path=env["PATH"] if "PATH" in env else None)
    if exe is None:
        return None, f"未找到可执行文件：{bin_name}"
    if Path(exe).suffix.lower() in (".bat", ".cmd"):
        return None, f"安全拒绝：白名单直跑不允许调用批处理包装脚本 `{Path(exe).name}`"
    return exe, ""


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    timeout=660.0,
    code_callable=False,
)
async def coder_shell(
    ctx: RunContext[ToolContext],
    command: str = "",
    mode: str = "foreground",
    job_id: str = "",
    timeout: int = 0,
    cwd: str = "",
) -> str:
    """在工作区内执行受控校验或终端命令（request_review 仅免审放行 `python -I -m py_compile` 与原生 `ruff`）。

    日志统一外置存储于 `data/GsCoder/logs/`，绝不污染代码仓库工作树。

    Args:
        ctx: 工具执行上下文
        command: mode 为 "foreground" 或 "background" 时要执行的命令字符串
        mode: 执行模式，可选 "foreground"（默认）/ "background" / "status" / "stop"
        job_id: mode 为 "status" 或 "stop" 时必填的当前任务后台进程 ID
        timeout: 前台等待超时秒数（0 表示使用插件默认配置 120s，最大 600s）
        cwd: 可选相对于工作区根的子目录（或 `@host/<子目录>`）
    """
    if is_reviewer_context():
        return "错误：代码审查代理为严格只读模式，禁止调用 `coder_shell`。"

    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    norm_mode = mode.strip().lower() or "foreground"
    max_chars = get_int_cfg("max_output_chars", 3600)
    state = get_or_create_ledger(ev=ev)
    art_root, ws_root = await ensure_session_workspace(state)
    iso_home = art_root.parent / "_isolated_home"
    ceiling = get_ceiling_root()

    if norm_mode in ("status", "stop"):
        if not job_id.strip():
            return f"错误：{norm_mode} 模式需要传入 `job_id`"
        job = get_bg_job(job_id.strip(), owner_state=state)
        if norm_mode == "status":
            if job is None:
                return f"错误：未找到属于当前任务的后台进程 `{job_id}`"
            st_s = "running" if job.process.returncode is None else f"exited({job.process.returncode})"
            tail = await asyncio.to_thread(_read_log_tail_sync, job.log_path, max_chars)
            return f"[job_id: {job.job_id} | status: {st_s} | elapsed: {time.time() - job.started_at:.1f}s]\n{tail}"
        tail = await asyncio.to_thread(_read_log_tail_sync, job.log_path, max_chars) if job is not None else ""
        ok, msg = await stop_bg_job(job_id.strip(), owner_state=state)
        return f"{msg}\n{tail}".strip() if ok else msg

    if norm_mode not in ("foreground", "background"):
        return f"错误：不支持的 mode `{mode}`，可选 foreground / background / status / stop"
    if not command.strip():
        return "错误：`command` 不能为空"

    verdict = evaluate_shell_access(
        command, cwd, ws_root, shell_mode=norm_mode, ceiling=ceiling, is_master=caller_is_master
    )
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    run_cwd = verdict.resolved_cwd
    if not await asyncio.to_thread(run_cwd.is_dir):
        return f"错误：cwd 目录不存在：{cwd or '.'}"

    frozen_safe_argv = verdict.safe_argv

    async def _do_exec() -> str:
        clean_env = default_sanitized_workspace_env(state.extra_env, isolated_home=iso_home)
        if verdict.isolated_python:
            clean_env.pop("PYTHONPATH", None)
            clean_env.pop("PYTHONSTARTUP", None)

        if norm_mode == "background":
            quota_err = check_bg_job_quota(state)
            if quota_err:
                return quota_err

            def _prep_bg_log() -> Path:
                prune_disk_artifacts_sync()
                return _task_log_dir(state.key) / f"bg_{time.time_ns()}_{uuid.uuid4().hex[:6]}.log"

            log_path = await asyncio.to_thread(_prep_bg_log)
            proc = await spawn_background_process(command, run_cwd, clean_env, log_path)
            job = register_bg_job(
                command=command, process=proc, log_path=log_path, root_task_id=state.root_task_id, task_key=state.key
            )
            return (
                f"✅ 已启动后台任务 `{job.job_id}`（pid={proc.pid}，日志：`{log_path.name}`）。"
                f'可用 `coder_shell(mode="status", job_id="{job.job_id}")` 查看进度，'
                f'用完请 `coder_shell(mode="stop", job_id="{job.job_id}")` 停止进程树。'
            )

        eff_timeout = float(min(max(timeout if timeout > 0 else get_int_cfg("default_timeout", 120), 5), 600))
        track_artifacts = bool(_is_inside(run_cwd, ws_root) and state.key != "adhoc_default" and state.root_task_id)
        before_snap = (
            await asyncio.to_thread(take_filtered_workspace_snapshot, ws_root, art_root) if track_artifacts else {}
        )

        if frozen_safe_argv is not None:
            exe, exe_err = _resolve_whitelist_exe(frozen_safe_argv[0], clean_env)
            if exe is None:
                code_err = 126 if "批处理" in exe_err else 127
                return f"[stderr]\n{exe_err}\n[exit_code: {code_err}]"
            exit_code, stdout_txt, stderr_txt, timed_out = await run_isolated_process(
                argv=(exe, *frozen_safe_argv[1:]), cwd=run_cwd, env=clean_env, timeout=eff_timeout
            )
        else:
            exit_code, stdout_txt, stderr_txt, timed_out = await run_isolated_process(
                shell_cmd=command, cwd=run_cwd, env=clean_env, timeout=eff_timeout
            )

        if timed_out:
            return (
                f"⚠️ 命令执行超时（>{eff_timeout:.0f}s，已终止整棵子进程树）：`{command[:120]}`\n"
                '提示：避免交互式阻塞命令；若为常驻测试服务请改用 mode="background"。'
            )

        if track_artifacts:
            changes = await asyncio.to_thread(diff_filtered_workspace_snapshot, ws_root, art_root, before_snap)
            if changes:
                await register_workspace_artifacts(
                    root_task_id=state.root_task_id,
                    task_id=state.kanban_task_id or state.key,
                    workspace=art_root,
                    changes=[(p, sz) for p, sz, _mt in changes],
                    agent_profile=state.agent_profile or "coder_agent",
                    parent_task_id=None,
                )

        full_log = f"$ {command}\n[stdout]\n{stdout_txt}\n[stderr]\n{stderr_txt}\n[exit_code: {exit_code}]\n"
        log_file = await asyncio.to_thread(_write_cmd_log_sync, state.key, "cmd", full_log)

        if exit_code == 0 and is_genuine_verification_command(command, state.verify_cmd):
            state.mark_verified(command)
            await sync_ledger_checkpoint(
                state,
                ev=ctx.deps.ev,
                status="running",
                log_event="decision",
                log_message=f"通过自测验证命令：`{command[:160]}` (exit_code=0)",
            )
        return _format_tail_output(stdout_txt, stderr_txt, exit_code, max_chars, log_file.name)

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_cwd_disp = format_rel_to_ceiling(run_cwd, ceiling)
        sig = hashlib.sha256(f"{run_cwd}:{norm_mode}:{command}".encode("utf-8")).hexdigest()[:10]
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_shell",
            target_desc=f"shell:{run_cwd}:{norm_mode}:{sig}",
            title=f"申请单次执行终端命令（cwd: {rel_cwd_disp}）",
            effect=f"在 `{rel_cwd_disp}` 以 `{norm_mode}` 模式执行：`{command[:180]}`",
            run_once=_do_exec,
        )
    return await _do_exec()
