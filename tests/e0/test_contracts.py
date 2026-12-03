from core.sql.error_codes import PUBLIC_SQL_RESULT_ERROR_CODES
from scripts.e0.validate_contracts import load_schemas, run_validation


def test_e0_contract_validation():
    result = run_validation()
    assert result["passed"], [check for check in result["checks"] if not check["passed"]]
    assert result["schema_count"] >= 6


def test_existing_sql_error_codes_are_not_redefined_away():
    schemas = load_schemas()
    error_schema = schemas["https://datatalk.local/contracts/agent/v1/error-code.schema.json"]
    assert set(error_schema["enum"]) >= PUBLIC_SQL_RESULT_ERROR_CODES
