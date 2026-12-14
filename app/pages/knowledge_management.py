"""知识库管理页面（自侧边栏「知识库管理」段迁入）。

Neo4j 图谱的统计、JSON 导出/导入与清除；SQLite 元数据模式下显示提示。
"""
import hashlib
import json

import streamlit as st

from app.i18n import _t
from app.styles import render_page_header
from app.ui_icons import icon_header
from config import NEO4J_ENABLED, UPLOAD_MAX_BYTES
from core.knowledge.graph_scope import GraphConflict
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
        "databases": [
            {
                "database_id": 1,
                "name": "example_db",
                "db_type": "mysql",
                "db_language": "SQL",
                "description": "示例数据库",
            }
        ],
        "tables": [
            {
                "name": "customer",
                "database": "example_db",
                "database_id": 1,
                "description": "客户表",
                "is_view": False,
            }
        ],
        "columns": [
            {
                "name": "customer_id",
                "table_name": "customer",
                "database_id": 1,
                "data_type": "BIGINT",
                "description": "客户 ID",
                "is_primary_key": True,
                "is_nullable": False,
            }
        ],
        "relationships": [
            {
                "relationship_type": "CONNECTS",
                "from_table": "customer",
                "from_database_id": 1,
                "from_column": "customer_id",
                "to_table": "order",
                "to_database_id": 1,
                "to_column": "customer_id",
                "join_type": "LEFT JOIN",
                "weight": 1.0,
                "occurrence_count": 1,
                "source": "manual",
            }
        ],
        "concepts": [
            {
                "name": "客户域",
                "description": "客户相关数据",
                "tags": ["客户"],
                "related_tables": ["customer"],
            }
        ],
    }


