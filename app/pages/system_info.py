"""系统信息页面（自 app.py「Tab 4: 系统信息」段迁入）。"""
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import streamlit as st

from app.i18n import _t
from app.styles import render_page_header
from app.ui_icons import icon_header
from config import (
    BUSINESS_DB_NAME,
    EMBEDDING_PROVIDERS,
    FEW_SHOT_ENABLED,
    FEW_SHOT_TOP_K,
    LLM_PROVIDERS,
    LOG_FILE,
    NEO4J_ENABLED,
    SQL_DIALECT,
    SQLITE_PATH,
)
from core.utils.governance_settings import active_semantic_version

# Ollama 可达性探测超时：仅用于首跑引导，必须短，避免拖慢页面渲染
_OLLAMA_PROBE_TIMEOUT_SECONDS = 1.0


def _ollama_reachable(base_url: str) -> bool:
    """探测 Ollama 服务是否可达（收到任何 HTTP 响应即视为可达）。

    连接失败/超时一律按不可达处理；探测只为触发引导文案，绝不抛异常。
    地址回退链与 core/llm_factory._create_local_llm 一致（base_url →
    OLLAMA_HOST → http://localhost:11434），避免引导误判。
    """
    host = base_url or os.getenv("OLLAMA_HOST", "http://localhost:11434")
    url = host.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=_OLLAMA_PROBE_TIMEOUT_SECONDS) as resp:
            resp.read(1)
        return True
    except urllib.error.HTTPError:
        # 有 HTTP 响应（哪怕 4xx/5xx）说明服务在监听
        return True
    except Exception:
        return False


def _needs_first_run_guidance(active: dict) -> bool:
    """当前 LLM 路线是否不可用（首跑引导触发条件，打包 spec §5.3）。

    本地 Ollama 路线看服务可达性；云端路线看是否配了 API Key。
    未知提供商保持目录的宽容语义（不触发引导）。
    """
    provider = active.get("llm_provider", "")
    if provider in ("ollama", "local"):
        return not _ollama_reachable(active.get("llm_base_url") or "")
    info = LLM_PROVIDERS.get(provider, {})
    if info.get("needs_api_key"):
        return not str(active.get("llm_api_key") or "").strip()
    return False


