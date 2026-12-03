"""对话工作台页面：多轮对话 + 长短期记忆。

布局（对齐工作台设计稿）：
- 页头：会话标题 + 面包屑 + 目标数据库选择
- 对话流：日期分隔、用户气泡右对齐、助手卡片（步骤/SQL/结果/操作）
- 底部输入：st.chat_input（Enter 发送）
- 记忆：短期=最近 N 轮对话注入提示词；长期=滚动摘要+事实周期性巩固
"""
import csv
import io
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import streamlit as st
from loguru import logger

from app.i18n import _t
from app.styles import render_page_header, render_user_bubble
from config import (
    MEMORY_LONGTERM_INTERVAL,
    MEMORY_SHORT_TERM_TURNS,
    MEMORY_SUMMARY_MAX_CHARS,
    NEO4J_ENABLED,
    SQL_DIALECT,
)
from core.live_db import LiveDbError, dialect_label, is_live_dialect, parse_live_target
from core.memory import LongTermMemory, build_memory_context

EXAMPLE_QUERIES = [
    "查询所有用户",
    "查询订单数量",
    "查询金额最大的订单",
    "统计每个用户订单数",
    "查询最近的订单",
]

# 助手头像用 emoji（打包离线环境无外部请求；ui_icons 同款原则）
_ASSISTANT_AVATAR = "🧮"


# ==================== 基础工具 ====================

def _store():
    ctx = st.session_state.get("app_context")
    return getattr(ctx, "conversation_store", None) if ctx else None


def _active_conversation_id(store) -> Optional[str]:
    """当前有效会话 id；无效/不存在时返回 None。

    无副作用——渲染页面绝不自动创建会话（创建只发生在明确的用户动作：
    新建会话按钮 / 发送消息 / 点击示例问题）。
    """
    cid = st.session_state.get("current_conversation_id")
    return cid if (cid and store.get_conversation(cid)) else None


def _create_conversation(store, database_id=None) -> str:
    """显式创建并设为当前会话（用户动作触发）。"""
    cid = store.create_conversation(database_id=database_id)
    st.session_state.current_conversation_id = cid
    return cid


def _auto_title(question: str) -> str:
    text = " ".join(question.split())
    return text[:24] + ("…" if len(text) > 24 else "")


def _date_label(ts: float) -> str:
    day = datetime.fromtimestamp(ts).date()
    today = datetime.now().date()
    if day == today:
        return _t("今天")
    if (today - day).days == 1:
        return _t("昨天")
    return day.strftime("%Y-%m-%d")


def _db_choices(ctx) -> List[Dict[str, Any]]:
    """仅返回图谱中实际存在的知识库；未连接或空图谱时不补固定选项。"""
    if not (NEO4J_ENABLED and ctx and ctx.neo4j_client
            and ctx.neo4j_client.driver):
        return []

    from core.lineage import list_knowledge_bases

    choices: List[Dict[str, Any]] = []
    seen = set()
    try:
        for db in list_knowledge_bases(ctx.neo4j_client):
            db_id = db.get("id")
            name = db.get("name")
            if db_id is None or not name or db_id in seen:
                continue
            dialect = str(db.get("db_type") or "hive").lower()
            choices.append({
                "id": db_id,
                "label": f"{name} ({dialect})",
                "dialect": dialect,
                "name": str(name),
            })
            seen.add(db_id)
    except Exception as e:
        logger.warning(f"获取数据库列表失败：{e}")
        return []
    return choices


def _open_database_page(page: str) -> None:
    st.session_state.active_nav = page


