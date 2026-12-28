"""知识库管理页面（自侧边栏「知识库管理」段迁入）。

Neo4j 图谱的统计、JSON 导出/导入与清除；SQLite 元数据模式下显示提示。
"""
import hashlib
import json
from datetime import datetime

import streamlit as st

from app.graph_updates import refresh_graph, show_graph_conversations, show_update
from app.graph_preview import backup_preview, graph_connection, offline_graph_preview
from app.knowledge_details import render_knowledge_details
from app.knowledge_versions import offer_local_import, render_archive
from app.i18n import _t
from app.styles import render_page_header
from app.ui_icons import icon_header
from config import NEO4J_ENABLED, UPLOAD_MAX_BYTES
from core.knowledge import backup
from core.knowledge.graph_json import LEGACY_LISTS
from core.knowledge.graph_scope import GraphConflict
from core.lineage import list_knowledge_bases
from core.utils.upload_limits import UploadValidationError, read_uploaded_text


def get_knowledge_graph_template() -> dict:
    """返回知识图谱 JSON 导入模板。"""
    return {
        "version": "2.0",
        "format": "text2sql_knowledge_graph",
        "nodes": [
            {
                "label": "Database",
                "properties": {
                    "database_id": 1,
                    "name": "example_db",
                    "db_type": "mysql",
                    "db_language": "SQL",
                    "description": "示例数据库",
                },
            },
            {
                "label": "Table",
                "properties": {
                    "name": "customer",
                    "database": "example_db",
                    "database_id": 1,
                    "description": "客户表",
                    "is_view": False,
                },
            },
            {
                "label": "Column",
                "properties": {
                    "name": "customer_id",
                    "table_name": "customer",
                    "database_id": 1,
                    "data_type": "BIGINT",
                    "description": "客户 ID",
                    "is_primary_key": True,
                    "is_nullable": False,
                },
            },
        ],
        "edges": [
            {
                "type": "HAS_TABLE",
                "start": {
                    "label": "Database",
                    "properties": {"database_id": 1, "name": "example_db"},
                },
                "end": {
                    "label": "Table",
                    "properties": {"database_id": 1, "name": "customer"},
                },
                "properties": {},
            },
            {
                "type": "HAS_COLUMN",
                "start": {
                    "label": "Table",
                    "properties": {"database_id": 1, "name": "customer"},
                },
                "end": {
                    "label": "Column",
                    "properties": {
                        "database_id": 1,
                        "table_name": "customer",
                        "name": "customer_id",
                    },
                },
                "properties": {},
            },
        ],
    }


