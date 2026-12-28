"""
知识图谱构建页面
支持从 DDL 文件或活体数据库构建知识图谱
"""
# ruff: noqa: E402
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Dict

from app.styles import render_page_header
from app.ui_icons import icon, icon_header
import streamlit as st
from pathlib import Path
import sys

# 添加项目路径
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from app.i18n import _t
from app.graph_updates import refresh_graph, show_graph_conversations, show_update
from app.pages.knowledge_management import looks_like_lineage as _looks_like_lineage_json, render_graph_import
from core.knowledge.backup import parse_json
from app.graph_preview import graph_connection, offline_graph_preview
from app.graph_status import render_graph_status
from app.live_sync import sync_options
from core.live_db import DatabaseConfigStore, LiveDbError, connection_fingerprint, dialect_label
from core.live_db.metadata_builder import build_three_layer_graph, plan_live_build, preview_live_sync
from core.lineage import (
    HiveSqlLineageParser,
    LineageDocument,
    LineageNeo4jLoader,
    LineageValidator,
    count_lineage_edges_for_db,
    list_knowledge_bases,
)
from core.lineage.template import lineage_template_json
from config import NEO4J_ENABLED, UPLOAD_MAX_BYTES
from core.utils.log_sanitizer import mask_sensitive
from core.utils.upload_limits import UploadValidationError, read_uploaded_text


def _lineage_key(*values: str | None) -> str:
    """只保存输入内容的摘要，避免沿用不同来源或不同连接上的确认。"""
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def _schema_hint(content: str | None) -> Dict:
    """保留字段顺序。已声明所属库的表不能作为其他库的同名表提示。"""
    if content is None:
        return {}
    data = json.loads(content)
    if not isinstance(data, dict) or not isinstance(data.get("tables"), list):
        raise ValueError(_t("元数据需要有效的表和字段列表。"))
    hint: Dict[str, Dict[str, str]] = {}
    for table in data["tables"]:
        if not isinstance(table, dict) or not isinstance(table.get("columns", []), list):
            raise ValueError(_t("元数据需要有效的表和字段列表。"))
        cols = {}
        for column in table.get("columns", []):
            name = column.get("name") if isinstance(column, dict) else None
            if not isinstance(name, str) or not name.strip() or name in cols:
                raise ValueError(_t("元数据字段名为空或重复，请核对字段顺序。"))
            cols[name] = column.get("data_type") or column.get("type") or ""
        if not cols:
            continue
        name, database = table.get("name"), table.get("database")
        if name and database and table.get("catalog") and table.get("environment"):
            key = f"{table['catalog']}.{table['environment']}.{database}.{name}"
        else:
            key = f"{database}.{name}" if database and name else table.get("qualified_name") or name
        if not isinstance(key, str) or not key.strip() or key in hint:
            raise ValueError(_t("元数据表名为空或重复，请明确表的所属库。"))
        hint[key] = cols
    return hint


@dataclass(frozen=True)
class _LineageSelection:
    database: dict
    edge_count: int | None  # None 表示新建知识库
    replace_existing: bool
    reviewed: bool

    def load(self, doc, client) -> dict:
        """解析和校验文件耗时不定，提交前再次检查目标和覆盖范围。"""
        changed = _t("目标知识库或血缘关系已变更，请核对后重新导入。")
        if not self.reviewed:
            raise ValueError(changed)
        bases = list_knowledge_bases(client)
        db_id = self.database["id"]
        matches = [db for db in bases if db["id"] == db_id]
        if self.edge_count is None:
            if matches or any(db["name"] == self.database["name"] for db in bases):
                raise ValueError(_t("同名知识库已存在，请改用「补充到已有知识库」。"))
        elif matches != [self.database] or count_lineage_edges_for_db(client, db_id) != self.edge_count:
            raise ValueError(changed)
        if self.edge_count and not self.replace_existing:
            raise ValueError(_t("目标库已有血缘关系，请勾选覆盖确认后再导入"))
        return LineageNeo4jLoader(client).load(
            doc, target_database=self.database, replace_existing=self.replace_existing,
        )


