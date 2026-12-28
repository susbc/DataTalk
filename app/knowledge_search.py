"""在知识库详情中检验当前进程的字段和表词法召回。"""
from __future__ import annotations

import streamlit as st

from app.i18n import _t
from core.database_id import same_database_id
from core.knowledge.details import display_text

_REASON = {
    "table_name": "表名", "table_description": "表说明",
    "column_name": "字段名", "column_description": "字段说明",
}


def _verified_hits(data, matches):
    """对照本次只读详情。索引已过期时不回显旧说明或库外信息。"""
    tables = {}
    for table in data["tables"]:
        if not table["inactive"]:
            name = table["name"]
            tables[name] = table if name not in tables else None
    for hit in matches:
        if not same_database_id(data["database_id"], hit.get("database_id")):
            continue
        table, reason = tables.get(hit["table_name"]), hit["reason"]
        if not table or reason not in _REASON:
            continue
        obj = table
        if reason.startswith("column_"):
            columns = [c for c in table["columns"] if not c["inactive"] and c["name"] == hit["column_name"]]
            if len(columns) != 1:
                continue
            obj, = columns
        value = obj["name"] if reason.endswith("_name") else display_text(obj, "description", "comment")
        if value and value.strip() == hit["matched_text"].strip():
            yield {
                _t("表名"): table["name"], _t("字段名"): obj["name"] if obj is not table else "—",
                _t("命中依据"): _t(_REASON[reason]), _t("命中内容"): value,
                **({_t("匹配业务词"): hit["matched_alias"]} if hit.get("matched_alias") else {}),
            }


def render_search(client, data):
    ctx = st.session_state.get("app_context")
    if getattr(ctx, "neo4j_client", None) is not client:
        return
    retriever = getattr(ctx, "knowledge_retriever", None)
    if not callable(getattr(retriever, "search_local_schema", None)):
        return
    db = data["database_id"]
    if not st.checkbox(_t("测试本库检索"), key=f"kb_test_search_{db!r}"):
        return
    st.caption(_t("仅测试本库在用表和字段的本地检索，最多显示 5 张表。可输入“表名.字段名”。不调用模型或执行 SQL。"))
    if st.session_state.get("_graph_index_pending"):
        st.warning(_t("索引尚未就绪，请先重试刷新索引。"))
        return
    query = st.text_input(_t("输入表名、字段名或业务关键词"), max_chars=200,
                          key=f"kb_query_{id(client)}_{db!r}").strip()
    if not query:
        return
    owners = sorted({
        t["name"] for t in data["tables"] if not t["inactive"]
        and any(not c["inactive"] and c["name"].casefold() == query.casefold() for c in t["columns"])
    })
    if len(owners) > 1:
        selected = st.selectbox(_t("{n} 张表含同名字段，可指定其中一张").format(n=len(owners)),
                                owners, index=None, key=f"kb_owner_{id(client)}_{db!r}_{query}")
        if selected:
            query = f"{selected}.{query}"
    try:
        hits = retriever.search_local_schema(query, database_id=db, top_k=5)
        rows = list(_verified_hits(data, hits))
    except Exception:
        st.warning(_t("暂时无法检索，请重新读取图谱索引后重试。"))
        return
    if len(rows) != len(hits):
        st.warning(_t("部分结果与当前结构不符或存在重名，已隐藏。请核对归属并刷新索引。"))
    if rows:
        st.dataframe(rows, hide_index=True, use_container_width=True)
    elif not hits:
        st.info(_t("本库没有匹配的在用表。请尝试更具体的关键词，或检查是否缺少说明。"))