def _import_key(neo4j, content: str, preview: dict | list[dict]) -> str:
    """绑定上传内容、连接与本次预览，避免复用其他文件的覆盖确认。"""
    digest = hashlib.sha256(content.encode("utf-8"))
    target = [neo4j.uri, neo4j.user, neo4j.database, preview]
    digest.update(json.dumps(target, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def looks_like_lineage(data) -> bool:
    if not isinstance(data, dict):
        return False
    metadata = data.get("metadata")
    return (isinstance(metadata, dict) and "schema_version" in metadata) or any(
        k in data for k in ("table_lineage", "column_lineage", "dependency_lineage",
                            "sql_versions", "parse_issues")
    )


def _export_controls(neo4j, counts):
    st.markdown(icon_header(_t("备份与导出"), "folder", level=4), unsafe_allow_html=True)
    full = _t("完整图谱备份")
    mode = st.radio(_t("导出范围"), [full, _t("元数据导出")], horizontal=True)
    if mode == full:
        st.caption(_t("包含当前 Neo4j 数据库的全部节点、关系和属性，可能包含 SQL 原文。备份和恢复期间请暂停其他写入。请妥善保存，仅向空图库恢复。"))
    else:
        st.warning(_t("仅导出数据库、表、字段、业务概念及其内部关系。分层、处理过程、SQL 版本及其关联不在导出范围内。清空前请使用完整图谱备份。"))
    col1, col2, _ = st.columns([1, 1, 4])
    with col1:
        if st.button(_t("导出"), type="secondary"):
            try:
                with st.spinner(_t("正在导出知识库...")):
                    if mode == full:
                        payload = backup.dump_graph(neo4j, UPLOAD_MAX_BYTES)
                        name = "datatalk_graph_backup.json"
                    else:
                        doc = neo4j.export_knowledge_graph()
                        payload = backup.metadata_bytes(neo4j, doc, UPLOAD_MAX_BYTES)
                        name = "knowledge_graph_export.json"
                        if counts is None:
                            stats = neo4j.execute_query(backup.GRAPH_COUNTS)
                            counts = stats[0] if stats else None
                        if counts:
                            st.caption(_t("未包含 {n} 个节点、{r} 条关系。").format(
                                n=counts["nodes"] - len(doc["nodes"]),
                                r=counts["relationships"] - len(doc["edges"])))
                st.download_button(_t("点击下载 JSON 文件"), data=payload, file_name=name,
                                   mime="application/json", use_container_width=True)
            except GraphConflict as exc:
                st.error(_t(str(exc)))
            except Exception:
                st.error(_t("图谱读取或校验失败，未生成导出文件。请核对连接、节点归属和导入限制。"))
    with col2:
        st.download_button(
            label=_t("下载模板"),
            data=json.dumps(get_knowledge_graph_template(), ensure_ascii=False, indent=2),
            file_name="knowledge_graph_template.json", mime="application/json",
            help=_t("下载可导入的知识图谱 JSON 模板"),
        )


def _backup_comparison(neo4j, doc, preview, key, occupied):
    """仅按钮触发全图读取。跨重跑只保留本会话的分类计数和核验时间。"""
    state = st.session_state
    binding = (key, id(neo4j), occupied, state.get("_graph_seen"), state.get("_graph_upload_generation", 0))
    cache_key = "_backup_comparison"
    if state.get(cache_key, {}).get("binding") != binding:
        state.pop(cache_key, None)
    st.caption(_t("按需只读比对，非空图库也可核验。比对期间请暂停其他写入。"))
    if st.button(_t("与当前图库比对"), key=f"compare_backup_{key}"):
        state.pop(cache_key, None)
        try:
            with st.spinner(_t("正在读取并核对当前图库...")):
                result = backup.compare_graph(neo4j, doc)
        except GraphConflict as exc:
            st.warning(_t("无法确认图库内容。") + " " + _t(str(exc)))
        except Exception:
            st.warning(_t("无法确认图库内容。请检查连接和读取权限后重试。"))
        else:
            state[cache_key] = {
                "binding": binding, "result": result,
                "checked": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
            }
    last = state.get(cache_key)
    if last:
        st.caption(_t("上次比对时间 {when}。结果不会自动更新。").format(when=last["checked"]))
    backup_preview(preview, last["result"] if last else None)


def _restore_controls(neo4j, doc: dict) -> None:
    try:
        preview = backup.preview_restore(neo4j, doc)
        key = _import_key(neo4j, "restore", preview)
        try:
            occupied = bool(neo4j.execute_query("MATCH (n) RETURN 1 LIMIT 1", raise_on_error=True))
        except Exception:
            st.session_state.pop("_backup_comparison", None)
            backup_preview(preview)
            st.warning(_t("无法确认图库内容。请检查连接和读取权限后重试。"))
            return
        _backup_comparison(neo4j, doc, preview, key, occupied)
        if occupied:
            st.warning(_t("恢复目标必须是空图库。请使用独立的空 Neo4j 数据库。"))
            return
        st.caption(_t("恢复目标为当前 Neo4j 数据库 {database}，请仅使用可信备份。").format(database=neo4j.database))
        confirmed = st.checkbox(_t("已核对备份来源和空图库"), key=f"confirm_restore_{key}")
        if st.button(_t("恢复完整图谱"), disabled=not confirmed, key=f"restore_{key}") and confirmed:
            with st.spinner(_t("正在恢复并核验图谱...")):
                backup.restore_graph(neo4j, doc, expected=preview)
            refresh_graph(_t("恢复完成，已核对 {nodes} 个节点和 {relationships} 条关系。").format(**preview))
    except GraphConflict as exc:
        st.error(_t(str(exc)))
    except Exception:
        st.error(_t("无法完成恢复，请核对连接、文件和目标图库。"))


def render_graph_import(neo4j, content: str, import_data) -> None:
    """构建和管理页面共用同一份预览、确认范围和提交逻辑。"""
    if neo4j is None:
        offline_graph_preview(import_data, lineage=looks_like_lineage(import_data))
        return
    if isinstance(import_data, dict) and import_data.get("format") == backup.FORMAT:
        _restore_controls(neo4j, import_data)
        return
    if looks_like_lineage(import_data):
        st.warning(_t("请在「知识图谱构建」中上传标准血缘 JSON 并选择目标知识库。"))
        return
    if isinstance(import_data, dict) and "nodes" in import_data and any(k in import_data for k in LEGACY_LISTS):
        st.warning(_t("文件同时包含两套数据。仅导入 nodes 和 edges，旧版兼容数组将被忽略。"))
    validation = neo4j.validate_knowledge_graph_json(import_data)
    if not validation["valid"]:
        st.error(_t("知识图谱 JSON 结构异常："))
        for error in validation["errors"][:10]:
            st.write(f"- {error}")
        return
    if offer_local_import(neo4j, content, import_data, validation):
        return
    try:
        preview = neo4j.preview_knowledge_graph(import_data)
    except GraphConflict as error:
        st.error(_t(str(error)))
        return
    except Exception:
        st.error(_t("无法核对现有知识库，已暂停导入。请检查连接后重试。"))
        return

    key = _import_key(neo4j, content, preview)
    refs = validation.get("database_refs", [])
    if refs:
        st.caption(_t("导入文件包含数据库：{names}").format(
            names="、".join(f"{r.get('name') or ''} [{r.get('database_id')!r}]" for r in refs)))
    if "summary" in validation:
        st.caption(_t("文件中有 {tables} 张表、{columns} 个字段、{edges} 条关系。").format(**validation["summary"]))
    overwrite = bool(preview["nodes"])
    if overwrite:
        if preview["databases"]:
            st.warning(_t("检测到导入文件中的数据库图谱已存在：{names}。请确认是否覆盖这些数据库的现有图谱。").format(
                names="、".join(str(db.get("name") or db.get("database_id")) for db in preview["databases"])))
        st.warning(_t("将替换 {nodes} 个节点和 {relationships} 条关系，其中包含 {concepts} 个业务概念。").format(**preview))
        confirm = st.checkbox(_t("确认覆盖以上内容"), key=f"confirm_overwrite_import_kg_{key}")
    else:
        st.info(_t("未检测到同名或同 ID 数据库图谱，将直接导入。"))
        confirm = True
    label = _t("覆盖并导入") if overwrite else _t("直接导入")
    if st.button(label, type="primary", use_container_width=True, disabled=not confirm,
                 key=f"import_kg_{key}") and confirm:
        with st.spinner(_t("正在导入知识库...")):
            result = neo4j.import_knowledge_graph(import_data, overwrite=overwrite, expected_preview=preview)
        if "error" in result:
            st.error(_t("导入失败：{err}").format(err=_t(result["error"])))
        else:
            refresh_graph(_t("导入完成：{n} 个节点，{r} 个关系").format(
                n=result["nodes"], r=result["relationships"]),
                database_id=refs[0].get("database_id") if len(refs) == 1 else None)


def _single_database_controls(neo4j):
    try:
        bases = list_knowledge_bases(neo4j)
        options = {f"{d['name']} [{d['id']!r}]": d for d in bases}
        selected = st.selectbox(_t("选择要清理的知识库"), list(options), index=None)
        if not selected:
            return
        db = options[selected]
        if db.get("_snapshot_managed"):
            st.warning(_t("目标知识库由快照管理，不能手动清理。"))
            return
        scope = {"databases": [{"database_id": db["id"]}]}
        preview = neo4j.preview_knowledge_graph(scope)
        refs = preview["databases"]
        if (len(refs) != 1 or refs[0]["database_id"] != db["id"]
                or refs[0]["name"] not in (None, db["name"])):
            st.warning(_t("图谱内容与预览不一致，请重新核对后确认。"))
            return
        st.warning(_t("将删除此知识库的 {nodes} 个节点和 {relationships} 条关系。").format(**preview))
        show_graph_conversations(db["name"], db["id"])
        key = _import_key(neo4j, "single", preview)
        confirm = st.checkbox(_t("确认仅删除所选知识库"), key=f"single_confirm_{key}")
        if st.button(_t("删除所选知识库"), key=f"single_delete_{key}", disabled=not confirm) and confirm:
            result = neo4j.clear_databases_from_import(scope, expected_preview=preview)
            refresh_graph(_t("已删除 {n} 个节点，{r} 个关系").format(
                n=result["nodes"], r=result["relationships"]))
    except GraphConflict as exc:
        st.error(_t(str(exc)))
    except Exception:
        st.error(_t("无法核对清除范围，请稍后重试。"))


def show_knowledge_management() -> None:
    render_page_header(_t("知识库管理"), _t("知识库"))
    show_update()
    neo4j = graph_connection(st.session_state.app_context, enabled=NEO4J_ENABLED)
    counts = None
    catalog = st.container()
    st.markdown(icon_header(_t("导入图谱"), "folder", level=4), unsafe_allow_html=True)
    uploaded = st.file_uploader(_t("上传知识库 JSON 文件"), type=["json"], accept_multiple_files=False,
                                key=f"graph_import_{st.session_state.get('_graph_upload_generation', 0)}",
                                help=_t("支持完整图谱备份和元数据 JSON。"))
    if neo4j:
        with catalog:
            if uploaded is None:
                try:
                    stats = neo4j.execute_query(backup.GRAPH_COUNTS, raise_on_error=True)
                    if stats:
                        counts = stats[0]
                        st.caption(_t("节点：{n} ｜ 关系：{r}").format(n=counts["nodes"], r=counts["relationships"]))
                except Exception:
                    st.caption(_t("无法获取知识库统计"))
            overview = st.container()
            _export_controls(neo4j, counts)
            st.divider()
    if uploaded is not None:
        try:
            content = read_uploaded_text(uploaded, UPLOAD_MAX_BYTES)
            data = backup.parse_json(content)
        except json.JSONDecodeError as exc:
            st.error(_t("JSON 格式异常：第 {line} 行第 {col} 列，{msg}").format(
                line=exc.lineno, col=exc.colno, msg=exc.msg))
        except UploadValidationError as exc:
            st.error(str(exc))
        except (RecursionError, ValueError):
            st.error(_t("JSON 包含重复字段、嵌套过深或数值异常。"))
        else:
            render_graph_import(neo4j, content, data)
        # 上传期间不混排其他删除入口。
        return

    st.session_state.pop("_backup_comparison", None)
    if neo4j:
        with overview:
            render_knowledge_details(neo4j)
            render_archive(neo4j)
            st.divider()
    if counts and counts["nodes"]:
        st.divider()
        st.markdown(icon_header(_t("清除知识库"), "shield-check", level=4), unsafe_allow_html=True)
        _single_database_controls(neo4j)
        with st.expander(_t("高级操作 · 清空当前 Neo4j 数据库")):
            st.warning(_t("将清空全部知识库、血缘和 SQL 版本。请先下载并验证完整备份。"))
            name = st.text_input(_t("输入当前 Neo4j 数据库名以继续"), placeholder=neo4j.database)
            if name and name == neo4j.database:
                _show_clear_controls(neo4j, counts)


def _show_clear_controls(neo4j, counts: dict) -> None:
    generation = st.session_state.get("_clear_generation", 0)
    target = _import_key(neo4j, f"clear-{generation}", counts)
    preview_key = "_clear_graph_preview"
    st.caption(_t("清除目标为当前 Neo4j 数据库 {database} 中的全部内容。").format(database=neo4j.database))
    col_clear1, col_clear2 = st.columns([3, 1])
    with col_clear1:
        clear_confirm = st.checkbox(
            _t("确认清除"),
            key=f"confirm_clear_kg_{target}",
            help=_t("勾选后点击清除按钮将删除所有知识图谱数据"),
        )
    ready = st.session_state.get(preview_key, {}).get("target") == target
    if not clear_confirm:
        st.session_state.pop(preview_key, None)
    elif not ready:
        try:
            preview = neo4j.preview_knowledge_graph()
        except Exception:
            st.error(_t("无法核对清除范围，请稍后重试。"))
            return
        if any(preview[key] != counts[key] for key in ("nodes", "relationships")):
            st.error(_t("图谱内容与预览不一致，请重新核对后确认。"))
            return
        st.session_state[preview_key] = {"target": target, "preview": preview}
    with col_clear2:
        clear_btn = st.button(
            _t("清除知识库"),
            key=f"clear_kg_{target}",
            use_container_width=True,
            type="secondary",
            disabled=not clear_confirm,
        )

    if clear_btn and clear_confirm and ready:
        if st.session_state.initialized:
            with st.spinner(_t("正在清除知识库...")):
                expected = st.session_state.pop(preview_key)["preview"]
                st.session_state["_clear_generation"] = generation + 1
                result = neo4j.clear_knowledge_graph(expected_preview=expected)
                if "error" in result:
                    st.error(_t("清除失败：{err}").format(err=_t(result['error'])))
                else:
                    refresh_graph(_t("已删除 {n} 个节点，{r} 个关系").format(
                        n=result["nodes"], r=result["relationships"]))
