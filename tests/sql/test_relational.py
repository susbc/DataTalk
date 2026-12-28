from contextlib import closing
import sqlite3
import pytest

from core.sql.relational import Layer, Join, over, conditional, number
from core.sql.candidate_plan import Relation
from core.chain.query_plan import QueryPlan
from core.sql.candidate_selection import prepare, authorized_draft


@pytest.mark.parametrize(
    "text,expected", [("两", 2), ("十二", 12), ("二十", 20), ("九十九", 99), ("100", 100)]
)
def test_count(text, expected):
    assert number(text) == expected


@pytest.mark.parametrize("text", ["1.5", "1;", "零", "0", "-1", "两三", "五十十", "1000000000"])
def test_reject_count(text):
    with pytest.raises(ValueError):
        number(text)


def test_layers_preserve_population_and_count_empty_groups():
    people = Relation("pool", {})
    orders = Relation("jobs", {})
    inner = Layer(
        orders,
        {"id": "owner", "runs": "COUNT(*)"},
        where=("ok=1 OR ok=2", "removed=0"),
        group=("owner",),
        having=("COUNT(*)>=2",),
        label="达标",
    )
    amount = conditional("j.id IS NOT NULL", "p.credits")
    out = Layer(
        people,
        {"grp": "p.grp", "n": "COUNT(*)", "total": f"SUM({amount})"},
        alias="p",
        joins=(Join(inner, "j", "p.id=j.id", left=True),),
        group=("p.grp",),
        label="分组",
    )
    result = out.candidate("汇总")
    assert result.columns == 3 and result.stages == ("达标", "分组")
    with closing(sqlite3.connect(":memory:")) as c:
        c.executescript("""
        CREATE TABLE pool(id,grp,credits);
        CREATE TABLE jobs(owner,ok,removed);
        INSERT INTO pool VALUES(1,10,3),(2,10,8),(3,20,11);
        INSERT INTO jobs VALUES(1,1,0),(1,2,0),(2,1,1),(2,1,0);""")
        assert sorted(c.execute(result.sql)) == [(10, 2, 3), (20, 1, 0)]


def test_layers_freeze_inputs_and_bound_aliases():
    raw = {"team": "dept"}
    q = Layer(Relation("teams", {}), raw)
    raw["team"] = "id"
    assert q.sql() == "SELECT dept AS team FROM teams"
    for props in (
        dict(columns={"T": "id", "t": "id"}),
        dict(columns={"t": "id; DELETE"}),
        dict(columns={}),
        dict(columns=raw, alias="x bad"),
        dict(columns=raw, group="team"),
        dict(columns=raw, alias="x", joins=(Join(q, "X", "id=1"),)),
    ):
        with pytest.raises(ValueError):
            Layer(Relation("teams", {}), **props)
    with pytest.raises(ValueError):
        Layer(q, raw)
    with pytest.raises(ValueError):
        over("SUM(a)", frame="ROWS BETWEEN 1 PRECEDING AND CURRENT ROW")


def test_bad_case_tail_can_only_be_inspected_for_independent_plan():
    def allowed(sql, independent=True):
        return authorized_draft(sql, "mysql", ["teams"], [], [], 1500, independent=independent)

    draft = "SELECT SUM(CASE WHEN active=1 THEN 1 ELSE 0 END END) FROM teams"
    assert allowed(draft) and not allowed(draft, False)
    assert not allowed(draft + ";DELETE FROM teams")
    assert not allowed(draft.replace("teams", "unlisted"))
    assert not allowed(draft.replace("teams", "teams JOIN private_data ON 1=1"))


TABLES = {
    "funds": "is_deleted account_no user_id balance open_channel account_type currency_code risk_level",
    "flags": "is_deleted target_id target_type risk_level create_operator create_time",
    "profiles": "user_id is_churned event_date support_tickets",
}
SCHEMA = dict(
    tables=[dict(table_name=t) for t in TABLES],
    columns=[
        dict(table_name=t, column_name=k, column_type="INT")
        for t, fields in TABLES.items()
        for k in fields.split()
    ],
)


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as c:
        for t, fields in TABLES.items():
            c.execute(f"CREATE TABLE {t} ({','.join(fields.split())})")
        c.executescript("""
        INSERT INTO funds VALUES(0,10,1,10,1,1,7,3),(0,11,2,10,1,1,7,2),(0,12,1,100,2,2,7,3),
          (0,13,3,200,2,1,9,1),(1,14,4,200,1,1,7,3),(0,15,5,5,1,1,9,2);
        INSERT INTO flags VALUES(0,1,6,2,11,'2026-02-04'),(0,1,6,4,11,'2026-02-04'),
          (0,12,8,5,12,'2026-02-04'),(1,11,8,2,12,'2026-02-04'),(0,15,8,3,11,'2026-02-04');
        INSERT INTO profiles VALUES(1,0,'2025-01-08',1),(2,1,'2025-01-05',10),(3,1,'2025-01-05',4),(4,1,'2025-01-07',1);
        """)
        yield c


def compile_ask(q):
    return prepare(q, SCHEMA, "mysql").candidate


DIFF = "按每种币种分开，可用余额降序，同余额按资金账号升序，每户返回币种、资金账号、可用余额和上一名比本户多出的差额，第一户留空。已删账户不参与。"
BASE = "未删除账户按同币种比较，哪些开户渠道的户均余额低于整体平均？基准取同币种全部账户的可用余额平均。输出币种、开户渠道、账户数、整体平均减分组均值的差额。"
MATCH = "按币种统计风险等级编码为2或3的账户总数、未命中黑名单的账户数和未命中账户的可用余额合计。用户ID命中类型6或资金账号命中类型8的名单对象ID都算，不看有效期，账户和名单均未删除。"
PROFILE = "回访流失客户，客服工单超过4张的先跳过，按事件日期从新到旧，同一天按用户ID升序。列出用户ID、事件日期和工单数。"
FREQ = "黑名单按创建时间每天列录入的人数，不同录入人数、其中录了三条或更多的人数和最高个人录入条数。删掉的记录不算。"


