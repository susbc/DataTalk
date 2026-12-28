"""从本轮请求拆出 SQL 和转换指令，保留用户输入的标识符、字面量及大小写。"""
from __future__ import annotations

import re

from .dialect_registry import DEFAULT_DIALECT_REGISTRY


_DIALECT_NAME = (
    r"(?<![a-z0-9_])(?:spark(?:[ _-]?sql)?|hive|mysql|mariadb|starrocks|sr|"
    r"postgres(?:ql)?|pg|oracle|sqlite|sqlserver)(?![a-z0-9_])"
)
_TO = r"(?:转换(?:成|为|到)?|转[成到为]?|\b(?:to|into)\b|->|→)"
_DIALECT = re.compile(rf"(?P<to>{_TO}\s*)?(?P<name>{_DIALECT_NAME})", re.I)
_TRAILING_CONVERSION = re.compile(
    rf"(?:从\s*{_DIALECT_NAME}\s*|\bfrom\s+{_DIALECT_NAME}\s+(?=to\b|into\b))?"
    rf"{_TO}\s*{_DIALECT_NAME}(?:\s*(?:方言|SQL))?[？?。！!.\s]*$",
    re.I,
)
_FENCE = re.compile(rf"```({_DIALECT_NAME}|sql)?\s*(.*?)```", re.I | re.S)
_SQL_START = re.compile(
    r"(?<![a-z0-9_])(?:SELECT|INSERT|UPDATE|DELETE|CREATE|"
    r"WITH(?=\s+(?:RECURSIVE\s+)?[^\s(]+\s*(?:\([^)]*\)\s*)?AS\s*\())"
    r"(?![a-z0-9_])(?=\s*\S)",
    re.I,
)


def split_sql_request(text: str) -> tuple[str | None, str]:
    """返回 SQL 和其余指令。没有 SQL 时允许继承，多个代码块时用空串要求澄清。"""
    text = (text or "").strip()
    blocks = [m for m in _FENCE.finditer(text) if m[1] or _SQL_START.search(m[2])]
    if blocks:
        statement = blocks[0][2].strip() if len(blocks) == 1 else ""
        instruction = _FENCE.sub(" ", text)
        tag = blocks[0][1]
        if tag and tag.lower() != "sql":
            instruction += f" {tag}"
        return statement, instruction
    start = _SQL_START.search(text)
    if not start:
        return None, text
    # “把 SELECT ... 从 MySQL 转为 Hive”里的方向说明不能作为 SQL 的一部分。
    suffix = _TRAILING_CONVERSION.search(text, start.end())
    end = suffix.start() if suffix else len(text)
    return text[start.start():end].strip(), f"{text[:start.start()]} {text[end:]}"


def conversion_dialects(instruction: str) -> tuple[str | None, str | None]:
    """优先识别明确的目标标记，其次按用户提及顺序解析源、目标。"""
    names = []
    target = None
    for match in _DIALECT.finditer(instruction):
        raw = match["name"].lower()
        name = raw if raw == "sqlserver" else DEFAULT_DIALECT_REGISTRY.normalize(raw)
        names.append(name)
        if match["to"]:
            target = len(names) - 1
    if target is not None:
        source = next((n for i, n in enumerate(names) if i != target), None)
        return source, names[target]
    if len(names) >= 2:
        return names[0], names[1]
    if names and re.search(rf"{_DIALECT_NAME}.*{_TO}", instruction, re.I):
        return names[0], None
    return None, names[0] if names else None