def _lineage_target_selector(key_prefix: str, source_key: str) -> _LineageSelection | None:
    """JSON、SQL 两个入口分别保存用户实际看到的目标与覆盖范围。"""
    st.markdown(f"**{_t('目标血缘知识库')}**")
    st.caption(_t("Hive 的 ODS/DIM/DWD/DWM/DWS/ADS 分层会统一归属所选数仓知识库。"))
    client = st.session_state.get("kg_neo4j_client")
    if not st.session_state.get("kg_connected") or not client:
        return None
    try:
        bases = list_knowledge_bases(client)
    except Exception as exc:
        st.error(_t("读取知识库列表失败：{err}").format(err=_safe_error_message(exc)))
        return None

    modes = {_t("补充到已有知识库"): "existing", _t("新建知识库节点"): "new"}
    mode_label = st.radio(
        _t("写入方式"),
        options=list(modes),
        horizontal=True,
        key=f"{key_prefix}_mode",
    )
    mode = modes[mode_label]
    target = None
    existing_edges = None
    view_key = f"{key_prefix}_view"
    previous = st.session_state.get(view_key)
    if mode == "existing":
        if not bases:
            st.info(_t("图谱中暂无可选知识库，请切换为「新建知识库节点」。"))
            return None
        options = {f"{db['name']}（{db['db_type']}） [{db['id']}]": db for db in bases}
        index = 0
        if previous:
            index = next((i for i, db in enumerate(options.values()) if db["id"] == previous[0]["id"]), None)
        selected = st.selectbox(
            _t("选择已有知识库"), options=list(options), index=index,
            key=f"{key_prefix}_existing",
        )
        if selected not in options:
            st.warning(_t("原知识库不可用，请重新选择。"))
            return None
        target = dict(options[selected])
        if target.get("_snapshot_managed"):
            st.warning(_t("目标知识库由快照管理，不能手动导入血缘。"))
            return None
        try:
            existing_edges = count_lineage_edges_for_db(client, target["id"])
        except Exception as exc:
            st.error(_t("检查已有血缘关系失败：{err}").format(
                err=_safe_error_message(exc)))
            return None
    else:
        st.session_state.pop(view_key, None)
        new_name = st.text_input(
            _t("新知识库名称"), key=f"{key_prefix}_new_name",
            placeholder=_t("例如：企业级 Hive 数仓"),
        )
        new_type = st.selectbox(
            _t("知识库数据库类型"),
            ["hive", "mysql", "oracle", "oceanbase", "opengauss",
             "goldendb", "postgresql", "sparksql"],
            key=f"{key_prefix}_new_type",
        )
        if new_name.strip():
            target = {
                "id": f"kb:{new_name.strip()}",
                "_lineage_revision": None,
                "name": new_name.strip(),
                "db_type": new_type,
                "db_language": "SQL",
            }
            if any(db["id"] == target["id"] or db["name"] == target["name"]
                   for db in bases):
                st.warning(_t("同名知识库已存在，请改用「补充到已有知识库」。"))
                target = None

    if target is None:
        return None
    reviewed = True
    if mode == "existing":
        connection = _lineage_key(*(getattr(client, k, None) for k in ("uri", "user", "database")))
        view = (target, existing_edges, source_key, connection)
        reviewed = previous == view
        st.session_state[view_key] = view
    replace_existing = False
    if existing_edges:
        if not reviewed:
            st.session_state[f"{key_prefix}_replace"] = False
        st.warning(_t(
            "目标知识库已存在 {n} 条血缘/依赖关系。确认写入将覆盖这些旧关系；"
            "元数据节点与 CONNECTS 业务关系会保留。"
        ).format(n=existing_edges))
        replace_existing = st.checkbox(
            _t("确认覆盖已有血缘关系"), key=f"{key_prefix}_replace")
    else:
        st.caption(_t("未检测到旧血缘关系，本次将直接补充写入。"))
    return _LineageSelection(target, existing_edges, replace_existing, reviewed)


