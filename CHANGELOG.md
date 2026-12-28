# CHANGELOG

本项目的所有重要变更记录于此文件。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.3.0] - 2026-12-28

### Added

- 知识图谱支持预览结构差异和受影响的关系，审核 DDL、业务概念和 JOIN 后再发布。
- 知识库新增完整备份核对与空图库恢复、结构版本比较、血缘影响分析、批量补充说明和关联键只读核验。
- 新增本库检索测试、业务问答评估和两批可独立复算的 SQL 测试题。

### Fixed

- 修复连接目标改变后的知识库混用、预览失效后继续发布和多窗口索引更新不及时的问题。
- 修复工单人群筛选遗漏、重复名单导致交易多计、收付款人混淆、无流水账户漏计及分组输出列误判。
- 改进 Hive 订单维度关联、分区范围、去重统计和组内排名。

### Changed

- 命名连接按目标版本隔离。首次重建旧库会保留原库，详情见[升级提示](docs/release-notes/v1.3.0.md)。

## [1.2.2] - 2026-12-14

### Fixed

- 修复会话、连接或权限变更后继续使用旧查询结果、下载链接、历史示例和远程元数据的问题。
- 修复 SQLite 查询限行时的精度变化、SQL 历史错配、重名列丢失和 CSV 导出问题。
- 图谱和血缘写入会在事务内复核目标、关系和写入数量，避免跨库误写、错误覆盖和字段属性丢失。
- 修复 SQL 血缘中跨 Catalog 的同名表混淆、星号展开错位、向量缓存错配和治理版本并发发布冲突。

### Changed

- 旧版仅记录路径的 SQLite 命名连接需复测。活体数据库返回的 `Decimal` 使用 JSON 字符串保留精度。
- 手动保存的混合索引改用单文件原子写入。旧索引可恢复文档和 BM25，向量检索需重建。详见[升级提示](docs/release-notes/v1.2.2.md)。

## [Unreleased] - 2026-11-23（对话式工作台 + 会话记忆）

### Added

- **血缘知识库统一挂载与受控覆盖（2026-11-26）**：标准血缘 JSON 与 SQL 血缘
  解析导入共用目标知识库选择器，可补充到图谱已有 Database，也可新建同时携带
  `id/database_id` 的知识库节点；已有 `DERIVES_TO/DEPENDS_ON` 关系会预先计数并
  要求明确勾选覆盖确认，清理与新写入处于同一原子批次，且保留元数据节点与旧版
  `CONNECTS` 业务关系。目标模式下 ODS/DIM/DWD/DWM/DWS/ADS 自动补建 Layer 并
  统一挂载同一数仓知识库，不再按层拆成多个数据库选项。生成侧 Schema 查询兼容
  `HAS_TABLE/HAS_COLUMN` 与 `CONTAINS` 两套结构，候选表及血缘 notes 均按对话页
  当前选择的知识库过滤，并将 Schema 表 ID 传入局部血缘检索。

- **血缘知识库（2026-11-26，按《方案.md》§1-§13 重构）**：新增
  `core/lineage/` 六模块，把数仓元数据、Hive SQL 血缘解析与 Text2SQL
  上下文串成一条链。**标准血缘 JSON v1.0**：`metadata/layers/domains/
  databases/tables/processes/sql_versions/table_lineage/column_lineage/
  dependency_lineage/parse_issues` 顶层结构，稳定 ID（§3.4，
  `table:{catalog}:{env}:{db}.{tbl}` 等），`core/lineage/template.py`
  内置 ODS/DWD/DWS/ADS 四层模板；**知识图谱构建页**新增「SQL 血缘解析」
  页签（粘贴 Hive 任务 SQL → sqlglot AST 解析，禁正则 §2.2）与标准模板
  下载，Tab1 上传标准血缘 JSON 时自动识别走校验 + 幂等导入；**解析器**
  `HiveSqlLineageParser` 用 `build_scope` 作用域穿透 CTE/子查询，覆盖
  INSERT/CTAS/SELECT、JOIN、CASE/聚合/CAST/窗口、静态/动态分区；分类
  按 §6.5（DIRECT/CAST/AGGREGATION/CONDITIONAL/WINDOW/UDF/CONSTANT/
  EXPRESSION），依赖覆盖 JOIN_KEY/FILTER/HAVING/GROUP_BY/WINDOW_*/
  PARTITION_FILTER；**歧义不猜（§1.3）**：同名字段歧义、SELECT *、UDF
  黑盒只记 `parse_issues` 并置 PARTIAL，绝不生成猜测边；**质量标记**
  SUCCESS/PARTIAL/FAILED + parse_issues（§9.2）；**校验器**
  `LineageValidator` 查 ID 唯一性、引用完整性、partition_key 存在性、
  类型不一致降级 Warning；**导入** `LineageNeo4jLoader` 按 §7.3 顺序
  UNWIND+MERGE 幂等装载（§7.1 七约束 + §7.2 四索引），字段血缘多源拆边
  共用 lineage_group_id，全部写操作包在 `atomic_writes` 原子批次；
  **查询** `LineageQueryRepository`（§8：表/字段上下游、影响范围、
  任务 SQL 版本，深度上限 10）；**生成侧增强**（§13）
  `LineageContextBuilder` 按问题检索局部子图（中文二元组 + 英文小写分词），
  渲染表注释/数据粒度/分区推荐过滤/主键/推荐 JOIN 键/字段加工口径文本块，
  每条事实带 source_type/confidence/verification_status 标注，任何失败
  降级为空串不阻断生成主链路；经 `schema_info['notes']` 注入
  `format_schema_info` 提示词。旧版 `core/graph_builder/` 流水线保留，
  两种 JSON 导入格式并存自动识别。新增 `tests/test_lineage.py` 33 例。

