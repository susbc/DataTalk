"""共享图谱失效通知，各窗口在下次交互时通过自己的连接刷新索引。"""

import streamlit as st

from app.i18n import _t
from core.database_id import same_database_id
from core.knowledge.graph_versions import GraphRevision, GraphVersions


# 没有指定数据目录的嵌入式上下文沿用进程内通知。
_local_versions = GraphVersions()
_CACHED = ("_graph_update", "_graph_stats", "_live_sync", "_clear_graph_preview", "_graph_manual_ok",
           "_kb_join_profile", "_kb_question_evaluation")
_SESSION = (*_CACHED, "_graph_seen", "_graph_index_pending", "_open_kb_details_id",
            "_graph_version_failed", "_graph_version_offline")


def _discard(keys) -> None:
    for key in keys:
        st.session_state.pop(key, None)


def _version(ctx, *, publish=False) -> GraphRevision:
    versions = getattr(ctx, "graph_versions", None) or _local_versions
    revision = versions.revision(ctx.neo4j_client, publish=publish)
    st.session_state["_graph_version_offline"] = not revision.available
    if publish:
        st.session_state["_graph_version_failed"] = not revision.available
    return revision


def _identity(client) -> tuple:
    return id(client), getattr(client, "user", None)


def show_graph_conversations(name: str, database_id: str | int | None) -> None:
    store = getattr(st.session_state.get("app_context"), "conversation_store", None)
    if store is None or database_id is None:
        return
    try:
        count = store.count_graph_conversations(database_id)
    except Exception:
        st.caption(_t("无法核对关联会话数。"))
    else:
        st.caption(_t("「{name}」已关联 {count} 个会话。").format(name=name, count=count))


def _refresh_index(ctx, revision: GraphRevision) -> None:
    state = st.session_state
    # 刷新期间若又发生写入，保留本次开始时的版本，下次交互重新核对。
    state["_graph_seen"] = (_identity(ctx.neo4j_client), revision)
    try:
        ctx.refresh_knowledge_index()
    except Exception:
        state["_graph_index_pending"] = True
    else:
        state.pop("_graph_index_pending", None)


def follow_graph_updates(ctx) -> None:
    client = getattr(ctx, "neo4j_client", None)
    if not getattr(client, "driver", None):
        _discard(_SESSION)
        return
    state = st.session_state
    previous = state.get("_graph_seen")
    identity = _identity(client)
    if not previous or previous[0] != identity:
        _discard(_SESSION)
        revision = _version(ctx)
        state["_graph_seen"] = (identity, revision)
        initial = getattr(ctx, "initial_graph_revision", None)
        if ((isinstance(initial, GraphRevision) and initial != revision)
                or (previous and isinstance(previous[0], tuple) and previous[0][0] == id(client))):
            _refresh_index(ctx, revision)
        elif getattr(ctx, "graph_index_failed", False) is True:
            state["_graph_index_pending"] = True
        return
    revision = _version(ctx)
    if previous[1] != revision:
        _discard(_CACHED)
        _refresh_index(ctx, revision)


def refresh_graph(message: str = "", *, database_id: str | int | None = None) -> None:
    """仅在写事务成功后调用。失败重试不重复提交、不增加图库版本。"""
    state = st.session_state
    ctx = state.app_context
    revision = _version(ctx, publish=True)
    _refresh_index(ctx, revision)
    state["_graph_upload_generation"] = state.get("_graph_upload_generation", 0) + 1
    state["_graph_update"] = (message or _t("图谱已更新。"), database_id)
    _discard(("_clear_graph_preview", "_graph_stats", "_live_sync", "_graph_manual_ok"))
    st.rerun()


def _refresh_requested(*, notify: bool) -> None:
    """按钮回调在页面重跑前仅执行一次，重试不会再次发送通知。"""
    state = st.session_state
    ctx = state.get("app_context")
    if not getattr(getattr(ctx, "neo4j_client", None), "driver", None):
        return
    if notify:
        _discard(_CACHED)
    _refresh_index(ctx, _version(ctx, publish=notify))
    if notify and not state.get("_graph_index_pending"):
        state["_graph_manual_ok"] = True


def show_manual_index_refresh() -> None:
    """外部工具写入后显式通知一次。失败时共用独立重试入口。"""
    state = st.session_state
    if not getattr(getattr(state.get("app_context"), "neo4j_client", None), "driver", None):
        return
    st.button(_t("重新读取图谱索引"), key="graph_manual_refresh", use_container_width=True,
              disabled=bool(state.get("_graph_index_pending")),
              on_click=_refresh_requested, kwargs={"notify": True},
              help=_t("外部工具修改图谱后，在此重新读取。其他实例会在下次操作时刷新。"))
    if state.pop("_graph_manual_ok", False):
        st.success(_t("已重新读取图谱索引。"))


def show_index_warning() -> None:
    if st.session_state.get("_graph_version_failed") or st.session_state.get("_graph_version_offline"):
        st.warning(_t("暂时无法共享图谱更新通知。其他实例可在图谱状态页重新读取索引。"))
    if st.session_state.get("_graph_index_pending"):
        if st.session_state.get("_graph_update"):
            st.warning(_t("图谱已写入，检索索引刷新失败。请重试刷新，无需重复写入。"))
        else:
            st.warning(_t("检索索引读取失败，请检查图谱连接并重试。"))
        st.button(_t("重试刷新索引"), on_click=_refresh_requested, kwargs={"notify": False})


def _ask_database(database_id) -> None:
    from app.database_catalog import DatabaseCatalog
    from app.pages.chat import _create_conversation

    ctx = st.session_state.app_context
    choices = DatabaseCatalog(ctx).graph_choices or []
    targets = [d for d in choices if same_database_id(d["id"], database_id)]
    if len(targets) != 1 or not ctx.conversation_store:
        st.warning(_t("无法确认目标知识库，请刷新列表后重新选择。"))
        return
    _create_conversation(ctx.conversation_store, database_id, database_name=targets[0]["name"])
    st.session_state.chat_exec_results.clear()
    st.session_state.active_nav = "SQL 对话"
    st.rerun()


def show_update() -> None:
    state = st.session_state
    update = state.get("_graph_update")
    if update:
        message, database_id = update if isinstance(update, tuple) else (update, None)
        st.success(message)
        pending = state.get("_graph_index_pending", False)
        if not pending:
            st.caption(_t("检索索引已就绪。"))
        view, ask, dismiss = st.columns([1, 1, 2])
        if state.get("active_nav") == "知识图谱构建" and view.button(_t("查看知识库")):
            if database_id is not None:
                state["_open_kb_details_id"] = database_id
            state.active_nav = "知识库管理"
            st.rerun()
        if database_id is not None and ask.button(_t("用此库提问"), disabled=pending):
            _ask_database(database_id)
        if dismiss.button(_t("收起本次结果")):
            state.pop("_graph_update", None)
            st.rerun()
    show_index_warning()
