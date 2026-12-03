"""E1 PostgreSQL 运行连接池、线程归属与 Checkpointer 授权适配。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class TenantAccessError(PermissionError):
    """线程不存在、身份缺失或租户归属不匹配；统一拒绝以避免存在性泄漏。"""


@dataclass(frozen=True)
class WorkflowIdentity:
    tenant_id: str
    conversation_id: str | None = None


_BOUND_IDENTITY: ContextVar[WorkflowIdentity | None] = ContextVar(
    "datatalk_workflow_identity", default=None
)


def make_runtime_pool(
    dsn: str,
    *,
    schema: str = "public",
    min_size: int = 1,
    max_size: int = 4,
) -> ConnectionPool:
    """创建实际运行角色连接池，并在归还时清除租户上下文。"""
    if not schema or not schema.replace("_", "a").isalnum():
        raise ValueError("非法 PostgreSQL Schema 标识")

    def configure(conn: psycopg.Connection) -> None:
        conn.execute(
            sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema))
        )

    def reset(conn: psycopg.Connection) -> None:
        conn.rollback()
        conn.execute("SELECT set_config('datatalk.tenant_id', '', false)")

    return ConnectionPool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        kwargs={"autocommit": True, "row_factory": dict_row},
        configure=configure,
        reset=reset,
        timeout=10,
        open=True,
    )


class WorkflowThreadStore:
    """使用 Application Runtime Role 管理会话和全局唯一线程归属。"""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    @contextmanager
    def _tenant_transaction(self, tenant_id: str):
        if not tenant_id or not tenant_id.strip():
            raise TenantAccessError("缺少已验证租户身份")
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('datatalk.tenant_id', %s, true)", (tenant_id,)
                )
                yield conn

    def ensure_thread(
        self, *, tenant_id: str, conversation_id: str, thread_id: str
    ) -> dict[str, str]:
        if not conversation_id or not thread_id:
            raise ValueError("conversation_id 和 thread_id 不能为空")
        with self._tenant_transaction(tenant_id) as conn:
            conn.execute(
                "INSERT INTO conversation (tenant_id, conversation_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, conversation_id),
            )
            conversation = conn.execute(
                "SELECT tenant_id, conversation_id FROM conversation WHERE conversation_id=%s",
                (conversation_id,),
            ).fetchone()
            if not conversation:
                raise TenantAccessError("会话不存在或无权访问")
            conn.execute(
                """INSERT INTO workflow_thread (tenant_id, conversation_id, thread_id)
                   VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
                (tenant_id, conversation_id, thread_id),
            )
            row = conn.execute(
                """SELECT tenant_id, conversation_id, thread_id FROM workflow_thread
                   WHERE thread_id=%s""",
                (thread_id,),
            ).fetchone()
            if not row or row["conversation_id"] != conversation_id:
                raise TenantAccessError("线程不存在或租户／会话归属不匹配")
            return dict(row)

    def get_thread(self, *, tenant_id: str, thread_id: str) -> dict[str, str] | None:
        with self._tenant_transaction(tenant_id) as conn:
            row = conn.execute(
                """SELECT tenant_id, conversation_id, thread_id FROM workflow_thread
                   WHERE thread_id=%s""",
                (thread_id,),
            ).fetchone()
            return dict(row) if row else None


class ThreadAuthorizer:
    """在每次 Checkpoint 操作前通过 RLS 保护的 workflow_thread 验证归属。"""

    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def authorize(self, identity: WorkflowIdentity, thread_id: str) -> dict[str, str]:
        if not identity.tenant_id or not thread_id:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('datatalk.tenant_id', %s, true)",
                    (identity.tenant_id,),
                )
                row = conn.execute(
                    """SELECT tenant_id, conversation_id, thread_id FROM workflow_thread
                       WHERE thread_id=%s""",
                    (thread_id,),
                ).fetchone()
        if not row:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        if row["tenant_id"] != identity.tenant_id:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        if identity.conversation_id and row["conversation_id"] != identity.conversation_id:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        return dict(row)


