# E4.1.1 时间语义与 Metadata Snapshot 契约

## 交付

- `core/metadata/snapshot.py`：不可变快照、capture generation、规范化 JSON、SHA-256 内容身份、IR 适配。
- `contracts/metadata/v1/metadata-snapshot.schema.json`：Draft 2020-12 JSON Schema，要求 `capture_generation >= 1`。
- `tests/e4_1/test_e4_1_1_snapshot_contract.py`：契约与兼容性测试。
- `core/metadata/models.py`：仅补充时间语义注释，没有改变 E2／E3 MCP 协议。

## 时间与版本语义

| 字段 | 含义 | 未知处理 |
| --- | --- | --- |
| `capture_generation` | 每个数据源在**开始采集前**由 SnapshotStore 原子分配的序号 | 必填；唯一版本排序依据 |
| `source_updated_at` | 源数据库自己提供的 Schema 最后修改时间 | 无法获得时为 `null` |
| `observed_at` | DataTalk 本次源端观测时间 | 必填；旧 `SourceInfo.updated_at` 的兼容语义 |
| `captured_at` | 权威 Schema 内容采集完成时间 | 必填；不参与版本排序 |
| `snapshot_created_at` | 不可变快照契约组装时间 | 必填 |
| `projected_at` | Neo4j 完整投影并验证提交后的时间 | 未投影时为 `null` |

契约保留 `observed_at <= captured_at <= snapshot_created_at` 和投影时间约束。`content_hash` 只覆盖规范化数据库、表、字段、关系和概念，不覆盖 generation、时间、状态或运行元数据。

## 身份与兼容

- 默认 `snapshot_id = SHA256(data_source_id + NUL + content_hash)`，只承担内容身份，不承担版本排序。
- 同内容重复导入保持相同默认内容身份；显式 ID 可区分采集批次，但仍需独立 generation。
- 同 ID 不同内容或 generation、同 generation 完成多个不同快照均拒绝。
- 旧 `SourceInfo.updated_at` 不表示源端 DDL 最后更新时间；既有封闭 MCP envelope 未改变。

## 实际验证

最终 E4.1 专属测试 **52 passed、0 failed**；真实 Neo4j **3 passed、0 skipped**；全量回归 **1508 passed、34 skipped、0 failed**。详见 `e4-1-final-report.md`。
