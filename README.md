<p align="center">
  <img src="assets/logo_icon.png" width="96" alt="溯算编程标志">
</p>

<h1 align="center">数语 DataTalk</h1>

<p align="center"><strong>用自然语言查询数据，在对话中生成、校验和优化 SQL。</strong></p>

<p align="center">
  <a href="https://github.com/susbc/DataTalk/releases/latest">下载安装</a> ·
  <a href="#快速开始">源码运行</a> ·
  <a href="#使用示例">使用示例</a> ·
  <a href="https://github.com/susbc/DataTalk/issues">问题反馈</a>
</p>

<p align="center">
  <a href="https://github.com/susbc/DataTalk/releases/latest"><img src="https://img.shields.io/github/v/release/susbc/DataTalk?style=for-the-badge" alt="最新版本"></a>
  <a href="https://github.com/susbc/DataTalk/stargazers"><img src="https://img.shields.io/github/stars/susbc/DataTalk?style=for-the-badge" alt="GitHub Stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/susbc/DataTalk?style=for-the-badge" alt="Apache 2.0"></a>
</p>

## 核心功能

- **SQL 对话工作台**支持多轮追问、SQL 生成与优化、表结构问答和方言转换。会话和执行历史保存在本地 SQLite。
- **元数据检索**支持读取已测试的数据库连接，也可从 DDL 或 JSON 构建 Neo4j 知识图谱，为 SQL 生成补充表结构、字段和关联关系。
- **SQL 校验与执行**使用 SQLFluff 和 sqlglot 检查 SQL，对支持执行的目标提供只读查询。通过界面保存的数据库连接可用于问答、生成和优化 SQL。
- **模型配置**支持本地 Ollama 和云端模型，可在「系统信息」切换语言模型与 Embedding 模型。

## 下载安装

