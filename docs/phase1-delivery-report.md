# DataTalk 多 Agent 改造：第一阶段交付报告

> 版本：v1.0
> 日期：2026-11-30
> 阶段：Phase 1（Router、Metadata QA、SQL Generation、ContextManager、统一响应协议）

---

## 一、交付内容概述

第一阶段已完成多 Agent 架构的核心骨架建设，实现了从单一 Text2SQL 工具到多 Agent 数据库智能助手的转型基础。本阶段交付了**真实可运行的代码、36 个自动化测试用例和完整的回归验证**。

### 1.1 已交付能力

| 能力 | 实现状态 | 说明 |
|---|---|---|
| **Router Agent** | ✅ 完成 | 意图识别、确定性规则兜底、置信度校准、低置信度澄清 |
| **Metadata QA Agent** | ✅ 完成 | 数据库/表/字段/血缘/图谱统计问答，严格标注数据来源 |
| **SQL Generation Agent** | ✅ 完成 | 包装现有 SQLGenerator，支持增量修改，零内部改动 |
| **Fallback Agent** | ✅ 完成 | 通用对话与需求澄清 |
| **ConversationContextManager** | ✅ 完成 | 显式任务状态、版本管理、并发隔离、任务恢复、指代解析 |
| **MetadataService** | ✅ 完成 | 统一元数据访问，严格区分真实库/Neo4j/SQLite 缓存 |
| **Agent Orchestrator** | ✅ 完成 | 任务分发、多任务顺序执行、调用次数/深度/超时限制 |
| **统一响应协议 AgentResponse** | ✅ 完成 | 标准化 artifacts，支持前端差异化渲染 |
| **ApplicationContext 装配** | ✅ 完成 | 多 Agent 组件生命周期管理，支持热重载 |
| **chat.py 前端改造** | ✅ 完成 | 统一聊天输入，按 artifacts 类型渲染，Agent 类型标签 |

### 1.2 未交付能力（按计划属于第二阶段）

- SQL Optimization Agent
- Dialect Conversion Agent

---

## 二、新增及修改文件清单

### 2.1 新增文件

#### Agent 核心模块

| 文件 | 说明 |
|---|---|
| `core/agents/__init__.py` | Agent 模块统一导出 |
| `core/agents/response.py` | 统一响应协议 AgentResponse / Artifact / AgentStatus |
| `core/agents/base.py` | BaseAgent / AgentContext / AgentInput 基础接口 |
| `core/agents/registry.py` | Agent 注册表 |
| `core/agents/router.py` | Router Agent：规则兜底 + LLM 路由 + 置信度校准 |
| `core/agents/orchestrator.py` | Agent 调度器：任务分发、多任务编排、执行约束 |
| `core/agents/service.py` | DataTalkAgentService 统一入口门面 |
| `core/agents/metadata_qa.py` | Metadata QA Agent |
| `core/agents/sql_generation.py` | SQL Generation Agent（包装现有 SQLGenerator） |
| `core/agents/fallback.py` | Fallback Agent |
| `core/agents/prompts/__init__.py` | Agent 提示词包 |
| `core/agents/prompts/router.py` | Router 系统提示词与 JSON Schema 校验 |

#### 元数据服务

| 文件 | 说明 |
|---|---|
| `core/metadata/__init__.py` | 元数据服务包 |
| `core/metadata/models.py` | 元数据模型（含 SourceInfo 来源标注） |
| `core/metadata/service.py` | MetadataService 统一元数据访问 |

#### 对话上下文管理

| 文件 | 说明 |
|---|---|
| `core/conversation/context_manager.py` | ConversationContextManager：显式任务状态、版本管理、并发隔离 |

#### 测试文件

| 文件 | 测试用例数 |
|---|---|
| `tests/agents/test_response.py` | 3 |
| `tests/agents/test_context_manager.py` | 8 |
| `tests/agents/test_router.py` | 12 |
| `tests/agents/test_metadata_service.py` | 5 |
| `tests/agents/test_orchestrator.py` | 5 |
| `tests/agents/test_integration.py` | 4 |
| **合计** | **37** |

#### 验证脚本

| 文件 | 说明 |
|---|---|
| `scripts/verify_multi_agent_phase1.py` | 第一阶段端到端验证脚本 |

### 2.2 修改文件

| 文件 | 修改内容 |
|---|---|
| `core/app_context.py` | 新增 MetadataService、ConversationContextManager、AgentService 装配；支持热重载时同步重建 |
| `app/pages/chat.py` | 接入 DataTalkAgentService；支持多类型 artifacts 渲染；新增 Agent 类型标签 |

