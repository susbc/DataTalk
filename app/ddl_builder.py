"""DDL 离线预览、目标核对和可选的模型增强。"""
import hashlib
import json
from collections import Counter
from dataclasses import asdict
from uuid import uuid4

import streamlit as st

from app.graph_updates import refresh_graph, show_graph_conversations
from app.i18n import _t
from app.graph_model import active_graph_model
from core.graph_builder import GraphBuilderPipeline
from core.graph_builder.ddl_diff import DDLDiff
from core.graph_builder.ddl_review import DDLSuggestions
from core.graph_builder.ddl_targets import plan_ddl
from core.graph_builder.enrichment.scope import (
    CONCEPT_COLUMNS, RELATION_COLUMNS, concept_tables, relation_tables,
)
from core.graph_builder.extractors.offline_extractor import DDLPreview
from core.knowledge.graph_scope import GraphConflict


def _preview_json(preview: DDLPreview) -> str:
    """仅下载结构和诊断，不含 DDL、默认值、注释、临时 ID 和连接信息。"""
    result = preview.result
    document = {
        "format": "ddl_preview",
        "dialect": result.metadata["db_type"],
        "diagnostics": [asdict(row) for row in preview.diagnostics],
        # 与图谱导入格式分开，避免把有错误的部分预览当作可写入的元数据。
        "schema": {
            "databases": [db.name for db in result.databases],
            "tables": [{
                "database": table.database, "name": table.name,
                "has_description": bool((table.description or "").strip()),
                "columns": [{
                    **c.model_dump(include={"name", "data_type", "is_primary_key", "is_nullable", "is_partition"}),
                    "has_description": bool((c.description or "").strip()),
                } for c in table.columns],
            } for table in result.tables],
            "relationships": [r.model_dump(include={
                "from_database", "from_table", "from_column", "to_database", "to_table", "to_column",
            }) for r in result.relationships],
        },
    }
    return json.dumps(document, indent=2, ensure_ascii=False)


def _show_preview(preview: DDLPreview) -> None:
    result = preview.result
    counts = Counter(row.status for row in preview.diagnostics)
    st.caption(_t("解析完成 · {tables} 张表 · {columns} 个字段").format(
        tables=len(result.tables), columns=sum(len(t.columns) for t in result.tables)))
    if any("JOIN" in row.detail for row in preview.diagnostics):
        st.warning(_t("部分外键无法表示为本库的单字段 JOIN。请在语句诊断中核对。"))
    if preview.diagnostics:
        summary = _t("语句诊断 · 成功 {success} · 跳过 {skipped} · 失败 {failed}").format_map(counts)
        labels = {"success": _t("成功"), "skipped": _t("跳过"), "failed": _t("失败")}
        with st.expander(summary, expanded=bool(counts["failed"])):
            st.dataframe([{
                _t("序号"): row.number, _t("起始行"): row.line, _t("语句类型"): row.statement,
                _t("状态"): labels[row.status], _t("目标"): row.target, _t("说明"): _t(row.detail),
            } for row in preview.diagnostics], hide_index=True, use_container_width=True)
    if result.tables:
        with st.expander(_t("查看待写入的表和字段"), expanded=True):
            st.dataframe([{
                _t("数据库"): table.database, _t("表"): table.name,
                _t("字段"): col.name, _t("数据类型"): col.data_type,
                _t("主键"): col.is_primary_key, _t("可空"): col.is_nullable, _t("分区字段"): col.is_partition,
                _t("有表说明"): bool((table.description or "").strip()),
                _t("有字段说明"): bool((col.description or "").strip()),
            } for table in result.tables for col in table.columns], hide_index=True, use_container_width=True)
        st.caption(_t("规则推断的 JOIN 关系 · {count} 条，随结构发布").format(count=len(result.relationships)))
        if result.relationships:
            st.dataframe([{
                _t("依据"): _t("声明外键") if rel.source == "ddl_foreign_key" else _t("命名推断"),
                _t("数据库"): rel.from_database, _t("源表"): rel.from_table, _t("源字段"): rel.from_column,
                _t("连接方式"): rel.join_type, _t("目标表"): rel.to_table, _t("目标字段"): rel.to_column,
            } for rel in result.relationships], hide_index=True, use_container_width=True)
    st.download_button(_t("下载 DDL 解析预览"), data=_preview_json(preview),
                       file_name="ddl_preview.json", mime="application/json")


