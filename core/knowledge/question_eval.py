"""单库检索回归测试。只调用本地索引，SQL 只做静态结构比对。"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path

from sqlglot import exp, parse, tokenize
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from core.chain.query_plan import QueryPlan
from core.database_id import same_database_id
from core.knowledge.details import display_text, valid_database_id
from core.knowledge.visibility import owned
from core.sql.column_binding import validate_column_bindings
from core.sql.plan_constraints import grain_evidence
from core.sql.validator import _parse_dialect

MAX_BYTES = 512 * 1024
MAX_CASES = 100
_HEADER = ("question", "expected_tables", "expected_joins", "generated_sql")


class EvaluationError(ValueError):
    """仅返回固定分类与题号，不传递上传内容、库名或解析器异常。"""

    def __init__(self, code, number=0):
        super().__init__(code)
        self.code, self.number = code, number


@dataclass(frozen=True)
class Case:
    question: str
    tables: tuple[str, ...]
    joins: frozenset
    sql: str


def _visible(rows, db, parent=None):
    """按不区分大小写的名称建索引，同名歧义不猜测。"""
    by_name = {}
    for row in rows:
        name = row.get("name")
        if (not isinstance(name, str) or not name.strip() or not owned(row, db)
                or (parent and row.get("table_name") not in (None, parent))):
            continue
        key = name.casefold()
        by_name[key] = row if key not in by_name else None
    return {k: v for k, v in by_name.items() if v}


class Catalog:
    def __init__(self, data):
        self.db = data["database_id"]
        if not valid_database_id(self.db):
            raise EvaluationError("catalog")
        self.dialect = _parse_dialect(display_text(data, "db_type") or "mysql")
        self.tables = _visible(data["tables"], self.db)
        self.fields = {k: _visible(t["columns"], self.db, t["name"]) for k, t in self.tables.items()}
        if not self.tables:
            raise EvaluationError("catalog")

    def verify(self, hit):
        """按当前详情核对命中证据，过期结果不能被当成正常未命中或顶替其他排名。"""
        table = hit.get("table_name")
        reason = hit.get("reason")
        if (not same_database_id(self.db, hit.get("database_id")) or not isinstance(table, str)
                or reason not in ("table_name", "table_description", "column_name", "column_description")):
            raise EvaluationError("stale")
        key = table.casefold()
        obj = self.tables.get(key)
        if not obj or obj["name"] != table:
            raise EvaluationError("stale")
        if reason.startswith("column_"):
            column = hit.get("column_name")
            obj = self.fields[key].get(column.casefold()) if isinstance(column, str) else None
            if not obj or obj["name"] != column:
                raise EvaluationError("stale")
        value = obj["name"] if reason.endswith("_name") else display_text(obj, "description", "comment")
        if not value or value.strip() != display_text(hit, "matched_text"):
            raise EvaluationError("stale")
        return table


def template(catalog: Catalog) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(_HEADER)
    # 示例只使用可直接填入 CSV 的在用标识符，避免电子表格将名称识别为公式。
    sample = next((t["name"] for t in catalog.tables.values()
                   if t["name"].isidentifier() and len(t["name"]) <= 200), None)
    if sample:
        writer.writerow((sample, sample, "", ""))
    return stream.getvalue().encode("utf-8-sig")


def bundled_sets(catalog: Catalog) -> dict[str, str]:
    """仅提供当前库能完整覆盖的题组。应用资源只含问句和期望表。"""
    names = {"mysql": ("accounts", "flows"), "hive": ("warehouse",)}.get(catalog.dialect, ())
    root = Path(__file__).resolve().parents[2] / "assets" / "knowledge_questions"
    ready = {}
    for name in names:
        try:
            content = (root / f"{name}.csv").read_text(encoding="utf-8-sig")
            cases = read_cases(content, catalog)
        except (OSError, UnicodeError, EvaluationError):
            continue
        if len(cases) == 40 and all(not c.sql and not c.joins for c in cases):
            ready[name] = content
    return ready


def _expected_join(value, targets, catalog, number):
    parts = value.casefold().split("=")
    ends = [tuple(s.strip() for s in part.split(".")) for part in parts]
    if (len(ends) != 2 or any(len(e) != 2 or e[0] not in targets or e[1] not in catalog.fields[e[0]]
                             for e in ends) or ends[0][0] == ends[1][0]):
        raise EvaluationError("join", number)
    return tuple(sorted(ends))


def read_cases(content: str, catalog: Catalog) -> list[Case]:
    if len(content.encode("utf-8")) > MAX_BYTES or "\x00" in content:
        raise EvaluationError("format")
    cases = []
    try:
        reader = csv.reader(io.StringIO(content.removeprefix("\ufeff"), newline=""), strict=True)
        header = next(reader, [])
        if len(header) != len(set(header)) or not set(_HEADER[:2]) <= set(header) <= set(_HEADER):
            raise EvaluationError("format")
        for row in reader:
            if not row:
                continue
            number = len(cases) + 1
            if number > MAX_CASES:
                raise EvaluationError("count")
            if len(row) != len(header):
                raise EvaluationError("format", number)
            values = dict(zip(header, (s.strip() for s in row)))
            question, sql = values["question"], values.get("generated_sql", "")
            if not 1 <= len(question) <= 200 or len(sql) > 4000:
                raise EvaluationError("length", number)
            targets = [t.strip().casefold() for t in values["expected_tables"].split("|")]
            if (not 1 <= len(targets) <= 5 or len(set(targets)) != len(targets)
                    or any(t not in catalog.tables for t in targets)):
                raise EvaluationError("table", number)
            raw = values.get("expected_joins")
            joins = raw.split("|") if raw else []
            if len(joins) > 10 or (joins and not sql):
                raise EvaluationError("join", number)
            keys = frozenset(_expected_join(j, targets, catalog, number) for j in joins)
            if len(keys) != len(joins):
                raise EvaluationError("join", number)
            cases.append(Case(question, tuple(catalog.tables[t]["name"] for t in targets), keys, sql))
    except csv.Error:
        raise EvaluationError("format") from None
    if not cases:
        raise EvaluationError("count")
    return cases


def _join_keys(select, aliases):
    """只承认 JOIN 的必需等式。WHERE、OR 分支及与右表无关的等式都不能代替关联。"""
    origin = select.args.get("from_")
    left = {origin.this.alias_or_name.casefold()} if origin else set()
    for join in select.args.get("joins") or []:
        right = join.this.alias_or_name.casefold()
        if right not in aliases:
            continue
        only_left = aliases.get(next(iter(left))) if len(left) == 1 else None
        if only_left:
            for key in join.args.get("using") or []:
                field = key.name.casefold()
                yield tuple(sorted(((only_left, field), (aliases[right], field))))
        pending = [join.args["on"]] if join.args.get("on") is not None else []
        while pending:
            term = pending.pop().unnest()
            if isinstance(term, exp.And):
                pending.extend((term.this, term.expression))
            elif isinstance(term, exp.EQ):
                a, b = term.this.unnest(), term.expression.unnest()
                if not (isinstance(a, exp.Column) and isinstance(b, exp.Column)):
                    continue
                if a.table.casefold() == right:
                    a, b = b, a
                src = a.table.casefold()
                if src in left and src in aliases and b.table.casefold() == right:
                    yield tuple(sorted(((aliases[src], a.name.casefold()), (aliases[right], b.name.casefold()))))
        left.add(right)


def _inspect_query(case: Case, catalog: Catalog) -> str | exp.Select:
    """不输出 SQL 或解析错误中的标识符。未提供关联条件时只核对表和可验证的字段。"""
    if not case.sql:
        return "absent"
    try:
        tokens = tokenize(case.sql, read=catalog.dialect)
        if (not tokens or tokens[0].token_type not in (TokenType.SELECT, TokenType.WITH)
                or any(t.token_type == TokenType.SEMICOLON for t in tokens[:-1])):
            return "invalid"
        statements = [s for s in parse(case.sql, read=catalog.dialect) if s is not None]
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return "invalid"
        tree = statements[0]
        if tree.find(exp.DML, exp.DDL, exp.Into, exp.Lock, exp.Command):
            return "invalid"
        if any(c.db or c.catalog for c in tree.find_all(exp.Column)):
            return "scope"
        tables, joins, used = set(), set(), set()
        scopes = traverse_scope(tree)
        for scope in scopes:
            if not isinstance(scope.expression, exp.Select) or scope.outer_columns or scope.pivots:
                return "unsupported"
            aliases = {}
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, Scope):
                    if case.joins and scope.expression.args.get("joins"):
                        return "unsupported"
                    used.add(id(source))
                    continue
                if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
                    return "unsupported"
                key = source.name.casefold()
                table = catalog.tables.get(key)
                if (not table or source.catalog
                        or (source.db and source.db.casefold() != display_text(table, "schema").casefold())):
                    return "scope"
                if alias.casefold() in aliases:
                    return "unsupported"
                aliases[alias.casefold()] = key
                tables.add(key)
            joins.update(_join_keys(scope.expression, aliases))
        if any(s.is_cte and id(s) not in used for s in scopes):
            return "unsupported"
        if tables != {name.casefold() for name in case.tables}:
            return "tables"
        if any(not catalog.fields[t] for t in tables) and any(not c.is_star for c in tree.find_all(exp.Column)):
            return "unsupported"
        fields = [{"table_name": t, "column_name": c} for t in tables for c in catalog.fields[t]]
        if validate_column_bindings(case.sql, {"columns": fields}, catalog.dialect):
            return "columns"
        if case.joins and joins != case.joins:
            return "joins"
        return tree
    except Exception:
        return "invalid"


def _assessment(case: Case, catalog: Catalog) -> tuple[str, list[str]]:
    """统计口径提示与结构匹配分别计算。只在本库字段核验通过后检查，不执行上传内容。"""
    query = _inspect_query(case, catalog)
    if isinstance(query, str):
        return query, []
    try:
        plan = QueryPlan.from_question(case.question)
        issues = [key for key, valid in grain_evidence(plan, query) if not valid]
    except (ValueError, TypeError, RecursionError, AttributeError):
        issues = []
    return ("match" if case.joins else "tables_match"), issues


def sql_status(case: Case, catalog: Catalog) -> str:
    return _assessment(case, catalog)[0]


def evaluate(retriever, catalog: Catalog, cases: list[Case]) -> dict:
    if not 1 <= len(cases) <= MAX_CASES:
        raise EvaluationError("count")
    results = []
    for i, case in enumerate(cases, 1):
        hits = retriever.search_local_schema(case.question, database_id=catalog.db, top_k=5)
        ranked = [catalog.verify(hit) for hit in hits[:5]]
        if len(set(ranked)) != len(ranked):
            raise EvaluationError("stale")
        missing = [t for t in case.tables if t not in ranked]
        first = next((rank for rank, t in enumerate(ranked, 1) if t in case.tables), None)
        if not ranked:
            status = "no_results"
        elif first is None:
            status = "no_target"
        elif missing:
            status = "partial"
        else:
            status = "complete" if first == 1 else "lower_rank"
        status_sql, issues = _assessment(case, catalog)
        results.append(dict(
            number=i, expected=case.tables, retrieved=ranked, missing=missing,
            expected_joins=[f"{a}.{x}={b}.{y}" for (a, x), (b, y) in sorted(case.joins)],
            first_hit_rank=first, retrieval_status=status, top1=first == 1, top5=first is not None,
            complete=not missing, sql_status=status_sql, grain_warnings=issues,
        ))
    report = dict(
        format="datatalk_question_eval", semantic_checked=False, count=len(results),
        top1=sum(r["top1"] for r in results), top5=sum(r["top5"] for r in results),
        complete=sum(r["complete"] for r in results),
        sql_count=sum(r["sql_status"] != "absent" for r in results),
        sql_match=sum(r["sql_status"] in ("match", "tables_match") for r in results),
        grain_warning_count=sum(bool(r["grain_warnings"]) for r in results),
        results=results,
    )
    report["rates"] = {k: report[k] / len(results) for k in ("top1", "top5", "complete")}
    report["rates"]["sql_match"] = report["sql_match"] / report["sql_count"] if report["sql_count"] else None
    return report