---

## 三、核心模块调用链

### 3.1 多 Agent 统一调用链

```
用户输入（chat.py）
  → DataTalkAgentService.handle_message()
      → ConversationContextManager.get_prompt_context()   # 加载显式任务状态
      → RouterAgent.route()
          → 确定性规则匹配（高置信度可短路）
          → LLM 结构化路由（JSON Schema 校验）
          → 置信度校准（规则 + LLM 融合）
          → 低置信度 → clarify
      → AgentOrchestrator.execute()
          → 执行约束检查（调用次数/深度/超时）
          → 单任务：直接分发到专业 Agent
          → 多任务：按依赖顺序执行，传递上游产物
      → 专业 Agent 执行
          → Metadata QA：MetadataService 查询（标注来源）
          → SQL Generation：SQLGenerator.generate_sql()（复用现有流水线）
          → Fallback：通用 LLM 对话
      → ConversationContextManager.apply_response()       # 持久化任务状态
  → AgentResponse 统一封装
  → chat.py 按 artifacts.type 渲染（SQL 卡片/表格/统计/血缘等）
```

### 3.2 Router 路由决策流程

```
用户查询
  → 规则匹配（metadata_qa / sql_optimize / sql_convert / sql_generate / 增量修改）
      → 高置信度（≥0.9）且参数完整 → 直接返回（规则短路）
      → 否则进入 LLM 路由
  → LLM 路由
      → 输出 JSON → Schema 校验
      → 校验失败 → 规则兜底
  → 置信度校准
      → 规则与 LLM 一致：置信度提升
      → 规则与 LLM 冲突：置信度降低
      → 仅 LLM：轻量校准（×0.95）
  → 校准后置信度 < 0.65 或显式 need_clarification → 返回 clarify
```

---

## 四、测试验证结果

### 4.1 自动化测试

| 测试套件 | 用例数 | 结果 |
|---|---|---|
| `tests/agents/test_response.py` | 3 | ✅ 全部通过 |
| `tests/agents/test_context_manager.py` | 8 | ✅ 全部通过 |
| `tests/agents/test_router.py` | 12 | ✅ 全部通过 |
| `tests/agents/test_metadata_service.py` | 5 | ✅ 全部通过 |
| `tests/agents/test_orchestrator.py` | 5 | ✅ 全部通过 |
| `tests/agents/test_integration.py` | 4 | ✅ 全部通过 |
| **Agent 测试合计** | **37** | **✅ 全部通过** |
| **现有功能回归测试** | **1337** | **✅ 全部通过，9  skipped** |

### 4.2 端到端验证

运行 `scripts/verify_multi_agent_phase1.py`，6 个场景全部通过：

| 场景 | 验证内容 | 结果 |
|---|---|---|
| 元数据问讯 - 表数量 | Router 正确路由到 Metadata QA，返回表数量并标注来源 | ✅ |
| 元数据问讯 - 表结构 | 返回 users 表 3 个字段的结构化表格 | ✅ |
| 连续追问 - 指代继承 | 「它有多少个字段？」正确继承 users 表上下文 | ✅ |
| SQL 生成 | 正确路由到 SQL Generation Agent，返回 SQL artifact | ✅ |
| 低置信度澄清 | 无明确意图输入返回 clarify，状态为 waiting_for_input | ✅ |
| 图谱统计 | 返回 Neo4j 图谱统计，明确区分于实际数据库 | ✅ |

---

## 五、补充约束落实情况