def _configure_model(pipeline: GraphBuilderPipeline) -> str:
    """只使用当前已生效的配置。返回空字符串表示可选用此模型。"""
    options, error = active_graph_model()
    if not options:
        return _t("请先选择支持的模型，本次仅构建 DDL 结构。")
    pipeline.llm_provider = options["provider"]
    pipeline.llm_model = options["model"]
    if error == "api_key":
        return _t("未配置模型 API Key，本次仅构建 DDL 结构。")
    if error:
        return _t("未配置模型服务地址，本次仅构建 DDL 结构。")
    pipeline.llm_config = {k: options[k] for k in ("api_key", "base_url")}
    return ""


def _show_changes(diff: DDLDiff) -> None:
    """只对已存在的目标展示合并差异。属性值由后端按可公开字段筛选。"""
    if not diff.changed:
        st.caption(_t("DDL 与当前表和字段定义一致。"))
        return
    rows = []
    for col, label, tables, columns in zip(
        st.columns(3), (_t("新增"), _t("变更"), _t("仅图谱中保留")),
        (diff.added_tables, diff.updated_tables, diff.retained_tables),
        (diff.added_columns, diff.updated_columns, diff.retained_columns), strict=True,
    ):
        col.metric(label, _t("{t} 表 · {c} 字段").format(t=len(tables), c=len(columns)))
        rows.extend({_t("差异"): label, _t("表"): table, _t("字段"): ""} for table in tables)
        rows.extend({_t("差异"): label, _t("表"): table, _t("字段"): column} for table, column in columns)
    with st.expander(_t("查看表和字段差异"), expanded=True):
        st.dataframe(rows, hide_index=True, use_container_width=True)
        if diff.changes:
            st.dataframe([{
                _t("表"): item.table, _t("字段"): item.column, _t("属性"): _t(item.field),
                _t("图谱中"): _t(item.before), _t("本次 DDL"): _t(item.after),
            } for item in diff.changes], hide_index=True, use_container_width=True)
            st.caption(_t("定义、说明、中文名和默认值只显示设置状态。"))


def _show_relation_impact(targets, result, selected=()) -> None:
    """同向表对内新增 JOIN 也会触发已有边权重归一化，随勾选实时更新提示。"""
    rows = []
    outside = _t("库外或非结构节点")
    for target in targets:
        if not target.diff or not target.diff.relations:
            continue
        joins = {
            ((r.from_table, r.from_column), (r.to_table, r.to_column))
            for r in result.relationships if r.from_database == r.to_database == target.name
        }
        joins.update(((r.from_table, r.from_column), (r.to_table, r.to_column))
                     for r in selected if r.database == target.name)
        pairs = {(a[0], b[0]) for a, b in joins}
        rows.extend({
            _t("数据库"): target.name, _t("起点"): ".".join(r.start) or outside,
            _t("关系"): r.kind, _t("终点"): ".".join(r.end) or outside,
            _t("合并影响"): _t(r.impact(joins, pairs)),
        } for r in target.diff.relations)
    if rows:
        with st.expander(_t("现有 JOIN、血缘和业务关系 · {count} 条").format(count=len(rows)), expanded=True):
            st.dataframe(rows, hide_index=True, use_container_width=True)
            st.caption(_t("同方向表对的 JOIN 权重会重新归一化。已有血缘不会删除。"))


def _ai_option(pipeline: GraphBuilderPipeline, disabled_reason: str, key: str) -> bool:
    count = len(concept_tables(pipeline.result))
    if pipeline.llm_model:
        st.caption(_t("当前模型 · {provider} / {model}").format(
            provider=pipeline.llm_provider, model=pipeline.llm_model))
    if not count:
        disabled_reason = _t("表名在多个库中重复，本次跳过 AI 增强。")
    if disabled_reason:
        st.caption(disabled_reason)
    else:
        st.caption(_t(
            "点击生成后仅发送唯一表名和字段名。业务标签覆盖 {tables} 张表，每表前 {fields} 个字段。"
            "关系推断覆盖 {related} 张表，每表前 {limit} 个字段及主键标记。"
        ).format(tables=count, fields=CONCEPT_COLUMNS, related=len(relation_tables(pipeline.result, supplemental=True)),
                 limit=RELATION_COLUMNS))
    enabled = st.checkbox(_t("启用 AI 增强"), value=False, disabled=bool(disabled_reason),
                          key=f"ai_ddl_{key}", help=_t("使用 LLM 自动推断表关系和生成业务标签"))
    return enabled and not disabled_reason


def _clear_review() -> None:
    st.session_state.pop("_ddl_request", None)
    st.session_state.pop("_ddl_suggestions", None)


