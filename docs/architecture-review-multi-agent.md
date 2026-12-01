# DataTalk 多 Agent 改造：架构评估与实施计划

> 版本：v1.0
> 日期：2026-11-30
> 依据：《DataTalk（数语）多 Agent 智能任务路由与连续对话能力改造》需求文档 + 当前仓库代码审查

---

## 一、现状评估

### 1.1 已有核心能力

| 能力域 | 现有实现 | 成熟度 | 备注 |
|---|---|---|---|
| SQL 生成主链路 | `core/sql/generator.py` + `core/chain/sql_chain.py` | 高 | 改写、检索、Few-Shot、Schema、血缘、语义治理、校验、修复、历史沉淀完整 |
| RAG 混合检索 | `core/retrieval/bm25_tfidf.py` | 高 | BM25 + FAISS，支持知识节点与 Few-Shot 索引 |
| Neo4j 图谱 | `core/knowledge/neo4j_client.py` | 高 | 连接池、原子写、导入导出、统计、清除 |
| 图谱构建 | `core/graph_builder/` | 高 | DDL/JSON/活体库抽取 → AI 增强 → 预编译 → 装载 |
| 血缘查询 | `core/lineage/queries.py` + `context.py` | 中高 | 表/字段血缘、上下游、JOIN 键、加工口径；已用于生成上下文 |
| 语义治理 | `core/semantic/` | 高 | YAML → 不可变快照 → 确定性校验 + 上下文注入 |
| SQL 校验 | `core/sql/validator.py` | 高 | SQLFluff 语法 + sqlglot 范围/安全校验 |
| 方言检测 | `core/sql/dialect_detector.py` | 中 | 基于关键词/表名模式/Neo4j 元数据，规则较简单 |
| 会话存储 | `core/conversation/store.py` | 高 | SQLite 持久化，支持消息流、长期记忆字段 |
| 短期/长期记忆 | `core/memory/` | 中高 | 短期最近 N 轮注入；长期 LLM 滚动摘要 + 事实抽取 |
| 前端对话工作台 | `app/pages/chat.py` | 中高 | 多轮对话、SQL 卡片、执行、反馈、重新生成 |
| 应用上下文 | `core/app_context.py` | 高 | 组件生命周期、事务式热重载、配置校验 |
| 活体库连接 | `core/live_db/` | 中高 | 命名连接、元数据反射、外部引擎执行 |

### 1.2 当前调用链（SQL 生成）

```
用户输入（chat.py）
  → build_memory_context()          # 短期 + 长期记忆
  → SQLGenerator.generate_sql()
      → _prepare_pipeline()
          → SQLDialectDetector      # 方言/数据库检测
          → QueryRewriteChain       # 可选改写
          → KnowledgeRetriever      # BM25 + FAISS 检索
          → Few-Shot 检索
          → Schema 获取（Neo4j 优先，SQLite 回退）
          → LineageContextBuilder   # 血缘局部子图注入
      → SQLGenerationChain.generate()
          → LLM CoT 生成
      → validate_sql()              # 语法/范围校验
      → CorrectnessPipeline         # 可选语义治理 + 修复
      → 历史保存 + Few-Shot 增强
  → 消息写入 ConversationStore
  → LongTermMemory.maybe_consolidate()
```

### 1.3 架构优点

1. **分层清晰**：UI / 应用层 / 领域层分离，`core/` 不反向依赖 UI。
2. **组件化装配**：`ApplicationContext` 统一管理生命周期，支持事务式热重载。
3. **安全治理成熟**：不可信数据标签隔离、Prompt 预算、SQL 范围校验、治理历史证明。
4. **可复用性强**：`SQLGenerator`、`KnowledgeRetriever`、`Neo4jClient`、`LineageQueryRepository` 均可直接注入新 Agent。
5. **持久化完整**：历史、会话、记忆、图谱均有落库方案。

### 1.4 主要限制

