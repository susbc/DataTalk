"""独立只读执行与结果比对。评分文件仅含 SQL 和诊断信息，不含业务行。"""

import itertools
import json
from collections import Counter
from contextlib import ExitStack

import sqlglot
from sqlglot import ErrorLevel

from core.chain.sql_chain import SQLGenerationChain
from core.sql.generator import SQLGenerator
from core.sql.validator import is_safe_read_query, query_table_parts, validate_query_scope

from . import HERE, dialect, digest
from .fixtures import fixture


def _values(rows):
    return [tuple(round(x, 6) if isinstance(x, float) else x for x in row.values()) for row in rows]


def matching_columns(expected, actual, ordered):
    """返回所有符合的列对应关系，避免同值列或不同数据版本扰乱比较。"""
    if not expected:
        raise ValueError("参考结果为空")
    if len(expected) != len(actual) or len(actual[0]) != len(expected[0]):
        return set()
    width = len(expected[0])
    if width > 6:
        raise ValueError("固定题库列数超限")
    ref, got = _values(expected), _values(actual)
    target = ref if ordered else Counter(ref)
    matches = set()
    for indices in itertools.permutations(range(width)):
        rows = [tuple(r[i] for i in indices) for r in got]
        if (rows if ordered else Counter(rows)) == target:
            matches.add(indices)
    return matches


def _translation(sql, kind):
    if not is_safe_read_query(sql, dialect=kind):
        return None
    if kind == "mysql":
        return sql
    # 只转换方言，不修正表名、列名或筛选条件。拒绝有损改写。
    try:
        return sqlglot.parse_one(sql, read=kind).sql(
            dialect="sqlite", unsupported_level=ErrorLevel.RAISE
        )
    except sqlglot.errors.SqlglotError:
        return None


def _executor(client):
    return SQLGenerator(
        None,
        None,
        SQLGenerationChain(None),
        db_client=client,
        config=dict(
            sql_query_max_rows=500,
            sql_query_timeout_ms=1500,
            sql_scope_enforcement=True,
            few_shot_enabled=False,
            history_auto_save=False,
        ),
    )


def _reference(case, db, tables):
    sql = case["reference"]
    if (
        not is_safe_read_query(sql, "sqlite")
        or not validate_query_scope(
            sql, allowed_tables=tables, allowed_schemas=[], dialect="sqlite"
        )["valid"]
    ):
        raise ValueError(f"参考查询不满足只读或表范围限制 {case['id']}")
    rows = db.execute_query(sql, raise_on_error=True)
    if not 0 < len(rows) <= 500:
        raise ValueError(f"参考行数异常 {case['id']}")
    return rows


def _failure_reason(db, sql):
    # 仅对已通过内存库范围检查的只读语句做静态诊断，不记录原始异常。
    try:
        with db.get_connection() as conn:
            conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + sql, execution_options={"no_parameters": True}
            )
    except Exception as exc:
        detail = str(getattr(exc, "orig", exc)).lower()
        for fragment, label in [
            ("no such column", "unknown_column"),
            ("ambiguous column", "ambiguous_column"),
            ("no such function", "unsupported_function"),
            ("syntax error", "syntax"),
            ("misuse", "invalid_expression"),
        ]:
            if fragment in detail:
                return label
    return "other"


def _check(case, sql, engine, tables):
    db = engine.db_client
    expected = _reference(case, db, tables)
    result = engine.execute_sql(sql, allowed_tables=tables, allowed_schemas=[])
    if result["status"] != "success" or result.get("truncated"):
        reason = "truncated" if result.get("truncated") else _failure_reason(db, sql)
        return dict(stage="execution", reason=reason), set()
    actual = result["data"]
    matches = matching_columns(expected, actual, case["ordered"])
    check = dict(expected_rows=len(expected), actual_rows=len(actual))
    if matches:
        identity = tuple(range(len(expected[0])))
        return dict(check, stage="correct", same_projection_order=identity in matches), matches
    if not actual or len(actual) != len(expected):
        reason = "row_count"
    elif len(actual[0]) != len(expected[0]):
        reason = "column_count"
    elif case["ordered"] and matching_columns(expected, actual, False):
        reason = "ordering"
    else:
        reason = "values"
    return dict(check, stage="mismatch", reason=reason), set()


def evaluate(case, answer, engines):
    kind = dialect(case["id"])
    if not answer.get("sql"):
        return dict(stage="no_sql")
    if answer.get("status") != "success" or answer.get("valid") is not True:
        return dict(stage="validation")
    sql = _translation(answer["sql"], kind)
    if not sql:
        return dict(stage="translation")
    tables = engines[0][1]
    if (
        not is_safe_read_query(sql, "sqlite")
        or not validate_query_scope(
            sql, allowed_tables=tables, allowed_schemas=[], dialect="sqlite"
        )["valid"]
    ):
        return dict(stage="scope")
    first, left = _check(case, sql, *engines[0])
    second, right = _check(case, sql, *engines[1])
    # 只能用同一套列映射通过两份数据。
    if left & right:
        stage = "correct"
    elif first["stage"] == "correct":
        stage = "counterexample"
    else:
        stage = first["stage"]
    return dict(stage=stage, checks=[first, second])


def load_answers(directory, cases):
    metadata = json.loads((directory / "run.json").read_text())
    if metadata["manifest"] != digest(HERE / "manifest.json"):
        raise ValueError("模型输出与验收集版本不符")
    answers = [json.loads(line) for line in (directory / "answers.jsonl").read_text().splitlines()]
    if [a["id"] for a in answers] != [c["id"] for c in cases]:
        raise ValueError("题号缺失、重复或顺序不同")
    if any(a["calls"] not in (0, 1) or (a["calls"] == 0 and a["sql"]) for a in answers):
        raise ValueError("生成请求次数异常")
    return answers


def score(cases, answers):
    results = []
    with ExitStack() as stack:
        engines = {}
        for kind in {dialect(c["id"]) for c in cases}:
            engines[kind] = []
            for variant in (0, 1):
                db, names = stack.enter_context(fixture(kind, variant))
                engines[kind].append((_executor(db), names))
        for case, answer in zip(cases, answers, strict=True):
            key = case["id"]
            if answer["id"] != key:
                raise ValueError("题号不匹配")
            kind = dialect(key)
            tables = sorted({parts[-1] for parts in query_table_parts(case["reference"], kind)})
            result = evaluate(case, answer, engines[kind])
            results.append(dict(id=key, tables=tables, **result))
    return results
