# DataTalk 后续生产验收门禁清单

日期：2026-12-02  
范围：E3 尚未完成的生产门禁，以及 E4 评审新增的多实例、并发恢复和生产性能门禁。  
原则：**当前均为未完成门禁；E3 测试通过不等于下列生产验收通过。**

## 1. 总表

| 编号 | 门禁 | 当前状态与已有证据 | 建议实施阶段 | 必须提交的验收证据 |
|---|---|---|---|---|
| PG-01 | 企业 OIDC 实际接入 | E3 本地 RSA JWT／OIDC 测试提供器通过；未连接企业 IdP | E5.1 | 真实 IdP 配置脱敏摘要、Discovery／JWKS、轮换、过期／撤销／Audience／Scope／委派测试及日志 |
| PG-02 | 共享 Token 撤销与重放状态存储 | 当前是线程安全进程内 `RevocationStore`；不支持多副本共享 | E5.1，紧随 PG-01 | 共享存储 Schema／配置、跨进程一致性、原子绑定、过期清理、故障关闭和并发测试 |
| PG-03 | 真实目标业务 PostgreSQL 联调 | E3 报告实测 `configured_dialects=[]`、`postgresql_url_set=False`；真实 Neo4j 与本机 PostgreSQL 不代表目标业务库 | E5.0，生产流量前 | 目标库真实 Schema／来源／权限、MCP／A2A 全链路、只读与越权测试、结果对账；凭据不得入报告 |
| PG-04 | 多实例 Task Lease 与 Fencing Token | 当前有 PostgreSQL TaskStore、唯一操作映射和单进程接管；无多实例分布式执行租约验收 | E5.3 | Lease／Fencing 契约与 DDL、数据库时间、过期接管、stale writer 拒绝、单调性和故障测试 |
| PG-05 | A2A 多副本并发恢复 | E3 只证明独立进程 SIGKILL 后新进程恢复；未证明两个副本同时接管同一 Task | E5.3，依赖 PG-02／PG-04 | 至少两个真实服务副本、并发重复提交／接管／断连／崩溃测试，领域副作用仅一次，Artifact 一致 |
| PG-06 | 生产集群 P50／P95／P99 性能 | E3 仅本机串行轻量夹具、30 样本、内存 Checkpoint、同进程 HTTP Server | E5.4，前置安全与 HA 门禁通过后 | 真实拓扑、批准的负载模型、并发与样本量、延迟分布、吞吐、错误率、资源、长任务和回滚报告 |

**生产启用规则：六项全部有真实证据并经责任人验收后，才允许按租户／内部用户灰度；任何一项失败均不得用其他测试通过抵消。**

## 2. PG-01：企业 OIDC 实际接入

### 当前实现与缺口

`core/a2a_agents/security.py` 已实现 RS256／ES256 签名、Issuer、Audience、过期、必需 Claim、Scope、Task／Run 绑定、受限数据库／表／数据源声明和 `act.sub` 服务身份校验。`HTTPXJWKSProvider` 支持 HTTPS Discovery／JWKS。

E3 使用本地 RSA 测试提供器证明代码路径，不代表企业 IdP 已接入，也未证明真实密钥轮换、撤销SLA、网络策略和企业身份映射。

### 实施要求

1. 接入企业 IdP 的 Discovery 和 JWKS，固定预期 Issuer／Audience，禁止跟随不可信重定向。
2. 由已认证身份上下文生成受限委派；用户 `sub`、服务 `act.sub`、Tenant、Task、Run、Scope 和有效期全部可审计。
3. Agent Card 只用于发现，不作为授权凭证。
4. 配置 JWKS 缓存、超时、轮换和不可用策略；任何缓存不得延长已过期 Token 的有效期。
5. 明确 IdP 撤销与本地 JTI 撤销的关系；短期 Token 也不能替代共享重放防护。

### 验收证据

- 企业测试租户中真实签发的 Token 完成 LangGraph → A2A → MCP。
- 错误 Issuer、Audience、Scope、Tenant、Task、Run、算法、签名、`kid`、过期和缺失 Claim 全部拒绝。
- JWKS 增加新 key、旧 key 下线、未知 `kid`、Discovery／JWKS 超时与畸形响应行为明确。
- 用户身份与服务身份分别进入审计；令牌不出现在 Message、Task、Checkpoint、Artifact、工具参数和日志。
- 提交测试报告、脱敏配置、审计样例和真实 IdP 侧记录；不能只提交本地 RSA 单元测试。

## 3. PG-02：共享撤销与重放状态存储

