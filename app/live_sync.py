"""命名连接写入前的差异核对，确认只对本次预览有效。"""
import streamlit as st

from app.i18n import _t
from core.live_db import metadata_builder
from core.live_db.schema_sync import LiveSyncPreview


def _show_differences(preview: LiveSyncPreview) -> None:
    rows = []
    for widget, label, tables, columns in zip(
        st.columns(3), (_t("新增"), _t("变更"), _t("源库中缺失")),
        (preview.added_tables, preview.updated_tables, preview.missing_tables),
        (preview.added_columns, preview.updated_columns, preview.missing_columns), strict=True,
    ):
        widget.metric(label, _t("{t} 表 · {c} 字段").format(t=len(tables), c=len(columns)))
        rows.extend({_t("差异"): label, _t("表"): t, _t("字段"): ""} for t in tables)
        rows.extend({_t("差异"): label, _t("表"): t, _t("字段"): c} for t, c in columns)
    if not rows:
        st.success(_t("源库与当前图谱结构一致。"))
    else:
        with st.expander(_t("查看表和字段差异"), expanded=True):
            st.dataframe(rows, hide_index=True, use_container_width=True)
            if preview.changes:
                st.dataframe([{
                    _t("表"): item.table, _t("字段"): item.column or "", _t("属性"): _t(item.field),
                    _t("图谱中"): _t(item.before), _t("源库中"): _t(item.after),
                } for item in preview.changes], hide_index=True, use_container_width=True)
    for warning in preview.warnings:
        st.warning(_t(warning))


def sync_options(client, store, selected, version, target) -> dict | None:
    """新建时允许直接构建。已有库必须核对差异，默认不处理消失的对象。"""
    state = st.session_state
    binding = (version, target)
    cached = state.get("_live_sync")
    if cached and cached[0] != binding:
        state.pop("_live_sync", None)
        cached = None
        st.info(_t("连接或图谱已变化，请重新预览差异。"))
    if target is None:
        return None
    if st.button(_t("预览同步差异"), key="preview_live_sync", use_container_width=True):
        state.pop("_live_sync", None)
        with st.spinner(_t("正在读取源库结构并核对图谱...")):
            preview = metadata_builder.preview_live_sync(
                client, selected, connection_store=store, expected_target=target,
            )
        attempt = state.get("_live_sync_attempt", 0) + 1
        state["_live_sync_attempt"] = attempt
        cached = state["_live_sync"] = (binding, preview, attempt)
    if not cached:
        if target.existing:
            st.caption(_t("更新现有知识库前，请先预览同步差异。"))
            return None
        return {}

    _, preview, attempt = cached
    _show_differences(preview)
    retire = False
    if preview.missing_tables or preview.missing_columns:
        st.warning(_t("缺失对象关联 {n} 条血缘或业务关系。默认保留，停用后不再参与检索，历史关系仍保留。").format(
            n=preview.lineage_count))
        if preview.affected_relations:
            with st.expander(_t("查看受影响的关系")):
                other = _t("库外或非结构节点")
                st.dataframe([{
                    _t("起点"): source or other, _t("关系"): kind, _t("终点"): target or other,
                } for source, kind, target in preview.affected_relations],
                    hide_index=True, use_container_width=True)
        if preview.can_retire:
            retire = st.checkbox(_t("我已确认源库结构完整，停用上述缺失对象"),
                                 key=f"retire_{attempt}_{preview.revision}")
        else:
            st.info(_t("无法确认源库结构完整，本次禁止停用。"))
    return {"expected_sync": preview, "retire_missing": retire}
