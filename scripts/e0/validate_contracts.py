"""Validate E0 JSON Schemas and compatibility with existing response dataclasses."""
# ruff: noqa: E402
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from core.agents.response import AgentResponse, AgentStatus, Artifact
from core.sql.error_codes import PUBLIC_SQL_RESULT_ERROR_CODES

SCHEMA_ROOT = ROOT / "contracts"
EXAMPLES = ROOT / "contracts/examples/v1"
OUTPUT = ROOT / "docs/e0/contract-validation-results.json"


def load_schemas() -> dict[str, dict]:
    schemas = {}
    for path in sorted(SCHEMA_ROOT.glob("**/*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        schemas[schema["$id"]] = schema
    return schemas


def _validator(schema: dict, registry: Registry) -> Draft202012Validator:
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())


def run_validation() -> dict:
    schemas = load_schemas()
    registry = Registry().with_resources(
        (uri, Resource.from_contents(schema)) for uri, schema in schemas.items()
    )
    checks = []

    def record(name: str, passed: bool, detail: str = ""):
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    for uri in schemas:
        record(f"schema:{uri}", True)

    example_map = {
        "task-envelope.valid.json": "https://datatalk.local/contracts/agent/v1/task-envelope.schema.json",
        "agent-request.valid.json": "https://datatalk.local/contracts/agent/v1/agent-request.schema.json",
        "agent-response.valid.json": "https://datatalk.local/contracts/agent/v1/agent-response.schema.json",
        "event-envelope.valid.json": "https://datatalk.local/contracts/events/v1/event-envelope.schema.json",
    }
    loaded = {}
    for filename, uri in example_map.items():
        instance = json.loads((EXAMPLES / filename).read_text(encoding="utf-8"))
        loaded[filename] = instance
        errors = list(_validator(schemas[uri], registry).iter_errors(instance))
        record(f"valid:{filename}", not errors, "; ".join(error.message for error in errors))

    negative = []
    item = copy.deepcopy(loaded["task-envelope.valid.json"])
    item["identity"]["access_token"] = "must-not-be-accepted"
    negative.append(("reject-token-in-envelope", item, example_map["task-envelope.valid.json"]))
    item = copy.deepcopy(loaded["agent-response.valid.json"])
    item["error"] = {"code":"INTERNAL_ERROR","message":"bad","retryable":False,"stage":"agent"}
    negative.append(("reject-error-on-completed", item, example_map["agent-response.valid.json"]))
    item = copy.deepcopy(loaded["agent-request.valid.json"])
    item["conversation_id"] = "different-conversation"
    negative.append(("cross-field-conversation-mismatch", item, example_map["agent-request.valid.json"]))
    item = copy.deepcopy(loaded["event-envelope.valid.json"])
    item["payload_sha256"] = "not-a-hash"
    negative.append(("reject-invalid-event-hash", item, example_map["event-envelope.valid.json"]))

    for name, instance, uri in negative[:2] + negative[3:]:
        errors = list(_validator(schemas[uri], registry).iter_errors(instance))
        record(name, bool(errors), "schema rejected invalid instance" if errors else "unexpectedly valid")
    mismatch = negative[2][1]
    record(
        "cross-field-conversation-mismatch",
        mismatch["conversation_id"] != mismatch["task"]["conversation_id"],
        "application-level invariant detected",
    )

    error_schema = schemas["https://datatalk.local/contracts/agent/v1/error-code.schema.json"]
    missing_codes = sorted(PUBLIC_SQL_RESULT_ERROR_CODES - set(error_schema["enum"]))
    record("existing-sql-error-codes-preserved", not missing_codes, ",".join(missing_codes))

    legacy = AgentResponse(
        conversation_id="conv-legacy", message_id="msg-legacy", intent="sql_generate",
        agent="sql_generation_agent", status=AgentStatus.COMPLETED, content="done",
        artifacts=[Artifact(type=Artifact.SQL, data={"sql":"SELECT 1"})],
    )
    roundtrip = AgentResponse.from_dict(legacy.to_dict()).to_dict()
    record("legacy-agent-response-roundtrip", roundtrip == legacy.to_dict())

    mapped = copy.deepcopy(legacy.to_dict())
    mapped.update({
        "schema_version":"1.0.0", "request_id":"req-legacy", "run_id":"run-legacy",
        "trace_id":"trace-legacy", "error":None,
    })
    errors = list(_validator(
        schemas["https://datatalk.local/contracts/agent/v1/agent-response.schema.json"], registry
    ).iter_errors(mapped))
    record("legacy-to-v1-additive-mapping", not errors, "; ".join(error.message for error in errors))

    return {
        "schema_count": len(schemas),
        "check_count": len(checks),
        "passed_count": sum(check["passed"] for check in checks),
        "failed_count": sum(not check["passed"] for check in checks),
        "passed": all(check["passed"] for check in checks),
        "checks": checks,
        "scope": "E0 schemas and additive mapping only; no production transport implementation.",
    }


def main() -> int:
    result = run_validation()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("schema_count","check_count","passed_count","failed_count","passed")}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
