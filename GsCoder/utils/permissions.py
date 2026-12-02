"""GsCoder 读写与命令策略引擎（复用 Core 单一敏感路径守卫 + 隔离静态校验白名单 + 主人私聊门控）。

威胁模型说明：GsCoder 运行于宿主机用户态进程，非 OS 容器/VM 沙箱。
- 路径守卫复用 gsuid_core.ai_core.planning.workspace.is_protected_host_path，避免多处黑名单漂移；
- request_review（默认）：免审仅开放当前工作区写入、非敏感代码只读与隔离静态检查（python -I -m py_compile/compileall
  及原生 ruff 只读子命令），其余代码执行（含 pytest/basedpyright/自由终端）与跨区写入一律单次审批；
- turbo：面向主人自用，对 gsuid_core 根内非敏感读写与非灾难命令免审（属误操作护栏，不构成 OS 级强沙箱）；
  安装插件、合并原仓与 GitHub 写操作在任何模式下均强制主人单次审批与 TOCTOU 指纹复核。
"""

from __future__ import annotations

import os
import re
import sys
import shlex
import hashlib
from enum import StrEnum
from typing import Callable, Awaitable
from pathlib import Path
from dataclasses import dataclass

from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.data_store import core_path
from gsuid_core.ai_core.approval import tool_call_gate
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.runtime import get_plan_context
from gsuid_core.ai_core.planning.workspace import (
    _is_inside,
    record_violation,
    is_protected_host_path,
    validate_raw_path_syntax as _core_validate_raw_path_syntax,
)

from ..gscoder_config.config import PermissionMode, get_access_scope, get_permission_mode

HOST_PREFIX = "@host"
_SELF_WRITE_BLOCK_PREFIXES: tuple[tuple[str, ...], ...] = (("gsuid_core", "plugins", "gscoder"),)

_WIN_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s\"'`;|&<>()]+)")
_UNC_PATH_RE = re.compile(r"(\\\\[^\s\"'`;|&<>()]+)")
_ENCODED_CMD_RE = re.compile(
    r"(?:^|\s)-(?:e|ec|en(?:c(?:o(?:d(?:e(?:d(?:c(?:o(?:m(?:m(?:a(?:n(?:d)?)?)?)?)?)?)?)?)?)?)?)?)(?:\s|$)",
    re.IGNORECASE,
)
_HOME_VAR_RE = re.compile(
    r"(?:^|[\s\"'=/\\])(?:~(?=$|[\\/])|\$HOME\b|\$\{HOME\}|\$env:(?:USERPROFILE|HOME|APPDATA|LOCALAPPDATA)\b"
    r"|%(?:USERPROFILE|HOMEPATH|APPDATA|LOCALAPPDATA)%)",
    re.IGNORECASE,
)
_CATASTROPHIC_RE = re.compile(
    r"(?:\brm\s+(?:-[A-Za-z]*[rf][A-Za-z]*\s+)+/(?:\*|\s|$))|"
    r"(?:\bRemove-Item\b[^\n;|&]*-Recurse[^\n;|&]*(?:\s/[*\s]|\s[A-Za-z]:[\\/](?:\*|\s|$)))|"
    r"(?:\bmkfs(?:\.[A-Za-z0-9_]+)?\b)|"
    r"(?:\bformat\s+[A-Za-z]:)|"
    r"(?:\b(?:shutdown|reboot|poweroff|halt)\b)|"
    r"(?:\bgit\s+push\b[^\n;|&]*(?:\s--force(?:-with-lease)?\b|\s-[A-Za-z]*f[A-Za-z]*(?:\s|$)|\s\+\S+))",
    re.IGNORECASE,
)
_SHELL_META_CHARS: frozenset[str] = frozenset("|&;<>$`(){}\n%^")
_PYTEST_NODEID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_:\[\]., /-]*$")
_POSIX_SENSITIVE_PREFIXES: tuple[str, ...] = (
    "/etc/",
    "/root/",
    "/proc/",
    "/sys/",
    "/var/",
    "/home/",
    "/usr/",
    "/boot/",
    "/dev/",
)
_STATIC_ISOLATED_PY_MODS: frozenset[str] = frozenset({"py_compile", "compileall"})
_GENUINE_PY_VERIFY_MODS: frozenset[str] = frozenset(
    {"pytest", "py_compile", "compileall", "unittest", "ruff", "mypy", "basedpyright", "pyright"}
)
_RUFF_MUTATING_FLAGS: frozenset[str] = frozenset({"--fix", "--fix-only", "--unsafe-fixes", "-o", "--output-file"})
_DISALLOWED_VERIFY_FLAGS: frozenset[str] = frozenset(
    {"-c", "--command", "-e", "--eval", "--rootdir", "--confcutdir", "--import-mode"}
)
_NON_VERIFY_INFO_FLAGS: frozenset[str] = frozenset({"--help", "-h", "--version", "-V", "--collect-only", "--co"})


