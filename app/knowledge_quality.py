"""单库质量检查。控件选中的对象只在本次渲染中传给详情列表。"""

import streamlit as st

from app.i18n import _t
from core.knowledge import quality
from core.knowledge.graph_scope import GraphConflict

_PAGE_SIZE = 50


def _messages():
    return {
        "table_comment": (_t("缺少表说明"), _t("补充表的业务用途和数据粒度。")),
        "column_comment": (_t("缺少字段说明"), _t("补充字段含义、单位或取值范围。")),
        "column_type": (_t("缺少字段类型"), _t("与源表核对并补齐字段类型。")),
        "empty_table": (_t("未登记字段"), _t("核对表结构和采集权限，补充字段清单。")),
        "duplicate_table": (_t("表名重复"), _t("核对同一模式下的同名表及其来源。")),
        "duplicate_column": (_t("字段名重复"), _t("核对同一张表中的同名字段及其类型。")),
        "nullable_key": (_t("主键标记为可空"), _t("核对源库的主键定义和可空标记。")),
        "detached": (_t("缺少库表归属关系"), _t("表仅声明了库 ID，请核对所属库并补充归属关系。")),
        "hidden_columns": (_t("字段名或归属异常"), _t("核对字段名、所属表及库 ID 是否完整且一致。")),
        "join_unspecified": (_t("未指定 JOIN 字段"), _t("确认是否需要按字段连接，再补充两端字段。")),
        "join_incomplete": (_t("JOIN 缺少一侧字段"), _t("补充所列问题表的 JOIN 字段。")),
        "join_missing": (_t("JOIN 字段未登记"), _t("核对所列问题表的字段清单和 JOIN 引用。")),
    }


def render_quality(data: dict, *, client=None) -> quality.Finding | None:
    key = f"kb_quality_{data['database_id']!r}"
    if not st.checkbox(_t("检查本库元数据质量"), key=key):
        return None
    st.caption(_t("仅检查本库在用的元数据和库内关联。跳过停用对象和失效关系，不要求每张表都有主键。"))
    try:
        report = quality.inspect_schema(data)
    except GraphConflict:
        st.warning(_t("无法确认对象归属，请先核对库和表标识。"))
        return None
    errors = sum(f.severity == "error" for f in report.findings)
    st.caption(_t("已检查 {t} 张表、{c} 个字段、{j} 条关联。异常 {e} 项，提示 {n} 项。")
               .format(t=report.tables, c=report.columns, j=report.joins, e=errors,
                       n=len(report.findings) - errors))
    messages = _messages()
    levels = {"error": _t("异常"), "tip": _t("提示")}
    items = report.findings
    if items:
        severity, kind, query = st.columns([1, 2, 2])
        severity_options = {_t("全部级别"): "", **{label: code for code, label in levels.items()}}
        level = severity_options[severity.selectbox(_t("问题级别"), list(severity_options), key=key + "_level")]
        codes = {f.code for f in items if not level or f.severity == level}
        types = {_t("全部问题"): "", **{v[0]: k for k, v in messages.items() if k in codes}}
        code = types[kind.selectbox(_t("问题类型"), list(types), key=key + "_type")]
        text = query.text_input(_t("按表名或字段名筛选"), key=key + "_search")
        items = quality.filtered(report, level, code, text)
        if not items:
            st.info(_t("筛选范围内没有问题。"))
            return None
    elif report.tables:
        st.success(_t("在当前检查范围内未发现问题。"))
    else:
        st.info(_t("此库没有可检查的在用表。"))

    try:
        payload = quality.report_bytes(report, items, messages)
    except OverflowError:
        st.warning(_t("报告超过 16 MB，请缩小筛选范围后下载。"))
    else:
        st.download_button(_t("下载检查结果 JSON（{n} 项）").format(n=len(items)), payload,
                           "schema_quality.json", mime="application/json", key=key + "_report")
    if not items:
        return None

    missing = [item for item in items if item.code in ("table_comment", "column_comment")]
    if client is not None and missing and st.checkbox(
        _t("批量补充缺失说明（{n} 项）").format(n=len(missing)), key=key + "_batch",
    ):
        from app.knowledge_batch import render_batch

        render_batch(client, data, missing)
        return None

    start = 0
    if len(items) > _PAGE_SIZE:
        pages = (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE
        page = st.number_input(_t("检查结果页码（共 {n} 页）").format(n=pages), 1, pages, key=key + "_page")
        start = (page - 1) * _PAGE_SIZE
    page_items = items[start:start + _PAGE_SIZE]
    st.dataframe([{
        "#": i,
        _t("级别"): levels[f.severity],
        _t("问题"): messages[f.code][0],
        _t("问题表"): f.table,
        _t("字段名"): f.column or "—",
        _t("关联表"): f.peer or "—",
        _t("处理建议"): messages[f.code][1],
    } for i, f in enumerate(page_items, start + 1)], use_container_width=True, hide_index=True)
    options = {_t("显示全部表和字段"): None}
    for i, item in enumerate(page_items, start + 1):
        name = f"{item.table}.{item.column}" if item.column else item.table
        options[f"{i} · {name} · {messages[item.code][0]}"] = item
    return options[st.selectbox(_t("在下方详情中定位问题"), list(options), key=key + "_focus")]
