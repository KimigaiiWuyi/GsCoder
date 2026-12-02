"""GsCoder 授权代码仓注册表（原子落盘、禁绑 GsCoder 自身与宿主仓库自动发现）。"""

from __future__ import annotations

import os
import sys
import json
from typing import Sequence, TypedDict
from pathlib import Path

from gsuid_core.ai_core.planning.workspace import _is_inside

from .resource import REPOS_FILE, atomic_write_text_sync
from .permissions import get_ceiling_root, validate_raw_path_syntax, check_secret_or_git_guard


class RepoRecord(TypedDict):
    alias: str
    path: str
    default_branch: str
    verify_cmd: str
    python_bin: str


def _read_persisted_records() -> dict[str, RepoRecord]:
    if not REPOS_FILE.is_file():
        return {}
    try:
        raw: object = json.loads(REPOS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, RepoRecord] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        if "path" not in v or not isinstance(v["path"], str) or not v["path"]:
            continue
        branch = v["default_branch"] if ("default_branch" in v and isinstance(v["default_branch"], str)) else "HEAD"
        verify = v["verify_cmd"] if ("verify_cmd" in v and isinstance(v["verify_cmd"], str)) else ""
        py_bin = v["python_bin"] if ("python_bin" in v and isinstance(v["python_bin"], str)) else sys.executable
        out[k] = RepoRecord(alias=k, path=v["path"], default_branch=branch, verify_cmd=verify, python_bin=py_bin)
    return out


def _detect_host_core_repo() -> RepoRecord | None:
    """若当前 GsCore 运行于 Git 源码仓下，提供内置只读/Worktree 别名 gsuid_core。"""
    for cand in Path(__file__).resolve().parents:
        if (cand / ".git").exists() and (cand / "gsuid_core").is_dir():
            return RepoRecord(
                alias="gsuid_core",
                path=str(cand),
                default_branch="HEAD",
                verify_cmd="",
                python_bin=sys.executable,
            )
    return None


def _load_raw_records() -> dict[str, RepoRecord]:
    ceiling = get_ceiling_root()
    records: dict[str, RepoRecord] = {}
    host_rec = _detect_host_core_repo()
    if host_rec is not None and _is_inside(Path(host_rec["path"]).resolve(), ceiling):
        records[host_rec["alias"]] = host_rec

    plugins_dir = ceiling / "gsuid_core" / "plugins"
    if plugins_dir.is_dir():
        try:
            for child in sorted(plugins_dir.iterdir()):
                if child.name.lower() == "gscoder" or child.name.startswith("_"):
                    continue
                if child.is_dir() and (child / ".git").exists() and child.name not in records:
                    records[child.name] = RepoRecord(
                        alias=child.name,
                        path=str(child.resolve()),
                        default_branch="HEAD",
                        verify_cmd="",
                        python_bin=sys.executable,
                    )
        except OSError:
            pass

    for key, rec in _read_persisted_records().items():
        if key.lower() == "gscoder":
            continue
        resolved_cand = Path(rec["path"]).resolve()
        if not _is_inside(resolved_cand, ceiling):
            continue
        if check_secret_or_git_guard(resolved_cand, ceiling, for_write=True):
            continue
        records[key] = RepoRecord(
            alias=key,
            path=str(resolved_cand),
            default_branch=rec["default_branch"],
            verify_cmd=rec["verify_cmd"],
            python_bin=rec["python_bin"],
        )
    return records


def list_registered_repos() -> dict[str, RepoRecord]:
    return _load_raw_records()


def get_registered_repo(alias: str) -> RepoRecord | None:
    key = alias.strip()
    if not key:
        return None
    records = _load_raw_records()
    if key in records:
        return records[key]
    low = key.lower()
    for k, v in records.items():
        if k.lower() == low:
            return v
    return None


def bind_repo(
    alias: str,
    repo_path: str,
    *,
    default_branch: str = "HEAD",
    verify_cmd: str = "",
    python_bin: str = "",
) -> tuple[bool, str]:
    clean_alias = alias.strip()
    if not clean_alias or not all(c.isalnum() or c in ("_", "-") for c in clean_alias):
        return False, "仓库别名仅允许包含字母、数字、下划线或连字符"
    if clean_alias.lower() == "gscoder":
        return False, "安全红线拒绝：禁止将运行中的 GsCoder 自身绑定为可修改仓库"
    syn_err = validate_raw_path_syntax(repo_path)
    if syn_err:
        return False, syn_err
    try:
        resolved = Path(repo_path).resolve()
    except OSError as exc:
        return False, f"路径无效：{exc}"
    ceiling = get_ceiling_root()
    if not _is_inside(resolved, ceiling):
        return False, f"越界拒绝：仓库路径必须位于 gsuid_core 根层级 `{ceiling}` 之下"
    sec_err = check_secret_or_git_guard(resolved, ceiling, for_write=True)
    if sec_err:
        return False, sec_err
    if not resolved.is_dir():
        return False, f"目录不存在：{resolved}"
    if not (resolved / ".git").exists():
        return False, f"目标目录不是 Git 仓库（缺少 .git）：{resolved}"

    persisted = _read_persisted_records()
    persisted[clean_alias] = RepoRecord(
        alias=clean_alias,
        path=str(resolved),
        default_branch=default_branch.strip() or "HEAD",
        verify_cmd=verify_cmd.strip(),
        python_bin=python_bin.strip() or sys.executable,
    )
    atomic_write_text_sync(REPOS_FILE, json.dumps(persisted, ensure_ascii=False, indent=2))
    return True, f"已绑定仓库 `{clean_alias}` -> `{resolved}`"


def unbind_repo(alias: str) -> tuple[bool, str]:
    clean_alias = alias.strip()
    persisted = _read_persisted_records()
    if clean_alias not in persisted:
        return False, f"未找到用户自定义绑定的仓库 `{clean_alias}`（内置别名不可解绑）"
    del persisted[clean_alias]
    atomic_write_text_sync(REPOS_FILE, json.dumps(persisted, ensure_ascii=False, indent=2))
    return True, f"已解绑仓库 `{clean_alias}`"


def build_toolchain_env(
    python_bin: str = "",
    pythonpath_root: Path | Sequence[Path] | None = None,
) -> dict[str, str]:
    """将目标 Python 虚拟环境的 bin/Scripts 前置到 PATH，确保 pytest/ruff/python 可用。"""
    py_exe = Path(python_bin.strip() or sys.executable)
    bin_dir = str(py_exe.parent)
    cur_path = os.environ["PATH"] if "PATH" in os.environ else ""
    parts = [p for p in cur_path.split(os.pathsep) if p]
    if bin_dir and bin_dir not in parts:
        parts.insert(0, bin_dir)
    env: dict[str, str] = {"PATH": os.pathsep.join(parts)}
    venv_root = py_exe.parent.parent
    if (venv_root / "pyvenv.cfg").is_file():
        env["VIRTUAL_ENV"] = str(venv_root)
    if pythonpath_root is not None:
        roots = [pythonpath_root] if isinstance(pythonpath_root, Path) else list(pythonpath_root)
        cur_py = os.environ["PYTHONPATH"] if "PYTHONPATH" in os.environ else ""
        py_parts: list[str] = []
        for item in [*(str(r) for r in roots), *cur_py.split(os.pathsep)]:
            if item and item not in py_parts:
                py_parts.append(item)
        env["PYTHONPATH"] = os.pathsep.join(py_parts)
    return env