class AccessDecision(StrEnum):
    ALLOW = "allow"
    ASK_ONCE = "ask_once"
    DENY = "deny"


@dataclass(frozen=True)
class AccessCheckResult:
    decision: AccessDecision
    resolved: Path
    reason: str = ""


@dataclass(frozen=True)
class ShellAccessResult:
    decision: AccessDecision
    resolved_cwd: Path
    safe_argv: tuple[str, ...] | None = None
    isolated_python: bool = False
    reason: str = ""


async def record_coder_violation(detail: str) -> None:
    logger.warning(f"[GsCoder][Permission] {detail}")
    plan_ctx = get_plan_context()
    if plan_ctx is not None and plan_ctx.task_id:
        await record_violation(plan_ctx.task_id, detail[:500], root_task_id=plan_ctx.root_task_id)


def get_ceiling_root() -> Path:
    return core_path.resolve().parent


def get_data_root(ceiling: Path | None = None) -> Path:
    return ((ceiling or get_ceiling_root()) / "data").resolve()


def get_artifacts_root(ceiling: Path | None = None) -> Path:
    return (get_data_root(ceiling) / "ai_core" / "artifacts").resolve()


def format_rel_to_ceiling(target: Path, ceiling: Path | None = None) -> str:
    base = (ceiling or get_ceiling_root()).resolve()
    res = target.resolve()
    if _is_inside(res, base):
        return res.relative_to(base).as_posix() or "."
    return str(res)


def validate_raw_path_syntax(raw_path: str) -> str:
    return _core_validate_raw_path_syntax(raw_path, host_prefix=HOST_PREFIX)


def check_secret_or_git_guard(
    resolved: Path,
    ceiling: Path,
    *,
    for_write: bool,
    artifact_root: Path | None = None,
) -> str:
    """委托 Core 单一事实源 is_protected_host_path，并叠加 GsCoder 自身防写保护。"""
    return is_protected_host_path(
        resolved,
        for_write=for_write,
        ceiling=ceiling,
        artifact_root=artifact_root,
        extra_write_blocked_prefixes=_SELF_WRITE_BLOCK_PREFIXES,
    )


def is_coder_operator_allowed(ev: Event | None) -> bool:
    if ev is None or not str(ev.user_id).strip():
        return False
    if event_is_master(ev):
        return True
    return get_access_scope() == "all_users"


def check_coder_operator(ev: Event | None) -> tuple[bool, str]:
    if is_coder_operator_allowed(ev):
        return True, ""
    if ev is None or not str(ev.user_id).strip():
        return False, "🚫 缺少有效的用户会话身份，已拒绝执行。"
    return False, "🚫 GsCoder 当前仅向 Bot 主人开放（可在 WebConsole 插件配置调整 `access_scope`）。"


