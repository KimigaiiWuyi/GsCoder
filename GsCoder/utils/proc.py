"""GsCoder 统一子进程执行、进程树回收与安全 Git 封装（收口全部外部命令通道）。"""

from __future__ import annotations

import os
import sys
import base64
import signal
import asyncio
import contextlib
import subprocess
from pathlib import Path
from collections.abc import Sequence

from gsuid_core.ai_core.planning.workspace import default_sanitized_workspace_env

from .resource import NO_HOOKS_DIR


def win_creation_flags() -> int:
    if sys.platform != "win32":
        return 0
    flags = subprocess.CREATE_NEW_PROCESS_GROUP
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        flags |= subprocess.CREATE_NO_WINDOW
    return flags


def build_powershell_command(command: str) -> str:
    return (
        "$ProgressPreference = 'SilentlyContinue'; "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [Console]::OutputEncoding; "
        + command
        + "\nif ($?) { exit 0 } elseif ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 }"
    )


async def kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """跨平台终止进程及其全部派生的子孙进程树，防止残留孤儿服务进程。"""
    if proc.returncode is not None:
        return
    pid = proc.pid
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        with contextlib.suppress(OSError):
            tk = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=flags,
            )
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(tk.wait(), timeout=5.0)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
    with contextlib.suppress(asyncio.TimeoutError, OSError):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def run_isolated_process(
    *,
    argv: Sequence[str] | None = None,
    shell_cmd: str = "",
    cwd: Path,
    env: dict[str, str],
    timeout: float = 60.0,
    scrub: Sequence[str] = (),
) -> tuple[int, str, str, bool]:
    """执行受控前台子进程（独立进程组 + 超时全树回收 + 凭据脱敏）。返回 (exit_code, stdout, stderr, timed_out)。"""
    try:
        if argv is not None:
            if sys.platform == "win32":
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=win_creation_flags(),
                )
            else:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
        elif sys.platform == "win32":
            proc = await asyncio.create_subprocess_exec(
                "powershell",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                build_powershell_command(shell_cmd),
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=win_creation_flags(),
            )
        else:
            proc = await asyncio.create_subprocess_shell(
                shell_cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
    except FileNotFoundError as exc:
        return 127, "", f"未找到可执行文件：{exc}", False

    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await kill_process_tree(proc)
        return 124, "", f"命令执行超时（>{timeout:.0f}s）", True

    out_s = out_b.decode("utf-8", errors="replace")
    err_s = err_b.decode("utf-8", errors="replace")
    for secret in scrub:
        if secret:
            out_s = out_s.replace(secret, "***")
            err_s = err_s.replace(secret, "***")
    code = proc.returncode if proc.returncode is not None else 1
    return code, out_s, err_s, False


async def spawn_background_process(
    command: str,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
) -> asyncio.subprocess.Process:
    """拉起独立进程组后台命令并将 stdout/stderr 定向至外置日志文件。"""
    log_fh = await asyncio.to_thread(log_path.open, "wb")
    try:
        if sys.platform == "win32":
            return await asyncio.create_subprocess_exec(
                "powershell",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                build_powershell_command(command),
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log_fh,
                stderr=asyncio.subprocess.STDOUT,
                creationflags=win_creation_flags(),
            )
        return await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=log_fh,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        await asyncio.to_thread(log_fh.close)


def git_safety_config_args() -> tuple[str, ...]:
    """屏蔽本地仓库 hooks / fsmonitor / 符号链接 / ext / 外部 ssh 与 diff 驱动的 git -c 参数。"""
    NO_HOOKS_DIR.mkdir(parents=True, exist_ok=True)
    return (
        "-c",
        f"core.hooksPath={NO_HOOKS_DIR.resolve()}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.symlinks=false",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "core.sshCommand=false",
        "-c",
        "diff.external=",
        "-c",
        "credential.helper=",
    )


async def run_git(
    args: Sequence[str],
    cwd: Path,
    timeout: float = 60.0,
    extra_env: dict[str, str] | None = None,
    *,
    auth_token: str = "",
) -> tuple[int, str, str]:
    """统一执行本地或带内存环境变量认证（GIT_CONFIG_COUNT，零 argv 暴露）的 git 命令。"""
    merged: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
    scrub_list: list[str] = []
    if auth_token:
        basic_b64 = base64.b64encode(f"x-access-token:{auth_token}".encode("ascii")).decode("ascii")
        merged.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic_b64}",
            }
        )
        scrub_list.extend([auth_token, basic_b64])
    if extra_env:
        merged.update(extra_env)
    env = default_sanitized_workspace_env(merged)
    code, out_s, err_s, _ = await run_isolated_process(
        argv=("git", *git_safety_config_args(), *args),
        cwd=cwd,
        env=env,
        timeout=timeout,
        scrub=scrub_list,
    )
    return code, out_s, err_s