- **活体数据库支持（2026-11-26）**：对话页「目标数据库」下拉新增
  MySQL / Hive / Oracle / OceanBase / openGauss / GoldenDB 六个执行目标，
  与本地 SQLite、Neo4j 库并列可选。新增 `core/live_db/` 包：
  `registry` 集中维护每种库的 SQLAlchemy 方言前缀、解析方言映射
  （OceanBase/GoldenDB→mysql，openGauss→postgres）、默认端口与驱动模块；
  `manager` 按方言惰性建引擎（逐查询短连接、pool_pre_ping），统一执行
  （行数截断语义与 SQLite 路径一致、Decimal/datetime/bytes 转 JSON 安全类型）
  与 Schema 反射（供生成提示词）。连接配置走环境变量
  `LIVE_DB_<KEY>_URL`（整串）或 `_HOST/_PORT/_USER/_PASSWORD/_DATABASE`
  （散件），launcher .env 模板已附说明；未配置时选项仍可选、caption 标注
  「（连接未配置）」、执行返回可操作的配置提示。执行路由：会话 meta 透传
  `db_target="live:<dialect>"`，`SQLGenerator.execute_sql` 据此走外部引擎；
  生成侧 `_parse_dialect` 把品牌方言映射回协议母方言后再做 sqlglot/SQLFluff
  解析与 prompt 切换，未知方言不再打断校验链路。驱动依赖
  PyMySQL/oracledb/PyHive/thrift/psycopg2 已入 requirements.txt 与
  packaging/constraints.txt（懒加载，未配置不触发导入）。

- **夜间模式 + 中英文切换（2026-11-25）**：入口在左下角用户菜单弹窗的
  「偏好设置」区（语言 selectbox + 🌙 夜间模式 checkbox）。偏好持久化到项目根
  `.datatalk_prefs.json`（已加入 .gitignore），重启/刷新后自动恢复。
  架构：新增 `app/user_prefs.py`（load/save/apply_prefs_to_session，损坏回落默认）
  与 `app/i18n.py`（`_t(中文原文)` 以中文为键查 `_EN` 字典，未命中回落中文；
  内部标识如导航键 `active_nav`、会话默认标题「新会话」不翻译、仅译展示）；
  全站约 300 条文案包 `_t()`（侧栏 / 对话页 / 执行历史 / 系统信息 / 知识库 /
  知识图谱构建 / 模型配置 / 语义治理 / 页脚）。暗色通过追加 `DARK_CSS`
  覆盖 `--dt-*` 设计变量 + Streamlit 原生控件（输入框 / 按钮 / selectbox 及其
  body 下 portal 弹层 / chat_input / 代码块 / expander / metric / 上传器）；
  自定义组件全部走 `--dt-*` 变量自动换肤。已知限制：`st.dataframe` 为 canvas
  绘制保持浅色主题。修复：init_session_state 须先于 inject_global_styles
  （原顺序导致偏好文件中的夜间模式在冷启动时不生效）。
