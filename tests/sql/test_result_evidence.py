"""只使用自建目录和微型关系，禁止将可执行样本或列值带出证据层。"""

import pytest
from core.sql.result_evidence import examine, Evidence

FIELDS = {
    "ledger": "trans_no account_no trans_type trans_status fee_amount trans_amount actual_amount pay_channel currency_code create_time out_trans_no is_deleted",
    "customers": "user_id risk_level rfm_score is_churned event_date support_tickets orders_30d",
    "sales": "order_id user_id pay_amount category_id goods_id",
    "listings": "target_id expire_time",
}


def schema():
    return dict(
        tables=[dict(table_name=k) for k in FIELDS],
        columns=[
            dict(
                table_name=table,
                column_name=key,
                column_type=(
                    "DATE"
                    if key == "event_date"
                    else "DATETIME"
                    if key.endswith("_time")
                    else "VARCHAR(18)"
                    if key in ("out_trans_no", "currency_code")
                    else "INT"
                ),
            )
            for table, names in FIELDS.items()
            for key in names.split()
        ],
    )


def check(q, sql, kind="mysql", source=None):
    return examine(q, sql, kind, source or schema(), list(FIELDS))


@pytest.mark.parametrize("dialect", ["sqlite", "mysql", "hive"])
def test_distinct_key_matches_query_even_when_columns_permuted(dialect):
    q = "按商品ID列出商品ID、去重买家数。"
    sql = "SELECT COUNT({}) AS x, goods_id AS y FROM sales WHERE order_id>1 GROUP BY goods_id"
    for expr in ["*", "user_id", "DISTINCT goods_id"]:
        assert "distinct_subject" in check(q, sql.format(expr), dialect).missing
    assert "distinct_subject" in check(q, sql.format("DISTINCT user_id"), dialect).covered


def test_do_not_treat_unique_key_duplicates_as_counterexample():
    meta = schema()
    next(
        f
        for f in meta["columns"]
        if f["column_name"] == "user_id" and f["table_name"] == "customers"
    )["is_primary_key"] = True
    assert not check(
        "列出流失标记、去重用户数。",
        "SELECT is_churned, COUNT(*) FROM customers GROUP BY is_churned",
        source=meta,
    ).missing


def test_amount_in_predicate_does_not_prove_projected_measure():
    q = "按渠道列出支付渠道、交易本金合计。"
    sql = "SELECT pay_channel, SUM({}) FROM ledger WHERE trans_amount>0 GROUP BY pay_channel"
    assert "sum_subject" in check(q, sql.format("actual_amount")).missing
    assert "sum_subject" in check(q, sql.format("trans_amount")).covered
    assert not check(q, sql.format("actual_amount+fee_amount")).missing
    assert not check("排除特殊交易后" + q, sql.format("actual_amount")).missing


def test_preaggregated_amount_does_not_mean_row_count():
    q = "给出流失标记、客服工单总数。"
    sql = "SELECT is_churned, {} FROM customers GROUP BY is_churned"
    assert "sum_subject" in check(q, sql.format("COUNT(support_tickets)")).missing
    assert "sum_subject" in check(q, sql.format("SUM(support_tickets)")).covered


def test_final_fields_must_survive_cte_and_alias_renaming():
    q = "输出用户ID、流失标记。"
    sql = "WITH records AS (SELECT user_id AS k, is_churned AS f, rfm_score AS m FROM customers) SELECT k, {} FROM records"
    assert "projected_fields" in check(q, sql.format("m AS is_churned")).missing
    assert "projected_fields" in check(q, sql.format("f AS rfm_score")).covered
    assert not check(q, sql.format("m AS is_churned") + " WHERE k < 0").missing
    assert check(q, sql.format("m AS is_churned") + " WHERE k < 0") == Evidence()


@pytest.mark.parametrize("key,label", [("risk_level", "风险等级编码"), ("is_churned", "流失标记")])
def test_labels_are_not_raw_codes(key, label):
    q = f"返回用户ID、{label}。"
    sql = "WITH stats AS (SELECT user_id, {} AS s FROM customers) SELECT s,user_id FROM stats"
    wrong = sql.format(f"CASE WHEN {key}=1 THEN 'yes' ELSE 'no' END")
    assert "code_domain" in check(q, wrong).missing
    assert "code_domain" in check(q, sql.format(key)).covered
    assert not check(q + "请显示为中文。", wrong).missing


