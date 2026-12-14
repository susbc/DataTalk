"""Text2SQL 血缘上下文构建（方案 §13）。

按用户问题检索局部子图（不把全图谱塞给模型）：
1. 术语切分 → 候选表（search_tables）；
2. 候选表补充注释、数据粒度、分区字段与推荐过滤、字段清单；
3. 推荐 JOIN 键与字段加工口径（血缘表达式，带来源与验证状态）。

输出为纯文本「数仓知识」区块，追加在 schema_info 的 notes 键上，
由提示词模板的 notes 段渲染；每条事实标注 source_type /
confidence / verification_status（§13 要求）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from loguru import logger

from .queries import LineageQueryRepository

# 中文按 2+ 字切词避免单字噪音；英文/数字按非字母切分
_TERM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{2,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

_MAX_CANDIDATE_TABLES = 5
_MAX_LINEAGE_RULES = 15


def extract_terms(question: str) -> List[str]:
    """从用户问题提取检索术语（中英文分词，去重保序）。

    连续中文按二元组切分（整句直接拿去 CONTAINS 匹配几乎必然不命中，
    二元组才能对上表名/注释里的连续片段）。
    """
    seen: List[str] = []

    def add(term: str) -> None:
        if term and term not in seen:
            seen.append(term)

    for m in _TERM_RE.finditer(question or ""):
        term = m.group(0)
        if _CJK_RE.fullmatch(term):
            if len(term) > 2:
                for i in range(len(term) - 1):
                    add(term[i:i + 2])
            else:
                add(term)
        else:
            add(term.lower())
    return seen


class LineageContextBuilder:
    """从 Neo4j 血缘子图组装 Text2SQL 上下文文本。"""

    def __init__(self, neo4j_client):
        self.repo = LineageQueryRepository(neo4j_client)

    def build_notes(self, question: str,
                    extra_table_ids: Optional[List[str]] = None,
                    database_id: Any = None) -> str:
        """按当前知识库构建数仓知识；任何一步失败降级为空串。"""
        try:
            return self._build(question, extra_table_ids or [], database_id)
        except Exception as exc:  # 图谱查询失败绝不阻断生成主链路
            logger.warning("血缘上下文构建失败，跳过 ({})", type(exc).__name__)
            return ""

    def _build(self, question: str, extra_table_ids: List[str],
               database_id: Any = None) -> str:
        terms = extract_terms(question)
        candidates = self.repo.search_tables(
            terms, limit=_MAX_CANDIDATE_TABLES, database_id=database_id)
        # 额外 ID 只用于填补候选空位，仍需在当前库内确认归属。
        known = {row["id"] for row in candidates}
        for tid in extra_table_ids:
            if len(candidates) >= _MAX_CANDIDATE_TABLES:
                break
            if tid not in known:
                row = self._table_row(tid, database_id)
                if row:
                    candidates.append(row)
                known.add(tid)
        if not candidates:
            return ""

        lines: List[str] = []
        for row in candidates[:_MAX_CANDIDATE_TABLES]:
            lines.append(self._render_table(row, database_id))
        return "\n".join(lines)

    def _table_row(self, table_id: str, database_id: Any) -> Optional[Dict[str, Any]]:
        """按完整 ID 取单行表结构（与 search_tables 输出同构）。"""
        try:
            cols = self.repo.table_columns(table_id, database_id=database_id)
            if not cols:
                return None
            return {
                "id": table_id,
                "qualified_name": table_id.removeprefix("table:"),
                "name": table_id.rsplit(".", 1)[-1],
                "comment": None, "data_grain": None,
                "partition_keys": [c["name"] for c in cols
                                   if c.get("is_partition_key")],
                "_columns": cols,
            }
        except Exception:
            return None

    def _render_table(self, row: Dict[str, Any], database_id: Any) -> str:
        name = row.get("name") or str(row.get("qualified_name", ""))
        head = f"### 表 {name}"
        if row.get("comment"):
            head += f"（{row['comment']}）"
        parts = [head]

        if row.get("data_grain"):
            parts.append(f"- 数据粒度：{row['data_grain']}"
                         f" [source_type=CATALOG, confidence=1.0, verification=PENDING]")

        partition_keys = row.get("partition_keys") or []
        if partition_keys:
            parts.append(
                f"- 分区字段：{', '.join(partition_keys)}"
                f"（查询时务必带分区过滤，如 dt='yyyy-MM-dd'）"
                f" [source_type=CATALOG, confidence=1.0, verification=PENDING]")

        columns = row.get("_columns") or self.repo.table_columns(row["id"], database_id=database_id)
        pk = [c["name"] for c in columns if c.get("is_primary_key")]
        if pk:
            parts.append(f"- 主键：{', '.join(pk)}")

        join_keys = self.repo.table_join_keys(row["id"], database_id=database_id)
        if join_keys:
            keys = "、".join(f"{k['name']}（{k['usage_count']} 次关联）"
                            for k in join_keys[:3])
            parts.append(f"- 推荐 JOIN 键：{keys}"
                         f" [source_type=SQL_PARSE, confidence=1.0, verification=PENDING]")

        rules = self.repo.column_lineage_for_table(
            row["id"], limit=_MAX_LINEAGE_RULES, database_id=database_id)
        if rules:
            parts.append("- 字段加工口径：")
            seen = set()
            for r in rules:
                expr = (r.get("expression") or "").strip()
                if not expr or expr in seen:
                    continue
                seen.add(expr)
                parts.append(
                    f"  - {expr} ⇒ {r['target_name']}"
                    f" [{r['relation_type']}, confidence={r['confidence']}, "
                    f"verification={r['verification_status'] or 'PENDING'}]")
        return "\n".join(parts)
