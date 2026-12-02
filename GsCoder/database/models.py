"""GsCoder 任务会话与变更归档数据库模型（关联 Kanban 任务、Diff 补丁与会话轨迹）。"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from dataclasses import dataclass

from sqlmodel import Field, col, select
from sqlalchemy import Text, Column, or_
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import gsuid_core.utils.database.base_models as db_base
from gsuid_core.utils.database.base_models import (
    BaseIDModel,
    with_session,
    init_database,
    with_read_session,
    sqlite_gated_write,
)

_ensured_engine_id: int = 0


def new_record_uid() -> str:
    return f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"


@dataclass
class RunRecordPatch:
    """GsCoderRunRecord 增量更新载荷。"""

    root_task_id: str | None = None
    kanban_ordinal: int | None = None
    session_id: str | None = None
    parent_session_id: str | None = None
    operator_id: str | None = None
    agent_profile: str | None = None
    workspace_mode: str | None = None
    target_name: str | None = None
    goal: str | None = None
    status: str | None = None
    dirty_files_json: str | None = None
    verify_cmd: str | None = None
    verify_ok: bool | None = None
    delivery_kind: str | None = None
    delivery_ref: str | None = None
    diff_archive_path: str | None = None
    session_log_path: str | None = None
    trace_archive_path: str | None = None
    summary: str | None = None


async def ensure_run_record_table() -> None:
    """首次访问或切换数据库引擎时确保 gscoderrunrecord 表已创建。"""
    global _ensured_engine_id
    await init_database()
    eng = db_base.engine
    if not isinstance(eng, AsyncEngine) or _ensured_engine_id == id(eng):
        return
    async with sqlite_gated_write("gscoder_create_table"):
        async with eng.begin() as conn:
            await conn.run_sync(
                GsCoderRunRecord.metadata.create_all,
                tables=[GsCoderRunRecord.metadata.tables["gscoderrunrecord"]],
                checkfirst=True,
            )
    _ensured_engine_id = id(eng)


class GsCoderRunRecord(BaseIDModel, table=True):
    """GsCoder 持久任务变更账本（表名自动推导为 gscoderrunrecord）。"""

    __table_args__ = {"extend_existing": True}

    record_uid: str = Field(default_factory=new_record_uid, index=True, max_length=64)
    root_task_id: str = Field(default="", index=True, max_length=64)
    task_id: str = Field(default="", index=True, max_length=64)
    kanban_ordinal: int = Field(default=0, index=True)
    session_id: str = Field(default="", index=True, max_length=256)
    parent_session_id: str = Field(default="", max_length=256)
    operator_id: str = Field(default="", index=True, max_length=64)
    agent_profile: str = Field(default="", index=True, max_length=64)
    workspace_mode: str = Field(default="scratch", max_length=32)
    target_name: str = Field(default="", index=True, max_length=128)
    goal: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    status: str = Field(default="running", index=True, max_length=32)
    dirty_files_json: str = Field(default="[]", sa_column=Column(Text, nullable=False, default="[]"))
    verify_cmd: str = Field(default="", max_length=256)
    verify_ok: bool = Field(default=False)
    delivery_kind: str = Field(default="", max_length=64)
    delivery_ref: str = Field(default="", max_length=512)
    diff_archive_path: str = Field(default="", max_length=512)
    session_log_path: str = Field(default="", max_length=512)
    trace_archive_path: str = Field(default="", max_length=512)
    summary: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    created_at: int = Field(default_factory=lambda: int(time.time()), index=True)
    updated_at: int = Field(default_factory=lambda: int(time.time()), index=True)

    @classmethod
    @with_read_session
    async def get_by_task_id(cls, session: AsyncSession, task_id: str) -> GsCoderRunRecord | None:
        if not task_id:
            return None
        stmt = select(cls).where(col(cls.task_id) == task_id).order_by(col(cls.id).desc()).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    @with_read_session
    async def resolve_by_ref(cls, session: AsyncSession, ref_id: str) -> GsCoderRunRecord | None:
        """通过 record_uid / task_id / root_task_id / #ordinal / session_id 定位记录。"""
        cleaned = ref_id.strip()
        if not cleaned:
            return None
        order = (col(cls.updated_at).desc(), col(cls.id).desc())
        ord_s = cleaned[1:].strip() if cleaned.startswith("#") else cleaned
        if ord_s.isdigit() and int(ord_s) > 0:
            found = (
                await session.execute(
                    select(cls).where(col(cls.kanban_ordinal) == int(ord_s)).order_by(*order).limit(1)
                )
            ).scalar_one_or_none()
            if found is not None:
                return found

        exact_stmt = (
            select(cls)
            .where(
                or_(
                    col(cls.record_uid) == cleaned,
                    col(cls.task_id) == cleaned,
                    col(cls.root_task_id) == cleaned,
                    col(cls.session_id) == cleaned,
                )
            )
            .order_by(*order)
            .limit(1)
        )
        exact = (await session.execute(exact_stmt)).scalar_one_or_none()
        if exact is not None or len(cleaned) < 6:
            return exact

        prefix_stmt = (
            select(cls)
            .where(
                or_(
                    col(cls.record_uid).startswith(cleaned),
                    col(cls.task_id).startswith(cleaned),
                    col(cls.root_task_id).startswith(cleaned),
                )
            )
            .order_by(*order)
            .limit(1)
        )
        return (await session.execute(prefix_stmt)).scalar_one_or_none()

    @classmethod
    @with_session
    async def upsert_for_task(cls, session: AsyncSession, task_id: str, patch: RunRecordPatch) -> GsCoderRunRecord:
        now_ts = int(time.time())
        row = (
            await session.execute(select(cls).where(col(cls.task_id) == task_id).order_by(col(cls.id).desc()).limit(1))
        ).scalar_one_or_none()
        if row is None:
            row = cls(
                record_uid=new_record_uid(),
                task_id=task_id,
                root_task_id=patch.root_task_id or task_id,
                created_at=now_ts,
                updated_at=now_ts,
            )
            session.add(row)

        if patch.root_task_id:
            row.root_task_id = patch.root_task_id[:64]
        if patch.kanban_ordinal is not None and patch.kanban_ordinal > 0:
            row.kanban_ordinal = patch.kanban_ordinal
        if patch.session_id:
            row.session_id = patch.session_id[:256]
        if patch.parent_session_id:
            row.parent_session_id = patch.parent_session_id[:256]
        if patch.operator_id:
            row.operator_id = patch.operator_id[:64]
        if patch.agent_profile:
            row.agent_profile = patch.agent_profile[:64]
        if patch.workspace_mode:
            row.workspace_mode = patch.workspace_mode[:32]
        if patch.target_name:
            row.target_name = patch.target_name[:128]
        if patch.goal:
            row.goal = patch.goal[:16000]
        if patch.status:
            row.status = patch.status[:32]
        if patch.dirty_files_json is not None:
            row.dirty_files_json = patch.dirty_files_json
        if patch.verify_cmd:
            row.verify_cmd = patch.verify_cmd[:256]
        if patch.verify_ok is not None:
            row.verify_ok = patch.verify_ok
        if patch.delivery_kind:
            row.delivery_kind = patch.delivery_kind[:64]
        if patch.delivery_ref:
            row.delivery_ref = patch.delivery_ref[:512]
        if patch.diff_archive_path:
            row.diff_archive_path = patch.diff_archive_path[:512]
        if patch.session_log_path:
            row.session_log_path = patch.session_log_path[:512]
        if patch.trace_archive_path:
            row.trace_archive_path = patch.trace_archive_path[:512]
        if patch.summary:
            row.summary = patch.summary[:8000]

        row.updated_at = now_ts
        await session.flush()
        return row

    @classmethod
    @with_read_session
    async def list_active(
        cls,
        session: AsyncSession,
        *,
        exclude_task_id: str = "",
        operator_id: str = "",
        limit: int = 30,
    ) -> list[GsCoderRunRecord]:
        stmt = select(cls).where(col(cls.status).in_(("running", "waiting_approval", "pending")))
        if exclude_task_id:
            stmt = stmt.where(col(cls.task_id) != exclude_task_id)
        if operator_id.strip():
            stmt = stmt.where(col(cls.operator_id) == operator_id.strip())
        stmt = stmt.order_by(col(cls.updated_at).desc(), col(cls.id).desc()).limit(max(1, limit))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def search_records(
        cls,
        session: AsyncSession,
        *,
        keyword: str = "",
        target_name: str = "",
        status: str = "",
        operator_id: str = "",
        since_ts: int = 0,
        limit: int = 15,
    ) -> list[GsCoderRunRecord]:
        stmt = select(cls)
        if since_ts > 0:
            stmt = stmt.where(col(cls.updated_at) >= since_ts)
        if status.strip():
            stmt = stmt.where(col(cls.status) == status.strip())
        if operator_id.strip():
            stmt = stmt.where(col(cls.operator_id) == operator_id.strip())
        if target_name.strip():
            stmt = stmt.where(col(cls.target_name).contains(target_name.strip()))
        kw = keyword.strip()
        if kw:
            stmt = stmt.where(
                or_(
                    col(cls.target_name).contains(kw),
                    col(cls.goal).contains(kw),
                    col(cls.summary).contains(kw),
                    col(cls.dirty_files_json).contains(kw),
                    col(cls.delivery_ref).contains(kw),
                    col(cls.record_uid).contains(kw),
                )
            )
        stmt = stmt.order_by(col(cls.updated_at).desc(), col(cls.id).desc()).limit(max(1, min(limit, 100)))
        return list((await session.execute(stmt)).scalars().all())


def _dedupe_table_indexes(table_name: str) -> None:
    """热重载时对 extend_existing 追加的同名索引去重，避免 create_all 报索引重复。"""
    if table_name not in BaseIDModel.metadata.tables:
        return
    tbl = BaseIDModel.metadata.tables[table_name]
    seen: set[str] = set()
    for idx in list(tbl.indexes):
        if isinstance(idx.name, str):
            if idx.name in seen:
                tbl.indexes.discard(idx)
            else:
                seen.add(idx.name)


_dedupe_table_indexes("gscoderrunrecord")
