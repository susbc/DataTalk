# DataTalk 当前异步架构与用量盘点

日期：2026-12-02  
范围：E4 必要性评估的只读工程盘点；不修改业务代码，不实施 Kafka。

## 1. 当前主链路

```text
Streamlit / 调用方
  ├─ Legacy Orchestrator（默认生产路径）
  └─ LangGraph（Feature Flag）
       ├─ Router / SQL Generation / 内部领域模块
       └─ Metadata Node
            ├─ 本地 Metadata QA（原有路径）
            └─ A2A Metadata QA（显式启用）
                 └─ MCP → MetadataService / Neo4j / LiveDB / SQLite

SQL 生成成功提取 SQL → 同步写 SQLite 历史
SQL 执行完成／失败 → 同步更新 SQLite 历史与消息
图谱构建／血缘导入／JOIN 增强 → UI 手动触发，同步执行
```

没有 Kafka 位于任何现有链路中。A2A 的 SSE 是远程任务进度流，MCP 是工具调用，均不是异步事件总线。

## 2. 组件级盘点

| 能力 | 触发方式 | 执行／通信 | 状态与恢复 | 是否持久后台任务 |
|---|---|---|---|---|
| LiveDB 元数据读取 | Metadata 查询时 | 同步按需反射 | 返回来源与完整性；无变更位点 | 否 |
| Neo4j 图谱构建 | 图谱页按钮 | 同步抽取、增强、编译、装载 | 原子批次＋数量验证；普通 MERGE 不清理源端删除 | 否 |
| LiveDB 三层装载 | 已测试命名连接＋按钮 | 同步反射并写 Neo4j | 原子批次＋数量验证；不生成 JOIN／血缘 | 否 |
| 标准／SQL 血缘导入 | 文件／SQL 输入＋按钮 | 同步解析和装载 | `replace_existing` 仅清目标库血缘／依赖边 | 否 |
| JOIN 历史学习 | 历史页先提取、再确认 | sqlglot AST＋同步 Neo4j 写 | 更新计数和权重；无事件 ID 幂等 | 否 |
| SQL 历史 | SQL 成功提取后 | 同步 SQLite INSERT | 有保留清理；无 SQL 的失败生成不入此表 | 否 |
| SQL 执行审计更新 | 用户执行后 | 同步 UPDATE／治理 CAS | 成功记录进入 Few-shot；不是完整合规审计 | 否 |
| 会话与消息 | 会话操作 | 同步 SQLite，进程内 RLock | 会话数量清理；单文件存储 | 否 |
| 长期记忆巩固 | 每 4 条助手消息（默认） | 请求内同步 LLM 调用和写库 | 失败记日志并跳过；无待重试队列 | 否 |
| MCP 工具执行 | 每次工具调用 | `ThreadPoolExecutor`，默认 16 workers＋工具信号量 | 超时／取消；底层同步调用不能强杀 | 否，是有界请求执行器 |
| A2A Task | 客户端 JSON-RPC | 异步 producer＋SSE | PostgreSQL TaskStore、原子操作映射、断连核对 | 有任务持久化，但不是通用事件 Worker |
| E1 可靠操作 | start／resume／recover 调用 | LangGraph＋PostgreSQL | Checkpoint、幂等、有限重试、真实故障测试 | 否，恢复由调用触发 |
| MCP 同步 Client | 同步调用方 | 独立事件循环线程 | 管理请求生命周期 | 否 |
| A2A 同步 Client | 同步调用方 | 独立事件循环线程 | 轮询／恢复远程 Task | 否 |
| SQL preflight／看门狗 | 单次 SQL 预检／执行 | 临时 Thread／Timer | 超时和资源限制 | 否 |
| GitHub Release 检查 | 应用启动一次，之后默认每 6 小时 | daemon 后台线程＋HTTPS | 进程内缓存；失败降级 None | 是后台循环，但不是业务任务系统 |

## 3. 存储与审计边界

### 3.1 SQLite

`core/history/sqlite_client.py` 和 `core/conversation/store.py` 共用默认 `data/text2sql.db`：

- `sql_generation_history`：用户问题、生成 SQL、校验、执行、治理身份和反馈关联。
- `user_feedback`：历史反馈。
- `conversations`：会话、摘要、事实和计数。
- `chat_messages`：消息、SQL、状态、执行耗时、反馈和元数据。
- 其他元数据／检索表用于应用能力，不是事件日志。

历史上限默认 1000，会话上限默认 500；因此不能用当前行数推断累计任务量。历史保存入口要求存在生成 SQL，故不能把它当完整请求审计。

### 3.2 PostgreSQL

E1 已使用 PostgreSQL 保存 Checkpoint 关联、业务操作、审批和幂等状态；E3 已使用 SDK `DatabaseTaskStore` 与 `datatalk_a2a_operations`。这些能力提供工作流和远程 Task 恢复证据，但没有 Outbox／Inbox，也没有跨系统事件分发。

