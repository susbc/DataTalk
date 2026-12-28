"""Streamlit 标签页会一同重跑，统计只在用户请求时读取。"""
import streamlit as st

from app.i18n import _t
from app.graph_updates import show_manual_index_refresh
from app.ui_icons import icon_header
from core.knowledge.visibility import TABLE_DESCRIPTION

_STATS = """
    CALL { MATCH (d:Database) RETURN count(d) AS databases }
    CALL { MATCH (t:Table) RETURN count(t) AS tables }
    CALL { MATCH (c:Column) RETURN count(c) AS columns }
    CALL { MATCH (bc:BusinessConcept) RETURN count(bc) AS concepts }
    CALL { MATCH ()-[r]->() RETURN count(r) AS relationships }
    RETURN databases, tables, columns, concepts, relationships
"""
_LABELS = """
    MATCH (n) RETURN labels(n)[0] AS label, count(n) AS count ORDER BY count DESC
"""
_RECENT = f"""
    MATCH (t:Table) WHERE NOT coalesce(t.schema_retired, false)
    RETURN t.name AS name,
           {TABLE_DESCRIPTION} AS description,
           t.database AS database
    ORDER BY coalesce(t.updated_at,t.created_at) DESC LIMIT 10
"""


def render_graph_status(client):
    st.markdown(icon_header(_t("Neo4j 图谱状态"), "bar-chart-3", level=4), unsafe_allow_html=True)
    if not getattr(client, "driver", None):
        st.info(_t("连接 Neo4j 后可查看统计。"))
        return
    state = st.session_state
    target = (id(client), *(getattr(client, key, None) for key in ("uri", "database", "user")))
    cached = state.get("_graph_stats")
    if not cached or cached[0] != target:
        cached = None
    refresh, check, reload_index = st.columns(3)
    if refresh.button(_t("刷新统计") if cached else _t("查看统计"), use_container_width=True):
        try:
            stat, = client.execute_query(_STATS, raise_on_error=True)
            labels = client.execute_query(_LABELS, raise_on_error=True)
            recent = client.execute_query(_RECENT, raise_on_error=True)
            cached = state["_graph_stats"] = target, stat, labels, recent
        except Exception:
            cached = None
            state.pop("_graph_stats", None)
            st.error(_t("无法获取知识库统计"))
    if check.button(_t("检查检索归属"), use_container_width=True):
        try:
            meta = client.get_schema_metadata(include_relationships=False)
            issues = meta["ownership_issues"]
            if issues:
                st.warning(_t("以下表或字段的归属无法确认，已从检索元数据中排除。"))
                st.dataframe([{
                    _t("表"): row["table"], _t("字段"): row["column"],
                    _t("声明的库 ID"): repr(row["database_id"]),
                    _t("关联的库 ID"): repr(row["owners"]),
                } for row in issues], hide_index=True, use_container_width=True)
            else:
                st.success(_t("已核对 {tables} 张表、{columns} 个字段，未发现归属冲突。").format(
                    tables=len(meta["tables"]), columns=len(meta["columns"])))
        except Exception:
            st.error(_t("无法核对检索归属，请检查 Neo4j 连接。"))
    with reload_index:
        show_manual_index_refresh()
    if cached:
        _, stat, labels, recent = cached
        st.caption(_t("统计包含已停用的历史节点，检索归属只检查当前有效结构。"))
        for widget, label, key in zip(st.columns(5),
                (_t("数据库"), _t("表"), _t("字段"), _t("业务概念"), _t("关系边")),
                ("databases", "tables", "columns", "concepts", "relationships"), strict=True):
            widget.metric(label, stat[key])
        dist, tables = st.columns([1, 2])
        if labels:
            dist.markdown(f"#### {_t('节点分布')}")
            dist.dataframe([{_t("标签"): r["label"], _t("数量"): r["count"]} for r in labels],
                           hide_index=True, use_container_width=True)
        if recent:
            tables.markdown(f"#### {_t('最近的表')}")
            tables.dataframe([{
                _t("数据库"): r["database"], _t("表"): r["name"], _t("说明"): r["description"] or _t("无描述")
            } for r in recent], hide_index=True, use_container_width=True)
