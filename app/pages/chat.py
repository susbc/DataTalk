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
from decimal import Decimal
from typing import Any, Dict, List, Optional

import streamlit as st
from loguru import logger

from app.connection_check import schedule_check_update
from app.database_catalog import DatabaseCatalog, load_graph_choices
from app.database_catalog import choices_by_label as _choices_by_label
from app.i18n import _t
from app.state import matches_chat_result, prepare_database_catalog, prune_chat_results, request_connection_check
from app.styles import render_page_header, render_user_bubble
from config import (
    MEMORY_LONGTERM_INTERVAL,
    MEMORY_SHORT_TERM_TURNS,
    MEMORY_SUMMARY_MAX_CHARS,
    NEO4J_ENABLED,
    SQL_DIALECT,
)
from core.conversation.messages import sql_validation_state
from core.database_id import same_database_id
from core.live_db import LiveDbError, dialect_label, parse_live_target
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
_MAX_CACHED_RESULTS = 20
_MESSAGE_PAGE_SIZE = 50


# ==================== 基础工具 ====================

def _store():
    ctx = st.session_state.get("app_context")
    return getattr(ctx, "conversation_store", None) if ctx else None


def _active_conversation_id(store) -> Optional[str]:
    """只读取当前有效会话，页面刷新不创建会话。"""
    cid = st.session_state.get("current_conversation_id")
    return cid if (cid and store.get_conversation(cid)) else None


def _create_conversation(store, database_id=None, *, target_revision=None, database_name=None) -> str:
    """显式创建并设为当前会话（用户动作触发）。"""
    cid = store.create_conversation(
        database_id=database_id, target_revision=target_revision, database_name=database_name,
    )
    prune_chat_results(store)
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
    return load_graph_choices(ctx, enabled=NEO4J_ENABLED) or []


def _open_database_page(page: str) -> None:
    st.session_state.active_nav = page


def _target_revision(ctx, database_id) -> str | None:
    if not parse_live_target(database_id):
        return None
    manager = getattr(ctx, "live_manager", None)
    if manager is None or not callable(getattr(manager, "target_revision", None)):
        raise LiveDbError("活体连接不可用")
    revision = manager.target_revision(database_id)
    if not isinstance(revision, str) or not revision.strip():
        raise LiveDbError("无法核对活体连接版本")
    return revision


def _target_is_current(ctx, choice: dict) -> bool:
    try:
        return _target_revision(ctx, choice["id"]) == choice.get("target_revision")
    except (LiveDbError, ValueError):
        return False


def _select_database(cid, updated_at, key, options) -> None:
    """回调中的选项来自上次渲染，等本次目录就绪后再决定是否绑定。"""
    choice = options.get(st.session_state.get(key))
    if choice:
        st.session_state["_pending_database_selection"] = (cid, updated_at, key, choice)


