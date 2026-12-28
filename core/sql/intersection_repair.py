"""互斥明细条件不能对同一个唯一明细取交集，仅在明确要求时按主体取交集。"""

from __future__ import annotations

import re

from sqlglot import ErrorLevel, exp, parse, parse_one
from sqlglot.errors import SqlglotError

from .aggregate_repair import _unique_key
from .business_conditions import _conjuncts
from .join_repair import _catalog, _SCOPE
from .series_repair import _label, _plain


def repair_intersection(sql, dialect, schema, question):
    if (
        dialect != "mysql"
        or not question
        or not re.search(r"\bintersect\b", sql or "", re.I)
        or not re.search(r"逐(?:笔|条|行)(?:列出|返回|展示)", question)
        or re.search(
            r"未曾|没有过|从未|排除|不含|不要|不曾|不要求|无需|不是|不逐|从没"
            r"|(?:没|未|不|无|非)[^，。；？?！!]{0,5}正",
            question,
        )
    ):
        return None
    try:
        stmts = parse(sql, read=dialect)
        if len(stmts) != 1 or not isinstance(stmts[0], exp.Intersect):
            return None
        tree = stmts[0]
        a, b = tree.this, tree.expression
        if (
            not tree.args.get("distinct")
            or any(v for k, v in tree.args.items() if k not in {"this", "expression", "distinct"})
            or any(n.comments or isinstance(n, exp.Identifier) and n.quoted for n in tree.walk())
            or not all(
                isinstance(q, exp.Select)
                and _plain(q, {"joins", "where"})
                and q.args.get("from_")
                and len(q.args.get("joins") or []) == 1
                and q.args.get("where")
                for q in (a, b)
            )
        ):
            return None
        if any(a.args.get(k) != b.args.get(k) for k in ("from_", "joins", "expressions")):
            return None
        join = a.args["joins"][0]
        tables = a.args["from_"].this, join.this
        edge = join.args.get("on")
        if (
            join.side
            or join.method
            or join.kind not in ("", "INNER")
            or not isinstance(edge, exp.EQ)
            or not all(isinstance(c, exp.Column) for c in (edge.this, edge.expression))
            or edge.this.name != edge.expression.name
            or not all(
                isinstance(t, exp.Table)
                and isinstance(t.this, exp.Identifier)
                and not t.db
                and not t.catalog
                and not t.alias_column_names
                for t in tables
            )
            or tables[0].name.lower() == tables[1].name.lower()
        ):
            return None
        _, catalog = _catalog(schema)
        fields = {t.alias_or_name: catalog.get(t.name.lower()) for t in tables}
        if (
            len(fields) != 2
            or not all(fields.values())
            or fields.keys() != {edge.this.table, edge.expression.table}
            or any(_SCOPE.search(k) for cols in fields.values() for k in cols)
            or any(
                c.db or c.catalog or c.name not in fields.get(c.table, {})
                for c in tree.find_all(exp.Column)
            )
            or not all(isinstance(c, exp.Column) for c in a.selects)
        ):
            return None
        detail, owner = fields
        key = edge.this.name
        label = _label(fields[owner][key])
        if (
            not _unique_key(fields[owner], key)
            or label != _label(fields[detail][key])
            or not label
            or not fields[owner][key].get("column_type")
            or fields[owner][key].get("column_type") != fields[detail][key].get("column_type")
        ):
            return None
        entity = (
            "账户" if label.endswith(("账号", "账户号")) else re.sub(r"(?:编号|ID|号)$", "", label)
        )
        if not entity or not any(
            c.table == detail
            and c.name != key
            and _unique_key(fields[detail], c.name)
            and (title := _label(fields[detail][c.name]))
            and title in question
            for c in a.selects
        ):
            return None
        x, y = [list(_conjuncts(q.args["where"].this)) for q in (a, b)]
        if (
            not all(
                isinstance(t, (exp.EQ, exp.GT))
                and isinstance(t.this, exp.Column)
                and isinstance(t.expression, exp.Literal)
                for t in x + y
            )
            or len(set(x) - set(y)) != 1
            or len(set(y) - set(x)) != 1
        ):
            return None
        p, m = next(iter(set(x) - set(y))), next(iter(set(y) - set(x)))
        if isinstance(m, exp.GT):
            p, m, a, b = m, p, b, a
        if (
            not isinstance(p, exp.GT)
            or not isinstance(m, exp.EQ)
            or p.this != m.this
            or p.this.table != detail
            or sum(t.this == p.this for t in x + y) != 2
            or p.expression != exp.Literal.number(0)
            or m.expression != p.expression
        ):
            return None
        field = fields[detail][p.this.name]
        amount = _label(field).removesuffix("金额")
        if (
            not amount
            or not re.search(r"(?:金额|费用|费|款|本金)$", _label(field))
            or not re.match(
                r"^(?:decimal|numeric|(?:big)?int)\b", field.get("column_type") or "", re.I
            )
            or not re.search(
                r"(?:有过?|收过|发生过)正" + re.escape(amount) + r"的" + re.escape(entity) + r"中",
                question,
            )
            or not re.search(
                r"逐(?:笔|条|行)(?:列出|返回|展示)(?:零"
                + re.escape(amount)
                + (r"|未收费|没有收费" if amount.endswith("费") else "")
                + r")",
                question,
            )
        ):
            return None
        subject = exp.column(key, table=detail)
        a.set("expressions", [subject.copy()])
        b.where(subject.isin(query=a), copy=False)
        result = b.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
        if parse_one(result, read=dialect) == b:
            return result, [f"按 {key} 筛选有正{amount}的{entity}，逐笔列出{amount}为零的明细。"]
    except (SqlglotError, ValueError, TypeError, AttributeError):
        pass
    return None
