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
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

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
"""

_DEFAULT_TITLE = "新会话"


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
            self._prune_locked(conn)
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
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def rename_conversation(self, conversation_id: str, title: str) -> None:
        title = (title or "").strip() or _DEFAULT_TITLE
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                (title, time.time(), conversation_id),
            )

    def delete_conversation(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM chat_messages WHERE conversation_id = ?",
                (conversation_id,),
            )
            conn.execute(
                "DELETE FROM conversations WHERE id = ?", (conversation_id,)
            )

    def set_database(self, conversation_id: str,
                     database_id: Optional[str]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET database_id = ?, updated_at = ? WHERE id = ?",
                (database_id, time.time(), conversation_id),
            )

    def touch(self, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (time.time(), conversation_id),
            )

    def _prune_locked(self, conn: sqlite3.Connection) -> None:
        """超出上限时删除最旧的非活跃会话（连同消息）。"""
        row = conn.execute("SELECT COUNT(*) AS c FROM conversations").fetchone()
        excess = int(row["c"]) - self._max
        if excess <= 0:
            return
        stale = conn.execute(
            "SELECT id FROM conversations ORDER BY updated_at ASC LIMIT ?",
            (excess,),
        ).fetchall()
        for r in stale:
            conn.execute(
                "DELETE FROM chat_messages WHERE conversation_id = ?", (r["id"],)
            )
            conn.execute("DELETE FROM conversations WHERE id = ?", (r["id"],))
        logger.info(f"会话存储 pruning：清理 {len(stale)} 个旧会话")

    # ==================== 长期记忆 ====================

    def update_memory(self, conversation_id: str, summary: str,
                      facts: List[str]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET summary = ?, facts = ? WHERE id = ?",
                (summary or "", json.dumps(facts or [], ensure_ascii=False),
                 conversation_id),
            )

    def get_memory(self, conversation_id: str) -> Dict[str, Any]:
        conv = self.get_conversation(conversation_id)
        if not conv:
            return {"summary": "", "facts": []}
        try:
            facts = json.loads(conv.get("facts") or "[]")
        except (TypeError, ValueError):
            facts = []
        return {"summary": conv.get("summary") or "", "facts": facts}

    # ==================== 消息流 ====================

    def add_message(self, conversation_id: str, role: str,
                    content: str = "", sql: Optional[str] = None,
                    status: Optional[str] = None,
                    error: Optional[str] = None,
                    thinking: Optional[str] = None,
                    meta: Optional[Dict[str, Any]] = None) -> int:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO chat_messages (conversation_id, role, content, sql,"
                " status, error, thinking, meta, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (conversation_id, role, content or "", sql, status, error,
                 thinking, json.dumps(meta or {}, ensure_ascii=False), now),
            )
            conn.execute(
                "UPDATE conversations SET message_count = message_count + 1,"
                " updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
            return int(cur.lastrowid)

    def get_messages(self, conversation_id: str,
                     limit: int = 500) -> List[Dict[str, Any]]:
        """按时间升序返回最近 limit 条消息。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE conversation_id = ?"
                " ORDER BY id DESC LIMIT ?",
                (conversation_id, max(1, int(limit))),
            ).fetchall()
        messages = []
        for row in reversed(rows):
            item = dict(row)
            try:
                item["meta"] = json.loads(item.get("meta") or "{}")
            except (TypeError, ValueError):
                item["meta"] = {}
            messages.append(item)
        return messages

    def has_other_database_messages(self, conversation_id: str, database_id: str) -> bool:
        """判断未分库的会话记忆能否用于当前数据库。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM chat_messages
                WHERE conversation_id = ?
                  AND CASE WHEN json_valid(meta) THEN CAST(COALESCE(
                      json_extract(meta, '$.database_connection_id'),
                      json_extract(meta, '$.db_target')
                  ) AS TEXT) END <> ?
                LIMIT 1
                """,
                (conversation_id, str(database_id)),
            ).fetchone()
        return row is not None

    def get_message(self, message_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_messages WHERE id = ?", (message_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["meta"] = json.loads(item.get("meta") or "{}")
        except (TypeError, ValueError):
            item["meta"] = {}
        return item

    def update_message_result(self, message_id: int, status: str,
                              row_count: Optional[int] = None,
                              error: Optional[str] = None,
                              duration_ms: Optional[int] = None) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE chat_messages SET status = ?, row_count = ?,"
                " error = ?, duration_ms = ? WHERE id = ?",
                (status, row_count, error, duration_ms, message_id),
            )

    def set_feedback(self, message_id: int, feedback: int) -> None:
        """feedback: 1 赞同 / -1 不赞同 / 0 撤销。"""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE chat_messages SET feedback = ? WHERE id = ?",
                (int(feedback), message_id),
            )

    def delete_message(self, message_id: int) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT conversation_id FROM chat_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            conn.execute("DELETE FROM chat_messages WHERE id = ?", (message_id,))
            if row:
                conn.execute(
                    "UPDATE conversations SET message_count = MAX(message_count - 1, 0)"
                    " WHERE id = ?",
                    (row["conversation_id"],),
                )

    def count_messages(self, conversation_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM chat_messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return int(row["c"])
