"""在 SQLite 的 TEXT 列中保留知识库 ID 的原始类型。"""


def same_database_id(left: object, right: object) -> bool:
    """图谱区分 0 与 "0"，同时不能让 Python 的 False 或 0.0 冒充整数。"""
    return (left is None and right is None) or (
        type(left) in (str, int) and type(left) is type(right) and left == right
    )


def database_id_type(value: str | int | None) -> str | None:
    """与 SQLite json_type 的返回值一致，便于校验原始消息。"""
    if value is None:
        return None
    if type(value) is int:
        return "integer"
    if type(value) is str:
        return "text"
    raise ValueError("数据库 ID 必须是整数或字符串")


def decode_database_id(value: str | None, kind: str | None) -> str | int | None:
    """未知类型或损坏的标识不能用于自动选库。"""
    if kind == "text" and isinstance(value, str):
        return value
    if kind == "integer" and value is not None:
        try:
            number = int(value)
        except (ValueError, TypeError):
            return None
        if str(number) == value:
            return number
    return None