### 当前实现与缺口

当前 `RevocationStore` 以进程内字典和锁保存撤销及 JTI→Task／Run 绑定。它能证明单进程策略，却无法阻止另一副本接受已撤销或跨 Task／Run 重放的 Token。

### 实施要求

1. 使用经批准的共享强一致存储；可为 PostgreSQL 或企业现有设施，但须论证一致性和可用性。
2. JTI 绑定必须使用原子唯一约束／等价 CAS；撤销与重放检查不能在并发下产生穿透窗口。
3. 同一 JTI＋同一 Task／Run 仅用于受控断连恢复；跨 Task、跨 Run 和请求摘要变化必须拒绝。
4. 撤销及绑定记录至少保留到 Token 最大有效期＋时钟宽限＋审计要求之后；清理任务有监控。
5. 共享存储故障时默认失败关闭，或采用经安全评审的明确降级；不得静默退回进程内存储。

### 验收证据

- 两个以上独立服务进程共享同一存储；副本 A 撤销后，副本 B 的后续调用被拒绝。
- 并发相同 JTI／不同 Task／Run 只有一个合法绑定，其余全部拒绝。
- 同 Task／Run 的合法恢复保留幂等行为，不重复领域副作用。
- 过期边界、清理后旧 Token、存储中断、重试和时钟偏移测试通过。
- 提供数据库约束／原子操作证据、并发日志和跨副本审计，不接受单进程测试代替。

## 4. PG-03：真实目标业务 PostgreSQL 联调

### 当前状态

E3 已验证真实 Neo4j 的 HTTP／Stdio MCP 双传输，以及本机真实 PostgreSQL TaskStore／恢复；但目标 Neon／业务 PostgreSQL 当时未配置，不能宣称目标库联调通过。本报告不复制任何连接串或凭据。

### 实施要求

1. 通过受控 secret 注入目标连接，禁止写入代码、命令记录、MCP 参数、LLM 上下文或报告。
2. 使用独立 Migration Role 与 Application Runtime Role；运行账号只读、非超级用户、非表所有者、无 `BYPASSRLS`。
3. 验证真实表、字段、约束、数据分布、目标方言能力和来源标记；Neo4j 子集不得替代真实库计数。
4. 生产候选链路使用持续 Streamable HTTP MCP；Stdio 可保留为开发对照，不以每次新进程的 Stdio 作为生产部署。
5. 所有目标库访问复用 MetadataService、LiveDB、Validator／Correctness／Preflight 和现有连接能力，不另造执行引擎。

### 验收证据

- `LangGraph → A2A → MCP → MetadataService／LiveDB → 目标 PostgreSQL` 真实链路响应与直接领域调用一致。
- 返回 `source=live_db`、真实采集时间、完整性、Schema／Snapshot 版本；查询时间与源端变更时间分开。
- 运行账号的系统 Catalog 证据显示非超级用户、无 `BYPASSRLS`，跨租户／越权读取和写操作均失败。
- 真实业务 SQL、JOIN、索引、执行计划、超时、行数／资源限制、冷缓存和并发复测结果。
- 目标库故障、连接中断、凭据失效和恢复测试；输出脱敏日志、查询结果摘要和测试报告。

## 5. PG-04：多实例 Task Lease 与 Fencing Token

### 当前实现与缺口

E3 的 `SQLOperationStore` 通过唯一键防止同一操作生成替代 Task，活跃 producer 的重复提交只返回快照，重启后相同请求可接管。但唯一 Task 映射不等于分布式执行租约，也不能阻止旧副本在租约失效后继续写结果。

### 实施要求

1. 为每个可执行 Task 定义 `lease_owner`、数据库计算的 `lease_expires_at`、单调递增 `fencing_token`、心跳和最大执行期限。
2. 认领、续租、完成、取消、Artifact 提交和状态推进都校验当前租约与 Fencing Token。
3. 所有受保护写入必须由数据库条件更新／约束拒绝 stale writer；不能只靠进程内 producer 标记。
4. 使用数据库时间或经评审的时钟方案，明确时钟偏移、长 GC、线程阻塞和租约过期行为。
5. Lease 只协调执行，不替代原操作幂等键、请求摘要、Task／Run 绑定和外部结果核对。

### 验收证据

