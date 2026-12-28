"""回放无任何业务数据依赖，金额相同的不同订单和多次退款均有覆盖。"""

import sqlite3

import pytest

from core.sql.rollup_repair import repair_rollup


@pytest.fixture
def catalog():
    model = {
        "members": {"member_id": "会员编号", "region_no": "地区编号", "joined": "注册日期"},
        "regions": {"region_no": "地区编号", "title": "地区名称"},
        "products": {"product_id": "产品编号", "family": "产品线"},
        "tickets": {
            "ticket_id": "订单编号",
            "member_id": "会员编号",
            "product_id": "产品编号",
            "paid": "付款金额",
        },
        "credits": {"credit_id": "退款编号", "ticket_id": "订单编号", "value_paid": "退款额"},
    }
    return {
        "tables": [{"table_name": table} for table in model],
        "columns": [
            {
                "table_name": table,
                "column_name": name,
                "column_type": "INT",
                "column_comment": description,
                "is_primary_key": i == 0,
            }
            for table, columns in model.items()
            for i, (name, description) in enumerate(columns.items())
        ],
    }


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE members(member_id, region_no, joined);
        INSERT INTO members VALUES (1,5,1),(2,5,1),(3,6,1);
        CREATE TABLE regions(region_no, title);
        INSERT INTO regions VALUES (5,'东'),(6,'北');
        CREATE TABLE products(product_id, family);
        INSERT INTO products VALUES (10,'手机'),(20,'相机'),(30,'耳机');
        CREATE TABLE tickets(ticket_id, member_id, product_id, paid);
        INSERT INTO tickets VALUES (11,1,10,100),(12,1,10,100),(13,1,20,45);
        CREATE TABLE credits(credit_id, ticket_id, value_paid);
        INSERT INTO credits VALUES (1,11,30),(2,11,30),(3,12,0);
    """)
    yield conn
    conn.close()


MEMBER = """
    SELECT m.member_id, COALESCE(SUM(t.paid),0) - COALESCE(SUM(c.value_paid),0) AS net
    FROM members m LEFT JOIN tickets t ON m.member_id=t.member_id
    LEFT JOIN credits c ON t.ticket_id=c.ticket_id
    GROUP BY m.member_id ORDER BY net DESC,m.member_id
"""
MEMBER_Q = "所有会员的净额，按付款金额减退款，未下单也列出"
FAMILY = """
    SELECT t.family, SUM(t.paid - COALESCE(c.value_paid,0)) AS net
    FROM tickets t JOIN products p ON p.product_id=t.product_id
    JOIN credits c ON c.ticket_id=t.ticket_id GROUP BY t.family
"""
FAMILY_Q = "按产品线汇总净额，付款金额减退款，未退款也保留"
PRODUCT = """
    SELECT p.product_id, COUNT(c.credit_id) AS refunded, COALESCE(SUM(c.value_paid),0) AS credits
    FROM products p LEFT JOIN credits c ON p.product_id=c.ticket_id
    GROUP BY p.product_id ORDER BY p.product_id
"""
PRODUCT_Q = "列出每个产品编号以及有退款的订单数与累计退款额，无退款填零"
REGION = """
    SELECT r.title, COUNT(DISTINCT m.member_id) AS registrations,
        COUNT(DISTINCT m.member_id) AS buyers
    FROM members m JOIN regions r ON m.region_no=r.region_no
    WHERE m.member_id IS NOT NULL GROUP BY r.title