def _load_lineage_json(content: str, neo4j_client, selection: _LineageSelection) -> Dict:
    """标准血缘 JSON → 校验 → 指定知识库幂等导入。"""
    import json as _json
    data = _json.loads(content)
    doc = LineageDocument.from_dict(data)  # pydantic 结构校验
    result = LineageValidator().validate(doc, replace_existing=selection.replace_existing)
    if result["errors"]:
        raise ValueError(
            _t("血缘 JSON 校验失败：{errs}").format(
                errs="；".join(result["errors"][:5]))
        )
    stats = selection.load(doc, neo4j_client)
    return {
        "tables": len(doc.tables),
        "columns": sum(len(t.columns) for t in doc.tables),
        "table_lineage": len(doc.table_lineage),
        "column_lineage": sum(len(edge.source_column_ids) for edge in doc.column_lineage),
        "dependencies": len(doc.dependency_lineage),
        "issues": len(doc.parse_issues),
        "warnings": result["warnings"],
        "written": stats["written"],
    }


def _safe_error_message(exc: Exception) -> str:
    """对用户展示的错误信息脱敏：掩码连接串中的账号密码与常见敏感字段。"""
    text = str(exc)
    text = re.sub(r'://[^:@\s/]+:[^@\s/]+@', '://***:***@', text)
    return mask_sensitive(text)


def _connection_version(record: dict) -> tuple[str, str, str, str | None]:
    # 名称会写入图谱，但不参与连接参数指纹。
    return record["id"], record["name"], connection_fingerprint(record), record.get("tested_at")


def _connection_to_build(store: DatabaseConfigStore, configs: list[dict]) -> tuple | None:
    """按稳定 ID 恢复选择，只允许构建用户上次看到且仍通过测试的连接。"""
    previous = st.session_state.get("_live_metadata_view")
    options = {f"{row['name']} · {dialect_label(row['dialect'])}": row for row in configs}
    index = 0
    if previous:
        index = next((i for i, row in enumerate(options.values()) if row["id"] == previous[0]), None)
    label = st.selectbox(
        _t("选择已测试数据库"), options=list(options), index=index, key="live_metadata_config",
    )
    selected = options.get(label)
    if not selected:
        st.warning(_t("所选数据库配置已不存在，请重新选择"))
        return None

    version = _connection_version(selected)
    st.session_state["_live_metadata_view"] = version
    physical_name = selected.get("schema") or selected["database"]
    st.caption(_t("连接目标：{name}").format(name=physical_name))
    target = None
    if st.session_state.kg_connected:
        try:
            target = plan_live_build(st.session_state.kg_neo4j_client, selected)
        except Exception:
            st.warning(_t("无法核对构建目标。请检查所选连接和 Neo4j 后重试。"))
        if target:
            if target.conflict:
                st.warning(_t("同名知识库属于旧版或其他连接，将保留原库和对话。"))
                show_graph_conversations(selected["name"], target.preserved_id)
            action = _t("更新知识库") if target.existing else _t("新建知识库")
            st.caption(f"{action} · {target.name} · " + _t("目标版本 {version}").format(
                version=target.database_id.rsplit(":", 1)[-1][:12]))
            if target.existing:
                show_graph_conversations(target.name, target.database_id)
    previous_target = st.session_state.get("_live_build_target")
    st.session_state["_live_build_target"] = target
    options = sync_options(st.session_state.kg_neo4j_client, store, selected, version, target)
    clicked = st.button(
        _t("连接并构建"), type="primary", use_container_width=True,
        key="build_db", disabled=options is None,
    )
    if not clicked or target is None or options is None:
        return None
    current = store.get(selected["id"])
    if (
        previous != version or previous_target != target or not current or not store.is_tested(current)
        or _connection_version(current) != version
    ):
        st.warning(_t("其他窗口已更改此连接。已重新加载，请核对后再操作。"))
        return None
    if "expected_sync" not in options:
        options["expected_sync"] = preview_live_sync(
            st.session_state.kg_neo4j_client, current, connection_store=store, expected_target=target,
        )
    return current, target, options