从发布页选择与系统和芯片架构匹配的安装包。发布页同时提供 `SHA256SUMS`。[下载最新版](https://github.com/susbc/DataTalk/releases/latest)

| 平台 | 安装包 |
| --- | --- |
| Windows x64 | `.exe` |
| macOS Apple Silicon / Intel | `.pkg` 或 `.dmg` |
| Linux x86_64 / ARM64 | `.deb` 或 `.AppImage` |

桌面版启动后自动打开本地浏览器，无需单独安装 Python。首次使用请在「系统信息 → 模型配置」设置 Ollama 或云端 API，并在侧栏初始化系统。[首次运行说明](packaging/README_FIRST_RUN.txt)

## 快速开始

源码以 **Python 3.12** 验证。以下为 macOS 和 Linux 命令，Windows PowerShell 可用 `py -3.12 -m venv .venv` 创建环境，再运行 `.\.venv\Scripts\Activate.ps1` 激活。

```bash
git clone https://github.com/susbc/DataTalk.git
cd DataTalk
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -c packaging/constraints.txt
```

如果安装 `psycopg2` 时提示找不到 `pg_config`，请先安装系统的 PostgreSQL 客户端开发库。macOS 可安装 Homebrew 的 `libpq`，并将其 `bin` 目录加入 `PATH`。[构建指南](docs/packaging.md)

默认使用本地 Ollama。启动 Ollama 后，拉取默认模型并运行应用。

```bash
ollama pull gemma4:E4B
ollama pull bge-m3:latest
python -m streamlit run app.py
```

应用地址为 [http://localhost:8501](http://localhost:8501)。使用云端模型时，可在「系统信息 → 模型配置」中设置，或将 `env.example` 复制为 `.env`，按提供商填写 `LLM_PROVIDER`、`LLM_MODEL` 和 `LLM_API_KEY`。[配置模板](env.example)

只有提供商和服务地址都不变时，留空才能沿用已保存的密钥。OpenAI 默认使用官方地址。自定义网关请显式设置 `LLM_BASE_URL` 或 `EMBEDDING_API_BASE`，避免依赖 SDK 的全局环境变量。

## 使用示例

1. 点击侧栏「初始化系统」，加载内置 SQLite 示例数据。
2. 打开「数据库配置管理」，新增一条 SQLite 配置。源码运行时文件路径默认为 `data/text2sql.db`，桌面版请填写[用户数据目录](packaging/README_FIRST_RUN.txt)下的 `text2sql.db` 路径。依次点击「测试连接」和「保存配置」。
3. 回到「SQL 对话」，从「活体数据库」选择刚保存的连接，然后输入以下问题查看生成的 SQL。

> 为 SQLite 生成查询 SQL，从 risk_blacklist 读取 target_id、risk_level 和 create_time，只保留 is_deleted = 0 的记录。

![数语 DataTalk 使用 SQLite 示例库生成黑名单查询](docs/screenshots/workbench-v1.2.1.png)

也可在「知识图谱构建」导入表结构，并在对话中选择相应的「目标知识库」。Neo4j 默认关闭，使用图谱功能时需配置 Neo4j 连接。[语义治理文档](docs/semantic-governance.md)

## 连接与导入

- 仅改配置名称时，密码留空可沿用已保存密码。更换主机、端口、数据库类型、账号、数据库名或 Schema 后，请重新输入对应密码并测试。其他窗口已修改连接时，先核对重新加载的配置。
- 已保存的连接复测失败后会恢复为「未测试」，通过复测后才能再次使用。测试尚未保存的另一组连接参数不会撤销原配置的测试状态。
- SQLite 命名连接会同时核对绝对路径和文件标识。旧版只记录路径的连接升级后请重新测试，原路径换成另一文件也需复测。正常增删行或改表不影响测试状态。连接测试和图谱构建以只读方式打开 SQLite，图谱中的库名使用 `main`，不会写入本地文件路径。
- 读取元数据或构图期间若删除连接、更换配置或复测失败，旧结果将失效。受管连接变更权限或凭据版本后，请重新查询。
- 构建和血缘导入按数据库 ID 核对目标。导入前请确认目标和覆盖范围。其他窗口已通过 DataTalk 更新血缘时，请重新核对并确认覆盖。直接在 Neo4j 修改数据不会更新 DataTalk 的血缘版本。
- 向指定知识库导入血缘时，若表、列、处理过程或 SQL 版本的节点 ID 已被其他库使用，整批导入会回滚。请核对目标及来源 ID 后重试。覆盖只清理两端均专属于目标库的血缘和依赖关系，保留跨库和共享节点的关系。
- 空文档、仅查询的 SQL、解析失败或不完整的结果均不能覆盖已有血缘。更换输入文件、SQL、解析参数或 Neo4j 连接后，需要重新核对目标并确认。导入会保留未提供的表注释、分区键和字段属性。
- 解析 `*` 或 `t.*` 时，请提供按物理列顺序排列的元数据或在同一脚本中声明表结构。同名表请明确 Catalog、环境和库名。无源字段的常量表达式保留在 JSON 中，不生成字段关系。写入行数包含处理的节点和关系，重复导入时也会计入已匹配的记录。
- 启用语义治理后，修改或回滚外部 YAML 文件可点击「保存并重新加载治理配置」刷新。更新已发布版本的内容时需使用新版本号。多窗口操作若提示配置或源文件已变更，请先重新加载。
- 在「知识库管理」更换 JSON 文件、登录账号、连接或待覆盖的内容后，需要重新确认。预览包含待替换的业务概念。覆盖范围外的表、处理过程或其他节点仍与目标相连时，操作会停止，请先核对归属与跨库关系。读取节点或关系失败时不提供导出下载。
- 图谱 JSON 只读导出数据库、表、字段、业务概念及它们之间的关系，不包含处理过程、SQL 版本等其他节点。完整恢复请使用 Neo4j 备份。缺失关系端点或归属冲突会阻止导入，快照管理的库请通过快照流程更新。
- 一份 DDL 涉及多个库时，请用 `USE` 或带库名的表名明确归属。旧版 JSON 声明多个库时，请指定各表、字段和关系的所属库。数字 ID `0` 和文本 ID `"0"` 分别处理。
- 图谱导入和清空各自使用一次事务。页面确认清空时会读取整库节点和关系进行核对，目标内容与预览不一致会停止操作。大图谱需要更多时间和事务内存。清空前请核对目标并保留可恢复的备份。

## 查询与数据保留

- 知识库提供表结构，知识库模式下的查询在本地 SQLite 执行。命名连接只支持问询、生成和优化。只有已授权的服务端连接能直接查询活体数据库。
- 切换会话或目标、替换 SQL 后，页面会清除失效的结果表和 CSV 下载入口。切回原目标后可以重新执行。已经发出的查询可能继续运行，返回时若会话或目标已失效，页面会丢弃这次结果。
- 在另一窗口重新执行同一条消息后，旧窗口刷新时会移除过期结果和下载入口。已下载的文件会保留。表格将含有超出浏览器安全整数范围的值或精确小数的列按文本显示，CSV 使用查询返回的原值。
- 生成和自动修复会忽略模型回复开头的草稿。返回多个 SQL 代码块或最终答案标签不完整时，请重新生成。
- 调用 `fix_and_retry` 需提供原会话的 `session_id`。仅可重试来源和表范围可核实的普通本地查询，修复结果独立校验，原记录仍按历史保留策略管理。活体库、治理记录和来源不明的历史请在原目标重新生成。
- 校验失败的候选可查看，不能直接执行。普通校验检查语法、只读限制和表范围，实际字段及数据仍以目标库为准。优化前后的查询语法树有差异或无法确认一致时，只展示差异报告并保留原 SQL。
- 同一会话正在生成回复时，请等本次生成结束再发送新问题。重新生成会沿用原问题之前的 SQL，成功后才替换原回复。原知识库不可用时，需手动选择目标。
- 联表查询会按列顺序保留所有结果。重名列自动追加数字后缀并避开已有列名，例如 `id, id, id_2` 会显示和导出为 `id, id_3, id_2`。
- 活体数据库驱动返回的 `Decimal` 在 JSON 结果中使用字符串，保留精度和末尾的零。下游计算请按十进制数读取。无法解码为 UTF-8 的二进制值按十六进制文本导出。
- `HISTORY_AUTO_SAVE=false` 关闭普通 SQL 生成历史。聊天记录与语义治理审计独立保存。删除或自动淘汰会话会同时清理消息、记忆和任务上下文，保留独立的执行历史。
- 删除单条消息会清除该会话的旧摘要、事实和任务上下文，其他原始消息和独立执行历史会保留。仅供预览的历史问答不进入自动生成上下文。主动点击重新生成时会发送原问题。已发出的模型请求无法撤回，删除消息或切库后失效的答复不会写回。
- 执行历史每页显示 100 条，统计覆盖全部记录。打开、删除或提取 JOIN 时会复核记录是否已变化。降低 `HISTORY_MAX_RECORDS` 后，已有历史在下一次成功写入时按新上限裁剪。
- 历史示例按知识库和方言隔离。普通示例排除活体库和治理记录，旧版未标记来源的记录仅用于未指定知识库的本地查询。删除执行历史或超出 `HISTORY_MAX_RECORDS` 上限后，后续检索会排除已移除的记录。删除执行历史不会清除聊天中的相同内容。`FEW_SHOT_ENABLED=false` 可关闭历史示例检索和索引更新。
- `INDEX_CACHE_ENABLED` 默认关闭。开启后，每次启动仍会读取当前表结构，仅复用来源、模型、维度和表信息匹配的向量。新缓存保存在 `INDEX_CACHE_DIR/knowledge-v2.npz`，含摘要和向量，请按本地数据保护。应用不再读取或自动删除旧版缓存文件。
- 手动保存的混合索引使用 `hybrid-v1.npz`，包含文档、元数据和可保存的向量，请妥善保管。读取旧版 `documents.json` 或切换向量模型后，只恢复文档和 BM25，需重建索引才能使用向量检索。升级后 OpenAI 和 DashScope 的旧自动缓存会在首次使用时重新计算向量。

## 远程元数据与任务恢复

- MCP 元数据按用户和服务双方的授权范围返回。数据库权限受限时，查询关系和血缘需指定 `database_id`，血缘路径的中间表也须有权访问。客户端会逐页读取列表，字段搜索保留最多 1,000 条的扫描窗口。
- 元数据分页期间若授权范围或已读内容发生变化，请从第一页重新查询。升级前签发的旧游标也需重新获取。分页不会锁定尚未读取的数据。
- A2A 任务绑定发起时的用户、服务、运行和授权范围。同一委派刷新令牌后可继续恢复。委派变化或旧任务缺少绑定时，请使用新的任务 ID 发起查询。

## 项目结构

| 路径 | 用途 |
| --- | --- |
| `app.py`、`app/` | Streamlit 入口、SQL 对话和配置页面 |
| `core/agents/`、`core/sql/` | 多 Agent 路由、SQL 生成、校验与执行 |
| `core/retrieval/`、`core/graph_builder/`、`core/live_db/` | BM25 / FAISS 检索、知识图谱构建、数据库连接 |
| `data/`、`semantic_models/` | 示例数据与语义模型 |
| `packaging/`、`tests/` | 跨平台打包和回归测试 |

更多实现细节见 [多 Agent 架构](docs/architecture-review-multi-agent.md) 和 [发布记录](https://github.com/susbc/DataTalk/releases)。

## 贡献与联系

提交 PR 后会分别运行桌面和扩展环境的[回归检查](.github/workflows/test.yml)。两套依赖请安装在不同的 Python 3.12 虚拟环境中。桌面环境按快速开始安装，扩展环境使用 `python -m pip install -r docs/e3/e3-candidate-installed-lock.txt`。在不含个人配置、真实数据库连接和业务数据的源码副本中，按工作流对应的 `pytest` 命令运行测试。

欢迎在 GitHub 提交问题、功能建议或代码改动。[Issues](https://github.com/susbc/DataTalk/issues) · [Pull Requests](https://github.com/susbc/DataTalk/pulls)

邮箱：[sscode@yeah.net](mailto:sscode@yeah.net)

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。第三方声明见 [NOTICE](NOTICE)。
