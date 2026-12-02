"""GsCoder 任务运行账本：已读快照、脏文件必验门、有界 LRU/重启恢复与按任务隔离的后台进程表。"""

from __future__ import annotations

import json
import time
import uuid
import asyncio
import hashlib
import contextlib
from typing import Literal, TypedDict
from pathlib import Path
from dataclasses import field, dataclass

from gsuid_core.models import Event
from gsuid_core.ai_core.tool_risk import event_is_master
from gsuid_core.ai_core.planning.runtime import PlanRunContext, get_plan_context

from .proc import kill_process_tree
from .resource import HISTORY_DIR, atomic_write_text_sync

WorkspaceMode = Literal["scratch", "plugin", "worktree"]

_MAX_ACTIVE_STATES = 64
_STATE_IDLE_TTL_SEC = 7200.0
_EXITED_JOB_TTL_SEC = 3600.0
_MAX_RUNNING_BG_JOBS = 8
_MAX_BG_JOBS_PER_TASK = 4
READ_ONLY_EXPLORE_SOFT_LIMIT = 6
READ_ONLY_EXPLORE_HARD_LIMIT = 15


class _PersistedSnapshotEntry(TypedDict):
    mtime_ns: int
    sha256: str
    size_bytes: int


class _PersistedLedgerDoc(TypedDict):
    key: str
    root_task_id: str
    kanban_task_id: str
    record_uid: str
    mode: WorkspaceMode
    subdir: str
    repo_alias: str
    origin_repo: str
    worktree_dir: str
    worktree_branch: str
    base_ref: str
    verify_cmd: str
    target_name: str
    goal: str
    dirty_files: list[str]
    dirty_since_verify: bool
    last_verify_ok: bool
    last_verify_cmd: str
    initialized: bool
    read_snapshots: dict[str, _PersistedSnapshotEntry]


@dataclass(frozen=True)
class FileSnapshot:
    mtime_ns: int
    sha256: str
    size_bytes: int


@dataclass
class BackgroundJob:
    job_id: str
    command: str
    process: asyncio.subprocess.Process
    log_path: Path
    started_at: float
    root_task_id: str
    task_key: str


