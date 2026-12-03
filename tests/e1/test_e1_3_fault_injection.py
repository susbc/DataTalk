"""将五类真实 SIGKILL 故障注入纳入自动化测试，不采用异常或内存模型替代。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = ["FW-01", "FW-02", "FW-03", "FW-04", "FW-05"]


@pytest.fixture(scope="module")
def fault_report():
    if not os.environ.get("E1_POSTGRESQL_DSN"):
        pytest.skip("需要真实 E1 PostgreSQL DSN")
    output = ROOT / "docs/e1/failure-window-real-results.json"
    log_path = ROOT / "logs/e1/pytest-e1-3-fault-injection-runner.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts/e1/run_fault_injection.py"), "--output", str(output)],
        cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True, timeout=120,
    )
    log_path.write_text(
        json.dumps({"returncode": completed.returncode, "stdout": completed.stdout,
                    "stderr": completed.stderr}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["passed"] is True
    assert [item["window"] for item in report["results"]] == WINDOWS
    return report


@pytest.mark.parametrize("window", WINDOWS)
def test_real_sigkill_checkpoint_recovery(fault_report, window):
    result = next(item for item in fault_report["results"] if item["window"] == window)
    assert result["passed"] is True
    assert result["kill_mechanism"] == "SIGKILL"
    assert result["observed_returncode"] == -9
    assert result["crashed_pid"] != result["recovery_pid"]
    assert result["before"]["checkpoint_id"]
    assert result["after"]["checkpoint_id"] != result["before"]["checkpoint_id"]
    assert result["after"]["run"]["latest_checkpoint_id"] == result["after"]["checkpoint_id"]
    assert result["after"]["task"]["status"] == "completed"
    assert result["after"]["idempotency"]["state"] == "succeeded"
    assert len(result["after"]["external"]["operations"]) == 1
    assert result["after"]["artifact_count"] == 1
    assert result["after"]["artifact"]["sha256"] == result["after"]["idempotency"]["result_sha256"]
    if window == "FW-03":
        assert "不是 A2A 验收" in result["scope_note"]
    if window == "FW-04":
        assert result["after"]["approval"]["consumed_run_id"] == result["run_id"]
    if window == "FW-05":
        assert result["repeat_recovery_pid"] not in {result["crashed_pid"], result["recovery_pid"]}
