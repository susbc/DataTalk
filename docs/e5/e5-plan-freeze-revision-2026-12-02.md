# DataTalk E5 规划最后五项补充与冻结说明

2026-12-02 · 最后五项最小范围修订完成。E5 规划已冻结，等待验收。

[完整修订版](e5-implementation-plan.md)

## 1. 修订边界

本轮修订主规划与本说明。沿用原七项评审决定和 E5.0 → E5.1 → E5.2 → E5.3 → E5.4 实施顺序。现有 SQL、Metadata、Neo4j、RAG 和执行能力继续复用，技术边界沿用主规划第 1 节。

## 2. P0：A2A 与 MCP Token Audience 隔离

**修改位置**：3.1 架构图、3.2 模块边界、E5.1、6.2 安全表、6.4 生命周期、7.1 依赖图、7.3 PG-01／PG-02、8 非代码输入。

**核心决策**：

- A2A 与 MCP 是独立资源服务器。A2A Token 的 `aud` 只指向 Metadata QA Agent，MCP Token 的 `aud` 只指向目标 MCP Server。
- Metadata QA Agent 不得将 A2A Token 原样透传给 MCP Server，必须通过受控 Token Exchange／委派链取得独立、短有效期的 MCP Token。
- 签发与审计链保留用户 `sub`、服务 `act.sub`、`tenant_id`、`task_id`、`run_id` 及原始授权上下文的受控引用和摘要。下游 Scope 与资源范围限于上游授权。
- 每次签发核对上游撤销、过期、Task／Run、Audience、Scope 和委派上下文。权威共享安全状态按上游 Token 身份串行判定撤销与签发。上游撤销、失效或状态不明时拒绝签发。
- Token 绑定仍不包含单次 MCP 请求摘要，同一 MCP Token 可在同一 Task／Run 内按权限调用多个 Tool。
- 安全 Schema 约束存储单一 `audience`，并通过 `(upstream_issuer, upstream_jti)` 引用上游绑定。撤销记录覆盖下游委派链有效期和审计窗口。

**新增验收**涵盖跨 Audience 双向拒绝及正确 Audience 调用、额外 Audience 拒绝、跨 Task／Run／租户重放拒绝、Scope 扩权和原样透传拒绝，以及跨副本撤销后停止新委派和并发判定。E5.0 先完成目标库联调，E5.1 用生产候选身份链路复验。

## 3. P1：数据库凭据轮换与连接池

**修改位置**：3.1 架构图、E5.0、E5.1 委派上下文、E5.2 执行契约／审批／连接清理、6.2 连接配置与审批 Schema、7.3 PG-03。

**核心决策**：

- 服务端配置明确区分 `connection_config_version`、`secret_version` 和 `permission_policy_version`。
- 各运行实例在借出连接时核对当前配置和 Secret 版本，并防止切换期间借出旧连接。任一变化后，旧 Engine 进入 drain 并停止借出连接，已排队等待的请求同样不得进入旧池。
- 新 Engine 按当前配置和 Secret 版本创建，经连接和权限预检后承接新请求。
- 旧请求按原 deadline 完成或被真实取消；旧连接归还时直接关闭，不再入池；drain 完成后 dispose 旧 Engine。
- 旧审批及绑定旧版本的不兼容执行上下文失效，轮换失败时不得重新启用旧凭据池承接新请求。
- `secret_version` 同步进入执行契约、审批绑定和适用的委派上下文摘要，但 Secret 内容和明文凭据不得进入这些记录。

**新增验收**分别触发配置版本变化和 Secret 轮换，覆盖并发借用、排队等待、旧连接归还即关闭和新凭据建池。drain 后无旧池连接继续服役。

## 4. P1：PostgreSQL View 和函数安全

**修改位置**：3.1 架构图、E5.2、7.3 EX-01。

**核心决策**：

- 按服务端有效范围和数据库运行角色核对 View 及其传递依赖的权限，覆盖嵌套 View 和间接调用。依赖或权限无法确认时拒绝访问。
- 对象解析、授权、Preflight 和执行统一使用固定受控 `search_path`。
- `SECURITY DEFINER` 函数默认拒绝；临时表创建／引用和系统 Catalog 访问默认拒绝；文件、网络及其他副作用函数不得通过 View 或函数包装绕过限制。
- 确有只读元数据需求时，只能使用独立评审的白名单接口，不开放任意 Catalog 查询。
- 所有规则通过现有 Validator／方言能力注册表实现，不新增 SQL 解析器。