1. **单任务入口**：`chat.py` 只调用 `SQLGenerator.generate_sql()`，没有意图识别与任务分发。
2. **上下文是「消息级」而非「任务级」**：现有记忆是文本拼接，缺少显式的当前 SQL、当前表、当前任务类型等结构化状态。
3. **元数据访问分散**：Neo4j 查询、SQLite 元数据、活体库反射没有统一抽象，Metadata QA 难以直接复用。
4. **无 SQL 优化/方言转换模块**：需要新增，但可复用 sqlglot、SQLFluff、LLM、Neo4j。
5. **响应协议不统一**：前端只处理 SQL 生成结果，新增 Agent 需要统一消息结构与渲染分发。

---

## 二、差距分析

对照需求文档，差距如下：

| 需求 | 现状 | 差距 | 改造方式 |
|---|---|---|---|
| Router Agent 意图识别 | 无 | 全新 | 新增 `core/agents/router.py` |
| Agent Registry / Orchestrator | 无 | 全新 | 新增 `core/agents/registry.py`、`orchestrator.py` |
| Metadata QA Agent | 无独立 Agent | 查询能力分散在 Neo4j/SQLite/LiveDB | 新增 Agent + 统一 `MetadataService` |
| SQL Generation Agent | `SQLGenerator` 已完整 | 需包装为 Agent 并支持增量修改 | 包装适配，不重构内部 |
| SQL Optimization Agent | 无 | 全新 | 新增 `core/agents/sql_optimizer.py` |
| Dialect Conversion Agent | 无 | 全新 | 新增 `core/agents/dialect_converter.py` |
| Fallback Agent | 无 | 全新 | 新增通用对话与澄清逻辑 |
| ConversationContextManager | 只有消息记忆 | 缺少显式任务状态 | 新增 `core/conversation/context_manager.py` |
| 统一 AgentResponse | 无 | 全新 | 新增 `core/agents/response.py` |
| 前端多 Agent 渲染 | 仅 SQL 卡片 | 需按 artifacts 类型分发 | 改造 `app/pages/chat.py` |
| 连续追问与指代解析 | 依赖 LLM 文本记忆 | 需结构化上下文继承 | ContextManager + Router 协同 |
| 多任务拆解 | 无 | 全新 | Router 输出 `sub_tasks`，Orchestrator 顺序执行 |

---

## 三、目标架构设计

### 3.1 总体分层

```
┌─────────────────────────────────────────────────────────────┐
│ UI 层（Streamlit）                                           │
│  app/pages/chat.py：统一聊天输入 + 多类型消息渲染             │
├─────────────────────────────────────────────────────────────┤
│ 应用层                                                       │
│  ApplicationContext：装配 Router / Orchestrator / Agents    │
├─────────────────────────────────────────────────────────────┤
│ Agent 层（新增）                                             │
│  Router Agent → Agent Orchestrator → 专业 Agent             │
│  ├─ Metadata QA Agent                                       │
│  ├─ SQL Generation Agent（包装现有 SQLGenerator）           │
│  ├─ SQL Optimization Agent                                  │
│  ├─ Dialect Conversion Agent                                │
│  └─ Fallback Agent                                          │
├─────────────────────────────────────────────────────────────┤
│ 领域服务层（新增/复用）                                      │
│  ConversationContextManager（新增）                          │
│  MetadataService（新增）                                     │
│  SQLGenerator / KnowledgeRetriever / Neo4jClient（复用）     │
│  SemanticRegistry / CorrectnessPipeline（复用）              │
├─────────────────────────────────────────────────────────────┤
│ 基础设施层（复用）                                           │
│  SQLite / Neo4j / LiveDB / Embedding / LLM                  │
└─────────────────────────────────────────────────────────────┘
```

### 3.2 核心调用链（目标）

