"""DataTalk 自用表名，供本地元数据、图谱抽取和 SQL 范围校验共用。"""

# 历史表沿用既有的跨方言禁查规则；会话表只在本地 SQLite 中保留。
HISTORY_TABLES = (
    "knowledge_metadata", "table_schema", "column_schema",
    "sql_generation_history", "retrieval_terms", "user_feedback",
)
SQLITE_APP_TABLES = frozenset(HISTORY_TABLES) | {
    "conversations", "chat_messages", "conversation_contexts",
}

# 供应用库与直连 SQLite 共用。m 和 c 分别为 sqlite_master 和 pragma_table_xinfo。
# 仅考虑非局部唯一索引。独立唯一列优先于对象编号、类型构成的联合唯一键。
SQLITE_KEY_KIND = """
CASE WHEN c.pk = 1 AND NOT EXISTS (
    SELECT 1 FROM pragma_table_info(m.name, 'main') WHERE pk > 1
) THEN 'unique' ELSE (
    SELECT CASE WHEN min(width) = 1 THEN 'unique'
                WHEN substr(lower(c.name), -3) = '_id' AND max(width = 2 AND has_type) THEN 'typed' END
    FROM (
        SELECT count(*) AS width,
               max(lower(k.name) = substr(lower(c.name), 1, length(c.name) - 2) || 'type') AS has_type
        FROM pragma_index_list(m.name, 'main') AS i
        CROSS JOIN pragma_index_info(i.name, 'main') AS k
        WHERE i."unique" = 1 AND i.partial = 0
        GROUP BY i.name HAVING max(lower(k.name) = lower(c.name))
    )
) END
"""


def annotate_column_key(column: dict, kind: str | None) -> None:
    if kind == "unique":
        column["is_unique"] = True
    elif kind == "typed":
        column["type_discriminator"] = column["column_name"][:-2] + "type"
