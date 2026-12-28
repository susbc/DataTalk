"""管理页的只读目录与单库结构浏览。"""

from datetime import datetime, timezone

import streamlit as st

from app.i18n import _t
from app.knowledge_annotation import render_annotation
from app.knowledge_quality import render_quality
from app.knowledge_search import render_search
from app.knowledge_eval import render_evaluation
from app.knowledge_joins import render_joins
from app.knowledge_paths import render_paths
from app.ui_icons import icon_header
from config import UPLOAD_MAX_BYTES
from core.database_id import same_database_id
from core.knowledge import details, lineage_impact
from core.knowledge.graph_scope import GraphConflict
from core.utils.upload_limits import read_uploaded_text


def _source(entry):
    kind = entry.get("schema_source") or entry.get("source_type") or entry.get("source")
    if kind == "schema_copy":
        return _t("结构副本")
    if kind == "named_live_db" or str(entry["database_id"]).startswith("livedb:"):
        return _t("活体数据库")
    if entry.get("ddl_digest"):
        return "DDL"
    if entry.get("snapshot_id"):
        return _t("结构快照")
    if kind == "git_semantic_model":
        return _t("语义模型")
    if kind == "offline_json":
        return "JSON"
    if entry.get("lineage_revision"):
        return _t("血缘图谱")
    return kind or _t("未记录")


def _timestamp(entry):
    value = (entry.get("schema_synced_at") or entry.get("snapshot_captured_at")
             or entry.get("updated_at") or entry.get("created_at"))
    if isinstance(value, (int, float)):
        try:
            value = datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return "—"
    return str(value).replace("T", " ")[:19] if value else "—"


def _version(entry):
    return (entry.get("schema_revision") or entry.get("ddl_digest") or entry.get("snapshot_id")
            or entry.get("semantic_version") or entry.get("lineage_revision") or "—")


def _summary(entry):
    counts = entry["counts"]

    def ratio(group):
        active = counts["active_" + group]
        return f"{counts['eligible_' + group]}/{active}" if active else "—"

    issues = counts["invalid_tables"] + counts["invalid_columns"] + counts["detached_tables"]
    return {
        _t("知识库"): str(entry.get("name") or "—"),
        "ID": repr(entry["database_id"]) if entry["database_id"] is not None else "—",
        _t("来源"): _source(entry),
        _t("构建或更新时间"): _timestamp(entry),
        _t("版本"): str(_version(entry))[:12],
        _t("表数"): counts["tables"],
        _t("字段数"): counts["columns"],
        _t("表归属覆盖"): ratio("tables"),
        _t("字段归属覆盖"): ratio("columns"),
        _t("停用"): counts["tables"] + counts["columns"] - counts["active_tables"] - counts["active_columns"],
        _t("归属异常"): str(issues) if entry["selectable"] else _t("库 ID 缺失或冲突"),
    }


def _status(obj):
    return _t("停用") if obj["inactive"] else _t("在用")


def _browse(data, focus=None):
    query = ""
    if focus:
        matches = [t for t in data["tables"] if t["uid"] == focus.table_uid]
    else:
        query = st.text_input(_t("搜索表和字段"), placeholder=_t("名称、说明或字段类型"),
                              key=f"kb_search_{data['database_id']!r}")
        matches = details.search_tables(data, query)
    if not matches:
        st.caption(_t("没有匹配的表或字段。"))
        return
    st.dataframe([{
        _t("表名"): table["name"],
        _t("状态"): _status(table),
        _t("字段数"): len(table["columns"]),
        _t("说明"): details.display_text(table, "description", "comment"),
    } for table in matches], use_container_width=True, hide_index=True)
    if focus:
        table = matches[0]
    else:
        options = {f"{i} · {t['name']}": t for i, t in enumerate(matches, 1)}
        selected = st.selectbox(_t("查看字段和血缘"), list(options),
                                key=f"kb_table_{data['database_id']!r}")
        table = options[selected]
    column_uid = focus.column_uid if focus else None
    if table["columns"]:
        columns = table["columns"]
        if column_uid:
            columns = [c for c in columns if c["uid"] == column_uid]
        elif not details.matches_object(table, query):
            columns = [c for c in columns if details.matches_object(c, query)]
        st.dataframe([{
            _t("字段名"): col["name"],
            _t("数据类型"): details.display_text(col, "data_type", "type"),
            _t("状态"): _status(col),
            _t("主键"): col.get("is_primary_key"),
            _t("可为空"): col.get("is_nullable"),
            _t("说明"): details.display_text(col, "description", "comment"),
        } for col in columns], use_container_width=True, hide_index=True)
    else:
        st.caption(_t("此表没有可展示的字段。"))
    impact, direct = st.tabs([_t("血缘影响分析"), _t("直接关系")])
    with impact:
        _render_impact(data, table, column_uid)
    with direct:
        _direct_links(data, table)


