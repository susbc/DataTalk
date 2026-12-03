# E3.4 安全、真实数据联调与性能报告

日期：2026-12-02

## 1. OIDC 与身份委派实测

`tests/e3/test_e3_4_security.py` 的 3 项测试通过，覆盖：

- 真实 RSA 签名验证，以及错误密钥、过期、错误 Issuer、错误 Audience、缺少最小 Scope 的拒绝。
- `sub` 用户与 `act.sub` 服务身份分离；数据库、表、数据源及全局图谱统计权限进入 MCP 服务端授权。
- Task、Run、Tenant、JTI 和有效期约束；跨 Task／Run 重放拒绝，同 JTI＋同 Task／Run 可用于恢复。
- 撤销后拒绝；无令牌、过期、Scope 不足和跨租户 Task 查询失败关闭。
- HTTP 响应、Task、Artifact 不携带访问令牌；Prompt Injection 文本只作为数据，不改变固定路由或授权。

必须保留的边界：

1. `LocalOIDC` 是真实 RSA JWT 测试提供器，不是企业 IdP；`HTTPXJWKSProvider` 支持 HTTPS Discovery／JWKS，但本轮未连接真实企业 OIDC。
2. 撤销／重放 Store 是线程安全的进程内实现，尚未替换为多副本共享生产存储。
3. 因此本报告证明 OIDC 验证与受限委派代码路径可运行，不宣称企业生产身份认证已经完成验收。

## 2. 真实 Neo4j 全链路

`tests/e3/test_e3_4_real_neo4j.py` 分别通过 Streamable HTTP 与 Stdio 执行：

```text
LangGraph → Remote Metadata QA → A2A → MetadataQAAgent
         → MCP → 现有 MetadataService → 真实 Neo4j
```

两种传输均与直接 MetadataService 对照，状态完成、表数与字段数一致，响应来源为 `neo4j`，并保留 LangGraph 和 A2A 诊断。实际图谱为 2 个数据库节点、30 张表、290 个字段、0 条 `CONNECTS` 关系边；这些是 Neo4j 已导入图谱统计，不代表目标业务数据库完整结构。

本轮修复了一个真实联调缺陷：MetadataService 的浮点 `updated_at` 经 Protobuf JSON 往返后文本精度变化，导致 Artifact SHA-256 误报。现已在摘要计算前统一执行 Protobuf JSON 数值规范化，并加入浮点 Artifact 与篡改拒绝回归。修复后真实 Neo4j 双传输和协议测试合计 `6 passed`。

## 3. 目标业务数据库门禁

当前实际配置检查：

```text
configured_dialects=[]
postgresql_url_set=false
```

因此 Neon／目标 PostgreSQL 业务元数据源没有进入本轮链路，不能宣称真实目标库联调通过。凭据不得写入代码、命令日志或报告；如需补测，应通过安全环境注入 `LIVE_DB_POSTGRESQL_URL`，再验证目标库来源、表结构和权限边界。

## 4. 持续 Streamable HTTP 性能

脚本：`scripts/e3/run_performance.py`  
原始样本：`docs/e3/performance-comparison.json`

方法：每条路径预热 3 次、正式样本 30 个，本机同步串行测量并轮换路径顺序；P50／P95／P99 均为 nearest-rank。MCP 与 A2A HTTP Server 在整个测量期间持续运行，A2A HTTP Client 复用；每次 MCP 调用仍创建新会话并 initialize。LangGraph 使用 InMemorySaver。

| 路径 | 样本数 | P50 | P95 | P99 | Mean | Min | Max |
|---|---:|---:|---:|---:|---:|---:|---:|
| Direct Metadata Agent | 30 | 0.017 ms | 0.022 ms | 0.024 ms | 0.017 ms | 0.012 ms | 0.024 ms |
| LangGraph＋本地 Agent | 30 | 0.910 ms | 1.033 ms | 1.071 ms | 0.917 ms | 0.774 ms | 1.071 ms |
| LangGraph＋A2A＋持久 HTTP MCP | 30 | 23.203 ms | 25.559 ms | 44.232 ms | 24.142 ms | 22.585 ms | 44.232 ms |

远程链路相对本地 LangGraph 的增量：P50 22.293 ms、P95 24.526 ms、P99 43.161 ms。30 个样本下 P99 就是本组最大值，不能据此推断生产长尾分布。

范围限制：该测量使用确定性 Metadata 夹具，不包含 LLM、真实 Neo4j／PostgreSQL 网络或 PostgreSQL Checkpoint；两个 HTTP Server 由同一测试进程的独立持续服务承载，不是生产集群、独立容器或并发压测。它用于量化协议与编排开销，不外推为完整 Text2SQL 业务延迟。

部署结论：生产候选优先持续运行的 Streamable HTTP，Stdio 保留本地开发与集成对照。MCP 会话复用尚未实现，不能为降低延迟绕过 MCP 的初始化、身份或授权。
