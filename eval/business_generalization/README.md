# 同义改写与独立留出验证

这三十七组问题沿用 [原业务评测](../business_v1/README.md) 的生成流程、数据快照、计分器和固定模型设置，分别出分。生成器只收到问句和对应数据源，不接收参考 SQL。每道题只请求一次模型。两个内存数据版本都匹配才通过。

- `variants` 对应第五阶段固定的 10 道同义改写。保留原题编号、参考 SQL 和排序要求，仅更换问题文本。这组题参与了第六阶段调试。
- `holdout` 包含第六阶段留出的 12 道问题，账户、交易、数仓各 4 道。当时独立拟定题目与参考 SQL，冻结生产代码后才查阅评测结果。它们使用原有的表结构与数据，验证的是同库新问题。第七阶段已使用这 12 道题开发和回归，成绩不再代表未见问题。
- `blind` 是第七阶段新留出的 18 题，每个业务域 6 道。新题、参考 SQL、错误对照和额外数据在查看新题的模型答案前冻结。第七阶段使用额外数据复核已有原题并修正了 D20。因此第三版是诊断数据，独立新题成绩仍按前两版数据统计。
- `unseen` 是第八阶段独立留出的 24 题。题目、参考 SQL 和逐题语义负例在查看模型答案前冻结。每题的参考结果在原双快照和第三套诊断数据上均非空且两两不同，三个版本均能识别对应的语义错误。正式成绩仍只看原双快照。
- `reworded` 使用第八阶段冻结的 10 道同义改写。从 `blind` 按题号选取原题，仅替换问句，沿用原题的参考 SQL、排序要求和相对顺序。该组单列检验措辞变化的影响。
- `novel` 是第九阶段额外的措辞压力测试。从 `unseen` 中选 10 道题逐一重新表述，只替换问句。单独计分，不加入第九阶段 218 道正式题的分母。
- `fresh` 是第九阶段独立留出的 24 题。题库自检会核对每题在三套数据上的参考结果均非空且两两不同，并确认各自的语义负例在三套数据上均被拒绝。第三套数据仅用于诊断。
- `nextset` 是第十阶段独立留出的 18 题，按独立题号、问句和参考 SQL 与前期题库核对。
- `nextwords` 是第十阶段的 12 道措辞压力测试。从 `fresh` 的三个业务域各选 4 题，保留题号、参考 SQL、排序要求和语义负例，仅修改问句。该组单独统计。
- `vista` 是第十一阶段新留出的 18 题，账户与风控、交易流水、数仓分析各 6 题。独立编号、问句和参考 SQL 均与既有题库比对。它们仍使用相同数据库结构，单列衡量新问题的正确率。
- `echoes` 是第十一阶段的 12 道新改写。按 A、T、D 顺序用同一个 Python `random.Random(42)` 实例分别从 `range(101, 107)` 中无放回抽取 4 个编号，即 `sample(range(101, 107), 4)`，按 `nextset` 的原顺序呈现。仅改问句，保留原题参考 SQL、排序要求和语义负例。按题号配对比较原问法和改写后的得分。
- `horizon` 是第十一阶段第二批独立留出的 18 道同库新题。按 A、T、D 三个业务域分别使用 121 至 126 号。逐题核对编号、问句、参考 SQL 均与此前题库不同，另行统计成绩。
- `alternate_words` 是第二批 12 道改写。按 A、T、D 顺序使用同一个 Python `random.Random(137)` 实例，分别执行 `sample(range(111, 117), 4)`，按 `vista` 的原顺序呈现。每题只改问句，保留题号、参考 SQL、排序要求和语义负例。按题号与 `vista` 配对比较。
- `skyline` 是第十二阶段的 18 道独立同库新题。账户与风控、交易流水、数仓分析各 6 题，三个业务域分别使用 131 至 136 号。逐题核对编号、问句和参考 SQL 与此前题库不重复，单独统计成绩。
- `echoes12` 是第十二阶段的 12 道同义改写。使用同一个 Python `random.Random(512)` 实例，按 A、T、D 顺序分别执行 `sample(range(121, 127), 4)`，按 `horizon` 原题顺序呈现。仅替换问句，复用题号、参考 SQL、排序要求和语义负例。按题号与 `horizon` 配对比较。
- `harbor` 是第十二阶段第二批独立同库新题，共 18 道。账户与风控、交易流水、数仓分析分别使用 141 至 146 号。逐题复核编号、问句及参考 SQL 与以往各组均不重复。
- `harbor_words` 是第二批 12 道同义改写。按 A、T、D 顺序，使用同一个 Python `random.Random(8521)` 实例分别执行 `sample(range(121, 127), 4)`，按 `horizon` 原题顺序呈现。每题独立改写问句，沿用原题编号、参考 SQL、排序要求及语义负例。该组按题号与 `horizon` 配对，和 `echoes12` 分开统计。
- `reef` 是第十三阶段的 18 道独立同库新题。账户与风控、交易流水、数仓分析各 6 题，三个业务域分别使用 151 至 156 号。题号、问句和参考 SQL 与前期题库逐一比对，单独统计成绩。
- `reef_words` 是第十三阶段的 12 道同义改写。按 A、T、D 顺序使用同一个 Python `random.Random(1313)` 实例，分别执行 `sample(range(141, 147), 4)`。按 `harbor` 原题顺序呈现，只替换问句，保留原题号、参考 SQL、排序要求和语义负例。与 `harbor` 按题号配对比较。
- `dune` 是第十三阶段第二批独立同库新题。账户与风控、交易流水、数仓分析各 6 题，各用 161 至 166 号，共 18 题。逐题检查编号、问句、参考 SQL 与前期题库不重复。
- `dune_words` 是第十三阶段第二批 12 道同义改写。按 A、T、D 顺序用同一个 Python `random.Random(1314)` 实例分别执行 `sample(range(151, 157), 4)`，按 `reef` 原题顺序呈现。只改写问句，保留原题编号、参考 SQL、排序要求和语义负例。按题号与 `reef` 配对比较。
- `summit` 是第十四阶段的 18 道同库独立题。账户与风控、交易流水、数仓分析各 6 题，各用 171 至 176 号。与已有题库逐项核对题号、问句和参考 SQL，独立计分。
- `summit_words` 是第十四阶段的 12 道同义改写。按 A、T、D 顺序使用同一个 Python `random.Random(1414)` 实例分别执行 `sample(range(161, 167), 4)`。按 `dune` 原题顺序排列，只替换问句，保留相同的题号、参考 SQL、排序要求和语义负例。按题号与 `dune` 配对比较。
- `grove` 是第十四阶段第二批 18 道同库独立题。账户与风控、交易流水、数仓分析各 6 题，各用 181 至 186 号。与前期题库逐一核对题号、问题和参考 SQL，独立计分。
- `grove_words` 是第十四阶段第二批 12 道同义改写。按 A、T、D 顺序使用同一个 Python `random.Random(1415)` 实例分别执行 `sample(range(171, 177), 4)`。按 `summit` 原题顺序排列，仅修改问句，沿用题号、参考 SQL、排序要求及相应语义负例。与 `summit` 逐题配对比较。
- `cedar` 是第十五阶段的 36 道同库独立题。账户与风控、交易流水、数仓分析各 12 道，各用 191 至 202 号。逐项核对编号、问句及参考 SQL 与历史各组不重复。
- `cedar_words` 是第十五阶段的 24 道改写题，按 A、T、D 顺序排列。每个业务域先取 `summit` 中未被 `grove_words` 选中的 2 道，再取 `grove` 的全部 6 道，各自保留原顺序。仅替换问句，沿用原题编号、参考 SQL、行序要求及语义负例。与各自的来源组按题号配对，和 `cedar` 分开统计。
- `maple` 是第十五阶段第二批 18 道独立题。三个业务域分别使用 211 至 216 号，每域 6 道。自检核对题号、问句及参考 SQL 与前期各组不重复。
- `maple_words` 是第十五阶段第二批 12 道改写题。用同一个 Python `random.Random(1515)` 实例按 A、T、D 顺序分别执行 `sample(range(191, 203), 4)`，按 `cedar` 原题顺序排列。仅改变问句，保留原题编号、参考 SQL、行序要求及语义负例。与 `cedar` 按题号配对，和 `maple` 分开计分。
- `pine` 是第十六阶段的 30 道独立题。三个业务域均采用 221 至 230 号，每域 10 道。自检核对题号、问句和参考 SQL 与已有 588 题无重复。
- `pine_words` 是第十六阶段的 18 道改写题。按 A、T、D 顺序，各域先从 `cedar` 中未被 `maple_words` 抽到的原题抽 3 道，再从 `maple` 抽 3 道。沿用同一 `random.Random(1616)` 实例，分层抽样后恢复各来源原顺序。改写只替换问句，保留原编号、参考 SQL、排序要求和负例。
- `river` 是第十六阶段第二批 30 道独立题，三个业务域均采用 231 至 240 号，每域 10 道。自检核对题号、问句和参考 SQL 与已有 636 题无重复。
- `river_words` 是第十六阶段第二批 18 道改写题。按 A、T、D 顺序，各域依次从 `cedar`、`maple`、`pine` 各抽取 2 道，排除已由 `maple_words` 或 `pine_words` 改写的原题。沿用同一 `random.Random(1617)` 实例，按各来源原顺序呈现抽出的题目。只改写问句，保留原编号、参考 SQL、排序要求和负例。
- `meadow` 包含第十七阶段的 30 道独立题。A、T、D 三个业务域分别使用 241 至 250 号。自检将新题编号、问句和参考 SQL 与先前 684 题进行比对。
- `meadow_words` 包含第十七阶段的 18 道改写题。用同一个 Python `random.Random(1701)` 实例，按 A、T、D 顺序，每域从 `pine` 和 `river` 各无放回抽取 3 题。抽样前排除 `river_words` 已改写过的题。每域按来源和原题顺序排列，仅改写问句，沿用原题编号、参考 SQL、排序要求和语义负例。
- `orchard` 是第十八阶段的 30 道独立题。A、T、D 三个业务域各 10 道，251 至 253 号为常规题，254 至 257 号为中等难度题，258 至 260 号为较复杂题。自检把新题编号、问句和参考 SQL 与前 732 题比对。
- `orchard_words` 是第十八阶段的 18 道同义改写。使用同一个 Python `random.Random(1801)` 实例，按 A、T、D 顺序，从 `meadow` 的每个域中无放回抽取 6 道，再按原题顺序排列。仅改写问句，保留原题号、参考 SQL、行序要求和语义负例。按题号与 `meadow` 配对比较，和独立题分开统计。