- **侧栏品牌区改版（2026-11-25）**：占大块的 128px logo 缩为小标志 +
  「数语 / DataTalk」文字标（横向一排，`_brand_logo_data_uri` 把轨道标志
  内联为 96px data URI 免额外请求），右侧空白不再浪费；整块品牌区仍可点击
  放大展示带「溯算编程」文字的徽标浮层（覆盖按钮几何同步改为 56px 全宽）。
  热区对齐修复：覆盖按钮改用负边距精确重叠品牌区（原 absolute 方案因兄弟关系
  错位只盖住图标条带，点文字无法放大）。
  热区收窄：按需求改为仅小 logo（40px）可点击放大，「数语 / DataTalk」文字标
  不响应。关键是 Streamlit 会给 .stButton 写内联 width（侧栏全宽），样式表
  压不过，须对 .stButton 用 `width: 44px !important` 才收窄热区。
- **暗色细节修复（2026-11-25）**：① 对话输入框——白底其实在
  `.stChatInputContainer`（testid 挂在 textarea 上）与钉底悬浮层
  `.stChatFloatingInputContainer`，连同占位符与发送按钮一并覆盖；
  ② 会话行 ✕ 删除按钮——带 help 提示的按钮 DOM 被 tooltip 元素包裹
  （`.stButton` 非直接父级），原 `.stButton > button` 子选择器从未命中
  （亮色下也是白底默认按钮），改后代选择器 `.stButton button`；
  ③ 当前会话高亮 `.dt-conv-active` 暗色下改深红底浅红字；
  ④ 语言下拉弹层挂在 body portal，选择器去 `.stApp` 限定并压除
  baseweb 高亮项的内联浅色背景。
- **对话式工作台**：UI 由单页 Tab 重构为左侧栏 + 主区对话流（`app/pages/chat.py`）。
  左侧栏含品牌 logo、朱红「新建会话」按钮、搜索框、按今天/最近 7 天/更早分组的
  会话列表（重命名/删除，删除级联清理消息）；主区含页头（会话标题 + 面包屑 +
  目标数据库选择器，按会话记忆选择）、按日期分隔的对话流（用户气泡右对齐，
  助手卡片含步骤/SQL 块/结果表格/👍👎/重新生成/导出 CSV）、空会话欢迎页
  （5 个示例问题一键直达生成）；首问自动生成会话标题（24 字符截断）。
- **会话管理**：`core/conversation/store.py` `ConversationStore`，SQLite 同库独立表
  （`conversations` / `chat_messages`），按调用开连接 + 线程锁；超上限自动裁剪最旧；
  经 `ApplicationContext.conversation_store` 暴露，随上下文 reset/shutdown。
- **多轮对话与长短期记忆**：`core/memory/`——`short_term.py` 按用户消息切轮取
  最近 N 轮窗口；`long_term.py` 每 N 条助手消息触发 LLM 滚动摘要 + 事实抽取
  （JSON 解析，失败静默不影响对话）；`context.py` 组装【长期记忆】+【近期对话】。
  链路注入：`core/chain/prompts.py` 系统提示词新增 conversation_context 规则
  （untrusted 数据，转义 + 限长），`create_sql_generation_messages` /
  `sql_chain` / `core/sql/generator.py` 全链路透传 `conversation_context` 参数
  （提示词预算双分支均含 context 权重）。
- **配置**：`CONVERSATION_MAX_RECORDS`（500）、`MEMORY_SHORT_TERM_TURNS`（10）、
  `MEMORY_LONGTERM_INTERVAL`（4）、`MEMORY_SUMMARY_MAX_CHARS`（600）；
  `env.example` 同步说明。
- **测试**：`tests/test_conversation_memory.py` 15 用例（会话存储 + 长短期记忆）。

### Changed

- **侧栏布局（Kimi 网页版）**：三段式冻结——顶部「初始化系统 + 新建会话 + 搜索」与
  底部用户块始终可见（flex 列 + 中部 overflow 滚动），中部会话列表独立滚动；
  左下角用户块为整块可点击卡片，点击后在用户块上方弹出菜单（系统状态 / 功能导航 /
  关于我们）；菜单为绝对定位浮层卡片——白底圆角阴影、悬浮在用户块上方、
  不占布局不顶走用户按钮，限高 42vh 内部滚动、收进顶部冻结区下方，点导航项自动收起；
  会话条目去掉 emoji 前缀，每行悬停 ✕ 两步确认删除（不再只藏在「会话操作」里）。
- **导航路由**：`app.py` 改为路由式分发，侧栏功能导航五项——SQL 对话 /
  知识库管理 / 知识图谱构建 / 执行历史 / 系统信息；原侧栏知识库管理职能迁入
  独立页 `app/pages/knowledge_management.py`。
