# DataTalk E0 工程基线与契约设计交付报告

> 日期：2026-12-01  
> 架构基线：V2.0（已冻结）  
> 阶段：E0 已完成交付，等待验收；**未进入 E1**  
> 代码基线：`c72f1a272f62cfffd6ebef443d11fed3ded9e406`

## 1. 执行结论

本次以实际工程代码、只读 SQLite 盘点、本机 PostgreSQL 实库和两个 Python 环境的真实执行为依据，完成了 E0 的基线、契约、Router 评测、依赖矩阵、PostgreSQL ER／DDL、Checkpoint 内部 Schema、数据生命周期、SQLite 迁移设计、身份授权边界和关键故障窗口矩阵。

E0 未修改现有业务代码或生产 `requirements.txt`，未实现 LangGraph 主图、Checkpointer 授权适配器、MCP／A2A 服务、Kafka／Outbox、SQLite 生产迁移或受控执行服务。新增内容仅为 E0 文档、Schema、评测集和验证脚本／测试。

## 2. 核心实测结果

| 验证项 | 实际结果 | 证据 |
|---|---|---|
| 原始全量基线 | **1380 passed，9 skipped in 20.62s** | `logs/e0/pytest-baseline.log` |
| 主环境最终全量回归（含 E0 测试） | **1391 passed，9 skipped in 16.25s** | `logs/e0/pytest-final-main.log` |
| 最终候选依赖环境全量回归 | **1391 passed，9 skipped in 14.45s** | `logs/e0/compat-pytest.log` |
| E0 新增测试 | **11 passed**（含实库 DDL 用例） | `logs/e0/pytest-e0.log` |
| JSON Schema | **6 个 Schema，17/17 检查通过** | `docs/e0/contract-validation-results.json` |
| Router 评测 | 30 条、41 个阈值；候选 0.73，29/30 正确，0 次严重误路由 | `docs/e0/router-evaluation-results.json` |
| 核心 PostgreSQL DDL | **11 张业务表，15/15 检查通过，无残留** | `docs/e0/postgresql-ddl-validation-results.json` |
| Checkpointer 内部 Schema | **4 张框架表、迁移 0–9 全部执行，无残留** | `docs/e0/checkpoint-postgres-schema-inventory.json` |
| 故障恢复语义模型 | **FW-01–FW-05，5/5 通过** | `docs/e0/failure-window-validation-results.json` |
| PostgreSQL 方言转换联调 | 4 个转换样例及优化样例通过 | `docs/e0/postgresql-live-results.json` |
| PostgreSQL 业务联调 | 10000 客户、1000 产品、100000 订单、200000 订单明细；索引／JOIN／分布／计划通过 | `docs/e0/postgresql-business-results.json` |
| SQLite 盘点 | 实际 17 张表及逐表 DDL／行数 | `logs/e0/sqlite-schema-inventory.json` |

最终交付一致性检查见 `docs/e0/delivery-validation-results.json`。

## 3. 交付物索引

### 3.1 架构、现状和安全边界

- `改造方案.md`：顶部已标记为正式冻结的 V2.0 架构基线，不重开架构设计。
- `docs/e0/engineering-baseline.md`：实际代码、同步 Orchestrator 限制、SQLite 盘点、PostgreSQL 联调和范围核验。
- `docs/e0/identity-authorization-lifecycle.md`：用户／租户、数据库连接、数据权限、身份委派、审批和保留边界。
- `docs/e0/dependency-compatibility.md`：主环境冲突、最终候选版本、排除组合、验证和回滚。
- `docs/e0/e0-candidate-requirements.txt`、`docs/e0/e0-candidate-lock.txt`：候选直接版本及实际完整 152 项 lock；未替换生产依赖。

### 3.2 契约和 Router

- `contracts/agent/v1/`：Common、ErrorCode、TaskEnvelope、AgentRequest、AgentResponse。
- `contracts/events/v1/event-envelope.schema.json`：E4 可选事件契约，不是 E1 Kafka 实施。
- `contracts/examples/v1/`：四个有效示例。
- `docs/e0/contract-design.md`：兼容映射、身份约束和跨字段不变量。
- `eval/e0/router_golden_set.json`、`docs/e0/router-evaluation.md`：数据集、阈值扫描、结果和限制。

### 3.3 PostgreSQL、Checkpoint 和迁移

- `docs/e0/postgresql-design.md`：11 表完整 Mermaid ER、表职责、字段级权威矩阵、生命周期和 SQLite 映射／回滚。
- `docs/e0/postgresql-core-ddl.sql`：可执行核心 DDL，含主外键、检查约束、索引和 FORCE RLS。
- `docs/e0/checkpoint-schema.md`、`docs/e0/checkpoint-postgres-schema-inventory.json`：实际包初始化、字段、主键、索引、迁移和多租户结论。
- `docs/e0/postgresql-ddl-validation-results.json`：真实 DDL 和跨租户负例结果。

### 3.4 故障窗口

- `docs/e0/failure-window-matrix.md`：五类指定故障的恢复、幂等、状态核对、测试编号和未来真实注入阶段。
- `docs/e0/failure-window-validation-results.json`：可执行恢复语义模型的实际结果。
- `scripts/e0/validate_failure_windows.py`、`tests/e0/test_failure_windows.py`：复现入口。

## 4. 关键设计结论

### 4.1 Router 候选阈值不是线上模型结论

候选 `clarify_threshold=0.73` 来自 30 条 Golden Set 和真实 Router 决策逻辑：准确率 96.67%、严重误路由 0、覆盖率 76.67%、选择性准确率 100%。无 LLM 路径默认 0.65 的准确率为 80.00%。

