"""对话工作台 - 会话与消息存储。

基于 SQLite 单文件库（与应用库同文件、独立表）：
- conversations：会话元数据 + 长期记忆（摘要与事实）
- chat_messages：消息流（用户/助手），含 SQL、执行状态与反馈
"""
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from ..database_id import database_id_type, decode_database_id, same_database_id
from .context_manager import has_context_schema, invalidate_context
from .database import ConversationDatabase
from .messages import current_topic

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新会话',
    database_id TEXT,
    database_id_type TEXT,
    target_revision TEXT,
    database_name TEXT,
    summary TEXT NOT NULL DEFAULT '',
    facts TEXT NOT NULL DEFAULT '[]',
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS conversations_idx_updated_at ON conversations (updated_at);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    sql TEXT,
    status TEXT,
    error TEXT,
    thinking TEXT,
    row_count INTEGER,
    duration_ms INTEGER,
    feedback INTEGER,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_messages_idx_conversation ON chat_messages (conversation_id, id);
CREATE INDEX IF NOT EXISTS chat_messages_idx_assistant
    ON chat_messages (conversation_id) WHERE role = 'assistant';
"""

_DEFAULT_TITLE = "新会话"

# 名称仅用于显示。旧会话可能混有多个目标的回复，按会话和完整来源倒序查找。
# CASE 避免已保存快照时再读消息，名称和来源由同一个 JSON 解析器校验。
_LIST_CONVERSATIONS = """
SELECT c.*, CASE WHEN NULLIF(trim(c.database_name), '') IS NULL
    AND c.database_id_type IN ('text', 'integer') THEN (
    SELECT dt_reply_name(CAST(m.meta AS BLOB), c.database_id, c.database_id_type,
                         c.target_revision) AS recovered_name
    FROM chat_messages m
    WHERE m.conversation_id = c.id AND m.role = 'assistant'
      AND CASE WHEN json_valid(m.meta) THEN json_type(m.meta, '$.db_name') = 'text' END
      AND recovered_name IS NOT NULL
    ORDER BY m.id DESC LIMIT 1
) END AS previous_database_name
FROM conversations c
"""

# updated_at 同时用于条件提交。时间回拨或两次写入落在同一微秒时也要推进版本。
_NEXT_UPDATED_AT = "MAX(?, updated_at + 0.000001)"

# 不同 Streamlit 窗口各有一个 Store 实例，但同一数据库的同一会话只能有一轮在生成。
_active_turns: set[tuple[Path | ConversationDatabase, str]] = set()
_turn_lock = threading.Lock()


def _display_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        # 孤立的 UTF-16 代理字符能通过 SQLite json_valid，但不能作为 UTF-8 文本返回。
        return None
    return value.strip() or None


def _reply_name(meta: dict) -> str | None:
    return None if meta.get("history_preview") else _display_name(meta.get("db_name"))


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("消息元数据包含重复字段")
    return result


def _parse_meta(raw: str | bytes) -> dict | None:
    """与消息读取采用同一解析方式，避免 SQLite 和 Python 对重复键取值不同。"""
    try:
        meta = json.loads(raw, object_pairs_hook=_unique_fields)
    except (TypeError, ValueError, RecursionError):
        return None
    return meta if isinstance(meta, dict) else None


def _decode_message(row: sqlite3.Row) -> dict:
    item = dict(row)
    meta = _parse_meta(item["meta"])
    if meta is None:
        # 不能把损坏的来源当成旧版正常的空元数据，尤其是重新生成时。
        item["meta_invalid"] = True
    item["meta"] = meta or {}
    return item


def _scoped_meta(raw, target, revision, *, execution=False) -> dict | None:
    meta = _parse_meta(raw)
    if (meta is None or target is None or meta.get("history_preview")
            or meta.get("target_revision") != revision):
        return None
    db_target = meta.get("db_target")
    source = meta.get("database_connection_id", db_target)
    if db_target is not None and not same_database_id(db_target, target):
        return None
    if execution:
        if not meta.get("execution_allowed", True):
            return None
        if isinstance(target, str) and target.startswith("live:"):
            if not revision or db_target != target:
                return None
        elif source is None and db_target is None:
            return meta
    return meta if same_database_id(source, target) else None


def _historical_name(raw, database_id, kind, revision) -> str | None:
    meta = _scoped_meta(raw, decode_database_id(database_id, kind), revision)
    return _display_name(meta.get("db_name")) if meta is not None else None


def _can_execute(raw, database_id, kind, revision) -> bool:
    target = decode_database_id(database_id, kind)
    return _scoped_meta(raw, target, revision, execution=True) is not None


def _execution_filter(expected_target: tuple[str, str | int | None] | None) -> tuple[str, tuple]:
    """即使回写只提供执行 ID，也要复核原回复仍符合会话绑定。"""
    sql = """ AND EXISTS (
        SELECT 1 FROM conversations c WHERE c.id = chat_messages.conversation_id
          AND dt_can_execute(CAST(meta AS BLOB), c.database_id, c.database_id_type, c.target_revision)
    """
    params = ()
    if expected_target is not None:
        sql += " AND (c.id, c.database_id, c.database_id_type) IS (?, ?, ?)"
        params = (*expected_target, database_id_type(expected_target[1]))
    return sql + ")", params


class ConversationStore:
    """会话存储：对话 CRUD、消息流、长期记忆字段。

    文件库按调用连接，内存库与同一应用内的任务上下文共享连接和锁。
    """

    def __init__(self, path: str, max_conversations: int = 500):
        self._max = max(1, int(max_conversations))
        self.database = ConversationDatabase(path)
        self._path = self.database.path
        self._lock = self.database.lock
        self._ensure_schema()

    # ==================== 生命周期 ====================

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self.database.connect() as conn:
            conn.create_function("dt_can_execute", 4, _can_execute, deterministic=True)
            yield conn

    def _ensure_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
            if "database_name" not in columns:
                conn.execute("ALTER TABLE conversations ADD COLUMN database_name TEXT")
            if "target_revision" not in columns:
                # 无法从现有连接配置推断旧消息生成时使用的物理数据库。
                conn.execute("ALTER TABLE conversations ADD COLUMN target_revision TEXT")
            if "database_id_type" not in columns:
                conn.execute("ALTER TABLE conversations ADD COLUMN database_id_type TEXT")
                # 整数和同形文本在旧库中都被转为 TEXT，不能根据最近一条消息猜测当前选择。
                conn.execute("""
                    UPDATE conversations SET database_id_type = 'text'
                    WHERE database_id IS NOT NULL AND CAST(CAST(database_id AS INTEGER) AS TEXT) <> database_id
                """)
        logger.info(f"会话存储已就绪：{self._path}")

    def close(self) -> None:
        self.database.close()

    # ==================== 会话 CRUD ====================

    def create_conversation(self, title: str = _DEFAULT_TITLE,
                            database_id: str | int | None = None, *,
                            target_revision: str | None = None,
                            database_name: str | None = None) -> str:
        with self._lock, self._connect() as conn:
            return self._create_locked(conn, title, database_id, target_revision, database_name)

    def _create_locked(self, conn: sqlite3.Connection, title: str, database_id: str | int | None,
                       target_revision: str | None, database_name: str | None, *,
                       preserve_id: str | None = None) -> str:
        if target_revision is not None and not self._bound(database_id, target_revision):
            raise ValueError("目标版本需要有效的数据库和非空版本标识")
        cid = uuid.uuid4().hex
        now = time.time()
        conn.execute(
            """INSERT INTO conversations
               (id, title, database_id, database_id_type, target_revision, database_name, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cid, title or _DEFAULT_TITLE, database_id, database_id_type(database_id), target_revision,
             _display_name(database_name) if database_id is not None else None, now, now),
        )
        self._prune_locked(conn, keep_id=cid, preserve_id=preserve_id)
        return cid

    @staticmethod
    def _decode_conversation(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        target = decode_database_id(item["database_id"], item.pop("database_id_type"))
        if item["database_id"] is not None and target is None:
            item["database_id_ambiguous"] = True
        item["database_id"] = target
        previous = item.pop("previous_database_name", None)
        item["database_name"] = (
            _display_name(item.get("database_name")) or _display_name(previous)
        ) if target is not None else None
        return item

    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
        return self._decode_conversation(row) if row else None

    def count_graph_conversations(self, database_id: str | int) -> int:
        """只统计已明确绑定目标知识库的会话，排除旧版中 ID 类型不确定的记录。"""
        with self._connect() as conn:
            return conn.execute(
                "SELECT count(*) FROM conversations WHERE database_id = ? AND database_id_type = ?",
                (str(database_id), database_id_type(database_id)),
            ).fetchone()[0]

    def list_conversations(self, limit: int = 200,
                           search: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = _LIST_CONVERSATIONS
        params: List[Any] = []
        if search:
            sql += " WHERE title LIKE ?"
            params.append(f"%{search}%")
        sql += " ORDER BY c.updated_at DESC, c.rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            conn.create_function("dt_reply_name", 4, _historical_name, deterministic=True)
            rows = conn.execute(sql, params).fetchall()
        return [self._decode_conversation(r) for r in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> None:
        title = (title or "").strip() or _DEFAULT_TITLE
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE conversations SET title = ?, updated_at = {_NEXT_UPDATED_AT} WHERE id = ?",
                (title, time.time(), conversation_id),
            )

    def delete_conversation(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            self._delete_locked(conn, conversation_id)

    @staticmethod
    def _delete_locked(conn: sqlite3.Connection, conversation_id: str) -> None:
        """兼容未声明级联外键的旧库，消息和任务上下文都在同一事务内清理。"""
        conn.execute("DELETE FROM chat_messages WHERE conversation_id = ?", (conversation_id,))
        deleted = conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        # 允许单独使用 ConversationStore，不能要求上下文管理器已经初始化。
        if deleted.rowcount and has_context_schema(conn):
            conn.execute(
                "DELETE FROM conversation_contexts WHERE conversation_id = ?", (conversation_id,)
            )

    @staticmethod
    def _bound(database_id: str | int | None, revision: str | None) -> bool:
        """知识库 ID 自身标识目标，活体连接还必须能核对连接版本。"""
        if revision is not None and (not isinstance(revision, str) or not revision.strip()):
            return False
        if type(database_id) is int:
            return True
        if type(database_id) is not str or not database_id.strip():
            return False
        return not database_id.startswith("live:") or revision is not None

    def bind_or_create(
        self, conversation_id: str, database_id: str | int, *,
        target_revision: str | None = None, expected_updated_at: float | None = None,
        database_name: str | None = None,
    ) -> str | None:
        """首次绑定空白草稿。更换已绑定目标时另开会话，页面过期时不做任何修改。"""
        return self._bind(conversation_id, database_id, target_revision, expected_updated_at,
                          allow_new=True, database_name=database_name)

    def set_database(self, conversation_id: str, database_id: str | int | None, *,
                     target_revision: str | None = None) -> None:
        """兼容仅设置原会话的调用方，不允许它们忽略切库后的新 ID。"""
        self._bind(conversation_id, database_id, target_revision, None, allow_new=False)

    def _bind(self, conversation_id: str, database_id: str | int | None,
              target_revision: str | None, expected_updated_at: float | None, *,
              allow_new: bool, database_name: str | None = None) -> str | None:
        if not self._bound(database_id, target_revision):
            if allow_new:
                return None
            raise ValueError("请选择有效的数据库目标及版本")
        with self._lock, self._connect() as conn:
            # 不同窗口可能同时选择不同的首个目标。读取草稿之前先获取 SQLite 写锁。
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT database_id, database_id_type, target_revision, updated_at, message_count,
                          EXISTS(SELECT 1 FROM chat_messages WHERE conversation_id = c.id) AS has_messages
                   FROM conversations c WHERE id = ?""",
                (conversation_id,),
            ).fetchone()
            if not row or (expected_updated_at is not None and row["updated_at"] != expected_updated_at):
                return None
            current = decode_database_id(row["database_id"], row["database_id_type"])
            if same_database_id(current, database_id) and row["target_revision"] == target_revision:
                return conversation_id
            # 旧连接缺少版本、旧数字 ID 无法区分类型时，原会话仍可能有摘要及任务。
            # 只有从未记录目标且没有消息的草稿才可以原地绑定。
            if row["database_id"] is not None or row["message_count"] or row["has_messages"]:
                if not allow_new:
                    raise ValueError("会话已绑定数据库或已有消息，切换目标请使用 bind_or_create")
                return self._create_locked(
                    conn, _DEFAULT_TITLE, database_id, target_revision, database_name,
                    preserve_id=conversation_id,
                )
            now = time.time()
            conn.execute(
                f"""UPDATE conversations SET database_id = ?, database_id_type = ?, target_revision = ?,
                    database_name = ?, summary = '', facts = '[]', updated_at = {_NEXT_UPDATED_AT} WHERE id = ?""",
                (database_id, database_id_type(database_id), target_revision,
                 _display_name(database_name), now, conversation_id),
            )
            invalidate_context(conn, conversation_id, now)
            return conversation_id

    def touch(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE conversations SET updated_at = {_NEXT_UPDATED_AT} WHERE id = ?",
                (time.time(), conversation_id),
            )

    def _prune_locked(self, conn: sqlite3.Connection, *, keep_id: str,
                      preserve_id: str | None = None) -> None:
        """总是为本次创建的会话留位，避免时钟回拨时返回已被删除的 ID。"""
        row = conn.execute("SELECT COUNT(*) AS c FROM conversations").fetchone()
        excess = int(row["c"]) - self._max
        if excess <= 0:
            return
        stale = conn.execute(
            """SELECT id FROM conversations WHERE id <> ?
               ORDER BY id IS ?, updated_at, rowid LIMIT ?""",
            (keep_id, preserve_id, excess),
        ).fetchall()
        for r in stale:
            self._delete_locked(conn, r["id"])
        logger.info(f"会话存储 pruning：清理 {len(stale)} 个旧会话")

    # ==================== 长期记忆 ====================

    def update_memory(self, conversation_id: str, summary: str,
                      facts: List[str], *, expected_revision: tuple | None = None) -> bool:
        """摘要生成时不占数据库锁，提交时同时核对会话及旧摘要、事实。"""
        sql = "UPDATE conversations SET summary = ?, facts = ? WHERE id = ?"
        params = (summary or "", json.dumps(facts or [], ensure_ascii=False), conversation_id)
        if expected_revision is not None:
            sql += (" AND (database_id, database_id_type, target_revision, updated_at, summary, facts)"
                    " IS (?, ?, ?, ?, ?, ?)")
            params += expected_revision
        with self._lock, self._connect() as conn:
            return bool(conn.execute(sql, params).rowcount)

    def get_memory(self, conversation_id: str) -> Dict[str, Any]:
        return self._decode_memory(self.get_conversation(conversation_id) or {})

    @staticmethod
    def _decode_memory(conv: dict) -> Dict[str, Any]:
        try:
            facts = json.loads(conv.get("facts") or "[]")
        except (TypeError, ValueError):
            facts = []
        if not isinstance(facts, list) or not all(isinstance(f, str) for f in facts):
            facts = []
        return {"summary": conv.get("summary") or "", "facts": facts}

    def memory_snapshot(self, conversation_id: str, limit: int, *, before_id: int | None = None,
                        database_id: str | int | None = None, expected_updated_at: float | None = None):
        """在同一读事务中核对来源并取出记忆，避免检查后混入另一窗口的消息。"""
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                """SELECT database_id, database_id_type, target_revision, updated_at, summary, facts
                   FROM conversations WHERE id = ?""",
                (conversation_id,),
            ).fetchone()
            if not row or (expected_updated_at is not None and row["updated_at"] != expected_updated_at):
                return None
            bound = decode_database_id(row["database_id"], row["database_id_type"])
            if row["database_id"] is not None and not self._bound(bound, row["target_revision"]):
                return None
            if database_id is None:
                database_id = bound
            if database_id is not None and (
                not same_database_id(database_id, bound)
                or self._has_other_database_messages(conn, conversation_id, database_id)
            ):
                return None
            messages = self._read_messages(conn, conversation_id, limit, before_id)
            # 旧摘要没有对应消息的时间边界，重试不能使用可能包含原回答的摘要。
            memory = self._decode_memory(dict(row)) if before_id is None else {}
            return memory, current_topic(messages), tuple(row)

    # ==================== 消息流 ====================

    @contextmanager
    def generation(self, conversation_id: str) -> Iterator[int | None]:
        """非阻塞地占用本进程的会话，返回提交时需核对的尾消息 ID。"""
        source = self.database if self._path == ":memory:" else Path(self._path).resolve()
        key = (source, conversation_id)
        with _turn_lock:
            acquired = key not in _active_turns
            if acquired:
                _active_turns.add(key)
        if not acquired:
            yield None
            return
        try:
            with self._connect() as conn:
                tail = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM chat_messages WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()[0]
            # 调用模型时不持有线程锁或数据库事务。
            yield tail
        finally:
            with _turn_lock:
                _active_turns.remove(key)

    @staticmethod
    def _insert_message(conn, conversation_id, role, content, sql, status,
                        error, thinking, meta, now) -> int:
        if role == "assistant" and ((meta or {}).get("diagnostics") or {}).get("reset_topic") is True:
            # 避免旧话题摘要在短期窗口滚动后重新进入生成提示，聊天原文保持不变。
            conn.execute("UPDATE conversations SET summary = '', facts = '[]' WHERE id = ?", (conversation_id,))
        cur = conn.execute(
            "INSERT INTO chat_messages (conversation_id, role, content, sql,"
            " status, error, thinking, meta, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, role, content or "", sql, status, error,
             thinking, json.dumps(meta or {}, ensure_ascii=False), now),
        )
        return int(cur.lastrowid)

    def add_message(self, conversation_id: str, role: str,
                    content: str = "", sql: Optional[str] = None,
                    status: Optional[str] = None,
                    error: Optional[str] = None,
                    thinking: Optional[str] = None,
                    meta: Optional[Dict[str, Any]] = None) -> int:
        """导入历史记录时可保留无来源消息，明确标注的来源必须与会话一致。"""
        now = time.time()
        with self._lock, self._connect() as conn:
            source_keys = ("database_connection_id", "db_target", "target_revision")
            if meta and any(meta.get(key) is not None for key in source_keys):
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT database_id, database_id_type, target_revision FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if not row:
                    raise sqlite3.IntegrityError("会话不存在或已删除")
                target = decode_database_id(row["database_id"], row["database_id_type"])
                if target is None or not self._matches_source(meta, target, row["target_revision"]):
                    raise ValueError("消息来源与会话绑定的数据库或版本不一致")
            message_id = self._insert_message(
                conn, conversation_id, role, content, sql, status, error, thinking, meta, now
            )
            conn.execute(
                "UPDATE conversations SET message_count = message_count + 1,"
                f" updated_at = {_NEXT_UPDATED_AT} WHERE id = ?",
                (now, conversation_id),
            )
            return message_id

    @staticmethod
    def _matches_source(meta: dict, database_id: str | int | None, revision: str | None, *,
                        generating: bool = False) -> bool:
        """生成时版本可由方法参数提供，已保存和导入的消息必须自带对应版本。"""
        return (
            same_database_id(meta.get("database_connection_id", database_id), database_id)
            and (meta.get("db_target") is None or same_database_id(meta["db_target"], database_id))
            and meta.get("target_revision", revision if generating else None) == revision
        )

    def append_turn(
        self, conversation_id: str, expected_tail: int, *, question: str, title: str,
        database_id: str | int, content: str, sql: Optional[str], status: str,
        error: Optional[str], thinking: Optional[str], meta: Dict[str, Any],
        expected_updated_at: float | None = None, target_revision: str | None = None,
    ) -> int | None:
        """仅当会话、目标和尾消息仍未变化时，原子写入一对问答。"""
        if (not self._bound(database_id, target_revision)
                or not self._matches_source(meta, database_id, target_revision, generating=True)):
            return None
        source = {"database_connection_id": database_id, "target_revision": target_revision}
        now = time.time()
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                f"""UPDATE conversations
                   SET message_count = message_count + 2, updated_at = {_NEXT_UPDATED_AT},
                       database_name = COALESCE(?, database_name),
                       title = CASE WHEN title IN ('', ?) THEN ? ELSE title END
                   WHERE id = ? AND (database_id, database_id_type, target_revision) IS (?, ?, ?)
                     AND (? IS NULL OR updated_at = ?)
                     AND ? = (SELECT COALESCE(MAX(id), 0) FROM chat_messages
                              WHERE conversation_id = ?)""",
                (now, _reply_name(meta), _DEFAULT_TITLE, title, conversation_id, database_id,
                 database_id_type(database_id), target_revision, expected_updated_at, expected_updated_at,
                 expected_tail, conversation_id),
            )
            if not changed.rowcount:
                return None
            question_id = self._insert_message(
                conn, conversation_id, "user", question, None, None, None, None,
                source, now,
            )
            return self._insert_message(
                conn, conversation_id, "assistant", content, sql, status, error, thinking,
                {**meta, **source, "question_id": question_id}, now,
            )

    def replace_last_assistant(
        self, conversation_id: str, expected_id: int, *, content: str,
        sql: Optional[str] = None, status: Optional[str] = None, error: Optional[str] = None,
        thinking: Optional[str] = None, meta: Optional[Dict[str, Any]] = None,
        question_id: int | None = None, expected_updated_at: float | None = None,
        target_revision: str | None = None,
    ) -> int | None:
        """仅替换仍位于末尾的指定回复。新 ID 避免旧执行结果、反馈和并发重试被复用。"""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT database_id, database_id_type, target_revision, updated_at
                   FROM conversations WHERE id = ?""", (conversation_id,),
            ).fetchone()
            if (not row or row["target_revision"] != target_revision
                    or (expected_updated_at is not None and row["updated_at"] != expected_updated_at)):
                return None
            target = decode_database_id(row["database_id"], row["database_id_type"])
            if ((row["database_id"] is not None or question_id is not None)
                    and not self._bound(target, target_revision)):
                return None
            messages = self._read_messages(conn, conversation_id, 2 if question_id is not None else 1, None)
            if not messages or messages[-1]["id"] != expected_id or messages[-1]["role"] != "assistant":
                return None
            if not self._matches_source(meta or {}, target, target_revision, generating=True):
                return None
            # 旧库可能保留不同目标的消息，重试时也要检查原问答的来源。
            if any(m.get("meta_invalid") or not self._matches_source(m["meta"], target, target_revision)
                   for m in messages):
                return None
            meta = dict(meta or {})
            if target is not None:
                meta.update(database_connection_id=target, target_revision=target_revision)
            if question_id is not None:
                if (len(messages) != 2 or messages[0]["role"] != "user" or messages[0]["id"] != question_id
                        or messages[-1]["meta"].get("question_id", question_id) != question_id):
                    return None
                meta["question_id"] = question_id
            conn.execute("DELETE FROM chat_messages WHERE id = ?", (expected_id,))
            now = time.time()
            reply_id = self._insert_message(
                conn, conversation_id, "assistant", content, sql, status, error, thinking, meta, now
            )
            conn.execute(
                f"""UPDATE conversations SET updated_at = {_NEXT_UPDATED_AT},
                    database_name = COALESCE(?, database_name) WHERE id = ?""",
                (now, _reply_name(meta) if target is not None else None, conversation_id),
            )
            return reply_id

    def get_messages(self, conversation_id: str,
                     limit: int = 500, *, before_id: int | None = None) -> List[Dict[str, Any]]:
        """按时间升序返回最近 limit 条消息，可排除指定 ID 及其后续消息。"""
        with self._connect() as conn:
            return self._read_messages(conn, conversation_id, limit, before_id)

    @staticmethod
    def _read_messages(conn, conversation_id, limit, before_id):
        sql = "SELECT * FROM chat_messages WHERE conversation_id = ?"
        params: List[Any] = [conversation_id]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(before_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = conn.execute(sql, params).fetchall()
        messages = []
        for row in reversed(rows):
            item = _decode_message(row)
            # 旧版历史预览仅给助手回复加了标记，同一轮用户问题也不能进入提示词。
            if (item["role"] == "assistant" and item["meta"].get("history_preview")
                    and messages and messages[-1]["role"] == "user"):
                messages[-1]["meta"]["history_preview"] = True
            messages.append(item)
        return messages

    def existing_message_ids(self, message_ids: Iterable[int]) -> set[int]:
        return set(self.message_result_scopes(message_ids))

    def message_result_scopes(self, message_ids: Iterable[int]) -> dict[int, tuple]:
        """一次核对所有缓存对应的会话、当前目标及回复，避免逐条加载消息。"""
        ids = list(message_ids)
        if not ids:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT m.id, m.conversation_id, c.database_id, c.database_id_type, c.target_revision,
                          m.sql, m.status, m.row_count, m.duration_ms,
                          CASE WHEN json_valid(m.meta)
                              AND dt_can_execute(CAST(m.meta AS BLOB), c.database_id,
                                                 c.database_id_type, c.target_revision)
                              THEN json_extract(m.meta, '$._execution_id') END
                   FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id IN (SELECT value FROM json_each(?))""",
                (json.dumps(ids),),
            )
            return {
                row["id"]: (row["conversation_id"], decode_database_id(row["database_id"], row["database_id_type"]), *row[4:])
                for row in rows
            }

    def count_assistant_messages(self, conversation_id: str) -> int:
        """统计完整会话的回复次数，不受前端消息窗口限制。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = ? AND role = 'assistant'",
                (conversation_id,),
            ).fetchone()
        return int(row[0])

    def has_other_database_messages(self, conversation_id: str, database_id: str | int) -> bool:
        """判断未分库的会话记忆能否用于当前数据库。"""
        with self._connect() as conn:
            return self._has_other_database_messages(conn, conversation_id, database_id)

    @staticmethod
    def _has_other_database_messages(conn, conversation_id, database_id) -> bool:
        conn.create_function(
            "dt_matches_memory", 2,
            lambda raw, revision: _scoped_meta(raw, database_id, revision) is not None,
        )
        return conn.execute(
            """
            SELECT 1 FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE m.conversation_id = ?
              AND NOT dt_matches_memory(CAST(m.meta AS BLOB), c.target_revision)
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone() is not None

    def get_message(self, message_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT m.*, c.database_id AS conversation_database_id, c.database_id_type,
                          c.target_revision AS conversation_target_revision
                   FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id = ?""", (message_id,)
            ).fetchone()
        if not row:
            return None
        item = _decode_message(row)
        item["conversation_database_id"] = decode_database_id(
            item["conversation_database_id"], item.pop("database_id_type"),
        )
        return item

    def begin_message_execution(self, message_id: int, sql: str, *,
                                expected_target: tuple[str, str | int | None]) -> str | None:
        """记录本次执行的唯一标识。跨窗口重跑时，以最后发起的查询为准。"""
        execution_id = uuid.uuid4().hex
        condition, params = _execution_filter(expected_target)
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """UPDATE chat_messages SET meta = json_set(meta, '$._execution_id', ?)
                   WHERE id = ? AND role = 'assistant' AND sql = ?
                     AND json_valid(meta)""" + condition,
                (execution_id, message_id, sql, *params),
            )
            return execution_id if changed.rowcount else None

    def update_message_result(self, message_id: int, status: str,
                              row_count: Optional[int] = None,
                              error: Optional[str] = None,
                              duration_ms: Optional[int] = None, *,
                              expected_target: tuple[str, str | int | None] | None = None,
                              execution_id: str | None = None) -> bool:
        """执行期间不持锁。仅最新执行可回写，直接更新状态也会撤销旧结果。"""
        sql = "UPDATE chat_messages SET status = ?, row_count = ?, error = ?, duration_ms = ?"
        if execution_id is None:
            sql += ", meta = CASE WHEN json_valid(meta) THEN json_remove(meta, '$._execution_id') ELSE meta END"
        sql += " WHERE id = ?"
        params = (status, row_count, error, duration_ms, message_id)
        if execution_id is not None:
            sql += " AND CASE WHEN json_valid(meta) THEN json_extract(meta, '$._execution_id') END = ?"
            params += (execution_id,)
        if expected_target is not None or execution_id is not None:
            condition, arguments = _execution_filter(expected_target)
            sql += condition
            params += arguments
        with self._lock, self._connect() as conn:
            return bool(conn.execute(sql, params).rowcount)

    def set_feedback(self, message_id: int, feedback: int) -> None:
        """feedback: 1 赞同 / -1 不赞同 / 0 撤销。"""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE chat_messages SET feedback = ? WHERE id = ?",
                (int(feedback), message_id),
            )

    def delete_message(self, message_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT conversation_id FROM chat_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            conn.execute("DELETE FROM chat_messages WHERE id = ?", (message_id,))
            if row:
                now = time.time()
                conn.execute(
                    "UPDATE conversations SET message_count = MAX(message_count - 1, 0),"
                    f" summary = '', facts = '[]', updated_at = {_NEXT_UPDATED_AT}"
                    " WHERE id = ?",
                    (now, row["conversation_id"]),
                )
                invalidate_context(conn, row["conversation_id"], now)

    def count_messages(self, conversation_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM chat_messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return int(row["c"])