- **执行历史页**（`app/pages/history.py`）：改读持久化历史，新增「在对话中打开」
  （回填新会话并跳转 SQL 对话页）。
- **样式**：`app/styles.py` 重写为工作台视觉（朱红 `--dt-accent: #E0492F` +
  暖白纸面 `#FBFAF7`），`.dt-user-bubble` / `.dt-sql-card` / `.dt-result-card` 等。
- **系统信息页**：补充「执行目标：SQLite 业务库」caption；侧栏系统状态块补回
  「存储：Neo4j/SQLite 双模式」。
- **修复误创建会话（2026-11-25）**：「新建会话」改为点击当次原子创建
  （原延迟标志跨 rerun、连点会建两个），并加 600ms 防抖；渲染期不再隐式建会话——
  `_ensure_conversation` 拆为无副作用的 `_active_conversation_id` +
  `_create_conversation`，当前会话被删/失效（含他标签页删除、超上限裁剪）时
  回到欢迎页而不是凭空新建；发送消息、点示例问题仍是合法的创建时机。
- **侧栏精简（2026-11-25）**：移除「会话操作」expander（重命名入口）——删除已
  由每行 ✕ 两步确认覆盖，重命名由首问自动生成标题覆盖，入口冗余。
- **侧栏布局微调（2026-11-25）**：消除 Streamlit 侧栏默认上下 96px 内边距——
  品牌 logo 贴顶、底部用户块贴底（`stSidebarUserContent` padding 收紧为
  4px 24px）；功能导航五项加图标（💬 SQL 对话 / 📚 知识库管理 /
  🔗 知识图谱构建 / 🕘 执行历史 / ⚙️ 系统信息），当前项仍为 ● 前缀。
- **商标点击放大（2026-11-25）**：修复 logo 放大失效——Streamlit 原生全屏
  按钮须悬停才出现、且挂在图片右上角外侧（悬停移过去即消失），侧栏内几乎
  点不到；改为整块 logo 可点击：透明按钮负边距盖在 logo 上，点击弹出
  全屏暗色遮罩 + 居中大图，点任意处关闭。遮罩与卡片用
  `100vw/100vh`（侧栏祖先带 transform，fixed 的 inset 会被约束在侧栏内）；
  大图直接居中于遮罩之上，无白底卡片。
- **商标图替换（2026-11-25）**：侧栏默认展示无文字的蓝色数字轨道标志
  （`assets/logo_mark.png`，128px），点击放大后展示带「溯算编程」文字的徽标
  （`assets/logo_badge.png`）；两张图已修剪透明边距，覆盖层尺寸同步调整
  （128×125，负边距 -125px - 0.8rem）。原 `assets/logo.png` 保留未删。
- **用户菜单浮层（2026-11-24 修订）**：弹窗内系统状态由 5 行压缩为 1 行
  「系统就绪/存在未就绪组件」（Embedding / Few-Shot / 存储模式等细节移至
  系统信息页「数据库配置」块展示）；浮层不再收进顶部冻结区下方，弹出时覆盖
  整个侧栏（标准弹窗行为），高度上限放宽为 `calc(100vh - 130px)`、
  内部滚动——小窗口下全部导航项可直接点达，不再被遮挡。
- **整体样式审查（2026-11-24）**：全部五个页面统一 `dt-header` 页头
  （`render_page_header(title, crumb)`，`app/styles.py` 提供），节标题降为四级，
  与页头拉开层级；知识库管理页「导出 / 下载模板」由整宽按钮改紧凑小按钮；
  欢迎卡上移 10vh 视觉居中；文件上传器蓝色 dropzone 收进暖色主题；
  对话页 👍/👎 改窄列、执行/重新生成占宽列；页脚版本号改读 `APP_VERSION`
  （原硬编码 v1.0）并统一 `.dt-footer` 样式；对话页「执行目标」caption 随
  所选数据库动态显示，默认名提取为 `BUSINESS_DB_NAME`（config）。
- **样式表清理**：删除死代码（`.dt-user-block` 系列、`.dt-chip-row`、kg 页无样式的
  hero/badge 标记、弹窗 caret）；合并重复的 `primary:hover` 规则；
  侧栏按钮基线规则归拢到「侧栏控件基线」一节；色板补 `--dt-ok/--dt-bad` 变量。