def resolve_coder_path(
    raw_path: str,
    own_workspace: Path,
    *,
    for_write: bool,
    ceiling: Path | None = None,
    is_master: bool = True,
) -> Path:
    """写操作仅显式 @host/ 或绝对路径指向外部，裸相对路径严格锚定 own_workspace；主人读操作支持宿主回退。"""
    eff_ceiling = (ceiling or get_ceiling_root()).resolve()
    ws_res = own_workspace.resolve()
    cleaned = raw_path.strip()
    if not cleaned or cleaned == ".":
        return ws_res
    if cleaned == HOST_PREFIX or cleaned.startswith((f"{HOST_PREFIX}/", f"{HOST_PREFIX}\\")):
        sub = cleaned[len(HOST_PREFIX) :].lstrip("/\\")
        return (eff_ceiling / sub).resolve() if sub else eff_ceiling

    cand = Path(cleaned)
    if cand.is_absolute():
        return cand.resolve()
    ws_cand = (ws_res / cand).resolve()
    if for_write or ws_cand.exists():
        return ws_cand
    art_parent = ws_res.parent.resolve()
    if _is_inside(art_parent, get_artifacts_root(eff_ceiling)):
        sib = (art_parent / cand).resolve()
        if _is_inside(sib, art_parent) and sib.exists():
            return sib
    if is_master:
        host_cand = (eff_ceiling / cand).resolve()
        if _is_inside(host_cand, eff_ceiling) and host_cand.exists():
            return host_cand
    return ws_cand


def evaluate_read_access(
    target: Path,
    own_workspace: Path,
    *,
    raw_path: str = "",
    mode: PermissionMode | None = None,
    ceiling: Path | None = None,
    is_master: bool = True,
) -> AccessCheckResult:
    eff_ceiling = (ceiling or get_ceiling_root()).resolve()
    eff_mode = mode or get_permission_mode()
    ws_res = own_workspace.resolve()
    res = target.resolve()
    if raw_path:
        if syn_err := validate_raw_path_syntax(raw_path):
            return AccessCheckResult(AccessDecision.DENY, res, syn_err)
    if not _is_inside(res, eff_ceiling):
        return AccessCheckResult(AccessDecision.DENY, res, f"⛔ 越界拒绝：读取路径 `{res}` 超出根层级边界。")
    artifacts_root = get_artifacts_root(eff_ceiling)
    ws_task_root = ws_res.parent.resolve() if _is_inside(ws_res.parent.resolve(), artifacts_root) else ws_res
    art_scope = ws_task_root if _is_inside(ws_task_root, artifacts_root) else None
    if sec_err := check_secret_or_git_guard(res, eff_ceiling, for_write=False, artifact_root=art_scope):
        return AccessCheckResult(AccessDecision.DENY, res, sec_err)
    if _is_inside(res, ws_res) or _is_inside(res, ws_task_root):
        return AccessCheckResult(AccessDecision.ALLOW, res)
    if not is_master:
        return AccessCheckResult(
            AccessDecision.DENY,
            res,
            "⛔ 权限隔离：非主人会话仅允许读取当前任务自身的工作区，无权访问其他用户工作区或宿主机目录。",
        )
    if _is_inside(res, get_data_root(eff_ceiling)) and eff_mode != "turbo":
        rel = format_rel_to_ceiling(res, eff_ceiling)
        return AccessCheckResult(AccessDecision.ASK_ONCE, res, f"读取非当前工作区的受限数据路径 `{rel}` 需要单次授权")
    return AccessCheckResult(AccessDecision.ALLOW, res)


