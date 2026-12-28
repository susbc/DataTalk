"""图谱检索和 SQL 提示共享的 Cypher 表达式。"""

from ..database_id import same_database_id


def active(item):
    """适配器返回的记录也应遵守相同的停用规则。"""
    return (not item.get("schema_retired") and not item.get("inactive") and not item.get("shared")
            and (item.get("is_current") is None or item["is_current"] is True))


def owned(item, database_id):
    return active(item) and all(
        item.get(key) is None or same_database_id(item[key], database_id)
        for key in ("database_id", "schema_owner")
    )


def usable_join(edge):
    if not active(edge):
        return False
    if not all(isinstance(edge.get(k), str) and edge[k].strip() for k in ("from_table", "to_table")):
        return False
    left, right = edge.get("from_column"), edge.get("to_column")
    if left in (None, "") and right in (None, ""):
        return edge.get("source") != "manual_review"
    if not all(isinstance(value, str) and value.strip() for value in (left, right)):
        return False
    if edge.get("source") == "manual_review" and ("from_key_type" in edge or "to_key_type" in edge):
        return _compatible(edge.get("from_key_type"), edge.get("to_key_type"))
    return True


def _compatible(left, right):
    # 源结构更新后再次应用人工确认时的类型规则。旧表级提示不需要字段类型。
    from .join_discovery import compatible_types

    return compatible_types(left, right)


def visible_join(edge, databases, catalog, *, partial=False):
    """图谱读取必须具备完整键。旧式外部适配器允许只传入部分字段。"""
    if not usable_join(edge):
        return False
    left, right = edge["from_table"], edge["to_table"]
    if left not in databases or right not in databases:
        return False
    db = databases[left]
    if not same_database_id(db, databases[right]) or not owned(edge, db):
        return False
    columns = []
    for side, name in (("from", left), ("to", right)):
        declared = edge.get(f"{side}_database_id")
        if declared is not None and not same_database_id(declared, db):
            return False
        field = edge.get(f"{side}_column")
        if field:
            column = catalog.get(name, {}).get(field)
            if column is None and (not partial or edge.get("source")):
                return False
            columns.append(column)
    if edge.get("source") == "manual_review" and any("column_type" in c or "data_type" in c for c in columns):
        return _compatible(*(c.get("column_type") or c.get("data_type") for c in columns))
    return True


def _database(owner):
    db = f"coalesce({owner}.database_id, {owner}.id)"
    return f"""
        trim(toStringOrNull({db})) <> ''
        AND coalesce({owner}.schema_retired, false) = false AND coalesce({owner}.is_current, true) = true
        AND NOT EXISTS {{
            MATCH (another_db:Database)
            WHERE another_db <> {owner} AND coalesce(another_db.database_id, another_db.id) = {db}
        }}
    """


def _table(table, owner):
    """调用方已经匹配归属边，再排除属性冲突及其他归属。"""
    db = f"coalesce({owner}.database_id, {owner}.id)"
    return f"""
        coalesce({table}.schema_retired, false) = false AND coalesce({table}.is_current, true) = true
        AND trim(toStringOrNull({table}.name)) <> ''
        AND ({table}.database_id IS NULL OR {table}.database_id = {db})
        AND ({table}.schema_owner IS NULL OR {table}.schema_owner = {db})
        AND NOT EXISTS {{
            MATCH (foreign_db:Database)-[:HAS_TABLE|CONTAINS]->({table})
            WHERE foreign_db <> {owner}
        }}
    """


def _direction(rel, table):
    return f"""((type({rel}) = 'BELONGS_TO' AND endNode({rel}) = {table})
        OR (type({rel}) <> 'BELONGS_TO' AND startNode({rel}) = {table}))"""


def _column(table, owner, col, rel):
    db = f"coalesce({owner}.database_id, {owner}.id, {table}.database_id)"
    return f"""
        {_direction(rel, table)}
        AND coalesce({col}.schema_retired, false) = false AND coalesce({col}.is_current, true) = true
        AND ({col}.table_name IS NULL OR {col}.table_name = {table}.name)
        AND ({col}.database_id IS NULL OR {col}.database_id = {db})
        AND ({col}.schema_owner IS NULL OR {col}.schema_owner = {db})
        AND NOT EXISTS {{ MATCH (other:Table)-[:HAS_COLUMN|CONTAINS]->({col}) WHERE other <> {table} }}
        AND NOT EXISTS {{ MATCH ({col})-[:BELONGS_TO]->(other:Table) WHERE other <> {table} }}
    """