- **杂项**：助手头像外链（dicebear）改本地 emoji，离线零外部请求；
  清理 `chat.py` 未使用的 `Optional` / `SQL_QUERY_MAX_ROWS` 导入。
- **测试适配**：AppTest 启动预设 `active_nav="系统信息"`（模型配置面板所在页）与
  `user_menu_open=True`（系统状态文案在用户弹窗菜单内）；
  架构守护入口 `app.pages.chat.show_chat` 与 CSS 断言 `.dt-user-bubble`。

### Removed

- `app/pages/sql_generation.py`（由 `app/pages/chat.py` 对话工作台取代）。

### Fixed

- **血缘解析器规则增强（2026-11-26）**：支持同脚本 `CREATE TABLE` 元数据 DDL
  （含 COMMENT / NOT NULL / PARTITIONED BY / STORED AS），注册表与字段节点并
  沉淀为 schema 供同脚本后续 INSERT 目标对齐与未限定字段消歧；列在列列表与
  PARTITIONED BY 重复出现时去重并标记分区键；修复静态分区 + 已知 schema 时
  目标列对齐误把分区列计入位置的偏移 bug（静态分区列剔除、动态分区列追加到
  列尾）；INSERT 目标 schema 未知时 issue 提示新增「附目标表 CREATE TABLE
  DDL」指引。

  第二轮增强（真实 35 语句全链路脚本驱动）：新增 `CREATE DATABASE`（注册库
  节点）、`SET` 会话配置（SUCCESS 无边）、`UNION ALL` 多分支 INSERT（拉链表
  形态，分支独立作用域、共用目标对齐、边 ID 带分支序号保证唯一、表级血缘按
  源表去重）；修复窗口函数 `partition_by` 为列表导致 `'list' object has no
  attribute 'find_all'` 崩溃（依赖发射兼容列表逐项展开）；修复 CTE 作用域
  继承兄弟 CTE 导致同名列误判歧义——未限定字段仅在当前 SELECT 实际
  FROM/JOIN 的源中解析（注意 sqlglot 的 FROM 参数键为 `from_`）；PARTITIONED
  BY 独有的分区列补登记为字段节点（含类型/分区标记），消除校验误报。解析
  失败时清空上一次解析结果，不再残留过期数据。真实脚本验证：35/35 SUCCESS、
  零 issue、104 条字段血缘 / 22 条表级血缘 / 49 条依赖、引用校验零错误。


## [Unreleased] - 2026-11-20（开源协议 Apache 2.0）

### Added

- **开源许可证 Apache 2.0**：新增 `LICENSE`（Apache License 2.0 全文，Copyright 2026 溯算编程）
  与 `NOTICE`（第三方归属：Fluent UI System Icons MIT 全文 + Python 依赖各自许可说明）；
  README 许可证章节由"待定"改为 Apache 2.0 并链接 LICENSE/NOTICE。内置 Fluent Color 图标资产
  仍适用其原始 Microsoft Fluent UI MIT 许可（第三方资产，已在 README/NOTICE 注明）。

## [Unreleased] - 2026-11-20（MySQL → SQLite 存储迁移）

### Changed

- **存储后端 MySQL → SQLite**：`core/history/sqlite_client.py` `SQLiteClient` 成为唯一
  应用存储客户端（`ApplicationContext.db_client`）；单文件嵌入式库 `data/text2sql.db`
  （`SQLITE_PATH` 可配），6 应用表与 8 业务表同库。首次连接幂等建表 + 治理列迁移 +
  原子种子加载（历史 50 行 / 业务 30 行；`PRAGMA user_version` 完成门防已初始化库重放）。
  文件库 NullPool、`:memory:` StaticPool + per-client RLock；每连接 `PRAGMA foreign_keys=ON`。
- **默认方言 mysql → sqlite**：`SQL_DIALECT` 默认 sqlite；生成方言仍由 Neo4j
  `Database.db_type` 驱动（多 dialect 生成保留），执行目标为 SQLite 业务库。
- **超时机制**：SQLite 无 `MAX_EXECUTION_TIME` hint；`execute_query_limited` 改用
  `threading.Timer` + `Connection.interrupt` 看门狗（保留 `SQL_QUERY_TIMEOUT_MS` 预算，
  仅精确匹配 `interrupted` 才转超时异常）。
- **安全边界**：`get_table_schema`/`get_column_schema` 仅返回业务表
  （sqlite_master/PRAGMA，大小写归一）；6 应用表全部进入 `SQL_BLOCKED_TABLES` 黑名单，
  无条件生效（独立于 `SQL_SCOPE_ENFORCEMENT` 开关）。
