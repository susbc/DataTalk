"""曾经通过语法、权限和字段校验但因多条流水重复统计账户的生成结果。"""

from core.chain.sql_chain import SQLGenerationChain
from core.sql.generator import SQLGenerator
from eval.business_v1 import load_cases
from eval.business_v1.fixtures import fixture
from eval.business_v1.score import score


def test_normal_accounts_counted_once_in_both_fixtures():
    case = next(c for c in load_cases() if c["id"] == "T31")
    previous = dict(
        id=case["id"], status="success", valid=True,
        sql=(
            "SELECT ua.account_type, COUNT(ua.account_no) AS total_normal_accounts, "
            "COUNT(DISTINCT CASE WHEN tr.trans_status = 2 AND tr.fee_amount = 0 THEN ua.account_no END) "
            "AS count_successful_zero_fee_transactions "
            "FROM user_account AS ua LEFT JOIN transaction_record AS tr ON ua.account_no = tr.account_no "
            "WHERE ua.account_status = 1 AND ua.is_deleted = 0 GROUP BY ua.account_type ORDER BY ua.account_type"
        ),
    )
    assert score([case], [previous])[0]["stage"] == "mismatch"
    with fixture("mysql", 0) as (db, tables):
        generator = SQLGenerator(None, None, SQLGenerationChain(None))
        result = generator._validate_generation_result(
            previous.copy(), "mysql", tables, [], schema_info=db.get_schema_snapshot(), user_query=case["question"],
        )
    assert result["validation"]["valid"] and len(result["validation"]["business_adjustments"]) == 2
    assert score([case], [dict(result, valid=result["validation"]["valid"])])[0]["stage"] == "correct"
