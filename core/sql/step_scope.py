"""按出现顺序绑定显式输出，并确保每条必要限制只消耗一次。"""

from __future__ import annotations

import re


def consume(text, pattern, *, optional=False, keep_offsets=False):
    matches = re.finditer(pattern, text, re.I)
    match = next(matches, None)
    if not match and optional:
        return text, None
    if not match or not match[0] or next(matches, None):
        raise ValueError("限定缺失、重复或作用域不明确")
    # 保留分隔符，不能在消耗条件后把两边不相邻的语义片段拼在一起。
    gap = "," * (len(match[0]) if keep_offsets else 1)
    return text[: match.start()] + gap + text[match.end() :], match


def finish(text, connectors, *terms):
    if re.sub("|".join((*terms, connectors)), "", text, flags=re.I):
        raise ValueError("仍有无法归属的条件或投影")


def bind_columns(items, labels, required):
    names = []
    for item in items:
        matches = [k for k, pat in labels.items() if re.fullmatch(pat, item, re.I)]
        if len(matches) != 1 or matches[0] in names:
            raise ValueError("列名有歧义、重复或无法识别")
        names.append(matches[0])
    if not set(required) <= set(names):
        raise ValueError("缺少输出列")
    return tuple(names)


def project(names, expressions):
    return {name: expressions[name] for name in names}