def _render_database_choices(
    cid: str | None, conv: dict, catalog: DatabaseCatalog,
) -> Dict[str, Any] | None:
    """提供互斥的图谱和活体数据库目标，活体连接的目录由服务端提供。"""
    current_db = conv.get("database_id")
    require_selection = current_db is None and bool(
        conv.get("message_count") or conv.get("database_id_ambiguous")
    )
    graph_choices = catalog.graph_choices or []
    live_choices = catalog.live.targets if catalog.live else []
    binding = catalog.conversation_target(conv)
    unverified = binding.status == "待核验"

    knowledge_option = _t("不直连（使用知识库）")
    unavailable_option = _t("原活体连接待核验") if unverified else _t("原活体连接不可用，请重新选择")
    labeled_live = []
    for choice in live_choices:
        label = f"{choice['name']} · {dialect_label(choice['dialect'])}"
        if choice["can_execute"]:
            label += f" · {_t('服务端配置')}"
        labeled_live.append({**choice, "label": label})
    live_by_label = _choices_by_label(labeled_live)

    current_live = current_db if isinstance(current_db, str) and current_db.startswith("live:") else ""
    live_options = [knowledge_option, *live_by_label]
    active_live_label = next((label for label, choice in live_by_label.items()
                              if choice["id"] == current_live), None)
    if (active_live_label is not None
            and live_by_label[active_live_label]["target_revision"] != conv.get("target_revision")):
        unavailable_option = _t("原连接已变更或缺少版本，请重新选择")
        active_live_label = None
    if current_live and active_live_label is None:
        live_options.append(unavailable_option)
        active_live_label = unavailable_option

    graph_by_label = _choices_by_label(graph_choices)
    graph_labels = list(graph_by_label)
    default_graph = next((i for i, choice in enumerate(graph_by_label.values())
                          if same_database_id(choice["id"], current_db)), None)
    missing_graph = current_db is not None and not current_live and default_graph is None
    if (default_graph is None and graph_labels and not (missing_graph or require_selection)
            and (not current_live or len(graph_labels) == 1)):
        default_graph = 0
    live_key, graph_key = f"live_db_sel_{cid}", f"db_sel_{cid}"
    switch_help = _t("切换数据库将自动新建会话。要继续原对话，请从侧栏打开。")
    live_selections = dict(live_by_label)
    if default_graph is not None:
        live_selections[knowledge_option] = graph_by_label[graph_labels[default_graph]]
        # 目录暂不可用时下拉框曾为空。恢复已核实的原绑定，避免空状态覆盖 index。
        if current_db is not None and not current_live and st.session_state.get(graph_key) is None:
            st.session_state.pop(graph_key, None)
    graph_picker = st.empty()
    live_label = st.selectbox(
        _t("活体数据库"), options=live_options, index=live_options.index(active_live_label or knowledge_option),
        key=live_key, disabled=len(live_options) == 1, help=switch_help,
        on_change=_select_database, args=(cid, conv.get("updated_at"), live_key, live_selections),
    )
    graph_label = graph_picker.selectbox(
        _t("目标知识库"), options=graph_labels,
        index=default_graph, key=graph_key,
        disabled=live_label != knowledge_option or not graph_labels, help=switch_help,
        on_change=_select_database, args=(cid, conv.get("updated_at"), graph_key, graph_by_label),
    )

    if unverified and (missing_graph or live_label == unavailable_option):
        st.caption(_t("暂时无法核验原数据库，当前会话仅供查看。"))
        st.button(_t("重新核验"), key="chat_recheck_target", use_container_width=True,
                  on_click=request_connection_check, args=(cid,))
        return None

    if live_label != knowledge_option:
        choice = live_by_label.get(live_label)
        if choice is None:
            st.caption(_t("原对话仅供查看。选择可用数据库后将开启新会话。"))
            return None
        if binding.status == "检测中":
            st.caption(_t("正在等待检测名额，空闲后将自动检测…") if catalog.waiting_for_slot
                       else _t("正在检测当前数据库连接…"))
            return None
        if binding.checked_at or callable(getattr(catalog.ctx.live_manager, "check_target_connection", None)):
            caption = _t(binding.status)
            if binding.checked_at:
                caption += " · " + _t("上次检测 {time}").format(time=binding.checked_at)
            st.caption(caption)
            st.button(_t("重新检测"), key="chat_check_connection", use_container_width=True,
                      on_click=request_connection_check, args=(cid,))
            if binding.status != "连接正常":
                if binding.status == "检测超时":
                    st.warning(_t("检测超时，暂时无法确认连接状态。请稍后重试。"))
                elif binding.status == "检测繁忙":
                    st.warning(_t("其他连接正在检测，请稍后重试。"))
                elif binding.status == "连接失败":
                    st.warning(_t("暂时无法连接原数据库。历史消息仍可查看，连接恢复后可继续对话。"))
                return None
        st.caption(_t("问询、SQL 生成与优化将使用实时表结构"))
        return choice

    if not live_choices:
        st.button(
            _t("前往数据库配置管理"), key="chat_live_go_settings", use_container_width=True,
            on_click=_open_database_page, args=("数据库配置管理",),
        )
    choice = graph_by_label.get(graph_label)
    if choice is None:
        if missing_graph:
            st.warning(_t("原知识库不可用，请重新选择。"))
        if graph_labels:
            return None
        st.caption(_t("暂无可用知识库"))
        st.button(
            _t("前往知识图谱构建"), key="chat_empty_go_kg",
            type="primary", use_container_width=True,
            on_click=_open_database_page, args=("知识图谱构建",),
        )
        return None

    st.caption(_t("表结构来自知识库 {name}，查询在本地 SQLite 执行。").format(name=choice["name"]))
    return choice


