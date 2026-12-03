"""执行历史页面（持久化版）。

数据源为 SQLite `sql_generation_history`（生成时自动落库），
支持在对话中打开（回填为新会话）与 JOIN 关系提取增强。
"""
import streamlit as st

from app.i18n import _t
from app.styles import render_page_header


def _load_history(ctx, limit: int = 100):
    if not (ctx and ctx.db_client and ctx.db_client.engine):
        return []
    try:
        return ctx.db_client.get_history_list(limit=limit)
    except Exception:
        return []


def _open_in_chat(store, record) -> None:
    """把历史记录回填为新会话并切到对话页。"""
    cid = store.create_conversation()
    store.add_message(
        cid, "user", content=record.get("user_query") or "",
    )
    store.add_message(
        cid, "assistant",
        content=_t("（来自执行历史）"),
        sql=record.get("generated_sql"),
        status="success" if record.get("generated_sql") else "error",
        error=record.get("execution_error"),
        meta={"history_id": record.get("id")},
    )
    st.session_state.current_conversation_id = cid
    st.session_state.active_nav = "SQL 对话"
    st.rerun()


def show_history() -> None:
    ctx = st.session_state.app_context
    store = getattr(ctx, "conversation_store", None) if ctx else None
    render_page_header(_t("执行历史"), _t("历史记录"))

    records = _load_history(ctx)

    if not records:
        st.info(_t("暂无历史记录，去「SQL 对话」生成第一条 SQL 吧！"))
        return

    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric(_t("总记录数"), len(records))
    with col2:
        success_count = len([
            r for r in records if r.get("execution_status") == "success"
        ])
        st.metric(_t("执行成功"), success_count)
    with col3:
        st.metric(_t("待执行"), len(records) - success_count)

    st.divider()

    for i, record in enumerate(records):
        query = record.get("user_query") or ""
        title = query[:60] + ("..." if len(query) > 60 else "")
        status = record.get("execution_status") or "pending"
        with st.expander(
            _t("**{no}.** {title}　`{status}`").format(
                no=i + 1, title=title, status=status
            ),
            expanded=(i == 0),
        ):
            st.markdown(_t("**查询:** `{query}`").format(query=query))
            if record.get("generated_sql"):
                st.code(record["generated_sql"], language="sql")
            if record.get("execution_error"):
                st.error(record["execution_error"])

            col1, col2, col3 = st.columns(3)
            with col1:
                if store and st.button(_t("在对话中打开"), key=f"open_{i}",
                                       use_container_width=True):
                    _open_in_chat(store, record)
            with col2:
                if st.button(_t("提取&增强"), key=f"extract_{i}",
                             use_container_width=True):
                    from core.sql.join_extractor import extract_joins_from_sql
                    joins = extract_joins_from_sql(record["generated_sql"] or "")
                    st.session_state[f"extracted_joins_{i}"] = [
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
                    _t("删除"), key=f"delete_{i}", use_container_width=True
                ):
                    ctx.db_client.execute_update(
                        "DELETE FROM sql_generation_history WHERE id = :id",
                        {"id": record["id"]},
                    )
                    st.rerun()

            extracted = st.session_state.get(f"extracted_joins_{i}", [])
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
                if st.button(_t("确认增强到知识图谱"), key=f"confirm_{i}",
                             type="primary", use_container_width=True):
                    if ctx and ctx.neo4j_client and ctx.neo4j_client.driver:
                        import hashlib

                        from core.graph_builder.loader.weight_initializer import (
                            rebalance_with_history,
                        )
                        sql_text = record["generated_sql"] or ""
                        stats = rebalance_with_history(
                            extracted, ctx.neo4j_client,
                            source_sql_id=str(record["id"]),
                            sql_sha256=hashlib.sha256(sql_text.encode("utf-8")).hexdigest(),
                        )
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
