# E0 工程基线与范围核验

## 1. 可复现基线

| 项目 | 实际结果 |
|---|---|
| 工作区 | `.` |
| Git HEAD | `c72f1a272f62cfffd6ebef443d11fed3ded9e406` |
| Python | 3.12.10 |
| 主环境 | `.venv`，未安装或升级 E0 候选依赖 |
| 原始全量回归 | 1380 passed，9 skipped，20.62 秒 |
| 原始回归日志 | `logs/e0/pytest-baseline.log` |

E0 只新增文档、契约、评测集和验证脚本／测试，未修改 `core/`、`app/`、`config.py`、`requirements.txt` 或 `packaging/`，未提交或推送 Git。

## 2. 现有实现的实际边界

- Agent 间通信是 `core/agents/orchestrator.py` 中的同进程同步 Python 方法调用，不是 A2A、MCP、Kafka 或 LangGraph。
- 现有 Orchestrator 已限制最大 5 次 Agent 调用、深度 3、单 Agent 60 秒和总请求 180 秒；超时只能在同步调用返回后检测，不等于可传播的协程／线程取消。
- `core/agents/registry.py` 中现有 `AgentRegistry` 是本地 Python Agent 实例查找。V2.0 中远程发现命名为 `RemoteAgentRegistry`，避免概念冲突。
- `core/agents/router.py` 已有规则短路、规则兜底和置信度融合，默认 `clarify_threshold=0.65`。E0 只评测并给出候选阈值，没有改生产配置。
- `core/agents/response.py` 现有状态为 `running/completed/waiting_for_input/failed`，Artifact 为 `type + data`。V1 Schema 使用增量适配保持兼容。
- 现有 SQLGenerator、RAG、Neo4j、Validator、Correctness、Preflight 和数据库执行能力继续保留；E0 没有另写替代实现。

## 3. SQLite 只读盘点

实际 SQLite 包含 17 张表，而不是仅看 `schema.sql` 得到的 6 张。非零数据包括：

- `conversations` 5 行、`chat_messages` 6 行、`conversation_contexts` 0 行。
- `sql_generation_history` 53 行、`prediction_results` 1 行。
- `risk_blacklist` 3 行、`transaction_record` 8 行、`user_account` 6 行、`users` 12 行。
- 其余元数据／检索和业务样例表为 0 行；完整 17 表 DDL 与行数见 `logs/e0/sqlite-schema-inventory.json`。

因此迁移设计必须分别处理会话、上下文、历史 SQL、反馈、元数据／检索和目标业务样例数据，不能把所有 SQLite 表直接映射为平台控制面表。

## 4. PostgreSQL 真实执行基线

E0 使用本机临时 PostgreSQL 17.10（127.0.0.1:55432、`datatalk_e0`），没有使用或保存任何远程数据库凭据。

### 4.1 转换与优化联调

`docs/e0/postgresql-live-results.json` 的总结果为 `passed=true`：

- 连接为本地只读验证，`read_only=true`，未修改目标数据。
- 4 个方言转换样例全部通过实际结果对比：`IFNULL → COALESCE`、Hive 日期格式、Hive `EXPLODE → UNNEST`、`DATE_ADD` 到 PostgreSQL 日期间隔。
- 派生表消除样例返回相同的 200000 行计数；5 次实测基线中位数 43.748 ms、优化后 10.807 ms，单次样本中位改善 75.297%。该数值只代表本机该样例和当时环境，不作为普遍优化承诺。
- SQL 结构签名和真实行结果均核对；没有把 AST 变化本身当作等价证明。

### 4.2 真实业务表与计划

`docs/e0/postgresql-business-results.json` 的总结果为 `passed=true`，实际准备并核对：

| 表 | 行数 |
|---|---:|
| customers | 10000 |
| products | 1000 |
| orders | 100000 |
| order_items | 200000 |

已验证 4 个索引、真实数据分布、JOIN、业务 SQL、转换和改写样例。订单状态实际分布为 PAID 70%、SHIPPED 15%、CANCELLED 10%、PENDING 5%。执行计划与耗时均以 JSON 中的实际 EXPLAIN ANALYZE 记录为准，不从架构文档推测。

## 5. 安全与范围结论

- 没有读取、打印或持久化远程连接串；E0 结果文件仅记录本地主机、数据库名和验证角色。
- 核心 DDL 验证在事务内创建独立 Schema 和临时非特权角色，完成后回滚，实测无残留。
- E0 没有实现 LangGraph 主图、Checkpointer 适配器、MCP／A2A 服务、Kafka／Outbox、生产迁移或受控执行服务。
- 依赖兼容必须以隔离环境的最终 `pip check`、导入 smoke 和全量 pytest 实测为准；主环境当前存在冲突，不能据候选 requirements 文件宣称通过。
