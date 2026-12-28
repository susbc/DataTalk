"""从版本固定的业务验收集生成仅含问题和期望表的本地检索题集。

在项目根目录运行 python -m scripts.build_knowledge_questions。
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

from core.sql.validator import query_table_parts
from eval.business_v1 import GROUPS, dialect, load_cases


def build():
    buffers = {name: io.StringIO(newline="") for name in GROUPS.values()}
    writers = {name: csv.writer(out, lineterminator="\n") for name, out in buffers.items()}
    for writer in writers.values():
        writer.writerow(("question", "expected_tables", "expected_joins", "generated_sql"))
    for row in load_cases():
        key = row["id"]
        tables = sorted({parts[-1] for parts in query_table_parts(row["reference"], dialect(key))})
        if not 1 <= len(tables) <= 5 or not all(name.isidentifier() for name in tables):
            raise ValueError(f"题目 {key} 的期望表不符合单库评估格式")
        if row["question"].lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
            raise ValueError(f"题目 {key} 含电子表格公式前缀")
        writers[GROUPS[key[0]]].writerow((row["question"], "|".join(tables), "", ""))
    return {name: stream.getvalue().encode("utf-8-sig") for name, stream in buffers.items()}


if __name__ == "__main__":
    assets = Path(__file__).resolve().parents[1] / "assets" / "knowledge_questions"
    assets.mkdir(exist_ok=True)
    for group, data in build().items():
        (assets / f"{group}.csv").write_bytes(data)
