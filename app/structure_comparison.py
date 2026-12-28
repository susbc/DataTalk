"""结构文件和本地历史共用的差异明细。仅展示允许导出的属性。"""
import json
from collections import Counter

import streamlit as st

from app.i18n import _t
from core.knowledge import details
from core.knowledge.versions import structure_digest

_KINDS = {
    "added": "新增", "modified": "变更", "removed": "移除", "retired": "停用", "reactivated": "重新启用",
}
_FIELDS = {
    "schema_retired": "有效状态", "directly_retired": "字段停用标记", "comment": "注释", "description": "说明",
    "db_type": "数据库类型", "db_language": "数据库语言", "schema": "模式名", "is_view": "视图",
    "data_type": "数据类型", "type": "类型", "is_nullable": "可为空", "is_primary_key": "主键",
    "is_partition": "分区键",
}


def _describe(obj, fields):
    if obj is None:
        return _t("不存在")
    parts = []
    if "schema_retired" in obj:
        parts.append(_t("停用") if obj["schema_retired"] else _t("在用"))
    for key in fields:
        if key == "schema_retired":
            continue
        value = obj.get(key)
        if value is None:
            value = _t("未记录")
        elif isinstance(value, bool):
            value = _t("是") if value else _t("否")
        parts.append(f"{_t(_FIELDS[key])}={value}")
    return " · ".join(parts)


def render_comparison(client, current: bytes, prior: str, *, key, old_id=None, new_id=None):
    changes = details.compare_structure(client, current, prior)
    if not changes:
        st.success(_t("库、表、字段与停用状态一致。"))
        return
    before = _t("版本 #{id}").format(id=old_id) if old_id is not None else _t("历史结构")
    after = _t("版本 #{id}").format(id=new_id) if new_id is not None else _t("当前结构")
    review = sum(c["review"] for c in changes)
    kinds = Counter(c["kind"] for c in changes)
    st.caption(_t("{before} → {after} · 共 {n} 项差异，建议复核 {review} 项").format(
        before=before, after=after, n=len(changes), review=review))
    if review:
        st.caption(_t("建议先复核移除、停用和定义变更。未记录表示该版本没有提供这项属性。"))

    # 比较对象变化后清除原筛选，避免隐藏另一份文件中的重要变更。
    left_digest = structure_digest(prior.encode())
    right_digest = structure_digest(current)
    token = f"{key}_{left_digest}_{right_digest}"
    visible = changes
    if len(changes) > 1:
        left, right = st.columns([2, 1])
        options = {f"{_t(label)} ({kinds[k]})": k for k, label in _KINDS.items() if k in kinds}
        selected = left.multiselect(_t("按变更类型筛选"), list(options), key=f"diff_filter_{token}")
        only_review = right.checkbox(_t("只看建议复核项"), key=f"diff_review_{token}")
        wanted = {options[label] for label in selected}
        visible = [c for c in changes if (not wanted or c["kind"] in wanted) and (not only_review or c["review"])]
    if not visible:
        st.caption(_t("没有符合筛选条件的差异。"))
        return
    st.dataframe([{
        _t("变更类型"): _t(_KINDS[c["kind"]]),
        _t("复核"): _t("建议复核") if c["review"] else "—",
        _t("表名"): c["table"] or _t("库级属性"),
        _t("字段名"): c["column"] or "—",
        before: _describe(c["before"], c["fields"]),
        after: _describe(c["after"], c["fields"]),
    } for c in visible], hide_index=True, use_container_width=True)
    report = {
        "format": "datatalk_schema_diff", "version": 1,
        "before": {"version_id": old_id, "sha256": left_digest},
        "after": {"version_id": new_id, "sha256": right_digest},
        "total": len(changes), "included": len(visible), "changes": visible,
    }
    st.download_button(
        _t("下载所示差异 JSON"), data=json.dumps(report, ensure_ascii=False, allow_nan=False).encode(),
        file_name="schema_diff.json", mime="application/json", key=f"diff_report_{token}",
    )