def _render_database_choices(ctx, cid: str | None, current_db) -> Dict[str, Any] | None:
    """提供互斥的图谱和活体数据库目标，活体连接的目录由服务端提供。"""
    graph_choices = _db_choices(ctx)
    manager = getattr(ctx, "live_manager", None)
    try:
        live_choices = manager.list_legacy_targets() if manager else []
    except (LiveDbError, ValueError) as exc:
        logger.warning("读取活体数据库清单失败 ({})", type(exc).__name__)
        live_choices = []

    knowledge_option = _t("不直连（使用知识库）")
    unavailable_option = _t("原活体连接不可用，请重新选择")
    live_by_label = {}
    for choice in live_choices:
        label = f"{choice['name']} · {dialect_label(choice['dialect'])}"
        if choice["can_execute"]:
            label += f" · {_t('服务端配置')}"
        live_by_label[label] = choice

    current_live = current_db if isinstance(current_db, str) and current_db.startswith("live:") else ""
    live_options = [knowledge_option, *live_by_label]
    active_live_label = next((label for label, choice in live_by_label.items()
                              if choice["id"] == current_live), None)
    if current_live and active_live_label is None:
        live_options.append(unavailable_option)
        active_live_label = unavailable_option

    graph_picker = st.empty()
    live_label = st.selectbox(
        _t("活体数据库"), options=live_options, index=live_options.index(active_live_label or knowledge_option),
        key=f"live_db_sel_{cid}", disabled=len(live_options) == 1,
    )
    graph_by_label = {choice["label"]: choice for choice in graph_choices}
    graph_labels = list(graph_by_label)
    default_graph = next((i for i, choice in enumerate(graph_by_label.values())
                          if str(choice["id"]) == str(current_db)), 0)
    graph_label = graph_picker.selectbox(
        _t("目标知识库"), options=graph_labels,
        index=default_graph if graph_labels else None, key=f"db_sel_{cid}",
        disabled=live_label != knowledge_option or not graph_labels,
    )

    if live_label != knowledge_option:
        choice = live_by_label.get(live_label)
        if choice is None:
            st.caption(unavailable_option)
        else:
            st.caption(_t("问询、SQL 生成与优化将使用实时表结构"))
        return choice

    if not live_choices:
        st.button(
            _t("前往数据库配置管理"), key="chat_live_go_settings", use_container_width=True,
            on_click=_open_database_page, args=("数据库配置管理",),
        )
    choice = graph_by_label.get(graph_label)
    if choice is None:
        st.caption(_t("暂无可用知识库"))
        st.button(
            _t("前往知识图谱构建"), key="chat_empty_go_kg",
            type="primary", use_container_width=True,
            on_click=_open_database_page, args=("知识图谱构建",),
        )
        return None

    caption = _t("执行目标：{name}").format(name=choice["name"])
    if is_live_dialect(choice["dialect"]) and (
        manager is None or not manager.is_configured(choice["dialect"])
    ):
        caption += _t("（连接未配置）")
    st.caption(caption)
    return choice


def _assistant_content(result: Dict[str, Any]) -> str:
    """助手消息的自然语言内容（thinking 摘要或状态说明）。"""
    if result.get("thinking"):
        return result["thinking"].strip()[:600]
    if result.get("sql"):
        return _t("已根据你的需求生成 SQL，可执行查看结果。")
    return result.get("error") or _t("生成失败")


def _count_assistant(messages: List[Dict[str, Any]]) -> int:
    return sum(1 for m in messages if m.get("role") == "assistant")


# ==================== 生成 / 执行 / 反馈 ====================