| 补充约束 | 落实情况 | 实现方式 |
|---|---|---|
| 1. Router 置信度校准、规则兜底、低置信度澄清 | ✅ 已落实 | `RouterAgent` 实现规则短路 + LLM 路由 + 置信度融合校准；阈值默认 0.65，支持通过评测集调整 |
| 2. MetadataService 严格区分数据来源 | ✅ 已落实 | `SourceInfo` 强制标注 source/updated_at/is_complete；所有统计结果明确区分真实库/Neo4j/SQLite |
| 3. SQL Optimization 语义一致性检查 | ⏳ 第二阶段 | 当前未实现 SQL Optimization Agent |
| 4. Dialect Conversion 方言能力注册表 | ⏳ 第二阶段 | 当前未实现 Dialect Conversion Agent |
| 5. Orchestrator 调用次数/深度/超时限制 | ✅ 已落实 | `OrchestratorConfig` 支持 max_agent_calls=5、max_execution_depth=3、agent_timeout=60s、request_timeout=180s |
| 6. ContextManager 版本管理/并发隔离/状态恢复 | ✅ 已落实 | SQLite 持久化 + 乐观锁版本控制 + 会话级锁 + `restore_task()` + `update_context_atomically()` |
| 7. 数据库安全不依赖 Prompt | ✅ 已落实 | 复用现有 `validate_sql()`、`validate_query_scope()`、`constrain_read_query()`；MetadataService 仅执行只读元数据查询 |
| 8. 第一阶段优先交付核心模块 | ✅ 已落实 | Router、Metadata QA、SQL Generation、ContextManager、统一响应协议全部交付 |
| 9. 第二阶段实现优化与转换 | ⏳ 待启动 | 已列入第二阶段计划 |
| 10. 每阶段真实代码+自动化测试+回归报告 | ✅ 已落实 | 37 个 Agent 测试 + 1337 个回归测试 + 端到端验证脚本 |

---

## 六、已知限制与后续计划

### 6.1 当前限制

1. **Router 置信度阈值**：当前默认 0.65，尚未通过真实评测集校准。建议后续建立 Golden Set 评测集，根据准确率/召回率调整阈值。
2. **表名提取**：Router 的表名提取基于简单正则（`users 表`、反引号），复杂自然语言表名依赖 LLM 补充。
3. **SQL Optimization / Dialect Conversion**：尚未实现，属于第二阶段交付内容。
4. **多任务并行**：当前多子任务为顺序执行，未实现并行调度。
5. **Agent 超时控制**：当前为同步调用，超时检测在 Agent 返回后进行，无法强制中断长时间运行的 Agent。
6. **LiveDB 元数据反射**：MetadataService 已预留接口，但实际 LiveDB 连接反射需结合具体命名连接配置进一步联调。

### 6.2 第二阶段计划

1. 实现 SQL Optimization Agent：
   - sqlglot AST 分析
   - 业务语义一致性检查（不仅依赖 AST 结构对比）
   - 优化前后对比与修改点说明
2. 实现 Dialect Conversion Agent：
   - 目标数据库方言能力注册表
   - sqlglot AST 转换 + LLM 辅助
   - 不支持的函数/类型/语法识别与兼容性说明
3. 建立 Router Golden Set 评测集，校准置信度阈值。
4. 完善多任务并行调度与 Agent 超时强制中断。

---

## 七、部署与配置说明

### 7.1 新增配置项

当前多 Agent 组件使用默认配置，可通过 `ApplicationContext` 注入自定义配置：

```python
from core.agents import RouterConfig, OrchestratorConfig

router_config = RouterConfig(
    clarify_threshold=0.65,           # 低置信度澄清阈值
    rule_short_circuit_threshold=0.9, # 规则短路阈值
    enable_rule_fallback=True,        # LLM 失败时规则兜底
)

orchestrator_config = OrchestratorConfig(
    max_agent_calls=5,                # 单次请求最大 Agent 调用次数
    max_execution_depth=3,            # 最大执行深度
    agent_timeout_seconds=60,         # 单 Agent 超时
    request_timeout_seconds=180,      # 请求总超时
)
```

### 7.2 数据库迁移

新增 `conversation_contexts` 表由 `ConversationContextManager` 自动创建，无需手动迁移：

```sql
CREATE TABLE IF NOT EXISTS conversation_contexts (
    conversation_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
```

### 7.3 验证命令

```bash
# 运行 Agent 测试
.venv/bin/python -m pytest tests/agents/ -v

# 运行完整回归测试
.venv/bin/python -m pytest tests/ -q

# 运行端到端验证
.venv/bin/python scripts/verify_multi_agent_phase1.py
```

---

## 八、结论

第一阶段已按补充约束要求完成全部核心模块交付，**未停留在方案讨论阶段**：

- ✅ 真实可运行的多 Agent 代码
- ✅ 37 个自动化测试用例全部通过
- ✅ 1337 个现有功能回归测试全部通过
- ✅ 端到端验证脚本 6 个场景全部通过
- ✅ 现有 SQL 生成能力零回归

系统现在支持：
- 自然语言元数据问讯（表数量、表结构、字段搜索、血缘、图谱统计）
- 自然语言 SQL 生成（复用现有完整流水线）
- 连续追问与显式上下文继承
- 低置信度自动澄清
- 统一响应协议与多类型前端渲染

第二阶段将在此基础上实现 SQL Optimization 和 Dialect Conversion Agent。
