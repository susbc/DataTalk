# DataTalk E5 投影 Revision 与企业 IdP 撤销修订说明

2026-12-02 · E5 正式冻结，等待验收。

[完整 E5 规划](e5-implementation-plan.md) · [上一轮正式冻结说明](e5-plan-final-freeze-2026-12-02.md)

## P0 · 同 generation 重建

- 每次投影尝试分配独立的 `projection_revision`。同 generation、同快照显式重建在独立 Neo4j 版本空间内写入和验证。Marker 维护快照世代、投影 revision 和执行者的 `fencing_token`，各自用于内容排序、版本隔离和写入资格校验。
- PostgreSQL Active 原子保存 `data_source_id、capture_generation、projection_revision、snapshot_id、content_hash`。CAS 核对旧 Active 完整绑定、候选回执及当前 Lease／Fencing。四条业务读取链通过同一 Visibility Gate 按完整绑定选取投影。读屏障继续用于读准入和异常恢复，写入始终使用独立 revision。
- Active 切换后，旧 revision 保留至安全观察期结束，并确认无在途读取或回滚依赖后按版本清理。
- E5.3／E4.1-HA 新增真实故障验收。以 generation 102 的 revision 1 为 Active，在同快照 revision 2 提交 Neo4j 后、Active CAS 前强制终止进程，验证只可读 revision 1。验证通过并完成 CAS 后才可读 revision 2。验收还覆盖候选失败、旧 token 拒绝和两个同代重建者竞争。

## P1 · 企业 IdP 同步与在途执行

- 经验证的通知、Introspection 或受控同步将 IdP 撤销写入共享安全状态。记录来源、事件身份和版本、可核验的外部生效时间、接收时间及本地提交证据。按来源事件去重，乱序时核对游标。DataTalk 本地撤销与签发保留 PostgreSQL 事务顺序，外部 IdP 撤销通过同步衔接。
- 最大同步延迟按企业 IdP SLA 由安全责任人批准。同步超时、通知缺失或权威状态不可用时，敏感授权失败关闭。高敏感操作可按批准策略要求实时 Introspection。 [RFC 7662 Token Introspection](https://www.rfc-editor.org/rfc/rfc7662.html)
- 以派发前最后一次主库授权读快照划定准入边界。本地撤销提交后，新授权和已签发后代的再授权立即拒绝。已进入派发或执行的请求受原最大 deadline 约束，支持取消时传播取消并核对数据库实际停止。
- E5.1／PG-02 新增重复、乱序、延迟、双实例处理、同步中断、后代失效、撤销前在途和撤销后新授权拒绝的验收。数据库实际停止在 E5.2／EX-01 验证。

## 核对与冻结

已同步主规划中的 Active Schema、Marker、Visibility Gate、Token Binding、Revocation Schema、架构图和验收矩阵。本轮仅修改规划及其中的 Schema 设计，保留 E5.0～E5.4 实施顺序。真实故障和运行测试列入后续阶段验收。

**E5 规划正式冻结，等待验收。E5.0 尚未启动。**
