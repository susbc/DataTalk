"""DDL 模型生成的业务概念名称全图唯一。写前在同一事务锁定名称并核实归属。"""
from collections import defaultdict
from uuid import uuid4

from core.database_id import same_database_id
from core.knowledge.graph_scope import GraphConflict

from .models import SchemaExtractResult


_CONFLICT = "同名业务概念的来源或关联表不一致，本批已回滚。请关闭 AI 增强后重试。"

# 先占用新名称，避免单独 MATCH 预检与稍后 MERGE 之间被其他窗口抢占。
# 临时随机标记只用于区分本事务创建的节点，不能把旧的孤立节点视为可认领。
_RESERVE = """
    UNWIND $refs AS ref
    WITH ref ORDER BY ref.name
    MERGE (c:BusinessConcept {name: ref.name})
    ON CREATE SET c.source = 'ddl_ai', c.ddl_owner_id = ref.database_id, c.ddl_claim = $claim
    ON MATCH SET c.name = c.name
    WITH c, coalesce(c.ddl_claim = $claim, false) AS created
    WHERE created OR c.ddl_claim IS NULL
    REMOVE c.ddl_claim
    RETURN c.name AS name, created, c.source AS source, c.ddl_owner_id AS owner,
           size(labels(c)) = 1 AND NOT coalesce(c.snapshot_managed, false)
               AND c.data_source_id IS NULL AND c.datasource IS NULL AND c.database_id IS NULL AS exclusive,
           c.mapped_tables AS tables,
           size([(c)--() | 1]) AS edge_count,
           [(c)-[:MAPPED_TO]->(t:Table)<-[:HAS_TABLE|CONTAINS]-(d:Database)
             | [t.name, t.database_id, d.database_id]] AS mappings
"""


def _verify_owner(row: dict, owner: str | int, tables: list[str]) -> None:
    if (row["source"] != "ddl_ai" or not row["exclusive"]
            or not same_database_id(row["owner"], owner)):
        raise GraphConflict(_CONFLICT)
    if row["created"]:
        return
    # 旧概念必须只有目标表映射，实际边、表属性和库成员关系都要与本次一致。
    if (not isinstance(row["tables"], list) or not all(isinstance(name, str) for name in row["tables"])
            or sorted(row["tables"]) != sorted(tables)
            or row["edge_count"] != len(tables) or len(row["mappings"]) != len(tables)):
        raise GraphConflict(_CONFLICT)
    mapped = set()
    for table, table_id, database_id in row["mappings"]:
        if not same_database_id(table_id, owner) or not same_database_id(database_id, owner):
            raise GraphConflict(_CONFLICT)
        mapped.add(table)
    if mapped != set(tables):
        raise GraphConflict(_CONFLICT)


def reserve_ddl_concepts(client, result: SchemaExtractResult) -> None:
    """仅在 DDL 增强成功且已绑定持久 ID 后调用，result 是事务内的深拷贝。"""
    if not result.concepts:
        return
    table_ids = defaultdict(list)
    for table in result.tables:
        table_ids[table.name].append(table.database_id)
    owners, concepts = {}, {}
    for concept in result.concepts:
        if len(concept.mapped_tables) != 1:
            raise GraphConflict(_CONFLICT)
        ids = table_ids[concept.mapped_tables[0]]
        if len(ids) != 1 or ids[0] is None:
            raise GraphConflict(_CONFLICT)
        name = concept.name
        if name in concepts:
            if not same_database_id(owners[name], ids[0]):
                raise GraphConflict(_CONFLICT)
            # 同一库内多张表生成同名概念时保留全部标签和映射，避免后者覆盖前者。
            current = concepts[name]
            current.tags = list(dict.fromkeys(current.tags + concept.tags))
            current.mapped_tables.extend(concept.mapped_tables)
        else:
            concepts[name] = concept
            owners[name] = ids[0]
    refs = [{"name": name, "database_id": key} for name, key in owners.items()]
    rows = client.execute_query(_RESERVE, {"refs": refs, "claim": uuid4().hex}, raise_on_error=True)
    if len(rows) != len(refs) or {row["name"] for row in rows} != set(owners):
        raise GraphConflict(_CONFLICT)
    for row in rows:
        name = row["name"]
        _verify_owner(row, owners[name], concepts[name].mapped_tables)
    result.concepts = list(concepts.values())