# ==================== 生成 / 执行 / 反馈 ====================

def _chat_view(cid, choice, tail, conv) -> tuple:
    return (cid, (choice or {}).get("id"), tail, conv.get("updated_at"), (choice or {}).get("target_revision"))


def _run_generation(ctx, store, cid: str, user_query: str,
                    db_choice: Dict[str, Any], *, replace_id: int | None = None,
                    question_id: int | None = None, expected_tail: int | None = None) -> bool:
    with store.generation(cid) as tail:
        if tail is None:
            st.warning(_t("当前会话正在生成回复，请稍后再试。"))
            return False
        if replace_id is not None and tail != replace_id:
            st.warning(_t("会话已更新，未替换原回复。"))
            return False
        current = store.get_conversation(cid)
        # 从页面提交时核对渲染版本。直接调用生成接口时可能还没有渲染过页面。
        try:
            view = st.session_state._chat_view
        except (AttributeError, KeyError):
            view = None
        if (
            not current or (expected_tail is not None and tail != expected_tail)
            or (view and view[0] == cid and view != _chat_view(cid, db_choice, tail, current))
            or current.get("database_id_ambiguous")
            or not _target_is_current(ctx, db_choice)
        ):
            st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
            return False
        # 未显式选库的空白会话在首次提交时才绑定默认选项。
        if current["database_id"] is None and not tail:
            bound = store.bind_or_create(
                cid, db_choice["id"], target_revision=db_choice.get("target_revision"),
                expected_updated_at=current["updated_at"], database_name=db_choice["name"],
            )
            current = store.get_conversation(cid) if bound == cid else None
        if (not current or not same_database_id(current["database_id"], db_choice["id"])
                or current.get("target_revision") != db_choice.get("target_revision")):
            st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
            return False
        return _generate_turn(
            ctx, store, cid, user_query, db_choice, tail, replace_id, question_id, current["updated_at"],
        )