完整策略路径使用每例标注的 LLM 响应，不是真实大模型调用。生产默认值仍保持 0.65；上线前必须以独立标注集、实际模型和固定 Prompt／参数复测，不能直接把 96.67% 宣称为线上模型准确率。

### 4.2 业务状态与 Checkpoint 不双写同义状态

- `business_task` 是业务生命周期权威来源；Checkpoint 只保存图执行和恢复状态。
- `conversation_context` 保存 ContextManager 会话实体状态和版本，不混入图 channel 状态。
- `task_run` 只关联 `thread_id + checkpoint_namespace + latest_checkpoint_id`，不复制完整图 State。
- 审批、幂等、Artifact 和审计各有独立权威表，不从 Checkpoint JSONB 反推第二套业务状态。

### 4.3 多租户必须显式授权

`thread_id` 在 `workflow_thread` 中全局唯一；业务子表带 tenant 复合外键并启用 FORCE RLS。实际 Checkpointer 的 4 张表都没有 `tenant_id`，因此 E1 的统一入口必须在每次 get／put／list／delete／resume 前验证 `workflow_thread` 归属，不能假设框架自动隔离。

### 4.4 外部结果未知不能盲目重放

五类故障窗口统一采用稳定幂等键、外部操作 ID、业务版本和回执对账。外部成功但 Checkpoint 失败、业务提交但图未推进、A2A 断连、审批后崩溃及恢复重复触发都有明确恢复路径。`unknown` 状态先查询原操作；无法确认时转人工，不用租约到期推断“未执行”。

### 4.5 E1 两项阻断性安全与恢复门禁

- **实际运行角色验收**：E1 必须分离 DDL Migration Role、Application Runtime Role 和 Checkpointer Runtime Role。后两者必须使用真实运行连接证明 `rolsuper=false`、`rolbypassrls=false`、不拥有相关表且不能切换到特权角色；应用账号必须实测跨租户读写被拒绝，Checkpointer 账号必须通过适配器实测跨租户 get／list／delete／resume 被拒绝。E0 的临时 `NOLOGIN NOSUPERUSER NOBYPASSRLS` 角色负例只验证草案 DDL，不计作该门禁完成。详见 `docs/e0/identity-authorization-lifecycle.md` 第 6 节。
- **真实进程故障注入**：E1 必须交付 `FW-01-REAL`：真实 LangGraph 节点完成持久化外部操作后，强制杀死工作进程；随后以全新进程和真实 `PostgresSaver` 恢复原 Checkpoint，查询原幂等记录和外部回执，完成对账且外部调用总数保持 1。不得以内存模型、抛异常或进程内重启替代。具体拓扑、故障点、断言和日志证据见 `docs/e0/failure-window-matrix.md` 第 5 节。

## 5. 依赖验收结论

最终候选为 LangGraph 0.6.11、Checkpoint Postgres 2.0.25、LangChain 0.3.27／Core 0.3.83、MCP 1.26.0、A2A SDK 0.2.16、psycopg 3.3.9 等。候选环境的关键导入、`pip check`、Checkpointer setup 和 1391 项回归全部通过，且没有 Checkpointer 版本警告。

验证采用当前 `.venv` 的一次性隔离副本，证明当前环境的升级候选可行；它不是干净容器首次安装证明。E1 部署前仍需用完整 lock 在全新 CI／容器重建并复测。主环境保持原状，因此其既有企业依赖冲突没有被本次 E0 擅自“修复”。

## 6. 验收清单

| E0 要求 | 状态 | 验收依据／边界 |
|---|---|---|
| 固化回归与真实 PostgreSQL 样例 | 已交付 | 原始、主环境和候选环境日志及真实联调 JSON |
| Router Golden Set 和阈值评测 | 已交付 | 30 条、41 阈值；实模型复测留作生产门禁 |
| 核心 JSON Schema 和兼容测试 | 已交付 | 6 Schema、17 项检查、现有响应和错误码保留 |
| LangGraph／A2A／MCP 依赖评估 | 已交付 | 最终候选导入、pip check、全量回归；干净环境重建属 E1 部署门禁 |
| 用户／租户／连接／权限／委派／审批／保留设计 | 已交付 | 身份授权文档、DDL 和负例 |
| 完整逻辑 ER 和核心 DDL | 已交付 | 11 表、15 项实库检查、无残留 |
| Checkpoint 真实内部 Schema 与职责矩阵 | 已交付 | 组件 setup、4 表、迁移 0–9、字段级权威矩阵 |
| SQLite 映射、校验、双读、回滚和备份方案 | 已交付 | 基于实际 17 表盘点；未执行生产迁移 |
| 五类关键故障窗口矩阵 | 已交付 | 五项模型通过；真实故障注入按 E1／E3／E5 验收 |
| 自动化测试和现有功能回归 | 已交付 | 主环境和候选环境均 1391 passed、9 skipped |
| 不修改业务代码、不进入 E1 | 已遵守 | 指定业务路径 Git diff 为空；无 E1 运行组件 |

## 7. 明确未完成项与后续阶段

以下不是 E0 漏报，也不能被上述结果替代：

1. E1：真实 LangGraph 主图／子图、PostgreSQL Checkpointer 授权适配、进程崩溃恢复、有限重试、取消、审批 interrupt、SQLite 迁移器和 Legacy 回退。
2. E2：MCP Server、真实身份委派、工具授权和资源限制。
3. E3：Metadata QA A2A 服务、RemoteAgentRegistry、SSE／断连／重启／取消的真实故障测试。
4. E4：按需 Outbox／Inbox、Kafka、DLQ 和投影对账；E0／E1 不提前建设。
5. E5：复用现有 Validator／Correctness／Preflight／执行能力的统一受控边界，以及真实审批、权限、故障和生产灰度。

E0 到此冻结并等待验收，不自动启动 E1。
