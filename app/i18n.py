"""中英双语切换。

用法：`_t("中文原文")` 按当前语言返回译文；英文模式下未收录的文案回落中文。
带插值的文案用 `_t("模板 {x}").format(x=...)`，模板串即字典键。
导航键（active_nav）等内部标识保持中文不变，仅翻译展示标签。
"""
import streamlit as st

SUPPORTED_LANGS = {"zh": "中文", "en": "English"}
DEFAULT_LANG = "zh"


def current_lang() -> str:
    lang = st.session_state.get("ui_lang")
    return lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


def set_lang(lang: str) -> None:
    st.session_state.ui_lang = lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


def _t(text: str) -> str:
    """按当前语言翻译文案；未知文案原样返回（便于逐步补全）。"""
    if current_lang() == "zh":
        return text
    return _EN.get(text, text)


# ==================== 英文文案表（键 = 中文原文/模板） ====================
_EN: dict[str, str] = {
    # ---------- 页脚 ----------
    "数语 DataTalk v{version} ｜ 基于本地知识库的 SQL 智能生成系统 ｜ © 2026 溯算编程":
        "Shuyu DataTalk v{version} ｜ SQL generation powered by a local knowledge base ｜ © 2026 Susuan Programming",

    # ---------- 侧边栏 ----------
    "发现新版本 v{latest}（当前 v{APP_VERSION}）":
        "New version v{latest} available (current v{APP_VERSION})",
    "下载更新": "Download Update",
    "关闭": "Dismiss",
    "重新初始化系统": "Reinitialize System",
    "系统状态已重置，正在重新初始化...":
        "System state reset, reinitializing...",
    "初始化系统": "Initialize System",
    "正在初始化系统...": "Initializing system...",
    "初始化失败，请检查配置": "Initialization failed, please check the configuration",
    "会话存储不可用": "Conversation store unavailable",
    "暂无会话，点击上方「新建会话」开始":
        "No conversations yet — click \"New Conversation\" above to start",
    "今天": "Today",
    "昨天": "Yesterday",
    "最近 7 天": "Last 7 Days",
    "更早": "Earlier",
    "新会话": "New Conversation",
    "删除「{title}」？": "Delete \"{title}\"?",
    "删除": "Delete",
    "删除会话": "Delete Conversation",
    "确认删除": "Confirm Delete",
    "此操作不可撤销": "This action cannot be undone.",
    "取消": "Cancel",
    "删除该会话": "Delete this conversation",
    "系统未初始化": "System not initialized",
    "系统就绪": "System ready",
    "存在未就绪组件": "Some components not ready",
    "功能导航": "Navigation",
    "关于我们": "About",
    "赞助": "Sponsor",
    "合作": "Collaborate",
    "关闭弹窗": "Close dialog",
    "微信收款码": "WeChat Pay QR code",
    "支付宝收款码": "Alipay QR code",
    "用微信扫一扫赞助": "Scan with WeChat to sponsor",
    "用支付宝扫一扫赞助": "Scan with Alipay to sponsor",
    "作者微信二维码": "Author’s WeChat QR code",
    "QQ群二维码": "QQ group QR code",
    "用微信扫一扫添加作者": "Scan with WeChat to add the author",
    "用 QQ 扫一扫加入群聊": "Scan with QQ to join the group",
    "数语 · AI 数据智能助手": "Shuyu · AI Data Intelligence Assistant",
    "出品 · 溯算编程": "Crafted by Susuan Programming",
    "© 2026 溯算编程": "© 2026 Susuan Programming",
    "＋ 新建会话": "＋ New Conversation",
    "搜索会话": "Search conversations",
    "🔍  搜索会话": "🔍  Search conversations",
    "偏好设置": "Preferences",
    "夜间模式": "Dark mode",
    "语言 / Language": "Language / 语言",

    # ---------- 数据库配置管理 ----------
    "数据库配置管理": "Database Connections",
    "系统设置": "Settings",
    "管理知识图谱构建所需的数据库连接；仅保存且测试通过的连接会出现在活体数据库构建页。":
        "Manage database connections for knowledge graph building. Only saved connections that passed the test appear in live database building.",
    "读取数据库配置失败：{err}": "Failed to read database configuration: {err}",
    "＋ 新增数据库配置": "＋ New Database Connection",
    "已测试": "Tested",
    "未测试": "Untested",
    "数据库配置": "Database Connection",
    "＋ 新增数据库": "＋ Add Database",
    "所选数据库配置已不存在，请重新选择": "The selected connection no longer exists; please select another",
    "配置名称": "Connection Name",
    "例如：生产订单库": "e.g. Production Orders",
    "主机地址": "Host",
    "端口": "Port",
    "数据库名": "Database Name",
    "Schema（可选）": "Schema (optional)",
    "用户名": "Username",
    "密码": "Password",
    "连接参数不变时，留空沿用已保存密码": "Leave blank to keep the password only if the connection is unchanged",
    "连接参数已更改。已清空上次输入的密码，请核对目标并重新输入。":
        "Connection settings changed. The previous password input was cleared. Check the destination and re-enter the password.",
    "其他窗口已更改此连接。已重新加载，请核对后再操作。":
        "Another window changed this connection. Check the reloaded settings before continuing.",
    "连接测试已通过": "Connection test passed",
    "尚未测试通过，或连接参数已变更": "Not tested, or connection settings have changed",
    "测试连接": "Test Connection",
    "保存配置": "Save Connection",
    "正在测试数据库连接...": "Testing database connection...",
    "连接测试通过，可用于构建知识图谱": "Connection test passed; ready for knowledge graph building",
    "连接测试通过，请保存配置后用于知识图谱构建": "Connection test passed; save it to enable knowledge graph building",
    "连接测试失败：{err}": "Connection test failed: {err}",
    "配置已保存，可在活体数据库构建中选择": "Connection saved and ready for live database building",
    "配置已保存，请先通过连接测试": "Connection saved; please pass the connection test",
    "保存数据库配置失败：{err}": "Failed to save database connection: {err}",

    # ---------- 导航 ----------
    "SQL 对话": "SQL Chat",
    "知识库管理": "Knowledge Base",
    "知识图谱构建": "Knowledge Graph",
    "执行历史": "Execution History",
    "系统信息": "System Info",

    # ---------- 对话页 ----------
    "查询所有用户": "List all users",
    "查询订单数量": "Count all orders",
    "查询金额最大的订单": "Find the highest-value order",
    "统计每个用户订单数": "Count orders per user",
    "查询最近的订单": "Show the most recent orders",
    "已根据你的需求生成 SQL，可执行查看结果。":
        "SQL generated based on your request. Run it to see the results.",
    "生成失败": "Generation failed",
    "⏳ 正在执行 SQL...": "⏳ Executing SQL...",
    "最后一条消息不是助手回复，无法重新生成":
        "The last message is not an assistant reply and cannot be regenerated",
    "未找到对应的用户问题": "No matching user question found",
    "正在重新生成...": "Regenerating...",
    "重新生成未成功，已保留原回复。": "Regeneration failed. The previous answer is still available.",
    "会话已更新，未替换原回复。": "This conversation changed. The previous answer was kept.",
    "当前会话正在生成回复，请稍后再试。": "A reply is in progress in this conversation. Try again shortly.",
    "会话或目标数据库已更改，请核对后重新提问。":
        "The conversation or database changed. Check your selection and ask again.",
    "原知识库不可用，请重新选择。": "The original knowledge base is unavailable. Select another one.",
    "请切回原数据库后重新生成。": "Switch back to the original database to regenerate.",
    "请切回原数据库后执行 SQL。": "Switch back to the original database to run this SQL.",
    "消息或目标数据库已更改，请刷新后重试。":
        "The message or database changed. Refresh and try again.",
    "SQL 校验未通过，无法执行。": "SQL validation failed. Execution is disabled.",
    "SQL 尚未通过校验，无法执行。": "SQL has not been validated. Execution is disabled.",
    "校验失败": "Validation failed",
    "无法确认原执行目标或会话，请选择目标后重新生成。":
        "Original target or session unavailable. Select a target and regenerate.",
    "加载更早的消息": "Load earlier messages",
    "开始一段新的数据对话": "Start a new data conversation",
    "描述查询需求生成 SQL，或选择下方示例开始。":
        "Describe a query to generate SQL, or start with an example below.",
    "正在生成 SQL...": "Generating SQL...",
    "SQL 助手": "SQL Assistant",
    "✓ 理解需求　✓ 匹配表结构　✓ 生成 SQL":
        "✓ Understood ✓ Schema matched ✓ SQL generated",
    "解读": "Interpretation",
    "● 执行成功": "● Success",
    "● 执行失败": "● Failed",
    "📋 查询结果　{status}　{meta}":
        "📋 Results　{status}　{meta}",
    "{rows} 行 · {duration:.2f} s": "{rows} rows · {duration:.2f} s",
    "执行失败": "Execution failed",
    "▶ 执行 SQL": "▶ Run SQL",
    "↻ 重新生成": "↻ Regenerate",
    "⬇ 导出 CSV": "⬇ Export CSV",
    "查询结果已截断，页面和 CSV 仅包含前 {rows} 行。":
        "Results were truncated. The table and CSV contain only the first {rows} rows.",
    "系统未初始化，请先在侧边栏完成初始化":
        "System not initialized — please initialize from the sidebar first",
    "目标数据库": "Target Database",
    "目标知识库": "Target Knowledge Base",
    "服务端配置": "Server configuration",
    "不直连（使用知识库）": "Use the knowledge base",
    "原活体连接不可用，请重新选择": "The previous live connection is unavailable. Choose another target.",
    "问询、SQL 生成与优化将使用实时表结构": "Questions, SQL generation and optimization use the live schema.",
    "前往数据库配置管理": "Open Database Configuration",
    "请选择可用的活体数据库或知识库": "Choose an available live database or knowledge base.",
    "当前活体目标仅用于问询、生成和优化 SQL":
        "This live target supports questions, SQL generation and SQL optimization.",
    "暂无可用知识库": "No knowledge bases available",
    "前往知识图谱构建": "Go to Knowledge Graph Builder",
    "表结构来自知识库 {name}，查询在本地 SQLite 执行。":
        "Schema from {name}. Queries run on local SQLite.",
    "　✓ 通过校验": " ✓ Validation passed",
    "（连接未配置）": " (connection not configured)",
    "继续提问，或描述你的数据查询需求…":
        "Ask a follow-up or describe your data query...",
    "系统尚未就绪，请稍后重试": "System not ready yet, please try again shortly",
    "生成失败：{err}": "Generation failed: {err}",

    # ---------- 执行历史 ----------
    "历史记录": "History",
    "历史记录未删除，请刷新后重试。": "The record was not deleted. Refresh and try again.",
    "历史记录已变化，请重新提取 JOIN 关系。": "The record changed. Extract the joins again.",
    "历史记录已变化，请刷新后重试。": "The history record changed. Refresh and try again.",
    "页码": "Page",
    "无法确认原知识库或 SQL 校验未通过，未增强图谱。": "The original knowledge base could not be verified or SQL validation failed. The graph was left unchanged.",
    "无法在原知识库确认 JOIN 关系，请核对表和字段后重试。": "The join could not be verified in the original knowledge base. Check the tables and columns and try again.",
    "本次配置已生效，但保存到本机失败。重启后将使用原配置，请检查配置内容和写入权限后重试。":
        "Settings applied for this session only. Saving failed. Check the values and write permissions before retrying.",
    "暂无历史记录，去「SQL 对话」生成第一条 SQL 吧！":
        "No history yet — generate your first SQL in \"SQL Chat\"!",
    "总记录数": "Total Records",
    "执行成功": "Successful",
    "待执行": "Pending",
    "**{no}.** {title}　`{status}`": "**{no}.** {title} `{status}`",
    "**查询:** `{query}`": "**Query:** `{query}`",
    "在对话中打开": "Open in Chat",
    "提取&增强": "Extract & Enhance",
    "（来自执行历史）": "(from Execution History)",
    "提取到 {n} 个 JOIN 关系：": "Extracted {n} JOIN relationship(s):",
    "确认增强到知识图谱": "Confirm Enhance to Knowledge Graph",
    "增强完成：更新 {u} 条，新建 {c} 条关系":
        "Enhancement done: {u} updated, {c} new relationship(s)",
    "Neo4j 未连接，无法增强": "Neo4j not connected, cannot enhance",

    # ---------- 系统信息 ----------
    "系统": "System",
    "保存后自动写入本机配置文件（.env），重启不丢失。":
        "Saved to the local config file (.env); persists across restarts.",
    "保存后本次会话内生效；开发态配置不落盘（重启后回到根 .env，开发者请自管根 .env）。":
        "Applies to this session only; dev-mode config is not persisted (restarts revert to root .env).",
    "**首次运行引导**：当前模型配置尚不可用。请在下方「模型配置」面板完成配置，{note}":
        "**First-run Setup**: The current model configuration is unavailable. Please complete it in the \"Model Configuration\" panel below. {note}",
    "- **本地 Ollama（无需 API Key）**：安装并启动 Ollama，然后拉取两个模型：`ollama pull gemma4:E4B`（LLM）与 `ollama pull bge-m3:latest`（Embedding）。":
        "- **Local Ollama (no API Key)**: Install and start Ollama, then pull two models: `ollama pull gemma4:E4B` (LLM) and `ollama pull bge-m3:latest` (Embedding).",
    "- **云端 API**：选择云端提供商并填写 API Key；Embedding 建议配 DashScope `text-embedding-v3`（可与 LLM 使用同一 Key）。":
        "- **Cloud API**: Pick a cloud provider and enter an API Key; for Embedding, DashScope `text-embedding-v3` is recommended (the same Key as the LLM works).",
    "- 未配置可用 Embedding 时，检索回退为 TF-IDF（降级模式，语义检索质量下降）。":
        "- Without a working Embedding, retrieval falls back to TF-IDF (degraded semantic quality).",
    "配置信息": "Configuration",
    "**LLM 配置**": "**LLM Configuration**",
    "- 提供商：{label}": "- Provider: {label}",
    "- 模型：{model}": "- Model: {model}",
    "- Base URL: {url}": "- Base URL: {url}",
    "默认": "default",
    "**Embedding 配置**": "**Embedding Configuration**",
    "**数据库配置**": "**Database Configuration**",
    "已连接": "Connected",
    "未连接": "Not connected",
    "未连接/未启用": "Not connected / disabled",
    "未知": "Unknown",
    "- SQLite: {status}": "- SQLite: {status}",
    "- 文件路径：{path}": "- File path: {path}",
    "- 表数：{tables} ｜ 历史数：{history}": "- Tables: {tables} ｜ History: {history}",
    "- Neo4j: {status}": "- Neo4j: {status}",
    "- SQL 方言：{dialect}": "- SQL dialect: {dialect}",
    "- 存储：{mode}": "- Storage: {mode}",
    "Neo4j/SQLite 双模式": "Neo4j/SQLite dual mode",
    "SQLite 模式": "SQLite mode",
    "**检索配置**": "**Retrieval Configuration**",
    "- BM25+FAISS 混合检索": "- BM25+FAISS hybrid retrieval",
    "- Few-Shot: {few_shot} (top {top_k})": "- Few-Shot: {few_shot} (top {top_k})",
    "已启用": "Enabled",
    "禁用": "Disabled",
    "**语义治理**": "**Semantic Governance**",
    "- 治理：{gov} ｜ EXPLAIN 预检：{explain}": "- Governance: {gov} ｜ EXPLAIN precheck: {explain}",
    "- 激活语义版本：{version}": "- Active semantic version: {version}",
    "已关闭": "Off",
    "未加载": "Not loaded",
    "统计信息": "Statistics",
    "总请求数": "Total Requests",
    "成功生成": "Successful",
    "失败": "Failed",
    "最近日志": "Recent Logs",
    "日志文件不存在": "Log file does not exist",
    "无法读取日志：{err}": "Failed to read logs: {err}",

    # ---------- 知识库管理 ----------
    "知识库": "Knowledge Base",
    "Neo4j 未启用：当前为 SQLite 元数据模式，无需图谱管理。可在「知识图谱构建」页面从 DDL 文件构建。":
        "Neo4j is disabled: running in SQLite metadata mode, no graph management needed. Build one from DDL files on the \"Knowledge Graph\" page.",
    "节点：{n} ｜ 关系：{r}": "Nodes: {n} ｜ Relationships: {r}",
    "无法获取知识库统计": "Failed to load knowledge base statistics",
    "JSON 导出包含数据库、表、字段、业务概念及它们之间的关系。清空图谱前，请另行备份处理过程、SQL 版本等其他节点。": "JSON exports include databases, tables, columns, business concepts and their relationships. Back up other nodes such as processes and SQL versions separately before clearing the graph.",
    "图谱读取或校验失败，未生成导出文件。请核对连接、节点归属和导入限制。": "The graph could not be read or validated. No file was created. Check the connection, node ownership and import limits.",
    "导出": "Export",
    "正在导出知识库...": "Exporting knowledge base...",
    "点击下载 JSON 文件": "Click to download JSON",
    "下载模板": "Download Template",
    "下载可导入的知识图谱 JSON 模板":
        "Download an importable knowledge graph JSON template",
    "导入图谱": "Import Graph",
    "上传知识库 JSON 文件": "Upload knowledge base JSON file",
    "上传之前导出的知识库 JSON 文件进行恢复":
        "Upload a previously exported JSON file to restore",
    "JSON 格式异常：第 {line} 行第 {col} 列，{msg}":
        "Invalid JSON: line {line}, column {col}, {msg}",
    "格式异常，是否下载模板后按模板调整？":
        "Invalid format — download the template and adjust accordingly?",
    "知识图谱 JSON 结构异常：": "Knowledge graph JSON structure errors:",
    "JSON 嵌套过深或数值超出可读取范围。": "JSON nesting is too deep or a number exceeds the supported range.",
    "无法核对现有知识库，已暂停导入。请检查连接后重试。": "Import paused because the existing knowledge bases could not be verified. Check the connection and try again.",
    "导入文件包含数据库：{names}": "Import file contains databases: {names}",
    "检测到导入文件中的数据库图谱已存在：{names}。请确认是否覆盖这些数据库的现有图谱。":
        "Existing graph detected for: {names}. Confirm to overwrite the current graphs of these databases.",
    "确认覆盖以上内容": "Confirm overwriting the items above",
    "将替换 {nodes} 个节点和 {relationships} 条关系，其中包含 {concepts} 个业务概念。":
        "This will replace {nodes} nodes and {relationships} relationships, including {concepts} business concepts.",
    "覆盖范围外仍有节点与目标相连，请核对跨库关系、血缘或业务概念。":
        "Some links extend beyond the selected graph. Check cross-database relationships, lineage and business concepts.",
    "业务概念与覆盖范围外的节点相连，请核对归属。": "A business concept links to an unselected node. Check its ownership.",
    "导入目标已存在，请重新确认覆盖。": "The target exists. Confirm the overwrite again.",
    "图谱内容与预览不一致，请重新核对后确认。": "The graph changed after preview. Review and confirm again.",
    "图谱关系已变化，请重新核对后确认。": "Relationships changed. Review and confirm again.",
    "图谱节点已变化，请重新核对后确认。": "Nodes changed. Review and confirm again.",
    "清除目标为当前 Neo4j 数据库 {database} 中的全部内容。": "This clears everything in the current Neo4j database {database}.",
    "无法核对清除范围，请稍后重试。": "Unable to verify what will be cleared. Try again later.",
    "覆盖并导入": "Overwrite & Import",
    "未检测到同名或同 ID 数据库图谱，将直接导入。":
        "No graph with the same name or ID detected — importing directly.",
    "直接导入": "Import",
    "正在导入知识库...": "Importing knowledge base...",
    "导入失败：{err}": "Import failed: {err}",
    "导入完成：{n} 个节点，{r} 个关系":
        "Import complete: {n} nodes, {r} relationships",
    "清除知识库": "Clear Knowledge Base",
    "确认清除": "Confirm clear",
    "勾选后点击清除按钮将删除所有知识图谱数据":
        "Checking this and clicking Clear will delete all graph data",
    "正在清除知识库...": "Clearing knowledge base...",
    "清除失败：{err}": "Clear failed: {err}",
    "已删除 {n} 个节点，{r} 个关系":
        "Deleted {n} nodes, {r} relationships",
    "知识库已更新，系统将重新初始化...":
        "Knowledge base updated, reinitializing...",

    # ---------- 知识图谱构建 ----------
    "知识图谱": "Knowledge Graph",
    "企业级知识图谱自动构建工具 · 支持多源数据融合 + AI 语义增强":
        "Enterprise knowledge graph builder · multi-source ingestion + AI semantic enrichment",
    "DDL 文件": "DDL File",
    "活体数据库": "Live Database",
    "AI 增强": "AI Enrichment",
    "系统未初始化，请先在主页面完成初始化":
        "System not initialized — please initialize from the main page first",
    "DDL/JSON 文件构建": "From DDL/JSON File",
    "活体数据库构建": "From Live Database",
    "图谱状态": "Graph Status",
    "从 DDL/JSON 文件构建知识图谱": "Build Knowledge Graph from DDL/JSON File",
    "上传 DDL 或 JSON 文件": "Upload a DDL or JSON file",
    "选择包含 CREATE TABLE 语句的 SQL 文件或 JSON 元数据文件":
        "Choose a SQL file with CREATE TABLE statements or a JSON metadata file",
    "文件类型": "File Type",
    "自动检测": "Auto-detect",
    "数据库名称": "Database Name",
    "数据库类型": "Database Type",
    "启用 AI 增强": "Enable AI Enrichment",
    "使用 LLM 自动推断表关系和生成业务标签":
        "Use an LLM to infer table relationships and business tags",
    "开始构建": "Build",
    "请先上传 DDL 或 JSON 文件": "Please upload a DDL or JSON file first",
    "正在构建知识图谱...": "Building knowledge graph...",
    "阶段 1/4: 抽取元数据...": "Stage 1/4: Extracting metadata...",
    "阶段 2/4: AI 语义增强...": "Stage 2/4: AI semantic enrichment...",
    "阶段 3/4: 预编译 JOIN SQL...": "Stage 3/4: Precompiling JOIN SQL...",
    "阶段 4/4: 装载到 Neo4j...": "Stage 4/4: Loading into Neo4j...",
    "跳过 AI 增强（未启用或缺少 API Key）":
        "Skipping AI enrichment (disabled or missing API Key)",
    "知识图谱构建完成！": "Knowledge graph built successfully!",
    "数据库": "Databases",
    "表": "Tables",
    "字段": "Columns",
    "关系": "Relationships",
    "查看详细统计": "View Detailed Statistics",
    "Neo4j 图谱当前状态": "Current Neo4j Graph Status",
    "- 表节点：{n}": "- Table nodes: {n}",
    "- 字段节点：{n}": "- Column nodes: {n}",
    "- 关系边：{n}": "- Relationship edges: {n}",
    "构建成功！正在刷新检索索引...":
        "Build succeeded! Refreshing retrieval index...",
    "文件校验失败：{err}": "File validation failed: {err}",
    "构建失败：{err}": "Build failed: {err}",
    "从活体数据库构建知识图谱": "Build Knowledge Graph from Live Database",
    "SQLite 文件路径": "SQLite File Path",
    "暂无测试通过的数据库配置": "No tested database connections",
    "请先在左侧功能导航的「数据库配置管理」中新增配置并完成连接测试。":
        "Add a connection in Database Connections under the left navigation and pass the connection test first.",
    "选择已测试数据库": "Select a tested database",
    "连接目标：{name}": "Connection target: {name}",
    "连接并构建": "Connect & Build",
    "正在读取元数据并构建三层知识图谱...":
        "Reading metadata and building the three-layer knowledge graph...",
    "三层知识图谱构建完成！": "Three-layer knowledge graph built successfully!",
    "\n        **说明**\n"
    "        - 仅列出设置中已保存且连接测试通过的数据库\n"
    "        - 支持 SQLite、MySQL、Hive、Oracle、OceanBase、openGauss、GoldenDB\n"
    "        - 仅构建「数据库 → 表 → 字段」三层结构，不自动推断其他关系；请通过 SQL 血缘解析补充血缘\n"
    "        ":
    "\n        **Notes**\n"
    "        - Only saved connections that passed the connection test are listed\n"
    "        - Supports SQLite, MySQL, Hive, Oracle, OceanBase, openGauss, and GoldenDB\n"
    "        - Builds only Database → Table → Column; other relationships are not inferred. Use SQL lineage parsing to add lineage\n"
    "        ",
    "Neo4j 图谱状态": "Neo4j Graph Status",
    "刷新统计": "Refresh Statistics",
    "业务概念": "Business Concepts",
    "关系边": "Relationships",
    "节点分布": "Node Distribution",
    "最近的表": "Recent Tables",
    "- `{db}.{name}` - {desc}": "- `{db}.{name}` - {desc}",
    "无描述": "No description",
    "查询失败：{err}": "Query failed: {err}",
    "Neo4j 未连接，请先在侧边栏配置连接":
        "Neo4j not connected — configure the connection in the sidebar first",
    "使用帮助": "Usage Help",
    # 长说明块（键含原文换行与缩进，须逐字一致）
    "\n        **支持格式**：\n"
    "        - **DDL 文件** (.sql, .txt)：标准的 MySQL CREATE TABLE 语句\n"
    "        - **JSON 文件** (.json)：结构化元数据定义\n"
    "\n"
    "        **DDL 格式说明**：\n"
    "        - 可包含 CREATE DATABASE 语句\n"
    "        - 可包含 COMMENT 注释\n"
    "        - 可包含 PRIMARY KEY 定义\n"
    "        - 多个表语句可在同一文件中\n"
    "\n"
    "        **JSON 格式说明**：\n"
    "        - databases: 数据库定义数组\n"
    "        - tables: 表定义数组（含 columns 字段数组）\n"
    "        - relationships: 表关系数组（可选）\n"
    "        - concepts: 业务概念数组（可选）\n"
    "        ":
    "\n        **Supported formats**:\n"
    "        - **DDL file** (.sql, .txt): standard MySQL CREATE TABLE statements\n"
    "        - **JSON file** (.json): structured metadata definitions\n"
    "\n"
    "        **DDL notes**:\n"
    "        - May contain CREATE DATABASE statements\n"
    "        - May contain COMMENT annotations\n"
    "        - May contain PRIMARY KEY definitions\n"
    "        - Multiple table statements may live in one file\n"
    "\n"
    "        **JSON notes**:\n"
    "        - databases: array of database definitions\n"
    "        - tables: array of table definitions (with a columns array)\n"
    "        - relationships: array of table relationships (optional)\n"
    "        - concepts: array of business concepts (optional)\n"
    "        ",
        "\n        ### 知识图谱构建模块说明\n\n        #### 数据来源\n        1. **DDL 文件**: 上传包含 CREATE TABLE 语句的 SQL 文件\n        2. **标准血缘 JSON**: 数仓分层 / 字段血缘 / 任务 SQL 版本（v1.0 模板可下载）\n        3. **SQL 血缘解析**: 粘贴 Hive 任务 SQL，AST 解析生成血缘并可幂等导入\n        4. **活体数据库**: 使用已保存且测试通过的命名连接，读取数据库、表和字段三层元数据\n\n        #### AI 增强功能\n        - **业务标签**: LLM 自动分析表结构，生成 3-5 个业务标签\n        - **关系推断**: LLM 根据字段命名推断潜在的表关联关系\n        - **JOIN 预编译**: 自动生成标准化的 JOIN SQL 片段\n\n        #### Neo4j 图谱结构（元数据）\n        ```\n        (Database)-[:HAS_TABLE]->(Table)-[:HAS_COLUMN]->(Column)\n        (BusinessConcept)-[:MAPPED_TO]->(Table)\n        (Table)-[:CONNECTS]->(Table)\n        ```\n\n        #### Neo4j 图谱结构（血缘，方案 §7）\n        ```\n        (Layer|Domain)-[:CONTAINS]->(Table)-[:CONTAINS]->(Column)\n        (Process)-[:READS]->(Table)\n        (Process)-[:WRITES]->(Table)\n        (Process)-[:HAS_SQL_VERSION]->(SqlVersion)\n        (Column)-[:DERIVES_TO]->(Column)   -- 字段血缘（带表达式证据）\n        (Table)-[:DERIVES_TO]->(Table)     -- 表级血缘\n        (Column)-[:DEPENDS_ON]->(Table)     -- JOIN/FILTER/GROUP 等控制依赖\n        ```\n\n        #### 幂等性保证\n        使用 `UNWIND + MERGE` 模式，确保重复执行不会创建重复节点；\n        血缘导入同样幂等（方案 §1.3），重复导入不产生重复边。\n        ":
    "\n        ### Knowledge Graph Builder\n\n        #### Data Sources\n        1. **DDL file**: upload a SQL file with CREATE TABLE statements\n        2. **Standard lineage JSON**: warehouse layers / column lineage / task SQL versions (v1.0 template available)\n        3. **SQL lineage parsing**: paste Hive task SQL, parse lineage via AST and import idempotently\n        4. **Live database**: use a saved and tested named connection to read database, table, and column metadata\n\n        #### AI Enrichment\n        - **Business tags**: the LLM analyzes table structures and generates 3-5 business tags\n        - **Relationship inference**: the LLM infers potential table relationships from column naming\n        - **JOIN precompilation**: standardized JOIN SQL snippets are generated automatically\n\n        #### Neo4j Graph Structure (metadata)\n        ```\n        (Database)-[:HAS_TABLE]->(Table)-[:HAS_COLUMN]->(Column)\n        (BusinessConcept)-[:MAPPED_TO]->(Table)\n        (Table)-[:CONNECTS]->(Table)\n        ```\n\n        #### Neo4j Graph Structure (lineage, §7)\n        ```\n        (Layer|Domain)-[:CONTAINS]->(Table)-[:CONTAINS]->(Column)\n        (Process)-[:READS]->(Table)\n        (Process)-[:WRITES]->(Table)\n        (Process)-[:HAS_SQL_VERSION]->(SqlVersion)\n        (Column)-[:DERIVES_TO]->(Column)   -- column lineage (with expression evidence)\n        (Table)-[:DERIVES_TO]->(Table)     -- table-level lineage\n        (Column)-[:DEPENDS_ON]->(Table)     -- JOIN/FILTER/GROUP control dependencies\n        ```\n\n        #### Idempotency\n        Uses `UNWIND + MERGE`, so rerunning never creates duplicate nodes;\n        lineage imports are idempotent too (§1.3) — re-importing never duplicates edges.\n        ",

    # ---------- 模型配置 ----------
    "详情请查看 logs/app.log 中的错误编号":
        "See the error ID in logs/app.log for details",
    "系统未初始化，无法切换 LLM": "System not initialized, cannot switch LLM",
    "LLM 配置未生效：{err}": "LLM configuration not applied: {err}",
    "LLM 加载失败，{hint}": "LLM failed to load, {hint}",
    "系统未初始化，无法切换 Embedding":
        "System not initialized, cannot switch Embedding",
    "Embedding 配置未生效：{err}": "Embedding configuration not applied: {err}",
    "Embedding 加载失败，{hint}": "Embedding failed to load, {hint}",
    "模型配置": "Model Configuration",
    "切换大语言模型或向量模型后点击保存，系统将自动重载相关组件。":
        "After switching the LLM or embedding model, click Save — the system reloads the relevant components automatically.",
    "── 大语言模型 (LLM) ──": "── LLM ──",
    "提供商": "Provider",
    "模型名称": "Model Name",
    "输入模型名称，如 gpt-4o、qwen-max、qwen2.5 等":
        "Enter a model name, e.g. gpt-4o, qwen-max, qwen2.5",
    "API Key": "API Key",
    "密钥不会回显。提供商和服务地址不变时，留空可沿用当前密钥。":
        "Your key is hidden. Leave blank to keep it only when the provider and endpoint are unchanged.",
    "提供商或服务地址已变更，请填写对应的 API Key。":
        "The provider or endpoint changed. Enter the API key for the new destination.",
    "此提供商无需 API Key": "This provider requires no API Key",
    "此提供商无需 API Key（本地模型）":
        "This provider requires no API Key (local model)",
    "Base URL": "Base URL",
    "默认：{url}": "Default: {url}",
    "（无）": "(none)",
    "使用官方默认 API 地址": "Using the official default API endpoint",
    " 保存并重新加载 LLM": " Save & Reload LLM",
    "正在重新加载 LLM...": "Reloading LLM...",
    "LLM 已切换为：{detail}": "LLM switched to: {detail}",
    "恢复默认 LLM 配置": "Restore Default LLM Config",
    "正在恢复 .env 默认 LLM 配置...":
        "Restoring default LLM config from .env...",
    "已恢复 .env 默认 LLM：{detail}": "Restored default LLM from .env: {detail}",
    "恢复默认失败，当前生效配置保持不变。{detail}":
        "Restore failed; the active configuration is unchanged. {detail}",
    "── 向量模型 (Embedding) ─": "── Embedding ─",
    "输入 Embedding 模型名称，如 text-embedding-v3、nomic-embed-text 等":
        "Enter an embedding model name, e.g. text-embedding-v3, nomic-embed-text",
    "保存并重新加载 Embedding": "Save & Reload Embedding",
    "正在重新加载 Embedding 和知识库索引...":
        "Reloading Embedding and knowledge base index...",
    "Embedding 已切换为：{detail}": "Embedding switched to: {detail}",
    "↩恢复默认 Embedding 配置": "↩ Restore Default Embedding Config",
    "正在恢复 .env 默认 Embedding 配置...":
        "Restoring default Embedding config from .env...",
    "已恢复 .env 默认 Embedding：{detail}":
        "Restored default Embedding from .env: {detail}",

    # ---------- 语义治理 ----------
    "0 — 校验失败即拒绝": "0 — Reject on validation failure",
    "1 — 允许一次纠错": "1 — Allow one repair attempt",
    "系统未初始化，无法应用治理配置":
        "System not initialized, cannot apply governance configuration",
    "配置未发生变化": "No configuration changes",
    "正在重新加载语义治理配置...":
        "Reloading semantic governance configuration...",
    "配置未生效：{err}": "Configuration not applied: {err}",
    "配置未生效，详情请查看 logs/app.log 中的错误编号":
        "Configuration not applied — see the error ID in logs/app.log",
    "已应用 {n} 项治理配置变更": "Applied {n} governance configuration change(s)",
    "语义快照已重新加载": "Semantic snapshot reloaded",
    "治理配置已更新，请核对后重新提交。": "The governance settings changed. Review them and submit again.",
    "当前生效：": "Active: ",
    "语义治理与执行预检": "Semantic Governance & Execution Precheck",
    "开关变更会事务式重建治理组件；语义快照由 `{path}` 自动编译，校验失败时保持原有配置不变。":
        "Toggling rebuilds governance components transactionally; the semantic snapshot is compiled automatically from `{path}` — invalid snapshots keep the previous configuration.",
    "语义治理仅支持 MySQL（SQLite 模式下不可用）":
        "Semantic governance supports MySQL only (unavailable in SQLite mode)",
    "── 语义治理 ──": "── Semantic Governance ──",
    "启用语义治理": "Enable Semantic Governance",
    "开启后执行前做表/字段/关联/指标/时间维度/策略的确定性校验":
        "When on, deterministic checks on tables/columns/relations/metrics/time dimensions/policies run before execution",
    "数据源": "Data Source",
    "对应 semantic_models/<数据源>.yaml；仅允许字母、数字、下划线和连字符":
        "Maps to semantic_models/<datasource>.yaml; letters, digits, underscores and hyphens only",
    "语义上下文最大字符": "Max semantic context chars",
    "语义上下文最大条目": "Max semantic context items",
    "模型纠错次数上限": "Max Model Repair Attempts",
    "设计上限恒为 1；纠错输入只含结构化错误码与最小语义切片":
        "Design cap is 1; repair input contains only structured error codes and a minimal semantic slice",
    "激活语义版本：{version}": "Active semantic version: {version}",
    "语义快照尚未加载，保存时将编译并激活":
        "Semantic snapshot not loaded yet — it will be compiled and activated on save",
    "── MySQL EXPLAIN 预检 ──": "── MySQL EXPLAIN Precheck ──",
    "启用 EXPLAIN 预检": "Enable EXPLAIN Precheck",
    "需先启用语义治理；预检与正式查询共用只读连接与超时上限":
        "Requires semantic governance; precheck shares the read-only connection and timeout with real queries",
    "语义治理关闭时不可启用预检":
        "Precheck cannot be enabled while semantic governance is off",
    "预检超时 (毫秒)": "Precheck timeout (ms)",
    "估算扫描行数上限": "Max estimated rows scanned",
    "0 表示不按估算行数拒绝": "0 means do not reject based on estimated rows",
    "── 执行范围与安全 ──": "── Execution Scope & Safety ──",
    "当前 SQL 方言：`{dialect}`（语义治理仅支持 mysql，如需修改请编辑 .env 后重启）":
        "Current SQL dialect: `{dialect}` (semantic governance supports mysql only; edit .env and restart to change)",
    "最大返回行数": "Max returned rows",
    "查询超时 (毫秒)": "Query timeout (ms)",
    "SQL 最大长度": "Max SQL length",
    "强制查询范围校验": "Enforce query scope validation",
    "关闭后不再拦截越权表访问，仅建议在隔离环境调试时使用":
        "When off, unauthorized table access is no longer blocked — use only for debugging in isolated environments",
    "禁用表（逗号或换行分隔）": "Blocked tables (comma or newline separated)",
    "这些表即使用户提问命中也会被 POLICY_DENIED 拒绝":
        "Queries hitting these tables are rejected with POLICY_DENIED",
    "── 高级（进程内缓存与 TTL）──": "── Advanced (In-process Cache & TTL) ──",
    "已预备请求上限": "Max prepared requests",
    "已预备请求存活时间 (秒)": "Prepared request TTL (seconds)",
    "治理历史绑定存活时间 (秒)": "Governed history binding TTL (seconds)",
    "保存并重新加载治理配置": "Save & Reload Governance Config",
    "↩恢复 .env 默认治理配置": "↩ Restore Default Governance Config",


    # ---------- 血缘知识库（方案 §1-§13） ----------
    "SQL 血缘解析": "SQL Lineage",
    "\n        **支持格式**：\n        - **DDL 文件** (.sql, .txt)：标准的 MySQL CREATE TABLE 语句\n        - **JSON 文件** (.json)：结构化元数据定义\n\n        **DDL 格式说明**：\n        - 可包含 CREATE DATABASE 语句\n        - 可包含 COMMENT 注释\n        - 可包含 PRIMARY KEY 定义\n        - 多个表语句可在同一文件中\n\n        **JSON 格式说明**（两种，自动识别）：\n        - 旧版元数据 JSON：databases / tables / relationships / concepts\n        - **标准血缘 JSON**（v1.0，方案 §4）：metadata / layers / domains /\n          databases / tables（含 columns 与分区）/ processes / sql_versions /\n          table_lineage / column_lineage / dependency_lineage / parse_issues\n        ": "\n        **Supported formats**:\n        - **DDL file** (.sql, .txt): standard MySQL CREATE TABLE statements\n        - **JSON file** (.json): structured metadata definitions\n\n        **DDL notes**:\n        - May contain CREATE DATABASE statements\n        - May contain COMMENT annotations\n        - May contain PRIMARY KEY definitions\n        - Multiple table statements may live in one file\n\n        **JSON notes** (two formats, auto-detected):\n        - Legacy metadata JSON: databases / tables / relationships / concepts\n        - **Standard lineage JSON** (v1.0): metadata / layers / domains /\n          databases / tables (with columns and partitions) / processes / sql_versions /\n          table_lineage / column_lineage / dependency_lineage / parse_issues\n        ",
    "下载标准血缘 JSON 模板": "Download Standard Lineage JSON Template",
    "\n        **说明**（方案 §6，基于 sqlglot AST 解析，非正则）\n        - 支持 INSERT INTO / OVERWRITE / CTAS / SELECT、JOIN、CTE、子查询、\n          CASE、聚合、CAST、窗口函数、静态/动态分区\n        - 支持 CREATE TABLE 元数据 DDL：先建表后 INSERT 的脚本自动对齐目标字段\n        - 歧义、SELECT *、UDF 等无法可靠解析的场景只记录问题并标记 PARTIAL，\n          **绝不生成猜测血缘**\n        - 解析结果为标准血缘 JSON（§4），可下载留档或幂等导入 Neo4j\n        ": "\n        **Notes** (§6: sqlglot AST parsing, not regex)\n        - Supports INSERT INTO / OVERWRITE / CTAS / SELECT, JOIN, CTE, subqueries,\n          CASE, aggregates, CAST, window functions, static/dynamic partitions\n        - Supports CREATE TABLE metadata DDL: schemas are reused for INSERT target\n          alignment within the same script\n        - Ambiguity, SELECT *, UDFs and other unreliable cases only record issues\n          and are marked PARTIAL — **no guessed lineage is ever generated**\n        - Output is standard lineage JSON (§4); download for archiving or import idempotently into Neo4j\n        ",
    "任务名称（可选）": "Task Name (optional)",
    "Hive SQL（可多语句）": "Hive SQL (multiple statements)",
    "元数据 JSON（可选，用于 Schema 展开/消歧）": "Metadata JSON (optional, for schema expansion / disambiguation)",
    "Hive SQL 血缘解析": "Hive SQL Lineage",
    "任务 ID": "Task ID",
    "Catalog": "Catalog",
    "环境": "Environment",
    "标准血缘 JSON 或仅含 tables 的 JSON，提供表结构辅助解析": "Standard lineage JSON or a tables-only JSON that provides schema hints for parsing",
    "解析血缘": "Parse Lineage",
    "血缘 JSON 校验失败：{errs}": "Lineage JSON validation failed: {errs}",
    "请填写 Hive SQL": "Please enter Hive SQL",
    "表节点": "Table Nodes",
    "表级血缘": "Table Lineage",
    "字段血缘": "Column Lineage",
    "依赖": "Dependencies",
    "下载血缘 JSON": "Download Lineage JSON",
    "导入 Neo4j": "Import into Neo4j",
    "AST 解析中...": "Parsing AST...",
    "解析状态：{s}": "Parse status: {s}",
    "血缘图谱导入完成！": "Lineage graph imported!",
    "解析问题（{n}）": "Parse Issues ({n})",
    "Neo4j 未连接，无法导入血缘图谱": "Neo4j not connected — cannot import lineage graph",
    "校验并导入血缘 JSON...": "Validating and importing lineage JSON...",
    "血缘边": "Lineage Edges",
    "解析失败：{err}": "Parse failed: {err}",
    "引用校验未通过，无法导入：{errs}": "Reference validation failed, cannot import: {errs}",
    "幂等导入 Neo4j...": "Idempotent import into Neo4j...",
    "校验警告": "Validation Warnings",
    "血缘导入完成：{n} 行写入": "Lineage import complete: {n} rows written",
    "目标血缘知识库": "Target Lineage Knowledge Base",
    "Hive 的 ODS/DIM/DWD/DWM/DWS/ADS 分层会统一归属所选数仓知识库。":
        "Hive ODS/DIM/DWD/DWM/DWS/ADS layers belong to the selected warehouse knowledge base.",
    "写入方式": "Write Mode",
    "补充到已有知识库": "Add to Existing Knowledge Base",
    "新建知识库节点": "Create Knowledge Base Node",
    "图谱中暂无可选知识库，请切换为「新建知识库节点」。":
        "No knowledge base is available. Switch to \"Create Knowledge Base Node\".",
    "选择已有知识库": "Select Existing Knowledge Base",
    "新知识库名称": "New Knowledge Base Name",
    "例如：企业级 Hive 数仓": "e.g. Enterprise Hive Warehouse",
    "知识库数据库类型": "Knowledge Base Database Type",
    "同名知识库已存在，请改用「补充到已有知识库」。":
        "A knowledge base with this name already exists. Use \"Add to Existing Knowledge Base\" instead.",
    "目标知识库已存在 {n} 条血缘/依赖关系。确认写入将覆盖这些旧关系；元数据节点与 CONNECTS 业务关系会保留。":
        "The target has {n} existing lineage/dependency edges. Confirmed import replaces those edges; metadata nodes and CONNECTS business relationships are preserved.",
    "确认覆盖已有血缘关系": "Confirm Overwrite of Existing Lineage",
    "目标知识库由快照管理，不能手动导入血缘。": "This knowledge base is managed by snapshots. Manual lineage imports are disabled.",
    "解析输入已变化，请重新解析后再下载或导入。": "Inputs changed. Parse again before downloading or importing.",
    "元数据需要有效的表和字段列表。": "Metadata must contain a valid list of tables and columns.",
    "元数据表名为空或重复，请明确表的所属库。": "Missing or duplicate table name. Specify each table's database.",
    "元数据字段名为空或重复，请核对字段顺序。": "Missing or duplicate column name. Check column order.",
    "目标知识库或血缘关系已变更，请核对后重新导入。":
        "The target knowledge base or lineage changed. Review the selection before importing again.",
    "未检测到旧血缘关系，本次将直接补充写入。":
        "No existing lineage detected; this import will add new relationships.",
    "读取知识库列表失败：{err}": "Failed to list knowledge bases: {err}",
    "检查已有血缘关系失败：{err}": "Failed to inspect existing lineage: {err}",
    "以上目标库设置仅用于标准血缘 JSON；旧版元数据 JSON 沿用原构建流程。":
        "This target applies only to standard lineage JSON; legacy metadata JSON uses the original build flow.",
    "请先选择已有知识库，或填写新知识库名称":
        "Select an existing knowledge base or enter a new name",
    "目标库已有血缘关系，请勾选覆盖确认后再导入":
        "The target has existing lineage. Confirm overwrite before importing.",
}