@dataclass
class WorkspaceSessionState:
    """单个能力代理任务周期内的 Coding Harness 状态账本。"""

    key: str
    root_task_id: str = ""
    kanban_task_id: str = ""
    record_uid: str = ""
    session_id: str = ""
    parent_session_id: str = ""
    operator_id: str = ""
    agent_profile: str = ""
    target_name: str = ""
    goal: str = ""
    delivery_kind: str = ""
    delivery_ref: str = ""
    mode: WorkspaceMode = "scratch"
    subdir: str = ""
    repo_alias: str = ""
    origin_repo: Path | None = None
    worktree_dir: Path | None = None
    worktree_branch: str = ""
    base_ref: str = ""
    verify_cmd: str = ""
    extra_env: dict[str, str] = field(default_factory=dict)
    read_snapshots: dict[str, FileSnapshot] = field(default_factory=dict)
    synced_mtimes: dict[str, float] = field(default_factory=dict)
    seen_agent_md_dirs: set[str] = field(default_factory=set)
    dirty_files: set[str] = field(default_factory=set)
    dirty_since_verify: bool = False
    last_verify_ok: bool = False
    last_verify_cmd: str = ""
    read_only_ops: int = 0
    initialized: bool = False
    last_active_at: float = field(default_factory=time.time)
    file_locks: dict[str, asyncio.Lock] = field(default_factory=dict)

    def touch(self) -> None:
        self.last_active_at = time.time()

    def lock_for(self, resolved_path: Path) -> asyncio.Lock:
        self.touch()
        key = str(resolved_path)
        if key not in self.file_locks:
            self.file_locks[key] = asyncio.Lock()
        return self.file_locks[key]

    def record_read(self, resolved_path: Path, data: bytes, mtime_ns: int) -> None:
        self.touch()
        self.read_snapshots[str(resolved_path)] = FileSnapshot(
            mtime_ns=mtime_ns,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )

    def check_stale_before_edit(self, resolved_path: Path, current_bytes: bytes, current_mtime_ns: int) -> str:
        self.touch()
        key = str(resolved_path)
        if key not in self.read_snapshots:
            return (
                f"拒绝盲改已存在文件 `{resolved_path.name}`：本轮尚未调用 `coder_read_file` 读取该文件。"
                "请先阅读文件内容确认上下文后再修改。"
            )
        snap = self.read_snapshots[key]
        if snap.mtime_ns != current_mtime_ns and hashlib.sha256(current_bytes).hexdigest() != snap.sha256:
            return f"文件 `{resolved_path.name}` 自上次读取后已被外部修改，请重新调用 `coder_read_file` 后再编辑。"
        return ""

    def mark_dirty(self, rel_path: str, resolved_path: Path, new_bytes: bytes, mtime_ns: int) -> None:
        norm_rel = rel_path.strip().replace("\\", "/").lstrip("/")
        self.dirty_files.add(norm_rel or rel_path)
        if not self.target_name and self.mode == "plugin" and "/" in norm_rel:
            first_seg = norm_rel.split("/", 1)[0].strip()
            if first_seg and not first_seg.startswith(".") and first_seg != "tests":
                self.target_name = first_seg
        self.dirty_since_verify = True
        self.last_verify_ok = False
        self.read_only_ops = 0
        self.record_read(resolved_path, new_bytes, mtime_ns)

    def check_read_explore_limit(self, *, is_reviewer: bool) -> str:
        if is_reviewer or self.dirty_files or self.read_only_ops < READ_ONLY_EXPLORE_HARD_LIMIT:
            return ""
        return (
            f"⛔ [只读探查熔断] 已连续只读探查 {self.read_only_ops} 次且尚未写入任何代码，拒绝继续探查。"
            "请立即调用 `coder_write_file` / `coder_edit_file` 落盘代码；"
            "若仅需结论或信息缺失无法开发，请立即整理现状并交付退出。"
        )

    def note_read_op(self, *, is_reviewer: bool) -> str:
        if is_reviewer or self.dirty_files:
            return ""
        self.read_only_ops += 1
        if self.read_only_ops < READ_ONLY_EXPLORE_SOFT_LIMIT:
            return ""
        return (
            f"\n\n⚠️ [进度提醒] 已连续只读探查 {self.read_only_ops}/{READ_ONLY_EXPLORE_HARD_LIMIT} 次，"
            "尚未写入任何代码；请立即并行调用 `coder_write_file` 落盘首版代码与离线单测，再用 `coder_shell` 运行校验。"
        )

    def mark_verified(self, command: str) -> None:
        self.touch()
        self.dirty_since_verify = False
        self.last_verify_ok = True
        self.last_verify_cmd = command


_STATES: dict[str, WorkspaceSessionState] = {}
_BG_JOBS: dict[str, BackgroundJob] = {}


def _state_checkpoint_file(key: str, history_dir: Path | None = None) -> Path:
    safe = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in key)[:72]
    return (history_dir if history_dir is not None else HISTORY_DIR) / f"ledger_{safe}.json"


def save_ledger_checkpoint_sync(state: WorkspaceSessionState, history_dir: Path | None = None) -> None:
    if state.key == "adhoc_default":
        return
    snaps: dict[str, _PersistedSnapshotEntry] = {
        k: _PersistedSnapshotEntry(mtime_ns=v.mtime_ns, sha256=v.sha256, size_bytes=v.size_bytes)
        for k, v in list(state.read_snapshots.items())[:200]
    }
    doc = _PersistedLedgerDoc(
        key=state.key,
        root_task_id=state.root_task_id,
        kanban_task_id=state.kanban_task_id,
        record_uid=state.record_uid,
        mode=state.mode,
        subdir=state.subdir,
        repo_alias=state.repo_alias,
        origin_repo=str(state.origin_repo) if state.origin_repo is not None else "",
        worktree_dir=str(state.worktree_dir) if state.worktree_dir is not None else "",
        worktree_branch=state.worktree_branch,
        base_ref=state.base_ref,
        verify_cmd=state.verify_cmd,
        target_name=state.target_name,
        goal=state.goal[:4000],
        dirty_files=sorted(state.dirty_files),
        dirty_since_verify=state.dirty_since_verify,
        last_verify_ok=state.last_verify_ok,
        last_verify_cmd=state.last_verify_cmd,
        initialized=state.initialized,
        read_snapshots=snaps,
    )
    atomic_write_text_sync(_state_checkpoint_file(state.key, history_dir), json.dumps(doc, ensure_ascii=False))


