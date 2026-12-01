# DataTalk 第二阶段：Neon PostgreSQL 真实业务表联调报告

## 一、验证范围与结论

本次已在用户提供的 Neon PostgreSQL 目标库中创建并保留独立 Schema `datatalk_validation`，主动构造业务表、写入确定性合成数据、创建二级索引，并完成真实表上的执行计划、JOIN、数据分布、方言转换及 SQL 改写验证。

- 建表与数据写入：通过。
- 四组业务查询索引前后结果一致性：全部通过。
- 四个二级索引：均创建成功；两个订单索引被本次执行计划实际采用。
- MySQL 到 PostgreSQL 的真实表 JOIN 转换：通过。
- 派生表移除改写：结果、语义签名和静态安全检查均通过，但本次中位耗时未改善。
- 测试对象保留：未删除 Schema、表或索引，便于后续复查。
- 凭据处理：连接串仅从环境变量读取，未写入脚本、报告或结果文件。

这些结果只代表本次合成数据、查询形状和运行环境，不构成对所有业务 SQL 的固定收益承诺。

## 二、业务模型与数据规模

| 表 | 行数 | 主要用途 |
|---|---:|---|
| `datatalk_validation.customers` | 10,000 | 客户、城市、客户分层 |
| `datatalk_validation.products` | 1,000 | 商品、分类、价格 |
| `datatalk_validation.orders` | 100,000 | 客户订单、状态、日期、金额 |
| `datatalk_validation.order_items` | 200,000 | 订单明细、商品、数量、成交价 |
| **合计** | **310,000** | — |

表包含主键与外键。脚本重复运行时只接受空表或完整预期行数，避免重复插入；本次实际行数与预期完全一致。

### 2.1 订单状态分布

| 状态 | 行数 | 占比 |
|---|---:|---:|
| PAID | 70,000 | 70% |
| SHIPPED | 15,000 | 15% |
| CANCELLED | 10,000 | 10% |
| PENDING | 5,000 | 5% |

### 2.2 客户城市分布

| 城市 | 行数 | 占比 |
|---|---:|---:|
| Shanghai | 4,000 | 40% |
| Beijing | 2,000 | 20% |
| Shenzhen | 1,200 | 12% |
| Guangzhou | 1,000 | 10% |
| Hangzhou | 600 | 6% |
| Chengdu | 400 | 4% |
| Nanjing | 300 | 3% |
| Wuhan | 200 | 2% |
| Xian | 200 | 2% |
| Suzhou | 100 | 1% |

### 2.3 优化器统计信息

`ANALYZE` 后读取 `pg_stats`，确认以下真实表统计已生成：

| 表 | 列 | `n_distinct` | `null_frac` |
|---|---|---:|---:|
| customers | city | 10 | 0 |
| customers | segment | 3 | 0 |
| orders | customer_id | 9,998 | 0 |
| orders | order_date | 365 | 0 |
| orders | status | 4 | 0 |

统计信息来自目标 PostgreSQL 系统目录，不是 Neo4j 图谱或 SQLite 缓存。

## 三、索引与业务 SQL 执行计划

创建或确认的二级索引：

- `orders_customer_date_idx`：`(customer_id, order_date)`。
- `orders_status_date_idx`：`(status, order_date)`。
- `order_items_order_id_idx`：`(order_id)`。
- `order_items_product_id_idx`：`(product_id)`。

每个查询均使用 `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` 获取真实计划；结果集中的耗时为 5 次执行的中位数，单位为毫秒。

| 场景 | 索引前中位耗时 | 索引后中位耗时 | 中位耗时变化 | 索引前主要扫描 | 索引后实际使用索引 | 结果一致 |
|---|---:|---:|---:|---|---|---|
| 客户近期订单 | 5.507 ms | 0.073 ms | 下降 98.67% | `orders` 顺序扫描 | `orders_customer_date_idx` | 是 |
| PAID 状态＋日期聚合 | 5.456 ms | 0.705 ms | 下降 87.08% | `orders` 顺序扫描 | `orders_status_date_idx` | 是 |
| orders JOIN customers 城市／分层收入 | 8.928 ms | 3.743 ms | 下降 58.08% | `orders`、`customers` 顺序扫描，Hash Join | `orders_status_date_idx` | 是 |
| order_items JOIN orders JOIN products 分类销售 | 42.474 ms | 29.516 ms | 下降 30.51% | 三表顺序扫描，Hash Join | `orders_status_date_idx` | 是 |

