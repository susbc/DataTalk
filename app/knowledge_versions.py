"""知识库结构版本的主动留存、比较与独立副本恢复。"""
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import streamlit as st

from app.graph_updates import refresh_graph
from app.i18n import _t
from app.structure_comparison import render_comparison
from config import DATA_DIR, UPLOAD_MAX_BYTES
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.versions import Version, VersionStore, structure_digest, structure_info


def _store() -> VersionStore:
    return VersionStore(Path(DATA_DIR) / "knowledge_versions.db", UPLOAD_MAX_BYTES)


def _key(client, *parts) -> str:
    value = json.dumps([client.uri, client.database, client.user, *parts], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def _label(v: Version) -> str:
    when = datetime.fromisoformat(v.saved_at).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return f"#{v.id} · {v.name} [{v.database_id!r}] · {when}" + (f" · {v.note}" if v.note else "")


def _save(client, store, payload, token, label):
    note = st.text_input(_t("版本备注（可选）"), max_chars=80, key=f"note_{token}")
    if st.button(label, key=f"save_{token}"):
        version, created = store.save(client, payload, note)
        if created:
            st.success(_t("已保存本地结构版本 #{id}。").format(id=version.id))
        else:
            st.info(_t("结构与最新版本 #{id} 相同，未重复保存。").format(id=version.id))


def offer_local_import(client, content: str, doc: dict, validation: dict) -> bool:
    """已校验的结构文件可先存到本地。选定本地模式时不进入 Neo4j 导入流程。"""
    try:
        info = structure_info(doc, validation)
    except GraphConflict:
        return False
    payload = content.encode()
    token = _key(client, "upload", hashlib.sha256(payload).hexdigest())
    local = _t("仅保存本地版本")
    mode = st.radio(_t("单库结构文件用途"), [local, _t("导入当前图库")], horizontal=True,
                    key=f"import_mode_{token}")
    if mode != local:
        return False
    st.text(_t("知识库 {name} · ID {db} · {tables} 张表 · {columns} 个字段").format(
        db=repr(info["database_id"]), **info))
    st.caption(_t("仅保存到本机，不写入图库。移除上传文件后，可在知识库管理的本地结构版本库中对比或恢复副本。"))
    try:
        _save(client, _store(), payload, token, _t("保存上传的结构"))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _version_error(exc)
    return True


def _compare_saved(client, store, version, archived, peers, token):
    options = {_label(v): v for v in peers}
    picked = st.selectbox(_t("选择另一个历史版本"), list(options), index=None, key=f"peer_{token}")
    if picked not in options:
        return
    peer = options[picked]
    second = store.read(client, peer)
    # 即使先选了最新版本，也始终按保存顺序展示旧 → 新。
    old, new = sorted(((version, archived), (peer, second)), key=lambda item: item[0].id)
    render_comparison(client, new[1], old[1].decode(), key=token, old_id=old[0].id, new_id=new[0].id)


def _open_version(client, store, items, prefix, current=None):
    if not items:
        st.caption(_t("还没有保存结构版本。"))
        return
    options = {_label(v): v for v in items}
    picked = st.selectbox(_t("选择已保存版本"), list(options), index=None, key=f"saved_{prefix}")
    if not picked or picked not in options:
        return
    version = options[picked]
    token = _key(client, prefix, version.id, version.digest, st.session_state.get("_graph_upload_generation", 0))
    archived = store.read(client, version)
    st.caption(_t("已保存 {tables} 张表、{columns} 个字段 · 版本 {digest}").format(
        tables=version.tables, columns=version.columns, digest=version.digest[:12]))
    st.download_button(_t("下载此版本"), data=archived, file_name=f"schema_v{version.id}.json",
                       mime="application/json", key=f"download_{token}")
    view, compare = _t("查看"), _t("对比两个版本")
    copy, remove = _t("恢复为独立副本"), _t("删除本地版本")
    peers = [v for v in items if v.db_key == version.db_key and v.name == version.name and v.id != version.id]
    modes = [view, compare, copy, remove] if peers else [view, copy, remove]
    mode = st.radio(_t("版本操作"), modes, horizontal=True, key=f"mode_{token}")
    if mode == view and current:
        if current[0] == version.name:
            render_comparison(client, current[1], archived.decode(), key=token, old_id=version.id)
        else:
            st.info(_t("知识库已更名，无法与当前结构对比。请核对原名称。"))
    elif mode == compare and peers:
        _compare_saved(client, store, version, archived, peers, token)
    elif mode == copy:
        st.info(_t("将在当前 Neo4j 数据库中新建结构副本，保留原库及会话。副本不含业务关系、血缘或 SQL 版本。"))
        name = st.text_input(_t("副本名称"), value=f"{version.name[:100]} · v{version.id}",
                             max_chars=128, key=f"name_{token}").strip()
        if not name or name == version.name:
            st.warning(_t("请为副本填写与原库不同的新名称，最多 128 个字符。"))
            return
        binding = _key(client, token, name)
        confirmed = st.checkbox(_t("已核对所选版本及新库名称"), key=f"confirm_copy_{binding}")
        if st.button(copy, key=f"copy_{binding}", disabled=not confirmed) and confirmed:
            with st.spinner(_t("正在校验版本并创建副本...")):
                database_id = store.restore_copy(client, version, name)
            st.session_state["_open_kb_details_id"] = database_id
            refresh_graph(_t("已从版本 #{id} 创建独立副本「{name}」。").format(
                id=version.id, name=name), database_id=database_id)
    elif mode == remove:
        confirmed = st.checkbox(_t("仅删除所选本地版本，无法撤销。图库数据将保留。"), key=f"confirm_delete_{token}")
        if st.button(remove, key=f"delete_{token}", disabled=not confirmed) and confirmed:
            store.delete(client, version)
            st.session_state["_removed_schema_version"] = version.id
            st.rerun()


def _version_error(error):
    if isinstance(error, GraphConflict):
        st.error(_t(str(error)))
    else:
        st.error(_t("本地版本操作失败，请检查版本文件、数据目录权限及图谱连接。"))


def render_versions(client, entry, data, payload):
    db = entry["database_id"]
    prefix = _key(client, "selected", db)
    if not st.checkbox(_t("保存与查看本库结构版本"), key=f"versions_{prefix}"):
        return
    st.caption(_t("手动保存在本机，含表、字段、说明和停用标记。请勿将密码或敏感内容写入说明和备注。"))
    store = _store()
    try:
        _save(client, store, payload, _key(client, prefix, structure_digest(payload)), _t("保存当前结构"))
        _open_version(client, store, store.list(client, db), prefix, (data["name"], payload))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:
        _version_error(exc)


def render_archive(client):
    """原库已删除或当前图库为空时，仍能访问本机主动保存的版本。"""
    removed = st.session_state.pop("_removed_schema_version", None)
    if removed:
        st.success(_t("已删除本地版本 #{id}。").format(id=removed))
    store = _store()
    if not store.path.exists():
        return
    with st.expander(_t("本地结构版本库")):
        st.caption(_t("按当前 Neo4j 地址、数据库和账号显示已保存版本，原库移除后仍可恢复为副本。"))
        try:
            _open_version(client, store, store.list(client), _key(client, "archive"))
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as exc:
            _version_error(exc)
