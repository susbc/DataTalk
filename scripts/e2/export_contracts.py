"""从实际 ToolSpec 导出可独立校验的 MCP v1 JSON Schema。"""
# ruff: noqa: E402
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from core.mcp_tools.errors import PUBLIC_ERROR_CODES
from core.mcp_tools.registry import TOOL_NAMES, build_tool_registry
from core.mcp_tools.services import DomainServices
from core.mcp_tools.spec import SOURCE_INFO_SCHEMA

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "contracts/mcp/v1"


def main():
    TARGET.mkdir(parents=True, exist_ok=True)
    registry = build_tool_registry(DomainServices())
    manifest = {
        "contract_version": "1.0", "mcp_sdk": "1.26.0", "tool_count": len(TOOL_NAMES),
        "tools": [],
    }
    def identified(schema, filename):
        # E0 的统一契约加载器要求每个磁盘 Schema 都具有稳定、唯一的 $id。
        return {
            "$id": f"https://datatalk.local/contracts/mcp/v1/{filename}",
            "$schema": "https://json-schema.org/draft/2020-12/schema", **schema,
        }

    for spec in registry.all_enabled():
        input_path = TARGET / f"{spec.name}.input.schema.json"
        output_path = TARGET / f"{spec.name}.output.schema.json"
        input_path.write_text(json.dumps(
            identified(spec.input_schema, input_path.name), ensure_ascii=False, indent=2,
        ) + "\n", encoding="utf-8")
        output_path.write_text(json.dumps(
            identified(spec.output_schema, output_path.name), ensure_ascii=False, indent=2,
        ) + "\n", encoding="utf-8")
        manifest["tools"].append({
            "name": spec.name, "domain": spec.domain, "scope": spec.scope,
            "input": input_path.name, "output": output_path.name,
            **spec.public_descriptor()["limits"],
        })
    (TARGET / "source-info.schema.json").write_text(
        json.dumps(identified(SOURCE_INFO_SCHEMA, "source-info.schema.json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (TARGET / "error-code.schema.json").write_text(
        json.dumps({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://datatalk.local/contracts/mcp/v1/error-code.schema.json",
            "type": "string", "enum": list(PUBLIC_ERROR_CODES),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (TARGET / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({"tool_count": len(TOOL_NAMES), "output": str(TARGET)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
