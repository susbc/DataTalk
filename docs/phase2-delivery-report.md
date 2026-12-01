# DataTalk 多 Agent 改造：第二阶段交付报告

> 版本：v1.0
> 日期：2026-11-30
> 阶段：Phase 2（SQL Optimization、Dialect Conversion）

---

## 一、交付结论

第二阶段已完成 SQL Optimization Agent 与 Dialect Conversion Agent 的真实代码实现，并接入第一阶段 Router、Orchestrator、ConversationContextManager、统一响应协议及聊天前端。

本阶段交付结果：

- **第二阶段新增 43 个自动化测试场景**；当前 Agent 测试套件共 **79 项，全部通过**。
- 项目完整回归：**1380 项通过，9 项跳过**。
- 第二阶段端到端验证脚本：**6 个场景全部通过**。
- 未重构 `SQLGenerator` 内部逻辑，现有 SQL 生成链路保持复用。
- 优化和转换结果均不把静态检查当作业务结果等价证明，也不绕过现有数据库执行安全层。

---

## 二、交付能力

### 2.1 SQL Optimization Agent

| 能力 | 实现情况 |
|---|---|
| AST 静态性能分析 | 已实现，基于 SQLGlot |
| SELECT * 检测 | 已实现 |
| 子查询、DISTINCT、大表 JOIN 检测 | 已实现 |
| 无 WHERE/LIMIT 全表扫描风险 | 已实现 |
| ORDER BY 无 LIMIT、重复表扫描 | 已实现 |
| Schema 上下文 | 通过 MetadataService 获取表结构、分区字段和表关系 |
| LLM 优化建议 | 已实现；无 LLM 或调用失败时降级为静态分析 |
| 业务语义一致性检查 | 已实现语义签名提取、差异和风险分级 |
| 优化后 SQL 校验 | SQLFluff 语法校验 + SQLGlot 只读安全校验 |
| 不兼容候选拦截 | 语义差异或校验失败时不返回直接执行 SQL 卡片 |
| 性能数据约束 | 无执行计划或真实数据时，不允许编造提升比例、耗时或扫描量 |

### 2.2 Dialect Conversion Agent

| 能力 | 实现情况 |
|---|---|
| 源/目标方言识别 | 支持显式参数和会话上下文继承；缺失时澄清 |
| 方言能力注册表 | 已实现，覆盖 7 类方言 |
| 确定性 AST 转换 | 已实现，基于 SQLGlot |
| 不兼容函数识别 | 已实现，含替代建议和差异说明 |
| 不兼容数据类型识别 | 已实现，如 MAP、ARRAY、STRUCT 等 |
| 不兼容语法识别 | 已实现，如 QUALIFY、LATERAL VIEW、PIVOT 等 |
| LLM 辅助转换 | 仅在 AST 候选仍有兼容问题时调用 |
| LLM 失败/无效候选回退 | 自动回退到确定性 AST 候选 |
| 业务逻辑保持检查 | 对比表、字段、JOIN、过滤、聚合、分组、排序、LIMIT、DISTINCT |
| 目标语法校验 | SQLGlot + SQLFluff；SQLFluff 与 SQLGlot 方言名分别映射 |
| 转换状态 | `converted` / `partial` / `unchanged` |
| 执行安全 | 转换产物不提供直接执行授权，需在目标连接重新校验 |

---

## 三、新增与修改文件

### 3.1 新增核心模块

| 文件 | 说明 |
|---|---|
| `core/agents/sql_optimizer.py` | SQL 性能分析、LLM 优化、语义一致性检查、候选安全拦截 |
| `core/agents/prompts/sql_optimizer.py` | SQL 优化系统提示词与结构化输出协议 |
| `core/agents/dialect_registry.py` | 方言能力注册表、别名归一化、AST 兼容性检查 |
| `core/agents/dialect_converter.py` | AST 转换、LLM 辅助、回退、语义检查、统一响应 |
| `core/agents/prompts/dialect_converter.py` | 方言转换提示词与严格 JSON 输出协议 |

