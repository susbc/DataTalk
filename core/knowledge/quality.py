"""在单库详情的可见范围内检查元数据，不访问数据库或执行 SQL。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from core.knowledge.details import belongs_to, display_text, valid_database_id
from core.knowledge.graph_scope import GraphConflict

_TIPS = {"table_comment", "column_comment", "nullable_key", "join_unspecified"}
_REPORT_LIMIT = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    table_uid: str
    table: str
    column_uid: str | None = None
    column: str = ""
    peer: str = ""

    @property
    def severity(self) -> str:
        return "tip" if self.code in _TIPS else "error"


@dataclass
class Report:
    database: str
    database_id: str | int
    tables: int = 0
    columns: int = 0
    joins: int = 0
    findings: list[Finding] = field(default_factory=list)


def _inactive(obj):
    return obj.get("inactive") or obj.get("schema_retired") is True


def _table_name(table):
    schema = display_text(table, "schema")
    return f"{schema}.{table['name']}" if schema else table["name"]


@dataclass
class _Index:
    table: dict
    columns: set[str]
    retired: set[str]
    hidden: bool


def inspect_schema(data: dict) -> Report:
    """两次线性遍历。按节点而非表名关联 JOIN，不将字段说明或表达式复制进报告。"""
    db = data["database_id"]
    if not valid_database_id(db):
        raise GraphConflict("无效的知识库 ID")
    tables = [t for t in data["tables"] if not _inactive(t) and belongs_to(t, db)]
    names = Counter((display_text(t, "schema"), t["name"]) for t in tables)
    report = Report(display_text(data, "name"), db, tables=len(tables))
    # Hive、MySQL 的列引用不区分大小写。精确重名检查仍按原始图谱键进行。
    ignore_case = display_text(data, "db_type").casefold() in ("hive", "mysql", "mariadb", "sqlite")

    def key(name):
        return name.casefold() if ignore_case else name

    indexes = {}
    for table in tables:
        uid, name = table["uid"], _table_name(table)
        if uid in indexes:
            raise GraphConflict("表节点标识重复")
        if names[display_text(table, "schema"), table["name"]] > 1:
            report.findings.append(Finding("duplicate_table", uid, name))
        if table.get("detached"):
            report.findings.append(Finding("detached", uid, name))
        if not display_text(table, "description", "comment"):
            report.findings.append(Finding("table_comment", uid, name))

        active, retired = [], set()
        hidden = bool(table.get("hidden_columns"))
        for col in table["columns"]:
            if _inactive(col):
                retired.add(key(col["name"]))
            elif not belongs_to(col, db) or col.get("table_name") not in (None, table["name"]):
                hidden = True
            else:
                active.append(col)
        if hidden:
            report.findings.append(Finding("hidden_columns", uid, name))
        elif not table["columns"]:
            report.findings.append(Finding("empty_table", uid, name))
        report.columns += len(active)
        counts = Counter(c["name"] for c in active)
        by_name = {key(c["name"]) for c in active}
        indexes[uid] = _Index(table, by_name, retired - by_name, hidden)
        for col in active:
            position = (uid, name, col["uid"], col["name"])
            if counts[col["name"]] > 1:
                report.findings.append(Finding("duplicate_column", *position))
            if not display_text(col, "data_type", "type"):
                report.findings.append(Finding("column_type", *position))
            if not display_text(col, "description", "comment"):
                report.findings.append(Finding("column_comment", *position))
            if col.get("is_primary_key") is True and col.get("is_nullable") is True:
                report.findings.append(Finding("nullable_key", *position))

    for source in indexes.values():
        for edge in source.table["links"]:
            target = indexes.get(edge["target"])
            if (target is None or edge["kind"] not in ("CONNECTS", "REFERENCES")
                    or edge.get("is_current") is False):
                continue
            left, right = display_text(edge, "from_column"), display_text(edge, "to_column")
            if key(left) in source.retired or key(right) in target.retired:
                continue
            if not left and not right and edge["kind"] == "REFERENCES":
                continue  # REFERENCES 也可仅表示表级引用
            report.joins += 1
            if not left and not right:
                report.findings.append(Finding("join_unspecified", source.table["uid"],
                                               _table_name(source.table), peer=_table_name(target.table)))
                continue
            for side, ref, other in ((source, left, target), (target, right, source)):
                if key(ref) in side.columns:
                    continue
                # 不完整的字段清单不足以证明名称不存在。缺少单侧声明则可以直接判断。
                if ref and (side.hidden or not side.columns):
                    continue
                report.findings.append(Finding(
                    "join_missing" if ref else "join_incomplete", side.table["uid"], _table_name(side.table),
                    column=ref if ref.isidentifier() else "", peer=_table_name(other.table),
                ))
    report.findings = sorted(dict.fromkeys(report.findings), key=lambda item: item.severity)
    return report


def filtered(report: Report, severity: str, code: str, query: str) -> list[Finding]:
    text = query.strip().casefold()
    return [item for item in report.findings
            if (not severity or item.severity == severity) and (not code or item.code == code)
            and (not text or any(text in value.casefold() for value in (item.table, item.column, item.peer)))]


def report_bytes(report: Report, selected: list[Finding], messages: dict[str, tuple[str, str]]) -> bytes:
    """只下载筛选结果。显式选择公开字段，避免导出内部节点 ID 和原始属性。"""
    summary = dict(format="datatalk_schema_quality", checked_at=datetime.now(timezone.utc).isoformat(),
                   database=report.database, database_id=report.database_id, tables=report.tables,
                   columns=report.columns, joins=report.joins, total=len(report.findings), selected=len(selected))
    payload = bytearray(json.dumps(summary)[:-1].encode() + b', "findings": [')
    for i, item in enumerate(selected):
        title, action = messages[item.code]
        row = dict(severity=item.severity, code=item.code, table=item.table, column=item.column,
                   related_table=item.peer, issue=title, suggestion=action)
        if i:
            payload.extend(b",")
        payload.extend(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        if len(payload) + 2 > _REPORT_LIMIT:
            raise OverflowError
    payload.extend(b"]}")
    return bytes(payload)
