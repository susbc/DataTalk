"""执行历史页面（持久化版）。

数据源为 SQLite `sql_generation_history`，
支持在对话中打开（回填为新会话）与 JOIN 关系提取增强。
"""
import hashlib
import json

import streamlit as st

from app.i18n import _t
from app.state import prune_chat_results
from app.styles import render_page_header
from core.history.sqlite_client import HISTORY_SNAPSHOT_FIELDS, delete_history_snapshot

_PAGE_SIZE = 100


def _load_history(ctx, page: int):
    if not (ctx and ctx.db_client and ctx.db_client.engine):
        return []
    try:
        return ctx.db_client.get_history_list(limit=_PAGE_SIZE, offset=(page - 1) * _PAGE_SIZE)
    except Exception:
        return []


def _open_in_chat(store, record) -> None:
    """把历史记录回填为新会话并切到对话页。"""
    ambiguous = record.get("target_database_id_ambiguous")
    target = None if ambiguous else record.get("target_database_id")
    cid = store.create_conversation(database_id=target)
    prune_chat_results(store)
    validation = record.get("validation_status")
    # 执行历史不保留外部连接身份。未知来源和其他会话的记录只允许查看。
    local = (
        not ambiguous and record.get("is_live_target") == 0 and record.get("sql_dialect") == "sqlite"
        and record.get("session_id") == st.session_state.session_id and validation == "success"
    )
    store.add_message(
        cid, "user", content=record.get("user_query") or "",
        meta={"database_connection_id": target, "history_preview": not local},
    )
    store.add_message(
        cid, "assistant",
        content=_t("（来自执行历史）"),
        sql=record.get("generated_sql"),
        status="error" if validation == "fail" or not record.get("generated_sql") else "success",
        error=record.get("validation_error") if validation == "fail" else record.get("execution_error"),
        meta={
            "history_id": record.get("id"), "dialect": record.get("sql_dialect"),
            "database_connection_id": target,
            "history_preview": not local, "user_query": record.get("user_query"),
            "diagnostics": {"validation_valid": {"success": True, "fail": False}.get(validation)},
        },
    )
    st.session_state.current_conversation_id = cid
    st.session_state.active_nav = "SQL 对话"
    st.rerun()


def _history_key(record) -> str:
    """重跑时即使记录位置改变，按钮事件和 JOIN 预览也只对应原始 SQL。"""
    # 时间仅用于排序，校正它不改变操作目标。
    scope = [record.get(k) for k in HISTORY_SNAPSHOT_FIELDS if k != "created_at"]
    digest = hashlib.sha256(json.dumps(scope).encode("utf-8")).hexdigest()
    return f"{record['id']}_{digest}"