三十七组分别固定输入文件摘要。复算时还要核对运行记录里的问句摘要，以免编号相同的改写题误用了原题输出。十九批留出题使用独立编号，每题额外校验参考结果和一条语义错误的 SQL。第十至第十八阶段新增各组的自检均覆盖三套数据，要求每题的参考结果均非空且两两不同，语义负例在三套数据上均被拒绝。第三套数据不改变正式成绩。

从项目根目录校验题库。此命令无需调用模型。

```sh
.venv/bin/python -B -m eval.business_generalization check
```

本地模型和只读图谱运行条件与原评测相同。重新生成请使用尚不存在的目录。

```sh
.venv/bin/python -B -m eval.business_generalization run variants eval/results/synonyms-new
.venv/bin/python -B -m eval.business_generalization run holdout eval/results/holdout-new
.venv/bin/python -B -m eval.business_generalization run blind eval/results/blind-new
.venv/bin/python -B -m eval.business_generalization run unseen eval/results/unseen-new
.venv/bin/python -B -m eval.business_generalization run reworded eval/results/reworded-new
.venv/bin/python -B -m eval.business_generalization run fresh eval/results/fresh-new
.venv/bin/python -B -m eval.business_generalization run novel eval/results/novel-new
.venv/bin/python -B -m eval.business_generalization run nextset eval/results/nextset-new
.venv/bin/python -B -m eval.business_generalization run nextwords eval/results/nextwords-new
.venv/bin/python -B -m eval.business_generalization run vista eval/results/vista-new
.venv/bin/python -B -m eval.business_generalization run echoes eval/results/echoes-new
.venv/bin/python -B -m eval.business_generalization run horizon eval/results/horizon-new
.venv/bin/python -B -m eval.business_generalization run alternate_words eval/results/alternate_words-new
.venv/bin/python -B -m eval.business_generalization run skyline eval/results/skyline-new
.venv/bin/python -B -m eval.business_generalization run echoes12 eval/results/echoes12-new
.venv/bin/python -B -m eval.business_generalization run harbor eval/results/harbor-new
.venv/bin/python -B -m eval.business_generalization run harbor_words eval/results/harbor_words-new
.venv/bin/python -B -m eval.business_generalization run reef eval/results/reef-new
.venv/bin/python -B -m eval.business_generalization run reef_words eval/results/reef_words-new
.venv/bin/python -B -m eval.business_generalization run dune eval/results/dune-new
.venv/bin/python -B -m eval.business_generalization run dune_words eval/results/dune_words-new
.venv/bin/python -B -m eval.business_generalization run summit eval/results/summit-new
.venv/bin/python -B -m eval.business_generalization run summit_words eval/results/summit_words-new
.venv/bin/python -B -m eval.business_generalization run grove eval/results/grove-new
.venv/bin/python -B -m eval.business_generalization run grove_words eval/results/grove_words-new
.venv/bin/python -B -m eval.business_generalization run cedar eval/results/cedar-new
.venv/bin/python -B -m eval.business_generalization run cedar_words eval/results/cedar_words-new
.venv/bin/python -B -m eval.business_generalization run maple eval/results/maple-new
.venv/bin/python -B -m eval.business_generalization run maple_words eval/results/maple_words-new
.venv/bin/python -B -m eval.business_generalization run pine eval/results/pine-new
.venv/bin/python -B -m eval.business_generalization run pine_words eval/results/pine_words-new
.venv/bin/python -B -m eval.business_generalization run river eval/results/river-new
.venv/bin/python -B -m eval.business_generalization run river_words eval/results/river_words-new
.venv/bin/python -B -m eval.business_generalization run meadow eval/results/meadow-new
.venv/bin/python -B -m eval.business_generalization run meadow_words eval/results/meadow_words-new
.venv/bin/python -B -m eval.business_generalization run orchard eval/results/orchard-new
.venv/bin/python -B -m eval.business_generalization run orchard_words eval/results/orchard_words-new
```

