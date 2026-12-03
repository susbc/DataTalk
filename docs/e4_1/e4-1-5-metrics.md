# E4.1.5 生产指标与统计边界

## 注册表与导出

`core/observability/metrics.py` 提供线程安全 Counter、固定累计桶 Histogram、Gauge、JSON 快照和 Prometheus 文本导出；`instrumentation.py` 提供统一插桩。

`DATATALK_DATA_CLASS` 仅接受 `test`、`manual`、`business`、`unknown`；缺省或非法配置均为 `unknown`。自动化测试显式设置 `DATATALK_DATA_CLASS=test`。

## 已接入指标

- SQL 生成同步／异步与执行：请求数、成功／错误、延迟。
- Metadata：操作、来源、可用性、延迟；`count_tables` 不双计数。
- MCP：请求、错误码、超时、异步并发拒绝和延迟。
- A2A：请求、错误、超时、原任务恢复和受控重试。
- Graph：`write_prepare` 与完整 `pipeline` 分层指标。
- Snapshot／Projection：快照新鲜度、投影滞后、版本差异、次数和耗时。
- JOIN：学习、重复拒绝和延迟。
- Task：`datatalk_active_tasks` 表示当前 A2A 进程内活跃任务数；另有 A2A／快照回执恢复次数。

原 `datatalk_task_backlog{kind="active_inprocess"}` 已更名为 `datatalk_active_tasks`，不再使用 backlog 名称。该 Gauge 不是数据库全局队列深度，也不是多实例聚合值。

## 标签约束

只允许 `operation/status/transport/source/error_code/data_class/result/kind/layer`。禁止原始 SQL、Prompt、Token、用户问题、SQL Hash 及各类高基数 ID 成为标签。Prometheus bucket 为累计语义，`+Inf` 等于样本总数。

当前为进程内注册表，不包含外部持久化、长期趋势或多实例聚合，没有新增常驻 Worker。

## 实际验证

最终 E4.1 **52 passed、0 failed**，其中真实 Neo4j **3 passed、0 skipped**；全量回归 **1508 passed、34 skipped、0 failed**。真实指标样例见 `test-metrics-snapshot.json`，性能边界见 `e4-1-final-report.md`。
