"""会话状态初始化。"""
import uuid

import streamlit as st

from app.connection_check import PendingCheck
from app.database_catalog import DatabaseCatalog
from app.user_prefs import apply_prefs_to_session


def prepare_database_catalog(ctx, *, graph_choices: list[dict] | None = None) -> DatabaseCatalog:
    """在渲染侧栏前消费一次选库操作，侧栏和页头复用同一份最新目录。"""
    catalog = DatabaseCatalog(ctx, graph_choices=graph_choices)
    _apply_database_selection(catalog)
    _check_opened_connection(catalog)
    return catalog


def _apply_database_selection(catalog: DatabaseCatalog) -> None:
    pending = st.session_state.pop("_pending_database_selection", None)
    if not pending:
        return
    cid, updated_at, key, choice = pending
    if cid != st.session_state.get("current_conversation_id"):
        return

    store = getattr(catalog.ctx, "conversation_store", None)
    current = catalog.resolve_selection(choice)
    selected = None
    if store is not None and current and st.session_state.get("initialized"):
        binding = dict(database_id=current["id"], database_name=current["name"],
                       target_revision=current.get("target_revision"))
        if cid is None:
            selected = store.create_conversation(**binding)
        else:
            selected = store.bind_or_create(cid, expected_updated_at=updated_at, **binding)
    if not selected:
        st.session_state.pop(key, None)
        st.session_state["_chat_selection_failed"] = True
    elif selected != cid:
        st.session_state.current_conversation_id = selected
        st.session_state.chat_exec_results.clear()
        if cid:
            st.session_state["_chat_switched"] = selected


def request_connection_check(cid: str) -> None:
    """同一会话再次点击或手动重试时也要检测，普通的脚本刷新则不触发。"""
    st.session_state["_check_connection_cid"] = cid


def cancel_connection_check() -> bool:
    """从当前窗口撤下旧检测，告知后台停止等待或跳过下一步驱动操作。"""
    pending = st.session_state.pop("_pending_live_check", None)
    if pending is None or pending.future.done():
        return False
    pending.cancel()
    return True


def _check_opened_connection(catalog: DatabaseCatalog) -> None:
    """只启动当前活体会话的检测。结果只在渲染线程经绑定校验后发布。"""
    state = st.session_state
    requested = state.pop("_check_connection_cid", None)
    ctx = catalog.ctx
    store = getattr(ctx, "conversation_store", None)
    if not state.get("initialized") or store is None:
        cancel_connection_check()
        for name in ("_opened_live_chat", "_live_checks"):
            state.pop(name, None)
        return

    # 只保留配置和凭据仍匹配的历史检测结果。
    checks = state.get("_live_checks", {})
    catalog.checks = {key: result for key, result in checks.items()
                      if catalog.connection_key(key[0]) == key}
    state["_live_checks"] = catalog.checks
    cid = state.get("current_conversation_id")
    in_chat = cid and state.get("active_nav", "SQL 对话") == "SQL 对话"
    conv = (store.get_conversation(cid) if in_chat else None) or {}
    revision = conv.get("target_revision")
    target = conv.get("database_id")
    key = catalog.connection_key(target) if revision else None
    if key is None or key[1] != revision:
        state.pop("_opened_live_chat", None)
        cancel_connection_check()
        return

    opened = state.get("_opened_live_chat") == (cid, key)
    state["_opened_live_chat"] = (cid, key)
    pending = state.get("_pending_live_check")
    # 同一窗口切到相同目标时可接手进行中的检测，只共享连接状态，不共享会话消息。
    reuse = (pending is not None and pending.owner is ctx and pending.key == key
             and (pending.cid == cid or not pending.future.done()))
    if reuse:
        pending.cid = cid
        # 自动刷新（包括完成时的刷新）沿用首次目录，避免重复查询 Neo4j。
        # 用户主动选库则在进入本函数前已用最新目录核验。
        catalog.__dict__.setdefault("graph_choices", pending.graphs)
        result = pending.read(initial=False)
    else:
        switching = cancel_connection_check()
        if opened and requested != cid and key in catalog.checks:
            return
        probe = getattr(getattr(ctx, "live_manager", None), "check_target_connection", None)
        if not callable(probe):
            return
        pending = PendingCheck(ctx, cid, key)
        state["_pending_live_check"] = pending
        pending.start(probe, switching=switching)
        result = pending.read(initial=not switching)

    if result is None:
        if not reuse:
            pending.graphs = catalog.graph_choices
        catalog.checking = key
        catalog.waiting_for_slot = pending.request.waiting.is_set()
        catalog.check_started = pending.started
        return

    if (state.get("_pending_live_check") is not pending or state.get("app_context") is not ctx
            or state.get("current_conversation_id") != cid):
        return
    state.pop("_pending_live_check", None)
    # 同轮快速返回时要重读本地目录；跨轮返回时已在本轮通过目录和会话核对。
    if not reuse:
        catalog.refresh_live()
        current = store.get_conversation(cid) or {}
        if (current.get("database_id") != target or current.get("target_revision") != revision
                or catalog.connection_key(target) != key):
            catalog.checks.pop(key, None)
            return
    catalog.checks[key] = result


def matches_chat_result(result: dict, scope: tuple | None) -> bool:
    """范围元组尾部是最新执行标记，旧缓存缺少任一绑定时不能就地补认。"""
    session_id = st.session_state.get("session_id")
    return bool(
        session_id and session_id == result.get("_session_id")
        and scope and scope[-1] and scope == result.get("_scope")
    )


def prune_chat_results(store) -> None:
    """同时清理已被其他窗口删除、替换或切库的结果及其 CSV。"""
    cache = st.session_state.get("chat_exec_results")
    if cache:
        scopes = store.message_result_scopes(cache)
        for message_id, result in list(cache.items()):
            if not matches_chat_result(result, scopes.get(message_id)):
                del cache[message_id]


def init_session_state() -> None:
    # 界面偏好（语言 / 夜间模式）：本地持久化 → session_state
    apply_prefs_to_session(st)

    if 'initialized' not in st.session_state:
        st.session_state.initialized = False

    if 'session_id' not in st.session_state:
        st.session_state.session_id = str(uuid.uuid4())

    if 'app_context' not in st.session_state:
        st.session_state.app_context = None

    # 对话工作台
    if 'current_conversation_id' not in st.session_state:
        st.session_state.current_conversation_id = None

    if 'chat_exec_results' not in st.session_state:
        st.session_state.chat_exec_results = {}

    # 遗留：旧版 Tab 页的历史状态（保留兼容，新界面不再写入）
    if 'history' not in st.session_state:
        st.session_state.history = []

    if 'last_sql' not in st.session_state:
        st.session_state.last_sql = None

    if 'last_result' not in st.session_state:
        st.session_state.last_result = None