def _refresh_app_context(message: str = "", database_id=None):
    refresh_graph(message or _t("构建完成，已写入知识图谱。"), database_id=database_id)


def _render_file_builder():
    st.markdown(icon_header(_t("从 DDL/JSON 文件构建知识图谱"), "folder", level=4), unsafe_allow_html=True)
    st.caption(_t("支持建表 DDL、元数据 JSON 和标准血缘 JSON。系统会先解析文件并核对写入目标。"))
    st.download_button(_t("下载标准血缘 JSON 模板"), data=lineage_template_json(),
                       file_name="lineage_template.json", mime="application/json")
    uploaded = st.file_uploader(_t("上传 DDL 或 JSON 文件"), type=["sql", "txt", "json"],
                                key=f"graph_build_{st.session_state.get('_graph_upload_generation', 0)}",
                                help=_t("选择包含 CREATE TABLE 语句的 SQL 文件或 JSON 元数据文件"))
    if uploaded is None:
        return
    file_types = {_t(value): value for value in ("自动检测", "DDL (.sql)", "JSON (.json)")}
    mode = file_types[st.selectbox(_t("文件类型"), list(file_types))]
    client = st.session_state.kg_neo4j_client
    try:
        content = read_uploaded_text(uploaded, UPLOAD_MAX_BYTES).removeprefix("\ufeff")
        is_json = mode == "JSON (.json)" or (mode == "自动检测" and (
            uploaded.name.lower().endswith(".json") or content.lstrip().startswith(("{", "["))))
        if not is_json:
            from app.ddl_builder import _render_ddl
            _render_ddl(content, client)
            return
        data = parse_json(content)
        if not st.session_state.kg_connected:
            offline_graph_preview(data, lineage=_looks_like_lineage_json(data))
            return
        if not _looks_like_lineage_json(data):
            render_graph_import(client, content, data)
            return
        if "nodes" in data or "edges" in data:
            st.error(_t("文件混用了血缘与图谱格式，请分开上传。"))
            return
        target = _lineage_target_selector("json_lineage_target", _lineage_key(content))
        if st.button(_t("开始构建"), type="primary", use_container_width=True):
            if target is None:
                st.error(_t("请先选择已有知识库，或填写新知识库名称"))
            elif target.edge_count and not target.replace_existing:
                st.warning(_t("目标库已有血缘关系，请勾选覆盖确认后再导入"))
            else:
                with st.spinner(_t("校验并导入血缘 JSON...")):
                    result = _load_lineage_json(content, client, target)
                _refresh_app_context(_t("血缘导入完成：{n} 行写入").format(
                    n=result["written"]), target.database["id"])
    except json.JSONDecodeError as exc:
        st.error(_t("JSON 格式异常：第 {line} 行第 {col} 列，{msg}").format(
            line=exc.lineno, col=exc.colno, msg=exc.msg))
    except UploadValidationError as exc:
        st.error(str(exc))
    except ValueError as exc:
        st.error(_t("构建失败：{err}").format(err=_safe_error_message(exc)))
    except Exception:
        st.error(_t("无法完成构建，请核对文件格式、连接和知识库目标。"))


