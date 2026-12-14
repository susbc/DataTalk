"""
Neo4j 图数据库客户端
负责知识图谱的连接、查询和元数据同步
支持连接池配置
"""
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from loguru import logger
from neo4j import GraphDatabase, Result
from neo4j.exceptions import AuthError, ServiceUnavailable
from neo4j.time import Date, DateTime, Duration, Time

from . import graph_json
from .graph_scope import GraphConflict, read_scope

_write_collector: ContextVar[Optional[List[tuple[str, Dict[str, Any]]]]] = ContextVar(
    "neo4j_write_collector", default=None
)

_GRAPH_IDENTITY_CONSTRAINTS = (
    "CREATE CONSTRAINT text2sql_database_id_unique IF NOT EXISTS "
    "FOR (n:Database) REQUIRE n.database_id IS UNIQUE",
    "CREATE CONSTRAINT text2sql_database_name_unique IF NOT EXISTS "
    "FOR (n:Database) REQUIRE n.name IS UNIQUE",
    "CREATE CONSTRAINT text2sql_table_identity_unique IF NOT EXISTS "
    "FOR (n:Table) REQUIRE (n.database_id, n.name) IS UNIQUE",
    "CREATE CONSTRAINT text2sql_column_identity_unique IF NOT EXISTS "
    "FOR (n:Column) REQUIRE (n.database_id, n.table_name, n.name) IS UNIQUE",
    "CREATE CONSTRAINT text2sql_concept_name_unique IF NOT EXISTS "
    "FOR (n:BusinessConcept) REQUIRE n.name IS UNIQUE",
    "CREATE CONSTRAINT text2sql_join_learning_event_unique IF NOT EXISTS "
    "FOR (n:JoinLearningBatch) REQUIRE n.event_id IS UNIQUE",
)