def evaluate_write_access(
    target: Path,
    own_workspace: Path,
    *,
    raw_path: str = "",
    mode: PermissionMode | None = None,
    ceiling: Path | None = None,
    is_master: bool = True,
) -> AccessCheckResult:
    eff_ceiling = (ceiling or get_ceiling_root()).resolve()
    eff_mode = mode or get_permission_mode()
    ws_res = own_workspace.resolve()
    res = target.resolve()
    if raw_path:
        if syn_err := validate_raw_path_syntax(raw_path):
            return AccessCheckResult(AccessDecision.DENY, res, syn_err)
    if not _is_inside(res, eff_ceiling):
        return AccessCheckResult(AccessDecision.DENY, res, f"⛔ 越界拒绝：写入路径 `{res}` 超出根层级边界。")
    artifacts_root = get_artifacts_root(eff_ceiling)
    in_own_art = _is_inside(res, ws_res) and _is_inside(res, artifacts_root)
    if sec_err := check_secret_or_git_guard(
        res, eff_ceiling, for_write=True, artifact_root=ws_res if in_own_art else None
    ):
        return AccessCheckResult(AccessDecision.DENY, res, sec_err)
    if in_own_art:
        return AccessCheckResult(AccessDecision.ALLOW, res)
    if not is_master:
        return AccessCheckResult(
            AccessDecision.DENY,
            res,
            "⛔ 权限隔离：非主人会话仅允许写入当前任务自身的工作区目录。",
        )
    if eff_mode == "turbo":
        return AccessCheckResult(AccessDecision.ALLOW, res)
    rel = format_rel_to_ceiling(res, eff_ceiling)
    return AccessCheckResult(AccessDecision.ASK_ONCE, res, f"写入工作区之外的路径 `{rel}` 需要单次授权")


def _has_unquoted_shell_meta(text: str) -> bool:
    quote: str | None = None
    escaped = False
    is_win = os.name == "nt"
    for ch in text:
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if not is_win and ch == "\\":
            escaped = True
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch in _SHELL_META_CHARS:
            return True
    return False


def tokenize_command_argv(raw: str) -> list[str] | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        if os.name == "nt":
            lex = shlex.shlex(cleaned, posix=False)
            lex.whitespace_split = True
            return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in lex]
        return shlex.split(cleaned, posix=True)
    except ValueError:
        return None


def _normalize_shell_path_token(tok: str, cmd_exe: str = "") -> str:
    s = tok.strip()
    if s in ("...", "./...", ".\\..."):
        return "."
    if s.endswith(("/...", "\\...")):
        return s[:-4] or "."
    if "::" in s and "$" not in s:
        left, right = s.split("::", 1)
        if left.lower().endswith(".py") and _PYTEST_NODEID_RE.fullmatch(right):
            return left
    if cmd_exe == "git" and ":" in s and "::" not in s and "$" not in s and "://" not in s:
        ref_part, path_part = s.split(":", 1)
        if ref_part and len(ref_part) > 1 and "/" not in ref_part and "\\" not in ref_part and ":" not in path_part:
            return path_part or s
    return s


def _arg_stays_in_workspace(arg: str, run_cwd: Path, own_workspace: Path, ceiling: Path, *, cmd_exe: str = "") -> bool:
    if not arg or arg == ".":
        return True
    if arg.startswith("-"):
        return (
            _arg_stays_in_workspace(arg.split("=", 1)[1], run_cwd, own_workspace, ceiling, cmd_exe=cmd_exe)
            if "=" in arg
            else True
        )
    norm_arg = _normalize_shell_path_token(arg, cmd_exe)
    if validate_raw_path_syntax(norm_arg) or norm_arg.startswith((HOST_PREFIX, "~", "$", "%")) or "://" in norm_arg:
        return False
    looks_path = (
        "/" in norm_arg
        or "\\" in norm_arg
        or norm_arg == ".."
        or ".." in norm_arg.replace("\\", "/").split("/")
        or (len(norm_arg) >= 2 and norm_arg[1] == ":")
        or norm_arg.endswith((".py", ".toml", ".json", ".ini", ".cfg", ".yaml", ".yml", ".md", ".txt"))
    )
    if not looks_path:
        return True
    if norm_arg.startswith("/") and os.name == "nt":
        return False
    cand = Path(norm_arg).resolve() if Path(norm_arg).is_absolute() else (run_cwd / norm_arg).resolve()
    return _is_inside(cand, own_workspace) and not check_secret_or_git_guard(
        cand, ceiling, for_write=False, artifact_root=own_workspace
    )


def _is_readonly_ruff_subcmd(sub_args: list[str]) -> bool:
    if not sub_args:
        return False
    if sub_args[0] == "check":
        return not any(tok.split("=", 1)[0] in _RUFF_MUTATING_FLAGS for tok in sub_args[1:])
    if sub_args[0] == "format":
        return any(tok in ("--check", "--diff") for tok in sub_args[1:])
    return False