def _generate_turn(ctx, store, cid, user_query, db_choice, tail, replace_id, question_id, updated_at) -> bool:
    """通过多 Agent 服务处理用户输入并写入消息流（含记忆上下文与长期记忆巩固）。"""
    service = ctx.agent_service
    if service is None:
        st.error(_t("多 Agent 服务未初始化"))
        return False
    # 短期记忆 + 长期记忆 → 提示词上下文（在写入本轮用户消息前捕获）
    database_id, dialect = db_choice["id"], db_choice["dialect"]
    live_target = parse_live_target(database_id)
    # 在下一次新提问前才巩固已完成的轮次，避免重试读到本轮旧答案的摘要。
    if not live_target and replace_id is None and tail:
        LongTermMemory(
            getattr(ctx, "llm", None),
            interval=MEMORY_LONGTERM_INTERVAL,
            summary_max_chars=MEMORY_SUMMARY_MAX_CHARS,
        ).maybe_consolidate(
            store, cid, store.count_assistant_messages(cid),
            database_id=database_id, expected_updated_at=updated_at,
        )
    memory_context = build_memory_context(
        store, cid, short_term_turns=MEMORY_SHORT_TERM_TURNS, before_id=question_id,
        database_id=database_id, expected_updated_at=updated_at,
    ) if not live_target else ""

    # 摘要模型运行时其他窗口可以换库或删除消息。继续调用路由和生成前先核对。
    if (store.get_conversation(cid) or {}).get("updated_at") != updated_at:
        st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
        return False
    manager = getattr(service, "context_manager", None)
    context_version = manager.get_context(cid).version if manager is not None else None

    # 多 Agent 统一入口：Router → Orchestrator → 专业 Agent
    response = service.handle_message(
        user_query=user_query,
        conversation_id=cid,
        session_id=st.session_state.session_id,
        conversation_context=memory_context,
        target_database_id=database_id,
        target_revision=db_choice.get("target_revision"),
        target_dialect=dialect,
        before_message_id=question_id,
        defer_context_update=True,
    )
    # 防止把其他会话或其他库的回复重新标记为当前目标。
    artifact_data = _find_artifact(response, "sql") or {}
    task = response.context_update.get("task") or {}
    sources = (artifact_data.get("database_id"), task.get("database_connection_id"))
    if (
        response.diagnostics.get("target_mismatch") or response.conversation_id != cid
        or any(source is not None and not same_database_id(source, database_id) for source in sources)
        or st.session_state.get("current_conversation_id", cid) != cid
        or not _target_is_current(ctx, db_choice)
    ):
        st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
        return False
    sql = artifact_data.get("sql")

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
        "task_tables": (task.get("tables") or [])[:20],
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
    status = _map_agent_status_to_message_status(response, sql)
    if status == "error":
        meta["execution_allowed"] = False
    message = dict(
        content=response.content or _assistant_content_from_response(response),
        sql=sql,
        status=status,
        error=response.error,
        thinking=_extract_thinking_from_response(response),
        meta=meta,
    )
    if replace_id is not None:
        if status != "success" or not sql or sql_validation_state(message)[0] in {"failed", "pending"}:
            st.warning(_t("重新生成未成功，已保留原回复。"))
            return False
        reply_id = store.replace_last_assistant(
            cid, replace_id, question_id=question_id, expected_updated_at=updated_at,
            target_revision=db_choice.get("target_revision"), **message,
        )
        if not reply_id:
            st.warning(_t("会话已更新，未替换原回复。"))
            return False
        st.session_state.chat_exec_results.pop(replace_id, None)
    else:
        reply_id = store.append_turn(
            cid, tail, question=user_query, title=_auto_title(user_query),
            database_id=database_id, target_revision=db_choice.get("target_revision"),
            expected_updated_at=updated_at, **message,
        )
        if not reply_id:
            st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
            return False
    save_context = getattr(service, "save_response_context", None)
    if save_context:
        save_context(cid, response, expected_reply_id=reply_id, expected_version=context_version)
    return True


def _find_artifact(response, artifact_type: str):
    """在 AgentResponse.artifacts 中查找指定类型的产物。"""
    for artifact in response.artifacts:
        if artifact.type == artifact_type:
            return artifact.data
    return None


def _map_agent_status_to_message_status(response, sql) -> str:
    """将 AgentStatus 映射为现有消息状态。"""
    if response.status.value == "failed":
        return "error"
    if response.status.value == "waiting_for_input":
        return "waiting_for_input"
    if sql:
        candidate = _find_artifact(response, "sql") or {}
        if (candidate.get("validation") or {}).get("valid") is False or candidate.get("executable") is False:
            return "error"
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


def _validation_warning(msg: Dict[str, Any]) -> str:
    state, reason = sql_validation_state(msg)
    if state == "failed":
        return reason or _t("SQL 校验未通过，无法执行。")
    if state == "pending":
        return _t("SQL 尚未通过校验，无法执行。")
    return ""


def _target_restriction(msg: dict, db_choice: dict | None = None) -> str:
    meta = msg.get("meta") or {}
    execution_target = meta.get("db_target")
    source = meta.get("database_connection_id")
    if source is None:
        source = execution_target
    target = parse_live_target(execution_target)
    # 缺失活体执行标识会让执行器改用本地 SQLite。两种目标信息必须一致。
    live = execution_target is not None or str(source).startswith("live:")
    if msg.get("meta_invalid") or meta.get("history_preview") or (
        live and (not target or source != execution_target or not meta.get("target_revision")
                  or meta["target_revision"] != (db_choice or {}).get("target_revision"))
    ):
        return _t("无法确认原执行目标或会话，请选择目标后重新生成。")
    selected = (db_choice or {}).get("id")
    if (
        (source is not None and not same_database_id(source, selected))
        or (source is None and parse_live_target(selected))
    ):
        return _t("请切回原数据库后执行 SQL。")
    if not meta.get("execution_allowed", True) or (
        target and (target[1] is not None or not (db_choice or {}).get("can_execute"))
    ):
        return _t("当前活体目标仅用于问询、生成和优化 SQL")
    return ""


