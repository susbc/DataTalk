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

from .context_manager import has_context_schema, invalidate_context

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新会话',
    database_id TEXT,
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

# updated_at 同时用于条件提交。时间回拨或两次写入落在同一微秒时也要推进版本。
_NEXT_UPDATED_AT = "MAX(?, updated_at + 0.000001)"

# 不同 Streamlit 窗口各有一个 Store 实例，但同一数据库的同一会话只能有一轮在生成。
_active_turns: set[tuple[Path, str]] = set()
_turn_lock = threading.Lock()


class ConversationStore:
    """会话存储：对话 CRUD、消息流、长期记忆字段。

    连接按调用打开（单文件本地库、低频写入），
    线程锁保证 Streamlit 多线程回调下的写一致性。
    """

    def __init__(self, path: str, max_conversations: int = 500):
        self._path = str(path)
        self._max = max(1, int(max_conversations))
        self._lock = threading.RLock()
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    # ==================== 生命周期 ====================

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _ensure_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA)
        logger.info(f"会话存储已就绪：{self._path}")

    def close(self) -> None:
        """生命周期对称性占位：连接按调用打开，无需显式关闭。"""

    # ==================== 会话 CRUD ====================

    def create_conversation(self, title: str = _DEFAULT_TITLE,
                            database_id: Optional[str] = None) -> str:
        cid = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO conversations (id, title, database_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (cid, title or _DEFAULT_TITLE, database_id, now, now),
            )
            self._prune_locked(conn, keep_id=cid)
        return cid

    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_conversations(self, limit: int = 200,
                           search: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM conversations"
        params: List[Any] = []
        if search:
            sql += " WHERE title LIKE ?"
            params.append(f"%{search}%")
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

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

    def set_database(self, conversation_id: str,
                     database_id: Optional[str]) -> None:
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                f"UPDATE conversations SET database_id = ?, updated_at = {_NEXT_UPDATED_AT}"
                " WHERE id = ? AND database_id IS NOT ?",
                (database_id, time.time(), conversation_id, database_id),
            )
            if changed.rowcount:
                # 即使另一窗口切走又切回同一库，旧结果和仍在执行的查询也不能重新生效。
                conn.execute(
                    """UPDATE chat_messages SET meta = json_remove(meta, '$._execution_id')
                       WHERE conversation_id = ?
                         AND CASE WHEN json_valid(meta) THEN json_extract(meta, '$._execution_id') IS NOT NULL END""",
                    (conversation_id,),
                )

    def touch(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE conversations SET updated_at = {_NEXT_UPDATED_AT} WHERE id = ?",
                (time.time(), conversation_id),
            )

    def _prune_locked(self, conn: sqlite3.Connection, *, keep_id: str) -> None:
        """总是为本次创建的会话留位，避免时钟回拨时返回已被删除的 ID。"""
        row = conn.execute("SELECT COUNT(*) AS c FROM conversations").fetchone()
        excess = int(row["c"]) - self._max
        if excess <= 0:
            return
        stale = conn.execute(
            "SELECT id FROM conversations WHERE id <> ? ORDER BY updated_at, rowid LIMIT ?",
            (keep_id, excess),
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
            sql += " AND (database_id, updated_at, summary, facts) IS (?, ?, ?, ?)"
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
                "SELECT database_id, updated_at, summary, facts FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if not row or (expected_updated_at is not None and row["updated_at"] != expected_updated_at):
                return None
            if database_id is None:
                database_id = row["database_id"]
            if database_id is not None and (
                str(database_id) != row["database_id"]
                or self._has_other_database_messages(conn, conversation_id, database_id)
            ):
                return None
            messages = self._read_messages(conn, conversation_id, limit, before_id)
            # 旧摘要没有对应消息的时间边界，重试不能使用可能包含原回答的摘要。
            memory = self._decode_memory(dict(row)) if before_id is None else {}
            return memory, messages, tuple(row)

    # ==================== 消息流 ====================

    @contextmanager
    def generation(self, conversation_id: str) -> Iterator[int | None]:
        """非阻塞地占用本进程的会话，返回提交时需核对的尾消息 ID。"""
        key = (Path(self._path).resolve(), conversation_id)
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
        now = time.time()
        with self._lock, self._connect() as conn:
            message_id = self._insert_message(
                conn, conversation_id, role, content, sql, status, error, thinking, meta, now
            )
            conn.execute(
                "UPDATE conversations SET message_count = message_count + 1,"
                f" updated_at = {_NEXT_UPDATED_AT} WHERE id = ?",
                (now, conversation_id),
            )
            return message_id

    def append_turn(
        self, conversation_id: str, expected_tail: int, *, question: str, title: str,
        database_id: str | int, content: str, sql: Optional[str], status: str,
        error: Optional[str], thinking: Optional[str], meta: Dict[str, Any],
        expected_updated_at: float | None = None,
    ) -> int | None:
        """仅当会话、目标和尾消息仍未变化时，原子写入一对问答。"""
        now = time.time()
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                f"""UPDATE conversations
                   SET message_count = message_count + 2, updated_at = {_NEXT_UPDATED_AT},
                       title = CASE WHEN title IN ('', ?) THEN ? ELSE title END
                   WHERE id = ? AND (database_id IS NULL OR database_id = ?)
                     AND (? IS NULL OR updated_at = ?)
                     AND ? = (SELECT COALESCE(MAX(id), 0) FROM chat_messages
                              WHERE conversation_id = ?)""",
                (now, _DEFAULT_TITLE, title, conversation_id, database_id,
                 expected_updated_at, expected_updated_at, expected_tail, conversation_id),
            )
            if not changed.rowcount:
                return None
            question_id = self._insert_message(
                conn, conversation_id, "user", question, None, None, None, None,
                {"database_connection_id": database_id}, now,
            )
            return self._insert_message(
                conn, conversation_id, "assistant", content, sql, status, error, thinking,
                {**meta, "question_id": question_id}, now,
            )

    def replace_last_assistant(
        self, conversation_id: str, expected_id: int, *, content: str,
        sql: Optional[str] = None, status: Optional[str] = None, error: Optional[str] = None,
        thinking: Optional[str] = None, meta: Optional[Dict[str, Any]] = None,
        question_id: int | None = None, expected_updated_at: float | None = None,
    ) -> int | None:
        """仅替换仍位于末尾的指定回复。新 ID 避免旧执行结果、反馈和并发重试被复用。"""
        with self._lock, self._connect() as conn:
            if question_id is not None:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute(
                    """SELECT m.id FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                       WHERE c.id = ? AND m.id < ? AND (c.database_id IS NULL OR c.database_id = ?)
                       ORDER BY m.id DESC LIMIT 1""",
                    (conversation_id, expected_id, (meta or {}).get("database_connection_id")),
                ).fetchone()
                if not current or current["id"] != question_id:
                    return None
                meta = {**(meta or {}), "question_id": question_id}
            deleted = conn.execute(
                "DELETE FROM chat_messages WHERE id = ? AND role = 'assistant'"
                " AND id = (SELECT MAX(id) FROM chat_messages WHERE conversation_id = ?)"
                " AND (? IS NULL OR EXISTS (SELECT 1 FROM conversations WHERE id = ? AND updated_at = ?))",
                (expected_id, conversation_id, expected_updated_at, conversation_id, expected_updated_at),
            )
            if not deleted.rowcount:
                return None
            now = time.time()
            reply_id = self._insert_message(
                conn, conversation_id, "assistant", content, sql, status, error, thinking, meta, now
            )
            conn.execute(
                f"UPDATE conversations SET updated_at = {_NEXT_UPDATED_AT} WHERE id = ?", (now, conversation_id)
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
            item = dict(row)
            try:
                item["meta"] = json.loads(item.get("meta") or "{}")
            except (TypeError, ValueError):
                item["meta"] = {}
            if not isinstance(item["meta"], dict):
                item["meta"] = {}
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
                """SELECT m.id, m.conversation_id, c.database_id, m.sql, m.status, m.row_count, m.duration_ms,
                          CASE WHEN json_valid(m.meta) THEN json_extract(m.meta, '$._execution_id') END
                   FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id IN (SELECT value FROM json_each(?))""",
                (json.dumps(ids),),
            )
            return {row["id"]: row[1:] for row in rows}

    def count_assistant_messages(self, conversation_id: str) -> int:
        """统计完整会话的回复次数，不受前端消息窗口限制。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE conversation_id = ? AND role = 'assistant'",
                (conversation_id,),
            ).fetchone()
        return int(row[0])

    def has_other_database_messages(self, conversation_id: str, database_id: str) -> bool:
        """判断未分库的会话记忆能否用于当前数据库。"""
        with self._connect() as conn:
            return self._has_other_database_messages(conn, conversation_id, database_id)

    @staticmethod
    def _has_other_database_messages(conn, conversation_id, database_id) -> bool:
        return conn.execute(
            """
            SELECT 1 FROM chat_messages
            WHERE conversation_id = ?
              AND CASE WHEN json_valid(meta) THEN (
                  json_extract(meta, '$.history_preview') IS 1 OR CAST(COALESCE(
                    json_extract(meta, '$.database_connection_id'),
                    json_extract(meta, '$.db_target')
                  ) AS TEXT) IS NOT ?
              ) ELSE 1 END
            LIMIT 1
            """,
            (conversation_id, str(database_id)),
        ).fetchone() is not None

    def get_message(self, message_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT m.*, c.database_id AS conversation_database_id
                   FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
                   WHERE m.id = ?""", (message_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["meta"] = json.loads(item.get("meta") or "{}")
        except (TypeError, ValueError):
            item["meta"] = {}
        return item

    def begin_message_execution(self, message_id: int, sql: str, *,
                                expected_target: tuple[str, str | None]) -> str | None:
        """记录本次执行的唯一标识。跨窗口重跑时，以最后发起的查询为准。"""
        execution_id = uuid.uuid4().hex
        with self._lock, self._connect() as conn:
            changed = conn.execute(
                """UPDATE chat_messages SET meta = json_set(meta, '$._execution_id', ?)
                   WHERE id = ? AND role = 'assistant' AND sql = ? AND conversation_id = ?
                     AND CASE WHEN json_valid(meta) THEN json_type(meta) = 'object' END
                     AND EXISTS (SELECT 1 FROM conversations c
                                 WHERE c.id = chat_messages.conversation_id AND c.database_id IS ?)""",
                (execution_id, message_id, sql, *expected_target),
            )
            return execution_id if changed.rowcount else None

    def update_message_result(self, message_id: int, status: str,
                              row_count: Optional[int] = None,
                              error: Optional[str] = None,
                              duration_ms: Optional[int] = None, *,
                              expected_target: tuple[str, str | None] | None = None,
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
        if expected_target is not None:
            sql += (" AND conversation_id = ? AND EXISTS (SELECT 1 FROM conversations c"
                    " WHERE c.id = chat_messages.conversation_id AND c.database_id IS ?)")
            params += expected_target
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