### 3.2 修改集成模块

| 文件 | 修改内容 |
|---|---|
| `core/agents/service.py` | 默认装配并注册 SQL Optimization、Dialect Conversion Agent |
| `core/agents/__init__.py` | 导出第二阶段 Agent 与方言注册表接口 |
| `app/pages/chat.py` | 新增优化前后对比、方言转换对比、兼容性与语义风险渲染 |

### 3.3 新增测试与验证

| 文件 | 用例数 | 说明 |
|---|---:|---|
| `tests/agents/test_sql_optimizer.py` | 15 | 静态分析、语义风险、LLM 降级、写 SQL 拦截、Spark 方言校验等 |
| `tests/agents/test_dialect_converter.py` | 24 | 注册表、函数/类型/语法兼容、AST/LLM 转换、回退与澄清等 |
| `tests/agents/test_integration.py` | 新增 4 | 内联优化、内联转换、生成后优化、生成后转换 |
| `scripts/verify_multi_agent_phase2.py` | 6 个场景 | 可独立运行的第二阶段端到端验证 |

---

## 四、核心调用链

### 4.1 SQL 优化

```text
用户输入
  → RouterAgent（sql_optimize）
  → Orchestrator（调用次数/深度/超时约束）
  → SQLOptimizationAgent
      → 从参数 / 当前会话 / 上游 Artifact / 内联文本解析 SQL
      → SQLGlot AST 静态性能分析
      → MetadataService 获取 Schema、分区字段和表关系
      → LLM 生成优化建议（失败则静态分析降级）
      → 提取优化前后业务语义签名并比较
      → SQLFluff 语法校验 + SQLGlot 只读校验
      → optimization_report Artifact
      → 仅安全候选额外返回 sql Artifact
  → ConversationContextManager 保存任务状态
  → chat.py 渲染优化前后 SQL、风险与修改点
```

### 4.2 方言转换

```text
用户输入
  → RouterAgent（sql_convert）
  → Orchestrator
  → DialectConversionAgent
      → 识别源方言、目标方言和待转换 SQL
      → 单语句源 AST 解析
      → 方言能力注册表识别目标兼容风险
      → SQLGlot 确定性 AST 转换
      → 检查目标候选中的残余不兼容项
      → 有残余项且配置 LLM 时，执行 LLM 辅助转换
      → LLM 候选不可解析或目标语法校验失败 → 回退 AST 候选
      → 业务语义特征对比 + 目标语法校验
      → dialect_conversion Artifact（不授予直接执行权限）
  → ConversationContextManager 保存转换后 SQL 与目标方言
  → chat.py 渲染源/目标 SQL、兼容项和语义风险
```

---

## 五、关键约束落实

### 5.1 SQL 优化不得把 AST 变化当作结果等价证明

实现方式：

1. 提取 `SemanticSignature`，覆盖：
   - 表、字段、JOIN 条件
   - WHERE 过滤条件
   - GROUP BY、聚合、HAVING
   - ORDER BY、LIMIT、DISTINCT
2. 对优化前后签名做差异比较。
3. 表、JOIN、过滤、聚合、分组、HAVING、LIMIT、DISTINCT 变化归为高风险；字段和排序变化至少为中风险。
4. 即使签名一致，也只表示“静态语义特征一致”，仍需实际结果与执行计划验证。
5. 语义存在差异、风险过高或校验失败时，只展示优化候选，不进入直接执行 SQL 卡片。

### 5.2 方言能力注册表

当前支持的方言及解析器映射：