def _execution_block_reason(msg: dict, db_choice: dict | None = None) -> str:
    """按钮和点击处理使用相同限制。执行器仍独立复核。"""
    return _validation_warning(msg) or _target_restriction(msg, db_choice)


def _execute_message(ctx, store, msg: dict, db_choice: dict | None = None) -> bool:
    """执行消息中的 SQL，结果缓存到会话状态用于展示与导出。"""
    if db_choice is None or not msg.get("sql") or _execution_block_reason(msg, db_choice):
        return False
    cache = st.session_state.chat_exec_results
    current = store.get_message(msg["id"])
    cid = msg["conversation_id"]
    if (
        not current or current["role"] != "assistant" or current["conversation_id"] != cid
        or st.session_state.get("current_conversation_id", cid) != cid
        or current["sql"] != msg["sql"] or _execution_block_reason(current, db_choice)
        or not same_database_id(current["conversation_database_id"], db_choice["id"])
        or current.get("conversation_target_revision") != db_choice.get("target_revision")
        or not _target_is_current(ctx, db_choice)
    ):
        st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
        return False
    session_id = st.session_state.session_id
    target = (cid, current["conversation_database_id"])
    execution_id = None

    def begin_execution() -> bool:
        nonlocal execution_id
        execution_id = store.begin_message_execution(msg["id"], current["sql"], expected_target=target)
        if not execution_id:
            return False
        cache.pop(msg["id"], None)
        return True

    meta = current["meta"]
    options = {}
    if meta.get("history_id") is not None:
        # 先由执行器复核会话、历史和目标。被拒绝的请求不能撤销另一窗口的执行标识。
        options = {"before_execute": begin_execution, "expected_database_id": target[1]}
    elif not begin_execution():
        st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
        return False
    if meta.get("db_target"):
        options["expected_target_revision"] = meta["target_revision"]
    with st.spinner(_t("⏳ 正在执行 SQL...")):
        start = time.monotonic()
        try:
            exec_result = ctx.sql_generator.execute_sql(
                sql=current["sql"],
                history_id=meta.get("history_id"),
                allowed_tables=meta.get("allowed_tables"),
                allowed_schemas=meta.get("allowed_schemas"),
                user_query=meta.get("user_query") or current.get("content"),
                semantic_version=meta.get("semantic_version"),
                content_sha256=meta.get("content_sha256"),
                session_id=session_id,
                execution_target=meta.get("db_target"),
                **options,
            )
        except Exception as exc:
            logger.warning("SQL 执行异常 ({})", type(exc).__name__)
            exec_result = {"status": "error", "error": _t("执行失败")}
        duration_ms = int((time.monotonic() - start) * 1000)

    if not execution_id:
        st.warning(exec_result.get("error") or _t("无法确认原执行目标或会话，请选择目标后重新生成。"))
        return False
    ok = exec_result.get("status") == "success"
    status = "executed" if ok else "execute_failed"
    if (st.session_state.get("session_id") != session_id
            or not _target_is_current(ctx, db_choice)
            or st.session_state.get("current_conversation_id", cid) != cid):
        st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
        return False
    updated = store.update_message_result(
        msg["id"],
        status,
        row_count=exec_result.get("row_count"),
        error=None if ok else exec_result.get("error"),
        duration_ms=duration_ms,
        expected_target=target, execution_id=execution_id,
    )
    if not updated:
        st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
        return False
    # 执行器可能复用返回对象，CSV 仅附着在本次执行的独立缓存中。
    cache[msg["id"]] = {
        **exec_result, "duration_ms": duration_ms,
        "_session_id": session_id,
        "_scope": (*target, current["conversation_target_revision"], current["sql"], status,
                   exec_result.get("row_count"), duration_ms, execution_id),
    }
    while len(cache) > _MAX_CACHED_RESULTS:
        cache.pop(next(iter(cache)))
    return True


