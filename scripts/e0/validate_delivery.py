"""Final E0 artifact, safety and evidence consistency checks."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "docs/e0/delivery-validation-results.json"
REQUIRED = [
    "改造方案.md", "docs/e0/engineering-baseline.md", "docs/e0/dependency-compatibility.md",
    "docs/e0/contract-design.md", "docs/e0/router-evaluation.md",
    "docs/e0/postgresql-design.md", "docs/e0/postgresql-core-ddl.sql",
    "docs/e0/checkpoint-schema.md", "docs/e0/checkpoint-postgres-schema-inventory.json",
    "docs/e0/identity-authorization-lifecycle.md", "docs/e0/failure-window-matrix.md",
    "docs/e0/e0-delivery-report.md", "docs/e0/contract-validation-results.json",
    "docs/e0/router-evaluation-results.json", "docs/e0/postgresql-ddl-validation-results.json",
    "docs/e0/failure-window-validation-results.json", "docs/e0/candidate-dependency-validation.json",
    "logs/e0/pytest-baseline.log", "logs/e0/pytest-final-main.log", "logs/e0/compat-pytest.log",
]


def run_validation() -> dict:
    checks: list[dict] = []

    def record(name: str, passed: bool, detail: object = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    missing = [path for path in REQUIRED if not (ROOT / path).is_file()]
    record("required_deliverables_exist", not missing, missing)

    json_errors = []
    for base in ("docs/e0", "contracts", "eval/e0"):
        for path in (ROOT / base).glob("**/*.json"):
            try:
                json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                json_errors.append({"file": str(path.relative_to(ROOT)), "error": str(exc)})
    record("all_json_artifacts_parse", not json_errors, json_errors)

    for filename in (
        "contract-validation-results.json", "postgresql-ddl-validation-results.json",
        "failure-window-validation-results.json", "checkpoint-postgres-schema-inventory.json",
    ):
        result = json.loads((ROOT / "docs/e0" / filename).read_text(encoding="utf-8"))
        record(f"passed:{filename}", result.get("passed") is True)

    candidate = json.loads((ROOT / "docs/e0/candidate-dependency-validation.json").read_text(encoding="utf-8"))
    record("candidate_imports_pass", candidate["import_passed"] is True)
    record("candidate_pip_check_passes", candidate["pip_check"]["passed"] is True)
    checkpoint = json.loads((ROOT / "docs/e0/checkpoint-postgres-schema-inventory.json").read_text(encoding="utf-8"))
    record("checkpoint_inventory_matches_candidate",
           checkpoint["package_version"] == candidate["versions"]["langgraph-checkpoint-postgres"]
           and checkpoint["langgraph_version"] == candidate["versions"]["langgraph"])
    major, minor = (int(part) for part in candidate["versions"]["langgraph"].split(".")[:2])
    record("checkpoint_version_warning_excluded", major > 0 or minor >= 5,
           candidate["versions"]["langgraph"])

    for log_name in ("pytest-final-main.log", "compat-pytest.log"):
        text = (ROOT / "logs/e0" / log_name).read_text(encoding="utf-8")
        record(f"final_regression:{log_name}", "1391 passed, 9 skipped" in text,
               text.splitlines()[-1] if text.splitlines() else "")

    markdown_errors = []
    for path in (ROOT / "docs/e0").glob("*.md"):
        if path.read_text(encoding="utf-8").count("```") % 2:
            markdown_errors.append(str(path.relative_to(ROOT)))
    record("markdown_code_fences_balanced", not markdown_errors, markdown_errors)

    sensitive_patterns = {
        "credential_in_postgres_uri": re.compile(r"postgres(?:ql)?://[^\s/:]+:[^\s/@]+@", re.I),
        "known_remote_credential_prefix": re.compile(r"npg_[A-Za-z0-9]"),
        "known_remote_host": re.compile(r"ep-jolly-shadow", re.I),
    }
    sensitive_hits = []
    scan_roots = [ROOT / path for path in ("docs/e0", "contracts", "eval/e0", "scripts/e0", "tests/e0", "logs/e0")]
    for base in scan_roots:
        for path in base.glob("**/*"):
            if path.resolve() == Path(__file__).resolve():
                continue
            if not path.is_file() or path.suffix.lower() not in {".md", ".json", ".sql", ".py", ".txt", ".log"}:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for label, pattern in sensitive_patterns.items():
                if pattern.search(text):
                    sensitive_hits.append({"file": str(path.relative_to(ROOT)), "pattern": label})
    record("no_remote_credentials_in_e0_artifacts", not sensitive_hits, sensitive_hits)

    diff = subprocess.run(
        ["git", "diff", "--name-only", "--", "core", "app", "config.py", "requirements.txt", "packaging"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    changed_business_files = [line for line in diff.stdout.splitlines() if line]
    record("no_business_code_or_production_requirements_changes",
           diff.returncode == 0 and not changed_business_files, changed_business_files)

    return {
        "passed": all(check["passed"] for check in checks),
        "check_count": len(checks),
        "passed_count": sum(check["passed"] for check in checks),
        "failed_count": sum(not check["passed"] for check in checks),
        "checks": checks,
    }


def main() -> int:
    result = run_validation()
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
