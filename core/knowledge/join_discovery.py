"""仅用当前知识库的结构发现待审核的等值 JOIN。没有查询、模型调用或写入。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import re

from core.database_id import same_database_id

from .details import display_text, join_column_type, valid_database_id
from .graph_scope import GraphConflict
from .visibility import owned


@dataclass(frozen=True)
class Candidate:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    score: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Report:
    candidates: tuple[Candidate, ...]
    truncated: bool
    total: int


def internal_table_names(data: dict) -> frozenset[str]:
    """仅命名连接沿用 SQL 禁查表集合。离线目录允许同名业务表。"""
    db = data.get("database_id")
    if not isinstance(db, str) or not db.startswith("livedb:"):
        return frozenset()
    from core.sql.validator import internal_tables

    return internal_tables(display_text(data, "db_type", "db_language").lower())


_TYPE = re.compile(
    r'([A-Z][A-Z0-9_]*(?:\s+VARYING)?)'
    r'(?:\s*\(\s*(\d+|MAX)\s*(?:,\s*(\d+)\s*)?\))?'
    r'(?:\s+(UNSIGNED|SIGNED))?(?:\s+CHARACTER\s+SET\s+([A-Z0-9_]+))?'
    r'''(?:\s+COLLATE\s+(?P<quote>["'`]?)([A-Z0-9_]+)(?P=quote))?''',
)
_INTEGERS = {
    "TINYINT", "SMALLINT", "MEDIUMINT", "INTEGER", "INT", "BIGINT", "LONG", "SHORT",
    "INT2", "INT4", "INT8", "INT16", "INT32", "INT64", "UINT8", "UINT16", "UINT32", "UINT64",
    "SMALLSERIAL", "SERIAL", "BIGSERIAL", "UBIGINT", "UINT", "UINTEGER", "USMALLINT", "UTINYINT",
}
_TEXT = {
    "CHAR", "NCHAR", "VARCHAR", "VARCHAR2", "NVARCHAR", "NVARCHAR2", "STRING", "TEXT",
    "CHARACTER", "CHARACTER VARYING", "CHAR VARYING", "BPCHAR", "FIXEDSTRING",
}


def _type(value: str):
    if not isinstance(value, str) or len(value) > 160:
        return None
    match = _TYPE.fullmatch(value.strip().upper())
    if not match:
        return None
    name, length, scale, sign, charset, _, collation = match.groups()
    if name in _TEXT and scale is None and not sign:
        return "text", charset, collation
    if collation or charset or length == "MAX":
        return None
    if name in _INTEGERS and scale is None and not (name == "TINYINT" and length == "1"):
        return "integer", None, None
    if name in ("DECIMAL", "NUMERIC", "NUMBER") and length and scale in (None, "0"):
        return "integer", None, None
    if name in ("UUID", "UNIQUEIDENTIFIER") and not length and not sign:
        return "uuid", None, None
    return None


def compatible_types(left: str, right: str) -> bool:
    """只推荐可直接等值比较的键，不猜测隐式类型转换或冲突的排序规则。"""
    a, b = _type(left), _type(right)
    return bool(a and b and a[0] == b[0] and all(
        not x or not y or x == y for x, y in zip(a[1:], b[1:])
    ))


_PREFIXES = {"t", "tbl", "dim", "ref", "ods", "dwd", "dws", "fact"}
_SUFFIXES = {"info", "master", "schema", "base", "lookup", "df", "di"}
_TEMPORAL = {"zip", "snapshot", "snapshots", "scd", "scd2", "historical", "hist"}
_GENERIC = {
    "tenant", "partition", "part", "date", "day", "month", "year", "time", "dt", "ds",
    "status", "state", "type", "flag", "version", "batch", "row", "record", "source",
    "created", "updated", "deleted", "parent", "pk", "fk", "id", "uuid", "name",
}
_KEY_SUFFIXES = {"id", "key", "code", "no", "number", "uuid", "num", "sk", "sn"}
# 没有主键证明时，地区、币种等分类字段即使同名也容易导致多对多。
_CATEGORIES = _GENERIC | {
    "currency", "country", "province", "city", "county", "district", "region", "area", "zone",
    "postal", "zip", "language", "locale", "channel", "gender", "sex", "category", "group", "role",
}
_BUSINESS_NUMBERS = {
    "account", "order", "invoice", "contract", "customer", "transaction", "payment",
    "booking", "shipment", "policy", "tracking", "employee", "merchant",
}


def _normalized(name: str) -> str:
    value = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name)
    return value.strip("_").casefold()


def _singular(name: str) -> str:
    if name.endswith("ies") and len(name) > 4:
        return name[:-3] + "y"
    if name.endswith(("sses", "xes", "ches", "shes")):
        return name[:-2]
    if name.endswith("s") and not name.endswith(("ss", "is", "us")):
        return name[:-1]
    return name


def _aliases(name: str, has_primary: bool) -> frozenset[str]:
    words = name.split("_")
    if len(words) > 1 and words[0] in _PREFIXES:
        words = words[1:]
    while len(words) > 1 and words[-1] in _SUFFIXES:
        words.pop()
    aliases = {name, "_".join(words)}
    # 限定带前缀的实体名称，如 crm_customers。只用于指向已验证的单主键。
    if has_primary and len(words) > 1:
        aliases.add(words[-1])
    return frozenset(_singular(alias) for alias in aliases)


def _business_key(name: str) -> tuple[str, str] | None:
    stem, _, suffix = name.rpartition("_")
    if not stem or stem in _GENERIC or suffix not in _KEY_SUFFIXES:
        return None
    return _singular(stem), suffix


@dataclass(frozen=True)
class _Key:
    table: str
    column: str
    kind: str
    primary: bool
    name: str


@dataclass
class _Table:
    name: str
    aliases: frozenset[str]
    fields: dict[str, _Key]
    primary_count: int


def _active(obj: dict, db) -> bool:
    return (owned(obj, db) and not obj.get("detached") and not obj.get("hidden_columns")
            and not obj.get("snapshot_managed"))


def _identifier(obj: dict) -> str:
    value = obj.get("name")
    return value if isinstance(value, str) and value.isidentifier() else ""


def _uid(obj: dict) -> str:
    uid = obj.get("uid")
    return uid if isinstance(uid, str) and uid.strip() else ""


def _table(row: dict, db, ids: Counter) -> _Table | None:
    name, cols = _identifier(row), row["columns"]
    if (not name or not _active(row, db) or not _uid(row) or ids[row["uid"]] != 1
            or any(c.get("is_primary_key") is not None and type(c["is_primary_key"]) is not bool for c in cols)):
        return None
    norm = _normalized(name)
    words = set(norm.split("_"))
    # 快照和拉链通常需要附加生效日期条件。历史日志仅可按声明的行主键定位。
    if words & _TEMPORAL:
        return None
    # 即使复合主键的一部分不可用，也不能把另一部分当作单独的唯一键。
    primary = sum(c.get("is_primary_key") is True for c in cols)
    names = Counter(_normalized(_identifier(c)) for c in cols)
    fields = {}
    for col in cols:
        field = _identifier(col)
        pk = col.get("is_primary_key") is True
        if (not field or names[_normalized(field)] != 1 or not _uid(col) or ids[col["uid"]] != 1
                or not _active(col, db) or col.get("table_name") not in (None, name)
                or col.get("is_partition") or col.get("is_partition_key") or (pk and primary != 1)
                or ("history" in words and not (pk and _normalized(field) in ("id", "history_id")))):
            continue
        kind = join_column_type(col)
        if _type(kind):
            fields[field] = _Key(name, field, kind, pk, _normalized(field))
    return _Table(name, _aliases(norm, primary == 1), fields, primary)


def _pair(a: str, b: str):
    return tuple(sorted((a, b)))


class _Scope:
    """按节点 ID 解析边，按非歧义名称提供建议。链接仅用作排除或明确的外键证据。"""

    def __init__(self, data):
        db = data.get("database_id")
        if not valid_database_id(db):
            raise GraphConflict("无效的知识库 ID")
        self.db = db
        self.tables = {}
        self.connected = set()
        self.references = defaultdict(set)
        self.paths = defaultdict(set)
        self.lineage = set()
        if (not owned(data, db) or data.get("snapshot_managed") or data.get("snapshot_id")
                or "git_semantic_model" in (data.get("source"), data.get("schema_source"), data.get("source_type"))):
            return
        rows = data["tables"]
        ids = Counter(_uid(obj) for row in rows for obj in (row, *row["columns"]))
        ids[_uid(data)] += 1
        names = Counter(_identifier(t).casefold() for t in rows)
        internal = internal_table_names(data)
        owners = {}
        for row in rows:
            name = _identifier(row).casefold()
            if name in internal or names[name] != 1:
                continue
            table = _table(row, db, ids)
            if table:
                self.tables[table.name] = table
                owners[row["uid"]] = (table.name, None)
                for col in row["columns"]:
                    if _uid(col) and ids[col["uid"]] == 1:
                        owners[col["uid"]] = (table.name, _identifier(col))
        for row in rows:
            for obj in (row, *row["columns"]):
                if _uid(obj) not in owners:
                    continue
                for edge in obj.get("links") or ():
                    self._link(owners[obj["uid"]], owners.get(edge.get("target")), edge)

    def _link(self, source, peer, edge):
        left, field = source
        right, other = peer or (None, None)
        kind = edge["kind"]
        if kind == "CONNECTS" and peer:
            self.connected.add(_pair(left, right))
        elif kind in ("DERIVES_TO", "DEPENDS_ON") and peer and edge.get("is_current") is not False:
            self.lineage.add(_pair(left, right))
        elif kind == "REFERENCES":
            a = field if field is not None else edge.get("from_column")
            b = other if other is not None else edge.get("to_column")
            if not isinstance(a, str) or not a:
                return
            refs = self.references[left, a]
            same_db = owned(edge, self.db) and all(
                edge.get(k) is None or same_database_id(edge[k], self.db)
                for k in ("from_database_id", "to_database_id")
            )
            if (peer and same_db and not edge.get("has_extra_condition") and not edge.get("extra_condition")
                    and isinstance(b, str) and b and edge.get("from_column") in (None, a)
                    and edge.get("to_column") in (None, b)):
                refs.add((right, b))
                self.paths[_pair(left, right)].add((left, a, right, b))
            else:
                # 已明确引用其他端点但不能验证时，不能改按名称猜另一张表。
                refs.add(None)

    def key(self, table, column):
        t = self.tables.get(table)
        return t.fields.get(column) if t else None

    def allowed(self, a: _Key | None, b: _Key | None) -> bool:
        return bool(a and b and a.table != b.table and _pair(a.table, b.table) not in self.connected
                    and compatible_types(a.kind, b.kind))


def _candidate(a, b, *, manual=False, explicit=False, semantic=False) -> Candidate:
    reasons = []
    if manual:
        reasons.append("manual_key")
    if explicit:
        reasons.append("explicit_reference")
    if b.primary:
        reasons.append("single_primary_key")
    if semantic:
        reasons.append("table_name")
    same = a.name == b.name and bool(_business_key(a.name))
    if same:
        reasons.append("same_business_key")
    reasons.append("compatible_type")
    if not b.primary:
        reasons.append("unverified_key")
    if manual:
        score = 70 if b.primary else 45
    elif explicit:
        score = 99 if b.primary else 78
    elif b.primary:
        score = 95 if semantic and same else (90 if semantic else 82)
    else:
        score = 60 if semantic else 45
    return Candidate(a.table, a.column, b.table, b.column, score, tuple(reasons))


def manual_candidate(data: dict, from_table: str, from_column: str,
                     to_table: str, to_column: str) -> Candidate | None:
    """仅放宽命名要求。手动选择也不能跨库、使用失效键或覆盖已有关系。"""
    if not all(isinstance(s, str) for s in (from_table, from_column, to_table, to_column)):
        return None
    scope = _Scope(data)
    a, b = scope.key(from_table, from_column), scope.key(to_table, to_column)
    return _candidate(a, b, manual=True) if scope.allowed(a, b) else None


def _suggestions(scope: _Scope):
    # 逐键按索引查找。遇到多个可能的目标时放弃该键，绝不枚举全表对。
    by_entity, by_name, dimensions, peers = (defaultdict(set) for _ in range(4))
    for table in scope.tables.values():
        for key in table.fields.values():
            pattern = _business_key(key.name)
            if key.primary:
                if pattern:
                    by_name[key.name].add(key)
                elif key.name in _KEY_SUFFIXES:
                    for alias in table.aliases:
                        by_entity[alias, key.name].add(key)
            elif pattern and table.primary_count <= 1:
                tokens = pattern[0].split("_")
                if _CATEGORIES.intersection(tokens):
                    continue
                if tokens[-1] in _BUSINESS_NUMBERS and pattern[1] in ("no", "number", "sn"):
                    peers[key.name].add(key)
                # 即使已有独立行主键，仍可低分审核 account.account_no 等业务编号。
                if (pattern[0] in table.aliases and
                        (table.primary_count == 0 or pattern[1] in ("code", "no", "number", "sn"))):
                    dimensions[key.name].add(key)

    for table in scope.tables.values():
        for a in table.fields.values():
            if a.primary or a.name in _KEY_SUFFIXES or a.name in _GENERIC:
                continue
            refs = scope.references.get((a.table, a.column))
            if refs:
                if len(refs) == 1 and None not in refs:
                    b = scope.key(*next(iter(refs)))
                    if scope.allowed(a, b) and scope.tables[b.table].primary_count <= 1:
                        yield _candidate(a, b, explicit=True)
                continue
            pattern = _business_key(a.name)
            if not pattern:
                continue
            stem, _ = pattern
            exact = by_name.get(a.name, ())
            semantic = by_entity.get(pattern, ())
            if len(exact) + len(semantic) > 1:
                continue
            if exact or semantic:
                b = next(iter(exact or semantic))
            else:
                anchors = dimensions.get(a.name, ())
                if len(anchors) == 1:
                    b = next(iter(anchors))
                elif not anchors and len(peers[a.name]) == 2 and a in peers[a.name]:
                    # 两个非主键的同名业务编号：仅给出一条低分建议，不声称任何一方唯一。
                    b = next(key for key in peers[a.name] if key != a)
                    if a.table > b.table:
                        continue
                else:
                    continue
                if _pair(a.table, b.table) in scope.lineage:
                    continue
            if scope.allowed(a, b):
                yield _candidate(a, b, semantic=stem in scope.tables[b.table].aliases)


def discover_report(data: dict, *, limit: int = 200) -> Report:
    """只返回每对表中归属唯一的候选，按分数与端点稳定排序，明确告知截断。"""
    if type(limit) is not int or limit < 0:
        raise ValueError("候选数量上限需要非负整数")
    by_pair = {}
    scope = _Scope(data)
    for candidate in _suggestions(scope):
        pair = _pair(candidate.from_table, candidate.to_table)
        # 多字段引用可能属于复合外键，不能只挑其中一个可用字段。
        if len(scope.paths.get(pair, ())) > 1:
            continue
        by_pair[pair] = candidate if pair not in by_pair else None
    rows = sorted((c for c in by_pair.values() if c), key=lambda c: (
        -c.score, c.from_table, c.from_column, c.to_table, c.to_column,
    ))
    return Report(tuple(rows[:limit]), len(rows) > limit, len(rows))


def discover(data: dict) -> list[Candidate]:
    return list(discover_report(data).candidates)
