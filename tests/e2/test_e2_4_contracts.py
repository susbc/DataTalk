"""独立校验磁盘契约，并验证 14 个工具的实际成功输出。"""
from __future__ import annotations

import json
from pathlib import Path

import jsonschema

from core.mcp_tools.registry import TOOL_NAMES, build_tool_registry
from core.mcp_tools.services import DomainServices
from scripts.e2.test_domain_server import build_domain_server
from tests.e2.cases import TOOL_CASES
from tests.e2.helpers import make_identity

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts/mcp/v1"


def test_exported_schemas_match_runtime_and_are_independently_valid():
    manifest = json.loads((CONTRACTS / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["tool_count"] == 14
    assert {item["name"] for item in manifest["tools"]} == TOOL_NAMES
    specs = {spec.name: spec for spec in build_tool_registry(DomainServices()).all_enabled()}
    for item in manifest["tools"]:
        name = item["name"]
        input_schema = json.loads((CONTRACTS / item["input"]).read_text(encoding="utf-8"))
        output_schema = json.loads((CONTRACTS / item["output"]).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(input_schema)
        jsonschema.Draft202012Validator.check_schema(output_schema)
        assert input_schema["$id"].endswith(f"/{item['input']}")
        assert output_schema["$id"].endswith(f"/{item['output']}")
        expected_input = {key: value for key, value in specs[name].input_schema.items() if key != "$schema"}
        assert {key: value for key, value in input_schema.items() if key not in {"$id", "$schema"}} == expected_input
        expected_output = {key: value for key, value in specs[name].output_schema.items() if key != "$schema"}
        assert {key: value for key, value in output_schema.items() if key not in {"$id", "$schema"}} == expected_output
        assert item["scope"] == specs[name].scope
        assert item["timeout_seconds"] == specs[name].timeout_seconds
    for name in ("source-info.schema.json", "error-code.schema.json"):
        schema = json.loads((CONTRACTS / name).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)


def test_all_14_actual_outputs_validate_against_exported_contracts():
    server = build_domain_server()
    try:
        assert set(TOOL_CASES) == TOOL_NAMES
        for name, arguments in TOOL_CASES.items():
            response = server.gateway.gateway.invoke(name, arguments, make_identity())
            assert response["ok"] is True, response
            schema = json.loads((CONTRACTS / f"{name}.output.schema.json").read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator(schema).validate(response)
            source = response["source_info"]
            assert source["source"] and source["schema_version"]
            assert isinstance(source["is_complete"], bool)
            assert "updated_at" in source and "snapshot_id" in source
    finally:
        server.gateway.close()