当前没有生产任务量监控数据。本机测试数据库中的临时 Schema 和故障测试记录不能作为业务流量。

### 3.3 Neo4j

Neo4j 是元数据、血缘和关系投影，不是工作流状态库或事件日志。当前普通 MERGE 装载可幂等创建／更新对象，但不能仅凭“写入数量不少于预期”证明快照完全一致。删除、失效、版本单调和权威快照重建仍是事件化前必须解决的能力。

### 3.4 内存与日志

- MCP `AuditLog` 是本地／测试内存收集器。
- 更新检查缓存和 E3 撤销／重放状态是进程内实现。
- Loguru 日志用于诊断，不是可重放业务事件流；`logs/app.log` 同时包含自动化测试与手工运行。

## 4. 实测本地用量

采集方法和完整 JSON 见 `local-usage-evidence.json`。

### 4.1 SQLite 当前保留量

| 项目 | 数值 |
|---|---:|
| SQL 历史 | 53 |
| 执行 pending／success／fail | 46／6／1 |
| 校验 success／pass／fail | 46／6／1 |
| 非空历史 `session_id` 数 | 39 |
| 会话 | 5 |
| 消息 | 6 |
| 含 SQL 的消息 | 3 |
| 用户反馈 | 0 |
| SQLite 文件大小 | 290,816 bytes |

SQL 历史存储日期跨 2026-03-21～2026-11-26；会话／消息时间戳按 UTC 聚合。当前数据可能包含初始化种子，且存在保留清理和人工删除入口，因此不计算“日均生产请求”。

### 4.2 生成入口日志

| 项目 | 数值 |
|---|---:|
| 固定生成入口记录 | 815 |
| 同步入口 | 687 |
| 异步入口 | 128 |
| 不同查询指纹 | 10 |
| 首条／末条本机时间 | 2026-12-01 13:57:33.176／2026-12-02 09:46:20.692 |

同一查询指纹出现多个同步／异步入口，且记录集中来自测试。815 是日志行数，不是独立请求数、用户数或生产 QPS。

### 4.3 Neo4j 当前子图

| 节点 Label | 数量 |
|---|---:|
| Database | 2 |
| Table | 30 |
| Column | 290 |
| Layer | 6 |
| Process | 1 |
| SqlVersion | 35 |
| **合计** | **364** |

| 关系类型 | 数量 |
|---|---:|
| CONTAINS | 161 |
| HAS_COLUMN | 161 |
| DERIVES_TO | 126 |
| DEPENDS_ON | 49 |
| HAS_SQL_VERSION | 35 |
| HAS_TABLE | 14 |
| READS | 14 |
| WRITES | 11 |
| **合计** | **571** |

这是 2026-12-02 只读查询得到的当前图谱规模，不是真实数据库完整对象数，也不是变更事件数量。

## 5. 未发现的能力

在当前代码、生产 `requirements.txt` 和 E3 候选锁中未发现：

- Kafka 客户端、Topic、Producer／Consumer、消费组或 Lag 指标。
- PostgreSQL Outbox／Inbox、Relay、DLQ 或事件重放工具。
- Celery、APScheduler、常驻领域 Worker 或通用持久任务队列。
- 外部元数据 CDC、Schema 轮询指纹或定时快照调度。
- 外部 Webhook／事件订阅方及契约。
- 生产请求量、任务积压、异步事件吞吐和消费者 Lag 监控。

“未发现”限定于当前仓库和已提供资料，不代替企业平台清单确认。

## 6. 实施任何事件方案前必须补齐的指标

### 6.1 请求与任务

- 按引擎、意图和结果统计请求数、错误数、P50／P95／P99；避免把原始用户问题、SQL 或高基数字段放入指标标签。
- SQL 生成、执行、Metadata A2A／MCP 的调用次数、耗时、超时、重试和取消。
- Task 按状态的数量、排队时间、执行时间、恢复次数、幂等命中和重复拒绝。
- 保留与清理记录数，区分种子、测试、手工和生产数据。

### 6.2 图谱与元数据

- 各数据源权威快照时间、采集时间、投影完成时间和新鲜度。
- 新增／修改／删除／失效对象数，构建时长、失败、重试和回滚。
- 权威源与 Neo4j 的表／字段／关系数量差异和抽样对账。
- JOIN 学习的历史记录 ID、审核状态、重复应用拒绝和权重变更审计。

### 6.3 若建设轻量 Worker 或 Kafka

- 待处理量、最老事件年龄、处理速率、重试、DLQ 和幂等拒绝。
- Worker 租约／Fencing 或 Kafka 消费位点与 Lag。
- PostgreSQL 锁等待、连接、CPU／IO，以及 Neo4j 写入延迟和失败。
- 重放范围、操作者、审批、事件数和最终对账结果。

只有这些指标与真实消费者需求形成证据后，才能量化比较 Kafka 的收益和成本。