def _run_generation(ctx, store, cid: str, user_query: str,
                    db_choice: Dict[str, Any]) -> None:
    """通过多 Agent 服务处理用户输入并写入消息流（含记忆上下文与长期记忆巩固）。"""
    # 短期记忆 + 长期记忆 → 提示词上下文（在写入本轮用户消息前捕获）
    database_id, dialect = db_choice["id"], db_choice["dialect"]
    live_target = parse_live_target(database_id)
    use_legacy_memory = not live_target and not store.has_other_database_messages(cid, database_id)
    memory_context = build_memory_context(
        store, cid, short_term_turns=MEMORY_SHORT_TERM_TURNS
    ) if use_legacy_memory else ""

    store.add_message(cid, "user", content=user_query, meta={"database_connection_id": database_id})
    conv = store.get_conversation(cid)
    if conv and conv.get("title") in (None, "", "新会话"):
        store.rename_conversation(cid, _auto_title(user_query))

    # 多 Agent 统一入口：Router → Orchestrator → 专业 Agent
    if ctx.agent_service is None:
        st.error(_t("多 Agent 服务未初始化"))
        return

    response = ctx.agent_service.handle_message(
        user_query=user_query,
        conversation_id=cid,
        session_id=st.session_state.session_id,
        conversation_context=memory_context,
        target_database_id=database_id,
        target_dialect=dialect,
    )

    # 从 AgentResponse 中提取 SQL 与执行所需上下文
    sql_artifact = _find_artifact(response, "sql")
    sql = sql_artifact.get("sql") if sql_artifact else None
    artifact_data = sql_artifact or {}

    meta = {
        "history_id": artifact_data.get("history_id"),
        "allowed_tables": artifact_data.get("allowed_tables"),
        "allowed_schemas": artifact_data.get("allowed_schemas"),
        "user_query": artifact_data.get("user_query") or user_query,
        "semantic_version": artifact_data.get("semantic_version"),
        "content_sha256": artifact_data.get("content_sha256"),
        "dialect": artifact_data.get("dialect") or dialect,
        "db_name": db_choice["name"],
        "database_connection_id": database_id,
        # 多 Agent 诊断信息
        "agent": response.agent,
        "intent": response.intent,
        "agent_status": response.status.value,
        "artifacts": [
            {"type": a.type, "data": a.data} for a in response.artifacts
        ],
        "diagnostics": response.diagnostics,
        "db_target": database_id if live_target else None,
    }
    if live_target:
        meta["execution_allowed"] = bool(
            db_choice.get("can_execute") and artifact_data.get("database_id") == database_id
            and meta["dialect"] == dialect
        )
    store.add_message(
        cid, "assistant",
        content=response.content or _assistant_content_from_response(response),
        sql=sql,
        status=_map_agent_status_to_message_status(response, sql),
        error=response.error,
        thinking=_extract_thinking_from_response(response),
        meta=meta,
    )

    # 长期记忆：按间隔巩固滚动摘要与事实（LLM 失败静默降级）
    if use_legacy_memory:
        messages = store.get_messages(cid)
        LongTermMemory(
            ctx.llm,
            interval=MEMORY_LONGTERM_INTERVAL,
            summary_max_chars=MEMORY_SUMMARY_MAX_CHARS,
        ).maybe_consolidate(store, cid, _count_assistant(messages))


def _find_artifact(response, artifact_type: str):
    """在 AgentResponse.artifacts 中查找指定类型的产物。"""
    for artifact in response.artifacts:
        if artifact.type == artifact_type:
            return artifact.data
    return None


def _map_agent_status_to_message_status(response, sql) -> str:
    """将 AgentStatus 映射为现有消息状态。"""
    if sql:
        return "success"
    if response.status.value == "failed":
        return "error"
    if response.status.value == "waiting_for_input":
        return "waiting_for_input"
    return "success"


def _assistant_content_from_response(response) -> str:
    """从 AgentResponse 构造助手消息内容（兜底）。"""
    if response.content:
        return response.content
    if response.error:
        return response.error
    if response.status.value == "waiting_for_input":
        return "请补充说明你的需求。"
    return "任务已完成。"


def _extract_thinking_from_response(response) -> str | None:
    """从 AgentResponse 中提取思考过程（如有）。"""
    data = response.data or {}
    return data.get("thinking")


def _execute_message(ctx, store, msg: Dict[str, Any]) -> None:
    """执行消息中的 SQL，结果缓存到会话状态用于展示与导出。"""
    meta = msg.get("meta") or {}
    sql = msg.get("sql")
    if not sql:
        return
    with st.spinner(_t("⏳ 正在执行 SQL...")):
        start = time.time()
        exec_result = ctx.sql_generator.execute_sql(
            sql=sql,
            history_id=meta.get("history_id"),
            allowed_tables=meta.get("allowed_tables"),
            allowed_schemas=meta.get("allowed_schemas"),
            user_query=meta.get("user_query") or msg.get("content"),
            semantic_version=meta.get("semantic_version"),
            content_sha256=meta.get("content_sha256"),
            session_id=st.session_state.session_id,
            execution_target=meta.get("db_target"),
        )
        duration_ms = int((time.time() - start) * 1000)

    ok = exec_result.get("status") == "success"
    store.update_message_result(
        msg["id"],
        "executed" if ok else "execute_failed",
        row_count=exec_result.get("row_count"),
        error=None if ok else exec_result.get("error"),
        duration_ms=duration_ms,
    )
    exec_result["duration_ms"] = duration_ms
    st.session_state.chat_exec_results[msg["id"]] = exec_result


