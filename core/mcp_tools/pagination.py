"""受限、可校验的游标分页；游标不是权限凭证。"""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from .errors import INVALID_CURSOR, ToolFailure

MAX_PAGE_SIZE = 50
DEFAULT_PAGE_SIZE = 20


def _fingerprint(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _prefix_fingerprint(items: list[Any], offset: int) -> str:
    # 字段搜索只会预取下一条。核对已返回的前缀和这条边界记录，排除每次读取都会更新的观测时间。
    prefix = []
    for item in items[:offset + 1]:
        if isinstance(item, dict) and isinstance(item.get("source_info"), dict):
            stable = {key: value for key, value in item["source_info"].items() if key != "updated_at"}
            item = {**item, "source_info": stable}
        prefix.append(item)
    return _fingerprint(prefix)


def decode_cursor(cursor: str | None, query: Any, *, items: list[Any] | None = None) -> int:
    if cursor is None:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii") + b"===")
        payload = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("v") != 1
            or payload.get("q") != _fingerprint(query)
            or type(payload.get("offset")) is not int
            or not 0 <= payload["offset"] <= 1_000_000
            or (items is not None and (
                payload["offset"] >= len(items)
                or payload.get("prefix") != _prefix_fingerprint(items, payload["offset"])
            ))
        ):
            raise ValueError
        return payload["offset"]
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        raise ToolFailure(INVALID_CURSOR, "分页游标无效或查询条件已变化") from None


def encode_cursor(offset: int, query: Any, *, items: list[Any] | None = None) -> str:
    payload = {"v": 1, "offset": offset, "q": _fingerprint(query)}
    if items is not None:
        payload["prefix"] = _prefix_fingerprint(items, offset)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def paginate(items: list[Any], arguments: dict[str, Any], query: Any) -> tuple[list[Any], dict[str, Any]]:
    page_size = arguments.get("page_size", DEFAULT_PAGE_SIZE)
    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ToolFailure(INVALID_CURSOR, f"page_size 必须为 1～{MAX_PAGE_SIZE}")
    offset = decode_cursor(arguments.get("cursor"), query, items=items)
    selected = items[offset:offset + page_size]
    next_offset = offset + len(selected)
    has_more = next_offset < len(items)
    page = {
        "page_size": page_size,
        "offset": offset,
        "returned": len(selected),
        "total": len(items),
        "has_more": has_more,
        "next_cursor": encode_cursor(next_offset, query, items=items) if has_more else None,
    }
    return selected, page