def show_system_info() -> None:
    ctx = st.session_state.app_context  # 自持：原跨 Tab 依赖 tab1 块内绑定
    render_page_header(_t("系统信息"), _t("系统"))

    # 读取当前生效的配置（ctx.config 快照，未初始化时回落到 .env）
    from app.model_config import _active_model_config
    _active = _active_model_config()
    _current_llm_provider = _active['llm_provider']
    _current_llm_model = _active['llm_model']
    _current_llm_base_url = _active['llm_base_url']
    _current_emb_provider = _active['embedding_provider']
    _current_emb_model = _active['embedding_model']

    # 首跑引导（打包 spec §5.3）：未配置时引导而非崩溃
    if _needs_first_run_guidance(_active):
        # 持久化承诺仅适用于打包（frozen）应用：冻结态 config 启动读 DATA_DIR/.env，
        # 保存跨重启存活；开发态配置会话级（R7），开发者自管根 .env。
        persist_note = _t(
            "保存后自动写入本机配置文件（.env），重启不丢失。"
        ) if getattr(sys, "frozen", False) else _t(
            "保存后本次会话内生效；开发态配置不落盘（重启后回到根 .env，开发者请自管根 .env）。"
        )
        st.info(
            _t("**首次运行引导**：当前模型配置尚不可用。请在下方「模型配置」面板完成配置，{note}"
               ).format(note=persist_note) + "\n"
            + _t("- **本地 Ollama（无需 API Key）**：安装并启动 Ollama，然后拉取两个模型："
                 "`ollama pull gemma4:E4B`（LLM）与 `ollama pull bge-m3:latest`（Embedding）。") + "\n"
            + _t("- **云端 API**：选择云端提供商并填写 API Key；Embedding 建议配 DashScope "
                 "`text-embedding-v3`（可与 LLM 使用同一 Key）。") + "\n"
            + _t("- 未配置可用 Embedding 时，检索回退为 TF-IDF（降级模式，语义检索质量下降）。")
        )

    # 系统状态卡片
    st.markdown(icon_header(_t("配置信息"), "sliders-horizontal", level=4),
                unsafe_allow_html=True)
    config_col1, config_col2 = st.columns(2)
    with config_col1:
        # LLM 配置展示（显示当前生效值 + 标签）
        llm_label = LLM_PROVIDERS.get(_current_llm_provider, {}).get("label", _current_llm_provider)
        st.markdown(
            _t("**LLM 配置**") + "\n"
            + _t("- 提供商：{label}").format(label=llm_label) + "\n"
            + _t("- 模型：{model}").format(model=_current_llm_model) + "\n"
            + _t("- Base URL: {url}").format(
                url=_current_llm_base_url or _t("默认"))
        )

        emb_label = EMBEDDING_PROVIDERS.get(_current_emb_provider, {}).get("label", _current_emb_provider)
        st.markdown(
            _t("**Embedding 配置**") + "\n"
            + _t("- 提供商：{label}").format(label=emb_label) + "\n"
            + _t("- 模型：{model}").format(model=_current_emb_model)
        )

    with config_col2:
        # SQLite 为本地文件库：展示文件路径与连接状态，无主机/端口信息
        db_client = ctx.db_client if ctx else None
        db_status = _t("已连接") if (db_client and db_client.engine) else _t("未连接")
        sqlite_path = getattr(db_client, "path", None) or SQLITE_PATH
        table_count = history_count = _t("未知")
        if db_client and db_client.engine:
            try:
                db_stats = db_client.get_statistics()
                table_count = db_stats.get("total_tables", 0)
                history_count = db_stats.get("total_history", 0)
            except Exception:
                table_count = history_count = _t("未知")
        neo4j_ok = NEO4J_ENABLED and (ctx and ctx.neo4j_client and ctx.neo4j_client.driver)
        neo4j_status = _t("已连接") if neo4j_ok else _t("未连接/未启用")
        storage_mode = (_t("Neo4j/SQLite 双模式") if NEO4J_ENABLED
                        else _t("SQLite 模式"))
        st.markdown(
            _t("**数据库配置**") + "\n"
            + _t("- SQLite: {status}").format(status=db_status) + "\n"
            + _t("- 文件路径：{path}").format(path=sqlite_path) + "\n"
            + _t("- 表数：{tables} ｜ 历史数：{history}").format(
                tables=table_count, history=history_count) + "\n"
            + _t("- Neo4j: {status}").format(status=neo4j_status) + "\n"
            + _t("- SQL 方言：{dialect}").format(dialect=SQL_DIALECT) + "\n"
            + _t("- 存储：{mode}").format(mode=storage_mode)
        )

        st.caption(_t("执行目标：{name}").format(name=BUSINESS_DB_NAME))
        st.markdown(
            _t("**检索配置**") + "\n"
            + _t("- BM25+FAISS 混合检索") + "\n"
            + _t("- Few-Shot: {few_shot} (top {top_k})").format(
                few_shot=_t("已启用") if FEW_SHOT_ENABLED else _t("禁用"),
                top_k=FEW_SHOT_TOP_K)
        )

        from app.pages.governance_settings import current_governance_config
        _gov_cfg = current_governance_config(ctx)
        st.markdown(
            _t("**语义治理**") + "\n"
            + _t("- 治理：{gov} ｜ EXPLAIN 预检：{explain}").format(
                gov=_t("已启用") if _gov_cfg['semantic_governance_enabled'] else _t("已关闭"),
                explain=_t("已启用") if _gov_cfg['sql_explain_enabled'] else _t("已关闭")) + "\n"
            + _t("- 激活语义版本：{version}").format(
                version=active_semantic_version(
                    getattr(ctx, "semantic_registry", None)
                ) or _t("未加载"))
        )

    st.divider()

    # 模型配置 UI 面板
    from app.model_config import render_model_config_panel
    render_model_config_panel()

    st.divider()

    # 语义治理与执行预检配置面板
    from app.pages.governance_settings import show_governance_settings
    show_governance_settings()

    st.divider()

    # 统计信息
    st.markdown(icon_header(_t("统计信息"), "bar-chart-3", level=4),
                unsafe_allow_html=True)
    if ctx and ctx.sql_generator:
        stats = ctx.sql_generator.get_statistics()

        stat_col1, stat_col2, stat_col3 = st.columns(3)
        with stat_col1:
            st.metric(_t("总请求数"), stats.get('total_requests', 0))
        with stat_col2:
            st.metric(_t("成功生成"), stats.get('successful_generations', 0))
        with stat_col3:
            st.metric(_t("失败"), stats.get('failed_generations', 0))

    st.divider()

    # 日志
    st.markdown(icon_header(_t("最近日志"), "file-text", level=4),
                unsafe_allow_html=True)
    try:
        log_file = Path(LOG_FILE)
        if log_file.exists():
            with open(log_file, 'r', encoding='utf-8') as f:
                logs = f.readlines()[-20:]
                st.text("".join(logs))
        else:
            st.info(_t("日志文件不存在"))
    except Exception as e:
        st.write(_t("无法读取日志：{err}").format(err=e))