def _regenerate(ctx, store, cid: str, db_choice: Dict[str, Any]) -> None:
    """重新生成最后一条助手消息（删除后基于最近的用户问题重跑）。"""
    messages = store.get_messages(cid)
    if not messages or messages[-1].get("role") != "assistant":
        st.warning(_t("最后一条消息不是助手回复，无法重新生成"))
        return
    store.delete_message(messages[-1]["id"])
    user_msgs = [m for m in messages[:-1] if m.get("role") == "user"]
    if not user_msgs:
        st.warning(_t("未找到对应的用户问题"))
        return
    with st.spinner(_t("正在重新生成...")):
        _run_generation(ctx, store, cid, user_msgs[-1]["content"], db_choice)


def _set_feedback(store, msg_id: int, value: int) -> None:
    current = (store.get_message(msg_id) or {}).get("feedback") or 0
    store.set_feedback(msg_id, 0 if current == value else value)


def _to_csv(data: List[Dict[str, Any]]) -> str:
    if not data:
        return ""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(data[0].keys()))
    writer.writeheader()
    writer.writerows(data)
    return buffer.getvalue()


# ==================== 渲染 ====================

def _render_welcome(ctx, store, db_choice: Optional[Dict[str, Any]]) -> None:
    """空状态欢迎页：无当前会话也可展示；点示例问题时才创建会话。"""
    st.markdown(f"""
<div class="dt-welcome">
  <h2>{_t("开始一段新的数据对话")}</h2>
  <p>{_t("描述查询需求生成 SQL，或选择下方示例开始。")}</p>
</div>
""", unsafe_allow_html=True)
    cols = st.columns(len(EXAMPLE_QUERIES))
    for col, example in zip(cols, EXAMPLE_QUERIES):
        with col:
            label = _t(example)
            if st.button(label, key=f"example_{example}",
                         use_container_width=True, disabled=db_choice is None):
                cid = (_active_conversation_id(store)
                       or _create_conversation(store, db_choice["id"]))
                with st.spinner(_t("正在生成 SQL...")):
                    _run_generation(ctx, store, cid, label, db_choice)
                st.rerun()


