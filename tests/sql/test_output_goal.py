"""以自造关系验证输出反推、逐层编译、局部纠错与按需选模。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlglot import parse_one

from core.chain.query_plan import QueryPlan
from core.chain.sql_chain import SQLGenerationChain
from core.sql.candidate_plan import Catalog
from core.sql.generator import SQLGenerator
from core.sql.model_routing import LARGE, SMALL, eligible, upgrade
from core.sql.output_goal import align_projection, infer, inspect
from core.sql.semantic_coverage import _relation_evidence
from core.sql.structured_plan import compile_detailed
from core.utils.deadline import deadline_after


def schema():
    sources = {
        "refunds": "refund_id order_id refund_amount",
        "sales": "order_id goods_id user_id pay_amount",
        "products": "goods_id category_id price",
        "profiles": "event_date user_id rfm_score orders_30d is_churned",
        "accounts": "account_no user_id open_channel currency_code is_deleted",
        "txns": "account_no trans_no trans_status currency_code is_deleted fee_amount trans_type",
    }
    return dict(
        tables=[dict(table_name=t) for t in sources],
        columns=[
            dict(table_name=t, column_name=c, column_type="INT")
            for t, fields in sources.items()
            for c in fields.split()
        ],
    )


def goal(q):
    return infer(QueryPlan.from_question(q), Catalog(schema(), "mysql"))


def compile_steps(*steps, grain=()):
    return compile_detailed(
        json.dumps(dict(steps=steps)), "mysql", schema(), ["sales", "profiles"], grain=grain
    )


def test_infer_bridge_and_order_and_grain():
    contract = goal("退款流水按商品资料的类目汇总，输出类目编码、笔数和退款金额合计。")
    assert contract.grain == ("category_id",)
    assert contract.layers == ("aggregate",)
    assert contract.record()["fields"] == ["category_id", "measure", "measure"]
    assert set(contract.edges) == {
        ("refunds", "sales", "order_id", "order_id"),
        ("sales", "products", "goods_id", "goods_id"),
    }
    assert "sales" not in str(contract.advice(["refunds"]))
    bad = "SELECT p.category_id,COUNT(*),SUM(r.refund_amount) FROM refunds r JOIN sales o ON o.user_id=r.order_id JOIN products p ON o.goods_id=p.goods_id GROUP BY p.category_id"
    assert inspect(bad, contract, schema(), "mysql") == ("join",)
    ok = bad.replace("o.user_id", "o.order_id")
    assert not inspect(ok, contract, schema(), "mysql")
    assert inspect(
        ok.replace("p.category_id,", "p.category_id,o.user_id,"), contract, schema(), "mysql"
    ) == ("width",)


def test_same_currency_is_not_a_substitute_for_account():
    contract = goal("按资金账户和本方账号核对交易，币种必须相同。")
    query = "SELECT t.trans_no FROM accounts a JOIN txns t ON t.currency_code=a.currency_code"
    assert inspect(query, contract, schema(), "mysql") == ("join",)
    assert not inspect(query + " AND t.account_no=a.account_no", contract, schema(), "mysql")


def test_row_vs_group():
    g = goal("逐笔给出本方账号、交易币种、手续费和前三笔平均本金。")
    assert not g.grain
    assert inspect("SELECT fee_amount FROM txns WHERE trans_type=9", g, schema(), "mysql") == (
        "fee",
        "width",
    )
    assert not goal("先列出用户ID、下单次数，另外再给出评分。").slots


def test_multitable_filter_needs_its_own_source():
    p = QueryPlan.from_question("资金账户和交易均未删除，按本方账号匹配。")
    pred = next(x for x in p.ir.predicates if x.field == "is_deleted")
    assert "all_active" in goal(p.question).checks
    query = "SELECT a.account_no FROM accounts a LEFT JOIN txns b ON a.account_no=b.account_no {} WHERE a.is_deleted=0"
    for condition, ok in [("", False), ("AND b.is_deleted=0", True)]:
        assert (
            _relation_evidence(
                parse_one(query.format(condition)),
                Catalog(schema(), "mysql"),
                pred,
                all_sources=True,
            )
            is ok
        )


def test_column_reorder_does_not_touch_business_clauses():
    contract = goal("逐条列出订单号、用户ID和支付金额。")
    query = "SELECT user_id, order_id, pay_amount FROM sales WHERE user_id>1 ORDER BY order_id DESC"
    assert inspect(query, contract, schema(), "mysql") == ("fields",)
    alternate = align_projection(query, contract, schema(), "mysql")
    assert (
        alternate.sql
        == "SELECT order_id, user_id, pay_amount FROM sales WHERE user_id > 1 ORDER BY order_id DESC"
    )
    assert not inspect(alternate.sql, contract, schema(), "mysql")
    for sql in (
        query.replace("order_id DESC", "1 DESC"),
        query.replace("SELECT", "SELECT DISTINCT"),
        query.replace("user_id,", "user_id AS who,"),
        query.replace("pay_amount", "goods_id"),
    ):
        assert not align_projection(sql, contract, schema(), "mysql")


def test_compile_exact_duplicate_and_proven_group():
    s1 = dict(source="profiles p", select=["profiles.is_churned", "p.rfm_score", "p.rfm_score"])
    s2 = dict(source="s1", grain="aggregate", select=["is_churned", "AVG(rfm_score) AS mean_value"])
    r = compile_steps(s1, s2, grain=("is_churned",))
    assert r.candidate and "GROUP BY is_churned" in r.candidate.sql
    assert r.record() == dict(
        step=2, phase="ok", repairs=[[1, "qualifier"], [1, "duplicate"], [2, "group"]]
    )
    assert compile_steps(s1, s2).phase == "grain"
    assert compile_steps(s1, s2, grain=("event_date",)).phase == "grain"
    assert (
        compile_steps(dict(source="profiles", select=["user_id", "user_id"])).candidate.columns == 2
    )


@pytest.mark.parametrize(
    "overrides,phase",
    [
        (dict(source="accounts"), "source"),
        (dict(select=["user_id", "rfm_score AS user_id"]), "outputs"),
        (dict(filter="user_id IN (SELECT user_id FROM sales)"), "filter"),
        (dict(select=["unknown_column"]), "binding"),
        (dict(group=["event_date"]), "grain"),
        (dict(joins=[["left", "sales s", "s.order_id=s.user_id"]]), "join"),
        (dict(limit=-1), "limit"),
    ],
)
def test_first_failure_contains_no_sql(overrides, phase):
    r = compile_steps(
        {"source": "profiles", "select": ["user_id"], **overrides},
        dict(source="s1", select=["user_id"]),
    )
    assert not r.candidate and r.record() == dict(step=1, phase=phase, repairs=[])


class Chat:
    def __init__(self, name=SMALL, seen=None):
        self.model = name
        self.seen = [] if seen is None else seen

    def with_sql_model(self, name):
        return Chat(name, self.seen)

    def invoke(self, messages):
        self.seen.append(self.model)
        return SimpleNamespace(content="<sql>SELECT user_id FROM profiles</sql>")

    async def ainvoke(self, messages):
        return self.invoke(messages)


def test_upgrade_is_request_local_and_uses_no_remote_servers():
    chain = SQLGenerationChain(Chat())
    upgraded = upgrade(chain)
    assert upgraded.llm.model == LARGE and chain.llm.model == SMALL
    assert not upgrade(upgraded)
    with deadline_after(2):
        assert not upgrade(chain)
    for url in [
        "https://ollama.invalid",
        "http://localhost@other.invalid",
        "http://127.0.0.1:11434/proxy",
    ]:
        assert not eligible(SimpleNamespace(_llm_type="ollama-chat", base_url=url, model=SMALL))


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("async_mode", [True, False])
def test_route_once_and_reset(enabled, async_mode):
    llm = Chat()
    gen = SQLGenerator(llm, None, SQLGenerationChain(llm), config={"sql_model_routing": enabled})
    for question in (
        "原始订单、用户档案、商品资料和退款流水计算每类加权平均退款比例，分次退款只计一次，重复用户去重。",
        "查询画像用户ID",
    ):
        ctx = dict(
            final_query=question,
            detected_dialect="mysql",
            detected_database_id="db",
            schema_info=schema(),
            knowledge_results=[],
            few_shot_examples=[],
        )
        gen._prepare_pipeline = Mock(return_value=ctx)
        gen._prepare_pipeline_async = AsyncMock(return_value=ctx)
        if async_mode:
            result = asyncio.run(gen.generate_sql_async(question, auto_save_history=False))
        else:
            result = gen.generate_sql(question, auto_save_history=False)
        assert result["sql"] and gen.sql_chain.llm is llm
    assert llm.seen[0] == (LARGE if enabled else SMALL)
    assert llm.seen[-1] == SMALL


def test_limit_and_width_are_tristate_and_can_be_resolved():
    from core.sql.output_goal import evidence

    g = goal("只看支付金额超过150元的订单。给出订单号、用户ID和支付金额。")
    sql = "SELECT order_id,user_id,pay_amount FROM sales"
    assert inspect(sql, g, schema(), "mysql") == ("threshold",)
    assert evidence(sql + " WHERE pay_amount>150", g, schema(), "mysql")["threshold"] is True
    assert "threshold" not in evidence(sql + " WHERE pay_amount>=151", g, schema(), "mysql")
    assert inspect(
        sql.replace("order_id,user_id", "user_id,order_id") + " WHERE pay_amount>150",
        g,
        schema(),
        "mysql",
    ) == ("fields",)


@pytest.mark.parametrize(
    "prefix", ["仅统计用户ID为8的账户，", "仅统计2025年开户的账户，", "只统计企业账户，"]
)
def test_complements_cannot_drop_additional_qualifications(prefix):
    from core.sql.candidate_selection import prepare

    q = (
        prefix
        + "未删除账户按币种分组，返回币种、风险等级为2的账户数、风险等级不为2的账户数、全部账户可用余额合计"
    )
    meta = schema()
    meta["columns"].extend(
        dict(table_name="accounts", column_name=k, column_type="INT")
        for k in ("create_time", "risk_level", "balance")
    )
    for c in meta["columns"]:
        c.update(is_nullable=False, is_primary_key=c["column_name"] == "account_no")
    assert not prepare(q, meta, "sqlite").candidate


@pytest.mark.parametrize("phrase", ["排除所有已删除记录", "两表均需未删除", "两边都只看未删除记录"])
def test_outer_join_preserves_nonmatches(phrase):
    from core.sql.goal_repair import patch_conditions

    q = "查询资金账户和交易流水，" + phrase + "，输出用户ID、交易单号"
    p = QueryPlan.from_question(q)
    sql = "SELECT a.user_id,t.trans_no FROM accounts a LEFT JOIN txns t ON a.account_no=t.account_no WHERE a.is_deleted=0"
    c = patch_conditions(sql, p, goal(q), schema(), "mysql")
    assert c and "AND t.is_deleted = 0 WHERE a.is_deleted = 0" in c.sql
    assert not patch_conditions(c.sql, p, goal(q), schema(), "mysql")
    assert not patch_conditions(sql, p, goal("排除所有已删除账户，但流水不限"), schema(), "mysql")


def test_only_remove_provably_spurious_type():
    from core.sql.goal_repair import patch_conditions

    m = schema()
    next(v for v in m["columns"] if v["column_name"] == "trans_type")["column_comment"] = (
        "2-提现 4-手续费扣除"
    )
    q = "成功且收取手续费的流水，输出交易单号、手续费。"
    p = QueryPlan.from_question(q)
    sql = "SELECT trans_no,fee_amount FROM txns WHERE fee_amount>0 AND trans_type=4 AND trans_status=2"
    c = patch_conditions(sql, p, goal(q), m, "mysql")
    assert c and "trans_type" not in c.sql and "trans_status = 2" in c.sql
    for stmt in (
        sql.replace("=4", "=2"),
        sql.replace("fee_amount>0 AND ", ""),
        sql.replace(" AND ", " OR "),
    ):
        assert not patch_conditions(stmt, p, goal(q), m, "mysql")


def test_typed_listing_uses_metadata():
    from core.sql.goal_repair import patch_conditions

    meta = schema()
    meta["tables"].append(dict(table_name="blocks"))
    meta["columns"].extend(
        dict(
            table_name="blocks",
            column_name=k,
            column_type="INT",
            column_comment="3-用户 1-银行卡" if k == "target_type" else "",
        )
        for k in ("target_id", "block_scene", "target_type")
    )
    q = "从用户类黑名单出发，核对持有人的资金账户。"
    stmt = "SELECT b.target_id,a.account_no FROM blocks b LEFT JOIN accounts a ON a.user_id=b.target_id"
    c = patch_conditions(stmt, QueryPlan.from_question(q), goal(q), meta, "mysql")
    assert c and c.sql.endswith("WHERE b.target_type = 3")
    assert not patch_conditions(
        stmt, QueryPlan.from_question("从非用户类黑名单出发"), goal(q), meta, "mysql"
    )


def test_qualified_rank_can_only_move_over_a_closed_source():
    from core.sql.window_candidate import lift_derived_rank

    sql = "SELECT s.user_id, DENSE_RANK() OVER(ORDER BY s.amt DESC) AS band FROM (SELECT user_id, SUM(pay_amount) AS amt FROM sales GROUP BY user_id) s WHERE s.band <= 4"
    c = lift_derived_rank(sql, "mysql")
    assert c and c.sql.endswith("WHERE band <= 4") and "GROUP BY user_id" in c.sql
    for stmt in (
        sql.replace("AS amt", "AS amt, COUNT(*) AS band"),
        sql.replace("s.band", "x.band"),
        sql.replace("s.band", "s.amt"),
        sql + "; DROP TABLE sales",
    ):
        assert not lift_derived_rank(stmt, "mysql")


def test_implicit_group_dimensions_count_separately_from_measures():
    question = "按付款方开户渠道和账户币种列出不同收款人数、不同付款人数及交易本金合计。"
    assert QueryPlan.from_question(question).ir.outputs == (
        "付款方开户渠道", "账户币种", "不同收款人数", "不同付款人数", "交易本金合计"
    )
    assert len(goal(question).slots) == 5
    assert len(goal(question.replace("列出", "只列出")).slots) == 3
    assert len(goal(question.replace("付款方开户渠道", "自定维度")).slots) == 3


def test_joint_measures_keep_a_single_comparison_expression():
    assert len(goal("输出渠道、币种、账户数与冻结余额合计。").slots) == 4
    assert len(goal("输出渠道、币种、付款人数与收款人数之差。").slots) == 3
