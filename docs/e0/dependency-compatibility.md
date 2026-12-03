# E0 依赖兼容矩阵与升级建议

## 1. 主环境实际状态

主环境为 Python 3.12.10，声明依赖与已安装包存在漂移。`pip check` 实际失败，主要包括：

- `langgraph-checkpoint 4.0.1` 要求 `langchain-core>=0.2.38`，实际为 0.1.53。
- `langgraph-prebuilt 1.0.8` 要求 `langchain-core>=1.0.0`，实际为 0.1.53。
- `langchain-classic 1.0.3` 和 `langchain-text-splitters 1.1.1` 与实际 core 0.1.53 冲突。
- LangChain／Community 0.1／0.0 系列与 LangSmith 0.1.147 的声明范围冲突。

不仅元数据冲突：`langgraph.graph` 实际导入因缺少 `RemoveMessage` 失败，`langgraph.checkpoint.postgres`、MCP、A2A、psycopg 和 psycopg-pool 也不可用。完整证据见 `docs/e0/main-dependency-validation.json`、`logs/e0/main-pip-check.log` 和 `logs/e0/main-pip-freeze.txt`。

因此，现有 1391 项项目测试通过不等于企业级新依赖可用。主环境没有被 E0 修改。

## 2. 最终候选矩阵

| 组件 | 候选版本 | 实测结论 |
|---|---:|---|
| Python | 3.12.10 | 通过 |
| LangGraph | 0.6.11 | 导入、回归及 Checkpointer 版本检查通过 |
| LangGraph Checkpoint | 2.1.2 | 通过 |
| LangGraph Checkpoint Postgres | 2.0.25 | setup、真实 Schema／迁移核对通过 |
| LangGraph SDK | 0.2.15 | 通过 |
| LangGraph Prebuilt | 0.6.5（传递依赖） | 通过 |
| LangChain | 0.3.27 | 通过 |
| LangChain Core | 0.3.83 | 通过 |
| LangChain Community | 0.3.31 | 通过 |
| LangChain OpenAI | 0.3.35 | 通过 |
| LangChain Text Splitters | 0.3.11 | 通过 |
| LangSmith | 0.3.45 | 通过；避免无关的最新传递升级 |
| Pydantic | 2.12.5 | 通过 |
| MCP | 1.26.0 | 导入通过，未实现 MCP 服务 |
| A2A SDK | 0.2.16 | 导入通过，未实现 A2A 服务 |
| protobuf | 4.21.12 | 与现有 Streamlit 1.29.0、MySQL Connector 8.2.0 兼容 |
| psycopg | 3.3.9 | 导入及实库 Schema 验证通过 |
| psycopg-pool | 3.3.3 | 通过 |

直接候选版本见 `docs/e0/e0-candidate-requirements.txt`；实际环境完整 152 项锁定清单见 `docs/e0/e0-candidate-lock.txt`。

## 3. 验证方法与结果

采用**当前 `.venv` 的一次性隔离副本**验证真实升级路径，副本位于 `.tmp/e0-compat-clone`。只在副本中移除主环境遗留的 `langchain-classic` 并安装候选，没有修改主环境。该方法验证“从当前实际环境升级”，不是干净容器中的首次安装证明。

实际门禁结果：

1. 12 个关键模块全部导入成功，包括 `langgraph.graph`、Postgres Checkpointer、LangChain、MCP、A2A 和 psycopg。
2. `pip check` 返回 `No broken requirements found.`。
3. 最终候选全量回归：**1391 passed，9 skipped in 14.45s**。
4. `PostgresSaver.setup()` 实际创建 4 张框架表，迁移 0–9 全部执行；字段、主键和索引已读取，临时 Schema 已删除。
5. 使用 `-W always` 重新导入 Checkpointer，没有出现版本不兼容警告。

证据：`docs/e0/candidate-dependency-validation.json`、`docs/e0/checkpoint-postgres-schema-inventory.json`、`logs/e0/compat-install-v3.log`、`logs/e0/compat-pytest.log`、`logs/e0/checkpoint-version-warning-final.log`。

## 4. 评估中排除的组合

- **LangGraph 0.2.76 + Checkpoint Postgres 2.0.25**：虽然一次项目回归通过，但包源码对 LangGraph 0.x minor<5 明确发出不兼容警告，故排除，不能只看 pytest 绿灯。
- **A2A SDK 0.3.26**：引入 protobuf 7.36.2，与现有 Streamlit `<5` 和 MySQL Connector `<=4.21.12` 冲突，故改用 A2A SDK 0.2.16 + protobuf 4.21.12。
- 初次全新环境安装因大文件网络下载过慢而取消；这不是依赖不兼容结论，也未被计为验证通过。后续保留了实际升级副本的完整结果。

## 5. 范围、上线门禁与回滚

- 本候选只作为 E1 的工程起点，不代表 LangGraph、MCP、A2A 业务功能已经实现。
- E1 提交生产升级前，应从完整 lock 在全新 CI／容器环境重建并重复导入、全量回归、目标数据库和 Streamlit 启动验证；还需做安全漏洞与许可证审查。
- 不在 E0 修改 `requirements.txt`，避免未经灰度污染现有可运行环境。
- 回滚时删除隔离副本即可；主环境仍保持原状。真实升级回滚必须保留原完整 lock 和数据库备份，并按 E1 的 Legacy Orchestrator 开关回退。
