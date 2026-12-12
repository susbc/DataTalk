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

## 使用示例

1. 点击侧栏「初始化系统」，加载内置 SQLite 示例数据。
2. 打开「数据库配置管理」，新增一条 SQLite 配置。源码运行时文件路径默认为 `data/text2sql.db`，桌面版请填写[用户数据目录](packaging/README_FIRST_RUN.txt)下的 `text2sql.db` 路径。依次点击「测试连接」和「保存配置」。
3. 回到「SQL 对话」，从「活体数据库」选择刚保存的连接，然后输入以下问题查看生成的 SQL。

> 为 SQLite 生成查询 SQL，从 risk_blacklist 读取 target_id、risk_level 和 create_time，只保留 is_deleted = 0 的记录。

![数语 DataTalk 使用 SQLite 示例库生成黑名单查询](docs/screenshots/workbench-v1.2.1.png)

也可在「知识图谱构建」导入表结构，并在对话中选择相应的「目标知识库」。Neo4j 默认关闭，使用图谱功能时需配置 Neo4j 连接。[语义治理文档](docs/semantic-governance.md)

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

欢迎在 GitHub 提交问题、功能建议或代码改动。[Issues](https://github.com/susbc/DataTalk/issues) · [Pull Requests](https://github.com/susbc/DataTalk/pulls)

邮箱：[sscode@yeah.net](mailto:sscode@yeah.net)

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。第三方声明见 [NOTICE](NOTICE)。