def _direct_links(data, table):
    links = details.adjacent_links(data, table)
    if not links:
        st.caption(_t("此表及其字段在本库内没有直接血缘或关联。"))
        return
    directions = {"in": _t("上游"), "out": _t("下游"), "internal": _t("表内")}
    origins = {"manual_review": _t("人工确认"), "ddl_foreign_key": _t("声明外键"),
               "ddl_rule": _t("命名推断"), "history_extracted": _t("历史 SQL"), "ddl_ai": _t("AI 建议")}
    has_joins = any(edge["kind"] == "CONNECTS" for edge in links)
    st.caption(_t("仅显示本库直接关系。上游和下游按血缘方向标注，普通关联单独列出。"))
    st.dataframe([{
        _t("方向"): (_t("关联") if edge["kind"] in ("CONNECTS", "REFERENCES")
                   else directions[edge["direction"]]),
        _t("起点"): edge["source"],
        _t("终点"): edge["target"],
        _t("关系"): edge["kind"],
        _t("操作"): edge.get("operation") or "",
        **({_t("源字段"): edge["from_column"], _t("目标字段"): edge["to_column"],
            _t("连接方式"): edge["join_type"], _t("依据"): origins.get(edge["origin"], "")} if has_joins else {}),
        _t("状态"): _status(edge),
    } for edge in links], use_container_width=True, hide_index=True)


def _impact_dot(result: lineage_impact.Impact) -> str:
    # DOT 仅使用本次遍历的序号和受限短标签。完整名称只在明细表按纯文本显示。
    lines = [
        'digraph impact {',
        'graph [rankdir=LR, bgcolor="transparent", nodesep=0.14, ranksep=0.35];',
        'node [shape=box, height=0.25, margin="0.09,0.055", style="rounded,filled", '
        'color="#93B6E7", fillcolor="#EFF6FF", '
        'fontcolor="#163A64", fontname="sans-serif", fontsize=12];',
        'edge [color="#5284B9", arrowsize=0.65];',
    ]
    for i, hit in enumerate(result.hits):
        name = hit.name if len(hit.name) <= 25 else hit.name[:11] + "…" + hit.name[-11:]
        label = "".join(c if c.isalnum() or c in "_-. …" else "·" for c in name)
        style = ""
        if hit.inactive:
            style = ', fillcolor="#F1F5F9", color="#94A3B8", fontcolor="#475569"'
        elif i == 0:
            style = ', fillcolor="#1455A4", color="#1455A4", fontcolor="white"'
        lines.append(f'n{i} [label="{i} · {label}"{style}];')
    for src, dst, inactive in result.edges:
        style = ' [style=dashed, color="#94A3B8"]' if inactive else ""
        lines.append(f'n{src} -> n{dst}{style};')
    return "\n".join([*lines, "}"])


def _render_impact(data, table, column_uid=None):
    st.caption(_t("仅沿本库表与表、字段与字段之间的 DERIVES_TO 分析。跨库关系、普通关联和控制依赖不参与。"))
    key = f"kb_lineage_{data['database_id']!r}_{table['uid']}"
    choices = {_t("表 · {name}").format(name=table["name"]): table}
    choices.update({_t("字段 {i} · {name}").format(i=i, name=col["name"]): col
                    for i, col in enumerate(table["columns"], 1)})
    focus, direction, depth = st.columns([2, 1, 1])
    initial = next((i for i, obj in enumerate(choices.values()) if obj["uid"] == column_uid), 0)
    selected = choices[focus.selectbox(_t("分析起点"), list(choices), index=initial, key=key + "_object")]
    upstream = direction.radio(_t("分析方向"), [_t("下游"), _t("上游")],
                               horizontal=True, key=key + "_direction") == _t("上游")
    hops = depth.slider(_t("最大跳数"), 1, lineage_impact.MAX_HOPS, 2, key=key + "_hops")
    include = st.checkbox(_t("包含停用对象和失效关系"), key=key + "_inactive")
    if not include and (selected["inactive"] or table["inactive"]):
        st.info(_t("起点已停用。勾选包含停用对象后可查看历史影响。"))
        return
    try:
        result = lineage_impact.analyze(data, selected["uid"], columns=selected is not table,
                                        upstream=upstream, hops=hops, include_inactive=include)
    except GraphConflict:
        st.warning(_t("血缘端点归属不明，请核对库和对象标识。"))
        return
    except OverflowError:
        st.warning(_t("本库对象或关系过多，已暂停多跳分析。请查看直接关系。"))
        return
    if result.excluded_inactive:
        st.caption(_t("已排除停用对象、失效关系及经过它们的路径。"))
    if not result.edges:
        st.info(_t("当前方向和范围内没有可展示的血缘。"))
        return
    if result.size_limited:
        st.warning(_t("已截断结果，最多展示 {nodes} 个对象和 {edges} 条关系。请缩小分析范围。")
                   .format(nodes=lineage_impact.MAX_NODES, edges=lineage_impact.MAX_EDGES))
    if result.depth_limited:
        st.caption(_t("已在第 {n} 跳停止，范围外仍有其他对象。").format(n=hops))
    st.caption(_t("找到 {n} 个关联对象。0 为所选起点，箭头指向下游。灰色节点已停用，虚线为失效关系或涉及停用对象。")
               .format(n=len(result.hits) - 1))
    st.graphviz_chart(_impact_dot(result))
    st.caption(_t("图中合并重复关系并略去回环。每个对象只列一条最短路径，同跳数优先列出有效路径。"))
    st.dataframe([{
        _t("跳数"): len(hit.path) - 1,
        _t("对象"): f"{i} · {hit.name}",
        _t("状态"): _t("停用") if hit.inactive else _t("在用"),
        _t("路径状态"): _t("失效") if hit.path_inactive else _t("有效"),
        _t("最短路径"): " → ".join(f"{j} · {result.hits[j].name}" for j in hit.path),
    } for i, hit in enumerate(result.hits[1:], 1)], use_container_width=True, hide_index=True,
        column_config={_t("最短路径"): st.column_config.TextColumn(width="large")})


