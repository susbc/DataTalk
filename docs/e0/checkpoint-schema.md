# E0 PostgreSQL Checkpointer 内部 Schema 核对

## 1. 核对方法

使用实际安装的 `langgraph-checkpoint-postgres 2.0.25`，在本机 PostgreSQL 独立 Schema 中调用组件自身的 `PostgresSaver.setup()`，再读取 `pg_catalog`／`information_schema`。没有用架构文档猜测表结构，也没有手工修改框架内部表。验证后删除临时 Schema，实测无残留。

机器可读完整字段和索引见 `docs/e0/checkpoint-postgres-schema-inventory.json`，日志见 `logs/e0/checkpoint-schema-inspection.log`。

## 2. 实际 Schema

组件包含 10 个迁移，版本号 0–9，实际初始化为 4 张表：

| 表 | 字段 | 主键 | 职责 |
|---|---|---|---|
| checkpoint_migrations | `v integer` | `v` | 记录组件自身迁移版本 |
| checkpoints | `thread_id`、`checkpoint_ns`、`checkpoint_id`、`parent_checkpoint_id`、`type`、`checkpoint jsonb`、`metadata jsonb` | `(thread_id, checkpoint_ns, checkpoint_id)` | 图 Checkpoint、父关联和框架元数据 |
| checkpoint_blobs | `thread_id`、`checkpoint_ns`、`channel`、`version`、`type`、`blob bytea` | `(thread_id, checkpoint_ns, channel, version)` | 按 channel／version 保存序列化 channel 数据；blob 在后续迁移中允许 NULL |
| checkpoint_writes | `thread_id`、`checkpoint_ns`、`checkpoint_id`、`task_id`、`idx`、`channel`、`type`、`blob bytea`、`task_path` | `(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)` | pending writes 和任务路径 |

除主键索引外，组件实际创建：

- `checkpoints_thread_id_idx ON checkpoints(thread_id)`
- `checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id)`
- `checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id)`

## 3. 多租户结论

实际 4 张表均**没有 `tenant_id` 列**，也没有指向业务 `workflow_thread` 的外键。因此：

1. 不能通过给业务任务增加 tenant 字段就假定 Checkpoint 自动隔离。
2. E1 必须在统一授权适配器内先验证 `workflow_thread` 的 tenant／conversation／权限，再调用 `get_tuple`、`put`、`put_writes`、`list`、`delete_thread` 或恢复操作。
3. `thread_id` 在业务归属表中全局唯一，防止跨租户 ID 碰撞；Application Runtime Role 和 Checkpointer Runtime Role 都必须以实际账号验证为 `NOSUPERUSER NOBYPASSRLS`，且不得拥有相关表。Checkpointer Runtime Role 还必须通过适配器执行跨租户 get／list／delete／resume 负例；框架表自身没有 tenant 字段，不能声称仅靠 RLS 已隔离 Checkpoint。完整阻断门禁见 `docs/e0/identity-authorization-lifecycle.md` 第 6 节。
4. 不直接给框架表增加 tenant 列、外键或修改其 SQL，因为组件的读写语句不知道这些扩展。任何框架升级都必须重新核对 Schema 和查询。
5. 业务任务、审批、幂等、Artifact 和审计仍由自建业务表管理；不能从 `checkpoints.checkpoint` JSONB 反向构建第二套业务权威状态。

## 4. 版本边界

`base.py` 对 LangGraph 0.x 且 minor 小于 5 的组合明确发出不兼容警告，因此 LangGraph 0.2.76 即使导入和项目测试通过，也不能与 Checkpointer 2.0.25 作为最终候选冻结。最终推荐版本以 `docs/e0/candidate-dependency-validation.json` 为准，且必须重新运行本核对脚本和全量回归。

本核对只证明内部 Schema 可由该包实际初始化并检查，不证明 LangGraph 主图、进程崩溃恢复或跨租户授权适配已经实现；这些属于 E1。
