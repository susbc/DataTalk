"""打包应用的 DATA_DIR/.env 合并写入。开发态的保存由模型配置页限制为会话内。"""

from __future__ import annotations

import re
from io import StringIO
from pathlib import Path

from dotenv.parser import parse_stream

import config
from core.utils.local_config import replace_private_text, settings_update


def _assignment(key: str, value: str) -> str:
    # python-dotenv 在解析引号后仍会展开变量，不能让字面值在重启时悄悄改变。
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ValueError("配置键名无效")
    if re.search(r"[\r\n\x00]|\$\{", value):
        raise ValueError("配置值不能包含换行、空字符或变量引用")
    if value != value.strip() or re.search(r"""^['"]|\s#""", value):
        value = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return f"{key}={value}"


def write_env_config(updates: dict) -> None:
    """按 dotenv 的完整赋值合并，保留无关键、空行和多行值。重复键全部替换。"""
    if not updates:
        return
    path = Path(config.DATA_DIR) / ".env"
    values = {str(key): _assignment(str(key), str(value)) for key, value in updates.items()}
    with settings_update(path):
        original = path.read_bytes().decode("utf-8") if path.exists() else ""
        newline = "\r\n" if "\r\n" in original else "\n"
        merged = []
        seen = set()
        for entry in parse_stream(StringIO(original)):
            if entry.error:
                raise ValueError("原有配置无法解析，未覆盖文件")
            raw = entry.original.string
            if entry.key not in values:
                merged.append(raw)
                continue
            # parse_stream 会把键前的空行归入这一条记录。
            padding = raw[: len(raw) - len(raw.lstrip())]
            merged.append(padding + values[entry.key] + newline)
            seen.add(entry.key)
        if merged and not merged[-1].endswith(("\r", "\n")):
            merged.append(newline)
        merged.extend(line + newline for key, line in values.items() if key not in seen)
        content = "".join(merged)
        parsed = {entry.key: entry.value for entry in parse_stream(StringIO(content))}
        if any(parsed.get(str(key)) != str(value) for key, value in updates.items()):
            raise ValueError("配置值无法完整保存，未覆盖文件")
        replace_private_text(path, content)