def _import_key(neo4j, content: str, preview: dict | list[dict]) -> str:
    """绑定上传内容、连接与本次预览，避免复用其他文件的覆盖确认。"""
    digest = hashlib.sha256(content.encode("utf-8"))
    target = [neo4j.uri, neo4j.user, neo4j.database, preview]
    digest.update(json.dumps(target, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def show_knowledge_management() -> None:
    render_page_header(_t("知识库管理"), _t("知识库"))

    ctx = st.session_state.app_context
    if not (NEO4J_ENABLED and ctx and ctx.neo4j_client and ctx.neo4j_client.driver):
        st.info(_t("Neo4j 未启用：当前为 SQLite 元数据模式，无需图谱管理。"
                   "可在「知识图谱构建」页面从 DDL 文件构建。"))
        return

    neo4j = ctx.neo4j_client

    # 统计
    counts = None
    try:
        stats = neo4j.execute_query("""
        MATCH (n)
        OPTIONAL MATCH (n)-[r]-()
        RETURN count(DISTINCT n) as nodes, count(DISTINCT r) as relationships
        """, raise_on_error=True)
        if stats:
            counts = stats[0]
            st.caption(
                _t("节点：{n} ｜ 关系：{r}").format(
                    n=stats[0].get('nodes', 0),
                    r=stats[0].get('relationships', 0),
                )
            )
    except Exception:
        st.caption(_t("无法获取知识库统计"))

    st.caption(_t("JSON 导出包含数据库、表、字段、业务概念及它们之间的关系。清空图谱前，请另行备份处理过程、SQL 版本等其他节点。"))
    # 导出 / 下载模板：紧凑小按钮，不撑满整行
    col1, col2, _ = st.columns([1, 1, 4])
    with col1:
        if st.button(_t("导出"), type="secondary"):
            if st.session_state.initialized:
                with st.spinner(_t("正在导出知识库...")):
                    export_data = neo4j.export_knowledge_graph()
                    if export_data:
                        json_str = json.dumps(export_data, ensure_ascii=False, indent=2)
                        st.download_button(
                            label=_t("点击下载 JSON 文件"),
                            data=json_str,
                            file_name="knowledge_graph_export.json",
                            mime="application/json",
                            use_container_width=True,
                        )
                    else:
                        st.error(_t("图谱读取或校验失败，未生成导出文件。请核对连接、节点归属和导入限制。"))
    with col2:
        st.download_button(
            label=_t("下载模板"),
            data=json.dumps(
                get_knowledge_graph_template(), ensure_ascii=False, indent=2
            ),
            file_name="knowledge_graph_template.json",
            mime="application/json",
            help=_t("下载可导入的知识图谱 JSON 模板"),
        )

    st.divider()

    # 导入
    st.markdown(icon_header(_t("导入图谱"), "folder", level=4),
                unsafe_allow_html=True)
    uploaded_file = st.file_uploader(
        _t("上传知识库 JSON 文件"),
        type=["json"],
        accept_multiple_files=False,
        help=_t("上传之前导出的知识库 JSON 文件进行恢复"),
    )

    if uploaded_file is not None:
        try:
            content = read_uploaded_text(uploaded_file, UPLOAD_MAX_BYTES)
            import_data = json.loads(content)
        except json.JSONDecodeError as e:
            import_data = None
            st.error(_t("JSON 格式异常：第 {line} 行第 {col} 列，{msg}").format(
                line=e.lineno, col=e.colno, msg=e.msg))
        except UploadValidationError as e:
            import_data = None
            st.error(str(e))
        except (RecursionError, ValueError):
            import_data = None
            st.error(_t("JSON 嵌套过深或数值超出可读取范围。"))

        if import_data is None:
            st.warning(_t("格式异常，是否下载模板后按模板调整？"))
        else:
            validation = neo4j.validate_knowledge_graph_json(import_data)
            if not validation["valid"]:
                st.error(_t("知识图谱 JSON 结构异常："))
                for error in validation["errors"]:
                    st.write(f"- {error}")
            else:
                database_refs = validation.get("database_refs", [])
                try:
                    preview = neo4j.preview_knowledge_graph(import_data)
                except GraphConflict as error:
                    st.error(_t(str(error)))
                    return
                except Exception:
                    st.error(_t("无法核对现有知识库，已暂停导入。请检查连接后重试。"))
                    return
                import_key = _import_key(neo4j, content, preview)
                existing_databases = preview["databases"]
                if database_refs:
                    st.caption(_t("导入文件包含数据库：{names}").format(
                        names="、".join(
                            str(db.get("name") or db.get("database_id"))
                            for db in database_refs
                        )))

                if preview["nodes"]:
                    if existing_databases:
                        st.warning(_t(
                            "检测到导入文件中的数据库图谱已存在：{names}。"
                            "请确认是否覆盖这些数据库的现有图谱。"
                        ).format(names="、".join(
                            str(db.get("name") or db.get("database_id"))
                            for db in existing_databases
                        )))
                    st.warning(_t("将替换 {nodes} 个节点和 {relationships} 条关系，其中包含 {concepts} 个业务概念。").format(**preview))
                    confirm_import = st.checkbox(
                        _t("确认覆盖以上内容"),
                        key=f"confirm_overwrite_import_kg_{import_key}",
                    )
                    import_clicked = st.button(
                        _t("覆盖并导入"),
                        type="primary",
                        use_container_width=True,
                        disabled=not confirm_import,
                        key=f"overwrite_import_kg_btn_{import_key}",
                    )
                    overwrite = True
                else:
                    st.info(_t("未检测到同名或同 ID 数据库图谱，将直接导入。"))
                    import_clicked = st.button(
                        _t("直接导入"),
                        type="primary",
                        use_container_width=True,
                        key=f"direct_import_kg_btn_{import_key}",
                    )
                    overwrite = False

                if import_clicked and (not overwrite or confirm_import):
                    with st.spinner(_t("正在导入知识库...")):
                        result = neo4j.import_knowledge_graph(
                            import_data, overwrite=overwrite, expected_preview=preview,
                        )
                        if "error" in result:
                            st.error(_t("导入失败：{err}").format(
                                err=_t(result['error'])))
                        else:
                            st.success(
                                _t("导入完成：{n} 个节点，{r} 个关系").format(
                                    n=result['nodes'], r=result['relationships']
                                )
                            )
                            _reset_and_reinit()

    st.divider()

    # 清除
    st.markdown(icon_header(_t("清除知识库"), "shield-check", level=4),
                unsafe_allow_html=True)
    if not counts or not counts["nodes"]:
        return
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
                    st.success(
                        _t("已删除 {n} 个节点，{r} 个关系").format(
                            n=result['nodes'], r=result['relationships']
                        )
                    )
                    _reset_and_reinit()


def _reset_and_reinit() -> None:
    """导入/清除后重置应用上下文并重新初始化。"""
    ctx = st.session_state.get("app_context")
    if ctx:
        ctx.reset()
    for key in ["initialized", "app_context"]:
        if key in st.session_state:
            del st.session_state[key]
    st.session_state.pop("_clear_graph_preview", None)
    st.success(_t("知识库已更新，系统将重新初始化..."))
    st.rerun()
