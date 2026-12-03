# PG-03 部署内验收

在已注入 Secret 的 **E5.0 隔离验收实例**内，从项目根目录运行。使用该实例的 Python 环境及锁定依赖。

```bash
python -m scripts.e5.accept_pg03 --output ./pg03-evidence.json
```

退出码 `0` 表示探针全部通过，`1` 表示验收或配置校验失败，`2` 表示缺少配置，`3` 表示证据文件无法写入。缺项时标准输出只有缺少的配置项名称，脚本在连接数据库前退出。证据文件以 `0600` 权限新建，每次运行使用不同文件名。

## 注入配置

通过部署平台注入以下变量。目标连接 JSON 与各版本 Secret 使用现有 [E5.0 运行配置](e5-0-kickoff-2026-12-03.md#运行配置)，控制面使用独立运行角色。

| 环境变量 | 内容 |
| --- | --- |
| `LIVE_DB_POSTGRESQL_CONFIG_FILE` | 服务端目标库配置 JSON 路径。JSON 引用已挂载的当前 Secret。 |
| `DATATALK_E1_APP_DSN`、`DATATALK_E1_CHECKPOINT_DSN` | App 与 Checkpoint 的独立 DSN，由部署平台作为 Secret 注入。 |
| `DATATALK_E1_POSTGRESQL_SCHEMA` | E0、E1、E5.0 和 Checkpointer 已按规划部署的 Schema。 |
| `DATATALK_A2A_POSTGRESQL_DSN` | A2A PostgreSQL Runtime Role 的 DSN，由部署平台作为 Secret 注入。 |
| `DATATALK_A2A_POSTGRESQL_SCHEMA` | 已部署 TaskStore 与操作映射的 Schema。 |
| `DATATALK_PG03_ACCEPTANCE_FILE` | DBA／平台确认的验收输入 JSON 路径。 |

验收输入只放批准的非秘密参数。表名和查询按实际测试数据填写，SQL 采用单条只读查询。

```json
{
  "isolated_acceptance": true,
  "review_ref": "PG03-acceptance-review-reference",
  "migration_role": "datatalk_migration",
  "sample_table": "orders",
  "denied_schema": "other_tenant",
  "denied_table": "orders",
  "business_select": "SELECT id FROM orders ORDER BY id",
  "business_join": "SELECT o.id FROM orders o JOIN accounts a ON a.id = o.account_id ORDER BY o.id",
  "business_distribution": "SELECT account_id, COUNT(*) AS bucket_size FROM orders GROUP BY account_id ORDER BY account_id",
  "rotation_secret_version": "v2",
  "revoked_secret_version": "revoked-v1",
  "concurrency": 2,
  "max_rows": 100
}
```

- `review_ref` 对应 DBA／平台已批准的隔离环境、迁移盘点、查询及故障窗口。样本表由指定 Migration Role 拥有，拒绝探针应指向实际存在且 Runtime Role 无权读取的表。
- 两个额外 Secret 版本文件放在目标配置的 `secret_ref` 目录下，均指向同一目标。轮换版本持有有效的不同凭据，撤销版本应被数据库拒绝。连接校验只在该隔离环境进行。
- `business_distribution` 的分组计数列命名为 `bucket_size`。脚本使用现有 SQL Validator 校验 Schema、表范围和行数，并限制验收查询使用简单的内置聚合与转换。请为有界 SELECT 和 JOIN 指定稳定排序，并在测试样本保持稳定的窗口执行并发对账。

## 证据与范围

- 证据记录只读控制面盘点、运行角色和 TLS、实际目标表结构与权限拒绝、Direct／Streamable HTTP MCP／LangGraph → A2A → MCP 对账、业务查询与 JOIN、分布、资源限制、连接故障恢复和部署开关。首轮耗时从新连接采集。SELECT 和 JOIN 在数据库内计算有界结果摘要，只在报告中记录对账是否一致及行数。
- 轮换使用脚本私有的连接配置副本，目标 Secret 挂载和部署配置保持原样。故障探针只终止自身创建的数据库会话。脚本使用现有控制面角色创建带验收标识的审批、Checkpoint 和 A2A 记录，供回传结果对账。
- 证据只包含固定状态与错误码、计数、耗时和摘要，不含原始 SQL、DSN、业务结果行或令牌。请回传生成的 JSON 文件。元数据链使用 E3 短期本地验收令牌，阶段保持 E5.0。