| 统一方言名 | SQLGlot | SQLFluff | 说明 |
|---|---|---|---|
| Hive | `hive` | `hive` | Hive 3.x 常用查询能力基线 |
| Spark SQL | `spark` | `sparksql` | Apache Spark 3.x 常用查询能力基线 |
| MySQL | `mysql` | `mysql` | MySQL 8.x 常用能力基线 |
| StarRocks | `mysql` | `mysql` | 使用 MySQL 协议方言生成，版本能力单独提示 |
| PostgreSQL | `postgres` | `postgres` | PostgreSQL 14+ 常用能力基线 |
| Oracle | `oracle` | `oracle` | Oracle 19c/21c 常用能力基线 |
| SQLite | `sqlite` | `sqlite` | SQLite 3.x 常用能力基线 |

注册表将“源 SQL 中的目标兼容风险”与“转换候选中的残余问题”分开记录。被 AST 自动解决的问题标记为 `auto_resolved`；仍存在的问题保持 `unresolved`，并将转换状态标为 `partial`。

### 5.3 第二阶段与其他补充约束

| 约束 | 状态 |
|---|---|
| SQL Optimization 业务语义一致性检查 | 已完成 |
| Dialect Conversion 方言能力注册表 | 已完成 |
| 第二阶段实现优化与转换 | 已完成 |
| 每阶段真实代码、自动化测试和回归报告 | 已完成 |
| Orchestrator 调用次数/深度/超时限制 | 沿用第一阶段实现，回归通过 |
| 数据库访问层只读、SQL 类型和资源限制 | 沿用现有执行层；第二阶段未绕过 |
| ContextManager 版本、隔离和恢复 | 沿用第一阶段实现，优化/转换状态可继承 |

---

## 六、测试与回归结果

### 6.1 Agent 自动化测试

| 测试文件 | 用例数 | 结果 |
|---|---:|---|
| `test_response.py` | 3 | 通过 |
| `test_context_manager.py` | 8 | 通过 |
| `test_router.py` | 11 | 通过 |
| `test_metadata_service.py` | 5 | 通过 |
| `test_orchestrator.py` | 5 | 通过 |
| `test_integration.py` | 8 | 通过 |
| `test_sql_optimizer.py` | 15 | 通过 |
| `test_dialect_converter.py` | 24 | 通过 |
| **合计** | **79** | **全部通过** |

### 6.2 项目完整回归

执行命令：

```bash
.venv/bin/python -m pytest tests/ -q
```

实际结果：

```text
1380 passed, 9 skipped in 15.43s
```

### 6.3 第二阶段端到端验证

执行命令：

```bash
.venv/bin/python scripts/verify_multi_agent_phase2.py
```

| 场景 | 结果 |
|---|---|
| 内联 SQL 静态优化分析 | 通过 |
| 生成后优化并继承会话 SQL | 通过 |
| Hive 到 PostgreSQL 确定性转换 | 通过 |
| 生成后转换并继承 SQL 与方言 | 通过 |
| EXPLODE 无法可靠映射时显式报告 | 通过 |
| 多语句输入安全拦截 | 通过 |

### 6.4 Neon PostgreSQL 真实库补充联调

已在 Neon PostgreSQL 17.12 完成 4 个方言转换真实执行场景和 2 个 20 万行临时数据集优化场景，全部通过。真实库联调发现并修复了 MySQL `DATE_ADD` 到 PostgreSQL 的日期字面量类型问题。详见 `docs/neon-postgresql-validation-report.md` 与脱敏结果 `docs/neon-postgresql-live-results.json`。

### 6.5 Neon PostgreSQL 真实业务表联调

已在目标库创建并保留独立 Schema `datatalk_validation`，写入 4 张业务表共 31 万行确定性合成数据，创建 4 个二级索引，并完成索引前后计划、数据分布、两表与三表 JOIN、方言转换和 SQL 改写验证。

- 四组业务查询索引前后结果均一致，中位耗时分别下降 98.67%、87.08%、58.08% 和 30.51%。
- 最终计划实际采用 `orders_customer_date_idx` 或 `orders_status_date_idx`；两个 `order_items` 索引已创建，但本次三表聚合未采用，未将其宣称为有效索引。
- 真实表 `IFNULL` 到 `COALESCE` 方言转换通过静态检查和目标库执行。
- 派生表移除改写的结果一致性、语义签名和静态校验均通过，但中位耗时由 0.054 ms 变为 0.056 ms，本次未提速。
- 完整回归复测结果：`1380 passed, 9 skipped in 15.07s`。

