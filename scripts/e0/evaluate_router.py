"""E0 Router policy evaluation; no production code changes or external LLM calls."""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents.prompts.router import INTENT_TO_AGENT
from core.agents.router import INTENT_CLARIFY, RouterAgent, RouterConfig

DATASET = ROOT / "eval/e0/router_golden_set.json"
OUTPUT = ROOT / "docs/e0/router-evaluation-results.json"


def load_cases(path: Path = DATASET) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    ids = [case["id"] for case in cases]
    if len(ids) != len(set(ids)) or len(cases) < 30:
        raise ValueError("Router Golden Set must contain at least 30 unique cases")
    return cases


class LabeledLLM:
    """Drives the real Router decision logic with labeled responses, not a model benchmark."""

    def __init__(self, case: dict):
        self.case = case

    def invoke(self, _messages):
        intent = self.case["llm_intent"]
        payload = {
            "intent": intent,
            "confidence": self.case["llm_confidence"],
            "agent": INTENT_TO_AGENT[intent],
            "action": "labeled_evaluation",
            "parameters": {},
            "reason": "E0 labeled response",
        }
        return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))


def _metrics(rows: list[dict], threshold: float) -> dict:
    total = len(rows)
    correct = sum(row["expected"] == row["predicted"] for row in rows)
    non_clarify = [row for row in rows if row["predicted"] != INTENT_CLARIFY]
    critical = sum(
        row["predicted"] != INTENT_CLARIFY and row["predicted"] != row["expected"]
        for row in rows
    )
    expected_clarify = sum(row["expected"] == INTENT_CLARIFY for row in rows)
    true_clarify = sum(
        row["expected"] == INTENT_CLARIFY and row["predicted"] == INTENT_CLARIFY
        for row in rows
    )
    predicted_clarify = sum(row["predicted"] == INTENT_CLARIFY for row in rows)
    ece_rows = [row for row in non_clarify if row["expected"] != INTENT_CLARIFY]
    ece = (
        sum(abs(row["confidence"] - float(row["expected"] == row["predicted"])) for row in ece_rows)
        / len(ece_rows)
        if ece_rows else None
    )
    return {
        "threshold": round(threshold, 2),
        "accuracy": correct / total,
        "correct": correct,
        "total": total,
        "critical_misroutes": critical,
        "coverage": len(non_clarify) / total,
        "selective_accuracy": (
            sum(row["expected"] == row["predicted"] for row in non_clarify) / len(non_clarify)
            if non_clarify else 0.0
        ),
        "clarify_recall": true_clarify / expected_clarify if expected_clarify else None,
        "clarify_precision": true_clarify / predicted_clarify if predicted_clarify else None,
        "confidence_absolute_error": ece,
        "confusion": dict(Counter(f'{r["expected"]}->{r["predicted"]}' for r in rows)),
    }


def evaluate(cases: list[dict]) -> dict:
    fallback_rows = []
    for case in cases:
        result = RouterAgent(llm=None).route(case["query"], context_snapshot=case.get("context") or {})
        fallback_rows.append({
            "id": case["id"], "expected": case["expected_intent"],
            "predicted": result.intent, "confidence": result.confidence,
            "source": result.diagnostics.get("route_source"),
        })

    sweep = []
    all_policy_rows = {}
    for step in range(50, 91):
        threshold = step / 100
        rows = []
        for case in cases:
            config = RouterConfig(clarify_threshold=threshold, enable_rule_short_circuit=False)
            result = RouterAgent(llm=LabeledLLM(case), config=config).route(
                case["query"], context_snapshot=case.get("context") or {}
            )
            rows.append({
                "id": case["id"], "expected": case["expected_intent"],
                "predicted": result.intent, "confidence": result.confidence,
                "source": result.diagnostics.get("route_source"),
            })
        sweep.append(_metrics(rows, threshold))
        all_policy_rows[f"{threshold:.2f}"] = rows

    best = sweep[0]
    for candidate in sweep[1:]:
        candidate_key = (candidate["accuracy"], -candidate["critical_misroutes"], candidate["coverage"])
        best_key = (best["accuracy"], -best["critical_misroutes"], best["coverage"])
        if candidate_key > best_key:
            best = candidate
    selected = f'{best["threshold"]:.2f}'
    default = next(item for item in sweep if item["threshold"] == 0.65)
    return {
        "dataset": {"path": str(DATASET.relative_to(ROOT)), "cases": len(cases),
                    "expected_counts": dict(Counter(c["expected_intent"] for c in cases))},
        "method": {
            "fallback": "Actual RouterAgent with llm=None and production rule short-circuit.",
            "policy": "Actual RouterAgent decision/calibration logic with per-case labeled LLM responses; not a live-model accuracy benchmark.",
            "thresholds": [item["threshold"] for item in sweep],
            "selection": "Maximize accuracy, then minimize critical misroutes, then maximize coverage; lowest threshold wins ties.",
        },
        "fallback_at_default_0_65": _metrics(fallback_rows, 0.65),
        "policy_default_0_65": default,
        "policy_selected": best,
        "threshold_sweep": sweep,
        "selected_case_results": all_policy_rows[selected],
        "fallback_case_results": fallback_rows,
        "limitations": [
            "No external LLM was called; live model quality and production threshold still require a separately labeled live-model run before E3 production rollout.",
            "The 30-case E0 set is a smoke calibration set, not a statistically representative enterprise benchmark.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    result = evaluate(load_cases())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"selected": result["policy_selected"], "fallback": result["fallback_at_default_0_65"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
