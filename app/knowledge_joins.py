"""从单库详情中发现、核对和撤销人工 JOIN。"""
from __future__ import annotations

import streamlit as st

from app.graph_updates import refresh_graph
from app.i18n import _t
from app.knowledge_annotation import _key
from app.knowledge_profile import PROFILE_CACHE, render_profile
from core.knowledge import details, join_review
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.join_discovery import discover_report, internal_table_names, manual_candidate

_REASONS = {
    "manual_key": "手动选择",
    "explicit_reference": "显式引用",
    "single_primary_key": "目标为单字段主键",
    "table_name": "字段与目标表名称相符",
    "same_business_key": "同名业务键",
    "compatible_type": "类型兼容",
    "unverified_key": "未确认唯一性",
}


def _label(edge):
    return f"{edge.from_table}.{edge.from_column} = {edge.to_table}.{edge.to_column}"


def _manual(data, token):
    internal = internal_table_names(data)
    tables = {t["name"]: t for t in data["tables"]
              if t["name"].casefold() not in internal and not (t["inactive"] or t.get("detached") or t.get("hidden_columns") or t.get("snapshot_managed"))}
    names = []
    for side, (heading, field) in enumerate(((_t("源表"), _t("源字段")), (_t("目标表"), _t("目标字段")))):
        left, right = st.columns(2)
        name = left.selectbox(heading, [s for s in tables if s not in names[:1]], index=None,
                              key=f"join_table_{token}_{side}")
        if not name:
            return []
        fields = {
            c["name"]: details.display_text(c, "data_type", "type")
            for c in tables[name]["columns"] if not c["inactive"] and not c.get("is_partition")
        }
        options = {f"{i} · {f} · {kind}": f for i, (f, kind) in enumerate(fields.items(), 1)}
        selected = right.selectbox(field, list(options), index=None, key=f"join_field_{token}_{side}_{name}")
        if not selected:
            return []
        names.extend([name, options[selected]])
    edge = manual_candidate(data, *names)
    if not edge:
        st.warning(_t("无法确认此字段对。请核对类型、主键组成、对象归属及两表间已有的关联。"))
        return []
    return [edge]


def _suggest(data, token):
    report = discover_report(data)
    if not report.candidates:
        st.info(_t("未找到证据充分的候选，可手动指定字段。"))
        return []
    query = st.text_input(_t("筛选候选表或字段"), key=f"filter_joins_{token}", max_chars=200).strip().casefold()
    candidates = {f"{i} · {_label(c)}": c for i, c in enumerate(report.candidates, 1)
                  if query in _label(c).casefold()}
    st.caption(_t("共 {total} 条候选，当前显示 {visible} 条。规则分只用于排序，不能证明数据唯一。")
               .format(total=report.total, visible=len(candidates)))
    if report.truncated:
        st.caption(_t("仅展示得分最高的 200 条，也可手动指定其他字段。"))
    if not candidates:
        return []
    st.dataframe([{
        _t("候选条件"): label, _t("规则分"): c.score,
        _t("依据"): " · ".join(_t(_REASONS[r]) for r in c.reasons),
    } for label, c in candidates.items()], use_container_width=True, hide_index=True)
    selected = st.multiselect(_t("选择要核对的关联（最多 20 条）"), list(candidates),
                              max_selections=join_review.MAX_JOINS, key=f"choose_joins_{token}_{_key(query)}")
    return [candidates[label] for label in selected]


