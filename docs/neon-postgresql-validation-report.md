# Neon PostgreSQL 真实目标库联调报告

> 日期：2026-11-30
> 范围：第二阶段 SQL 方言转换、执行计划、优化前后结果与执行耗时验证

## 一、连接与安全边界

| 项目 | 实际结果 |
|---|---|
| 目标数据库 | Neon PostgreSQL |
| 服务端版本 | PostgreSQL 17.12 |
| 数据库 | `neondb` |
| 现有业务表 | 0 张 |
| 会话模式 | 只读 |
| 客户端加密 | 已由 libpq 确认启用 TLS 1.3 |
| Channel Binding | `require` |
| 语句超时 | 20 秒 |
| 锁超时 | 3 秒 |
| 数据修改 | 无 |
| 凭据持久化 | 无；连接串未写入脚本、JSON 或报告 |

客户端 TLS 状态使用 libpq `conn.info.ssl_in_use` 和 `ssl_attribute` 核验。Neon pooler 后端的 `pg_stat_ssl` 返回 false，该值单独保留在原始结果中，不与客户端 TLS 状态混用。

由于目标库没有业务表，本次不创建表、不导入数据，而是使用常量 SQL 和 `generate_series` 临时结果集完成验证。因此，本报告不能替代真实业务表上的数据分布、索引和执行计划验证。

## 二、方言转换真实执行验证

每个场景均经过：第二阶段 Dialect Conversion Agent 静态检查 → PostgreSQL `EXPLAIN` → 实际只读执行 → 返回结果核对。

| 场景 | 转换结果 | 计划根节点 | 实际返回 | 结果 |
|---|---|---|---|---|
| MySQL `IFNULL` | `COALESCE` | Result | `fallback_value = 0` | 通过 |
| Hive `DATE_FORMAT` | `TO_CHAR(CAST(... AS TIMESTAMP), ...)` | Result | `day = 2026-11-30` | 通过 |
| Hive `EXPLODE(ARRAY(...))` | `UNNEST(ARRAY[...])` | ProjectSet | 依次返回 1、2、3 | 通过 |
| MySQL `DATE_ADD` | `CAST(... AS DATE) + INTERVAL '1 DAY'` | Result | `next_day = 2026-12-01T00:00:00` | 通过 |

四个场景的 `conversion_status` 均为 `converted`，目标语法校验通过，兼容性残余项为空，实际结果与预期完全一致。

## 三、真实库发现的问题与修复

首次联调发现：SQLGlot 30.18 将 MySQL：

```sql
SELECT DATE_ADD('2026-11-30', INTERVAL 1 DAY)
```

转换为：

```sql
SELECT '2026-11-30' + INTERVAL '1 DAY'
```

该结果能被静态解析器接受，但 Neon 实际执行时报 `InvalidDatetimeFormat`，因为 PostgreSQL 将未定型字符串字面量按 INTERVAL 解析。

已在 `DialectConversionAgent` 增加确定性 AST 修复：

- 仅针对目标 PostgreSQL 中“ISO 日期/时间字符串字面量 ± INTERVAL”的已知场景。
- 日期字面量显式转换为 `DATE`，含时间的字面量显式转换为 `TIMESTAMP`。
- 不处理非日期字符串，不进行业务逻辑重构。
- 修复记录进入转换报告的 `changes`。

修复后 SQL 已在 Neon 执行成功，并新增 3 个自动化测试，覆盖 `DATE_ADD`、`DATE_SUB` 和非日期字符串不误改。

## 四、执行计划与优化效果

### 4.1 测量方法

- 使用 `generate_series(1, 200000)` 构造 20 万行只读临时结果集。
- 每个查询先预热一次，再交替执行 5 次 `EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF)`。
- 使用 PostgreSQL 返回的 **Execution Time 中位数**，不包含客户端网络往返时间。
- 优化前后分别实际执行并比较结果。
- 下表百分比仅是本次临时数据集、当前 Neon 实例和本轮测量结果，不是普遍性能承诺。

### 4.2 结果

| 优化场景 | 原 SQL 中位耗时 | 优化后中位耗时 | 中位耗时变化 | 结果一致性 | Agent 语义检查 |
|---|---:|---:|---:|---|---|
| 移除多余派生表，`COUNT(id)` | 30.846 ms | 29.581 ms | 下降 4.10% | 均为 200000 | 特征一致，低风险 |
| 已知唯一序列移除 `DISTINCT`，`COUNT(*)` | 123.764 ms | 25.891 ms | 下降 79.08% | 均为 200000 | 正确识别为高风险 |

两个场景的计划根节点均为 `Aggregate`。派生表移除仅获得较小改善，不能据此推断业务 SQL 会获得相同收益。

`DISTINCT` 场景的明显改善来自 `generate_series` 已保证 `id` 唯一这一测试前提。Agent 仍将“删除 DISTINCT”识别为通用高风险改写；没有唯一性约束或业务证明时，不应将其应用到普通业务表。

## 五、自动化回归

真实库修复后的完整项目回归结果：

```text
1380 passed, 9 skipped in 15.43s
```

其中 Agent 测试套件共 79 项。连接测试、结果文件和报告中均未发现本次数据库用户名、密码或主机连接串。

## 六、产物与复现

- 脱敏原始结果：`docs/neon-postgresql-live-results.json`
- 可复用联调脚本：`scripts/verify_postgresql_live.py`
- 核心修复：`core/agents/dialect_converter.py`
- 新增回归测试：`tests/agents/test_dialect_converter.py`

复现命令（需自行通过环境变量提供连接串）：

```bash
TARGET_DATABASE_URL='<postgresql-connection-url>' \
  .venv/bin/python scripts/verify_postgresql_live.py \
  --output docs/neon-postgresql-live-results.json
```

## 七、结论与后续限制

本次真实目标库联调已完成，4 个方言转换场景和 2 个优化验证场景全部通过。联调实际发现并修复了一个“静态校验通过但目标库不可执行”的日期方言问题，验证了真实库测试的必要性。

当前限制：

1. 目标库没有业务表，尚未验证真实业务 Schema、数据分布、索引和 JOIN。
2. 性能数字来自临时序列和小样本重复测量，不能作为业务 SQL 的固定收益承诺。
3. 本次 LLM 路径仍使用既有 Mock 自动化测试；真实库验证的是确定性 AST 转换路径。
4. 连接仅用于本次只读联调，未保存为应用命名连接，也未写入 Neo4j 图谱。