```
用户输入
  → ConversationContextManager.get_context(conversation_id)
  → Router Agent（LLM 结构化 JSON）
      → intent / agent / parameters / context_reference / sub_tasks
  → Agent Orchestrator
      → 单任务：直接分发到专业 Agent
      → 多任务：按依赖顺序执行，传递中间结果
  → 专业 Agent 执行
      → Metadata QA：MetadataService 查询
      → SQL Generation：SQLGenerator.generate_sql()
      → SQL Optimization：sqlglot AST + LLM + 校验
      → Dialect Conversion：sqlglot transpile + LLM + 校验
      → Fallback：通用 LLM 对话 / 澄清
  → ConversationContextManager.update_context()
  → AgentResponse 统一封装
  → 前端按 artifacts 类型渲染
```

### 3.3 新增模块清单

| 模块 | 路径建议 | 职责 |
|---|---|---|
| Router Agent | `core/agents/router.py` | 意图识别、参数提取、上下文引用、结构化 JSON 输出 |
| Agent Registry | `core/agents/registry.py` | Agent 注册、查找、生命周期管理 |
| Agent Orchestrator | `core/agents/orchestrator.py` | 任务分发、多任务编排、超时/错误处理 |
| Base Agent | `core/agents/base.py` | 统一 Agent 接口、输入输出契约 |
| Metadata QA Agent | `core/agents/metadata_qa.py` | 自然语言元数据问答 |
| SQL Generation Agent | `core/agents/sql_generation.py` | 包装 `SQLGenerator`，支持增量修改 |
| SQL Optimization Agent | `core/agents/sql_optimizer.py` | SQL 性能分析与优化 |
| Dialect Conversion Agent | `core/agents/dialect_converter.py` | SQL 方言转换 |
| Fallback Agent | `core/agents/fallback.py` | 通用对话、澄清、任务切换引导 |
| MetadataService | `core/metadata/service.py` | 统一元数据访问（DB / Neo4j / SQLite 缓存） |
| ContextManager | `core/conversation/context_manager.py` | 显式任务状态、指代解析、上下文继承 |
| AgentResponse | `core/agents/response.py` | 统一响应协议与 artifacts 定义 |
| Router Prompt | `core/agents/prompts/router.py` | Router 系统提示词与 JSON Schema 校验 |

### 3.4 关键数据结构设计

#### ConversationContext（显式任务状态）

```python
@dataclass
class ConversationContext:
    conversation_id: str
    database_connection_id: Optional[str] = None
    database_name: Optional[str] = None
    dialect: Optional[str] = None
    current_intent: Optional[str] = None
    current_agent: Optional[str] = None
    current_requirement: Optional[str] = None
    current_sql: Optional[str] = None
    current_tables: List[str] = field(default_factory=list)
    current_columns: List[str] = field(default_factory=list)
    last_execution_result: Optional[Dict] = None
    last_metadata_object: Optional[Dict] = None  # 最近查询的表/字段等
    pending_parameters: Dict[str, Any] = field(default_factory=dict)
    recent_message_ids: List[int] = field(default_factory=list)
```

存储方式：优先持久化到 SQLite（新增 `conversation_contexts` 表或扩展 `conversations` 表），避免仅放在内存导致重启丢失。

#### AgentResponse

```python
{
  "conversation_id": "xxx",
  "message_id": "xxx",
  "intent": "metadata_qa",
  "agent": "metadata_qa_agent",
  "status": "completed",  # running / completed / waiting_for_input / failed
  "content": "面向用户的自然语言回答",
  "data": {},
  "artifacts": [
    {"type": "table_schema", "data": {...}},
    {"type": "sql", "data": {"sql": "...", "dialect": "hive"}}
  ],
  "suggestions": ["下一步可执行..."],
  "context_update": {},
  "error": None
}
```

### 3.5 MetadataService 设计

统一封装三类来源，并标记 `source` / `updated_at` / `is_complete`：

```python
class MetadataService:
    def list_databases(self) -> List[DatabaseInfo]
    def list_tables(self, database_id: str) -> List[TableInfo]
    def count_tables(self, database_id: str) -> int
    def get_table_schema(self, database_id: str, table_name: str) -> TableSchema
    def search_tables(self, keyword: str, database_id: str) -> List[TableInfo]
    def search_columns(self, keyword: str, database_id: str) -> List[ColumnInfo]
    def get_table_relations(self, table_id: str) -> List[RelationInfo]
    def get_table_lineage(self, table_id: str, direction: str, depth: int) -> LineageInfo
    def get_column_lineage(self, column_id: str) -> ColumnLineageInfo
    def get_graph_statistics(self) -> GraphStats
```

