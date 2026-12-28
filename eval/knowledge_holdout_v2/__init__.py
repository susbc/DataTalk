"""独立冻结的第二批保留集。生成端只调用 load_questions，评分端调用 load_cases。"""

import json
from pathlib import Path

from eval import business_v1

HERE = Path(__file__).resolve().parent
IDS = tuple(f"{prefix}J{i:02d}" for prefix in "ATD" for i in range(1, 7))
MANIFEST_SHA256 = "19f742f20a3a7dd7c29c5aa6ea1f750cbccd0db546f34e5af4a96998229b1847"


def _manifest():
    path = HERE / "manifest.json"
    if business_v1.digest(path) != MANIFEST_SHA256:
        raise ValueError("保留集清单已变化")
    return json.loads(path.read_text(encoding="utf-8"))


def _read(name):
    manifest = _manifest()
    path = HERE / name
    if business_v1.digest(path) != manifest["sha256"][name]:
        raise ValueError(f"保留集文件已变化 {name}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_questions():
    """本入口不加载参考答案、对照题或评分器。"""
    rows = _read("questions.json")
    if tuple(row["id"] for row in rows) != IDS or any(
        set(row) != {"id", "question"} or not row["question"].strip() for row in rows
    ):
        raise ValueError("保留集问句或顺序异常")
    return rows


def load_cases():
    """只供评分使用，字段及顺序兼容 eval.business_v1.score.score。"""
    manifest = _manifest()
    for name in ("manifest.json", "score.py"):
        if business_v1.digest(business_v1.HERE / name) != manifest["sha256"]["business_v1/" + name]:
            raise ValueError("评分协议已变化")
    business_v1.load_cases()  # 验证共享的两套内存数据输入。
    answers = _read("references.json")
    if tuple(answers) != IDS or any(
        type(ordered) is not bool or not sql.strip() for ordered, sql in answers.values()
    ):
        raise ValueError("保留集参考答案异常")
    return [
        dict(row, reference=answers[row["id"]][1], ordered=answers[row["id"]][0])
        for row in load_questions()
    ]