def _compare(client, payload, db):
    if not st.checkbox(_t("对比历史结构"), key=f"kb_compare_{db!r}"):
        return
    st.caption(_t("按表名和字段名对比结构及停用状态。仅在内存中比较，不导入文件或修改图谱。"))
    upload = st.file_uploader(_t("上传之前下载的本库结构 JSON"), type=["json"],
                              key=f"kb_compare_upload_{db!r}")
    if upload is None:
        return
    try:
        from app.structure_comparison import render_comparison

        render_comparison(client, payload, read_uploaded_text(upload, UPLOAD_MAX_BYTES), key=f"upload_{db!r}")
    except (ValueError, RecursionError, TypeError, OverflowError):
        st.warning(_t("无法比较。请使用名称和 ID 均一致、大小合规的单库结构 JSON。"))
        return


def render_knowledge_details(client) -> None:
    opening = "_open_kb_details_id" in st.session_state
    requested = st.session_state.pop("_open_kb_details_id", None)
    st.markdown(icon_header(_t("知识库概览"), "database", level=4), unsafe_allow_html=True)
    try:
        entries = details.overview(client)
    except Exception:
        st.warning(_t("无法读取知识库概览，请检查图谱连接。"))
        return
    if not entries:
        st.caption(_t("暂无知识库。"))
        return
    st.dataframe([_summary(entry) for entry in entries], use_container_width=True, hide_index=True)
    st.caption(_t("归属覆盖为可用于检索的在用项数 / 全部在用项数，不代表向量索引状态。停用数含表及其字段。"))
    options = {f"{e.get('name') or '—'} · {e['database_id']!r}": e for e in entries if e["selectable"]}
    if opening:
        st.session_state["kb_details_db"] = next(
            (key for key, item in options.items() if same_database_id(item["database_id"], requested)), None
        )
    if not options:
        return
    selected = st.selectbox(_t("查看知识库详情"), list(options), index=None, key="kb_details_db")
    if selected is None:
        return
    entry = options[selected]
    try:
        data = details.load_details(client, entry["database_id"])
    except Exception:
        st.warning(_t("无法读取详情，请刷新后核对库 ID 和连接。"))
        return
    st.text(_t("当前版本 {version}").format(version=_version(data)))
    if data.get("schema_diff_summary"):
        st.text(_t("最近同步变更 {summary}").format(summary=data["schema_diff_summary"]))
    stats = entry["counts"]
    if stats["invalid_tables"] or stats["invalid_columns"] or stats["detached_tables"]:
        st.warning(_t("归属不明的表 {t} 张、字段 {c} 个，仅有库 ID 的表 {n} 张。已隐藏归属不明的内容，暂停单库导出。")
                   .format(t=stats["invalid_tables"], c=stats["invalid_columns"], n=stats["detached_tables"]))
    else:
        st.caption(_t("仅导出所选库的表、字段、停用标记和归属关系。文件不含业务概念、血缘、跨库关系或 SQL。"))
        try:
            payload = details.export_structure(client, data, entry, UPLOAD_MAX_BYTES)
        except GraphConflict:
            st.warning(_t("结构或大小未通过导入校验，请核对归属和上传限制。"))
        else:
            from app.knowledge_versions import render_versions

            st.download_button(_t("下载本库结构 JSON"), payload, "knowledge_schema.json",
                               mime="application/json", key="kb_details_download")
            _compare(client, payload, data["database_id"])
            render_versions(client, entry, data, payload)
    if data["tables"]:
        render_search(client, data)
        with st.container():
            render_joins(client, data)
        with st.container():
            render_paths(client, data)
        with st.container():
            render_evaluation(client, data)
        focus = render_quality(data, client=client)
        if focus and focus.code in ("table_comment", "column_comment"):
            render_annotation(client, data, focus)
        _browse(data, focus)
    else:
        st.caption(_t("此知识库没有可展示的表。"))
