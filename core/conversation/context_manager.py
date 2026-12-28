"""显式对话上下文管理器。

职责：
- 以结构化方式保存当前任务状态（不依赖 LLM 自己记忆历史）。
- 支持版本管理（乐观锁，防止并发覆盖）。
- 支持并发隔离（按 conversation_id 加锁 + SQLite 事务）。
- 支持会话恢复后重建最近一次任务状态。
- 为 Router / Agent 提供指代解析所需的最近实体引用。

存储：与 ConversationStore 共用 SQLite 文件，独立表 conversation_contexts。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from loguru import logger

from ..database_id import decode_database_id, same_database_id
from .database import ConversationDatabase

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_contexts (
    conversation_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS conversation_contexts_idx_updated
    ON conversation_contexts (updated_at);
"""


_CONTEXT_COLUMNS = {"conversation_id", "version", "state"}


def _context_columns(conn: sqlite3.Connection) -> set[str]:
    columns = conn.execute("""
        SELECT lower(c.name) FROM sqlite_master AS m
        CROSS JOIN pragma_table_info(m.name) AS c
        WHERE m.type = 'table' AND m.name = 'conversation_contexts' COLLATE NOCASE
    """)
    return {row[0] for row in columns}


def has_context_schema(conn: sqlite3.Connection) -> bool:
    """检查上下文表的基本结构，支持未创建时间索引的旧库，避免删除同名业务表数据。"""
    return _CONTEXT_COLUMNS <= _context_columns(conn)


def invalidate_context(conn: sqlite3.Connection, conversation_id: str, now: float) -> None:
    """删除消息或首次绑定草稿时清空旧任务，同时使其他窗口的旧版本失效。"""
    columns = _context_columns(conn)
    if not _CONTEXT_COLUMNS <= columns:
        return
    sql = "UPDATE conversation_contexts SET state = '{}', version = version + 1"
    params = ()
    if "updated_at" in columns:
        sql += ", updated_at = ?"
        params = (now,)
    changed = conn.execute(sql + " WHERE conversation_id = ?", (*params, conversation_id))
    if not changed.rowcount and {"created_at", "updated_at"} <= columns:
        # 第一轮问答刚提交、任务尚未写入时，旧窗口持有的是版本 0。
        conn.execute(
            "INSERT INTO conversation_contexts (conversation_id, version, state, created_at, updated_at)"
            " VALUES (?, 1, '{}', ?, ?)",
            (conversation_id, now, now),
        )


@dataclass
class TaskState:
    """当前活跃任务的可序列化状态。"""

    intent: Optional[str] = None
    agent: Optional[str] = None
    requirement: Optional[str] = None
    sql: Optional[str] = None
    dialect: Optional[str] = None
    database_connection_id: str | int | None = None
    database_name: Optional[str] = None
    tables: List[str] = field(default_factory=list)
    columns: List[str] = field(default_factory=list)
    pending_parameters: Dict[str, Any] = field(default_factory=dict)
    last_execution_result: Optional[Dict[str, Any]] = None
    last_metadata_object: Optional[Dict[str, Any]] = None
    # 最近一次 Router 判定，用于调试与澄清恢复
    last_route: Optional[Dict[str, Any]] = None
    # 只用于继续分析同一条 SQL。不能作为已验证的查询、历史示例或执行授权。
    discussion_sql: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Optional[Dict[str, Any]]) -> "TaskState":
        payload = payload or {}
        return cls(
            intent=payload.get("intent"),
            agent=payload.get("agent"),
            requirement=payload.get("requirement"),
            sql=payload.get("sql"),
            dialect=payload.get("dialect"),
            database_connection_id=payload.get("database_connection_id"),
            database_name=payload.get("database_name"),
            tables=list(payload.get("tables") or []),
            columns=list(payload.get("columns") or []),
            pending_parameters=dict(payload.get("pending_parameters") or {}),
            last_execution_result=payload.get("last_execution_result"),
            last_metadata_object=payload.get("last_metadata_object"),
            last_route=payload.get("last_route"),
            discussion_sql=payload.get("discussion_sql"),
        )