def _key(table, field):
    """核实实际存在的唯一字段，允许同一节点同时保留两种归属边。"""
    return f"""
        r.{field} = toStringOrNull(r.{field}) AND trim(toStringOrNull(r.{field})) <> ''
        AND EXISTS {{
            MATCH ({table})-[ownership:HAS_COLUMN|CONTAINS|BELONGS_TO]-(old:Column)
            WHERE old.name = r.{field} AND {_column(table, 'join_db', 'old', 'ownership')}
              AND NOT EXISTS {{
                  MATCH ({table})-[another:HAS_COLUMN|CONTAINS|BELONGS_TO]-(duplicate:Column)
                  WHERE duplicate <> old AND toLower(toStringOrNull(duplicate.name)) = toLower(toStringOrNull(old.name))
                    AND {_direction('another', table)}
              }}
        }}
    """


def _key_type(table, field):
    return f"""head([({table})-[key_link:HAS_COLUMN|CONTAINS|BELONGS_TO]-(key_col:Column)
                     WHERE key_col.name = r.{field} AND {_direction("key_link", table)}
                     | coalesce(key_col.type, key_col.data_type)])"""


JOIN_KEY_TYPES = f"""{_key_type("t1", "from_column")} AS from_key_type,
                     {_key_type("t2", "to_column")} AS to_key_type"""
ACTIVE_TABLE = f"{_database('d')} AND {_table('t', 'd')}"
ACTIVE_COLUMN = _column("t", "d", "c", "ownership")

# SQL、元数据 API 和关系浏览共用同一条规则。兼容旧式无键表级建议，
# 但单端缺键、已失效或无法证明两端唯一同库的关系不能作为 JOIN 提示。
ACTIVE_JOIN = f"""
    t1:Table AND t2:Table
    AND coalesce(r.is_current, true) = true AND coalesce(r.schema_retired, false) = false
    AND EXISTS {{
        MATCH (join_db:Database)-[:HAS_TABLE|CONTAINS]->(t1)
        WHERE {_database('join_db')}
          AND (r.database_id IS NULL OR r.database_id = coalesce(join_db.database_id, join_db.id))
          AND (r.schema_owner IS NULL OR r.schema_owner = coalesce(join_db.database_id, join_db.id))
          AND EXISTS {{ MATCH (join_db)-[:HAS_TABLE|CONTAINS]->(t2) }}
          AND {_table('t1', 'join_db')} AND {_table('t2', 'join_db')}
          AND NOT EXISTS {{
              MATCH (join_db)-[:HAS_TABLE|CONTAINS]->(duplicate_table:Table)
              WHERE (duplicate_table <> t1 AND
                     toLower(toStringOrNull(duplicate_table.name)) = toLower(toStringOrNull(t1.name)))
                 OR (duplicate_table <> t2 AND
                     toLower(toStringOrNull(duplicate_table.name)) = toLower(toStringOrNull(t2.name)))
          }}
          AND (
              (coalesce(r.from_column, '') = '' AND coalesce(r.to_column, '') = ''
               AND coalesce(r.source, '') <> 'manual_review')
              OR ({_key('t1', 'from_column')} AND {_key('t2', 'to_column')})
          )
    }}
"""


def _description(alias: str) -> str:
    """旧图谱可能误存了数字或数组。只接受非空文本，保留原始空格。"""
    # 直接 trim 非文本会中断整次索引读取。与原值比较，避免把数字转换成说明。
    return f"""CASE
        WHEN {alias}.description = toStringOrNull({alias}.description)
             AND trim(toStringOrNull({alias}.description)) <> '' THEN {alias}.description
        WHEN {alias}.comment = toStringOrNull({alias}.comment)
             AND trim(toStringOrNull({alias}.comment)) <> '' THEN {alias}.comment
        END"""


TABLE_DESCRIPTION = _description("t")
COLUMN_DESCRIPTION = _description("c")
