from scripts.e0.evaluate_router import evaluate, load_cases


def test_router_golden_set_and_threshold_selection():
    cases = load_cases()
    result = evaluate(cases)
    assert result["dataset"]["cases"] >= 30
    selected = result["policy_selected"]
    best_key = (selected["accuracy"], -selected["critical_misroutes"], selected["coverage"])
    for candidate in result["threshold_sweep"]:
        key = (candidate["accuracy"], -candidate["critical_misroutes"], candidate["coverage"])
        assert key <= best_key
    assert result["fallback_at_default_0_65"]["total"] == len(cases)