@dataclass
class ConversationContext:
    """完整会话上下文：任务状态 + 最近实体引用 + 版本号。"""

    conversation_id: str
    version: int = 0  # 未持久化时为 0，每次保存后递增
    task: TaskState = field(default_factory=TaskState)
    recent_message_ids: List[int] = field(default_factory=list)
    # 显式记录最近提及的实体，用于解析「它」「这个表」「刚才的 SQL」
    recent_tables: List[str] = field(default_factory=list)
    recent_columns: List[str] = field(default_factory=list)
    recent_sqls: List[str] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "version": self.version,
            "task": self.task.to_dict(),
            "recent_message_ids": list(self.recent_message_ids),
            "recent_tables": list(self.recent_tables),
            "recent_columns": list(self.recent_columns),
            "recent_sqls": list(self.recent_sqls),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "ConversationContext":
        return cls(
            conversation_id=payload["conversation_id"],
            version=int(payload.get("version") or 1),
            task=TaskState.from_dict(payload.get("task")),
            recent_message_ids=list(payload.get("recent_message_ids") or []),
            recent_tables=list(payload.get("recent_tables") or []),
            recent_columns=list(payload.get("recent_columns") or []),
            recent_sqls=list(payload.get("recent_sqls") or []),
            updated_at=float(payload.get("updated_at") or time.time()),
        )

    def snapshot_for_prompt(self) -> Dict[str, Any]:
        """提供给 Router / Agent 的紧凑上下文快照。"""
        return {
            "conversation_id": self.conversation_id,
            "version": self.version,
            "current_task": self.task.to_dict(),
            "recent_tables": list(self.recent_tables[-5:]),
            "recent_columns": list(self.recent_columns[-10:]),
            "has_recent_sql": bool(self.recent_sqls),
            "recent_message_ids": list(self.recent_message_ids[-10:]),
        }


class ContextConflictError(RuntimeError):
    """上下文版本冲突，说明有并发更新。"""


