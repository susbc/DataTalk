# DataTalk E3 A2A Agent 服务化交付与验收申请

日期：2026-12-02  
状态：**E3.1～E3.4 代码与本阶段可执行验证已完成，停止等待验收；未进入 E4／E5。**

## 1. 交付结论

已只服务化 Metadata QA Agent，交付正式 A2A Server／Client、Agent Card、Skills、RemoteAgentRegistry、独立服务入口、SSE 生命周期、PostgreSQL TaskStore、幂等恢复、Artifact 校验、OIDC 受限委派和默认关闭的回滚路径。

真实链路 `LangGraph → A2A → MCP → MetadataService → Neo4j` 已在 HTTP 与 Stdio 两种 MCP 传输运行，并与直接领域调用对照。真实独立 A2A Python 进程 SIGKILL／重启后恢复原 Task 和 Artifact。生产流量默认仍为 Legacy，A2A 与本地回退默认关闭。

本阶段没有拆分其他 Agent，没有建设 Kafka、Outbox、Inbox，没有重写 MetadataService、Neo4j Repository、MCP 工具或 SQL 业务逻辑。

## 2. 最终实测摘要

| 验证 | 实际结果 |
|---|---|
| E3 协议、部署、生命周期、安全、真实 Neo4j | **18 passed，0 failed**；专项记录见 `logs/e3/pytest-e3.log` |
| E3＋E1 Feature Flag＋E2 Rollback 联合复验 | `24 passed, 2 skipped`；真实 PostgreSQL 恢复随后单独通过 |
| E3 独立进程 SIGKILL／PostgreSQL 恢复 | `1 passed`，原 Task／Artifact、唯一映射均核对 |
| 真实 Neo4j HTTP／Stdio＋协议摘要回归 | `6 passed` |
| 候选环境依赖 | `pip check`：无损坏依赖 |
| 语法检查 | A2A、MCP、Workflow、E3 脚本与测试 `compileall` 通过 |
| 持续 HTTP 性能 | 每路径 30 个样本；P50／P95／P99 见专项报告 |
| 最新全量回归 | **1481 passed，9 skipped，0 failed**，60.39 秒 |

全量回归命令同时注入本机真实 E0／E1／E3 PostgreSQL DSN，E3 真实 Neo4j 测试也实际执行。9 个跳过项不计为通过。原始日志：`logs/e3/pytest-full.log`。

首次全量运行为 `1467 passed, 9 skipped, 14 errors`；错误全部来自 E1 测试硬编码依赖的本机 `datatalk_e1` 数据库不存在。创建该隔离测试库后，使用相同候选代码重跑得到最终通过结果；没有通过修改业务断言或隐藏错误消除失败。

## 3. 十项交付要求索引

| 要求 | 交付物与证据 |
|---|---|
| 1. A2A Server／Client 完整代码 | `core/a2a_agents/server.py`、`client.py`、`contracts.py` |
| 2. Agent Card 与 Skills | `metadata_agent_card()`；`docs/e3/architecture.md`；`tests/e3/test_e3_1_protocol.py` |
| 3. RemoteAgentRegistry | `core/a2a_agents/registry.py`；仅发现，不转发业务请求 |
| 4. Task 生命周期与 Artifact 契约 | `core/a2a_agents/operations.py`、`contracts.py`；`docs/e3/e3-3-report.md` |
| 5. LangGraph → A2A → MCP → 真实数据库 | `tests/e3/test_e3_4_real_neo4j.py`；真实 Neo4j 双传输通过；目标 Neon 尚未配置 |
| 6. OIDC 与身份委派安全报告 | `core/a2a_agents/security.py`、`mcp_security.py`；`docs/e3/e3-4-report.md` |
| 7. 真实 A2A 故障注入 | `tests/e3/test_e3_3_lifecycle.py`、`test_e3_3_postgres_recovery.py`；`docs/e3/e3-3-report.md` |
| 8. 真实数据库联调报告 | 真实 Neo4j 与本机 PostgreSQL 通过；目标业务库门禁见 `docs/e3/e3-4-report.md` |
| 9. 性能对比 | `scripts/e3/run_performance.py`、`docs/e3/performance-comparison.json`、`docs/e3/e3-4-report.md` |
| 10. 全量回归、回滚与最终验收 | 本报告、`logs/e3/pytest-full.log`、`docs/e3/rollback-plan.md` |

## 4. 新增与修改文件清单

### 4.1 A2A 领域与协议代码