查询优先级：
1. 活体数据库（如已配置且支持元数据反射）
2. Neo4j 知识图谱
3. SQLite 元数据缓存
4. RAG 检索结果（作为补充，不用于精确计数）

**关键原则**：必须区分「实际数据库元数据」与「图谱已导入元数据」，返回结果中明确标注来源与完整性。

---

## 四、分阶段实施计划

> 原则：每个 Phase 交付可运行、可测试的增量；优先 MVP，再完善高级能力。

### Phase 1：架构准备与代码审查（1–2 天）

**任务**：
- 完成本架构评估与实施计划评审。
- 确认新增模块目录结构与命名规范。
- 梳理 `SQLGenerator` 公开接口，确定 Agent 包装边界。
- 设计 `ConversationContext` SQLite 表结构。

**交付物**：
- 架构文档（本文档）确认版。
- 模块接口草案（`base.py`、`response.py`、`context_manager.py` 接口定义）。
- 数据库 migration 脚本草案。

### Phase 2：Router Agent 与调度框架（3–5 天）

**任务**：
- 实现 `BaseAgent`、`AgentResponse`、`AgentRegistry`。
- 实现 Router Agent：系统提示词、LLM 调用、JSON 解析与 Schema 校验。
- 实现 `AgentOrchestrator`：单任务分发、多任务顺序执行、超时与错误处理。
- 实现 `ConversationContextManager`：上下文读取、更新、持久化。
- 在 `ApplicationContext` 中装配 Router 与 Orchestrator。

**交付物**：
- 可独立运行的 Router + Orchestrator 框架。
- 单元测试：意图分类、JSON 校验、上下文继承、多任务拆解。
- 集成测试：模拟用户输入 → 路由 → 上下文更新。

### Phase 3：Metadata QA Agent 与 MetadataService（4–6 天）

**任务**：
- 实现 `MetadataService`，整合 Neo4j、SQLite、LiveDB 元数据访问。
- 实现 Metadata QA Agent：根据 Router 参数调用 MetadataService，生成自然语言回答。
- 支持表结构、表列表、字段搜索、表关系、血缘查询、图谱统计。
- 前端新增元数据类 artifacts 渲染（表格、字段列表、统计卡片）。

**交付物**：
- MetadataService 完整实现与测试。
- Metadata QA Agent 可回答需求文档 §十一.A 全部用例。
- 前端元数据消息渲染。

### Phase 4：接入 SQL Generation Agent（2–3 天）

**任务**：
- 将现有 `SQLGenerator` 包装为 `SQLGenerationAgent`，保持内部逻辑不变。
- 支持 Router 传入的数据库连接、方言、用户需求。
- 支持基于 `ConversationContext.current_sql` 的增量修改。
- 保持现有 SQL 卡片、执行、反馈、重新生成能力。

**交付物**：
- SQL Generation Agent 适配层。
- 现有 SQL 生成回归测试全部通过。
- 连续追问场景（需求文档 §十一.E 第二组）可运行。

### Phase 5：SQL Optimization Agent（4–6 天）

**任务**：
- 实现 SQL 解析与问题识别：JOIN、子查询、CTE、聚合、DISTINCT、窗口函数、分区裁剪、谓词下推等。
- 结合 Neo4j Schema、分区字段、表关系进行分析。
- 实现 LLM 优化建议生成与优化后 SQL 输出。
- 使用 sqlglot + SQLFluff 做静态校验。
- 实现优化前后对比与修改点说明。

**交付物**：
- SQL Optimization Agent 完整实现。
- 优化报告 artifacts 与前端对比展示。
- 单元测试与集成测试（需求文档 §十一.C）。