第十八阶段可单独核对两组题的摘要、抽样顺序和三套数据上的正负对照。若已有运行目录，可用循环中的命令复核成绩并检查第三套数据。

```sh
.venv/bin/python -B -m eval.business_generalization.orchard.check
for group in orchard orchard_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

第十七阶段可单独核对题库摘要、抽样及三套数据的正负对照。若已有生成记录，可继续复核两组成绩和第三套数据的诊断结果。

```sh
.venv/bin/python -B -m eval.business_generalization.meadow.check
for group in meadow meadow_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

第十六阶段可分别检查两批共四组输入摘要、分层抽样和三套数据上的正负对照。已有运行目录时再复核成绩。

```sh
.venv/bin/python -B -m eval.business_generalization.pine.check
.venv/bin/python -B -m eval.business_generalization.river.check
for group in pine pine_words river river_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

第十五阶段可分别检查两批共四组输入摘要、选题顺序及三套数据的正负对照。已有运行目录时，再用循环中的命令复核成绩和第三套数据。

```sh
.venv/bin/python -B -m eval.business_generalization.cedar.check
.venv/bin/python -B -m eval.business_generalization.maple.check
for group in cedar cedar_words maple maple_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

第十四阶段可分别检查两批共四组盲题的抽样、版本、参考结果与语义负例。已有生成记录时可继续复核双快照成绩和第三套数据诊断。

