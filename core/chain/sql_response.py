"""从模型回复中区分草稿、最终 SQL 和信息不足标记。"""

from __future__ import annotations

import re

_SQL_START = re.compile(r"^[ \t]*(?:SELECT|WITH|INSERT|UPDATE|DELETE|CREATE)\b", re.I | re.M)
_SQL_LABEL = re.compile(r"^[ \t]*SQL[ \t]*[:：][ \t]*", re.I | re.M)
_INSUFFICIENT = re.compile(r"""^[ \t]*["']?INSUFFICIENT_INFO\b""", re.I | re.M)
_DRAFT = re.compile(r"<(think|thinking)>(.*?)</\1>", re.I | re.S)
_DRAFT_TAG = re.compile(r"</?(?:think|thinking)>", re.I)
_SQL_BLOCK = re.compile(r"<sql>(.*?)</sql>", re.I | re.S)
_WRAPPER = re.compile(r"</?sql>|```", re.I)
_FENCE = re.compile(r"```([a-z0-9_-]*)[ \t]*\r?\n?(.*?)```", re.I | re.S)
_SQL_LANGUAGES = {
    "",
    "sql",
    "sqlite",
    "mysql",
    "postgresql",
    "postgres",
    "oracle",
    "tsql",
    "hive",
    "spark",
    "sparksql",
    "plsql",
    "sqlserver",
    "bigquery",
    "clickhouse",
}


def extract_thinking(text: str) -> str | None:
    """只提取回复开头的草稿，SQL 字面量中的标签属于查询数据。"""
    match = _DRAFT.match(text.lstrip()) if isinstance(text, str) else None
    return match.group(2).strip() if match else None


def _ambiguous_outside(text: str) -> bool:
    """包装之外的第二个候选或信息不足标记不能被代码块覆盖。"""
    outside = _SQL_LABEL.sub("", text)
    return any(pattern.search(outside) for pattern in (_WRAPPER, _DRAFT_TAG, _SQL_START, _INSUFFICIENT))


def _single_candidate(text: str) -> str | None:
    sql = text.strip().rstrip(";").rstrip()
    if ";" in sql:
        # 方言校验交给后续执行链；字符串、引号标识符及注释中的分号都属于数据。
        import sqlparse

        if len(sqlparse.split(sql)) > 1:
            return None
    return sql or None


def extract_sql(text: str) -> str | None:
    """只接受一个明确候选，后续语法、范围和只读校验仍由执行链负责。"""
    if not isinstance(text, str):
        return None
    answer = text.strip()
    while draft := _DRAFT.match(answer):
        answer = answer[draft.end() :].lstrip()
    # 纯 SQL 中的标签和状态字符串可能只是数据，不能当作模型控制标记。
    if _SQL_START.match(answer):
        if re.search(r"^[ \t]*(?:</?sql>|```)", answer, re.I | re.M):
            return None
        return _single_candidate(answer)

    wrapper = _WRAPPER.search(answer)
    if wrapper and wrapper.group() != "```":
        tagged = _SQL_BLOCK.findall(answer)
        outside = _SQL_BLOCK.sub("", answer)
        if len(tagged) != 1 or _ambiguous_outside(outside):
            return None
        answer = tagged[0].strip()

    if "```" in answer and not _SQL_START.match(answer):
        blocks = _FENCE.findall(answer)
        outside = _FENCE.sub("", answer)
        if _ambiguous_outside(outside):
            return None
        candidates = [
            body.strip() for language, body in blocks if language.lower() in _SQL_LANGUAGES
        ]
        if len(candidates) != 1:
            return None
        answer = candidates[0]

    if not _SQL_START.match(answer) and _DRAFT_TAG.search(answer):
        return None
    if _INSUFFICIENT.match(answer):
        return "INSUFFICIENT_INFO"
    if not wrapper:
        answer = re.sub(r"^SQL\s*[:：]\s*", "", answer, flags=re.I)
        match = _SQL_START.search(answer)
        if not match:
            return None
        answer = answer[match.start() :]
    return _single_candidate(answer)