def _regenerate(ctx, store, cid: str, db_choice: Dict[str, Any], *,
                expected_id: int | None = None) -> bool:
    """复用已有问题。模型调用期间不删除旧回复，也不持有数据库写锁。"""
    messages = store.get_messages(cid, limit=2)
    if not messages or messages[-1].get("role") != "assistant":
        st.warning(_t("最后一条消息不是助手回复，无法重新生成"))
        return False
    if len(messages) != 2 or messages[0].get("role") != "user":
        st.warning(_t("未找到对应的用户问题"))
        return False
    question, previous = messages
    if (
        (expected_id is not None and previous["id"] != expected_id)
        or previous["meta"].get("question_id", question["id"]) != question["id"]
    ):
        st.warning(_t("会话已更新，未替换原回复。"))
        return False
    for item in messages:
        meta = item.get("meta") or {}
        sources = (meta.get("database_connection_id"), meta.get("db_target"))
        if (item.get("meta_invalid")
                or any(source is not None and not same_database_id(source, db_choice["id"]) for source in sources)
                or meta.get("target_revision") != db_choice.get("target_revision")):
            st.warning(_t("请切回原数据库后重新生成。"))
            return False
    try:
        with st.spinner(_t("正在重新生成...")):
            return _run_generation(
                ctx, store, cid, question["content"], db_choice,
                question_id=question["id"], replace_id=previous["id"],
            )
    except Exception as exc:
        logger.warning("重新生成异常 ({})", type(exc).__name__)
        st.warning(_t("重新生成未成功，已保留原回复。"))
        return False


def _set_feedback(store, msg_id: int, value: int) -> None:
    current = (store.get_message(msg_id) or {}).get("feedback") or 0
    store.set_feedback(msg_id, 0 if current == value else value)


def _display_rows(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """防止含空值的大整数列被转成浮点数，精确小数也保留原始位数。"""
    exact = {
        key for row in data for key, value in row.items()
        if isinstance(value, Decimal) or (isinstance(value, int) and abs(value) >= 2**53)
    }
    if not exact:
        return data
    return [
        {key: str(value) if key in exact and value is not None else value for key, value in row.items()}
        for row in data
    ]


def _to_csv(data: List[Dict[str, Any]]) -> str:
    if not data:
        return ""
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(data[0].keys()))
    writer.writeheader()
    writer.writerows(data)
    return buffer.getvalue()


# ==================== 渲染 ====================

def _render_welcome(ctx, store, db_choice: Optional[Dict[str, Any]], *, stale: bool = False) -> None:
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
                if stale or db_choice is None:
                    st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
                    return
                cid = (_active_conversation_id(store) or _create_conversation(
                    store, db_choice["id"], target_revision=db_choice.get("target_revision"),
                    database_name=db_choice["name"],
                ))
                with st.spinner(_t("正在生成 SQL...")):
                    if _run_generation(ctx, store, cid, label, db_choice, expected_tail=0):
                        st.rerun()


