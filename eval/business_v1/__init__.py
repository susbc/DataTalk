"""本机业务验收集。模型端只接收问句，参考答案保留在评分端。"""

from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SEED = ROOT / "data/seed_business.sql"
GROUPS = {"A": "accounts", "T": "flows", "D": "warehouse"}


def digest(file: Path) -> str:
    return sha256(file.read_bytes()).hexdigest()


def dialect(case_id: str) -> str:
    return "hive" if case_id.startswith("D") else "mysql"


def load_cases():
    """校验固定输入，任何题目或数据变更都必须显式更新评测版本。"""
    import json

    locked = json.loads((HERE / "manifest.json").read_text())
    for name, expected in locked["sha256"].items():
        if digest(ROOT / name) != expected:
            raise ValueError(f"验收输入已变化，请核对版本 {name}")
    cases = []
    for prefix, name in GROUPS.items():
        group = json.loads((HERE / (name + ".json")).read_text())
        if [c["id"] for c in group] != [f"{prefix}{i:02}" for i in range(1, 41)]:
            raise ValueError(f"题号异常 {prefix}")
        cases.extend(group)
    return cases