def _s(raw: dict[object, object], key: str, default: str = "") -> str:
    val = raw[key] if key in raw else default
    return val if isinstance(val, str) else default


def _restore_ledger_checkpoint_sync(
    key: str, root_id: str, history_dir: Path | None = None
) -> WorkspaceSessionState | None:
    fpath = _state_checkpoint_file(key, history_dir)
    if not fpath.is_file():
        return None
    try:
        raw: object = json.loads(fpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    mode_raw = _s(raw, "mode", "scratch")
    mode_val: WorkspaceMode = (
        "plugin" if mode_raw == "plugin" else ("worktree" if mode_raw == "worktree" else "scratch")
    )
    orig_s = _s(raw, "origin_repo")
    wt_s = _s(raw, "worktree_dir")
    st = WorkspaceSessionState(
        key=key,
        root_task_id=_s(raw, "root_task_id", root_id),
        kanban_task_id=_s(raw, "kanban_task_id"),
        record_uid=_s(raw, "record_uid"),
        mode=mode_val,
        subdir=_s(raw, "subdir"),
        repo_alias=_s(raw, "repo_alias"),
        origin_repo=Path(orig_s) if orig_s else None,
        worktree_dir=Path(wt_s) if wt_s else None,
        worktree_branch=_s(raw, "worktree_branch"),
        base_ref=_s(raw, "base_ref"),
        verify_cmd=_s(raw, "verify_cmd"),
        target_name=_s(raw, "target_name"),
        goal=_s(raw, "goal"),
        dirty_files={str(x) for x in raw["dirty_files"]}
        if ("dirty_files" in raw and isinstance(raw["dirty_files"], list))
        else set(),
        dirty_since_verify=bool(raw["dirty_since_verify"]) if "dirty_since_verify" in raw else False,
        last_verify_ok=bool(raw["last_verify_ok"]) if "last_verify_ok" in raw else False,
        last_verify_cmd=_s(raw, "last_verify_cmd"),
        initialized=bool(raw["initialized"]) if "initialized" in raw else False,
    )
    if "read_snapshots" in raw and isinstance(raw["read_snapshots"], dict):
        for path_k, item in raw["read_snapshots"].items():
            if isinstance(path_k, str) and isinstance(item, dict):
                st.read_snapshots[path_k] = FileSnapshot(
                    mtime_ns=item["mtime_ns"] if "mtime_ns" in item and isinstance(item["mtime_ns"], int) else 0,
                    sha256=_s(item, "sha256"),
                    size_bytes=item["size_bytes"]
                    if "size_bytes" in item and isinstance(item["size_bytes"], int)
                    else 0,
                )
    return st


def _prune_stale_ledgers(now: float) -> None:
    for k in [k for k, st in _STATES.items() if now - st.last_active_at > _STATE_IDLE_TTL_SEC]:
        _STATES.pop(k, None)
    while len(_STATES) > _MAX_ACTIVE_STATES:
        _STATES.pop(min(_STATES, key=lambda k: _STATES[k].last_active_at), None)
    for jid in [
        jid
        for jid, job in _BG_JOBS.items()
        if job.process.returncode is not None and now - job.started_at > _EXITED_JOB_TTL_SEC
    ]:
        _BG_JOBS.pop(jid, None)


def current_ledger_key(plan_ctx: PlanRunContext | None = None, ev: Event | None = None) -> tuple[str, str]:
    ctx = plan_ctx if plan_ctx is not None else get_plan_context()
    if ctx is not None and ctx.task_id:
        return ctx.task_id, (ctx.root_task_id or ctx.task_id)
    if ev is not None and not event_is_master(ev):
        raw_uid = str(ev.user_id).strip()
        if raw_uid:
            safe_uid = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in raw_uid)[:48]
            tag = f"adhoc_u_{safe_uid}"
            return tag, tag
    return "adhoc_default", "adhoc_default"


