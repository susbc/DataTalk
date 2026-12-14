"""DataTalk 自用表名，供本地元数据、图谱抽取和 SQL 范围校验共用。"""

# 历史表沿用既有的跨方言禁查规则；会话表只在本地 SQLite 中保留。
HISTORY_TABLES = (
    "knowledge_metadata", "table_schema", "column_schema",
    "sql_generation_history", "retrieval_terms", "user_feedback",
)
SQLITE_APP_TABLES = frozenset(HISTORY_TABLES) | {
    "conversations", "chat_messages", "conversation_contexts",
}
