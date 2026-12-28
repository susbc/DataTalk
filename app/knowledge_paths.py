"""单库 JOIN 路径浏览。所有计算都使用当前详情快照。"""

import streamlit as st

from app.i18n import _t
from app.knowledge_annotation import _key
from core.knowledge import join_paths
from core.knowledge.graph_scope import GraphConflict


def _origin(source):
    return {
        "manual_review": _t("人工确认"),
        "ddl_foreign_key": _t("声明外键"),
        "ddl_rule": _t("命名推断"),
        "history_extracted": _t("历史 SQL"),
        "ddl_ai": _t("AI 建议"),
        "other": _t("其他来源"),
        "candidate": _t("未确认候选"),
    }[source]


def _short(name):
    return name if len(name) <= 22 else name[:10] + "…" + name[-10:]


def _path_dot(path):
    # 仅绘制一条简单路径。固定布局从左至右，逆向浏览时箭头仍指向原始目标表。
    lines = [
        "digraph joins {",
        'graph [rankdir=LR, bgcolor="transparent", nodesep=0.20, ranksep=0.42];',
        'node [shape=box, style="rounded,filled", fontname="sans-serif", fontsize=12, '
        'height=0.35, margin="0.11,0.09", fillcolor="#EEF4FB", color="#94B8E3", fontcolor="#163A64"];',
        'edge [fontname="sans-serif", fontsize=10, arrowsize=0.7, penwidth=1.5];',
    ]
    for i, name in enumerate(path.tables):
        label = "".join(c if c.isalnum() or c in "_…" else "·" for c in _short(name))
        style = ""
        if i == 0:
            style = ', fillcolor="#174789", color="#174789", fontcolor="white"'
        elif i == len(path.steps):
            style = ', fillcolor="#CCF1E5", color="#55B29C", fontcolor="#0C5247"'
        lines.append(f'n{i} [label="{label}"{style}];')
    for i, step in enumerate(path.steps):
        direction = "forward" if step.from_table == path.tables[i] else "back"
        color, style = ("#B8660A", "dashed") if step.source == "candidate" else ("#4373A8", "solid")
        lines.append(f'n{i} -> n{i + 1} [label="{i + 1}", dir={direction}, style={style}, '
                     f'color="{color}", fontcolor="{color}"];')
    return "\n".join([*lines, "}"])


def _show_report(report, key):
    if report.ambiguous_pairs:
        st.caption(_t("本库有 {n} 对表存在多种关联条件或方向，已排除。").format(n=report.ambiguous_pairs))
    if report.candidates_limited:
        st.warning(_t("候选较多，沙盒仅分析规则分靠前的 200 条。"))
    if report.search_limited:
        st.warning(_t("已达到路径搜索上限，结果可能不完整。请缩小跳数或更换端点。"))
    if not report.paths:
        st.info(_t("在当前范围内没有找到可用的单键 JOIN 路径。"))
        return
    if report.truncated:
        st.caption(_t("仅展示排序靠前的 {n} 条路径。").format(n=join_paths.MAX_PATHS))
    choices = {}
    for i, path in enumerate(report.paths, 1):
        chain = " — ".join(_short(t) for t in path.tables)
        label = _t("{i} · {n} 跳 · {source} · {chain}").format(
            i=i, n=len(path.steps), source=_origin(path.weakest_source), chain=chain)
        choices[label] = path
    st.caption(_t("路径按最弱一跳的来源排序，优先人工确认和声明外键。相同条件下优先短路径。"))
    selected = st.selectbox(_t("查看路径"), list(choices), key="path_choice_" + key)
    path = choices[selected]
    if path.preview_only:
        st.warning(_t("此路径包含未确认的候选，连接方式尚未确定。虚线仅供预览，不参与 SQL 生成。"))
    st.graphviz_chart(_path_dot(path))
    st.caption(_t("从左到右为浏览顺序，箭头保留原始关联方向。反向浏览不会交换外连接的保留表。"))
    st.dataframe([{
        _t("跳数"): i + 1,
        _t("源字段"): f"{step.from_table}.{step.from_column}",
        _t("目标字段"): f"{step.to_table}.{step.to_column}",
        _t("连接方式"): step.join_type or _t("未选择"),
        _t("来源"): _origin(step.source),
        _t("浏览方向"): _t("顺向") if path.tables[i] == step.from_table else _t("逆向"),
        **({_t("规则分"): step.candidate_score} if path.preview_only else {}),
    } for i, step in enumerate(path.steps)], hide_index=True, use_container_width=True)
    st.download_button(
        _t("下载所列路径报告（JSON）"), data=join_paths.export_report(report),
        file_name="join-paths.json", mime="application/json", key="path_download_" + key,
    )


def render_paths(client, data):
    token = _key(id(client), data["database_id"], data.get("uid"), st.session_state.get("_graph_seen"))
    if not st.checkbox(_t("查看多表 JOIN 路径"), key="kb_paths_" + token):
        return
    st.caption(_t("只读分析本库的单字段等值关联。已排除停用、失效、归属不明、类型不兼容或含额外条件的关系。"))
    if str(data["database_id"]).startswith("livedb:"):
        st.caption(_t("命名连接的 JOIN 分析不包含应用内部表。"))
    try:
        tables = join_paths.available_tables(data)
        if len(tables) < 2:
            st.info(_t("至少需要两张归属明确的在用表。"))
            return
        left, right, depth = st.columns([2, 2, 1])
        source = left.selectbox(_t("起点表"), tables, index=None, key="path_start_" + token)
        target = right.selectbox(_t("终点表"), [t for t in tables if t != source],
                                 index=None, key="path_end_" + token)
        hops = depth.slider(_t("最大跳数"), 1, join_paths.MAX_HOPS, 3, key="path_hops_" + token)
        preview = st.checkbox(_t("只读沙盒中包含未确认候选"), value=False, key="path_sandbox_" + token)
        if preview:
            st.caption(_t("沙盒只在当前页面模拟候选路径，不保存关系、不执行查询，也不改变 SQL 生成。"))
        if not source or not target:
            return
        report = join_paths.find_paths(data, source, target, max_hops=hops, include_candidates=preview)
    except GraphConflict:
        st.warning(_t("知识库或路径端点已停用或归属不明确，请刷新后重选。"))
        return
    except OverflowError:
        st.warning(_t("本库对象或关系过多，已暂停路径分析。请查看直接关系。"))
        return
    _show_report(report, _key(token, report))
