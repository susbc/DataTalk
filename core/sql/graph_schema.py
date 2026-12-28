"""把两次图谱读取限定在同一组可见表和字段内。"""

from collections import Counter

from ..knowledge.visibility import owned, visible_join


def _unique(rows, field):
    """SQL 识别符不区分大小写时，同名对象不能按返回顺序选择。"""
    valid = [r for r in rows if isinstance(r.get(field), str) and r[field].strip()]
    names = Counter(r[field].casefold() for r in valid)
    return [r for r in valid if names[r[field].casefold()] == 1]


def graph_schema(table_rows, relationship_rows, database_id):
    tables, columns, relations = [], [], []
    owners, uids, catalog = {}, {}, {}
    for row in _unique(table_rows, "table_name"):
        db = database_id if database_id is not None else row.get("database_id")
        if not owned(row, db):
            continue
        name = row["table_name"]
        owners[name] = db
        uids[name] = row.get("_uid")
        catalog[name] = {}
        table = {"table_name": name, "table_comment": row.get("table_comment", "")}
        if database_id is not None:
            table["table_id"] = row.get("table_id")
        elif db is not None:
            table["database_id"] = db
        tables.append(table)
        for col in _unique(row.get("columns") or (), "column_name"):
            if not owned(col, db) or col.get("table_name") not in (None, name):
                continue
            field = dict(col, table_name=name)
            # 未指定库时，推断键必须能核对两列属于同一个库。
            if database_id is None and db is not None:
                field["database_id"] = db
            columns.append(field)
            catalog[name][col["column_name"]] = field

    for edge in relationship_rows or ():
        if not visible_join(edge, owners, catalog):
            continue
        # 防止在读取期间重建同名对象，或仅凭同名补齐已经不存在的字段。
        if all(edge.get(f"_{side}_uid") == uids[edge[f"{side}_table"]] for side in ("from", "to")):
            relations.append({key: value for key, value in edge.items() if not key.startswith("_")})
    relations.sort(key=lambda row: row.get("source") != "manual_review")
    return {"tables": tables, "columns": columns, "relationships": relations}