```sh
.venv/bin/python -B -m eval.business_generalization.summit.check
.venv/bin/python -B -m eval.business_generalization.grove.check
for group in summit summit_words grove grove_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

第十三阶段可分别校验两批共四组冻结输入、抽样顺序和三套数据的正负对照。如已有运行目录，可在循环中分别复核双快照成绩和第三套数据诊断。

```sh
.venv/bin/python -B -m eval.business_generalization.reef.check
.venv/bin/python -B -m eval.business_generalization.dune.check
for group in reef reef_words dune dune_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

若只需复核第十二阶段的四组，可以使用上述新建目录或替换为实际运行目录。前两条命令分别核对两批题的冻结输入、抽样及正负对照。循环内依次复算双快照成绩、对已通过的题目追加第三套数据验证。

```sh
.venv/bin/python -B -m eval.business_generalization.skyline.check
.venv/bin/python -B -m eval.business_generalization.harbor.check
for group in skyline echoes12 harbor harbor_words
do
  .venv/bin/python -B -m eval.business_generalization score "$group" "eval/results/$group-new"
  .venv/bin/python -B -m eval.business_generalization.counterexamples "$group" "eval/results/$group-new"
done
```

复核更早阶段时，只运行相应题库的自检和两组复算。例如，复核第十一阶段第二批时，去掉第二批的 `harbor` 自检命令和循环中的 `harbor harbor_words`，再把 `skyline` 和 `echoes12` 分别替换为 `horizon` 和 `alternate_words`。第十一阶段第一批则分别替换为 `vista` 和 `echoes`。第十阶段的两组则分别替换为 `nextset` 和 `nextwords`。