### 3.1 计划变化说明

- 客户近期订单：从 `Seq Scan` 变为 `Bitmap Heap Scan + Bitmap Index Scan`，消除排序前的全表扫描，但保留结果排序与 Limit。
- 状态＋日期聚合：从 `Seq Scan` 变为 `Bitmap Heap Scan + Bitmap Index Scan`；PAID 是总体高占比状态，但叠加日期窗口后选择性足够，优化器采用了复合索引。
- 两表收入 JOIN：保留 Hash Join；订单侧采用状态日期索引，客户表仍为顺序扫描。
- 三表分类销售：保留并行聚合和 Hash Join；订单侧采用状态日期索引，`order_items` 与 `products` 仍为顺序扫描。
- 两个 `order_items` 二级索引已经存在，但未出现在本次三表聚合最终计划中。不能仅因索引创建成功就推断其一定被优化器采用。

## 四、真实表方言转换

场景：MySQL `IFNULL` 与 PostgreSQL 不兼容，输入包含真实表 `orders JOIN customers`、状态与日期过滤、分组聚合及排序。

转换结果：

- `IFNULL(c.segment, 'UNKNOWN')` 转为 `COALESCE(c.segment, 'UNKNOWN')`。
- 日期字面量转为显式 `CAST(... AS DATE)`。
- PostgreSQL 排序显式生成 `NULLS LAST`。
- 静态方言转换检查：通过。
- 目标库真实执行：通过，返回 4 个非空分组。
- 执行计划：Hash Join；订单侧使用 `orders_status_date_idx`。
- 单次计划报告执行时间：4.978 ms。

该结果证明此查询形状可在目标库执行，不代表所有 MySQL 函数或任意 JOIN 均已覆盖。

## 五、SQL 改写与业务语义检查

场景：将 `COUNT(order_id)` 外层的派生表移除，直接对带相同过滤条件的 `orders` 聚合。

| 检查项 | 结果 |
|---|---|
| 原 SQL 与优化 SQL 实际结果 | 均为 `order_count = 0` |
| 结果一致性 | 通过 |
| 业务语义签名 | 表、列、过滤、聚合、分组、排序、Limit、DISTINCT 均一致 |
| Agent 语义风险 | `low`，`equivalent = true` |
| SQL 静态校验 | `valid = true`，无错误 |
| 基线中位耗时 | 0.054 ms |
| 改写后中位耗时 | 0.056 ms |
| 中位耗时变化 | 上升 3.70% |
| 两侧执行计划 | 均使用 `orders_customer_date_idx` 的 Index Only Scan |

本场景语义与结果检查通过，但没有可观测的中位性能收益。Agent 不以 AST 结构变化作为结果等价证明；本次还同时核对了语义签名、静态校验和真实结果。

后续已补充非零结果与多并发复测：原 SQL 和优化 SQL 均返回 10，168 次并发查询全部一致；仍未观察到稳定性能收益。严格冷缓存因目标库未安装 `pg_buffercache` 而未验证。详见 `docs/neon-postgresql-rewrite-concurrency-report.md`。

## 六、复现与产物

执行脚本：`scripts/verify_postgresql_business_live.py`。

```bash
TARGET_DATABASE_URL='<目标库连接串>' \
  .venv/bin/python scripts/verify_postgresql_business_live.py \
  --output docs/neon-postgresql-business-results.json
```

原始脱敏结果：`docs/neon-postgresql-business-results.json`。

脚本不会自动删除测试对象。若需清理，应在确认不再需要复查后，单独、显式地处理 `datatalk_validation` Schema。

## 七、限制

1. 数据为确定性合成数据，倾斜与基数是人为设计，不能代表真实生产数据分布。
2. 样本量和远程 Neon 环境有限，耗时可能受缓存、计算规格、网络与并发影响；未进行生产级压力测试。
3. 只验证指定查询和索引组合，未证明新增索引对写入、存储或其他查询的总体收益。
4. 初始派生表改写使用零结果样例；后续非零结果与多并发样例已经补齐，但严格冷缓存仍未验证，亚毫秒差异和网络噪声不能作为稳定收益证明。
5. 方言注册表与转换验证不代表完整数据库能力覆盖；复杂函数、类型、NULL 与排序语义仍需逐场景验证。