def test_raw_codes_grouped_results():
    q = "按流失状态分组返回流失标记、用户数。"
    assert (
        "code_domain"
        in check(
            q,
            "SELECT CASE WHEN is_churned=1 THEN 'yes' ELSE 'no' END, COUNT(*) FROM customers GROUP BY is_churned",
        ).missing
    )
    assert (
        "code_domain"
        in check(q, "SELECT is_churned, COUNT(*) FROM customers GROUP BY is_churned").covered
    )


def test_numeric_boundaries_with_negation():
    q = "只保留手续费大于0的流水。给出交易单号、手续费。"
    sql = "SELECT trans_no,fee_amount FROM ledger WHERE {}"
    assert "value_bounds" in check(q, sql.format("fee_amount>0")).covered
    assert "value_bounds" in check(q, sql.format("fee_amount>=0")).missing
    assert not check("不用" + q, sql.format("fee_amount>=0")).missing
    assert not check("其中" + q, sql.format("fee_amount>=0")).missing


def test_null_does_not_equal_zero():
    q = "只保留到期时间非空的记录，返回对象ID、到期时间。"
    sql = "SELECT target_id,expire_time FROM listings"
    assert "non_null" in check(q, sql).missing
    assert "non_null" in check(q, sql + " WHERE expire_time IS NOT NULL").covered
    assert not check("不要求" + q, sql).missing


def test_group_eligibility_is_a_bound_on_the_final_measure():
    q = "只保留交易至少3笔的渠道，返回支付渠道、交易笔数。"
    sql = "SELECT pay_channel,COUNT(*) FROM ledger WHERE trans_no>5 GROUP BY pay_channel"
    assert "group_bound" in check(q, sql).missing
    assert "group_bound" in check(q, sql + " HAVING COUNT(*)>=3").covered
    assert not check("每天一份，" + q, sql).missing
    assert not check(q.replace("3笔", "3元"), sql).missing
    assert not check(q.replace("交易笔数", "成功笔数"), sql).missing


def test_rate_not_an_amount_ratio():
    q = "列出支付渠道、成功率。"
    sql = "SELECT pay_channel, {} FROM ledger GROUP BY pay_channel"
    den = "SUM(CASE WHEN trans_status=2 THEN 1.0 ELSE 0 END)"
    assert "rate_range" in check(q, sql.format(f"COUNT(*)/{den}")).missing
    assert "rate_range" in check(q, sql.format(f"{den}/COUNT(*)")).covered
    assert not check("按百分比显示，" + q, sql.format(f"100*{den}/COUNT(*)")).missing
    assert not check(
        "返回支付渠道、交易本金与手续费的比例。", sql.format("SUM(trans_amount)/SUM(fee_amount)")
    ).missing


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE customers",
        "SELECT user_id,is_churned FROM private",
        "SELECT user_id,is_churned FROM customers; DELETE FROM customers",
        "SELECT user_id,is_churned FROM customers WHERE ?",
        "SELECT user_id,randomblob(10000000) FROM customers",
        "SELECT user_id,is_churned FROM customers UNION ALL SELECT user_id,rfm_score FROM customers",
        "SELECT user_id,rfm_score FROM customers --注释",
        "SELECT a.user_id,a.rfm_score FROM customers a CROSS JOIN customers b",
        "SELECT user_id,rfm_score FROM customers WHERE user_id<0",
        "SELECT user_id,rfm_score FROM customers WHERE 1 IN (" + "1," * 2048 + "2)",
        "SELECT user_id,unknown FROM customers",
        "WITH RECURSIVE t(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM t) SELECT n,n FROM t",
    ],
)
def test_reject_unsafe_unavailable_or_excessive(sql):
    assert check("列出用户ID、流失标记。", sql) == Evidence()


def test_permissions_are_rechecked_and_only_fixed_tokens_escape():
    q = "返回用户ID、流失标记。"
    sql = "SELECT user_id,CASE WHEN is_churned=1 THEN 'not_for_logs' ELSE 'n' END FROM customers"
    assert examine(q, sql, "mysql", schema(), ["ledger"]) == Evidence()
    assert examine(q, sql, "mysql", schema(), []) == Evidence()
    assert check(q, sql) == Evidence(missing=("code_domain",))


