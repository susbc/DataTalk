"""故障注入辅助：真实 Neo4j 提交后、SQLite 回执前终止进程。"""
# ruff: noqa: E402
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.graph_builder.snapshot_projection import Neo4jSnapshotProjector
from core.knowledge.neo4j_client import Neo4jClient
from core.metadata.snapshot import MetadataSnapshot
from core.metadata.snapshot_store import MetadataSnapshotStore


def main() -> None:
    snapshot_path, store_path = sys.argv[1:3]
    snapshot = MetadataSnapshot.from_json(Path(snapshot_path).read_text(encoding="utf-8"))
    import config

    client = Neo4jClient(
        config.NEO4J_URI, config.NEO4J_USER, config.NEO4J_PASSWORD,
        config.NEO4J_DATABASE, connection_timeout=3,
    )
    if not client.connect():
        raise ConnectionError("真实 Neo4j 连接失败")
    store = MetadataSnapshotStore(store_path)
    store.import_snapshot(snapshot)
    store.begin_projection(snapshot.data_source_id, snapshot.snapshot_id)
    report = Neo4jSnapshotProjector(client).project(snapshot, projected_at=time.time())
    if not report["consistent"]:
        raise RuntimeError("投影未达到精确一致性")
    # 不关闭连接、不写 SQLite 完成回执、不执行 finally，模拟硬崩溃。
    os._exit(23)


if __name__ == "__main__":
    main()