**新增验收**覆盖嵌套 View 底层越权、无法解析的依赖、`SECURITY DEFINER`、不可信 `search_path`、临时表、系统 Catalog、文件、网络和副作用函数。批准的 View 与白名单接口须在有效权限范围内通过。

## 5. P1：Neo4j 写入者统一 Fencing

**修改位置**：3.1 架构图、3.2 Projection Coordination 边界、E5.3、6.2 Marker／迁移、7.3 E4.1-HA。

**核心决策**：

- 所有修改受管 Snapshot 子图的入口，包括节点／关系新增、修改、失效、删除、Tombstone 和 Marker，都必须经过 Projection Coordination。
- 继续复用 GraphBuilder 领域投影逻辑，但旧 GraphBuilder 直接入口、管理脚本和人工操作不得绕过 Fencing 修改受管对象。
- 生产受管对象的写入凭据仅供 Projection Coordination 使用，并结合入口白名单和审计控制访问。
- 不支持 Fencing 的写入口只能以独立权限操作非受管区域，否则在生产受管数据源上禁用。
- 对账发现绕过写入时告警并隔离，恢复与回滚期间的定向重建也通过 Projection Coordination。

**新增验收**使用实际运行角色测试 GraphBuilder 直接入口、管理脚本、人工操作及其他写路径。绕过写入须被拒绝并留下审计，经有效 Fencing 的写入应成功。非受管写入身份的权限限于获授权的非受管对象。

## 6. P1：执行状态和指标分类

**修改位置**见 3.1 架构图、E5.2 执行契约、E5.4 状态映射与指标、6.2 Schema，以及 7.3 EX-01／OPS-01。

**统一状态关系**：

- 互斥终态为 `success、business_error、security_denied、infrastructure_error、cancelled、unknown、rate_limited`。
- `pending_approval` 是非终态，使用 `datatalk_execution_pending_approval` Gauge 表示当前待审批逻辑请求数，不提前进入最终成功率分母。
- `datatalk_execution_outcomes_total` 的 `result` 固定为上述七类终态，每个逻辑请求最多记录一个终态。
- 最终成功率＝同一统计窗口内的 `success` 逻辑请求数／七类终态逻辑请求总数。重试和审批恢复沿用同一服务端逻辑请求 ID，多实例复用现有幂等与审计关联核对唯一终态。
- `cancelled` 表示已确认取消。因限流而结束的逻辑请求记 `rate_limited`。
- `unknown` 表示数据库侧结果无法确认，不进入自动重试；后续核对关联原逻辑请求的审计／对账记录，不新增终态计数。
- 批准后继续原逻辑请求，待执行结束时计入相应终态。驳回、取消或故障造成请求结束时按实际结果计数。现有 Task／Run 生命周期状态通过映射兼容。
- Schema 不匹配率和权限拒绝率的分母同步明确为同期七类终态逻辑执行请求总数。

**新增验收**分别覆盖七类终态和 `pending_approval`，核对待审批及批准后仍在运行的请求暂不纳入分母、多实例重试和重复上报只记录一个终态，以及 `unknown` 停止自动重试。所有比率须能复核分子与分母。

## 7. 全文一致性与冻结边界

- **Token**：架构图、委派模块、E5.1、安全表、撤销生命周期和 PG-01／PG-02 使用相同的 Audience 隔离及 Token Exchange 语义。
- **数据库 Schema**：连接配置和审批均记录配置、Secret、策略三个版本。Token 绑定保存单值 Audience 和上游委派关联，MCP 单次调用绑定在 E5.1 单独写入既有审计索引。
- **执行契约**：配置／Secret／策略版本、真实取消、旧连接关闭及 `unknown` 处理在 E5.0、E5.2、E5.4 间一致。
- **Neo4j**：Projection Coordination 是所有受管写入的统一边界，GraphBuilder 继续作为复用的领域实现，而不是平行绕过路径。
- **指标**：七类终态互斥，`pending_approval` 单独统计，成功率按逻辑请求计算，未新增未经批准的 SLO 或性能数值。
- **实施顺序**：E5.0～E5.4 及既有依赖保持不变；新增模块仍明确标注为规划中的逻辑模块，当前尚未创建。

本轮验证范围为 E5 规划文档、变更范围和验收用例覆盖。真实数据库、Neo4j、全量回归和性能测试列入对应实施阶段的验收计划。

**E5 规划自此冻结并停止，等待验收；不自动启动 E5.0。**