- 副本 A 认领后，副本 B 不能执行同一 Task；A 心跳正常时 B 不抢占。
- A 停止心跳并过期后 B 接管，Fencing Token 增大；A 恢复后所有旧写均被拒绝。
- 在完成、取消、Artifact 写入和状态更新的竞争窗口注入阻塞／SIGKILL，最终状态唯一且可解释。
- 数据库中无重复副作用记录；Task、Artifact、操作映射和 Checkpoint 关联可对账。
- 提交真实多进程日志、数据库前后状态、stale write 拒绝证据和自动化测试。

## 6. PG-05：A2A 多副本并发恢复

### 当前实现与缺口

E3 已验证一个独立 A2A Python 进程被 SIGKILL 后，新进程恢复原 Task 和 Artifact。该测试是必要基础，但没有覆盖负载均衡后的多副本竞争、网络分区和同时恢复。

### 实施要求

- 至少两个独立服务副本连接同一 PostgreSQL TaskStore 和共享撤销／重放存储。
- 重复请求保持稳定操作键、Task／Run、请求摘要；Registry 仍只发现，不转发业务请求。
- 恢复前先核对真实 Task、操作记录和 Artifact；未知状态不盲目重新执行。
- SSE 断连恢复、取消、超时和服务重启都遵循相同 Task 契约。

### 必测场景与证据

1. 客户端同时向 A／B 提交完全相同请求：只创建同一 Task，领域操作仅一次。
2. A 执行中崩溃，客户端和 B 同时恢复：只有一个有效执行租约。
3. A 完成外部／领域副作用后、Artifact 提交前崩溃：B 通过记录与结果核对恢复，不重复副作用。
4. A 的旧连接在 B 接管后恢复：旧状态、旧 Artifact 和旧 SSE 不得覆盖新结果。
5. 客户端 SSE 中断后重连：得到同一 Task 状态和相同 SHA-256 Artifact。
6. 取消与完成竞争、令牌撤销与恢复竞争：结果符合策略且失败关闭。

证据包括两个副本的独立进程／容器日志、客户端记录、PostgreSQL 行状态、Artifact 摘要、唯一副作用计数和自动化测试报告。

## 7. PG-06：生产集群性能与容量

### 当前基线不能外推

E3 持续 HTTP 轻量夹具每路径 30 样本，A2A＋MCP P50 23.203 ms、P95 25.559 ms、P99 44.232 ms。它不包含 LLM、真实 Neo4j／PostgreSQL 网络或 PostgreSQL Checkpoint，也不是独立容器、多副本或并发测试。30 样本下 P99 是组内最大值，不代表生产长尾。

### 实施要求

1. 先由业务批准负载模型与 SLO：请求配比、并发、持续时长、峰值、数据规模、P50／P95／P99、错误率、吞吐和恢复目标。
2. 使用真实生产等价拓扑：独立 LangGraph／A2A／MCP 副本、PostgreSQL Checkpointer／TaskStore、企业 IdP、真实 Neo4j 与目标库、TLS 和网络策略。
3. 区分 Direct、LangGraph 本地、A2A＋MCP；分别测冷／暖启动、MCP initialize／会话复用、长任务、取消和恢复。
4. 记录每路径样本量、原始分布、错误率、吞吐、CPU、内存、线程／协程、连接池、DB 锁和 Neo4j 延迟。
5. 如果未来引入异步 Worker／Kafka，再增加 backlog、最老事件年龄、Lag、DLQ、重放和投影新鲜度。
6. 性能测试不能关闭授权、摘要校验、Checkpoint 或资源限制来美化结果。

### 验收证据

- 可重复脚本、脱敏环境拓扑、配置和依赖锁、原始结果、统计方法与监控导出。
- 在批准的代表性负载下达到 SLO；超标时有瓶颈分析和复测，不只提供平均值。
- 单副本故障、副本滚动重启、数据库／Neo4j 短暂不可用时的长尾和恢复报告。
- 与 Legacy／本地路径的业务结果一致，明确性能回退阈值及自动／人工回滚条件。

## 8. 门禁依赖与放行顺序

```text
PG-03 真实目标库（E5.0）
  ┐
PG-01 企业 OIDC → PG-02 共享撤销／重放
  ├──────────────────────────────┐
  ▼                              ▼
受控执行与生产安全配置       PG-04 Lease／Fencing
                                 ▼
                            PG-05 多副本并发恢复
                                 ▼
PG-01～PG-05 全部通过 ─────→ PG-06 生产性能／灰度验收
                                 ▼
                         按租户／内部用户灰度
```

任何生产流量切换都需保留 Legacy／本地回退路径、真实流量核对和停止条件。门禁未完成前，E3 默认 Legacy 和 A2A 关闭状态不得被解释为生产就绪。
