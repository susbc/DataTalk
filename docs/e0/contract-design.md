# E0 核心契约设计与验证

## 1. 范围

E0 只定义版本化契约、示例和兼容性验证，没有替换现有进程内通信，也没有实现 LangGraph、MCP 或 A2A 服务。Schema 使用 JSON Schema Draft 2020-12，当前版本为 `1.0.0`。

## 2. 契约清单

| 契约 | 文件 | 关键约束 |
|---|---|---|
| Common | `contracts/agent/v1/common.schema.json` | ID、时间戳、已验证身份、Artifact／ArtifactRef、公开错误详情；身份不允许携带访问令牌 |
| ErrorCode | `contracts/agent/v1/error-code.schema.json` | 保留现有 SQL 公开错误码，并增加契约、租户、幂等、审批、恢复等稳定错误码 |
| TaskEnvelope | `contracts/agent/v1/task-envelope.schema.json` | request、conversation、thread、run、trace、deadline 和可选 task／幂等关联 |
| AgentRequest | `contracts/agent/v1/agent-request.schema.json` | 任务信封、用户问题、意图、参数、上下文引用和上游 Artifact |
| AgentResponse | `contracts/agent/v1/agent-response.schema.json` | 统一状态、内容、结构化数据、Artifact、建议、上下文更新和错误 |
| EventEnvelope | `contracts/events/v1/event-envelope.schema.json` | E4 可选事件信封；事件 ID、聚合版本、Trace 和 payload SHA-256，不代表 E1 要建设 Kafka |

## 3. 身份与跨字段不变量

- `identity.tenant_id`、`user_id` 和认证方式只能由服务端从已验证身份上下文构造；客户端提交的同名字段没有授权效力。
- Schema 明确使用 `additionalProperties: false` 拒绝信封中的 `access_token` 等额外字段。令牌属于传输安全上下文，不进入持久化业务契约。
- `thread_id` 由服务端生成或验证；每次读取、写入、恢复前都要核对 `workflow_thread` 的租户归属。
- `AgentRequest.conversation_id == AgentRequest.task.conversation_id` 是应用层不变量。JSON Schema 校验之外，E0 验证器显式检查了不一致样例。
- 所有时间使用带时区的 RFC 3339 时间；`deadline_at` 必须早于当前调用的剩余预算，协议层不允许多级 Agent 无限延长 deadline。

## 4. 与现有响应模型的兼容策略

现有 `core.agents.response.AgentResponse` 保持不变。V1 新增 `schema_version`、`request_id`、`run_id`、`trace_id` 和 `error` 等字段，并允许未来在适配层表达 `canceled/rejected/unknown`；现有 `running/completed/waiting_for_input/failed` 继续可用。

现有 Artifact 的 `type + data` 保持兼容，同时新增可选 `ref`。大结果应存到受控对象存储，通过 `ArtifactRef` 传递 URI、SHA-256、大小和 Schema 版本；不在事件或 Checkpoint 中复制大结果正文。

E0 已验证：

1. 原 `AgentResponse.to_dict()`／`from_dict()` 往返一致。
2. 原响应增加 V1 关联字段后通过 V1 Schema。
3. 现有 `PUBLIC_SQL_RESULT_ERROR_CODES` 全部保留。
4. completed 响应带错误、非法事件哈希和身份令牌注入等负例被拒绝。

## 5. 实际验证

```bash
.venv/bin/python scripts/e0/validate_contracts.py
```

结果：6 个 Schema、17 项检查，17 项通过、0 项失败。详见 `docs/e0/contract-validation-results.json` 和 `logs/e0/contract-validation.log`。

## 6. 后续门禁

E1 只能在适配层消费这些契约，不应修改现有领域 Agent 的内部算法。E2／E3 分别增加 MCP 工具描述和 A2A Data Part 的协议绑定测试；绑定后仍需保留本 E0 的向后兼容用例。EventEnvelope 在 E4 未启动前不得成为同步主链路的运行时依赖。
