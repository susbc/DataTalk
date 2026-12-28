"""会话与任务上下文使用的 SQLite 事务。"""
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path


class ConversationDatabase:
    """文件库每次操作独立连接。内存库在实例生命周期内复用同一连接。"""

    def __init__(self, path: str):
        self.path = str(path)
        self.lock = threading.RLock()
        self._memory = None
        if self.path == ":memory:":
            self._memory = self._open()
        else:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=self.path != ":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory is not None:
            # 读事务也必须串行，避免另一线程提前提交或回滚当前窗口的事务。
            with self.lock, self._memory:
                yield self._memory
        else:
            with closing(self._open()) as conn, conn:
                yield conn

    def close(self) -> None:
        if self._memory is not None:
            with self.lock:
                self._memory.close()
