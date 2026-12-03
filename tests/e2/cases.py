"""14 个只读工具的确定性成功样例，供契约、直连／MCP 一致性和性能脚本复用。"""
from __future__ import annotations


TOOL_CASES = {
    "list_databases": {},
    "list_tables": {"database_id": "db-1", "page_size": 10},
    "get_table_schema": {"database_id": "db-1", "table_name": "orders"},
    "search_columns": {"keyword": "amount", "database_id": "db-1", "page_size": 10},
    "get_table_relations": {"table_name": "orders", "page_size": 10},
    "get_lineage": {"table_id": "table:db-1.orders", "direction": "upstream", "depth": 2},
    "get_graph_stats": {},
    "get_semantic_snapshot": {"datasource": "sales"},
    "parse_sql": {"sql": "SELECT id FROM orders", "dialect": "mysql"},
    "validate_sql": {
        "sql": "SELECT id FROM orders LIMIT 10", "dialect": "mysql",
        "allowed_tables": ["orders"], "execution_check": False,
    },
    "check_query_scope": {
        "sql": "WITH x AS (SELECT id FROM orders) SELECT id FROM x",
        "dialect": "mysql", "allowed_tables": ["orders"],
    },
    "compare_semantic_signature": {
        "original_sql": "SELECT user_id, SUM(amount) FROM orders WHERE status = 'paid' GROUP BY user_id",
        "candidate_sql": "SELECT user_id, SUM(amount) FROM orders WHERE status = 'paid' GROUP BY user_id",
        "dialect": "mysql",
    },
    "search_few_shot": {
        "query": "查询收入", "datasource": "sales", "dialect": "mysql", "top_k": 2,
    },
    "search_business_terms": {"query": "总收入如何计算", "datasource": "sales", "top_k": 3},
}

assert len(TOOL_CASES) == 14