详见 `docs/neon-postgresql-business-validation-report.md` 与脱敏结果 `docs/neon-postgresql-business-results.json`。

### 6.6 非零派生表改写与多并发复测

已将派生表样例调整为覆盖完整数据年度，原 SQL 和优化 SQL 均返回非零计数 10，语义签名、静态校验、结果一致性均通过。2、4、8 个独立连接级别共执行 168 次查询，全部返回 10 且无错误。

两侧计划均使用 `orders_customer_date_idx` 的 Index Only Scan；热执行中位数为 0.086 ms 与 0.084 ms，未观察到稳定收益。目标库未安装 `pg_buffercache`，因此严格冷缓存未验证，只记录新连接首次执行，不冒充冷缓存结果。完整回归复测为 `1380 passed, 9 skipped in 15.08s`。

详见 `docs/neon-postgresql-rewrite-concurrency-report.md` 与脱敏结果 `docs/neon-postgresql-rewrite-concurrency-results.json`。

---

## 七、已知限制

1. **真实业务性能结论仍有限**：已补充独立 Schema、31 万行合成数据、真实索引、数据分布、执行计划、业务 JOIN 和多并发验证，但数据分布由人为构造，样本量与远程 Neon 环境有限，且严格冷缓存未验证，不能替代生产数据、生产负载或压力测试，也不能将本次收益推广为所有 SQL 的固定收益。
2. **语义检查不是形式化等价证明**：复杂 CTE、子查询、窗口改写可能被保守标记为语义差异；这是为了避免未核对 SQL 被直接执行。
3. **方言注册表不是完整能力清单**：覆盖常见且可确定的兼容规则，数据库小版本、插件、表模型和部署配置仍需目标库验证。
4. **StarRocks 使用 MySQL 协议映射**：SQLGlot/SQLFluff 生成与检查使用 `mysql`，MAP/ARRAY/STRUCT、QUALIFY 等能力必须按实际 StarRocks 版本确认。
5. **函数格式与运行时行为需验证**：日期格式串、时区、NULL 排序、集合展开、聚合顺序和返回类型无法仅靠语法解析完全验证。
6. **LLM 测试使用 Mock**：LLM 成功、失败和无效候选路径均有自动化测试，但本次未使用生产模型凭据执行在线联调。
7. **转换结果不直接执行**：需要在明确的目标数据库连接上重新进行只读、范围、资源和授权校验。
8. **Router 阈值仍待真实评测集校准**：第一阶段默认阈值保持不变，本阶段未宣称完成 Golden Set 校准。
9. **Agent 超时仍为同步返回后检测**：第一阶段已知限制保持不变，尚不能强制中断运行中的同步 Agent。

---

## 八、验证命令

```bash
# 第二阶段相关测试
.venv/bin/python -m pytest \
  tests/agents/test_sql_optimizer.py \
  tests/agents/test_dialect_converter.py \
  tests/agents/test_integration.py -q

# 全部 Agent 测试
.venv/bin/python -m pytest tests/agents/ -q

# 项目完整回归
.venv/bin/python -m pytest tests/ -q

# 第二阶段端到端场景
.venv/bin/python scripts/verify_multi_agent_phase2.py
```

---

## 九、结论

第二阶段已按计划完成，不停留在方案层面：

- SQL Optimization Agent 已具备静态分析、LLM 优化、语义风险检查和候选拦截能力。
- Dialect Conversion Agent 已具备方言能力注册表、AST 转换、LLM 辅助与回退、兼容性说明能力。
- 两个 Agent 均已接入实际服务与前端，并支持多轮会话上下文继承。
- 自动化测试、完整回归和独立端到端脚本均已实际运行并通过。
