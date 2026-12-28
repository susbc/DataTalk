"""选库后按需运行的本地题集评估。会话仅保留去除题目和 SQL 的结果。"""
from __future__ import annotations

import hashlib
import json

import streamlit as st

from app.i18n import _t
from config import UPLOAD_MAX_BYTES
from core.knowledge import question_eval as evaluation
from core.sql.plan_constraints import GRAIN_ADVICE
from core.utils.upload_limits import UploadValidationError, read_uploaded_text

_CACHE = "_kb_question_evaluation"


def _key(*values):
    return hashlib.sha256(json.dumps(values, default=str, sort_keys=True).encode()).hexdigest()


def _error(exc):
    messages = {
        "catalog": _t("本库没有可唯一识别的在用表。"),
        "format": _t("请检查题集的 UTF-8 编码、文件大小、列名和 CSV 格式。"),
        "count": _t("题集应包含 1 至 100 道题。"),
        "length": _t("问题应为 1 至 200 字，SQL 最多 4000 字。"),
        "table": _t("请指定 1 至 5 张本库在用且无重名的表，不可重复。"),
        "join": _t("请填写 SQL 和有效的关联字段。两端须属于不同目标表，最多 10 对且不可重复。"),
        "stale": _t("检索结果与本库结构不一致，请重新读取图谱索引后再评估。"),
    }
    message = messages[exc.code]
    if exc.number:
        message = _t("第 {n} 题 · {message}").format(n=exc.number, message=message)
    st.warning(message)


def _results(report, cases):
    retrieval = {
        "no_results": _t("本库无命中"), "no_target": _t("前五未命中目标表"),
        "partial": _t("前五仅覆盖部分目标表"), "complete": _t("全部覆盖"),
        "lower_rank": _t("前五全部覆盖，首位未命中"),
    }
    labels = {
        "absent": "—", "match": _t("用表和关联匹配"), "tables_match": _t("用表匹配，未指定关联"),
        "invalid": _t("无法解析为单条查询"), "unsupported": _t("查询结构超出检查范围"),
        "tables": _t("用表与期望不一致"), "columns": _t("字段不存在或有歧义"),
        "scope": _t("表或模式超出可核对范围"), "joins": _t("等值关联与期望不一致"),
    }
    metrics = {"top1": "Top 1", "top5": "Top 5", "complete": _t("前五全部覆盖"), "sql_match": _t("SQL 结构匹配")}
    for col, (key, name) in zip(st.columns(4), metrics.items()):
        total = report["sql_count"] if key == "sql_match" else report["count"]
        count = report[key]
        col.metric(name, f"{count/total:.1%}" if total else "—")
        col.caption(f"{count} / {total}")
    st.caption(_t("Top 1、Top 5 统计至少命中一张目标表的题目比例。全部覆盖要求前五包含该题全部目标表。"))
    st.caption(_t("SQL 只统计提供了查询的题目，核对用表、可验证字段和指定的等值关联。结构匹配不代表语义或结果正确。"))
    multi = [r for r in report["results"] if len(r["expected"]) > 1]
    if multi:
        st.caption(_t("多表问题中，前五结果找齐所有目标表的有 {hits}/{total} 题。").format(
            hits=sum(r["complete"] for r in multi), total=len(multi)))
    has_joins = any(r["expected_joins"] for r in report["results"])
    warned = report.get("grain_warning_count", 0)
    if warned:
        st.warning(_t("有 {n} 道题的 SQL 结构匹配，但统计口径可能有误。请查看下表提示。").format(n=warned))
    st.dataframe([{
        _t("题号"): row.get("case_id", row["number"]), _t("测试问题"): case.question,
        _t("目标表"): "、".join(row["expected"]),
        _t("前五检索结果"): "、".join(row["retrieved"]) or "—",
        _t("未命中表"): "、".join(row["missing"]) or "—",
        _t("检索情况"): retrieval[row["retrieval_status"]],
        **({_t("期望关联"): "、".join(row["expected_joins"]) or "—"} if has_joins else {}),
        _t("SQL 静态检查"): labels[row["sql_status"]],
        **({_t("统计口径提示"): " ".join(_t(GRAIN_ADVICE[k]) for k in row["grain_warnings"]) or "—"}
           if warned else {}),
    } for case, row in zip(cases, report["results"], strict=True)], hide_index=True, use_container_width=True)
    st.download_button(_t("下载评估报告 JSON"), json.dumps(report, ensure_ascii=False).encode(),
                       "question_evaluation.json", mime="application/json", key="kb_eval_report")
    st.caption(_t("下载报告以题号对应原文件，不含题目原文、SQL 或索引说明。"))