- `core/a2a_agents/__init__.py`
- `core/a2a_agents/contracts.py`：DataPart、请求绑定、版本化 Artifact、SHA-256 与 Protobuf 数值规范化。
- `core/a2a_agents/security.py`：OIDC／JWKS、受限委派、撤销与重放策略。
- `core/a2a_agents/registry.py`：RemoteAgentRegistry 控制面。
- `core/a2a_agents/client.py`：正式异步／同步 Client、SSE、超时、取消、断连核对与恢复。
- `core/a2a_agents/server.py`：Agent Card、正式 Server、授权 Handler、原子幂等与 Task 生命周期。
- `core/a2a_agents/operations.py`：内存开发映射、PostgreSQL 原子映射与 SDK DatabaseTaskStore 装配。
- `core/a2a_agents/deployment.py`：独立 MCP／A2A 服务装配与持续 HTTP 生命周期。
- `core/a2a_agents/mcp_security.py`：A2A 身份到 MCP 用户／服务双身份的重新验证映射。
- `core/a2a_agents/remote_agent.py`：LangGraph 远程节点适配与显式回退。
- `core/workflow/a2a.py`：A2A Feature Flag、配置校验与注册表适配。

### 4.2 现有能力适配

- `core/mcp_tools/client.py`：修复同步 Client 跨事件循环的 ContextVar 委派传递；每次任务绑定调用方上下文，不共享保存用户令牌。
- `core/workflow/factory.py`：接入显式 A2A Flag、身份工厂、互斥 MCP／A2A 装配和资源关闭；默认 Legacy 不变。
- `core/workflow/graph.py`：沿用 E1 Metadata Node 和 Run 上下文，远程 Agent 仍通过原 Agent 接口调用。
- `core/app_context.py`：沿用 E1 统一 Feature Flag 入口，默认仍构造 Legacy。

### 4.3 服务与验证入口

- `scripts/e3/metadata_agent_server.py`
- `scripts/e3/mcp_server.py`
- `scripts/e3/fault_agent_server.py`：测试专用故障服务。
- `scripts/e3/test_neo4j_mcp_server.py`：测试专用只读真实图谱 Stdio 服务。
- `scripts/e3/run_performance.py`

### 4.4 自动化测试

- `tests/e3/helpers.py`
- `tests/e3/test_e3_1_protocol.py`
- `tests/e3/test_e3_2_deployment.py`
- `tests/e3/test_e3_3_lifecycle.py`
- `tests/e3/test_e3_3_postgres_recovery.py`
- `tests/e3/test_e3_4_security.py`
- `tests/e3/test_e3_4_real_neo4j.py`

### 4.5 文档、锁与原始结果

- `docs/e3/e3-candidate-requirements.txt`
- `docs/e3/e3-candidate-installed-lock.txt`
- `docs/e3/e3-1-report.md`
- `docs/e3/e3-2-report.md`
- `docs/e3/e3-3-report.md`
- `docs/e3/e3-4-report.md`
- `docs/e3/architecture.md`
- `docs/e3/rollback-plan.md`
- `docs/e3/performance-comparison.json`
- `docs/e3/e3-delivery-report.md`
- `logs/e3/pytest-e3.log`
- `logs/e3/pytest-full.log`

生产 `requirements.txt` 未修改。

## 5. 回滚与流量

- 默认 `DATATALK_WORKFLOW_ENGINE=legacy`、`DATATALK_A2A_ENABLED=false`、`DATATALK_A2A_LOCAL_FALLBACK=false`。
- 回滚 A2A 只需关闭 Flag 并重启应用；可进一步切回 Legacy。
- 回滚不删除 PostgreSQL Task、操作映射或 Checkpoint；未终态任务先核对原状态，不盲目生成新操作。
- 本地回退必须显式开启，并保留审计标记。

详见 `docs/e3/rollback-plan.md`。

## 6. 尚未满足的生产验收边界

1. **企业 IdP 未实际接入。** 本地 RSA OIDC 证明签名和委派逻辑，不冒充企业生产认证。
2. **撤销／重放状态不是共享生产存储。** 多副本部署前需替换并验证一致性。
3. **Neon／目标业务 PostgreSQL 未配置。** 当前 `configured_dialects=[]`，目标库联调未完成，不计为通过。
4. **性能不是生产容量验收。** 当前为本机串行轻量夹具、内存 Checkpoint、同进程持续 HTTP Server；未做生产集群并发与长尾验证。
5. **生产流量未切换。** 默认 Legacy；未经验证身份和上述门禁不得启用。
6. **传输安全边界。** 非本机 Agent Registry 强制 HTTPS，但实际生产 TLS、密钥轮换、网络策略与共享撤销仍需部署验收。

**E3 到此停止，等待验收，不自动进入 E4。**
