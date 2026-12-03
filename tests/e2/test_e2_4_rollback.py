"""E2 默认关闭与 Legacy 零 MCP 依赖回归。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_default_legacy_imports_neither_mcp_nor_langgraph():
    code = """
import builtins
real_import = builtins.__import__
def guarded(name, *args, **kwargs):
    if name == 'langgraph' or name.startswith('langgraph.') or name.startswith('core.mcp_tools'):
        raise AssertionError('默认 Legacy 不得导入 MCP 或 LangGraph：' + name)
    return real_import(name, *args, **kwargs)
builtins.__import__ = guarded
from core.agents.base import AgentContext
from core.agents.service import DataTalkAgentService
from core.workflow.factory import build_feature_flagged_agent_service
service = build_feature_flagged_agent_service(AgentContext(llm=None), environ={})
assert isinstance(service, DataTalkAgentService)
print('legacy-without-mcp-ok')
"""
    completed = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "legacy-without-mcp-ok"
