"""通知同一数据目录中的窗口重新读取图谱。只持久化目标摘要和计数。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

_APP_ID = 0x44544756  # DTGV，仅用于识别本模块创建的独立数据库
_lock = Lock()
_last_seen: dict[tuple[Path | None, str], int] = {}
_local: dict[tuple[Path | None, str], int] = {}


def _scope(client) -> str:
    # 同图谱不同账号共享失效通知，各账号仍通过自己的连接、权限和检索器重建。
    uri = urlsplit(str(client.uri))
    address = uri._replace(netloc=uri.netloc.rsplit("@", 1)[-1], fragment="").geturl()
    return hashlib.sha256(json.dumps([address, str(client.database)]).encode()).hexdigest()


@dataclass(frozen=True)
class GraphRevision:
    scope: str
    shared: int
    local: int
    available: bool = field(compare=False)


class GraphVersions:
    """只在首次发布时创建文件。目录不可用时仍支持本进程内的窗口。"""

    def __init__(self, data_dir: Path | None = None):
        self.path = Path(data_dir).absolute() / "graph_versions.db" if data_dir is not None else None

    def _shared_revision(self, key: str, publish: bool) -> int:
        path = self.path
        if path.is_symlink():
            raise OSError("版本文件不能是符号链接")
        if not publish and not path.exists():
            return 0
        if publish:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.touch(mode=0o600, exist_ok=True)
        mode = "rw" if publish else "ro"
        with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=0.4)) as db:
            if publish:
                db.execute("BEGIN IMMEDIATE")
            marker = db.execute("PRAGMA application_id").fetchone()[0]
            if marker != _APP_ID:
                if not publish or marker or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise sqlite3.DatabaseError("无法核对图谱版本文件")
                db.execute(f"PRAGMA application_id = {_APP_ID}")
                db.execute("CREATE TABLE revisions (scope TEXT PRIMARY KEY, version INTEGER NOT NULL)")
            if publish:
                db.execute("""
                    INSERT INTO revisions(scope, version) VALUES (?, 1)
                    ON CONFLICT(scope) DO UPDATE SET version=version+1
                """, (key,))
            row = db.execute("SELECT version FROM revisions WHERE scope=?", (key,)).fetchone()
            if publish:
                db.commit()
            return row[0] if row else 0

    def revision(self, client, *, publish=False) -> GraphRevision:
        scope = _scope(client)
        key = (self.path, scope)
        with _lock:
            available = True
            if self.path is not None:
                try:
                    _last_seen[key] = self._shared_revision(scope, publish)
                except (OSError, sqlite3.Error):
                    # 通知故障不能把已提交的图谱操作报告为失败，或触发再次提交。
                    available = False
            if publish and (self.path is None or not available):
                _local[key] = _local.get(key, 0) + 1
            return GraphRevision(scope, _last_seen.get(key, 0), _local.get(key, 0), available)