def _confirm(client, data, plan, previous):
    state = st.session_state
    st.text(_t("目标知识库 · {name} · ID {db}").format(name=data["name"], db=repr(data["database_id"])))
    if plan.revoke:
        st.text(f"{plan.revoke.join_type} · {_label(plan.revoke)}")
        st.warning(_t("将删除所选人工 JOIN。原表、字段和血缘会保留，之后仍可能出现未验证的候选。"))
        confirmation, action = _t("已核对并确认撤销此人工关联"), _t("撤销所选 JOIN")
    else:
        fields = {(t["name"], f["name"]): f for t in data["tables"] for f in t["columns"]}

        def field_text(name, column):
            obj = fields[name, column]
            return " · ".join(filter(None, (details.join_column_type(obj),
                                             details.display_text(obj, "description", "comment"))))

        st.dataframe([{
            _t("连接方式"): plan.join_type, _t("等值条件"): _label(c),
            _t("源字段"): field_text(c.from_table, c.from_column),
            _t("目标字段"): field_text(c.to_table, c.to_column),
            _t("目标为单字段主键"): "single_primary_key" in c.reasons,
        } for c in plan.joins], hide_index=True, use_container_width=True)
        if any("unverified_key" in c.reasons for c in plan.joins):
            st.warning(_t("部分目标字段没有单列主键证明。请先核实目标键是否唯一，以免重复统计。"))
        confirmation, action = _t("已核对所有业务键、唯一性和连接方向"), _t("保存已确认的 JOIN")
    proof = render_profile(client, data, plan, previous)
    binding = _key(plan, state.get("_join_attempt", 0), proof)
    approved = st.checkbox(confirmation, key=f"approve_join_{binding}")
    if not st.button(action, key=f"apply_join_{binding}", disabled=not approved) or not approved:
        return
    state["_join_attempt"] = state.get("_join_attempt", 0) + 1
    try:
        count = join_review.save(client, plan)
    except GraphConflict as exc:
        st.warning(_t(str(exc)))
        return
    except Exception:
        st.error(_t("无法确认 JOIN 是否已更新，请检查连接并刷新核对。"))
        return
    message = _t("已撤销所选人工 JOIN。") if plan.revoke else _t("已保存 {n} 条人工 JOIN。").format(n=count)
    try:
        refresh_graph(message, database_id=data["database_id"])
    except Exception:
        st.warning(_t("JOIN 已更新。请重新读取图谱索引，无需重复提交。"))


def render_joins(client, data):
    previous = st.session_state.pop(PROFILE_CACHE, None)
    if not st.checkbox(_t("发现与审核 JOIN 关系"), key=f"kb_joins_{data['database_id']!r}"):
        return
    if join_review.managed(data):
        st.info(_t("受管知识库请在原始数据源中维护关联。"))
        return
    token = _key(join_review.revision(client, data), st.session_state.get("_graph_seen"))
    st.caption(_t("发现候选只分析本库结构。核验需单独点击，保存关联只更新 Neo4j。"))
    if internal_table_names(data):
        st.caption(_t("命名连接的 JOIN 分析不包含应用内部表。"))
    existing = join_review.reviewed(data)
    options = [_t("查看候选"), _t("手动指定字段")]
    if existing:
        options.append(_t("管理人工关联"))
    mode = st.radio(_t("关联操作"), options, horizontal=True, key=f"join_mode_{token}")
    try:
        if mode == _t("管理人工关联"):
            labels = {f"{i} · {e.join_type} · {_label(e)}": e for i, e in enumerate(existing, 1)}
            selected = st.selectbox(_t("选择要撤销的人工关联"), list(labels), index=None, key=f"revoke_join_{token}")
            if selected:
                _confirm(client, data, join_review.prepare(client, data, revoke=labels[selected]), previous)
            return
        st.caption(_t("只支持两个表之间的单字段等值关联。需要多个条件、分区或时效限制时，请勿直接采纳。"))
        choices = _suggest(data, token) if mode == _t("查看候选") else _manual(data, token)
        if not choices:
            return
        kind = st.radio(_t("连接方式"), join_review.JOIN_TYPES, horizontal=True, key=f"join_type_{token}")
        st.caption(_t("INNER JOIN 只保留匹配行。LEFT JOIN 保留源表的全部行。"))
        _confirm(client, data, join_review.prepare(client, data, choices, kind), previous)
    except GraphConflict as exc:
        st.warning(_t(str(exc)))
