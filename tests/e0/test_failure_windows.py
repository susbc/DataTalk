import pytest

from scripts.e0.validate_failure_windows import SCENARIOS, run_validation


@pytest.mark.parametrize("scenario_id", sorted(SCENARIOS))
def test_failure_window_recovery_model(scenario_id):
    detail = SCENARIOS[scenario_id]()
    assert detail


def test_all_failure_window_models_pass_together():
    result = run_validation()
    assert result["passed"]
    assert result["scenario_count"] == 5
    assert result["failed_count"] == 0