class AuthorizedPostgresSaver(BaseCheckpointSaver[str]):
    """同步／异步入口都执行相同租户授权；不在框架表上伪造 tenant 列。"""

    def __init__(self, delegate: PostgresSaver, authorizer: ThreadAuthorizer):
        super().__init__(serde=delegate.serde)
        self.delegate = delegate
        self.authorizer = authorizer

    @classmethod
    def from_dsn(cls, dsn: str, *, schema: str = "public", max_size: int = 4):
        saver_pool = make_runtime_pool(dsn, schema=schema, max_size=max_size)
        auth_pool = make_runtime_pool(dsn, schema=schema, max_size=max_size)
        try:
            return cls(PostgresSaver(saver_pool), ThreadAuthorizer(auth_pool))
        except Exception:
            saver_pool.close()
            auth_pool.close()
            raise

    def close(self) -> None:
        for pool in (getattr(self.delegate, "conn", None), self.authorizer.pool):
            if hasattr(pool, "close"):
                pool.close()

    @contextmanager
    def bind_identity(self, *, tenant_id: str, conversation_id: str | None = None):
        if not tenant_id or not tenant_id.strip():
            raise TenantAccessError("Checkpoint 访问被拒绝")
        token = _BOUND_IDENTITY.set(WorkflowIdentity(tenant_id, conversation_id))
        try:
            yield self
        finally:
            _BOUND_IDENTITY.reset(token)

    def _authorize(self, config: RunnableConfig | None) -> str:
        configurable = dict((config or {}).get("configurable") or {})
        thread_id = str(configurable.get("thread_id") or "")
        configured_tenant = configurable.get("tenant_id")
        configured_conversation = configurable.get("conversation_id")
        bound = _BOUND_IDENTITY.get()
        if bound and configured_tenant and configured_tenant != bound.tenant_id:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        if bound and configured_conversation and bound.conversation_id and configured_conversation != bound.conversation_id:
            raise TenantAccessError("Checkpoint 访问被拒绝")
        identity = bound or WorkflowIdentity(
            str(configured_tenant or ""),
            str(configured_conversation) if configured_conversation else None,
        )
        self.authorizer.authorize(identity, thread_id)
        return thread_id

    def setup(self) -> None:
        raise PermissionError("Checkpointer Runtime Role 不得执行 setup／DDL；请使用 Migration Role")

    def get_next_version(self, current: str | None, channel: None) -> str:
        return self.delegate.get_next_version(current, channel)

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        self._authorize(config)
        return self.delegate.get_tuple(config)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        thread_id = self._authorize(config)
        if before is not None:
            before_thread = self._authorize(before)
            if before_thread != thread_id:
                raise TenantAccessError("Checkpoint 访问被拒绝")
        return self.delegate.list(config, filter=filter, before=before, limit=limit)

    def put(self, config: RunnableConfig, checkpoint, metadata, new_versions):
        self._authorize(config)
        return self.delegate.put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config: RunnableConfig, writes, task_id: str, task_path: str = "") -> None:
        self._authorize(config)
        return self.delegate.put_writes(config, writes, task_id, task_path)

    def delete_thread(self, thread_id: str | RunnableConfig) -> None:
        if isinstance(thread_id, dict):
            config = thread_id
            resolved = self._authorize(config)
        else:
            resolved = self._authorize({"configurable": {"thread_id": str(thread_id)}})
        self.delegate.delete_thread(resolved)

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(self, config: RunnableConfig | None, **kwargs):
        values = await asyncio.to_thread(lambda: list(self.list(config, **kwargs)))
        for value in values:
            yield value

    async def aput(self, config: RunnableConfig, checkpoint, metadata, new_versions):
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(self, config: RunnableConfig, writes, task_id: str, task_path: str = "") -> None:
        return await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str | RunnableConfig) -> None:
        return await asyncio.to_thread(self.delete_thread, thread_id)


__all__ = [
    "AuthorizedPostgresSaver", "TenantAccessError", "ThreadAuthorizer",
    "WorkflowIdentity", "WorkflowThreadStore", "make_runtime_pool",
]