def _render_assistant_message(ctx, store, msg: Dict[str, Any],
                              is_last: bool, db_choice) -> None:
    exec_cache = st.session_state.chat_exec_results.get(msg["id"])
    feedback = msg.get("feedback") or 0
    status = msg.get("status")
    meta = msg.get("meta") or {}
    agent = meta.get("agent", "sql_generation_agent")

    # Agent 类型标签
    agent_labels = {
        "metadata_qa_agent": "数据库问讯",
        "sql_generation_agent": "SQL 生成",
        "sql_optimization_agent": "SQL 优化",
        "dialect_conversion_agent": "方言转换",
        "fallback_agent": "智能助手",
        "router": "需求澄清",
    }
    agent_label = agent_labels.get(agent, "SQL 助手")

    head = ('<div class="dt-assistant-head">'
            f'<span class="dt-assistant-badge">&lt;/&gt;</span> {_t(agent_label)}'
            '</div>')
    st.markdown(head, unsafe_allow_html=True)

    if msg.get("sql") and status in ("success", "executed", "execute_failed"):
        st.markdown(
            f'<div class="dt-steps">{_t("✓ 理解需求　✓ 匹配表结构　✓ 生成 SQL")}</div>',
            unsafe_allow_html=True,
        )

    if msg.get("content") and msg.get("thinking"):
        with st.expander(_t("解读"), expanded=False):
            st.markdown(msg["content"])
    elif msg.get("content") and not msg.get("sql"):
        st.markdown(msg["content"])

    # 元数据类 artifacts 渲染（表列表、表结构、关系统计等）
    artifacts = meta.get("artifacts") or []
    for artifact in artifacts:
        _render_artifact(artifact, msg["id"])

    if msg.get("sql"):
        dialect = meta.get("dialect", SQL_DIALECT)
        st.markdown(
            f'<div class="dt-sql-card"><span class="dt-sql-tag">{dialect}</span>',
            unsafe_allow_html=True,
        )
        st.code(msg["sql"], language="sql")
        st.markdown("</div>", unsafe_allow_html=True)

    if exec_cache:
        ok = exec_cache.get("status") == "success"
        rows = exec_cache.get("row_count", 0)
        duration = exec_cache.get("duration_ms", 0) / 1000
        status_html = (
            f"<span class='dt-result-ok'>{_t('● 执行成功')}</span>" if ok
            else f"<span style='color:#C23A24;font-weight:600'>{_t('● 执行失败')}</span>"
        )
        meta_text = _t("{rows} 行 · {duration:.2f} s").format(
            rows=rows, duration=duration
        )
        st.markdown(
            f'<div class="dt-result-card">'
            f'{_t("📋 查询结果　{status}　{meta}").format(status=status_html, meta=meta_text)}'
            f'</div>',
            unsafe_allow_html=True,
        )
        if ok and exec_cache.get("data"):
            st.dataframe(exec_cache["data"], use_container_width=True,
                         height=min(320, 40 + 35 * len(exec_cache["data"])))
        elif not ok:
            st.error(exec_cache.get("error") or _t("执行失败"))

    # 操作行：主操作宽列，👍/👎 窄列
    n_cols = 4 if (msg.get("sql") and is_last) else 3
    widths = [3, 1, 1, 2] if n_cols == 4 else [3, 1, 1]
    cols = st.columns(widths)
    idx = 0
    if msg.get("sql"):
        message_target = parse_live_target(meta.get("db_target"))
        execution_allowed = meta.get("execution_allowed", True) and not (
            message_target and message_target[1] is not None
        )
        if cols[idx].button(_t("▶ 执行 SQL"), key=f"exec_{msg['id']}",
                            use_container_width=True, disabled=not execution_allowed,
                            help=None if execution_allowed else _t("当前活体目标仅用于问询、生成和优化 SQL")):
            _execute_message(ctx, store, msg)
            st.rerun()
        idx += 1
    up_label = "👍" + (" ✓" if feedback == 1 else "")
    down_label = "👎" + (" ✓" if feedback == -1 else "")
    if cols[idx].button(up_label, key=f"fb_up_{msg['id']}"):
        _set_feedback(store, msg["id"], 1)
        st.rerun()
    if cols[idx + 1].button(down_label, key=f"fb_down_{msg['id']}"):
        _set_feedback(store, msg["id"], -1)
        st.rerun()
    if msg.get("sql") and is_last and n_cols == 4:
        if cols[idx + 2].button(_t("↻ 重新生成"), key=f"regen_{msg['id']}",
                                use_container_width=True, disabled=db_choice is None):
            with st.spinner(_t("正在重新生成...")):
                _regenerate(ctx, store, st.session_state.current_conversation_id,
                            db_choice)
            st.rerun()

    # 导出 CSV（执行成功后可导出）
    if exec_cache and exec_cache.get("status") == "success" and exec_cache.get("data"):
        st.download_button(
            label=_t("⬇ 导出 CSV"),
            data=_to_csv(exec_cache["data"]),
            file_name=f"datatalk_result_{msg['id']}.csv",
            mime="text/csv",
            key=f"csv_{msg['id']}",
        )


