"""Record actual Python dependency versions, pip check and import smoke results."""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DISTRIBUTIONS = [
    "langgraph", "langgraph-checkpoint", "langgraph-checkpoint-postgres", "langgraph-sdk",
    "langchain", "langchain-core", "langchain-community", "langchain-openai",
    "langchain-text-splitters", "langsmith", "pydantic", "mcp", "a2a-sdk",
    "psycopg", "psycopg-pool",
]
IMPORTS = [
    "langgraph", "langgraph.graph", "langgraph.checkpoint.postgres",
    "langchain", "langchain_core", "langchain_community", "langchain_openai",
    "mcp", "a2a", "psycopg", "psycopg_pool",
]


def validate_environment() -> dict:
    versions = {}
    for distribution in DISTRIBUTIONS:
        try:
            versions[distribution] = importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            versions[distribution] = None
    imports = []
    for module in IMPORTS:
        try:
            importlib.import_module(module)
        except Exception as exc:
            imports.append({"module": module, "passed": False,
                            "error": f"{type(exc).__name__}: {exc}"})
        else:
            imports.append({"module": module, "passed": True})
    pip_check = subprocess.run(
        [sys.executable, "-m", "pip", "check"], text=True, capture_output=True, check=False
    )
    return {
        "python": platform.python_version(),
        "executable": sys.executable,
        "versions": versions,
        "imports": imports,
        "import_passed": all(item["passed"] for item in imports),
        "pip_check": {
            "passed": pip_check.returncode == 0,
            "exit_code": pip_check.returncode,
            "stdout": pip_check.stdout.strip(),
            "stderr": pip_check.stderr.strip(),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = validate_environment()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["import_passed"] and result["pip_check"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