class ConversationContextManager:
    """显式上下文管理器（线程安全 + 乐观锁版本控制）。"""

    def __init__(self, db_path: str | ConversationDatabase, max_recent_sqls: int = 5, *,
                 require_conversation: bool = False):
        self._max_recent_sqls = max(1, int(max_recent_sqls))
        self._require_conversation = require_conversation
        self._owns_database = not isinstance(db_path, ConversationDatabase)
        self._database = ConversationDatabase(db_path) if self._owns_database else db_path
        self._path = self._database.path
        self._lock = self._database.lock
        # 细粒度锁：避免不同会话互相阻塞
        self._session_locks: Dict[str, threading.RLock] = {}
        self._ensure_schema()

    @property
    def requires_conversation(self) -> bool:
        """工作台任务必须属于尚未删除的会话，独立工具可以自行提供任务 ID。"""
        return self._require_conversation

    def _connect(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._database.connect()

    def close(self) -> None:
        if self._owns_database:
            self._database.close()

    def _ensure_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
        logger.info(f"对话上下文管理器已就绪：{self._path}")

    def _session_lock(self, conversation_id: str) -> threading.RLock:
        with self._lock:
            if conversation_id not in self._session_locks:
                self._session_locks[conversation_id] = threading.RLock()
            return self._session_locks[conversation_id]

    # ==================== 读取 ====================

    def get_context(self, conversation_id: str) -> ConversationContext:
        """加载上下文；不存在时返回空上下文（不自动持久化）。

        未持久化的上下文 version 为 0，首次保存后变为 1，之后每次保存递增。
        """
        # 工具与界面共用 UUID 格式。界面不读无主记录，也不凭 ID 格式清除它们。
        query = "SELECT * FROM conversation_contexts WHERE conversation_id = ?"
        if self._require_conversation:
            query += " AND EXISTS (SELECT 1 FROM conversations WHERE id = conversation_contexts.conversation_id)"
        with self._session_lock(conversation_id), self._connect() as conn:
            row = conn.execute(query, (conversation_id,)).fetchone()
        if not row:
            return ConversationContext(conversation_id=conversation_id, version=0)
        state = self._parse_state(row["state"])
        state["conversation_id"] = conversation_id
        state["version"] = int(row["version"])
        state["updated_at"] = float(row["updated_at"])
        return ConversationContext.from_dict(state)

    def get_prompt_context(self, conversation_id: str) -> Dict[str, Any]:
        return self.get_context(conversation_id).snapshot_for_prompt()

    # ==================== 写入（带版本控制） ====================

    def save_context(
        self,
        context: ConversationContext,
        *,
        expected_version: Optional[int] = None,
        expected_reply_id: Optional[int] = None,
    ) -> ConversationContext:
        """保存上下文，使用乐观锁防止并发覆盖。

        Args:
            context: 要保存的上下文对象。
            expected_version: 期望的当前版本；为 None 时使用 context.version。
                              若与数据库不一致则抛出 ContextConflictError。

        Returns:
            保存后的新上下文（version 已递增）。
        """
        conversation_id = context.conversation_id
        expected = expected_version if expected_version is not None else context.version
        now = time.time()
        context.updated_at = now

        with self._session_lock(conversation_id), self._lock, self._connect() as conn:
            # 在读取版本和会话状态前获得写锁，防止其他连接在检查与写入之间删除会话。
            conn.execute("BEGIN IMMEDIATE")
            if self._require_conversation or expected_reply_id is not None:
                conversation = conn.execute(
                    "SELECT database_id, database_id_type, target_revision FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if not conversation:
                    raise ContextConflictError("会话不存在或已删除，无法保存上下文")
                bound = decode_database_id(conversation["database_id"], conversation["database_id_type"])
                revision = conversation["target_revision"]
                task_target = context.task.database_connection_id
                if ((conversation["database_id"] is not None and bound is None)
                        or (isinstance(bound, str) and bound.startswith("live:") and not revision)
                        or (task_target is not None and not same_database_id(task_target, bound))):
                    raise ContextConflictError("任务与会话的目标数据库不一致，无法保存上下文")
            if expected_reply_id is not None:
                reply = conn.execute(
                    """SELECT id, role, meta FROM chat_messages
                       WHERE conversation_id = ? ORDER BY id DESC LIMIT 1""",
                    (conversation_id,),
                ).fetchone()
                if not reply or reply["id"] != expected_reply_id or reply["role"] != "assistant":
                    raise ContextConflictError("回复或目标数据库已变更，无法覆盖上下文")
                # 保留 JSON 原始类型，避免 SQLite json_extract 把 false 当成整数 0。
                try:
                    meta = json.loads(reply["meta"])
                    target = meta.get("database_connection_id")
                    if target is None:
                        target = meta.get("db_target")
                except (TypeError, ValueError, AttributeError) as exc:
                    raise ContextConflictError("无法确认回复的目标数据库") from exc
                if (not same_database_id(target, bound) or meta.get("target_revision") != revision
                        or (meta.get("db_target") is not None and not same_database_id(meta["db_target"], bound))):
                    raise ContextConflictError("回复或目标数据库已变更，无法覆盖上下文")
            row = conn.execute(
                "SELECT version FROM conversation_contexts WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            current_version = int(row["version"]) if row else 0

            if current_version != expected:
                raise ContextConflictError(
                    f"上下文版本冲突：conversation_id={conversation_id}, "
                    f"expected={expected}, actual={current_version}"
                )

            new_version = current_version + 1
            context.version = new_version
            state = context.to_dict()
            # version / updated_at 由表字段单独维护，state 内保留副本便于调试
            payload = json.dumps(state, ensure_ascii=False)

            if row:
                conn.execute(
                    "UPDATE conversation_contexts"
                    " SET version = ?, state = ?, updated_at = ?"
                    " WHERE conversation_id = ?",
                    (new_version, payload, now, conversation_id),
                )
            else:
                conn.execute(
                    "INSERT INTO conversation_contexts"
                    " (conversation_id, version, state, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (conversation_id, new_version, payload, now, now),
                )
        return context

    def update_context_atomically(
        self,
        conversation_id: str,
        updater: Any,
    ) -> ConversationContext:
        """在单个会话锁内完成「读取 → 修改 → 保存」，避免并发竞态。

        Args:
            conversation_id: 会话 ID。
            updater: 接收 ConversationContext 并原地修改的回调函数。

        Returns:
            保存后的新上下文。
        """
        with self._session_lock(conversation_id):
            context = self.get_context(conversation_id)
            updater(context)
            return self.save_context(context)

    def update_task(
        self,
        conversation_id: str,
        *,
        expected_version: Optional[int] = None,
        **task_updates: Any,
    ) -> ConversationContext:
        """便捷方法：更新任务状态并保存。"""
        context = self.get_context(conversation_id)
        if expected_version is not None:
            context.version = expected_version
        if "sql" in task_updates:
            context.task.discussion_sql = None
        for key, value in task_updates.items():
            if not hasattr(context.task, key):
                raise ValueError(f"未知任务字段：{key}")
            setattr(context.task, key, value)
        return self.save_context(context, expected_version=context.version)

    def apply_response(
        self,
        conversation_id: str,
        response: Any,
        *,
        message_id: Optional[int] = None,
        expected_version: Optional[int] = None,
        expected_reply_id: Optional[int] = None,
    ) -> ConversationContext:
        """根据 AgentResponse 更新上下文。

        response.context_update 支持 task 字段与 recent_* 字段；
        同时自动记录最近 SQL、表、字段，供后续指代解析。
        """
        context = self.get_context(conversation_id)
        if expected_version is not None:
            context.version = expected_version

        update = getattr(response, "context_update", None) or {}
        if update.get("reset_topic"):
            context.task = TaskState()
            context.recent_sqls.clear()
            context.recent_tables.clear()
            context.recent_columns.clear()
            context.recent_message_ids.clear()
        task_update = update.get("task") or {}
        if "sql" in task_update:
            context.task.discussion_sql = None
        for key, value in task_update.items():
            if hasattr(context.task, key):
                setattr(context.task, key, value)

        # 自动沉淀最近实体
        if context.task.sql:
            self._append_recent(context.recent_sqls, context.task.sql, self._max_recent_sqls)
        for table in context.task.tables or []:
            self._append_recent(context.recent_tables, table, 10)
        for column in context.task.columns or []:
            self._append_recent(context.recent_columns, column, 20)

        if message_id is not None:
            self._append_recent(context.recent_message_ids, message_id, 50)

        return self.save_context(
            context, expected_version=context.version, expected_reply_id=expected_reply_id
        )

    # ==================== 任务状态恢复 ====================

    def restore_task(self, conversation_id: str) -> Optional[TaskState]:
        """会话恢复时重建最近任务状态；无任务时返回 None。"""
        context = self.get_context(conversation_id)
        task = context.task
        if not any(
            [
                task.intent,
                task.agent,
                task.requirement,
                task.sql,
                task.database_connection_id is not None,
            ]
        ):
            return None
        return task

    def clear_task(self, conversation_id: str) -> ConversationContext:
        """清空当前任务（例如用户明确开始新任务），保留最近实体引用。"""
        context = self.get_context(conversation_id)
        context.task = TaskState()
        return self.save_context(context)

    def delete_context(self, conversation_id: str) -> None:
        """删除会话时同步删除上下文。"""
        with self._session_lock(conversation_id), self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM conversation_contexts WHERE conversation_id = ?",
                (conversation_id,),
            )

    # ==================== 指代解析辅助 ====================

    def resolve_reference(
        self, conversation_id: str, reference_type: str
    ) -> Optional[Any]:
        """根据显式上下文解析常见指代。

        reference_type:
        - table: 最近一张表
        - tables: 最近表列表
        - column: 最近一个字段
        - sql: 最近一条 SQL
        - database: 当前数据库连接 ID
        """
        context = self.get_context(conversation_id)
        if reference_type == "table":
            return context.recent_tables[-1] if context.recent_tables else None
        if reference_type == "tables":
            return list(context.recent_tables)
        if reference_type == "column":
            return context.recent_columns[-1] if context.recent_columns else None
        if reference_type == "sql":
            return context.recent_sqls[-1] if context.recent_sqls else None
        if reference_type == "database":
            return context.task.database_connection_id
        return None

    # ==================== 内部工具 ====================

    @staticmethod
    def _parse_state(raw: str) -> Dict[str, Any]:
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            logger.warning("上下文状态 JSON 解析失败，使用空状态")
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _append_recent(items: List[Any], value: Any, limit: int) -> None:
        if value is None:
            return
        # 去重并保持最新在最后
        try:
            items.remove(value)
        except ValueError:
            pass
        items.append(value)
        if len(items) > limit:
            del items[: len(items) - limit]


def generate_context_id() -> str:
    """生成新的上下文标识（测试/工具用途）。"""
    return uuid.uuid4().hex
