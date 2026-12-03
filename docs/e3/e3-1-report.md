# E3.1 A2A 基础设施阶段报告

## 实际交付

- A2A SDK 1.4.0，A2A Protocol 1.0，正式 JSON-RPC、SSE、Agent Card、Message、DataPart、Task 和 Artifact 接口。
- `core/a2a_agents/`：协议绑定、OIDC/JWT 验证、RemoteAgentRegistry、Server、同步／异步 Client。
- Agent Card 声明 `metadata.schema` 与 `metadata.graph` 两个 Skills；Card 可公开读取，但 RPC 必须认证，Card 不作为授权凭证。
- Registry 仅发现和校验 Card，不含业务请求转发方法。
- 新任务 ID 由服务端生成；客户端稳定 ID 是独立幂等键。任务查询／取消使用绑定真实远程 Task ID 的新委派令牌。
- AgentResponse Artifact 使用 `datatalk.agent-response.v1` 和 SHA-256，客户端核对任务、Schema 与摘要。

## 依赖验证

生产 `requirements.txt` 未修改。候选增量和完整锁见 `e3-candidate-requirements.txt`、`e3-candidate-installed-lock.txt`。

A2A 1.4.0 与旧 Streamlit／MySQL 驱动的 protobuf 约束冲突，最终采用 Streamlit 1.42.0、MySQL Connector 9.7.0、protobuf 5.29.5 等最小兼容组合。`pip check` 通过；全量回归 `1439 passed, 33 skipped`。首次 Streamlit 1.67.0 组合的 7 个界面测试失败未隐藏，降到 1.42.0 后相关 71 项通过，再完成上述全量回归。

## 阶段测试

`tests/e3/test_e3_1_protocol.py`：`4 passed`。

覆盖真实 HTTP Server／Client、Card Discovery、SSE 进度、DataPart 请求、Artifact 哈希、本地直接 Agent 结果对照、无令牌／错误 Audience 拒绝、Artifact 篡改拒绝、Registry 控制面边界和非 HTTPS 远程地址拒绝。

## 边界

本地 RSA OIDC 测试提供器只证明协议实现，不代表企业 IdP 已接入。当前默认任务存储为内存实现；PostgreSQL TaskStore、真实进程故障、断连恢复和真实 Neo4j／目标元数据源在 E3.2～E3.4 验证，不在本阶段提前宣称完成。
