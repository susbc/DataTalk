"""页面预告和模型调用共用的处理范围。"""
from collections import Counter

from ..models import SchemaExtractResult, TableIR

CONCEPT_COLUMNS = 5
RELATION_COLUMNS = 10


def concept_tables(result: SchemaExtractResult) -> dict[str, TableIR]:
    # 两个提示词都只使用裸表名，重名表不能可靠映射回原始数据库。
    counts = Counter(t.name for t in result.tables)
    return {t.name: t for t in result.tables if counts[t.name] == 1}


def relation_tables(result: SchemaExtractResult, *, supplemental=False) -> dict[str, TableIR]:
    # 已有规则关系就保留，单表库无可推断的同库关系。
    if result.relationships and not supplemental:
        return {}
    tables = concept_tables(result)
    counts = Counter((t.database, t.database_id) for t in tables.values())
    return {n: t for n, t in tables.items() if counts[t.database, t.database_id] >= 2}