第九阶段归档按题组和阶段保存，其中 `independent` 目录对应 `holdout` 组。可离线重新执行原 SQL 核对双快照分数，复算保留当时的应用校验结论，不会重新调用模型或修正 SQL。

```sh
archive=eval/results/intent-sql-phase9
for phase in phase8 phase9
do
  .venv/bin/python -B -m eval.business_generalization score variants "$archive/variants/$phase"
  .venv/bin/python -B -m eval.business_generalization score holdout "$archive/independent/$phase"
  .venv/bin/python -B -m eval.business_generalization score blind "$archive/blind/$phase"
  .venv/bin/python -B -m eval.business_generalization score unseen "$archive/unseen/$phase"
  .venv/bin/python -B -m eval.business_generalization score reworded "$archive/reworded/$phase"
  .venv/bin/python -B -m eval.business_generalization score fresh "$archive/fresh/$phase"
  .venv/bin/python -B -m eval.business_generalization score novel "$archive/novel/$phase"
done
```

第八阶段的四组复算命令如下。

```sh
archive=eval/results/intent-sql-phase8
for phase in phase7 phase8
do
  .venv/bin/python -B -m eval.business_generalization score variants "$archive/variants/$phase"
  .venv/bin/python -B -m eval.business_generalization score holdout "$archive/independent/$phase"
  .venv/bin/python -B -m eval.business_generalization score blind "$archive/blind/$phase"
  .venv/bin/python -B -m eval.business_generalization score unseen "$archive/unseen/$phase"
done
```

第七阶段归档保留当时的三组成绩。

```sh
for phase in phase6 phase7
do
  .venv/bin/python -B -m eval.business_generalization score variants "eval/results/intent-sql-phase7/variants/$phase"
  .venv/bin/python -B -m eval.business_generalization score holdout "eval/results/intent-sql-phase7/independent/$phase"
  .venv/bin/python -B -m eval.business_generalization score blind "eval/results/intent-sql-phase7/blind/$phase"
done
```

空编码压力测试单列，避免扩大题目分母。运行归档中的 `region_stress.py` 可复核 D26 在同一批数据里同时出现 NULL、空串和普通省份编码的结果。两个缺省值按不同分组处理。


## 第三套反例与单项诊断

`counterexamples` 对已通过的题目再运行一套内存数据，要求三套数据使用相同的列对应关系。只核对当前归档，不调用模型、不改变正式成绩。额外数据自检包含每道新题的语义错误对照。复核正式成绩时用上面的 `score` 命令。

```sh
.venv/bin/python -B -m eval.business_generalization.alternate.isolated
.venv/bin/python -B -m eval.business_generalization.counterexamples fresh eval/results/intent-sql-phase9/fresh/phase9
.venv/bin/python -B -m eval.business_generalization.counterexamples unseen eval/results/intent-sql-phase8/unseen/phase8
.venv/bin/python -B -m eval.business_generalization.counterexamples main eval/results/intent-sql-phase7
.venv/bin/python -B -m eval.business_generalization.counterexamples blind eval/results/intent-sql-phase7/blind/phase7
.venv/bin/python -B -m eval.business_generalization.probes eval/results/intent-sql-phase6 eval/results/intent-sql-phase7
```

最后一条命令专门构造 A62、D20、T64、D63、D64 的最小数据。结果包含对照与扰动后的合成行。该项检查有意让商品当前资料与旧宽表不一致，单列展示，不计入正式正确率。所有组共用同一组模型设置与原有表结构，不能据此推断跨库表现。