- **few-shot 按方言过滤**：按当前生成方言筛选历史示例；新行 `sql_dialect` 默认 sqlite，
  迁移保留的 50 行 mysql 旧历史不注入 SQLite 提示。
- **KG 活体抽取改 SQLite**：`live_db_extractor` 仅支持 sqlite（原生反射，排除 6 应用表，
  声明外键优先于启发式推断）；kg_builder 活体构建页改填 SQLite 文件路径；
  Neo4j `Database` 节点 `db_type` 更新为 sqlite（如实反映配置库）。
- **UI 文案**：侧栏/系统信息存储状态与统计 MySQL→SQLite（文件路径/表数/历史数）；
  治理面板注明语义治理仅支持 MySQL（SQLite 模式不可用）。
- **配置/artifacts/文档同步**：config `MYSQL_*`→`SQLITE_PATH`；`env.example`、
  `schema.sql`（镜像 seed_history.sql 的 SQLite DDL）、`requirements.txt`、
  README 架构/环境/存储/测试章节基于实际代码更新。
- 治理（语义治理 + EXPLAIN 预检）保持 **mysql-only 休眠**：内核与闸门未扩展，
  SQLite 模式下不可启用；治理路径测试显式使用 mysql dialect。

### Removed

- `core/history/mysql_client.py`（`MySQLClient`）与 `mysql-connector-python` 依赖
  （SQLAlchemy 保留，SQLite 经其访问）；KG 活体抽取的 MySQL 分支
  （`mysql+mysqlconnector` URI / INFORMATION_SCHEMA 查询）。
- MySQL 专属测试（SQLite 侧覆盖已在 `test_sqlite_client.py` 等存在）：
  `test_regressions.py` 的 `stream_results` 流式截断测试；`tests/sql/test_preflight.py`
  的 4 个 `MySQLClient` EXPLAIN 适配器测试（hinted EXPLAIN / timeout 校验 /
  非 SELECT 拒绝 / 连接 invalidate）；`test_sqlite_client.py` 的签名 parity 测试
  （parity 使命随 MySQLClient 移除结束；墙钟 deadline 属性断言保留并入 explain 测试）；
  `test_graph_builder.py` 的 MySQL 活体抽取路径测试（活体抽取已 SQLite-only，
  不支持方言拒绝测试扩展覆盖 mysql）。
  另 3 个 `test_regressions.py` MySQL 内部测试**适配**为 SQLiteClient（迁移幂等 /
  并发重复容忍 / connect 迁移时序），断言语义不变。

### Added

- `scripts/migrate_mysql_to_sqlite.py` 一次性迁移脚本（源 MySQL 只读 introspect →
  种子，逐表行数对账；历史工具，重跑需手工安装 mysql-connector-python）与
  `data/seed_business.sql` / `data/seed_history.sql` 部署种子。
- `tests/test_sqlite_client.py`（DDL/种子门控/schema 迁移/看门狗/治理往返）、
  `tests/test_migration_reconciliation.py`（迁移对账）、
  `tests/test_sqlite_execution_security.py`（应用表禁查边界）、
  `tests/test_few_shot_dialect_filter.py`（方言过滤）。

### Verified

- 全量回归：`1067 passed, 9 skipped, 0 failed`
  （`.venv/bin/python -m pytest tests -q`，Python 3.12.10；基线 1074 passed / 9 skipped，
  差值 7 = 上述移除的 MySQL 专属测试数）。
- `.venv/bin/python -m ruff check .` 零告警（ruff 0.15.20）。
- 依赖核查：mysql import 阻断器下 `core.app_context` / `core.graph_builder.main` /
  `app.pages.kg_builder` 导入全部通过；代码零活
  `mysql_client`/`MySQLClient`/`mysql+mysqlconnector`/`MYSQL_` 引用
  （治理内核方言字符串、历史 CHANGELOG/文档、一次性迁移脚本除外）。

## [Unreleased] - 2026-11-19

### Removed

- **Neon/Qwen 旧实验链整组删除**（主链路零引用）：`app_neon.py`、
  `core/llm/qwen_generator.py`（`core/llm/` 整目录）、
  `core/knowledge/neon_knowledge.py`、`tests/test_neon_text2sql.py`、
  `tests/test_llm_integration.py`。
  `NEON_DB_URL` 环境变量保留：仍有活消费者
  `core/sql/field_validator.py` 的 `__main__` 手动演示。