def get_or_create_ledger(
    plan_ctx: PlanRunContext | None = None,
    ev: Event | None = None,
) -> WorkspaceSessionState:
    _prune_stale_ledgers(time.time())
    key, root_id = current_ledger_key(plan_ctx, ev)
    if key not in _STATES:
        restored = _restore_ledger_checkpoint_sync(key, root_id)
        _STATES[key] = restored if restored is not None else WorkspaceSessionState(key=key, root_task_id=root_id)
    state = _STATES[key]
    state.touch()
    if root_id and not state.root_task_id:
        state.root_task_id = root_id
    if ev is not None and str(ev.user_id).strip() and not state.operator_id:
        state.operator_id = str(ev.user_id).strip()
    return state


def reset_ledger(key: str, *, remove_disk_checkpoint: bool = True) -> None:
    _STATES.pop(key, None)
    if remove_disk_checkpoint and key != "adhoc_default":
        with contextlib.suppress(OSError):
            _state_checkpoint_file(key).unlink(missing_ok=True)


def _job_belongs_to_state(job: BackgroundJob, owner_state: WorkspaceSessionState | None) -> bool:
    return owner_state is None or job.task_key == owner_state.key


def check_bg_job_quota(owner_state: WorkspaceSessionState) -> str:
    running = [j for j in _BG_JOBS.values() if j.process.returncode is None]
    if len(running) >= _MAX_RUNNING_BG_JOBS:
        return f"⛔ 后台任务并发已达全局上限（{_MAX_RUNNING_BG_JOBS}），请先停止旧进程或用 `coder清理后台`。"
    if sum(1 for j in running if _job_belongs_to_state(j, owner_state)) >= _MAX_BG_JOBS_PER_TASK:
        return f"⛔ 当前编码任务后台进程已达上限（{_MAX_BG_JOBS_PER_TASK}），请先停止旧进程再启动。"
    return ""


def count_running_bg_jobs() -> int:
    return sum(1 for j in _BG_JOBS.values() if j.process.returncode is None)


def count_active_ledgers() -> int:
    _prune_stale_ledgers(time.time())
    return len(_STATES)


def register_bg_job(
    *,
    command: str,
    process: asyncio.subprocess.Process,
    log_path: Path,
    root_task_id: str,
    task_key: str,
) -> BackgroundJob:
    job = BackgroundJob(
        job_id=f"job_{uuid.uuid4().hex[:10]}",
        command=command,
        process=process,
        log_path=log_path,
        started_at=time.time(),
        root_task_id=root_task_id,
        task_key=task_key,
    )
    _BG_JOBS[job.job_id] = job
    return job


def get_bg_job(job_id: str, owner_state: WorkspaceSessionState | None = None) -> BackgroundJob | None:
    job = _BG_JOBS[job_id] if job_id in _BG_JOBS else None
    return job if (job is not None and _job_belongs_to_state(job, owner_state)) else None


async def stop_bg_job(job_id: str, owner_state: WorkspaceSessionState | None = None) -> tuple[bool, str]:
    if job_id not in _BG_JOBS:
        return False, f"未找到后台任务 `{job_id}`"
    job = _BG_JOBS[job_id]
    if not _job_belongs_to_state(job, owner_state):
        return False, f"⛔ 权限拒绝：后台任务 `{job_id}` 不属于当前编码任务会话"
    _BG_JOBS.pop(job_id, None)
    await kill_process_tree(job.process)
    return True, f"后台任务 `{job_id}` 及其子进程树已终止（exit_code={job.process.returncode}）"


async def terminate_all_bg_jobs(task_key: str = "") -> int:
    """终止指定任务键（留空表示全部）关联的后台子进程树，绝不误杀同根树下其它并发子任务。"""
    targets = [jid for jid, job in list(_BG_JOBS.items()) if not task_key or job.task_key == task_key]
    count = 0
    for jid in targets:
        ok, _ = await stop_bg_job(jid, owner_state=None)
        if ok:
            count += 1
    return count