class Neo4jClient:
    """Neo4j 图数据库客户端 - 支持连接池"""

    def __init__(self, uri: str, user: str, password: str, database: str = "neo4j",
                 max_connection_pool_size: int = 50, connection_timeout: int = 30,
                 graph_max_nodes: int = 10000, graph_max_edges: int = 20000,
                 graph_max_depth: int = 20, graph_max_string_length: int = 10000):
        """
        初始化 Neo4j 客户端

        Args:
            uri: Neo4j 连接 URI (e.g., bolt://localhost:7687)
            user: 用户名
            password: 密码
            database: 数据库名称
            max_connection_pool_size: 最大连接池大小，默认 50
            connection_timeout: 连接超时时间（秒），默认 30
        """
        self.uri = uri
        self.user = user
        self.password = password
        self.database = database
        self.max_connection_pool_size = max_connection_pool_size
        self.connection_timeout = connection_timeout
        self.graph_max_nodes = graph_max_nodes
        self.graph_max_edges = graph_max_edges
        self.graph_max_depth = graph_max_depth
        self.graph_max_string_length = graph_max_string_length
        self.driver = None

    def connect(self) -> bool:
        """
        连接到 Neo4j 数据库

        Returns:
            bool: 连接是否成功
        """
        try:
            # 同步驱动（带连接池配置）
            self.driver = GraphDatabase.driver(
                self.uri,
                auth=(self.user, self.password),
                max_connection_pool_size=self.max_connection_pool_size,
                connection_timeout=self.connection_timeout
            )
            # 验证连接
            self.driver.verify_connectivity()
            self._ensure_graph_identity_constraints()

            logger.info("成功连接到 Neo4j")
            return True
        except ServiceUnavailable as e:
            self.close()
            logger.error("Neo4j 连接失败，服务不可用 ({})", type(e).__name__)
            return False
        except AuthError as e:
            self.close()
            logger.error("Neo4j 认证失败 ({})", type(e).__name__)
            return False
        except Exception as e:
            self.close()
            logger.error("Neo4j 连接失败 ({})", type(e).__name__)
            return False

    def _ensure_graph_identity_constraints(self) -> None:
        """Install idempotent database guarantees for every importer MERGE key."""
        self._execute_write_batch(
            [(statement, {}) for statement in _GRAPH_IDENTITY_CONSTRAINTS]
        )

    def close(self):
        """关闭连接池"""
        if self.driver:
            self.driver.close()
            self.driver = None
        logger.info("Neo4j 连接池已关闭")

    @staticmethod
    def _safe_identifier(value: str) -> str:
        """校验 Cypher 标识符安全性（label、rel_type、属性名等）。

        仅允许字母、数字和下划线，防止注入攻击。
        Raises:
            ValueError: 标识符包含非法字符
        """
        if not value or not isinstance(value, str):
            raise ValueError(f"非法标识符: {value!r}")
        if not value.replace('_', '').isalnum():
            raise ValueError(f"非法标识符（仅允许字母/数字/下划线）: {value!r}")
        return value

    def execute_query(self, query: str, parameters: Optional[Dict] = None,
                      raise_on_error: bool = False) -> List[Dict]:
        """
        执行 Cypher 查询（同步）

        Args:
            query: Cypher 查询语句
            parameters: 查询参数

        Returns:
            List[Dict]: 查询结果列表
        """
        if not self.driver:
            logger.error("Neo4j 未连接")
            if raise_on_error:
                raise RuntimeError("Neo4j 未连接")
            return []

        try:
            with self.driver.session(database=self.database) as session:
                result: Result = session.run(query, parameters or {})
                return [record.data() for record in result]
        except Exception as e:
            logger.error("Neo4j 查询执行失败 ({})", type(e).__name__)
            if raise_on_error:
                raise
            return []

    def _execute_write(self, query: str, parameters: Optional[Dict] = None) -> List[Dict]:
        """执行必须成功的写查询，避免调用方把空结果误判为成功。"""
        collector = _write_collector.get()
        if collector is not None:
            collector.append((query, parameters or {}))
            return []
        return self.execute_query(query, parameters, raise_on_error=True)

    def execute_write_transaction(self, work: Callable[[Any], Any]) -> Any:
        """在单个读写事务内执行工作；异常时由 Neo4j 驱动回滚。"""
        if self.driver is None:
            raise ConnectionError("Neo4j 未连接，无法执行事务")
        if _write_collector.get() is not None:
            raise RuntimeError("写收集器上下文内不能开启独立读写事务")
        with self.driver.session(database=self.database) as session:
            writer = getattr(session, "execute_write", None) or session.write_transaction
            return writer(work)

    def _execute_write_batch(self, writes: List[tuple[str, Dict[str, Any]]],
                             chunk_size: int = 2000,
                             validator: Optional[Callable[[Any], Any]] = None, *,
                             preflight: Optional[Callable[[Any], Any]] = None,
                             expected_relationships: int = 0) -> None:
        """预检、全部写入和最终验证使用同一事务。

        保留带最终验证的写入上限。普通导入超过该大小时同样不得分段提交。
        """
        if not writes:
            return
        if validator is not None and len(writes) > chunk_size:
            raise ValueError("带事务内验证的写批次不能拆分提交")

        def apply_writes(tx):
            if preflight is not None:
                preflight(tx)
            confirmed = 0
            for query, parameters in writes:
                result = tx.run(query, parameters)
                if "rows" in parameters and "lineage_inputs" in result.keys():
                    matched = result.single(strict=True)
                    expected = len(parameters["rows"])
                    if matched["lineage_inputs"] != expected or matched["lineage_rows"] != expected:
                        raise ValueError("血缘写入缺少端点或匹配到多个节点，已回滚本次导入。")
                if expected_relationships and "imported_relationships" in result.keys():
                    # 关系两端由 MATCH 定位，未命中或命中多条时驱动不会主动报错。
                    if result.single(strict=True)["imported_relationships"] != 1:
                        raise ValueError("图谱关系未能唯一写入")
                    confirmed += 1
                result.consume()
            if confirmed != expected_relationships:
                raise ValueError("图谱关系写入数量与文件不一致")
            if validator is not None:
                validator(tx)

        self.execute_write_transaction(apply_writes)

    @contextmanager
    def atomic_writes(self, chunk_size: int = 2000,
                      validator: Optional[Callable[[Any], Any]] = None):
        """收集写操作并统一提交，可在同一事务内执行精确验证。

        与 import_knowledge_graph 使用同一收集器；嵌套调用时委托给外层
        收集器。嵌套场景不支持单独 validator，必须由最外层统一验证。
        """
        if self.driver is None:
            raise ConnectionError("Neo4j 未连接，无法执行原子写入")
        if _write_collector.get() is not None:
            if validator is not None:
                raise ValueError("嵌套 atomic_writes 不能单独绑定 validator")
            yield
            return
        writes: List[tuple[str, Dict[str, Any]]] = []
        token = _write_collector.set(writes)
        try:
            yield
        finally:
            _write_collector.reset(token)
        if validator is None:
            self._execute_write_batch(writes, chunk_size=chunk_size)
        else:
            self._execute_write_batch(writes, chunk_size=chunk_size, validator=validator)

    def get_database_list(self) -> List[Dict]:
        """
        获取所有数据库列表

        Returns:
            List[Dict]: 数据库列表
        """
        query = """
            MATCH (d:Database)
            RETURN d.database_id as database_id, d.name as name, d.db_type as db_type,
                   d.db_language as db_language, d.description as description
            ORDER BY d.database_id
        """
        results = self.execute_query(query)
        return [
            {
                "database_id": r["database_id"],
                "name": r["name"],
                "db_type": r["db_type"],
                "db_language": r.get("db_language", "SQL"),
                "description": r.get("description", "")
            }
            for r in results
        ]

    def get_relationships(self, start_node: Optional[str] = None,
                         rel_type: Optional[str] = None) -> List[Dict]:
        """
        获取关系

        Args:
            start_node: 起始节点 ID
            rel_type: 关系类型

        Returns:
            List[Dict]: 关系列表
        """
        conditions = []
        params = {}

        if start_node:
            conditions.append("start_node.name = $start_node")
            params["start_node"] = start_node

        if rel_type:
            conditions.append("type(rel) = $rel_type")
            params["rel_type"] = rel_type

        where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""

        query = f"""
        MATCH (start_node)-[rel]-(end_node)
        {where_clause}
        RETURN start_node.name AS start_name, type(rel) AS rel_type,
               end_node.name AS end_name, end_node.labels AS end_labels
        """
        return self.execute_query(query, params)

    def get_schema_metadata(self) -> Dict[str, Any]:
        """
        获取完整的数据库元数据（表 + 字段 + 关系）

        兼容两种图谱约定：
        - 新格式：Table-[:HAS_COLUMN]->Column，data_type/description 属性
        - 旧格式：Column-[:BELONGS_TO]->Table，type/comment 属性

        Returns:
            Dict: 元数据字典（tables / columns / relationships / table_columns）
        """
        records = self.execute_query("""
            MATCH (t:Table)
            OPTIONAL MATCH (c:Column)
            WHERE (t)-[:HAS_COLUMN]->(c) OR (c)-[:BELONGS_TO]->(t)
            WITH t, c
            ORDER BY c.name
            RETURN t.name AS name,
                   coalesce(t.description, t.comment) AS description,
                   t.schema AS schema,
                   t.database_id AS database_id,
                   [x IN collect({
                       name: c.name,
                       type: coalesce(c.data_type, c.type),
                       description: coalesce(c.description, c.comment),
                       is_primary_key: c.is_primary_key,
                       is_nullable: c.is_nullable
                   }) WHERE x.name IS NOT NULL] AS columns
        """)

        tables = []
        table_columns: Dict[str, List[str]] = {}
        table_column_details: Dict[str, List[Dict]] = {}
        columns_flat: List[Dict] = []
        for record in records:
            name = record.get('name')
            if not name:
                continue
            tables.append({
                'name': name,
                'description': record.get('description'),
                'schema': record.get('schema'),
                'database_id': record.get('database_id'),
            })
            cols = record.get('columns') or []
            table_columns[name] = [c['name'] for c in cols if c.get('name')]
            table_column_details[name] = [c for c in cols if c.get('name')]
            columns_flat.extend(cols)

        return {
            'tables': tables,
            'columns': columns_flat,
            'relationships': self.get_relationships(),
            'table_columns': table_columns,
            'table_column_details': table_column_details,
        }

    def search_knowledge(self, query_text: str, top_k: int = 5) -> List[Dict]:
        """
        搜索知识库

        Args:
            query_text: 查询文本
            top_k: 返回结果数量

        Returns:
            List[Dict]: 匹配的节点列表
        """
        # 使用全文搜索（需要 Neo4j 全文索引）
        # 这里使用简单的模糊匹配作为备选
        query = """
        MATCH (n)
        WHERE n.name CONTAINS $query OR n.description CONTAINS $query
        RETURN n,
               CASE
                 WHEN n.name CONTAINS $query THEN 2
                 WHEN n.description CONTAINS $query THEN 1
                 ELSE 0
               END AS score
        ORDER BY score DESC
        LIMIT $limit
        """
        results = self.execute_query(query, {"query": query_text, "limit": top_k})
        return results

    def export_knowledge_graph(self) -> Dict[str, Any]:
        """
        导出知识图谱为 JSON 格式

        Returns:
            Dict: 包含 databases, tables, columns, relationships, concepts 的字典
        """
        if not self.driver:
            logger.error("Neo4j 未连接")
            return {}

        try:
            nodes, relationships = self._read_export_graph()
            # 只提供可再次导入的文件，不能静默丢掉孤立节点或缺失的关系。
            validation = self.validate_knowledge_graph_json({"nodes": nodes, "edges": relationships})
            if not validation["valid"]:
                raise ValueError("导出内容未通过图谱校验")

            databases = [
                node["properties"]
                for node in nodes
                if node["label"] == "Database"
            ]
            tables = [
                node["properties"]
                for node in nodes
                if node["label"] == "Table"
            ]
            columns = [
                node["properties"]
                for node in nodes
                if node["label"] == "Column"
            ]
            concepts = [
                {
                    **node["properties"],
                    "related_tables": self._related_tables_for_concept(node, relationships)
                }
                for node in nodes
                if node["label"] == "BusinessConcept"
            ]

            export_data = {
                "version": "2.0",
                "exported_at": datetime.now().isoformat(),
                "format": "text2sql_knowledge_graph",
                "nodes": nodes,
                "edges": relationships,
                "databases": databases,
                "tables": tables,
                "columns": columns,
                "relationships": [
                    {
                        "relationship_type": rel["type"],
                        "from_table": rel["start"]["properties"].get("name"),
                        "from_database_id": rel["start"]["properties"].get("database_id"),
                        "from_column": rel["properties"].get("from_column"),
                        "to_table": rel["end"]["properties"].get("name"),
                        "to_database_id": rel["end"]["properties"].get("database_id"),
                        "to_column": rel["properties"].get("to_column"),
                        **rel["properties"],
                    }
                    for rel in relationships
                    if rel["start"]["label"] == "Table" and rel["end"]["label"] == "Table"
                ],
                "concepts": concepts
            }

            logger.info(f"知识图谱导出完成：{len(databases)} 个数据库，{len(tables)} 个表，{len(columns)} 个字段")
            return export_data

        except Exception as e:
            logger.error("导出知识图谱失败 ({})", type(e).__name__)
            return {}

    def validate_knowledge_graph_json(self, import_data: Dict[str, Any]) -> Dict[str, Any]:
        """校验知识图谱 JSON 格式，返回标准化校验结果。"""
        graph, errors = self._prepare_graph(import_data)
        return {
            "valid": not errors,
            "errors": errors,
            "database_refs": self.get_import_database_refs(graph) if not errors else [],
        }

    def _prepare_graph(self, import_data: dict) -> tuple[dict, list[str]]:
        """预览和正式导入校验同一份标准化图谱，包括旧格式隐式生成的节点和关系。"""
        errors = []
        if not isinstance(import_data, dict):
            return {}, ["JSON 顶层必须是对象"]

        v2 = "nodes" in import_data or "edges" in import_data
        if v2 and not all(isinstance(import_data.get(k), list) for k in ("nodes", "edges")):
            errors.append("nodes 和 edges 必须同时提供且均为数组")
        if not v2 and not any(key in import_data for key in graph_json.LEGACY_LISTS):
            errors.append("缺少 nodes/edges 或 databases/tables/columns/relationships/concepts 数组")
        fields = ("nodes", "edges") if v2 else graph_json.LEGACY_LISTS
        for key in fields:
            items = import_data.get(key, [])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                errors.append(f"{key} 必须是对象数组")
                continue
            if key == "tables":
                for i, table in enumerate(items):
                    columns = table.get("columns", [])
                    if not isinstance(columns, list) or any(not isinstance(c, dict) for c in columns):
                        errors.append(f"tables[{i}].columns 必须是对象数组")
        if not errors:
            errors.extend(self._payload_limit_errors(import_data))
        if not errors and not v2:
            errors.extend(graph_json.validate_legacy(import_data))
            if not errors:
                try:
                    import_data = self._legacy_to_v2(import_data)
                except ValueError:
                    return {}, ["旧格式的节点或关系归属不明确，请核对数据库 ID、表名和字段名"]
                errors.extend(self._payload_limit_errors(import_data))
        if not errors:
            errors.extend(graph_json.validate_v2(import_data["nodes"], import_data["edges"]))
        return import_data, errors

    def _payload_limit_errors(self, import_data: Dict[str, Any]) -> List[str]:
        """限制图规模、嵌套深度和单个字符串长度。"""
        errors = []
        if isinstance(import_data.get("nodes"), list):
            node_count = len(import_data["nodes"])
            edge_count = len(import_data.get("edges") or [])
        else:
            nested_columns = sum(
                len(table.get("columns") or [])
                for table in import_data.get("tables", []) or []
                if isinstance(table, dict)
            )
            node_count = sum(
                len(import_data.get(key) or [])
                for key in ("databases", "tables", "columns", "concepts")
            ) + nested_columns
            edge_count = len(import_data.get("relationships") or [])
        if node_count > self.graph_max_nodes:
            errors.append(f"节点数 {node_count} 超过限制 {self.graph_max_nodes}")
        if edge_count > self.graph_max_edges:
            errors.append(f"关系数 {edge_count} 超过限制 {self.graph_max_edges}")

        stack = [(import_data, 0)]
        while stack:
            value, depth = stack.pop()
            if depth > self.graph_max_depth:
                errors.append(f"JSON 嵌套深度超过限制 {self.graph_max_depth}")
                break
            if isinstance(value, dict):
                stack.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, list):
                stack.extend((item, depth + 1) for item in value)
            elif isinstance(value, str) and len(value) > self.graph_max_string_length:
                errors.append(f"字符串长度超过限制 {self.graph_max_string_length}")
                break
        return errors

    @staticmethod
    def _first_defined(*values):
        """ID 可以为 0，只有 None 表示未提供。"""
        return next((value for value in values if value is not None), None)

    def get_import_database_refs(self, import_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """从导入 JSON 中提取数据库标识，兼容多数据库配置。"""
        refs = {}

        def add_ref(database_id=None, name=None):
            if database_id is None and not name:
                return
            key = ("id", database_id) if database_id is not None else ("name", name)
            if key not in refs or not refs[key]["name"]:
                refs[key] = {"database_id": database_id, "name": name}

        for node in import_data.get("nodes", []) or []:
            if isinstance(node, dict) and node.get("label") == "Database":
                props = node.get("properties") or {}
                if isinstance(props, dict):
                    add_ref(**self._node_ref_properties("Database", props))

        # v2 的旧版数组仅用于兼容导出，导入不会使用它们，不能用来扩大清理范围。
        if isinstance(import_data.get("nodes"), list) and isinstance(import_data.get("edges"), list):
            return list(refs.values())

        for db in import_data.get("databases", []) or []:
            if isinstance(db, dict):
                add_ref(**self._node_ref_properties("Database", db))

        if import_data.get("databases"):
            return list(refs.values())

        for table in import_data.get("tables", []) or []:
            if isinstance(table, dict):
                add_ref(table.get("database_id"), table.get("database") or table.get("database_name"))

        return list(refs.values())

    def get_existing_import_databases(self, import_data: Dict[str, Any]) -> List[Dict[str, Any]]:
        """查询导入 JSON 涉及的数据库在当前图谱中是否已存在。"""
        existing = []
        if not (isinstance(import_data.get("nodes"), list) and isinstance(import_data.get("edges"), list)):
            # 先按实际写入逻辑解析旧格式，避免遗漏由列、关系等隐式创建的库。
            import_data = self._legacy_to_v2(import_data)
        for ref in self.get_import_database_refs(import_data):
            result = self.execute_query("""
                MATCH (d:Database)
                WHERE ($database_id IS NOT NULL AND coalesce(d.database_id, d.id) = $database_id)
                   OR ($database_id IS NULL AND d.name = $name)
                RETURN coalesce(d.database_id, d.id) as database_id, d.name as name
                LIMIT 1
            """, ref, raise_on_error=True)
            if result:
                existing.append(result[0])
        return existing

    def _legacy_to_v2(self, import_data: Dict[str, Any]) -> Dict[str, Any]:
        """把旧数组格式转换为使用复合键的 v2 节点/边格式。"""
        nodes = []
        edges = []
        databases = [db for db in import_data.get("databases", []) if isinstance(db, dict)]
        first_database_id = next(
            (self._first_defined(db.get("database_id"), db.get("id")) for db in databases
             if db.get("database_id") is not None or db.get("id") is not None),
            (databases[0].get("name") if databases else None) or 1,
        )

        def add_node(label: str, properties: Dict[str, Any]) -> Dict[str, Any]:
            safe_properties = self._neo4j_property_map(properties)
            key = self._node_key(label, safe_properties)
            # 旧 key 仅供展示。复合键和 ID 类型在 v2 校验中判断，不要按拼接文本去重。
            node = {"label": label, "key": key, "properties": safe_properties}
            nodes.append(node)
            return node

        def ref(node: Dict[str, Any]) -> Dict[str, Any]:
            label = node["label"]
            return {
                "label": label,
                "key": node["key"],
                "properties": self._node_ref_properties(label, node["properties"]),
            }

        def add_edge(rel_type: str, start: Dict[str, Any], end: Dict[str, Any],
                     properties: Optional[Dict[str, Any]] = None) -> None:
            rel_type = graph_json.relationship_type(rel_type)
            if not rel_type:
                raise ValueError("旧格式关系类型无效")
            edges.append({
                "type": rel_type,
                "start": ref(start),
                "end": ref(end),
                "properties": self._neo4j_property_map(properties or {}),
            })

        database_nodes: Dict[Any, Dict[str, Any]] = {}
        database_names: Dict[str, Dict[str, Any]] = {}
        for database in databases:
            database_id = self._first_defined(database.get("database_id"), database.get("id"))
            props = {**database, "database_id": database_id}
            node = add_node("Database", props)
            if database_id is not None:
                database_nodes[database_id] = node
            if database.get("name"):
                database_names[database["name"]] = node

        table_nodes: Dict[tuple[Any, str], Dict[str, Any]] = {}

        def ensure_database(database_id: Any, database_name: Optional[str] = None):
            if database_id is None and not database_name and len(databases) > 1:
                raise ValueError("旧格式中存在多个数据库，请明确指定归属。")
            if database_id is None and database_name:
                node = database_names.get(database_name)
                if node is None:
                    if databases:
                        raise ValueError("引用的数据库名不在 databases 声明范围内。")
                    node = add_node("Database", {"name": database_name, "db_type": "mysql"})
                    database_names[database_name] = node
                return self._first_defined(node["properties"].get("database_id"), database_name), node
            database_id = self._first_defined(database_id, first_database_id)
            node = database_nodes.get(database_id)
            if node is None and database_id in database_names:
                by_name = database_names[database_id]
                if by_name["properties"].get("database_id") is None:
                    node = by_name
            if node is None:
                if databases:
                    raise ValueError("引用的数据库 ID 不在 databases 声明范围内。")
                node = add_node("Database", {
                    "database_id": database_id,
                    "name": database_name or f"database_{database_id}",
                    "db_type": "mysql",
                })
                database_nodes[database_id] = node
                if database_name:
                    database_names[database_name] = node
            if database_name and node["properties"].get("name") != database_name:
                raise ValueError("旧格式数据库名称与 ID 不一致")
            return database_id, node

        def ensure_table(name: str, database_id: Any = None,
                         database_name: Optional[str] = None,
                         properties: Optional[Dict[str, Any]] = None):
            database_id, database_node = ensure_database(database_id, database_name)
            key = (database_id, name)
            node = table_nodes.get(key)
            if node is None:
                node = add_node("Table", {
                    **(properties or {}),
                    "name": name,
                    "database_id": database_id,
                })
                table_nodes[key] = node
                add_edge("HAS_TABLE", database_node, node)
            elif properties is not None:
                raise ValueError("旧格式中同一个库内重复声明了表")
            return node

        legacy_columns = list(import_data.get("columns", []) or [])
        for table in import_data.get("tables", []) or []:
            if not isinstance(table, dict) or not table.get("name"):
                continue
            table_node = ensure_table(
                table["name"],
                table.get("database_id"),
                table.get("database") or table.get("database_name"),
                table,
            )
            for column in table.get("columns", []) or []:
                if isinstance(column, dict):
                    db = table_node["properties"]["database_id"]
                    if column.get("database_id") is not None and column["database_id"] != db:
                        raise ValueError("内嵌字段与表的数据库 ID 不一致")
                    legacy_columns.append({
                        **column,
                        "table_name": table["name"],
                        "database_id": db,
                    })

        relationships = import_data.get("relationships", [])
        column_owners = {}
        column_links = set()
        for relationship in relationships:
            if relationship.get("relationship_type", "HAS_COLUMN").upper() not in {"HAS_COLUMN", "BELONGS_TO"}:
                continue
            db_id, _ = ensure_database(self._first_defined(
                relationship.get("from_database_id"), relationship.get("database_id")
            ))
            if relationship.get("to_database_id") is not None and relationship["to_database_id"] != db_id:
                raise ValueError("字段归属关系不能跨库")
            table, field = relationship["from_table"], relationship["to_table"]
            column_owners.setdefault((db_id, field), set()).add(table)
            column_links.add((db_id, table, field))

        for column in legacy_columns:
            if not isinstance(column, dict) or not column.get("name"):
                continue
            database_id, _ = ensure_database(column.get("database_id"))
            table_name = column.get("table_name")
            if not table_name:
                owners = column_owners.get((database_id, column["name"]), set())
                if len(owners) != 1:
                    raise ValueError("旧格式字段缺少唯一的所属表")
                table_name = next(iter(owners))
            column_links.discard((database_id, table_name, column["name"]))
            table_node = ensure_table(table_name, database_id)
            props = {
                **column,
                "database_id": database_id,
                "table_name": table_name,
                "type": column.get("type") or column.get("data_type") or "VARCHAR",
            }
            column_node = add_node("Column", props)
            add_edge("HAS_COLUMN", table_node, column_node)

        if column_links:
            raise ValueError("旧格式关系引用了不存在的字段")

        for relationship in relationships:
            rel_type = relationship.get("relationship_type", "HAS_COLUMN").upper()
            if rel_type in {"HAS_COLUMN", "BELONGS_TO"}:
                continue
            from_name = relationship.get("from_table")
            to_name = relationship.get("to_table")
            if not from_name or not to_name:
                continue
            from_id = self._first_defined(relationship.get("from_database_id"), relationship.get("database_id"))
            to_id = self._first_defined(relationship.get("to_database_id"), relationship.get("database_id"))
            add_edge(
                rel_type,
                ensure_table(from_name, from_id),
                ensure_table(to_name, to_id),
                relationship,
            )

        for concept in import_data.get("concepts", []) or []:
            if not isinstance(concept, dict) or not concept.get("name"):
                continue
            concept_node = add_node("BusinessConcept", concept)
            for table_name in concept.get("related_tables", []) or []:
                add_edge("RELATED_TO", ensure_table(table_name, concept.get("database_id")), concept_node)

        return {
            "version": "2.0",
            "format": "text2sql_knowledge_graph",
            "nodes": nodes,
            "edges": edges,
        }

    def preview_knowledge_graph(self, import_data: dict | None = None) -> dict:
        """返回覆盖或清空的内容摘要，不向页面传递节点属性或内部 ID。"""
        graph = None
        if import_data is not None:
            graph, errors = self._prepare_graph(import_data)
            if errors:
                raise ValueError("导入文件未通过校验")
        with self.driver.session(database=self.database) as session:
            scope = read_scope(session, graph)
        if scope.external:
            raise GraphConflict("覆盖范围外仍有节点与目标相连，请核对跨库关系、血缘或业务概念。")
        return scope.preview

    def import_knowledge_graph(self, import_data: Dict[str, Any],
                               overwrite: bool = False, *,
                               expected_existing: Optional[List[Dict[str, Any]]] = None,
                               expected_preview: dict | None = None) -> Dict[str, Any]:
        """标准化导入数据，并将全部写操作作为一个原子事务提交。"""
        if self.driver is None or getattr(self.driver, "_closed", False) is True:
            logger.error("Neo4j 未连接")
            return {
                "nodes": 0,
                "relationships": 0,
                "error": "Neo4j 未连接，无法原子导入知识图谱",
            }

        try:
            normalized, errors = self._prepare_graph(import_data)
            if errors:
                return {
                    "nodes": 0,
                    "relationships": 0,
                    "error": "；".join(errors),
                }

            writes: List[tuple[str, Dict[str, Any]]] = []
            token = _write_collector.set(writes)
            try:
                # 已预览的新建或覆盖在唯一键冲突时必须回滚，不能 MERGE 到并发新增的节点。
                stats = self._import_v2_knowledge_graph(
                    normalized, create_only=overwrite or expected_preview is not None or expected_existing == [],
                )
            finally:
                _write_collector.reset(token)
            if "error" in stats:
                return stats

            def check_targets(tx):
                if expected_existing is not None:
                    self._verify_import_preview(tx, normalized, expected_existing)
                self._verify_import_targets(tx, normalized)
                if overwrite or expected_preview is not None or stats["concepts"]:
                    scope = read_scope(tx, normalized, lock=True)
                    scope.verify(expected_preview)
                    if overwrite:
                        scope.delete(tx)
                    elif scope.external and stats["concepts"]:
                        raise GraphConflict("业务概念与覆盖范围外的节点相连，请核对归属。")
                    elif expected_preview is not None and scope.nodes:
                        raise GraphConflict("导入目标已存在，请重新确认覆盖。")

            options = {}
            if normalized["nodes"]:
                options["preflight"] = check_targets
            if stats["relationships"]:
                options["expected_relationships"] = stats["relationships"]
            self._execute_write_batch(writes, **options)
            logger.info("知识图谱 v2 导入完成，节点 {} 个，关系 {} 条", stats["nodes"], stats["relationships"])
            return stats
        except GraphConflict as exc:
            return {"nodes": 0, "relationships": 0, "error": str(exc)}
        except Exception as exc:
            error_id = uuid.uuid4().hex[:12]
            logger.error("原子导入知识图谱失败 ({}) error_id={}", type(exc).__name__, error_id)
            return {
                "nodes": 0,
                "relationships": 0,
                "error": f"图谱导入失败，请提供错误编号 {error_id}",
            }

    def _verify_import_preview(self, tx, import_data: dict, expected: list[dict]) -> None:
        """复核用户预览过的目标，防止确认后出现新库或原库改名。"""
        refs = self.get_import_database_refs(import_data)
        if not refs:
            return
        current = tx.run("""
            UNWIND $refs AS ref
            MATCH (d:Database)
            WHERE (ref.database_id IS NOT NULL AND coalesce(d.database_id, d.id) = ref.database_id)
               OR (ref.database_id IS NULL AND d.name = ref.name)
            RETURN coalesce(d.database_id, d.id) AS database_id, d.name AS name
        """, {"refs": refs})
        identities = [(r["database_id"], r["name"]) for r in current]
        preview = {(r["database_id"], r["name"]) for r in expected}
        if len(identities) != len(preview) or set(identities) != preview:
            raise ValueError("知识库与导入预览不一致，请重新确认")

    def _verify_import_targets(self, tx, import_data: Dict[str, Any]) -> None:
        """覆盖前在同一事务中检查数据库标识及表、列的实际归属。"""
        refs = self.get_import_database_refs(import_data)
        ids = {ref["database_id"] for ref in refs if ref["database_id"] is not None}
        names = [ref["name"] for ref in refs if ref["database_id"] is None]
        # 无 ID 的旧格式使用库名作为表、列复合键中的库标识。
        keys = ids.union(names)
        if refs:
            for row in tx.run("""
                UNWIND $refs AS ref
                MATCH (d:Database)
                WHERE d.name = ref.name OR coalesce(d.database_id, d.id) = ref.database_id
                RETURN ref.database_id AS requested_id, coalesce(d.database_id, d.id) AS existing_id,
                       coalesce(d.snapshot_managed, false) AS managed
            """, {"refs": refs}):
                if row.get("managed"):
                    raise ValueError("导入目标由快照管理，不能通过 JSON 改写。")
                if row["requested_id"] is not None and row["requested_id"] != row["existing_id"]:
                    raise ValueError("导入数据库名称已属于其他数据库，请核对数据库 ID。")
                if row["existing_id"] is not None:
                    keys.add(row["existing_id"])

        for node in import_data.get("nodes", []):
            if node["label"] in {"Table", "Column"} and node["properties"]["database_id"] not in keys:
                raise ValueError("导入表或字段的数据库 ID 不在覆盖范围内。")

        concepts = [
            {"name": p["name"], "datasource": p.get("datasource") if p.get("source") == "git_semantic_model" else None}
            for node in import_data["nodes"] if node["label"] == "BusinessConcept"
            for p in [node["properties"]]
        ]
        if concepts and any(tx.run("""
            UNWIND $concepts AS ref
            MATCH (c:BusinessConcept {name:ref.name})
            WHERE (c.source = 'git_semantic_model' AND
                   (ref.datasource IS NULL OR c.datasource <> ref.datasource))
               OR (ref.datasource IS NOT NULL AND coalesce(c.source, '') <> 'git_semantic_model')
            RETURN 1 AS conflict LIMIT 1
        """, {"concepts": concepts})):
            raise ValueError("业务概念的所属数据源与现有图谱不一致")
        if not refs:
            return
        # 即使跳过共享节点的 DELETE，后续 MERGE 仍可能按复合键改写其他库的属性。
        conflicts = tx.run("""
            MATCH (d:Database)
            WHERE coalesce(d.database_id, d.id) IN $ids OR d.name IN $names
            WITH collect(d) AS targets
            MATCH (owner:Database)-[:HAS_TABLE|CONTAINS]->(t:Table)
            OPTIONAL MATCH (t)-[:HAS_COLUMN|CONTAINS]->(c:Column)
            WITH targets, owner, t, c
            WHERE (owner IN targets AND (
                (t.database_id IS NOT NULL AND NOT t.database_id IN $keys)
                OR (c.database_id IS NOT NULL AND NOT c.database_id IN $keys)
                OR EXISTS {
                    MATCH (other:Database)-[:HAS_TABLE|CONTAINS]->(t)
                    WHERE NOT other IN targets
                }
                OR EXISTS {
                    MATCH (other:Database)-[:HAS_TABLE|CONTAINS]->(:Table)-[:HAS_COLUMN|CONTAINS]->(c)
                    WHERE NOT other IN targets
                }
            )) OR (NOT owner IN targets AND (t.database_id IN $keys OR c.database_id IN $keys))
            RETURN 1 AS conflict LIMIT 1
        """, {"ids": list(ids), "names": names, "keys": list(keys)})
        if any(conflicts):
            raise ValueError("覆盖目标与其他数据库共享表或字段，请先核对归属。")

    def clear_databases_from_import(self, import_data: Dict[str, Any]) -> Dict[str, int]:
        """单独清理时也校验归属，在同一事务内只删除核对过的节点和关系。"""
        graph, errors = self._prepare_graph(import_data)
        if errors:
            raise ValueError("导入文件未通过校验")

        def clear(tx):
            self._verify_import_targets(tx, graph)
            return read_scope(tx, graph, lock=True).delete(tx)

        return self.execute_write_transaction(clear)

    def _read_export_graph(self) -> tuple[list[dict], list[dict]]:
        """一次只读查询取得节点与出边，通过 Neo4j 元素 ID 解析端点，旧键只在副本上补齐。"""
        rows = self.execute_query("""
            MATCH (n)
            WHERE n:Database OR n:Table OR n:Column OR n:BusinessConcept
            OPTIONAL MATCH (n)-[r]->(m)
            WHERE m:Database OR m:Table OR m:Column OR m:BusinessConcept
            RETURN elementId(n) AS node_id, labels(n) AS labels, properties(n) AS properties,
                   collect(CASE WHEN r IS NULL THEN null ELSE {
                       target: elementId(m), type: type(r), properties: properties(r)
                   } END) AS outgoing
            ORDER BY labels[0], properties.database_id, properties.table_name, properties.name
        """, raise_on_error=True)
        nodes = {}
        raw_edges = []
        for row in rows:
            uid = row["node_id"]
            if uid in nodes:
                raise ValueError("导出图谱的节点标识重复")
            nodes[uid] = {
                "label": self._primary_export_label(row["labels"]),
                "labels": row["labels"],
                "properties": self._json_safe(row["properties"]),
            }
            for edge in row["outgoing"]:
                raw_edges.append((uid, edge["type"], edge["target"], self._json_safe(edge["properties"])))

        graph_json.infer_export_keys(nodes, raw_edges)
        refs = {}
        for uid, node in nodes.items():
            label, props = node["label"], node["properties"]
            node["key"] = self._node_key(label, props)
            refs[uid] = {"label": label, "key": node["key"], "properties": self._node_ref_properties(label, props)}
        edges = [
            {"type": kind, "start": refs[start], "end": refs[end], "properties": props}
            for start, kind, end, props in raw_edges
        ]
        return list(nodes.values()), edges

    def _import_v2_knowledge_graph(self, import_data: Dict[str, Any], *, create_only: bool = False) -> Dict[str, int]:
        stats = {"nodes": 0, "relationships": 0, "databases": 0, "tables": 0, "columns": 0, "concepts": 0}
        label_counts = {
            "Database": "databases",
            "Table": "tables",
            "Column": "columns",
            "BusinessConcept": "concepts",
        }

        for node in import_data.get("nodes", []):
            label = node.get("label")
            properties = self._neo4j_property_map(node.get("properties") or {})
            if label not in label_counts:
                continue
            if create_only:
                if label == "Database" and graph_json.database_id(properties) is not None:
                    properties["database_id"] = graph_json.database_id(properties)
                self._execute_write(
                    f"CREATE (n:{label}) SET n += $props, n.updated_at = datetime()", {"props": properties},
                )
            else:
                self._merge_node(label, properties)
            stats[label_counts[label]] += 1

        for edge in import_data.get("edges", []):
            rel_type = graph_json.relationship_type(edge.get("type"))
            if not rel_type:
                raise ValueError("关系类型无效")
            start = edge.get("start") or {}
            end = edge.get("end") or {}
            self._merge_relationship(
                rel_type=rel_type,
                start_label=start.get("label"),
                start_props=start.get("properties") or {},
                end_label=end.get("label"),
                end_props=end.get("properties") or {},
                properties=edge.get("properties") or {},
            )
            stats["relationships"] += 1

        stats["nodes"] = stats["databases"] + stats["tables"] + stats["columns"] + stats["concepts"]
        return stats

    def _merge_node(self, label: str, properties: Dict[str, Any]):
        key_props = self._node_ref_properties(label, properties)
        safe_props = self._neo4j_property_map(properties)
        if label == "Database":
            if key_props["database_id"] is not None:
                safe_props["database_id"] = key_props["database_id"]
            else:
                safe_props.pop("database_id", None)
            query = """
                MERGE (n:Database {database_id: $key.database_id})
                SET n += $props, n.updated_at = datetime()
            """ if key_props.get("database_id") is not None else """
                MERGE (n:Database {name: $key.name})
                SET n += $props, n.updated_at = datetime()
            """
        elif label == "Table":
            query = """
                MERGE (n:Table {name: $key.name, database_id: $key.database_id})
                SET n += $props, n.updated_at = datetime()
            """
        elif label == "Column":
            query = """
                MERGE (n:Column {name: $key.name, table_name: $key.table_name, database_id: $key.database_id})
                SET n += $props, n.updated_at = datetime()
            """
        elif label == "BusinessConcept":
            query = """
                MERGE (n:BusinessConcept {name: $key.name})
                SET n += $props, n.updated_at = datetime()
            """
        else:
            return
        self._execute_write(query, {"key": key_props, "props": safe_props})

    def _merge_relationship(self, rel_type: str, start_label: str, start_props: Dict[str, Any],
                            end_label: str, end_props: Dict[str, Any], properties: Dict[str, Any]):
        # 校验所有拼入 Cypher 的标识符
        rel_type = self._safe_identifier(rel_type)
        start_label = self._safe_identifier(start_label)
        end_label = self._safe_identifier(end_label)
        if start_label not in {"Database", "Table", "Column", "BusinessConcept"}:
            return
        if end_label not in {"Database", "Table", "Column", "BusinessConcept"}:
            return

        start_match = self._node_match_clause("start", start_label, "start_key")
        end_match = self._node_match_clause("end", end_label, "end_key")
        rel_key = {"relationship_key": graph_json.relationship_key(rel_type, properties)}
        merge_clause = (
            f"MERGE (start)-[r:{rel_type} {{relationship_key: $rel_key.relationship_key}}]->(end)"
            if rel_key.get("relationship_key") else
            f"MERGE (start)-[r:{rel_type}]->(end)"
        )
        query = f"""
            {start_match}
            {end_match}
            {merge_clause}
            SET r += $props, r.updated_at = datetime()
            RETURN count(r) AS imported_relationships
        """
        self._execute_write(query, {
            "start_key": self._node_ref_properties(start_label, start_props),
            "end_key": self._node_ref_properties(end_label, end_props),
            "rel_key": rel_key,
            "props": self._neo4j_property_map({k: v for k, v in properties.items() if k != "relationship_key"}),
        })

    def _node_match_clause(self, variable: str, label: str, key_name: str) -> str:
        if label == "Database":
            return f"""
                MATCH ({variable}:Database)
                WHERE (${key_name}.database_id IS NOT NULL AND {variable}.database_id = ${key_name}.database_id)
                   OR (${key_name}.database_id IS NULL AND {variable}.name = ${key_name}.name)
            """
        if label == "Table":
            return f"MATCH ({variable}:Table {{name: ${key_name}.name, database_id: ${key_name}.database_id}})"
        if label == "Column":
            return f"MATCH ({variable}:Column {{name: ${key_name}.name, table_name: ${key_name}.table_name, database_id: ${key_name}.database_id}})"
        return f"MATCH ({variable}:BusinessConcept {{name: ${key_name}.name}})"

    def _node_ref_properties(self, label: str, properties: Dict[str, Any]) -> Dict[str, Any]:
        if label == "Database":
            return {
                "database_id": self._first_defined(properties.get("database_id"), properties.get("id")),
                "name": properties.get("name"),
            }
        if label == "Table":
            return {
                "database_id": properties.get("database_id"),
                "name": properties.get("name"),
            }
        if label == "Column":
            return {
                "database_id": properties.get("database_id"),
                "table_name": properties.get("table_name"),
                "name": properties.get("name"),
            }
        return {"name": properties.get("name")}

    def _node_key(self, label: str, properties: Dict[str, Any]) -> str:
        ref = self._node_ref_properties(label, properties)
        if label == "Database":
            return f"Database:{self._first_defined(ref.get('database_id'), ref.get('name'))}"
        if label == "Table":
            return f"Table:{ref.get('database_id')}:{ref.get('name')}"
        if label == "Column":
            return f"Column:{ref.get('database_id')}:{ref.get('table_name')}:{ref.get('name')}"
        return f"BusinessConcept:{ref.get('name')}"

    def _primary_export_label(self, labels: List[str]) -> str:
        for label in graph_json.LABELS:
            if label in labels:
                return label
        return labels[0] if labels else ""

    def _related_tables_for_concept(self, concept_node: Dict[str, Any],
                                    relationships: List[Dict[str, Any]]) -> List[str]:
        related = set()
        for rel in relationships:
            if rel["type"] not in {"RELATED_TO", "MAPPED_TO"}:
                continue
            if rel["start"]["label"] == "Table" and rel["end"]["key"] == concept_node["key"]:
                table_name = rel["start"]["properties"].get("name")
                if table_name:
                    related.add(table_name)
            if rel["start"]["key"] == concept_node["key"] and rel["end"]["label"] == "Table":
                table_name = rel["end"]["properties"].get("name")
                if table_name:
                    related.add(table_name)
        return sorted(related)

    def _json_safe(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self._json_safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._json_safe(v) for v in value]
        if isinstance(value, (DateTime, Date, Time, Duration)):
            return str(value)
        if hasattr(value, "iso_format"):
            return value.iso_format()
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return value

    def _neo4j_property_map(self, value: Dict[str, Any]) -> Dict[str, Any]:
        safe = {}
        for key, item in (value or {}).items():
            if item is None:
                safe[key] = None
            elif isinstance(item, (str, int, float, bool)):
                safe[key] = item
            elif isinstance(item, list):
                safe[key] = [
                    i if isinstance(i, (str, int, float, bool)) else json.dumps(i, ensure_ascii=False, default=str)
                    for i in item
                ]
            else:
                safe[key] = json.dumps(item, ensure_ascii=False, default=str)
        return safe

    def clear_knowledge_graph(self, *, expected_preview: dict | None = None) -> Dict[str, Any]:
        """单事务清空图谱，仅在提交成功后返回驱动统计的删除数量。"""
        def clear(tx):
            if expected_preview is not None:
                scope = read_scope(tx, lock=True)
                scope.verify(expected_preview)
                return scope.delete(tx)
            counters = tx.run("MATCH (n) DETACH DELETE n").consume().counters
            return {
                "nodes": counters.nodes_deleted,
                "relationships": counters.relationships_deleted,
            }

        try:
            if self.driver is None or getattr(self.driver, "_closed", False) is True:
                raise ConnectionError("Neo4j 未连接")
            stats = self.execute_write_transaction(clear)
        except GraphConflict as exc:
            return {"nodes": 0, "relationships": 0, "error": str(exc)}
        except Exception as exc:
            error_id = uuid.uuid4().hex[:12]
            logger.error("清除知识图谱失败 ({}) error_id={}", type(exc).__name__, error_id)
            return {
                "nodes": 0,
                "relationships": 0,
                "error": f"图谱清除失败，请提供错误编号 {error_id}",
            }

        logger.info("清除知识图谱完成，删除了 {} 个节点，{} 个关系", stats["nodes"], stats["relationships"])
        return stats