def test_account_comparisons_are_at_the_requested_grain(db):
    assert sorted(db.execute(compile_ask(BASE).sql)) == [(7, 1, 2, 30), (9, 1, 1, 97.5)]
    assert sorted(db.execute(compile_ask(DIFF).sql)) == [
        (7, 10, 10, 90),
        (7, 11, 10, 0),
        (7, 12, 100, None),
        (9, 13, 200, None),
        (9, 15, 5, 195),
    ]


def test_duplicate_hits_are_not_duplicate_accounts(db):
    assert sorted(db.execute(compile_ask(MATCH).sql)) == [(7, 3, 1, 10), (9, 1, 0, 0)]


def test_profile_negated_cutoff_and_activity(db):
    assert [r[0] for r in db.execute(compile_ask(PROFILE).sql)] == [4, 3]
    assert [
        r[0] for r in db.execute(compile_ask(PROFILE.replace("流失客户", "未流失客户")).sql)
    ] == [1]
    assert list(db.execute(compile_ask(FREQ).sql)) == [("2026-02-04", 2, 1, 3)]
    assert list(db.execute(compile_ask(FREQ.replace("三条", "四条")).sql)) == [
        ("2026-02-04", 2, 0, 3)
    ]


@pytest.mark.parametrize(
    "q",
    [
        MATCH.replace("类型8", "类型6"),
        MATCH + "只算生效的。",
        PROFILE + "只看评分高的。",
        DIFF + "只看人民币。",
        BASE + "只看正常状态。",
        PROFILE + "仅限最近三个月。",
    ],
)
def test_unknown_constraints_prevent_replacement(q):
    assert compile_ask(q) is None


def test_window_predicate_independent_from_group_and_row_filters():
    ir = QueryPlan.from_question("未删除订单中，按城市统计下过至少三单的买家数，列前两档").ir
    assert ir.condition("rank", "window").value == 2
    assert ir.condition("frequency", "group").value == 3
    assert ir.condition("is_deleted").value == 0
    assert ir.condition("rank") is None


def test_partition_shares_have_no_running_order_and_null_zero_denominators(db):
    q = Layer(
        Relation("funds", {}),
        {"ccy": "currency_code", "bucket": "risk_level", "total": "SUM(balance)"},
        where=("is_deleted=0",),
        group=("currency_code", "risk_level"),
    )
    db.execute("INSERT INTO funds VALUES (0,16,2,0,1,1,10,1)")
    rows = list(db.execute(q.with_share("source", "total", ("ccy",)).sql()))
    assert (7, 2, 10, 10 / 120) in rows and (10, 1, 0, None) in rows
    with pytest.raises(ValueError):
        q.with_share("source", "total", ("total",))
    with pytest.raises(ValueError):
        q.filter_rows("outer_q", ("no_col",), "ccy=7")


def test_group_modes_include_zeros_and_ties(db):
    db.execute("ALTER TABLE profiles ADD COLUMN orders_30d INTEGER DEFAULT 0")
    db.execute("UPDATE profiles SET orders_30d=user_id WHERE user_id IN (3,4)")
    schema = dict(
        SCHEMA,
        columns=SCHEMA["columns"]
        + [dict(table_name="profiles", column_name="orders_30d", column_type="INT")],
    )
    q = "按流失标记看近30天下单次数的众数，包括零，列流失标记、下单次数和人数，并列全保留。"
    plan = prepare(q, schema, "mysql")
    assert sorted(db.execute(plan.candidate.sql)) == [(0, 0, 1), (1, 0, 1), (1, 3, 1), (1, 4, 1)]
    assert not prepare(q + "只看评分大于50分。", schema, "mysql").candidate


def test_profile_combines_two_independent_cutoffs_and_projection_order(db):
    db.execute("ALTER TABLE profiles ADD COLUMN rfm_score INTEGER DEFAULT 70")
    db.execute("UPDATE profiles SET rfm_score=61 WHERE user_id=3")
    schema = dict(
        SCHEMA,
        columns=SCHEMA["columns"]
        + [dict(table_name="profiles", column_name="rfm_score", column_type="INT")],
    )
    q = "RFM评分不低于65分且客服工单至少一张，列出RFM评分、用户ID和工单量。按工单量降序、用户ID升序。"
    plan = prepare(q, schema, "mysql")
    assert list(db.execute(plan.candidate.sql)) == [(70, 2, 10), (70, 1, 1), (70, 4, 1)]
    assert not prepare(q.replace("至少一张", "至少三张且不超过四张"), schema, "mysql").candidate


def test_orphan_case_tail_only_permits_independent_reconstruction():
    sql = "SELECT SUM(CASE WHEN team=2 THEN 1 ELSE 0 END)*a.v ELSE 0 END AS n FROM teams a"

    def safe(q):
        return authorized_draft(q, "mysql", ["teams"], [], [], 2000, independent=True)

    assert safe(sql)
    assert not safe(sql + " JOIN secrets ON 1=1")
    assert not safe(sql + " ; SELECT * FROM teams")
    assert not safe(sql.replace("ELSE 0 END AS", "ELSE (SELECT 1 FROM hidden) END AS"))
