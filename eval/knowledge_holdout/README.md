# 知识库独立保留集

每批共 18 题，三个业务域各 6 题。两批使用独立的题号和 `manifest.json`，共享本地生成与评分流程。生成端只调用 `load_questions()`，评分端在核对冻结的提交记录后调用 `load_cases()`。第一批已用于第九阶段修复和回归。第二批在本阶段生产代码冻结后首次运行。参与调试后的题目只能用于回归，不能继续当作未见问题统计。

## 本机运行

在项目根目录运行。准备本机只读 Neo4j 图谱和 Ollama，沿用 [业务验收集](../business_v1/README.md) 的模型、向量模型、采样参数和图谱定位要求。使用新的结果目录。

```sh
PYTHONHASHSEED=0 .venv/bin/python -m eval.knowledge_holdout run eval/results/knowledge-holdout-01
.venv/bin/python -m eval.knowledge_holdout score eval/results/knowledge-holdout-01
PYTHONHASHSEED=0 .venv/bin/python -m eval.knowledge_holdout_v2 run eval/results/knowledge-holdout-02
.venv/bin/python -m eval.knowledge_holdout_v2 score eval/results/knowledge-holdout-02
```

`run` 逐题执行生产生成链。只查询本机图谱，不写入历史或业务库。每题最多请求一次生成模型，生产链直接编译成功时也允许零次请求。单题失败保留在分母内，不重试。批次中断、模型或图谱摘要变化、题号缺失或乱序、请求次数超限时，不能使用本批成绩。

- `run.json` 保存本批清单、问句、模型、代码及图谱的摘要与运行参数。
- `answers.jsonl` 保存按原顺序提交的 SQL、校验与调用记录，不含查询返回的业务行。请在本地妥善保管。
- `frozen.json` 在生成结束且所有检查通过时写入，绑定前两个文件的原始字节。摘要用于检测记录变化，不提供第三方签名证明。
- `scores.json` 为逐题阶段和诊断。`summary.json` 提供总体、三个业务域、单表和跨表的分母、正确数、正确率及各阶段数量。物理表数按参考查询去重，不计 CTE 和重复别名。

`score` 仅使用已冻结提交、两套内存数据及原评分器，不连接图谱或模型。保留原始应用校验结果，每题必须在两套数据上都正确。已有成绩逐项复核，发现差异停止且不覆盖。结果仅反映此批及其固定数据上的表现。

## v1.3.0 验证结果

使用本机 `gemma4:E4B` 和 `bge-m3:latest`，每题最多请求一次生成模型。两个批次使用相同的代码和元数据。Hive 查询经转换后在内存测试库比对结果，未接入生产数仓。

| 批次 | 账户 | 流水 | 数仓 | 合计 |
|---|---:|---:|---:|---:|
| 第一批，修复后回归 | 6/6 | 6/6 | 6/6 | 18/18 |
| 第二批，首次测试 | 1/6 | 3/6 | 0/6 | 4/18 |

第一批中 14 题通过分步生成和校验，其余 4 题各调用一次生成模型。第二批全部由模型生成，9 题结果不符，4 题未通过校验，1 题未提取出 SQL。两批成绩分开报告。对陌生问法，特别是数仓中的多表聚合和去重，请在执行前核对字段归属、分区条件和统计对象。
