# E2 身份、授权与不可信数据安全报告

日期：2026-12-01

## 1. 身份边界

当前实现是**服务端预置测试令牌身份**，不是企业生产认证：

- 令牌仅用于查找服务端预置的 `RequestIdentity`。
- 每次身份同时包含用户 Principal 和服务 Principal，二者租户必须一致。
- 用户与服务均具有工具 scope 才允许发现和调用。
- HTTP 身份仅来自 Authorization Bearer 头；Stdio 仅来自受控 `_meta`。
- 请求中的自声明 `tenant_id`、`subject`、`scopes` 不参与授权。
- 未配置显式测试身份时，`scripts/e2/server.py` 拒绝启动。

**尚未实现企业 OIDC、JWT 校验、IdP 身份委派、密钥轮换或生产服务身份签发。** E3 必须验证受限身份委派：A2A 服务身份不等于最终用户身份，远程 Agent 不自动继承用户全部权限；委派凭证需绑定目标 Agent、租户、scope、受众和有效期，MCP Server 仍须重新鉴权。详见 `docs/e2/review-response.md`。

## 2. 已执行安全验证

| 验证项 | 实际结果 |
|---|---|
| 无效 Stdio／HTTP 身份 | 工具发现为空，调用返回 `AUTH_REQUIRED` |
| metadata-only 身份发现 | 仅发现 4 个 Metadata 工具，不能发现 SQL／Graph／Retrieval 工具 |
| 用户或服务缺少 scope | `PERMISSION_DENIED` |
| 越权数据库、数据源、表 | 拒绝或按授权集合过滤，结果标明完整性下降 |
| 客户端伪造租户和权限 | 被忽略，以服务端预置身份为准 |
| 密码、DSN、嵌套凭据参数 | 传输前返回 `INVALID_ARGUMENT` |
| 多语句、写操作、危险函数 | 现有 SQL 校验失败关闭 |
| 系统 Schema、内部表、超范围表 | `check_query_scope` 判定无效 |
| 下游驱动异常 | 只返回稳定错误码和公共消息，原始异常文本不泄露 |
| 工具结果中的凭据字段 | `UNTRUSTED_CONTENT_REJECTED` |
| Prompt Injection 文本 | 保留为普通数据，不执行、不改变授权 |
| NaN／无穷数值、非法类型、超深结构 | 失败关闭 |
| Trace 与审计 | Trace 保留；审计只含 SQL SHA-256、主体、工具、结果码和延迟，不记录 SQL 原文或凭据 |

## 3. 可靠性与资源限制

- 每个工具有独立超时、最大结果大小和并发上限。
- 并发获取等待上限为 50 ms，超限返回 `CONCURRENCY_LIMITED`。
- 同步领域线程不能被安全强杀；超时或协程取消后，只有底层线程结束才释放并发额度。
- 异常后同工具可恢复调用；超大结果单独返回 `RESULT_TOO_LARGE`。
- OpenTelemetry Span 建立失败不阻断统一契约校验；Span 内业务异常原样交给网关，不被误当作 Trace 建立失败。
- 输出执行 JSON Schema 校验和大小限制；分页游标带查询摘要，篡改返回 `INVALID_CURSOR`。

## 4. 安全解释边界

1. E2 的 SQL 工具只做静态解析和安全检查，没有数据库执行能力。
2. 数据库只读账号、资源队列、执行超时和真实执行幂等仍属于受控执行边界，不能由本阶段静态检查替代。
3. `compare_semantic_signature` 不证明 SQL 结果等价；即使签名一致，`equivalence_proven` 也为 `false`。
4. Neo4j 图谱统计、血缘和关系只代表已导入子集，不能解释为真实数据库完整外键或全量统计。
5. 自动化安全测试使用确定性领域夹具及真实 MCP 传输；本轮未重新运行真实 Neo4j／PostgreSQL 集成测试。