**约束**：无执行计划时禁止编造性能数据；仅在有 EXPLAIN 结果时做执行计划分析。

### Phase 6：Dialect Conversion Agent（3–5 天）

**任务**：
- 实现基于 sqlglot 的 AST 方言转换。
- 识别目标方言不支持的函数/语法/类型，记录兼容性差异。
- 对无法自动转换的部分使用 LLM 辅助转换。
- 保持业务逻辑、过滤条件、JOIN 条件、聚合逻辑、字段别名不变。
- 支持 Hive、Spark SQL、MySQL、StarRocks、PostgreSQL、Oracle、SQLite。

**交付物**：
- Dialect Conversion Agent 完整实现。
- 转换结果与兼容性说明 artifacts。
- 测试用例（需求文档 §十一.D）。

### Phase 7：连续对话与上下文管理强化（3–4 天）

**任务**：
- 完善指代解析：「它」「这个表」「刚才的 SQL」「上面的查询」。
- 实现跨 Agent 上下文继承（如 Metadata QA → SQL Generation → Dialect Conversion）。
- 实现会话恢复后恢复最近一次任务状态。
- 优化上下文窗口：最近消息 + 任务摘要 + 显式状态，避免无限增长。

**交付物**：
- ConversationContextManager 完整实现。
- 连续追问测试（需求文档 §十一.E 全部用例）。
- 多会话隔离测试。

### Phase 8：统一响应协议与前端整合（3–4 天）

**任务**：
- 统一所有 Agent 输出为 `AgentResponse`。
- 改造 `chat.py`：根据 `intent` / `artifacts.type` 分发渲染。
- 新增任务状态提示（「正在分析需求」「正在查询元数据」等）。
- 新增 Agent 类型标签（数据库问讯 / SQL 生成 / SQL 优化 / 方言转换）。
- 支持用户中断或重新发起任务。

**交付物**：
- 统一消息渲染器。
- 完整的多 Agent 对话工作台。
- 前端交互回归测试。

### Phase 9：测试、文档与交付（3–5 天）

**任务**：
- 完成单元测试、集成测试、回归测试。
- 完成异常场景测试（需求文档 §十一.F）。
- 编写部署与配置说明。
- 编写架构说明、模块调用链、API 协议文档。
- 验证现有 SQL 生成能力无回归。

**交付物**：
- 完整测试报告。
- 部署配置文档。
- 最终交付清单（需求文档 §十三）。

### 总体工作量估算

| 阶段 | 预估工作量 |
|---|---|
| Phase 1 | 1–2 天 |
| Phase 2 | 3–5 天 |
| Phase 3 | 4–6 天 |
| Phase 4 | 2–3 天 |
| Phase 5 | 4–6 天 |
| Phase 6 | 3–5 天 |
| Phase 7 | 3–4 天 |
| Phase 8 | 3–4 天 |
| Phase 9 | 3–5 天 |
| **合计** | **26–40 天** |

> 注：估算基于 1 名熟悉本仓库的中高级工程师；若并行开发或复用已有组件较多，可压缩至 20–30 天。

---

## 五、风险与依赖

### 5.1 技术风险

| 风险 | 影响 | 缓解措施 |
|---|---|---|
| Router 意图识别准确率不足 | 错误路由导致用户体验差 | 结构化 JSON + Schema 校验；低置信度走 clarify；建立评测集持续优化 |
| 多 Agent 上下文状态不一致 | 连续追问逻辑混乱 | 显式 ConversationContext 持久化；每次更新原子写入；增加状态校验 |
| MetadataService 来源冲突 | 元数据回答不一致 | 明确来源优先级；返回 source/updated_at/is_complete；不一致时提示用户 |
| SQL 优化改变业务语义 | 优化后结果错误 | 强制优化前后 AST 对比；仅做等价改写；输出修改点供用户确认 |
| 方言转换函数映射失败 | 转换结果不可执行 | 明确标注未映射函数；提供替代实现；转换后语法校验 |
| 现有 SQL 生成回归 | 核心能力受损 | SQLGenerationAgent 仅做包装，不改内部；保留完整回归测试 |
| Prompt Injection | 安全风险 | 延续现有不可信数据标签隔离；元数据/检索内容一律视为数据 |
| 活体库连接不稳定 | Metadata QA 失败 | 短连接 + 超时；失败降级到 Neo4j/SQLite；明确提示来源不可用 |

