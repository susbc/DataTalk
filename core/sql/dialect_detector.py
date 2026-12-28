"""
SQL 方言检测器
根据用户自然语言查询判断目标数据库类型，生成对应方言的 SQL
"""
import re
from typing import Optional, Dict, List, Tuple
from loguru import logger


# 数据库类型关键词映射
DATABASE_KEYWORDS = {
    "mysql": ["mysql", "mariadb", "innodb", "myisam"],
    "oracle": ["oracle", "pl/sql", "dba_", "all_", "user_"],
    "postgresql": ["postgresql", "postgres", "psql"],
    "sparksql": ["spark", "sparksql", "hive", "databricks"],
    "sqlite": ["sqlite", "sqlite3"],
    "sqlserver": ["sqlserver", "mssql", "tsql", "sybase"],
}

# 数据库表/字段名模式
DATABASE_TABLE_PATTERNS = {
    "mysql": [r"`[^`]+`", r"\binformation_schema\b", r"\bperformance_schema\b"],
    "oracle": [r"\bdba_\w+\b", r"\ball_\w+\b", r"\buser_\w+\b", r"\b(sys|system)\.\w+\b"],
    "postgresql": [r"\bpg_\w+\b", r"\binformation_schema\b"],
    "sparksql": [r"\bsys\.\w+\b", r"\bdefault\.\w+\b", r"\bhive_\w+\b"],
}


class SQLDialectDetector:
    """SQL 方言检测器"""

    def __init__(self, neo4j_client=None):
        """
        初始化检测器

        Args:
            neo4j_client: Neo4j 客户端实例
        """
        self.neo4j_client = neo4j_client
        self.database_cache: List[Dict] = self.read_database_metadata(raise_on_error=False)

    def read_database_metadata(self, *, raise_on_error=True) -> List[Dict]:
        """先读取候选目录，待检索索引也更新成功后再替换原目录。"""
        if not self.neo4j_client:
            return []

        result = self.neo4j_client.execute_query("""
            MATCH (d:Database)
            RETURN coalesce(d.database_id, d.id) as database_id, d.name as name, d.db_type as db_type,
                   d.db_language as db_language, d.description as description
            ORDER BY CASE WHEN d.schema_source = 'schema_copy' THEN 1 ELSE 0 END
        """, raise_on_error=raise_on_error)

        return [
            {
                "database_id": r["database_id"],
                "name": r["name"],
                "db_type": r["db_type"],
                "db_language": r.get("db_language", "SQL"),
                "description": r.get("description", "")
            }
            for r in result if isinstance(r.get("name"), str) and r["name"].strip()
        ]

    def detect_from_query(self, query: str) -> Tuple[str, Optional[int | str]]:
        """
        从用户查询中检测目标数据库类型

        Args:
            query: 用户自然语言查询

        Returns:
            (数据库类型，数据库 ID)
        """
        query_lower = query.lower()

        # 1. 完整副本名可能包含原库名，优先匹配最长的名称。
        db = max((d for d in self.database_cache if d["name"].lower() in query_lower),
                 key=lambda d: len(d["name"]), default=None)
        if db is not None:
            logger.info(f"检测到数据库名称：{db['name']} -> {db['db_type']}")
            return db["db_type"], db["database_id"]

        # 2. 检查数据库类型关键词
        for db_type, keywords in DATABASE_KEYWORDS.items():
            for keyword in keywords:
                if keyword in query_lower:
                    logger.info(f"检测到数据库关键词：{keyword} -> {db_type}")
                    # 返回第一个匹配的数据库类型
                    matching_db = next((d for d in self.database_cache if d["db_type"] == db_type), None)
                    if matching_db:
                        return db_type, matching_db["database_id"]
                    return db_type, None

        # 3. 检查表名模式
        for db_type, patterns in DATABASE_TABLE_PATTERNS.items():
            for pattern in patterns:
                if re.search(pattern, query_lower):
                    logger.info(f"检测到表名模式：{pattern} -> {db_type}")
                    matching_db = next((d for d in self.database_cache if d["db_type"] == db_type), None)
                    if matching_db:
                        return db_type, matching_db["database_id"]
                    return db_type, None

        # 4. 默认返回第一个数据库类型
        if self.database_cache:
            default_db = self.database_cache[0]
            logger.info(f"使用默认数据库：{default_db['name']} ({default_db['db_type']})")
            return default_db["db_type"], default_db["database_id"]

        logger.warning("未检测到数据库，返回默认 sqlite")
        return "sqlite", None

    def get_database_info(self, database_id: Optional[int | str] = None) -> Optional[Dict]:
        """
        获取数据库信息

        Args:
            database_id: 数据库 ID，为 None 时返回第一个

        Returns:
            数据库信息字典
        """
        if not self.database_cache:
            return None

        if database_id is None:
            return self.database_cache[0]

        for db in self.database_cache:
            if db["database_id"] == database_id:
                return db
        return None