- **core 层 28 个零引用死方法/死函数**（含 3 个传递性孤儿方法）、
  3 个只赋值从未读取的属性、2 处死存储（`node_index`、`self.linter`），
  以及 Neo4j async driver 残留（`execute_query_async` 及其初始化/teardown）。
  清单见设计文档 §5.2；删除前逐名 grep 确认含测试在内零引用。
- **过时项目全景页** `docs/project_overview.html`（早于 v1.4；
  README 重写后为唯一权威文档）。
- **停止跟踪运行时产物**：`logs/` 下 2 个日志、`.idea/` 下 6 个文件、
  `llm_test_report.json`（`git rm --cached`，本地文件保留，均已被 .gitignore 覆盖）。

### Changed

- **UI 分层**：`app.py` 由 1492 行收敛为 110 行薄入口
  （页面配置 → 样式/状态 → 侧栏 → 4 Tab 分发 → footer）；
  新增 `app/styles.py`、`app/state.py`、`app/bootstrap.py`、`app/sidebar.py`、
  `app/model_config.py` 与 `app/pages/sql_generation.py`、`app/pages/history.py`、
  `app/pages/system_info.py`。纯搬运 + 最小胶水：widget key、session state key、
  渲染顺序、CSS 全部保持不变。
- **README 基于实际代码重写**：新增架构章节（分层图、逐包目录树、
  自然语言查询数据流）；环境说明改为"在 Python 3.12 上开发验证"、
  部署示例版本中性（`PYTHON_BIN=/path/to/python3`），删除未核实的
  "Python 3.9+" 最低版本声明；功能/配置/测试描述与代码对齐
  （默认 LLM 模型 `gemma4:E4B`、治理面板 16 项可编辑配置等）。
  版本号保持 v1.4（housekeeping，不 bump）。

### Added

- `pyproject.toml`：ruff 门禁（target py312、line-length 100、
  select E4/E7/E9/F，排除 python_deps/.venv/data/logs）+
  `[tool.pytest.ini_options] testpaths=["tests"]`。
- `tests/test_architecture.py`：4 项架构守护测试
  （app.py 薄入口行数上限、UI 模块入口函数可调用、app/ 无循环 import、
  自定义 CSS 注入生效）。

### Security

- **`.env` 停止跟踪**（`git rm --cached`；曾含 4 处 PASSWORD/API_KEY，远程为 GitHub）。
  停止跟踪不会清除 git 历史中的凭据：**建议轮换相关凭据**；
  历史清除（filter-repo/BFG）属破坏性操作，不在本次范围，须用户另行批准。

### Verified

- 全量回归：`938 passed, 14 skipped, 0 failed`
  （`.venv/bin/python -m pytest tests -q`，Python 3.12.10）。
- `.venv/bin/python -m ruff check .` 零告警（ruff 0.15.20）。

## [Unreleased] - 2026-10-29

### Fixed

- **图谱状态页"关系边"恒为 0**（`app/pages/kg_builder.py`）
  统计 Cypher 只匹配 `[r:CONNECTS]` 一种关系类型，而实际装载产生的是
  `HAS_TABLE` / `HAS_COLUMN`，导致关系边计数永远显示 0。
  修复：改为统计所有关系类型 `()-[r]->()`。

### Docs

- README 新增"功能展示"小节：自然语言查询全链路、查询输入、执行历史、
  知识图谱构建、Neo4j 图谱状态、系统信息共 6 张真实运行截图
  （`docs/screenshots/`）。

## [Unreleased] - 2026-10-25

### Fixed

- **模型配置面板：连续保存静默丢失用户输入**（`app.py` `_reseed_model_widgets`）
  上一次保存/恢复成功后设置的 reseed 标记，会在下一次保存按钮触发的 rerun 里
  先清掉 `cfg_llm_model` 再用旧配置重新播种，导致用户新输入的模型名被静默丢弃、
  界面却显示保存成功（连续第二次保存永远写回旧值）。
  修复：保存/恢复按钮触发的本轮 rerun 不清除控件状态，标记留到下一轮消费。

- **检索元数据缺少 `database_id`，按库过滤后零命中**
  （`core/app_context.py` `_populate_retriever` / `_load_knowledge_from_neo4j`，
  `core/sql/generator.py` `create_sql_generator`）
  索引元数据未携带 `database_id`，检索过滤后无任何命中。已在所有索引入口补齐。

