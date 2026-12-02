"""GsCoder 运行时数据路径、原子写盘、强制删除与过期清理（统一落 data/GsCoder/）。"""

from __future__ import annotations

import os
import stat
import time
import uuid
import shutil
from typing import Callable
from pathlib import Path

from gsuid_core.data_store import get_res_path

DATA_ROOT: Path = get_res_path("GsCoder")
CONFIG_FILE: Path = DATA_ROOT / "config.json"
REPOS_FILE: Path = DATA_ROOT / "repos.json"
HISTORY_DIR: Path = DATA_ROOT / "history"
LOGS_DIR: Path = DATA_ROOT / "logs"
STAGING_DIR: Path = DATA_ROOT / "staging"
NO_HOOKS_DIR: Path = DATA_ROOT / "_no_hooks"

for _p in (DATA_ROOT, HISTORY_DIR, LOGS_DIR, STAGING_DIR, NO_HOOKS_DIR):
    _p.mkdir(parents=True, exist_ok=True)

_LOG_RETENTION_SEC = 14 * 86400
_STAGING_RETENTION_SEC = 86400
_LEDGER_RETENTION_SEC = 7 * 86400
_MAX_LOG_FILES = 200
_last_prune_at: float = 0.0


def _on_rmtree_readonly(func: Callable[[str], object], fpath: str, _exc_info: object) -> None:
    """Python 3.11+ 兼容的去只读回调，彻底删除含只读 .git/pack 的目录。"""
    try:
        os.chmod(fpath, stat.S_IWRITE)
        func(fpath)
    except OSError:
        pass


def rmtree_force_sync(target: Path) -> None:
    if target.exists() or target.is_symlink():
        shutil.rmtree(str(target), ignore_errors=False, onerror=_on_rmtree_readonly)


def atomic_write_bytes_sync(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp_{uuid.uuid4().hex[:8]}"
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def atomic_write_text_sync(dest: Path, content: str) -> None:
    atomic_write_bytes_sync(dest, content.encode("utf-8"))


def prune_disk_artifacts_sync(*, force: bool = False) -> None:
    """按保留天数与文件数上限清理过期终端日志、孤儿暂存目录与过期断点。"""
    global _last_prune_at
    now = time.time()
    if not force and now - _last_prune_at < 3600.0:
        return
    _last_prune_at = now

    if LOGS_DIR.is_dir():
        kept_logs: list[tuple[float, Path]] = []
        for fpath in LOGS_DIR.rglob("*.log"):
            try:
                mt = fpath.stat().st_mtime
            except OSError:
                continue
            if now - mt > _LOG_RETENTION_SEC:
                fpath.unlink(missing_ok=True)
            else:
                kept_logs.append((mt, fpath))
        if len(kept_logs) > _MAX_LOG_FILES:
            kept_logs.sort(key=lambda pair: pair[0])
            for _, old_f in kept_logs[: len(kept_logs) - _MAX_LOG_FILES]:
                old_f.unlink(missing_ok=True)

    if STAGING_DIR.is_dir():
        for entry in list(STAGING_DIR.iterdir()):
            try:
                if now - entry.stat().st_mtime > _STAGING_RETENTION_SEC:
                    rmtree_force_sync(entry)
            except OSError:
                continue

    if HISTORY_DIR.is_dir():
        for ckpt in list(HISTORY_DIR.glob("ledger_*.json")):
            try:
                if now - ckpt.stat().st_mtime > _LEDGER_RETENTION_SEC:
                    ckpt.unlink(missing_ok=True)
            except OSError:
                continue


try:
    from gsuid_core.utils.backup.hints import register_backup_path

    register_backup_path(plugin="GsCoder", path=CONFIG_FILE, kind="config", desc="GsCoder 插件配置")
    register_backup_path(plugin="GsCoder", path=REPOS_FILE, kind="config", desc="GsCoder 仓库绑定配置")
    register_backup_path(plugin="GsCoder", path=HISTORY_DIR, kind="user_data", desc="GsCoder 历史归档与 Diff")
except ImportError:
    pass