def parse_safe_verification_argv(
    command: str,
    run_cwd: Path,
    own_workspace: Path,
    ceiling: Path,
) -> tuple[tuple[str, ...] | None, bool]:
    """仅对无代码执行风险的隔离静态校验返回 (argv, isolated_python)：
    - python -m py_compile/compileall 强制重写为 [sys.executable, '-I', '-m', ...]（防 sitecustomize/同名模块劫持）；
    - ruff check/format --check 仅放行原生 ruff 二进制（禁 python -m ruff）；
    - pytest / basedpyright / pyright 均走单次审批（防工作区测试代码或 pyrightconfig.json pythonPath 执行）。
    """
    if not (_is_inside(run_cwd, own_workspace) and _is_inside(run_cwd, get_artifacts_root(ceiling))):
        return None, False
    if _has_unquoted_shell_meta(command):
        return None, False
    argv = tokenize_command_argv(command)
    if not argv:
        return None, False

    exe_name = Path(argv[0]).name.lower().removesuffix(".exe")
    rest = argv[1:]
    for tok in rest:
        if (tok.split("=", 1)[0] if tok.startswith("-") else "") in _DISALLOWED_VERIFY_FLAGS:
            return None, False
        if not _arg_stays_in_workspace(tok, run_cwd, own_workspace, ceiling, cmd_exe=exe_name):
            return None, False

    if exe_name == "ruff":
        return (tuple(argv), False) if _is_readonly_ruff_subcmd(rest) else (None, False)
    if exe_name in ("python", "python3") and len(rest) >= 2 and rest[0] == "-m" and rest[1] in _STATIC_ISOLATED_PY_MODS:
        # 强制使用 -I（isolated mode）：屏蔽 PYTHONPATH 与 cwd，彻底杜绝 sitecustomize.py / py_compile.py 劫持
        return (sys.executable, "-I", *rest), True
    return None, False


def is_genuine_verification_command(command: str, configured_verify: str = "") -> bool:
    """校验成功退出的命令是否为真实代码检查/测试命令（排除 echo、--help、--version 等）。"""
    if _has_unquoted_shell_meta(command):
        return bool(configured_verify and command.strip() == configured_verify.strip())
    argv = tokenize_command_argv(command)
    if not argv or any(tok in _NON_VERIFY_INFO_FLAGS for tok in argv[1:]):
        return False
    exe = Path(argv[0]).name.lower().removesuffix(".exe")
    rest = argv[1:]
    if exe in ("pytest", "basedpyright", "pyright", "mypy"):
        return True
    if exe == "ruff" and rest and rest[0] in ("check", "format"):
        return True
    if exe in ("python", "python3") and len(rest) >= 2 and rest[0] == "-m":
        return rest[1] in _GENUINE_PY_VERIFY_MODS
    if exe == "uv" and len(rest) >= 2 and rest[0] == "run":
        return any(tok in ("pytest", "ruff", "basedpyright", "pyright", "mypy") for tok in rest[1:4])
    if exe in ("npm", "pnpm", "yarn", "cargo", "go") and rest and rest[0] in ("test", "check"):
        return True
    return False


