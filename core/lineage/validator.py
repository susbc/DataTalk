"""血缘 JSON 校验器（方案 §9.3）。

pydantic 保证结构与枚举合法（结构校验），本模块补两类机器校验：

- 引用完整性：血缘/依赖的端点节点必须存在；layer_id / domain_id 必须
  存在或为 UNKNOWN 系列（§9.3 引用校验）；
- ID 唯一性：同集合内 ID 不得重复。

校验结果不抛异常，返回 {errors, warnings} 供 CLI/UI 展示与导入门禁。
"""
from __future__ import annotations

from typing import Any, Dict, List

from .models import LineageDocument

# 分层/业务域允许缺失时的显式占位（§5.3 未命中标记 UNKNOWN）
_UNKNOWN_LAYER_PREFIXES = ("layer:UNKNOWN", "layer:unknown", "UNKNOWN")
_UNKNOWN_DOMAIN_PREFIXES = ("domain:UNKNOWN", "domain:unknown", "UNKNOWN")


class LineageValidator:
    """标准血缘 JSON 的引用与 ID 唯一性校验。"""

    def validate(self, doc: LineageDocument) -> Dict[str, List[str]]:
        errors: List[str] = []
        warnings: List[str] = []

        self._check_id_uniqueness(doc, errors)
        self._check_references(doc, errors)

        # 语义级提醒（§9.3：类型不兼容先 Warning，合法 CAST 可能存在）
        column_idx = doc.column_index()
        for edge in doc.column_lineage:
            for sid in edge.source_column_ids:
                src = column_idx.get(sid)
                tgt = column_idx.get(edge.target_column_id)
                if src and tgt and src.data_type and tgt.data_type:
                    if src.data_type.split("(")[0].upper() != \
                            tgt.data_type.split("(")[0].upper():
                        warnings.append(
                            f"字段类型不一致（可能合法 CAST）："
                            f"{src.name} {src.data_type} -> "
                            f"{tgt.name} {tgt.data_type}（{edge.id}）"
                        )
        return {"errors": errors, "warnings": warnings}

    # ---------- ID 唯一性 ----------

    @staticmethod
    def _iter_named_collections(doc: LineageDocument):
        yield "layers", [n.id for n in doc.layers]
        yield "domains", [n.id for n in doc.domains]
        yield "databases", [n.id for n in doc.databases]
        yield "tables", [n.id for n in doc.tables]
        yield "processes", [n.id for n in doc.processes]
        yield "sql_versions", [n.id for n in doc.sql_versions]
        yield "table_lineage", [e.id for e in doc.table_lineage]
        yield "column_lineage", [e.id for e in doc.column_lineage]
        yield "dependency_lineage", [e.id for e in doc.dependency_lineage]

    def _check_id_uniqueness(self, doc: LineageDocument,
                             errors: List[str]) -> None:
        for name, ids in self._iter_named_collections(doc):
            seen = set()
            for i in ids:
                if i in seen:
                    errors.append(f"{name} 内 ID 重复：{i}")
                seen.add(i)
        # 字段 ID 跨表唯一（同名不同表是不同字段，§3.4）
        col_ids = [c.id for t in doc.tables for c in t.columns]
        seen = set()
        for i in col_ids:
            if i in seen:
                errors.append(f"columns 内 ID 重复：{i}")
            seen.add(i)

    # ---------- 引用完整性 ----------

    def _check_references(self, doc: LineageDocument, errors: List[str]) -> None:
        table_ids = set(doc.table_index())
        column_ids = set(doc.column_index())
        process_ids = set(doc.process_index())
        sql_ids = set(doc.sql_version_index())
        layer_ids = {n.id for n in doc.layers}
        domain_ids = {n.id for n in doc.domains}

        for t in doc.tables:
            if (t.layer_id and not self._is_unknown(t.layer_id, _UNKNOWN_LAYER_PREFIXES)
                    and t.layer_id not in layer_ids):
                errors.append(f"表 {t.id} 引用了不存在的 layer：{t.layer_id}")
            if (t.domain_id and not self._is_unknown(t.domain_id, _UNKNOWN_DOMAIN_PREFIXES)
                    and t.domain_id not in domain_ids):
                errors.append(f"表 {t.id} 引用了不存在的 domain：{t.domain_id}")
            for pk in t.partition_keys:
                if pk not in {c.name for c in t.columns}:
                    errors.append(f"表 {t.id} 的 partition_key {pk} 不在字段列表中")

        for t in doc.tables:
            for c in t.columns:
                if c.id not in column_ids:  # 由构造保证，防御性
                    errors.append(f"字段 {c.id} 未登记")

        for e in doc.table_lineage:
            if e.source_table_id not in table_ids:
                errors.append(f"表级血缘 {e.id} 的源表不存在：{e.source_table_id}")
            if e.target_table_id not in table_ids:
                errors.append(f"表级血缘 {e.id} 的目标表不存在：{e.target_table_id}")
            self._check_edge_refs(e, process_ids, sql_ids, errors)

        for e in doc.column_lineage:
            if e.target_column_id not in column_ids:
                errors.append(
                    f"字段血缘 {e.id} 的目标字段不存在：{e.target_column_id}")
            for sid in e.source_column_ids:
                if sid not in column_ids:
                    errors.append(f"字段血缘 {e.id} 的源字段不存在：{sid}")
            self._check_edge_refs(e, process_ids, sql_ids, errors)

        for e in doc.dependency_lineage:
            if e.source_column_id not in column_ids:
                errors.append(
                    f"依赖 {e.id} 的源字段不存在：{e.source_column_id}")
            if e.target_table_id not in table_ids:
                errors.append(
                    f"依赖 {e.id} 的目标表不存在：{e.target_table_id}")
            self._check_edge_refs(e, process_ids, sql_ids, errors)

        for s in doc.sql_versions:
            if s.process_id not in process_ids:
                errors.append(
                    f"SQL 版本 {s.id} 引用了不存在的 process：{s.process_id}")

    @staticmethod
    def _check_edge_refs(edge, process_ids: set, sql_ids: set,
                         errors: List[str]) -> None:
        pid = getattr(edge, "process_id", None)
        sid = getattr(edge, "sql_version_id", None)
        if pid is not None and pid not in process_ids:
            errors.append(f"{edge.id} 引用了不存在的 process：{pid}")
        if sid is not None and sid not in sql_ids:
            errors.append(f"{edge.id} 引用了不存在的 sql_version：{sid}")

    @staticmethod
    def _is_unknown(value: str, prefixes) -> bool:
        return any(value.startswith(p) for p in prefixes)


def validate_document(data: Dict[str, Any]) -> Dict[str, List[str]]:
    """一步式入口：原始 dict → pydantic 结构错误 + 引用/唯一性错误。"""
    try:
        doc = LineageDocument.from_dict(data)
    except Exception as exc:  # pydantic ValidationError 统一转文案
        return {"errors": [f"JSON 结构不合法：{exc}"], "warnings": []}
    result = LineageValidator().validate(doc)
    return result
