"""Executable E0 recovery-semantics models for the five required failure windows.

These are deterministic in-memory contract models, not LangGraph/A2A fault injection.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "docs/e0/failure-window-validation-results.json"


class ExternalGateway:
    """Fake external system keyed by a stable idempotency key."""

    def __init__(self):
        self.calls: list[str] = []
        self.results: dict[str, dict] = {}

    def execute(self, key: str, operation_id: str) -> dict:
        self.calls.append(key)
        if key not in self.results:
            self.results[key] = {"operation_id": operation_id, "receipt": f"receipt:{key}"}
        return copy.deepcopy(self.results[key])

    def query(self, key: str) -> dict | None:
        result = self.results.get(key)
        return copy.deepcopy(result) if result is not None else None


class RecoveryModel:
    def __init__(self):
        self.gateway = ExternalGateway()
        self.idempotency: dict[str, dict] = {}
        self.business = {"status": "running", "version": 1}
        self.checkpoint = {"graph_status": "running", "business_version": 1}
        self.remote_submissions: list[str] = []
        self.remote_tasks: dict[str, dict] = {}
        self.approvals: dict[str, dict] = {}
        self.approval_requests = 0
        self.resume_count = 0

    def reconcile_external(self, key: str) -> str:
        record = self.idempotency[key]
        result = self.gateway.query(key)
        if result is None:
            self.business["status"] = "unknown"
            return "manual_reconciliation_required"
        record.update({"state": "succeeded", "result": result})
        self.business.update({"status": "completed", "version": self.business["version"] + 1})
        self.checkpoint = {
            "graph_status": "completed", "business_version": self.business["version"]
        }
        return "reconciled_without_replay"


def fw01_external_success_checkpoint_write_failed() -> dict:
    model = RecoveryModel()
    key = "sql-execution:fw01"
    model.idempotency[key] = {"state": "reserved", "external_operation_id": "external-fw01"}
    result = model.gateway.execute(key, "external-fw01")
    model.idempotency[key].update({"state": "succeeded", "result": result})
    model.business.update({"status": "completed", "version": 2})
    # Simulated crash: the graph still observes the pre-commit running checkpoint.
    recovery = model.reconcile_external(key)
    assert recovery == "reconciled_without_replay"
    assert len(model.gateway.calls) == 1
    assert model.checkpoint["graph_status"] == "completed"
    return {"external_calls": len(model.gateway.calls), "recovery": recovery,
            "checkpoint": model.checkpoint}


def fw02_business_committed_workflow_stale() -> dict:
    model = RecoveryModel()
    model.business.update({"status": "completed", "version": 7})
    model.checkpoint.update({"graph_status": "running", "business_version": 6})
    # Reconcile from the authoritative business record; do not re-execute the node.
    model.checkpoint = {
        "graph_status": model.business["status"],
        "business_version": model.business["version"],
    }
    assert model.checkpoint["business_version"] == 7
    assert len(model.gateway.calls) == 0
    return {"external_calls": 0, "business": model.business, "checkpoint": model.checkpoint}


def fw03_a2a_completed_client_disconnected() -> dict:
    model = RecoveryModel()
    model.remote_submissions.append("remote-fw03")
    model.remote_tasks["remote-fw03"] = {
        "status": "completed", "artifact_ids": ["artifact-fw03"]
    }
    # Reconnect and query the original A2A task; never submit a replacement task.
    remote = model.remote_tasks[model.remote_submissions[0]]
    if remote["status"] == "completed":
        model.business.update({"status": "completed", "version": 2})
        model.checkpoint = {"graph_status": "completed", "business_version": 2}
    assert len(model.remote_submissions) == 1
    assert remote["artifact_ids"] == ["artifact-fw03"]
    return {"remote_submissions": len(model.remote_submissions),
            "retrieved_artifacts": remote["artifact_ids"], "checkpoint": model.checkpoint}


def fw04_approval_completed_crash_before_resume() -> dict:
    model = RecoveryModel()
    model.approval_requests = 1
    model.approvals["approval-fw04"] = {
        "status": "approved", "request_hash": "a" * 64, "consumed": False
    }

    def resume_once(expected_hash: str) -> None:
        approval = model.approvals["approval-fw04"]
        if model.checkpoint["graph_status"] == "completed":
            return
        assert approval["status"] == "approved"
        assert approval["request_hash"] == expected_hash
        if not approval["consumed"]:
            approval["consumed"] = True
            model.resume_count += 1
        model.business.update({"status": "completed", "version": 2})
        model.checkpoint = {"graph_status": "completed", "business_version": 2}

    resume_once("a" * 64)
    resume_once("a" * 64)
    assert model.approval_requests == 1
    assert model.resume_count == 1
    return {"approval_requests": model.approval_requests, "resume_count": model.resume_count,
            "approval_consumed": model.approvals["approval-fw04"]["consumed"]}


def fw05_recovery_repeats_external_operation() -> dict:
    model = RecoveryModel()
    key = "sql-execution:fw05"

    def execute_once() -> dict:
        record = model.idempotency.get(key)
        if record and record["state"] == "succeeded":
            return copy.deepcopy(record["result"])
        if record and record["state"] == "unknown":
            model.reconcile_external(key)
            return copy.deepcopy(model.idempotency[key]["result"])
        model.idempotency[key] = {"state": "reserved", "external_operation_id": "external-fw05"}
        result = model.gateway.execute(key, "external-fw05")
        model.idempotency[key].update({"state": "succeeded", "result": result})
        return result

    first = execute_once()
    second = execute_once()
    # A crash before the local outcome is known leads to query/reconcile, not blind replay.
    model.idempotency[key]["state"] = "unknown"
    third = execute_once()
    assert first == second == third
    assert len(model.gateway.calls) == 1
    return {"external_calls": len(model.gateway.calls), "same_receipt": first == second == third,
            "unknown_outcome_recovery": "query_then_reconcile"}


SCENARIOS = {
    "FW-01": fw01_external_success_checkpoint_write_failed,
    "FW-02": fw02_business_committed_workflow_stale,
    "FW-03": fw03_a2a_completed_client_disconnected,
    "FW-04": fw04_approval_completed_crash_before_resume,
    "FW-05": fw05_recovery_repeats_external_operation,
}


def run_validation() -> dict:
    scenarios = []
    for scenario_id, function in SCENARIOS.items():
        try:
            detail = function()
        except Exception as exc:  # Report every scenario instead of hiding later failures.
            scenarios.append({"id": scenario_id, "passed": False, "error": str(exc)})
        else:
            scenarios.append({"id": scenario_id, "passed": True, "detail": detail})
    return {
        "passed": all(item["passed"] for item in scenarios),
        "scenario_count": len(scenarios),
        "passed_count": sum(item["passed"] for item in scenarios),
        "failed_count": sum(not item["passed"] for item in scenarios),
        "scenarios": scenarios,
        "scope": "Executable in-memory recovery contract models only. Real LangGraph and A2A fault injection remain E1 and E3 acceptance work.",
    }


def main() -> int:
    result = run_validation()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