def _scan_shell_hard_denials(command: str, resolved_cwd: Path, eff_ceiling: Path) -> str:
    """防误操作护栏：拦截显式越界路径、主目录探针、编码混淆与灾难性命令（非 OS 级沙箱）。"""
    if any(ord(ch) < 32 and ch not in ("\t", "\n", "\r") for ch in command):
        return "⛔ 安全红线拒绝：命令包含非法控制字符。"
    deobf = command.replace("`", "") if os.name == "nt" else command
    for pattern, msg in (
        (_CATASTROPHIC_RE, "⛔ 安全红线拒绝：检测到高危破坏性命令（如强制推送或递归删根），已拦截。"),
        (_ENCODED_CMD_RE, "⛔ 安全红线拒绝：禁止使用 `-EncodedCommand` 等编码混淆参数执行命令。"),
        (_UNC_PATH_RE, "⛔ 越界拒绝：命令包含外部 UNC 网络路径。"),
        (_HOME_VAR_RE, "⛔ 越界拒绝：禁止在命令中访问宿主用户主目录（`~` / `$HOME` / `USERPROFILE` / `APPDATA`）。"),
    ):
        if pattern.search(deobf):
            return msg

    for match in _WIN_DRIVE_PATH_RE.finditer(command):
        raw_win = match.group(1)
        if syn_err := validate_raw_path_syntax(raw_win):
            return syn_err
        cand = Path(raw_win).resolve()
        if not _is_inside(cand, eff_ceiling):
            return f"⛔ 越界拒绝：命令引用了超出根层级的外部路径 `{cand}`。"
        if sec_err := check_secret_or_git_guard(cand, eff_ceiling, for_write=True):
            return sec_err

    sim_cwd = resolved_cwd
    for seg in re.split(r"[;&|\n]+", command):
        seg_tokens = [t.strip("\"'") for t in seg.strip().split() if t.strip("\"'")]
        seg_exe = Path(seg_tokens[0]).name.lower().removesuffix(".exe") if seg_tokens else ""
        if len(seg_tokens) >= 2 and seg_exe in ("cd", "chdir", "set-location", "sl", "pushd"):
            dest = seg_tokens[1]
            if dest.startswith(HOST_PREFIX):
                sub = dest[len(HOST_PREFIX) :].lstrip("/\\")
                sim_cwd = (eff_ceiling / sub).resolve() if sub else eff_ceiling
            elif dest.startswith("/") and os.name == "nt":
                return f"⛔ 越界拒绝：禁止切换到外部绝对路径 `{dest}`。"
            else:
                sim_cwd = (Path(dest) if Path(dest).is_absolute() else (sim_cwd / dest)).resolve()
            if not _is_inside(sim_cwd, eff_ceiling):
                return f"⛔ 越界拒绝：命令目录切换 `{dest}` 逃逸出根层级。"

        for tok in seg_tokens:
            if "://" in tok:
                continue
            ptok = _normalize_shell_path_token(tok, seg_exe)
            if ptok.startswith("/") and len(ptok) > 1 and not ptok.startswith("//"):
                low_tok = ptok.lower()
                if any(low_tok == p[:-1] or low_tok.startswith(p) for p in _POSIX_SENSITIVE_PREFIXES):
                    return f"⛔ 越界拒绝：禁止访问系统敏感绝对路径 `{tok}`。"
                if os.name != "nt":
                    p_cand = Path(ptok).resolve()
                    if not _is_inside(p_cand, eff_ceiling):
                        return f"⛔ 越界拒绝：命令引用了超出根层级的路径 `{tok}`。"
                    if sec_err := check_secret_or_git_guard(p_cand, eff_ceiling, for_write=True):
                        return sec_err
            if ".." in ptok.replace("\\", "/").split("/"):
                escaped = (sim_cwd / ptok).resolve()
                if not _is_inside(escaped, eff_ceiling):
                    return f"⛔ 越界拒绝：相对路径 `{tok}` 超出根层级。"
                if sec_err := check_secret_or_git_guard(escaped, eff_ceiling, for_write=True):
                    return sec_err
            elif (
                "/" in ptok
                or "\\" in ptok
                or ":$" in ptok
                or ptok.lower().endswith(
                    (".json", ".env", ".pem", ".key", ".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite")
                )
            ):
                if syn_err := validate_raw_path_syntax(ptok):
                    return syn_err
                ref_cand = resolve_coder_path(ptok, sim_cwd, for_write=False, ceiling=eff_ceiling)
                if _is_inside(ref_cand, eff_ceiling):
                    if sec_err := check_secret_or_git_guard(ref_cand, eff_ceiling, for_write=False):
                        return sec_err
    return ""