def show_history() -> None:
    ctx = st.session_state.app_context
    store = getattr(ctx, "conversation_store", None) if ctx else None
    render_page_header(_t("执行历史"), _t("历史记录"))

    page = st.session_state.get("_history_page", 1)
    records = _load_history(ctx, page)
    if not records and page > 1:
        # 其他窗口或本页的删除可能清空最后一页。
        page = st.session_state["_history_page"] = 1
        records = _load_history(ctx, page)
    previews = st.session_state.setdefault("_history_join_previews", {})
    for key in set(previews).difference(_history_key(r) for r in records):
        del previews[key]

    if not records:
        st.info(_t("暂无历史记录，去「SQL 对话」生成第一条 SQL 吧！"))
        return

    summary = records[0]
    total = summary.get("total_records", len(records))
    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric(_t("总记录数"), total)
    with col2:
        st.metric(_t("执行成功"), summary.get("successful_records", 0))
    with col3:
        st.metric(_t("待执行"), summary.get("pending_records", 0))
    if total > _PAGE_SIZE:
        st.number_input(_t("页码"), min_value=1, max_value=(total - 1) // _PAGE_SIZE + 1,
                        step=1, key="_history_page")

    st.divider()

    for i, record in enumerate(records):
        key = _history_key(record)
        query = record.get("user_query") or ""
        title = query[:60] + ("..." if len(query) > 60 else "")
        status = record.get("execution_status") or "pending"
        if record.get("validation_status") == "fail":
            status = _t("校验失败")
        with st.expander(
            _t("**{no}.** {title}　`{status}`").format(
                no=(page - 1) * _PAGE_SIZE + i + 1, title=title, status=status
            ),
            expanded=(i == 0),
        ):
            st.markdown(_t("**查询:** `{query}`").format(query=query))
            if record.get("generated_sql"):
                st.code(record["generated_sql"], language="sql")
            if record.get("validation_status") == "fail":
                st.warning(record.get("validation_error") or _t("SQL 校验未通过，无法执行。"))
            if record.get("execution_error"):
                st.error(record["execution_error"])

            col1, col2, col3 = st.columns(3)
            with col1:
                if store and st.button(_t("在对话中打开"), key=f"open_{key}",
                                       use_container_width=True):
                    latest = ctx.db_client.get_history_detail(record["id"])
                    if not latest or _history_key(latest) != key:
                        previews.pop(key, None)
                        st.warning(_t("历史记录已变化，请刷新后重试。"))
                        continue
                    _open_in_chat(store, latest)
            with col2:
                if st.button(_t("提取&增强"), key=f"extract_{key}",
                             use_container_width=True):
                    from core.sql.join_extractor import extract_joins_from_sql
                    dialect = record.get("sql_dialect") or "mysql"
                    dialect = {"postgresql": "postgres", "sparksql": "spark"}.get(dialect, dialect)
                    joins = extract_joins_from_sql(record["generated_sql"] or "", dialect=dialect)
                    previews[key] = [
                        {
                            "left_table": jn.left_table,
                            "right_table": jn.right_table,
                            "join_type": jn.join_type,
                            "join_condition": jn.join_condition,
                            "from_column": jn.from_column,
                            "to_column": jn.to_column,
                            "extra_condition": jn.extra_condition,
                        }
                        for jn in joins
                    ] if joins else []
            with col3:
                if ctx and ctx.db_client and st.button(
                    _t("删除"), key=f"delete_{key}", use_container_width=True
                ):
                    if delete_history_snapshot(ctx.db_client, record):
                        previews.pop(key, None)
                        st.rerun()
                    else:
                        st.warning(_t("历史记录未删除，请刷新后重试。"))

            extracted = previews.get(key)
            if extracted:
                st.markdown(
                    _t("提取到 {n} 个 JOIN 关系：").format(n=len(extracted))
                )
                for j, join in enumerate(extracted):
                    st.markdown(
                        f"  **{j + 1}.** `{join['left_table']}` → "
                        f"`{join['right_table']}` ({join['join_type']}) — "
                        f"ON `{join['join_condition']}`"
                    )
                if st.button(_t("确认增强到知识图谱"), key=f"confirm_{key}",
                             type="primary", use_container_width=True):
                    if ctx and ctx.neo4j_client and ctx.neo4j_client.driver:
                        from core.graph_builder.loader.weight_initializer import (
                            rebalance_with_history,
                        )
                        latest = ctx.db_client.get_history_detail(record["id"])
                        if not latest or _history_key(latest) != key:
                            previews.pop(key, None)
                            st.warning(_t("历史记录已变化，请重新提取 JOIN 关系。"))
                            continue
                        target = latest.get("target_database_id")
                        if (
                            latest.get("is_live_target") != 0 or latest.get("validation_status") != "success"
                            or latest.get("target_database_id_ambiguous")
                            or target is None or not str(target).strip() or str(target).startswith("live:")
                            or latest.get("governance_validated") or latest.get("semantic_datasource")
                        ):
                            previews.pop(key, None)
                            st.warning(_t("无法确认原知识库或 SQL 校验未通过，未增强图谱。"))
                            continue
                        sql_text = latest["generated_sql"]
                        try:
                            stats = rebalance_with_history(
                                extracted, ctx.neo4j_client, database_id=target,
                                source_sql_id=str(latest["id"]),
                                sql_sha256=hashlib.sha256(sql_text.encode("utf-8")).hexdigest(),
                            )
                        except Exception:
                            st.warning(_t("无法在原知识库确认 JOIN 关系，请核对表和字段后重试。"))
                            continue
                        if stats.get("duplicate"):
                            st.info(_t("该历史 SQL 已完成增强，本次未重复增加权重"))
                        else:
                            st.success(
                                _t("增强完成：更新 {u} 条，新建 {c} 条关系").format(
                                    u=stats['updated'], c=stats['created']
                                )
                            )
                    else:
                        st.warning(_t("Neo4j 未连接，无法增强"))
