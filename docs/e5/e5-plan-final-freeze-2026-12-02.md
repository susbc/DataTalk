# DataTalk E5 最终修订与正式冻结说明

2026-12-02 · 本轮两项 P0 与三项 P1 已写入规划。E5 正式冻结，等待验收。

[完整修订版](e5-implementation-plan.md) · [原七项修改说明](e5-plan-revision-2026-12-02.md) · [上一轮五项修改说明](e5-plan-freeze-revision-2026-12-02.md)

## P0-1 Token 父子委派撤销传播

- **规划决定**采用 PostgreSQL 主库逐次校验。每次 MCP Token 验证和工具授权均检查自身 JTI，并沿父绑定逐级检查直至可信根。撤销提交后，所有已签发后代在后续授权中立即失效。链路或存储无法确认时拒绝调用。
- **一致性**由绑定行锁与事务提交顺序保证。Token Exchange 按根到直接父的顺序锁定全链，检查后提交子绑定。撤销锁定同一绑定行。撤销先提交则拒绝签发，签发先提交则已签发后代在撤销提交后也须拒绝。原有独立 A2A／MCP JTI 和 Audience 隔离继续适用。
- **验收**覆盖未过期 MCP Token 在现有和新会话中失效、多级祖先撤销、两实例并发下的两种提交顺序，以及链路缺失与共享状态异常。对应 E5.1、6.2、6.4 和 PG-02。

## P0-2 Neo4j Projection Visibility Gate

- **规划决定**由 PostgreSQL Active Snapshot 选定业务可见 generation。MetadataService、MCP、A2A 和 SQL Agent 共用读边界。Neo4j 候选提交后仍须等 PostgreSQL Active CAS 提交，随后业务读取才能选择并核对新版本。
- **路径选择**优先评估版本化投影，隔离旧 generation、候选 generation 及各代回执。备选方案使用按 `data_source_id` 持久化的读屏障，在图读停用窗口内只可按契约返回明确标识的已验证旧快照，或返回不可用。旧版在新版本激活、安全观察期结束且无在途读取及回滚依赖后方可清理。
- **验收**在真实候选提交与 Active CAS 之间强制终止进程，验证 MetadataService／MCP 无候选数据泄露、CAS 后才可读新版、投影失败时旧版继续可读，以及旧投影者失败不污染可见版本。对应架构图、E5.3、6.2～6.4 和 E4.1-HA。

## P1-1 Neo4j Marker 排他锁

- **目标版本与实现**选定 Neo4j 5.26.34 LTS。每个数据源在同一个显式写事务内，先通过 Cypher `SET`／`REMOVE` 临时属性获取唯一 Marker 节点的排他写锁，再读取最新 `fencing_token`，持锁至事务结束。配置有限锁等待及独立事务时限。 [Neo4j 5.26.34 发布说明](https://neo4j.com/release-notes/database/neo4j-5-26-34/) · [Neo4j 5 并发访问与锁](https://neo4j.com/docs/operations-manual/5/database-internals/concurrent-data-access/)
- **验收**使用目标版本的独立会话和真实事务，证明锁后重读、写者串行、锁等待超时和回滚安全。对应 E5.3、6.2 和 E4.1-HA。

## P1-2 SQL 只读事务与函数副作用

- **规划决定**同时要求无写权限的运行角色、可验证的 `SET TRANSACTION READ ONLY` 和独立的版本化函数白名单。默认拒绝 `SECURITY DEFINER`，拒绝文件、网络、锁、序列推进、其他副作用及无法确认安全的函数。查询资源和执行时限独立管控。沿用现有 Validator、方言能力注册表与 Preflight。
- **验收**在真实 PostgreSQL 分别验证角色权限、事务只读、函数白名单和资源限制，覆盖由 View 或函数间接调用的负例。对应 E5.2 和 EX-01。

## P1-3 指标零分母

- **规划决定**每项比率同时输出 `numerator`、`denominator`、统计窗口和数据状态。完整窗口内零分母返回 `null`，显示 N/A 无样本。指标缺失显示 N/A 指标缺失。仅在数据完整、分母大于零且分子为零时报告真实 0%。
- **验收**在仪表盘与导出同时验证三种状态。沿用七类终态、逻辑请求去重、`pending_approval` 排除和 `unknown` 禁止自动重试。对应 E5.4、6.2 和 OPS-01。

## 冻结边界

本轮仅修订 E5 主规划和本说明，沿用原七项与上一轮五项评审决定以及 E5.0～E5.4 实施顺序。验证范围为规划文档的一致性和变更范围。新增真实事务、故障与运行测试作为后续阶段的验收要求。

**E5 规划正式冻结，等待验收。E5.0 尚未启动。**