"""
REGION_Q = "分地区统计注册会员数和下过单的注册会员数，去重"


@pytest.mark.parametrize(
    "sql,question,expected",
    [
        (MEMBER, MEMBER_Q, [(1, 185), (2, 0), (3, 0)]),
        (FAMILY, FAMILY_Q, [("手机", 140), ("相机", 45)]),
        (PRODUCT, PRODUCT_Q, [(10, 2, 60), (20, 0, 0), (30, 0, 0)]),
        (REGION, REGION_Q, [("东", 2, 1), ("北", 1, 0)]),
    ],
)
def test_repaired_grain(db, catalog, sql, question, expected):
    corrected, notes = repair_rollup(sql, "sqlite", catalog, question)
    assert notes
    assert sorted(db.execute(corrected)) == expected
    assert repair_rollup(corrected, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "sql,question",
    [
        (MEMBER, "总支付额和退款额"),
        (MEMBER, MEMBER_Q + "，只统计退款成功的"),
        (MEMBER.replace("SUM(t.paid)", "SUM(DISTINCT t.paid)"), MEMBER_Q),
        (MEMBER.replace("GROUP BY", "WHERE c.value_paid > 0 GROUP BY"), MEMBER_Q),
        (MEMBER.replace("GROUP BY", "AND t.paid>0 GROUP BY"), MEMBER_Q),
        (MEMBER + " LIMIT 4", MEMBER_Q),
        (MEMBER + "; SELECT 1", MEMBER_Q),
        (FAMILY, "按产品线汇总净额，付款金额减退款"),
        (FAMILY, "付款金额减退款计算净额，未退款也保留"),
        (PRODUCT, PRODUCT_Q.replace("订单数", "退款记录数")),
        (PRODUCT.replace("LEFT JOIN", "JOIN"), PRODUCT_Q),
        (PRODUCT.replace("ticket_id", "credit_id"), PRODUCT_Q),
        (REGION, REGION_Q.replace("下过单", "没下过单")),
        (REGION.replace("buyers", "other"), REGION_Q),
        (REGION.replace("IS NOT NULL", "> 0"), REGION_Q),
    ],
)
def test_no_speculative_rewrite(catalog, sql, question):
    assert repair_rollup(sql, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "sql,question", [(MEMBER, MEMBER_Q), (PRODUCT, PRODUCT_Q), (REGION, REGION_Q)]
)
@pytest.mark.parametrize("risk", ["ambiguous", "tenant", "namespace", "composite", "relationship"])
def test_unsafe_path(catalog, sql, question, risk):
    if risk == "ambiguous":
        catalog["tables"].append({"table_name": "receipts"})
        catalog["columns"] += [
            dict(col, table_name="receipts")
            for col in catalog["columns"]
            if col["table_name"] == "tickets"
        ]
    if risk in {"tenant", "composite"}:
        catalog["columns"].append(
            {
                "table_name": "tickets",
                "column_name": "tenant_id" if risk == "tenant" else "part",
                "is_primary_key": risk == "composite",
            }
        )
    if risk == "namespace":
        for row in catalog["tables"]:
            row["schema_name"] = "other" if row["table_name"] == "tickets" else "primary"
    if risk == "relationship":
        catalog["relationships"] = [{"from_table": "tickets", "to_table": "other"}]
    assert repair_rollup(sql, "sqlite", catalog, question) is None


MISSING_REFUND = MEMBER.replace("LEFT JOIN credits c ON t.ticket_id=c.ticket_id", "")
MISSING_Q = "逐位会员计算净额，付款总额扣除全部退款，没下单的会员也要展示为零"


def test_missing_refund_source_is_unique_and_rolled_up_before_the_join(db, catalog):
    fixed, notes = repair_rollup(MISSING_REFUND, "sqlite", catalog, MISSING_Q)
    assert any("credits" in note for note in notes)
    assert list(db.execute(fixed)) == [(1, 185), (2, 0), (3, 0)]
    assert repair_rollup(fixed, "sqlite", catalog, MISSING_Q) is None


def test_explicit_order_day_does_not_use_refund_day(db, catalog):
    db.execute("ALTER TABLE tickets ADD COLUMN placed TEXT")
    db.execute("UPDATE tickets SET placed='2026-01-01'")
    catalog["columns"].append(
        {
            "table_name": "tickets",
            "column_name": "placed",
            "column_comment": "下单日期",
            "column_type": "DATE",
        }
    )
    sql = FAMILY.replace("t.family", "t.placed, p.family")
    question = "分下单日和产品线汇总净额，支付金额扣除所有退款，保留无退款的订单"
    fixed, _ = repair_rollup(sql, "sqlite", catalog, question)
    assert sorted(db.execute(fixed)) == [("2026-01-01", "手机", 140), ("2026-01-01", "相机", 45)]
    assert repair_rollup(FAMILY, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "risk", ["duplicate-source", "tenant", "schema", "incomplete", "missing-key", "code"]
)
def test_refuse_inferred_source_if_metadata_is_unsafe(catalog, risk):
    if risk == "duplicate-source":
        catalog["tables"].append({"table_name": "rebates"})
        catalog["columns"] += [
            dict(c, table_name="rebates")
            for c in catalog["columns"]
            if c["table_name"] == "credits"
        ]
    if risk == "tenant":
        catalog["columns"].append({"table_name": "credits", "column_name": "tenant_id"})
    if risk == "schema":
        for t in catalog["tables"]:
            t["database_name"] = "other" if t["table_name"] == "credits" else "local"
    if risk == "incomplete":
        catalog["tables"] = [t for t in catalog["tables"] if t["table_name"] != "credits"]
    if risk == "missing-key":
        catalog["columns"] = [c for c in catalog["columns"] if c["column_name"] != "credit_id"]
    if risk == "code":
        next(c for c in catalog["columns"] if c["column_name"] == "value_paid")["column_type"] = (
            "TEXT"
        )
    assert repair_rollup(MISSING_REFUND, "sqlite", catalog, MISSING_Q) is None


@pytest.mark.parametrize(
    "before,after",
    [
        ("c.value_paid", "m.value_paid"),
        ("c.value_paid", "CREDITS.value_paid"),
        ("c.value_paid", "c.other"),
        ("c.value_paid", "c.value_paid + 1"),
        ("m.member_id,", "c.member_id,"),
        ("LEFT JOIN", "INNER JOIN"),
        ("GROUP BY", "WHERE t.paid>0 GROUP BY"),
    ],
)
def test_do_not_guess_other_aliases_or_change_protected_query_shapes(catalog, before, after):
    sql = MISSING_REFUND.replace(before, after)
    assert repair_rollup(sql, "sqlite", catalog, MISSING_Q) is None


@pytest.mark.parametrize(
    "question",
    [
        "会员净额按退款总额减去支付金额，没下单也要保留",
        "会员净额按支付金额减去最后一笔退款，未下单也显示",
        "会员净额按支付金额减去部分退款，没下单的会员也要展示为零",
        "会员净额按支付金额记，不减退款，未下单也要列出",
        "订单支付金额扣除退款，按下单日统计净额，没下单也要保留",
        "支付金额减退款为净额，不保留没下单的会员",
        "支付金额减退款为净额，仅有未删除的流水参与，没下单的会员也要展示为零",
    ],
)
def test_net_intent_alone_does_not_define_the_amount_or_scope(catalog, question):
    assert repair_rollup(MISSING_REFUND, "sqlite", catalog, question) is None


@pytest.mark.parametrize("access", ["allowed", "hidden", "blocked", "disabled"])
def test_inferred_source_never_extends_authorized_scope(catalog, access):
    from core.sql.generator import SQLGenerator

    allowed = ["members", "tickets"]
    if access != "hidden":
        allowed.append("credits")
    config = {"sql_blocked_tables": ["credits"]} if access == "blocked" else {}
    result = SQLGenerator(None, None, None, config=config)._validate_generation_result(
        {"status": "success", "sql": MISSING_REFUND, "raw_response": MISSING_REFUND},
        "sqlite",
        allowed,
        [],
        schema_info=catalog,
        user_query=MISSING_Q,
        allow_adjustment=access != "disabled",
    )
    assert result["raw_response"] == MISSING_REFUND
    if access == "allowed":
        assert result["status"] == "success" and result["validation"]["business_adjustments"]
        assert "FROM credits" in result["sql"]
    else:
        assert result["status"] == "error" and result["sql"] == MISSING_REFUND
        assert "未定义表或别名" in result["error"] and "credits" not in result["error"]
        assert "business_adjustments" not in result["validation"]


@pytest.mark.parametrize(
    "question",
    [
        "只列有订单的会员，付款金额减退款，未退款也要保留。",
        "按会员统计付款金额减退款，未退款也要保留。",
        "所有会员的净额，付款减退款，没下单的会员无需保留。",
        "所有会员的净额，付款减退款，没下单的会员不保留。",
    ],
)
def test_retaining_orders_without_refunds_does_not_imply_retaining_nonbuyers(catalog, question):
    assert repair_rollup(MEMBER, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "additional_constraint",
    [
        "退款金额相同只扣一次。",
        "退款金额按金额去重。",
        "退款仅计已到账的。",
        "只看上个季度的订单。",
        "结果取相反数。",
        "净额若为负数一律记为零。",
        "最后合计为一行。",
    ],
)
def test_missing_alias_is_not_repaired_when_the_metric_changes(catalog, additional_constraint):
    question = MISSING_Q + "；" + additional_constraint
    assert repair_rollup(MISSING_REFUND, "sqlite", catalog, question) is None


@pytest.mark.parametrize(
    "question",
    [
        PRODUCT_Q.replace("有退款", "没有退款"),
        PRODUCT_Q.replace("有退款", "没有退款记录"),
        PRODUCT_Q + "同一订单的多笔退款要重复计订单数。",
    ],
)
def test_refunded_order_count_requires_positive_distinct_order_intent(catalog, question):
    assert repair_rollup(PRODUCT, "sqlite", catalog, question) is None


def test_one_count_per_member_is_compatible_but_excluding_refunds_requires_another_filter(catalog):
    question = REGION_Q.replace("去重", "同一人只计一次")
    assert repair_rollup(REGION, "sqlite", catalog, question)
    assert repair_rollup(REGION, "sqlite", catalog, question + "，限从未退款的会员") is None