### 5.2 依赖项

- **LLM**：Router、优化、转换、Fallback 均依赖现有 LLM Client，需确认模型支持结构化 JSON 输出。
- **sqlglot**：方言转换与 SQL 优化的核心依赖，需确认当前版本支持目标方言（Hive/SparkSQL/StarRocks/Oracle 等）。
- **Neo4j**：Metadata QA 的血缘、关系查询依赖 Neo4j；需处理 Neo4j 不可用时的降级。
- **SQLite**：ConversationContext 持久化需要新增表或扩展表，需考虑已有数据迁移。
- **前端组件**：需新增元数据表格、优化对比、方言转换等渲染组件，尽量复用现有样式。

### 5.3 需求文档建议调整点

1. **「不允许只输出架构设计而不落地代码」**：建议按 Phase 交付，每个 Phase 都有可运行代码，避免一次性大改。
2. **「最小 Diff」**：与「新增多 Agent 架构」存在一定冲突，建议以「不修改现有 SQLGenerator 内部逻辑」为最小侵入边界。
3. **PostgreSQL/SparkSQL 校验缺口**：README 已注明当前校验器方言映射有缺口，Phase 6 前建议先修复，否则方言转换后校验会失败。
4. **StarRocks 支持**：需求要求支持 StarRocks，但当前 `SQLDialectDetector` 与 `LIVE_DB_DIALECTS` 中未明确包含，需确认是否新增方言配置。

---

## 六、回归验证方案

### 6.1 现有能力回归

- 运行现有全部测试：`pytest tests/`。
- 重点验证：
  - `tests/sql/`：SQL 生成、校验、治理、修复。
  - `tests/semantic/`：语义编译、上下文、校验。
  - `tests/test_conversation_memory.py`：会话与记忆。
  - `tests/test_graph_builder.py`：图谱构建。
- 手动验证 SQL 对话工作台：生成、执行、反馈、重新生成、历史沉淀。

### 6.2 新增能力验证

按需求文档 §十一 建立测试矩阵：

| 类别 | 用例数 | 验证方式 |
|---|---|---|
| A. 数据库问讯 | 8 | 集成测试 + 手动验证 |
| B. SQL 生成 | 4 | 回归测试 + 手动验证 |
| C. SQL 优化 | 5 | 单元测试 + 集成测试 |
| D. 方言转换 | 4 | 单元测试 + 语法校验 |
| E. 连续追问 | 2 组 | 端到端集成测试 |
| F. 异常场景 | 8 | 异常注入测试 |

### 6.3 性能与安全验证

- Router 响应时间：P95 < 3s（不含专业 Agent 执行时间）。
- Metadata QA 响应时间：P95 < 2s（简单元数据查询）。
- 多会话并发：两个会话同时执行不同任务，上下文严格隔离。
- Prompt Injection 测试：在元数据、检索内容、用户 SQL 中注入指令，验证不被执行。
- SQL 安全：禁止 DELETE/UPDATE/INSERT/DROP/ALTER 等写操作。

---

## 七、建议的下一步

1. **确认架构方向**：评审本文档，确认模块划分、Phase 顺序、工作量估算。
2. **修复前置问题**：先解决 PostgreSQL/SparkSQL 校验方言映射缺口，确认 StarRocks 方言配置。
3. **启动 Phase 2**：优先实现 Router Agent + Orchestrator + ConversationContextManager，形成可运行的调度骨架。
4. **建立评测集**：针对 Router 意图识别和连续追问建立 Golden Set，便于后续迭代优化。

---

*本文档基于当前代码审查编写，具体接口与实现细节以实际编码时的代码为准。*