def _request_key(content, db_name, pipeline, targets, client) -> str:
    """服务端绑定解析输入、目标版本、实际连接和生效的模型。控件只收到随机标识。"""
    state = st.session_state
    identity = [
        hashlib.sha256(content.encode()).hexdigest(), db_name, pipeline.dialect, repr(targets),
        [rel.model_dump() for rel in pipeline.result.relationships],
        id(state.get("app_context")), id(client), id(client.driver), state.get("_graph_upload_generation", 0),
        repr(state.get("_graph_seen")), getattr(client, "uri", None), getattr(client, "user", None),
        getattr(client, "database", None), pipeline.llm_provider, pipeline.llm_model,
        pipeline.llm_config.get("base_url"), pipeline.llm_config.get("api_key"),
    ]
    fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    previous = state.get("_ddl_request")
    if not previous or previous[0] != fingerprint:
        if state.get("_ddl_suggestions"):
            st.warning(_t("文件、目标、连接或模型已更改，原建议已失效。请重新生成。"))
        elif previous and state.get(f"review_ddl_{previous[1]}"):
            st.warning(_t("输入或图谱已变化，原确认已失效。请重新核对差异。"))
        _clear_review()
        state["_ddl_request"] = (fingerprint, uuid4().hex)
    return state["_ddl_request"][1]


def _choose_suggestions(suggestions: DDLSuggestions, token: str) -> tuple[set[int], set[int]]:
    concepts, joins = set(), set()
    if suggestions.status == "degraded":
        st.warning(_t("AI 增强未完成，尚未写入。可重试生成，或仅发布结构和规则关系。"))
        return concepts, joins
    if suggestions.status == "skipped":
        st.warning(_t("AI 增强已跳过"))
        return concepts, joins
    st.info(_t("仅发布勾选的 AI 建议。未勾选的建议不会写入，已有内容不会删除。"))
    st.caption(_t("AI 业务概念 · {count} 条").format(count=len(suggestions.concepts)))
    for i, row in enumerate(suggestions.concepts):
        select, detail = st.columns([1, 4])
        if select.checkbox(_t("采纳概念 {n}").format(n=i + 1), key=f"ddl_concept_{token}_{i}"):
            concepts.add(i)
        # 表名和模型输出均为不受信任的文本，不能作为 Markdown 渲染。
        detail.text(f"{row.database}.{row.table} → {row.name} · {', '.join(row.tags)}")
    st.caption(_t("AI 补充的 JOIN 关系 · {count} 条").format(count=len(suggestions.joins)))
    for i, row in enumerate(suggestions.joins):
        select, detail = st.columns([1, 4])
        if select.checkbox(_t("采纳关系 {n}").format(n=i + 1), key=f"ddl_join_{token}_{i}"):
            joins.add(i)
        detail.text(f"LEFT JOIN · {row.database}.{row.from_table}.{row.from_column} = "
                    f"{row.database}.{row.to_table}.{row.to_column}")
    return concepts, joins


def _review_ai(pipeline: GraphBuilderPipeline, key: str, ready: bool, targets) -> bool:
    """生成建议不触发写入。重新生成后所有选择从空开始，发布时不再调用模型。"""
    state = st.session_state
    draft = state.get("_ddl_suggestions")
    if draft and draft[0] != key:
        state.pop("_ddl_suggestions")
        draft = None
    generate = st.button(_t("生成 AI 建议"), key=f"generate_ddl_{key}", disabled=not ready,
                         help=_t("再次生成会清空本次勾选。"))
    if generate and ready:
        state.pop("_ddl_suggestions", None)
        with st.spinner(_t("正在生成建议，尚未写入图谱...")):
            draft = (key, uuid4().hex, pipeline.suggest_ddl())
            state["_ddl_suggestions"] = draft
    if not draft:
        _show_relation_impact(targets, pipeline.result)
        return False
    _, token, suggestions = draft
    concepts, joins = _choose_suggestions(suggestions, token)
    _show_relation_impact(targets, pipeline.result, [suggestions.joins[i] for i in joins])
    st.caption(_t("已勾选 {concepts} 个业务概念、{joins} 条 AI 关系。").format(
        concepts=len(concepts), joins=len(joins)))
    label = _t("发布结构和所选建议") if concepts or joins else _t("仅发布结构和规则关系")
    choices = hashlib.sha256(json.dumps([sorted(concepts), sorted(joins)]).encode()).hexdigest()[:16]
    submit = st.button(label, type="primary", use_container_width=True,
                       key=f"publish_ddl_{token}_{choices}", disabled=not ready)
    if not submit or generate or not ready:
        return False
    pipeline.accept_ddl(suggestions, concepts=concepts, joins=joins)
    return True