@pytest.mark.parametrize(
    "format_string,good_sql,bad_sql",
    [
        ("YYYY-MM", "SUBSTR(create_time,1,7)", "SUBSTR(create_time,1,10)"),
        ("YYYY-MM-DD", "DATE(create_time)", "create_time"),
    ],
)
def test_explicit_date_format(format_string, good_sql, bad_sql):
    q = f"请输出本方账号、交易日期({format_string})。"
    sql = "SELECT account_no, {} FROM ledger"
    assert "calendar_format" in check(q, sql.format(good_sql)).covered
    assert "calendar_format" in check(q, sql.format(bad_sql)).missing
    assert not check("请输出本方账号、创建时间。", sql.format(bad_sql)).missing


def test_rate_can_be_wrong_even_inside_interval():
    q = "按渠道返回支付渠道、总笔数、成功笔数和成功率。"
    sql = "SELECT pay_channel,COUNT(*) AS total,SUM(CASE WHEN trans_status=2 THEN 1 ELSE 0 END) AS wins,1.0*SUM(CASE WHEN trans_status=2 THEN 1 ELSE 0 END)/({}) AS rate FROM ledger GROUP BY pay_channel"
    assert "rate_identity" in check(q, sql.format("COUNT(*)")).covered
    assert "rate_identity" in check(q, sql.format("COUNT(*)+2")).missing
    assert "rate_identity" not in check(q + "另保留2位小数。", sql.format("COUNT(*)+2")).missing


def test_matching_sample_without_unique_counts_is_not_proof():
    q = "按类目ID输出类目ID、去重买家数。"
    # 两组合成样本均未在同一类目中重复用户。缺乏反例不能给 COUNT(*) 正反馈。
    sql = "SELECT category_id,COUNT(*) FROM sales GROUP BY category_id"
    assert check(q, sql) == Evidence()


def test_metadata_label_can_bind_renamed_amount_and_refuses_conflicts():
    meta = schema()
    amount = next(c for c in meta["columns"] if c["column_name"] == "trans_amount")
    amount.update(column_name="principal", column_comment="交易本金")
    q = "输出支付渠道、交易本金合计。"
    sql = "SELECT pay_channel,SUM({}) FROM ledger GROUP BY pay_channel"
    assert "sum_subject" in check(q, sql.format("principal"), source=meta).covered
    assert "sum_subject" in check(q, sql.format("actual_amount"), source=meta).missing
    meta["columns"].append(dict(amount, column_name="face_value"))
    assert check(q, sql.format("actual_amount"), source=meta) == Evidence()


def test_nested_group_eligibility_and_input_format_do_not_leak():
    q = "只保留交易至少3笔的本方账号，返回支付渠道、交易笔数。"
    sql = "SELECT pay_channel,COUNT(*) FROM ledger WHERE trans_no>5 GROUP BY pay_channel"
    assert not check(q, sql).missing
    q = "输入的日期按YYYY-MM格式，给出交易单号、创建时间。"
    assert not check(q, "SELECT trans_no,create_time FROM ledger").missing


def test_subquery_aggregate_and_output_order_are_not_evidence_for_other_grain():
    q = "输出支付渠道、交易本金合计。"
    sql = "SELECT pay_channel,SUM(total) FROM (SELECT pay_channel,SUM(actual_amount) AS total FROM ledger GROUP BY account_no,pay_channel) x GROUP BY pay_channel"
    assert check(q, sql) == Evidence()


def test_rate_identity_is_bound_to_entity_and_units():
    q = "请返回事件日期、客户总数、流失客户数和流失率。"
    sql = "SELECT 1.0*SUM(CASE WHEN is_churned=1 THEN 1 ELSE 0 END)/(COUNT(*)+1), COUNT(*),SUM(CASE WHEN is_churned=1 THEN 1 ELSE 0 END),event_date FROM customers GROUP BY event_date"
    assert "rate_identity" in check(q, sql).missing
    assert "rate_identity" not in check(q.replace("流失客户数", "提交过工单的客户数"), sql).missing


def test_no_connection_for_unsafe_input_or_no_output_slot(monkeypatch):
    from core.sql import result_evidence as target

    def reject(*args, **kwargs):
        raise AssertionError("不应打开合成库")

    monkeypatch.setattr(target.sqlite3, "connect", reject)
    assert check("显示客户列表。", "SELECT user_id,is_churned FROM customers") == Evidence()
    assert check("返回用户ID、流失标记。", "DELETE FROM customers") == Evidence()
    assert check("返回用户ID、流失标记。", "SELECT user_id,is_churned FROM blocked") == Evidence()
