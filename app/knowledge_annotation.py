"""仅允许从已定位的缺说明项补充本库图谱注释。"""

import hashlib
import json

import streamlit as st

from app.graph_updates import refresh_graph
from app.i18n import _t
from core.knowledge import annotations
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.quality import Finding


def _key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def render_annotation(client, data: dict, finding: Finding) -> None:
    if finding.code not in ("table_comment", "column_comment"):
        return
    try:
        target = annotations.prepare_annotation(client, data, finding)
    except annotations.AnnotationError as exc:
        st.warning(_t(str(exc)))
        return
    except Exception:
        st.warning(_t("无法确认此对象仍可补充说明，请刷新并核对归属和现有说明。"))
        return
    db = data["database_id"]
    obj = f"{finding.table}.{finding.column}" if finding.column else finding.table
    st.text(_t("补充说明 · 知识库 {name}（ID {db}） · {obj}").format(
        name=data.get("name") or "—", db=repr(db), obj=obj))
    st.caption(_t("仅写入所选 Neo4j 对象的 comment，不修改源库。来源提供的说明优先，后续导入血缘可能更新此注释。"))
    st.caption(_t("请勿填写密码、个人信息或其他敏感内容。"))
    # 草稿按连接和对象隔离。保留同一对象的草稿，版本变动时要求重新确认。
    draft = _key(id(client), id(getattr(client, "driver", None)), client.uri, client.user, client.database,
                 db, data.get("uid"), data.get("name"),
                 finding.code, finding.table_uid, finding.column_uid, finding.table, finding.column)
    raw = st.text_area(_t("补充说明（最多 500 字）"), max_chars=500, key=f"annotation_text_{draft}")
    valid = bool(raw.strip()) and len(raw) <= 500 and "\x00" not in raw
    if raw and not valid:
        st.warning(_t("说明不能全为空白、包含空字符或超过 500 字。"))
    state = st.session_state
    attempt = state.get("_annotation_attempt", 0)
    binding = _key(draft, raw, target.revision, state.get("_graph_seen"),
                   state.get("_graph_upload_generation", 0), attempt)
    confirmed = st.checkbox(_t("已核对知识库、对象和说明内容"), disabled=not valid,
                            key=f"annotation_confirm_{binding}")
    ready = valid and confirmed
    if not st.button(_t("保存说明"), disabled=not ready, key=f"annotation_save_{binding}") or not ready:
        return
    state["_annotation_attempt"] = attempt + 1
    try:
        annotations.save_annotation(client, target, raw.strip())
    except annotations.AnnotationError as exc:
        st.warning(_t(str(exc)))
    except GraphConflict:
        st.warning(_t("对象或说明可能已变化，请刷新并重新核对后再保存。"))
    except Exception:
        st.error(_t("无法确认说明是否已保存，请检查连接并刷新后核对。"))
    else:
        try:
            refresh_graph(_t("说明已保存到知识库。"), database_id=db)
        except Exception:
            st.warning(_t("说明已保存。请重新读取图谱索引，无需重复提交。"))