def evaluate_shell_access(
    command: str,
    cwd_raw: str,
    own_workspace: Path,
    *,
    shell_mode: str = "foreground",
    mode: PermissionMode | None = None,
    ceiling: Path | None = None,
    is_master: bool = True,
) -> ShellAccessResult:
    eff_ceiling = (ceiling or get_ceiling_root()).resolve()
    eff_mode = mode or get_permission_mode()
    ws_res = own_workspace.resolve()
    if cwd_raw.strip():
        if cwd_syn := validate_raw_path_syntax(cwd_raw):
            return ShellAccessResult(AccessDecision.DENY, ws_res, reason=cwd_syn)
    resolved_cwd = resolve_coder_path(cwd_raw or ".", ws_res, for_write=True, ceiling=eff_ceiling, is_master=is_master)
    if not _is_inside(resolved_cwd, eff_ceiling):
        return ShellAccessResult(AccessDecision.DENY, resolved_cwd, reason=f"⛔ 越界拒绝：cwd `{resolved_cwd}` 越界。")
    if not is_master and not (
        _is_inside(resolved_cwd, ws_res) and _is_inside(resolved_cwd, get_artifacts_root(eff_ceiling))
    ):
        return ShellAccessResult(
            AccessDecision.DENY,
            resolved_cwd,
            reason="⛔ 权限隔离：非主人会话终端工作目录仅限当前任务工作区内。",
        )
    if cwd_sec := check_secret_or_git_guard(
        resolved_cwd,
        eff_ceiling,
        for_write=True,
        artifact_root=ws_res if _is_inside(resolved_cwd, ws_res) else None,
    ):
        return ShellAccessResult(AccessDecision.DENY, resolved_cwd, reason=cwd_sec)
    if hard_deny := _scan_shell_hard_denials(command, resolved_cwd, eff_ceiling):
        return ShellAccessResult(AccessDecision.DENY, resolved_cwd, reason=hard_deny)

    if shell_mode == "foreground":
        safe_argv, iso_py = parse_safe_verification_argv(command, resolved_cwd, ws_res, eff_ceiling)
        if safe_argv is not None:
            return ShellAccessResult(AccessDecision.ALLOW, resolved_cwd, safe_argv, isolated_python=iso_py)
    if not is_master:
        return ShellAccessResult(
            AccessDecision.DENY,
            resolved_cwd,
            reason=(
                "⛔ 权限隔离：非主人会话仅允许在自身工作区内运行隔离静态校验"
                "（`python -m py_compile` / `compileall` 或 `ruff check` / `ruff format --check`），"
                "不支持自由终端与后台进程。"
            ),
        )
    if eff_mode == "turbo":
        return ShellAccessResult(AccessDecision.ALLOW, resolved_cwd)
    rel_cwd = format_rel_to_ceiling(resolved_cwd, eff_ceiling)
    return ShellAccessResult(
        AccessDecision.ASK_ONCE,
        resolved_cwd,
        reason=f"非白名单终端命令（cwd=`{rel_cwd}`）需要主人单次授权",
    )


async def gate_or_run_once(
    ev: Event | None,
    *,
    tool_name: str,
    target_desc: str,
    title: str,
    effect: str,
    run_once: Callable[[], Awaitable[str]],
) -> str:
    """执行一次性主人审批门：审批通过后仅执行当次冻结的闭包，下次操作须重新申请。"""
    if ev is None:
        return f"⛔ {title}：当前无交互会话上下文，无法向主人发起单次授权申请。"
    digest = hashlib.sha256(f"{tool_name}:{target_desc}".encode("utf-8")).hexdigest()[:12]
    plan_ctx = get_plan_context()
    tid_part = f":{plan_ctx.task_id}" if (plan_ctx is not None and plan_ctx.task_id) else ""
    dedupe = f"gscoder:{tool_name}:{digest}:{ev.user_id}{tid_part}"
    gate_msg = await tool_call_gate(
        ev,
        tool_name,
        "master",
        target_desc,
        run_once,
        title=title,
        effect=f"{effect}（单次授权，下次操作需重新申请）",
        dedupe_key=dedupe,
    )
    if gate_msg is not None:
        return gate_msg
    return await run_once()