def render_graph_builder():
    """渲染知识图谱构建页面"""

    render_page_header(_t("知识图谱构建"), _t("知识图谱"))
    show_update()
    st.caption(_t("企业级知识图谱自动构建工具 · 支持多源数据融合 + AI 语义增强"))
    st.markdown(
        '<div class="dt-side-label">'
        f"{icon('folder', size=13)} {_t('DDL 文件')}　{icon('database', size=13)} {_t('活体数据库')}　"
        f"{icon('bot', size=13)} {_t('AI 增强')}　{icon('history', size=13)} UNWIND+MERGE"
        '</div>',
        unsafe_allow_html=True,
    )

    # 从 ApplicationContext 获取 Neo4j 客户端（避免创建独立的 driver 实例）
    app_ctx = st.session_state.get('app_context')
    enabled = getattr(app_ctx, "config", {}).get("neo4j_enabled")
    if enabled is None:
        enabled = NEO4J_ENABLED or bool(getattr(getattr(app_ctx, "neo4j_client", None), "driver", None))
    client = graph_connection(app_ctx, enabled=enabled)
    st.session_state.kg_neo4j_client = client
    st.session_state.kg_connected = client is not None

    # 选项卡
    tab1, tab_sql, tab2, tab3 = st.tabs([
        _t("DDL/JSON 文件构建"), _t("SQL 血缘解析"), _t("活体数据库构建"), _t("图谱状态")
    ])

    # ==================== Tab 1: DDL/JSON 文件构建 ====================
    with tab1:
        _render_file_builder()

    # ==================== Tab 2: SQL 血缘解析（方案 §6） ====================
    with tab_sql:
        st.markdown(icon_header(_t("Hive SQL 血缘解析"), "network", level=4),
                    unsafe_allow_html=True)
        st.info(_t("""
        **说明**（方案 §6，基于 sqlglot AST 解析，非正则）
        - 支持 INSERT INTO / OVERWRITE / CTAS / SELECT、JOIN、CTE、子查询、
          CASE、聚合、CAST、窗口函数、静态/动态分区
        - 支持 CREATE TABLE 元数据 DDL：先建表后 INSERT 的脚本自动对齐目标字段
        - 歧义、SELECT *、UDF 等无法可靠解析的场景只记录问题并标记 PARTIAL，
          **绝不生成猜测血缘**
        - 解析结果为标准血缘 JSON（§4），可下载留档或幂等导入 Neo4j
        """))

        col_t1, col_t2, col_t3 = st.columns(3)
        with col_t1:
            task_id = st.text_input(_t("任务 ID"), value="0")
        with col_t2:
            catalog = st.text_input(_t("Catalog"), value="hive")
        with col_t3:
            environment = st.text_input(_t("环境"), value="prod")

        process_name = st.text_input(_t("任务名称（可选）"), value="")

        sql_input = st.text_area(
            _t("Hive SQL（可多语句）"),
            height=220,
            placeholder=(
                "INSERT OVERWRITE TABLE dwd.dwd_order_detail PARTITION(dt)\n"
                "SELECT order_id, pay_amount, dt FROM ods.ods_order_info\n"
                "WHERE dt = '${BIZ_DATE_LINE}'"),
        )

        meta_file = st.file_uploader(
            _t("元数据 JSON（可选，用于 Schema 展开/消歧）"),
            type=["json"],
            help=_t("标准血缘 JSON 或仅含 tables 的 JSON，提供表结构辅助解析"),
            key="lineage_meta_uploader",
        )

        col_run, col_dl = st.columns(2)
        with col_run:
            do_parse = st.button(_t("解析血缘"), type="primary",
                                 use_container_width=True, key="lineage_parse")
        with col_dl:
            st.download_button(
                _t("下载标准血缘 JSON 模板"),
                data=lineage_template_json(),
                file_name="lineage_template.json",
                mime="application/json",
                use_container_width=True,
                key="lineage_tpl_dl",
            )

        try:
            meta_content = read_uploaded_text(meta_file, UPLOAD_MAX_BYTES) if meta_file is not None else None
            source_key = _lineage_key(sql_input, task_id, catalog, environment, process_name, meta_content)
        except UploadValidationError as exc:
            st.error(str(exc))
            source_key = None
        if source_key is None or st.session_state.get("lineage_source_key") != source_key:
            if st.session_state.pop("lineage_doc", None) is not None and not do_parse:
                st.info(_t("解析输入已变化，请重新解析后再下载或导入。"))
            st.session_state.pop("lineage_source_key", None)
            st.session_state.pop("sql_lineage_target_view", None)

        if do_parse and source_key is not None:
            if not sql_input.strip():
                st.warning(_t("请填写 Hive SQL"))
            else:
                # 清掉上一次解析结果，避免异常时残留过期数据
                st.session_state.pop("lineage_doc", None)
                try:
                    with st.spinner(_t("AST 解析中...")):
                        schema_hint = _schema_hint(meta_content)
                        parser = HiveSqlLineageParser(
                            catalog=catalog or "hive",
                            environment=environment or "prod",
                            schema_hint=schema_hint,
                        )
                        doc = parser.parse(
                            sql_input,
                            task_id=task_id or "0",
                            process_name=process_name or None,
                        )
                    # 记住哪些可选字段来自解析，避免把模型默认值当作覆盖指令。
                    st.session_state["lineage_doc"] = doc
                    st.session_state["lineage_source_key"] = source_key
                except (UploadValidationError, ValueError) as e:
                    st.error(_t("解析失败：{err}").format(err=e))
                except Exception as e:
                    st.error(_t("解析失败：{err}").format(err=_safe_error_message(e)))

        doc_data = st.session_state.get("lineage_doc")
        if doc_data:
            doc = doc_data if isinstance(doc_data, LineageDocument) else LineageDocument.from_dict(doc_data)
            col_s1, col_s2, col_s3, col_s4 = st.columns(4)
            with col_s1:
                st.metric(_t("表节点"), len(doc.tables))
            with col_s2:
                st.metric(_t("表级血缘"), len(doc.table_lineage))
            with col_s3:
                st.metric(_t("字段血缘"), len(doc.column_lineage))
            with col_s4:
                st.metric(_t("依赖"), len(doc.dependency_lineage))

            statuses = [s.parse_status.value for s in doc.sql_versions]
            if statuses:
                st.caption(_t("解析状态：{s}").format(s=", ".join(statuses)))
            if doc.parse_issues:
                with st.expander(_t("解析问题（{n}）").format(n=len(doc.parse_issues)),
                               expanded=True):
                    for issue in doc.parse_issues:
                        st.warning(
                            f"`{issue.issue_code}` ({issue.severity}) "
                            f"{issue.message}"
                            + (f" — {issue.suggestion}" if issue.suggestion else "")
                        )

            validation = LineageValidator().validate(doc)
            for w in validation["warnings"]:
                st.info(w)

            sql_target = _lineage_target_selector("sql_lineage_target", source_key)
            col_dl2, col_load = st.columns(2)
            with col_dl2:
                import json as _json
                st.download_button(
                    _t("下载血缘 JSON"),
                    data=_json.dumps(doc.to_dict(), ensure_ascii=False, indent=2),
                    file_name="lineage_output.json",
                    mime="application/json",
                )
            with col_load:
                load_clicked = st.button(
                    _t("导入 Neo4j"), use_container_width=True, key="lineage_load", disabled=client is None)
            if load_clicked:
                if not st.session_state.kg_connected:
                    st.error(_t("Neo4j 未连接，请先在侧边栏配置连接"))
                elif validation["errors"]:
                    st.error(_t("引用校验未通过，无法导入：{errs}").format(
                        errs="；".join(validation["errors"][:5])))
                elif sql_target is None:
                    st.error(_t("请先选择已有知识库，或填写新知识库名称"))
                elif sql_target.edge_count and not sql_target.replace_existing:
                    st.warning(_t("目标库已有血缘关系，请勾选覆盖确认后再导入"))
                else:
                    try:
                        with st.spinner(_t("幂等导入 Neo4j...")):
                            stats = sql_target.load(doc, st.session_state.kg_neo4j_client)
                        _refresh_app_context(_t("血缘导入完成：{n} 行写入").format(
                            n=stats["written"]), sql_target.database["id"])
                    except Exception as e:
                        st.error(_t("导入失败：{err}").format(err=_safe_error_message(e)))

    # ==================== Tab 3: 活体数据库构建 ====================
    with tab2:
        st.markdown(icon_header(_t("从活体数据库构建知识图谱"), "database", level=4), unsafe_allow_html=True)
        st.info(_t("""
        **说明**
        - 仅列出设置中已保存且连接测试通过的数据库
        - 支持 SQLite、MySQL、Hive、Oracle、OceanBase、openGauss、GoldenDB
        - 仅构建「数据库 → 表 → 字段」三层结构，不自动推断其他关系；请通过 SQL 血缘解析补充血缘
        """))

        config_store = DatabaseConfigStore()
        try:
            tested_configs = config_store.list_tested()
        except Exception as e:
            tested_configs = []
            st.error(_t("读取数据库配置失败：{err}").format(
                err=_safe_error_message(e)))

        if not tested_configs:
            st.warning(_t("暂无测试通过的数据库配置"))
            st.caption(_t("请先在左侧功能导航的「数据库配置管理」中新增配置并完成连接测试。"))
        else:
            try:
                selection = _connection_to_build(config_store, tested_configs)
                if selection:
                    selected_config, target, options = selection
                    with st.spinner(_t("正在读取元数据并构建三层知识图谱...")):
                        stats = build_three_layer_graph(
                            selected_config, st.session_state.kg_neo4j_client,
                            connection_store=config_store, expected_target=target, **options,
                        )
                    _refresh_app_context(_t("「{name}」同步完成，共 {tables} 张表、{columns} 个字段，停用 {retired} 项。").format(
                        name=target.name, retired=stats.get("retired", 0), **stats["extract"]), target.database_id)
            except LiveDbError as e:
                st.session_state.pop("_live_sync", None)
                st.error(_t("构建失败：{err}").format(err=_t(_safe_error_message(e))))
            except Exception:
                st.session_state.pop("_live_sync", None)
                st.error(_t("无法完成构建，请核对文件格式、连接和知识库目标。"))

    with tab3:
        render_graph_status(client)

    # ==================== 帮助信息 ====================
    with st.expander(_t("使用帮助")):
        st.markdown(_t("""
        ### 知识图谱构建模块说明

        #### 数据来源
        1. **DDL 文件**: 上传包含 CREATE TABLE 语句的 SQL 文件
        2. **标准血缘 JSON**: 数仓分层 / 字段血缘 / 任务 SQL 版本（v1.0 模板可下载）
        3. **SQL 血缘解析**: 粘贴 Hive 任务 SQL，AST 解析生成血缘并可幂等导入
        4. **活体数据库**: 使用已保存且测试通过的命名连接，读取数据库、表和字段三层元数据

        #### AI 增强功能
        - **业务标签**: LLM 自动分析表结构，生成 3-5 个业务标签
        - **关系推断**: LLM 根据字段命名推断潜在的表关联关系
        - **JOIN 预编译**: 自动生成标准化的 JOIN SQL 片段

        #### Neo4j 图谱结构（元数据）
        ```
        (Database)-[:HAS_TABLE]->(Table)-[:HAS_COLUMN]->(Column)
        (BusinessConcept)-[:MAPPED_TO]->(Table)
        (Table)-[:CONNECTS]->(Table)
        ```

        #### Neo4j 图谱结构（血缘，方案 §7）
        ```
        (Layer|Domain)-[:CONTAINS]->(Table)-[:CONTAINS]->(Column)
        (Process)-[:READS]->(Table)
        (Process)-[:WRITES]->(Table)
        (Process)-[:HAS_SQL_VERSION]->(SqlVersion)
        (Column)-[:DERIVES_TO]->(Column)   -- 字段血缘（带表达式证据）
        (Table)-[:DERIVES_TO]->(Table)     -- 表级血缘
        (Column)-[:DEPENDS_ON]->(Table)     -- JOIN/FILTER/GROUP 等控制依赖
        ```

        #### 幂等性保证
        使用 `UNWIND + MERGE` 模式，确保重复执行不会创建重复节点；
        血缘导入同样幂等（方案 §1.3），重复导入不产生重复边。
        """))


def show_kg_builder():
    """显示知识图谱构建界面（兼容旧调用）"""
    render_graph_builder()


if __name__ == "__main__":
    render_graph_builder()