def _render_artifact(artifact: Dict[str, Any], message_id: int) -> None:
    """根据 artifacts.type 渲染结构化产物（元数据、优化报告、方言转换等）。"""
    artifact_type = artifact.get("type")
    data = artifact.get("data") or {}

    if artifact_type == "sql":
        # SQL 已通过 msg["sql"] 渲染，此处跳过
        return

    if artifact_type == "table_list":
        tables = data.get("tables") or []
        if tables:
            with st.expander(_t("📋 表列表（{count} 张）").format(count=len(tables)), expanded=True):
                for table in tables[:100]:
                    comment = f"：{table.get('comment')}" if table.get("comment") else ""
                    st.markdown(f"- **{table.get('name')}**{comment}")

    elif artifact_type == "table_schema":
        table = data.get("table") or {}
        columns = data.get("columns") or []
        if columns:
            with st.expander(_t("🗂️ 表结构：{name}").format(name=table.get("name", "")), expanded=True):
                import pandas as pd
                df = pd.DataFrame([
                    {
                        "字段名": c.get("name"),
                        "类型": c.get("data_type"),
                        "主键": "是" if c.get("is_primary_key") else "否",
                        "可空": "是" if c.get("is_nullable") else "否" if c.get("is_nullable") is not None else "-",
                        "注释": c.get("comment") or "-",
                    }
                    for c in columns
                ])
                st.dataframe(df, use_container_width=True, hide_index=True)

    elif artifact_type == "column_list":
        columns = data.get("columns") or []
        if columns:
            with st.expander(_t("🔤 字段列表（{count} 个）").format(count=len(columns)), expanded=True):
                for col in columns[:100]:
                    comment = f"：{col.get('comment')}" if col.get("comment") else ""
                    st.markdown(f"- **{col.get('table_name')}.{col.get('name')}**（{col.get('data_type') or '-'}）{comment}")

    elif artifact_type == "relation_list":
        relations = data.get("relations") or []
        if relations:
            with st.expander(_t("🔗 表关联关系"), expanded=True):
                for rel in relations:
                    st.markdown(
                        f"- {rel.get('from_table')}.{rel.get('from_column') or '?'} = "
                        f"{rel.get('to_table')}.{rel.get('to_column') or '?'}"
                    )

    elif artifact_type == "graph_stats":
        with st.expander(_t("📊 知识图谱统计"), expanded=True):
            col1, col2, col3, col4 = st.columns(4)
            col1.metric("数据库", data.get("databases", 0))
            col2.metric("表", data.get("tables", 0))
            col3.metric("字段", data.get("columns", 0))
            col4.metric("关系", data.get("relationships", 0))

    elif artifact_type == "lineage_graph":
        related = data.get("related_tables") or []
        direction = data.get("direction", "upstream")
        direction_cn = "上游" if direction == "upstream" else "下游"
        if related:
            with st.expander(_t("🧬 {direction}血缘表").format(direction=direction_cn), expanded=True):
                for table in related:
                    comment = f"：{table.get('comment')}" if table.get("comment") else ""
                    st.markdown(f"- **{table.get('name')}**{comment}")

    elif artifact_type == "optimization_report":
        with st.expander(_t("⚡ SQL 优化前后对比"), expanded=True):
            semantic = data.get("semantic_check") or {}
            validation = data.get("validation") or {}
            col1, col2, col3 = st.columns(3)
            col1.metric("潜在问题", len(data.get("issues") or []))
            col2.metric("语义风险", semantic.get("risk_level", "unknown"))
            col3.metric("静态校验", "通过" if validation.get("valid") else "未通过")
            left, right = st.columns(2)
            with left:
                st.caption(_t("原始 SQL · {dialect}").format(dialect=data.get("dialect", "")))
                st.code(data.get("original_sql") or "", language="sql")
            with right:
                st.caption(_t("优化候选 SQL"))
                st.code(data.get("optimized_sql") or "", language="sql")
            for change in data.get("changes") or []:
                st.markdown(f"- **{change.get('type', 'other')}**：{change.get('description', '')}")
            if not semantic.get("equivalent"):
                st.warning(semantic.get("note") or _t("优化候选存在语义差异，请人工核对。"))

    elif artifact_type == "dialect_conversion":
        with st.expander(_t("🔁 SQL 方言转换对比"), expanded=True):
            source = data.get("source_dialect", "")
            target = data.get("target_dialect", "")
            status = data.get("conversion_status", "partial")
            st.caption(_t("{source} → {target} · 状态：{status}").format(
                source=source, target=target, status=status
            ))
            left, right = st.columns(2)
            with left:
                st.caption(_t("源 SQL · {source}").format(source=source))
                st.code(data.get("source_sql") or "", language="sql")
            with right:
                st.caption(_t("目标候选 SQL · {target}").format(target=target))
                st.code(data.get("converted_sql") or "", language="sql")
            for issue in data.get("compatibility_issues") or []:
                st.warning(
                    f"**{issue.get('category')} / {issue.get('name')}**："
                    f"{issue.get('description')}\n\n{issue.get('alternative') or ''}"
                )
            semantic = data.get("semantic_check") or {}
            if not semantic.get("signature_consistent"):
                st.warning(semantic.get("note") or _t("转换候选存在业务语义差异。"))
            for note in data.get("compatibility_notes") or []:
                st.markdown(f"- {note}")
            st.info(_t("转换结果需在目标数据库重新校验和授权，不提供直接执行入口。"))

    elif artifact_type == "clarification":
        # 澄清问题已通过 content 展示，无需额外渲染
        return