def _render_assistant_message(ctx, store, msg: Dict[str, Any],
                              is_last: bool, db_choice, *, stale: bool = False,
                              checking: bool = False,
                              session_sql: dict[int, str] | None = None) -> None:
    exec_cache = None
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

    if msg.get("sql"):
        warning = _validation_warning(msg)
        blocked_reason = _t("正在检测当前数据库连接…") if checking else warning or _target_restriction(msg, db_choice)
        if not blocked_reason and db_choice is None:
            blocked_reason = _t("请选择可用的活体数据库或知识库")
        cache = st.session_state.chat_exec_results
        # 复测期间隐藏结果，检测完成后再按原会话和执行标识校验。
        exec_cache = None if checking else cache.get(msg["id"])
        if exec_cache:
            selected = db_choice["id"] if db_choice else None
            scope = (msg["conversation_id"], selected, meta.get("target_revision"), msg["sql"], status,
                     msg.get("row_count"), msg.get("duration_ms"), meta.get("_execution_id"))
            if blocked_reason or not matches_chat_result(exec_cache, scope):
                cache.pop(msg["id"])
                exec_cache = None
        history_id = meta.get("history_id")
        if history_id is not None and (
            type(history_id) is not int or (session_sql or {}).get(history_id) != msg["sql"]
        ):
            blocked_reason = blocked_reason or _t("无法确认原执行目标或会话，请选择目标后重新生成。")
        if warning:
            st.warning(warning)
        elif status in ("success", "executed", "execute_failed"):
            steps = _t("✓ 已生成 SQL")
            if sql_validation_state(msg)[0] == "passed":
                steps += _t("　✓ SQL 结构校验通过")
            st.markdown(f'<div class="dt-steps">{steps}</div>', unsafe_allow_html=True)
            if is_last and status == "success" and not blocked_reason:
                st.caption(_t("执行前请核对筛选条件、关联键和统计口径。"))
            for artifact in meta.get("artifacts") or []:
                if artifact.get("type") == "sql":
                    validation = (artifact.get("data") or {}).get("validation") or {}
                    for note in validation.get("business_adjustments") or []:
                        st.caption(_t(note) if isinstance(note, str) else note)
                    for note in validation.get("business_warnings") or []:
                        st.warning(_t(note) if isinstance(note, str) else note)
                    break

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

    # 结果区仍在操作按钮上方，但按钮可能使本次渲染中的旧结果和下载同时失效。
    result_slot = st.container() if exec_cache else None

    # 操作行：主操作宽列，👍/👎 窄列
    n_cols = 4 if (msg.get("sql") and is_last) else 3
    widths = [3, 1, 1, 2] if n_cols == 4 else [3, 1, 1]
    cols = st.columns(widths)
    idx = 0
    if msg.get("sql"):
        if cols[idx].button(_t("▶ 执行 SQL"), key=f"exec_{msg['id']}",
                            use_container_width=True, disabled=bool(blocked_reason),
                            help=blocked_reason or None):
            if stale:
                st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
            elif _execute_message(ctx, store, msg, db_choice):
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
                                use_container_width=True, disabled=db_choice is None or bool(msg.get("meta_invalid"))):
            if stale or not db_choice:
                st.warning(_t("消息或目标数据库已更改，请刷新后重试。"))
            elif _regenerate(ctx, store, st.session_state.current_conversation_id, db_choice,
                             expected_id=msg["id"]):
                st.rerun()

    if not exec_cache or cache.get(msg["id"]) is not exec_cache:
        return
    with result_slot:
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
        for note in exec_cache.get("semantic_warnings") or []:
            st.warning(note)
        if ok and exec_cache.get("data"):
            if exec_cache.get("truncated"):
                st.warning(_t("查询结果已截断，页面和 CSV 仅包含前 {rows} 行。").format(rows=rows))
            st.dataframe(_display_rows(exec_cache["data"]), use_container_width=True,
                         height=min(320, 40 + 35 * len(exec_cache["data"])))
        elif not ok:
            st.error(exec_cache.get("error") or _t("执行失败"))

    # 导出 CSV（执行成功后可导出）
    if ok and exec_cache.get("data"):
        # 对相同结果只序列化一次。重新执行、删除、淘汰时随结果一并失效。
        if "_csv" not in exec_cache:
            exec_cache["_csv"] = _to_csv(exec_cache["data"])
        st.download_button(
            label=_t("⬇ 导出 CSV"),
            data=exec_cache["_csv"],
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
                     db_choice, *, stale: bool = False, checking: bool = False) -> None:
    last_index = len(messages) - 1
    prev_date = None
    history_ids = [
        hid for msg in messages
        if msg.get("sql") and type(hid := (msg.get("meta") or {}).get("history_id")) is int
    ]
    session_sql = {}
    if history_ids:
        client = getattr(getattr(ctx, "sql_generator", None), "db_client", None)
        if client is not None:
            session_sql = client.session_history_sql(st.session_state.session_id, history_ids)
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
                                          db_choice, stale=stale, checking=checking, session_sql=session_sql)


# ==================== 页面入口 ====================