- **MySQL 管理表不会自动创建，新库指向即全线瘫痪**
  （`core/history/mysql_client.py` 新增 `_ensure_management_tables`）
  代码中原本没有任何建表语句，6 张管理表依赖手工执行 `schema.sql`。
  现改为连接验证成功后幂等自动创建（`CREATE TABLE IF NOT EXISTS`），
  随后照常执行治理列迁移。首次指向新数据库（如 `business_db`）开箱可用。

### Changed

- **默认 LLM 模型**：`gemma3:e4b` → `gemma4:E4B`
  （`config.py` 环境变量兜底值、`core/provider_catalog.py` ollama 提供商推荐模型）。
  旧默认值在本地 ollama 不存在，导致 `OllamaEndpointNotFoundError`。

- **测试断言同步**：`tests/test_comprehensive.py` 的 `MYSQL_DATABASE`
  断言由 `text2sql_db` 更新为 `business_db`。

### Environment（配置与数据，非代码）

- `.env`：`LLM_MODEL=gemma4:E4B`、`MYSQL_HOST=127.0.0.1`、`MYSQL_DATABASE=business_db`。
  - `MYSQL_HOST` 改 `127.0.0.1`：本机 MySQL 运行在 Docker 容器中，`localhost`
    连接经 NAT 回环被识别为 `root'@'192.168.97.1`，触发 Access denied。
  - `MYSQL_DATABASE` 改 `business_db`：应用单一 MySQL 连接同时承担业务执行与
    历史存储，原指向的 `text2sql_db` 只有管理表，业务 SQL 执行必然失败。

- **Neo4j 知识图谱库名统一**：`legacy_db` → `business_db`（Database 节点 name 属性，
  全图扫描确认无残留；101 节点 / 100 边无损）。

- **历史记录迁移**：`text2sql_db.sql_generation_history` 的 39 条记录迁入
  `business_db`（含 4 月旧记录），未丢失。

### Verified

- 全量回归：`934 passed, 16 skipped`。
- MySQL 真实集成测试（`TEXT2SQL_RUN_DB_TESTS=1`）：6 个全绿，
  跑后 `table_schema`/`column_schema`/`sql_generation_history` 零测试残留。
- 端到端：检索（命中 risk_blacklist）→ SQL 生成 → 执行 → 历史回写，
  在干净图谱 + 新配置下全链路通过。

### Fixed（本轮补充）

- `fix(mysql)`：`table_schema` 建表 DDL 缺失 `properties` 列，
  新增幂等迁移 `_migrate_table_schema()` 为旧库补列；
  `upsert_table_schema` 失败时不再静默返回 True（`raise_on_error=True`）。
- `fix(mysql)`：其余 4 处 `execute_update` 失败静默写法统一改 `raise_on_error=True`
  （`upsert_column_schema`、`update_sql_execution`、`save_feedback`×2、
  `generator.fix_sql` 历史更新），写失败立即显式报错。
- `feat(ui)`：侧栏品牌 logo 换新（`assets/logo.png` 缩至 480 宽，
  `assets/logo_icon.png` 由新图徽标区重裁 128×128 页签图标，
  `assets/logo_full.png` 保留全分辨率原图）；
  透明底（RGBA）处理，侧栏白底正常融合；
  logo 点击放大全屏、再点击缩小（components.html 同源 iframe
  内通过 frameElement 撑满视口实现，全屏态用全分辨率图）。
- `fix(ui)`：侧栏知识库统计 Cypher 把关系与节点行做笛卡尔积
  （`OPTIONAL MATCH ()-[r]-()` 未绑定节点），显示值 = 节点数 × 关系数；
  改为 `OPTIONAL MATCH (n)-[r]-()` + `count(DISTINCT r)`，
  真实 101 节点 / 100 关系不再显示为 20200。
- `feat(ui)`：图标体系从 emoji 升级为 Fluent Color 内联 SVG
  （新增 `app/ui_icons.py`，19 个图标，MIT 协议，零外部请求，
  https://github.com/microsoft/fluentui-system-icons ，
  微软 Fluent UI 彩色圆角风格，经 Iconify 抓取 24px 版本）；
  彩色固定配色，不再继承文本色；
  节标题 / 侧栏状态行换 SVG 图标（UIkit iconnav 的等距排列风格），
  按钮、页签、反馈消息去除装饰 emoji；kg_builder hero 徽章同步换图标。
- `test(mysql)`：集成测试连接串改读 `config`，
  自带夹具播种/清理，不再硬编码 `localhost`/`text2sql_db`。