def _render_ddl(content: str, client) -> None:
    db_name = st.text_input(_t("数据库名称"), value="default_db")
    db_type = st.selectbox(_t("数据库类型"), ["mysql", "oracle", "hive", "postgresql", "sparksql", "sqlite"])
    pipeline = GraphBuilderPipeline(dialect=db_type, llm_provider="", llm_model="")
    preview = pipeline.preview_ddl(content, db_name)
    _show_preview(preview)
    if preview.errors:
        _clear_review()
        st.error(_t("DDL 存在解析错误，整批禁止写入。请按起始行修正后重新上传。"))
        return
    if not pipeline.result:
        _clear_review()
        st.warning(_t("DDL 文件中未解析到任何表"))
        return
    if not st.session_state.get("kg_connected") or not getattr(client, "driver", None):
        _clear_review()
        st.warning(_t("Neo4j 未连接，只能预览。"))
        return
    try:
        targets = plan_ddl(client, pipeline.result)
    except GraphConflict as exc:
        _clear_review()
        st.error(_t(str(exc)))
        return
    except Exception:
        _clear_review()
        st.error(_t("无法核对 DDL 写入目标，请检查 Neo4j 连接。"))
        return
    if pipeline.result.relationships:
        options = {
            f"{i} · {r.from_database} · {r.from_table}.{r.from_column} = {r.to_table}.{r.to_column}": i
            for i, r in enumerate(pipeline.result.relationships)
        }
        source_id = hashlib.sha256(pipeline.result.model_dump_json().encode()).hexdigest()
        skipped = st.multiselect(_t("本次不发布的规则 JOIN"), list(options), key=f"skip_rule_{source_id}",
                                 help=_t("可排除不符合业务的关联。不会删除图谱中已有的关系。"))
        omitted = {options[k] for k in skipped}
        if omitted:
            pipeline.result.relationships = [
                r for i, r in enumerate(pipeline.result.relationships) if i not in omitted
            ]
            st.caption(_t("已排除 {count} 条规则 JOIN。").format(count=len(omitted)))
    disabled_reason = _configure_model(pipeline)
    key = _request_key(content, db_name, pipeline, targets, client)
    for target in targets:
        action = _t("更新知识库") if target.database_id is not None else _t("新建知识库")
        identifier = f" · ID {target.database_id!r}" if target.database_id is not None else ""
        st.text(f"{action} · {target.name}{identifier}")
        show_graph_conversations(target.name, target.database_id)
        if target.diff:
            _show_changes(target.diff)
    if any(target.diff for target in targets):
        st.caption(_t("本次按名称合并。DDL 中缺失的表和字段会保留在图谱中，不会删除。"))
    ready = True
    if any(target.needs_confirmation for target in targets):
        st.warning(_t("同名知识库缺少来源记录，或 DDL 与当前图谱存在差异。请核对合并范围。"))
        ready = st.checkbox(_t("已核对来源，确认更新上述知识库"), key=f"review_ddl_{key}")
    enable_ai = _ai_option(pipeline, disabled_reason, key)
    try:
        if enable_ai:
            if not _review_ai(pipeline, key, ready, targets):
                return
        else:
            st.session_state.pop("_ddl_suggestions", None)
            _show_relation_impact(targets, pipeline.result)
            if not st.button(_t("开始构建"), type="primary", use_container_width=True,
                             key=f"load_ddl_{key}", disabled=not ready) or not ready:
                return
        with st.spinner(_t("正在构建知识图谱...")):
            pipeline.compile()
            stats = pipeline.load(client, reviewed_ddl=targets, include_graph_stats=False)
    except GraphConflict as exc:
        st.error(_t(str(exc)))
        return
    except Exception:
        st.error(_t("DDL 构建未完成，请核对目标和 Neo4j 连接后重试。"))
        return
    status = {
        "skipped": _t("AI 增强已跳过"),
        "executed": _t("AI 增强已执行"),
        "degraded": _t("AI 增强已降级，仅保留 DDL 结构和规则关系"),
    }[pipeline.enrichment_status]
    message = _t(
        "DDL 写入完成 · {databases} 个知识库 · {tables} 张表 · {columns} 个字段 · "
        "{relationships} 条关系 · {concepts} 个业务概念 · {weight_normalized} 条关系已归一化 · {status}"
    ).format(status=status, **stats)
    _clear_review()
    refresh_graph(message=message, database_id=pipeline.loaded_database_id)