def _render_messages(ctx, store, messages: List[Dict[str, Any]],
                     db_choice) -> None:
    last_index = len(messages) - 1
    prev_date = None
    for i, msg in enumerate(messages):
        day = datetime.fromtimestamp(msg["created_at"]).date()
        if day != prev_date:
            st.caption(f"—— {_date_label(msg['created_at'])} ——")
            prev_date = day
        if msg.get("role") == "user":
            with st.chat_message("user"):
                render_user_bubble(msg.get("content") or "")
        else:
            with st.chat_message("assistant", avatar=_ASSISTANT_AVATAR):
                _render_assistant_message(ctx, store, msg, i == last_index,
                                          db_choice)


# ==================== 页面入口 ====================

def show_chat() -> None:
    ctx = st.session_state.get("app_context")
    store = _store()

    if store is None or not st.session_state.get("initialized"):
        st.warning(_t("系统未初始化，请先在侧边栏完成初始化"))
        return

    # 侧边栏「新建会话」请求（仅未初始化时的兜底；正常路径已在侧栏点击时原子创建）
    if st.session_state.pop("pending_new_conversation", False):
        st.session_state.current_conversation_id = store.create_conversation()
        st.rerun()

    # 渲染期绝不自动创建会话：当前 id 失效（被删/被裁剪）则清理并回到空状态
    cid = _active_conversation_id(store)
    if cid is None and st.session_state.get("current_conversation_id"):
        st.session_state.current_conversation_id = None
    conv = (store.get_conversation(cid) if cid else None) or {}

    # ---------- 页头 ----------
    col_title, col_db = st.columns([3, 1])
    with col_title:
        title = conv.get("title") or "新会话"
        if title == "新会话":
            title = _t("新会话")
        render_page_header(title, _t("SQL 对话"))
    with col_db:
        current_db = conv.get("database_id")
        db_choice = _render_database_choices(ctx, cid, current_db)
        if db_choice and cid and str(db_choice["id"]) != str(current_db):
            store.set_database(cid, db_choice["id"])

    # ---------- 对话流 ----------
    messages = store.get_messages(cid) if cid else []
    if not messages:
        _render_welcome(ctx, store, db_choice)
    else:
        _render_messages(ctx, store, messages, db_choice)

    # ---------- 输入 ----------
    prompt = st.chat_input(
        _t("继续提问，或描述你的数据查询需求…"), disabled=db_choice is None
    )
    if prompt:
        if db_choice is None:
            st.warning(_t("请选择可用的活体数据库或知识库"))
            return
        if not ctx.sql_generator:
            st.error(_t("系统尚未就绪，请稍后重试"))
            return
        # 发送消息是会话创建的合法时机之一（空状态下直接提问）
        if cid is None:
            cid = _create_conversation(store, db_choice["id"])
        with st.spinner(_t("正在生成 SQL...")):
            try:
                _run_generation(ctx, store, cid, prompt.strip(), db_choice)
            except Exception as e:
                logger.exception("对话生成失败")
                st.error(_t("生成失败：{err}").format(err=type(e).__name__))
        st.rerun()
