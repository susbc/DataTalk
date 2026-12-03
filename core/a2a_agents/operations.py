"""A2A 幂等操作映射；与 SDK TaskStore 分离，不建设 Outbox／Inbox。"""
from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .contracts import A2AContractError
from .security import A2AAuthenticationError, DelegationIdentity

_OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,190}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class OperationRecord:
    tenant_id: str
    operation_id: str
    remote_task_id: str
    request_sha256: str
    run_id: str


def remote_task_id(tenant_id: str, operation_id: str) -> str:
    """由服务端从已验证租户与操作键派生稳定 ID；客户端不能指定远端 Task ID。"""
    return hashlib.sha256(f"{tenant_id}\0{operation_id}".encode("utf-8")).hexdigest()[:32]


def request_binding(request: Any, identity: DelegationIdentity) -> tuple[str, str]:
    from google.protobuf import json_format

    metadata = json_format.MessageToDict(request.metadata)
    binding = metadata.get("datatalk") or {}
    operation_id = binding.get("idempotency_key")
    request_hash = binding.get("request_sha256")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise A2AContractError("A2A 请求缺少有效幂等键")
    if not isinstance(request_hash, str) or not _SHA256.fullmatch(request_hash):
        raise A2AContractError("A2A 请求缺少有效请求摘要")
    if identity.task_id != operation_id:
        raise A2AAuthenticationError("委派令牌与客户端幂等操作绑定不一致")
    return operation_id, request_hash


def task_binding(task: Any) -> dict[str, Any]:
    from google.protobuf import json_format

    return (json_format.MessageToDict(task.metadata).get("datatalk") or {})


def validate_task_binding(task: Any, record: OperationRecord) -> None:
    binding = task_binding(task)
    if (
        task.id != record.remote_task_id
        or binding.get("idempotency_key") != record.operation_id
        or binding.get("request_sha256") != record.request_sha256
        or binding.get("run_id") != record.run_id
    ):
        raise A2AContractError("持久 Task 与幂等操作绑定不一致")


class InMemoryOperationStore:
    """本地开发用原子幂等映射；进程重启持久性由 SQLOperationStore 提供。"""

    def __init__(self):
        self._records: dict[tuple[str, str], OperationRecord] = {}
        self._lock = asyncio.Lock()

    async def claim(self, identity: DelegationIdentity, request_hash: str) -> tuple[OperationRecord, bool]:
        key = (identity.tenant_id, identity.task_id)
        async with self._lock:
            previous = self._records.get(key)
            if previous is not None:
                self._validate(previous, identity, request_hash)
                return previous, False
            record = OperationRecord(
                identity.tenant_id, identity.task_id,
                remote_task_id(identity.tenant_id, identity.task_id), request_hash, identity.run_id,
            )
            self._records[key] = record
            return record, True

    @staticmethod
    def _validate(record: OperationRecord, identity: DelegationIdentity, request_hash: str) -> None:
        if record.request_sha256 != request_hash:
            raise A2AContractError("同一幂等操作的请求摘要发生变化")
        if record.run_id != identity.run_id:
            raise A2AAuthenticationError("同一幂等操作不得跨 Run 重放")

    async def close(self) -> None:
        return None


class SQLOperationStore(InMemoryOperationStore):
    """SDK PostgreSQL 引擎上的原子映射；唯一键阻止跨进程生成替代 Task。"""

    def __init__(self, engine, *, table_name: str = "datatalk_a2a_operations", create_table: bool = True):
        super().__init__()
        self.engine = engine
        self.table_name = table_name
        self.create_table = create_table
        self._initialized = False
        self._initialize_lock = asyncio.Lock()
        from sqlalchemy import Column, DateTime, MetaData, String, Table, UniqueConstraint

        self._metadata = MetaData()
        self.table = Table(
            table_name, self._metadata,
            Column("tenant_id", String(191), primary_key=True),
            Column("operation_id", String(191), primary_key=True),
            Column("remote_task_id", String(36), nullable=False),
            Column("request_sha256", String(64), nullable=False),
            Column("run_id", String(191), nullable=False),
            Column("created_at", DateTime(timezone=True), nullable=False),
            UniqueConstraint("tenant_id", "remote_task_id", name=f"uq_{table_name}_remote_task"),
        )

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return
            if self.create_table:
                async with self.engine.begin() as connection:
                    await connection.run_sync(self.table.create, checkfirst=True)
            self._initialized = True

    async def claim(self, identity: DelegationIdentity, request_hash: str) -> tuple[OperationRecord, bool]:
        from sqlalchemy import insert, select
        from sqlalchemy.exc import IntegrityError

        await self._ensure_initialized()
        record = OperationRecord(
            identity.tenant_id, identity.task_id,
            remote_task_id(identity.tenant_id, identity.task_id), request_hash, identity.run_id,
        )
        values = {
            "tenant_id": record.tenant_id, "operation_id": record.operation_id,
            "remote_task_id": record.remote_task_id, "request_sha256": record.request_sha256,
            "run_id": record.run_id, "created_at": datetime.now(timezone.utc),
        }
        try:
            async with self.engine.begin() as connection:
                await connection.execute(insert(self.table).values(**values))
            return record, True
        except IntegrityError:
            pass
        async with self.engine.connect() as connection:
            previous = (await connection.execute(select(self.table).where(
                self.table.c.tenant_id == identity.tenant_id,
                self.table.c.operation_id == identity.task_id,
            ))).mappings().one()
        existing = OperationRecord(
            previous["tenant_id"], previous["operation_id"], previous["remote_task_id"],
            previous["request_sha256"], previous["run_id"],
        )
        self._validate(existing, identity, request_hash)
        return existing, False

    async def close(self) -> None:
        await self.engine.dispose()


def postgres_task_stores(dsn: str, *, schema: str | None = None):
    """创建 SDK DatabaseTaskStore 与原子操作映射；DSN 只来自服务端环境。"""
    from sqlalchemy.ext.asyncio import create_async_engine
    from a2a.server.tasks import DatabaseTaskStore

    if dsn.startswith("postgresql://"):
        dsn = "postgresql+asyncpg://" + dsn.removeprefix("postgresql://")
    elif not dsn.startswith("postgresql+asyncpg://"):
        raise ValueError("E3 持久任务存储仅支持 PostgreSQL asyncpg DSN")
    options = {}
    if schema:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema):
            raise ValueError("A2A PostgreSQL Schema 格式无效")
        options["connect_args"] = {"server_settings": {"search_path": schema}}
    engine = create_async_engine(dsn, pool_pre_ping=True, **options)
    # 延迟导入避免 Legacy 默认加载 SDK；owner_resolver 在 server 中注入。
    return engine, DatabaseTaskStore, SQLOperationStore(engine)
