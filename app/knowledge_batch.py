"""单库批量说明维护。填写、导入和模型草稿共用同一个确认及提交入口。"""
from __future__ import annotations

from uuid import uuid4

import streamlit as st

from app.graph_model import active_graph_model
from app.graph_updates import refresh_graph
from app.i18n import _t
from app.knowledge_annotation import _key
from config import UPLOAD_MAX_BYTES
from core.knowledge import annotation_batch as batch
from core.knowledge import annotations
from core.knowledge.graph_scope import GraphConflict
from core.utils.upload_limits import UploadValidationError, read_uploaded_text

_AI_DRAFT = "_kb_annotation_suggestions"


def _object_label(row):
    return f"{row.target.finding.table}.{row.column}" if row.column else row.target.finding.table


def _suggest(items, token):
    state = st.session_state
    options, error = active_graph_model()
    if error:
        state.pop(_AI_DRAFT, None)
        st.info(_t("请先在模型设置中配置可用的模型和服务地址，或选择手动填写。"))
        return None
    st.text(_t("当前模型 · {provider} / {model}").format(**options))
    st.caption(_t("仅在点击生成时将所选表名和字段名发送给当前模型，最多 10 项。不发送数据行、已有说明或 SQL。"))
    labels = {f"{i} · {_object_label(item)}": item for i, item in enumerate(items, 1)}
    selection = st.multiselect(_t("选择需要草拟的对象"), list(labels), max_selections=batch.MAX_SUGGESTIONS,
                               key=f"annotation_objects_{token}")
    chosen = [labels[label] for label in selection]
    request = _key(token, options, [row.target.revision for row in chosen])
    saved = state.get(_AI_DRAFT)
    if saved and saved[0] != request:
        state.pop(_AI_DRAFT)
        saved = None
    if st.button(_t("生成说明草稿"), key=f"draft_{request}", disabled=not chosen) and chosen:
        state.pop(_AI_DRAFT, None)
        with st.spinner(_t("正在生成说明草稿，尚未写入图库...")):
            values = batch.generate_suggestions(chosen, options)
        saved = state[_AI_DRAFT] = (request, uuid4().hex, values)
    if not saved:
        return None
    st.info(_t("请检查并修改草稿。只提交勾选采纳的行，重新生成会清除本次编辑。"))
    return list(zip(chosen, saved[2], strict=True)), saved[1]


def _upload(items, token):
    st.caption(_t("仅填写 description 列，空白行不提交。请保持 UTF-8 编码和其余列不变，上传后核对内容。"))
    payload = batch.template(items)
    if len(payload) >= UPLOAD_MAX_BYTES:
        st.warning(_t("模板过大，请缩小筛选范围。"))
        return None
    st.download_button(_t("下载说明模板 CSV"), payload, "knowledge_notes.csv", mime="text/csv",
                       key=f"notes_template_{token}")
    upload = st.file_uploader(_t("上传填写后的说明 CSV"), type=["csv"], key=f"notes_csv_{token}")
    if upload is None:
        return None
    try:
        content = read_uploaded_text(upload, UPLOAD_MAX_BYTES)
    except UploadValidationError:
        st.warning(_t("请上传大小符合限制的 UTF-8 CSV 文件。"))
        return None
    pairs = batch.read_template(content, items)
    if not pairs:
        st.info(_t("模板中没有已填写的说明。"))
        return None
    return pairs, _key(token, content)


def _edit(pairs, token, *, review):
    # 行身份只取自服务器的候选列表。即使只读列或行顺序被修改也不能转移说明。
    labels = {"schema": _t("模式名"), "table": _t("表名"), "column": _t("字段名")}
    rows = []
    for i, (candidate, value) in enumerate(pairs, 1):
        rows.append({"#": i, **{k: getattr(candidate, k) for k in labels}, "note": value})
        if review:
            rows[-1]["accept"] = False
    columns = {
        **labels, "note": st.column_config.TextColumn(_t("说明"), width="large", max_chars=500),
    }
    if review:
        columns["accept"] = st.column_config.CheckboxColumn(_t("采纳"))
    edited = st.data_editor(rows, key=f"notes_editor_{token}", disabled=["#", *labels],
                            column_config=columns, hide_index=True, num_rows="fixed", use_container_width=True)
    if len(edited) != len(rows):
        raise GraphConflict(_t("编辑对象已变化，请重新核对。"))
    changes = []
    for i, ((candidate, _), row) in enumerate(zip(pairs, edited, strict=True), 1):
        if row.get("#") != i or any(row.get(k) != getattr(candidate, k) for k in labels):
            raise GraphConflict(_t("编辑对象已变化，请重新核对。"))
        value = row.get("note")
        if review:
            if row.get("accept") is not True:
                continue
        elif value is None or (isinstance(value, str) and not value.strip()):
            continue
        changes.append((candidate, batch.clean_text(value)))
    return changes


