"""
关系推断器
"""
from typing import List
from loguru import logger

from ..extractors.base import BaseExtractor
from ..models import SchemaExtractResult, RelationshipIR
from .scope import RELATION_COLUMNS, concept_tables, relation_tables
from core.llm_factory import create_llm


PROMPT = """分析以下数据库表结构，推断表之间的主外键关系。

表结构：
{schema_info}

以 JSON 数组输出：[{{"from_table": "表 A", "from_column": "字段", "to_table": "表 B", "to_column": "id"}}]
"""


class RelationInferencer:
    def __init__(self, llm_provider: str = "openai", model: str = "gpt-4", **kwargs):
        self.llm = create_llm(provider=llm_provider, model=model, **kwargs)

    def infer(self, result: SchemaExtractResult, *, strict=False) -> List[RelationshipIR]:
        if len(result.tables) < 2:
            return result.relationships

        if result.relationships:
            return result.relationships

        # 模型只返回裸表名。重名表不能安全地解析，交由显式映射处理。
        tables = relation_tables(result) if strict else concept_tables(result)
        if not tables:
            return []
        schema_info = "\n".join([
            f"- {t.name}: {[c.name + ('[PK]' if c.is_primary_key else '') for c in t.columns[:RELATION_COLUMNS]]}"
            for t in tables.values()
        ])
        prompt = PROMPT.format(schema_info=schema_info)

        try:
            if hasattr(self.llm, 'invoke'):
                response = self.llm.invoke(prompt)
                content = response.content if hasattr(response, 'content') else str(response)
            else:
                content = str(self.llm(prompt))

            import json
            import re
            json_match = re.search(r'\[.*\]', content, re.DOTALL)
            data = json.loads(json_match.group() if json_match else content)
            if not isinstance(data, list):
                raise ValueError

            relationships = []
            seen = set()
            for row in data:
                left = tables.get(row.get("from_table"))
                right = tables.get(row.get("to_table"))
                if not left or not right or left is right:
                    continue
                if (left.database, left.database_id) != (right.database, right.database_id):
                    continue
                source, target = row.get("from_column"), row.get("to_column")
                key = (left.name, source, right.name, target)
                limit = RELATION_COLUMNS if strict else None
                if (key in seen or source not in {c.name for c in left.columns[:limit]}
                        or target not in {c.name for c in right.columns[:limit]}):
                    continue
                seen.add(key)
                relationships.append(RelationshipIR(
                    from_database=left.database, from_database_id=left.database_id,
                    from_table=left.name, from_column=source,
                    to_database=right.database, to_database_id=right.database_id,
                    to_table=right.name, to_column=target,
                ))
            if strict and len(relationships) != len(data):
                raise ValueError
            return relationships

        except Exception:
            if strict:
                raise ValueError("模型推断关系失败") from None
            logger.warning("模型推断关系失败")
            return BaseExtractor._infer_relationships_from_schema(result)


def infer_relationships(result: SchemaExtractResult, *, strict=False, **kwargs) -> List[RelationshipIR]:
    inferencer = RelationInferencer(**kwargs)
    return inferencer.infer(result, strict=strict)
