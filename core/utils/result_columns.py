"""保留查询投影顺序，并让同名列可以安全写入字典和 CSV。"""
from collections.abc import Iterable


def unique_column_names(columns: Iterable[str]) -> list[str]:
    """为同名列追加数字，预留查询中已有的名字（如 id、id、id_2）。"""
    names = list(columns)
    reserved = set(names)
    next_suffix: dict[str, int] = {}
    for index, name in enumerate(names):
        if name not in next_suffix:
            next_suffix[name] = 2
            continue
        suffix = next_suffix[name]
        while f"{name}_{suffix}" in reserved:
            suffix += 1
        names[index] = f"{name}_{suffix}"
        next_suffix[name] = suffix + 1
    return names