def _confirm(client, data, changes, token):
    if not changes:
        return
    state = st.session_state
    attempt = state.get("_annotation_attempt", 0)
    updates = [(item.target, text) for item, text in changes]
    binding = _key(token, [(target.revision, value) for target, value in updates], attempt)
    st.text(_t("将向「{name}」写入 {n} 条说明 · ID {db}").format(
        name=data["name"], n=len(changes), db=repr(data["database_id"])))
    st.dataframe([{
        _t("表名"): item.target.finding.table, _t("字段名"): item.column or "—", _t("说明"): text,
    } for item, text in changes], hide_index=True, use_container_width=True)
    ready = st.checkbox(_t("已核对上方全部待写入的对象和说明"), key=f"approve_notes_{binding}")
    if not st.button(_t("保存本批说明"), key=f"write_notes_{binding}", disabled=not ready) or not ready:
        return
    state["_annotation_attempt"] = attempt + 1
    try:
        with st.spinner(_t("正在核对并保存说明...")):
            count = annotations.save_annotations(client, updates)
    except annotations.AnnotationError as exc:
        st.warning(_t(str(exc)))
        return
    except Exception:
        st.error(_t("无法确认说明是否已保存，请检查连接并刷新后核对。"))
        return
    state.pop(_AI_DRAFT, None)
    try:
        refresh_graph(_t("已保存 {n} 条说明，未修改源数据库。").format(n=count), database_id=data["database_id"])
    except Exception:
        st.warning(_t("说明已保存。请重新读取图谱索引，无需重复提交。"))


def render_batch(client, data, missing):
    state = st.session_state
    items = batch.candidates(client, data, missing)
    if not items:
        st.warning(_t("当前筛选中没有可补充的对象，请检查归属、重名或受管状态。"))
        return
    if len(items) < len(missing):
        st.caption(_t("已排除 {n} 项归属不明、受管或不可写的对象。").format(n=len(missing) - len(items)))
    st.caption(_t("每次最多 100 项，每条最多 500 字。只填补空白注释，任一对象变化时整批停止。请勿填写敏感信息。"))
    st.caption(_t("仅写入所选 Neo4j 对象的 comment，不修改源库。来源提供的说明优先，后续导入血缘可能更新此注释。"))
    scope = _key(id(client), data["database_id"], data["uid"], state.get("_graph_seen"),
                 state.get("_graph_upload_generation", 0))
    limit = annotations.MAX_ANNOTATIONS
    if len(items) > limit:
        groups = {f"{i + 1} – {min(i + limit, len(items))}": i for i in range(0, len(items), limit)}
        start = groups[st.selectbox(_t("选择填写范围"), list(groups), key=f"notes_range_{scope}")]
        items = items[start:start + limit]
        st.caption(_t("请先保存本批，再切换范围或调整筛选条件。"))
    mode = st.radio(_t("填写方式"), [_t("手动填写"), _t("导入 CSV"), _t("AI 草稿")],
                    key=f"notes_mode_{scope}", horizontal=True)
    use_ai = mode == _t("AI 草稿")
    token = _key(scope, mode, [row.target.revision for row in items])
    if not use_ai:
        state.pop(_AI_DRAFT, None)
    try:
        if use_ai:
            draft = _suggest(items, token)
        elif mode == _t("导入 CSV"):
            draft = _upload(items, token)
        else:
            st.caption(_t("在说明列中填写内容，空白行不提交。调整筛选条件或填写方式前请先保存。"))
            draft = [(item, "") for item in items], token
        if draft:
            pairs, key = draft
            changes = _edit(pairs, key, review=use_ai)
            _confirm(client, data, changes, key)
    except GraphConflict as exc:
        st.warning(_t(str(exc)))