def _index_id(retriever):
    index = getattr(retriever, "retriever", retriever)
    return id(index), id(getattr(index, "_snapshot", None))


def _version(data, catalog):
    # 血缘边的顺序不影响词法召回。只绑定当前库和参与核验的表、字段。
    def values(obj):
        return [obj.get(k) for k in ("uid", "name", "schema", "description", "comment", "type", "data_type")]

    return _key({k: v for k, v in data.items() if k != "tables"}, {
        k: (values(t), {name: values(c) for name, c in catalog.fields[k].items()})
        for k, t in catalog.tables.items()
    })


def render_evaluation(client, data) -> None:
    state = st.session_state
    previous = state.pop(_CACHE, None)
    ctx = state.get("app_context")
    retriever = getattr(ctx, "knowledge_retriever", None)
    if (getattr(ctx, "neo4j_client", None) is not client
            or not callable(getattr(retriever, "search_local_schema", None))):
        return
    db = data["database_id"]
    if not st.checkbox(_t("评估本库问答效果"), key=f"kb_eval_{db!r}"):
        return
    if state.get("_graph_index_pending"):
        st.warning(_t("索引尚未就绪，请先重试刷新索引。"))
        return
    st.caption(_t("仅在点击评估时运行本地检索和静态分析，不调用模型或执行 SQL。请勿上传敏感信息。"))
    st.caption(_t("CSV 必填 question、expected_tables，多表用 | 分隔。最多 100 题、每题 5 张表，文件不超过 512 KiB。"))
    st.caption(_t("可选 generated_sql 和 expected_joins。关联示例 orders.user_id=users.id，多对用 | 分隔。仅核对显式 JOIN 的直接等值条件。"))
    scope = _key(id(client), id(getattr(client, "driver", None)), getattr(client, "uri", None),
                 getattr(client, "user", None), getattr(client, "database", None), db, data.get("uid"))
    try:
        catalog = evaluation.Catalog(data)
        groups = evaluation.bundled_sets(catalog)
        group = None
        if groups:
            labels = {"accounts": _t("账户与用户"), "flows": _t("交易流水"), "warehouse": _t("订单与数仓")}
            options = {_t("上传自定义题集"): None}
            options.update({labels[name]: name for name in groups})
            group = options[st.radio(_t("题集来源"), list(options), horizontal=True, key=f"eval_source_{scope}")]
        if group:
            content = groups[group]
            st.caption(_t("内置题集来自项目业务验收集，每组 40 题。只检查检索覆盖。可下载后填写生成的 SQL 再上传。"))
            st.download_button(_t("下载本组题目 CSV"), content.encode("utf-8-sig"), f"{group}.csv",
                               mime="text/csv", key=f"eval_group_{scope}_{group}")
        else:
            st.download_button(_t("下载评估题集 CSV 模板"), evaluation.template(catalog), "questions.csv",
                               mime="text/csv", key=f"eval_template_{scope}")
            upload = st.file_uploader(_t("上传评估题集 CSV"), type=["csv"], key=f"eval_questions_{scope}")
            if upload is None:
                return
            content = read_uploaded_text(upload, min(evaluation.MAX_BYTES, UPLOAD_MAX_BYTES))
        cases = evaluation.read_cases(content, catalog)
        index = _index_id(retriever)
        binding = _key(scope, id(retriever), index, state.get("_graph_seen"),
                       state.get("_graph_upload_generation"), _version(data, catalog), group, content)
        report = previous[1] if previous and previous[0] == binding else None
        if st.button(_t("开始评估（{n} 题）").format(n=len(cases)), key=f"evaluate_{binding}"):
            report = evaluation.evaluate(retriever, catalog, cases)
            if group:
                report["question_set"] = group
                prefix = {"accounts": "A", "flows": "T", "warehouse": "D"}[group]
                for row in report["results"]:
                    row["case_id"] = f"{prefix}{row['number']:02}"
            if (index != _index_id(retriever) or ctx.knowledge_retriever is not retriever
                    or ctx.neo4j_client is not client or state.get("_graph_index_pending")):
                raise evaluation.EvaluationError("stale")
    except UploadValidationError:
        _error(evaluation.EvaluationError("format"))
        return
    except evaluation.EvaluationError as exc:
        _error(exc)
        return
    except Exception:
        st.warning(_t("暂时无法完成评估，请核对文件和本库索引后重试。"))
        return
    if report is not None:
        state[_CACHE] = binding, report
        _results(report, cases)
