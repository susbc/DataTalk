# 非零派生表改写、缓存条件与多并发复测报告

## 一、范围与结论

本次继续在 Neon PostgreSQL 的 `datatalk_validation.orders` 真实合成业务表上复测派生表移除改写，将日期条件改为 `order_date >= DATE '2026-01-01'`，使结果覆盖完整数据年度。

- 非零结果：原 SQL 与优化 SQL 均返回 `order_count = 10`。
- 结果一致性：通过。
- 业务语义签名：一致，风险等级 `low`。
- SQL 静态校验：`valid = true`，无错误。
- 执行计划：两侧均使用 `orders_customer_date_idx` 的 Index Only Scan，实际扫描 10 行。
- 多并发：2、4、8 连接级别共执行 168 次查询，全部返回 10，无执行错误。
- 性能：未观察到稳定、具有实际意义的改写收益。
- 严格冷缓存：**未完成验证**。目标库未安装 `pg_buffercache`，没有可调用的 `pg_buffercache_evict`；本次仅记录新连接首次执行，不将其冒充为冷缓存。

## 二、非零改写样例

原 SQL：

```sql
SELECT count(order_id) AS order_count
FROM (
    SELECT order_id
    FROM datatalk_validation.orders
    WHERE customer_id = 42
      AND order_date >= DATE '2026-01-01'
) AS scoped_orders
```

优化 SQL：

```sql
SELECT count(order_id) AS order_count
FROM datatalk_validation.orders
WHERE customer_id = 42
  AND order_date >= DATE '2026-01-01'
```

两侧的表、列、过滤条件、聚合、分组、排序、Limit 和 DISTINCT 语义签名一致。与上一轮的零结果样例不同，本次真实结果为非零值 10，多并发下的每次查询也均返回 10。

## 三、缓存条件与重复执行

### 3.1 冷缓存能力检查

目标库版本为 PostgreSQL 17.12。`pg_available_extensions` 显示 `pg_buffercache` 未安装，因此未执行共享缓冲区驱逐。脚本没有自行创建扩展，也没有清空数据库全局缓存或重启计算实例。

| 项目 | 状态 |
|---|---|
| 新连接首次执行 | 已测量 |
| PostgreSQL 共享缓冲区驱逐 | 未执行，能力不可用 |
| 操作系统／Neon 存储层冷缓存 | 未验证 |
| 严格冷缓存结论 | 不能给出 |

因此，下表只能用于观察首次执行与后续热执行，不能作为严格冷缓存性能对比。

### 3.2 新连接首次执行与热执行

| SQL | 新连接首次执行 | 9 次热执行中位数 | 热执行 P95 |
|---|---:|---:|---:|
| 原派生表 SQL | 0.076 ms | 0.086 ms | 0.457 ms |
| 移除派生表 SQL | 0.085 ms | 0.084 ms | 0.134 ms |

首次执行中原 SQL 更快 0.009 ms；热执行中位数中优化 SQL 仅快 0.002 ms。这些差异处于亚毫秒级，且执行计划相同，不能据此宣称稳定优化收益。原 SQL 的热执行 P95 包含一次 0.457 ms 离群值，单次离群值也不能作为改写收益证明。

## 四、多并发复测

### 4.1 方法

- 每个工作线程使用独立数据库连接和独立游标。
- 每个级别分别运行原 SQL 和优化 SQL，避免两类 SQL 混跑相互争抢连接。
- 2、4、8 个并发连接，每个连接执行 6 次普通 `SELECT`。
- 延迟为客户端单次查询耗时；吞吐量的总墙钟时间包含建连开销。
- 每种 SQL 在每个级别分别执行 12、24、48 次，两侧合计 168 次。

### 4.2 结果

| 并发 | SQL | 完成查询 | 客户端中位延迟 | 客户端 P95 | 含建连总耗时 | 含建连吞吐 |
|---:|---|---:|---:|---:|---:|---:|
| 2 | 原 SQL | 12/12 | 300.325 ms | 320.271 ms | 4,735.695 ms | 2.534 次/s |
| 2 | 优化 SQL | 12/12 | 292.880 ms | 319.236 ms | 4,859.132 ms | 2.470 次/s |
| 4 | 原 SQL | 24/24 | 320.738 ms | 850.582 ms | 11,441.515 ms | 2.098 次/s |
| 4 | 优化 SQL | 24/24 | 326.115 ms | 919.370 ms | 8,984.232 ms | 2.671 次/s |
| 8 | 原 SQL | 48/48 | 333.906 ms | 893.912 ms | 15,686.559 ms | 3.060 次/s |
| 8 | 优化 SQL | 48/48 | 317.945 ms | 975.647 ms | 10,732.543 ms | 4.472 次/s |

所有结果的唯一值均为 10，所有级别均无错误。优化 SQL 在 2、8 并发下中位客户端延迟较低，在 4 并发下略高；P95 在 4、8 并发下反而更高。由于远程连接延迟约为数百毫秒，而服务端查询仅约 0.1 ms，网络、建连和调度噪声占主导，不能将这些差异解释为稳定的 SQL 优化效果。

## 五、产物与复现

脚本：`scripts/verify_postgresql_rewrite_concurrency.py`。

```bash
TARGET_DATABASE_URL='<目标库连接串>' \
  .venv/bin/python scripts/verify_postgresql_rewrite_concurrency.py \
  --output docs/neon-postgresql-rewrite-concurrency-results.json
```

原始脱敏结果：`docs/neon-postgresql-rewrite-concurrency-results.json`。

脚本不创建扩展、不删除业务对象，连接串只从环境变量读取。若后续需要严格冷缓存复测，应在获得明确授权后安装并使用支持驱逐功能的 `pg_buffercache`，或在可控 PostgreSQL 环境中重启实例并清空操作系统缓存；即便如此，也需要单独说明 Neon 存储层缓存是否可控。