def show_chat(catalog: DatabaseCatalog | None = None) -> None:
    ctx = st.session_state.get("app_context")
    store = _store()

    if store is None or not st.session_state.get("initialized"):
        st.warning(_t("系统未初始化，请先在侧边栏完成初始化"))
        return

    if catalog is None:
        catalog = prepare_database_catalog(ctx, graph_choices=_db_choices(ctx))

    # 侧边栏「新建会话」请求（仅未初始化时的兜底；正常路径已在侧栏点击时原子创建）
    if st.session_state.pop("pending_new_conversation", False):
        _create_conversation(store)
        st.rerun()

    # 渲染期绝不自动创建会话：当前 id 失效（被删/被裁剪）则清理并回到空状态
    cid = st.session_state.get("current_conversation_id")
    conv = (store.get_conversation(cid) if cid else None) or {}
    if cid and not conv:
        cid = st.session_state.current_conversation_id = None

    # ---------- 页头 ----------
    col_title, col_db = st.columns([3, 1])
    with col_title:
        title = conv.get("title") or "新会话"
        if title == "新会话":
            title = _t("新会话")
        render_page_header(title, _t("SQL 对话"))
    with col_db:
        current_db = conv.get("database_id")
        db_choice = _render_database_choices(cid, conv, catalog)
        if db_choice and (current_db is not None or conv.get("message_count")) and (
            not same_database_id(db_choice["id"], current_db)
            or db_choice.get("target_revision") != conv.get("target_revision")
        ):
            # 目录或其他窗口更新后，旧控件残留的选择不能修改已有会话。
            db_choice = None
            st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
    if st.session_state.pop("_chat_selection_failed", False):
        st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
    if cid and st.session_state.pop("_chat_switched", None) == cid:
        st.info(_t("已为所选数据库新建会话。原对话保留在侧栏。"))

    # ---------- 对话流 ----------
    if st.session_state.get("_chat_window_cid") != cid:
        st.session_state.chat_exec_results.clear()
        st.session_state["_chat_window_cid"] = cid
        st.session_state["_chat_window_limit"] = _MESSAGE_PAGE_SIZE
    limit = st.session_state.get("_chat_window_limit", _MESSAGE_PAGE_SIZE)
    messages = store.get_messages(cid, limit=limit + 1) if cid else []
    if len(messages) > limit:
        if st.button(_t("加载更早的消息"), key=f"chat_older_{cid}"):
            st.session_state["_chat_window_limit"] = limit + _MESSAGE_PAGE_SIZE
            st.rerun()
        messages = messages[-limit:]
    # 删除较早消息或同一连接改指新库时，尾消息可能不变。
    tail = messages[-1]["id"] if messages else 0
    view = _chat_view(cid, db_choice, tail, conv)
    previous_view = st.session_state.get("_chat_view", view)
    stale = previous_view != view
    st.session_state["_chat_view"] = view
    prune_chat_results(store)
    if not messages:
        _render_welcome(ctx, store, db_choice, stale=stale)
    else:
        _render_messages(ctx, store, messages, db_choice, stale=stale, checking=catalog.checking is not None)

    # ---------- 输入 ----------
    prompt = st.chat_input(
        _t("继续提问，或描述你的数据查询需求…"), key=f"chat_prompt_{cid}", disabled=db_choice is None
    )
    if catalog.checking is not None:
        schedule_check_update(time.monotonic() - catalog.check_started)
    # 切换时隔离草稿。旧控件刚提交的消息也不能无提示地丢弃或投递到新会话。
    if previous_view[0] != cid and st.session_state.get(f"chat_prompt_{previous_view[0]}"):
        st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
        return
    if prompt:
        if stale:
            st.warning(_t("会话或目标数据库已更改，请核对后重新提问。"))
            return
        if db_choice is None:
            st.warning(_t("请选择可用的活体数据库或知识库"))
            return
        if not ctx.sql_generator:
            st.error(_t("系统尚未就绪，请稍后重试"))
            return
        # 发送消息是会话创建的合法时机之一（空状态下直接提问）
        if cid is None:
            cid = _create_conversation(
                store, db_choice["id"], target_revision=db_choice.get("target_revision"),
                database_name=db_choice["name"],
            )
        with st.spinner(_t("正在生成 SQL...")):
            try:
                if _run_generation(ctx, store, cid, prompt.strip(), db_choice, expected_tail=tail):
                    st.rerun()
            except Exception as e:
                logger.warning("对话生成失败 ({})", type(e).__name__)
                st.error(_t("生成失败：{err}").format(err=type(e).__name__))
