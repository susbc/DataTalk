"""字段映射与过滤可同时缺失，最终 SQL 必须保持原查询的其余约束。"""
from contextlib import closing
import sqlite3

import pytest

from core.chain.prompts import IncrementalSQLQuery
from core.sql.generator import SQLGenerator
from core.sql.semantic_repair import repair_generation


@pytest.fixture
def catalog():
    table_columns = {
        "wallet": {"holder_id": "平台会员ID", "ref_no": "钱包编号", "tier": "风险等级：8-低 3-中 2-高",
                   "is_deleted": "0-未删 1-已删"},
        "movements": {"ref_no": "钱包编号", "item_no": "外部编号", "state": "1-成功 2-失败", "is_deleted": ""},
        "restrictions": {"object_type": "对象类型：5-会员 6-设备", "object_id": "对象：会员ID/设备ID",
                         "is_deleted": "", "region": "区域"},
    }
    return {"tables": [{"table_name": t} for t in table_columns],
            "columns": [dict(table_name=t, column_name=k, column_comment=c,
                             column_type="VARCHAR(32)" if k.endswith(("_no", "_id")) else "INT")
                        for t, cols in table_columns.items() for k, c in cols.items()]}


def validate(catalog, question, sql, config=None, **options):
    result = dict(sql=sql, status="success", raw_response=sql)
    return SQLGenerator(None, None, None, config=config)._validate_generation_result(
        result, "mysql", [t["table_name"] for t in catalog["tables"]], [], schema_info=catalog,
        user_query=question, **options,
    )


BAD = ("SELECT m.holder_id, m.item_no FROM movements m JOIN wallet w ON w.ref_no = m.ref_no "
       "WHERE m.state <> 1 AND m.is_deleted = 0 AND w.is_deleted = 0")
REQUEST = "查未删除的高风险钱包中未成功的流水，返回持有人和编号"


def test_repair_both_binding_and_risk_code_and_apply_only_once(catalog):
    result = validate(catalog, REQUEST, BAD)
    checked = result["validation"]
    assert result["status"] == "success" and checked["valid"] and result["raw_response"] == BAD
    assert len(checked["business_adjustments"]) == 2
    assert not checked.get("business_warnings")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(holder_id,ref_no,tier,is_deleted);
            CREATE TABLE movements(ref_no,item_no,state,is_deleted);
            INSERT INTO wallet VALUES ('h','r',2,0),('m','s',3,0),('l','t',8,0),('x','u',2,1);
            INSERT INTO movements VALUES ('r','ok',1,0),('r','pending',0,0),('r','failed',2,0),
                ('r','old',2,1),('s','other',2,0),('t','other',2,0),('u','other',2,0);
        """)
        assert sorted(db.execute(result["sql"])) == [("h", "failed"), ("h", "pending")]
    second = validate(catalog, REQUEST, result["sql"])
    assert second["sql"] == result["sql"] and "business_adjustments" not in second["validation"]


@pytest.mark.parametrize(("level", "code"), [("高", 2), ("低", 8), ("中", 3)])
def test_use_metadata_not_order_of_levels(catalog, level, code):
    row = validate(catalog, f"查询{level}风险钱包", "SELECT holder_id FROM wallet")
    assert f"wallet.tier = {code}" in row["sql"]


@pytest.mark.parametrize("question", [
    "剔除高风险钱包", "查非高风险钱包", "排除低风险", "风险等级最高的记录", "中风险及以上",
    "低风险和高风险", "是否高风险", "最高风险钱包", "高、中风险钱包", "高风险占比", "不含高风险钱包",
    "按地区统计全部会员人数，高风险会员也要保留。", "查询会员，高风险会员也要统计在内",
    "请改写已有 SQL 查询高风险钱包", "高风险 select holder_id from wallet", IncrementalSQLQuery("改为高风险钱包"),
])
def test_do_not_invent_positive_filter(catalog, question):
    sql = "SELECT holder_id FROM wallet"
    assert validate(catalog, question, sql)["sql"] == sql


@pytest.mark.parametrize("extra", [
    " WHERE w.tier = 8", " WHERE w.tier IN (2, 3)", " WHERE w.is_deleted=0 OR w.ref_no='z'",
    " WHERE w.TIER <> 3", " GROUP BY holder_id HAVING MAX(w.tier)=8", " /* keep */",
    " LEFT JOIN movements m ON m.ref_no=w.ref_no",
])
def test_do_not_override_existing_or_complex_scope(catalog, extra):
    sql = "SELECT w.holder_id FROM wallet w" + extra
    assert validate(catalog, REQUEST, sql)["sql"] == sql


@pytest.mark.parametrize("issue", ["no-comment", "text", "ambiguous-label", "ambiguous-code", "other", "duplicate"])
def test_unknown_level_retains_sql_and_warning(catalog, issue):
    field = next(c for c in catalog["columns"] if c["column_name"] == "tier")
    if issue == "no-comment":
        field["column_comment"] = "风控等级"
    if issue == "text":
        field["column_type"] = "VARCHAR(10)"
    if issue == "ambiguous-label":
        field["column_comment"] += " 4-高"
    if issue == "ambiguous-code":
        field["column_comment"] += " 2-极高"
    if issue == "other":
        field["column_comment"] = "风险等级：1-可疑 2-高危 3-限制"
    if issue == "duplicate":
        catalog["columns"].append(dict(field, column_name="second_tier"))
    sql = "SELECT holder_id FROM wallet"
    row = validate(catalog, REQUEST, sql)
    assert row["sql"] == sql and row["validation"]["business_warnings"]


def test_reject_candidate_if_length_or_revalidation_scope_fails(catalog):
    sql = "SELECT holder_id FROM wallet"
    assert validate(catalog, REQUEST, sql, config={"sql_max_length": len(sql)})["sql"] == sql
    assert validate(catalog, REQUEST, sql, require_scope_validation=True)["sql"] == sql
    assert validate(catalog, REQUEST, sql, allow_adjustment=False)["sql"] == sql
    assert validate(catalog, REQUEST, sql, config={"sql_blocked_tables": ["wallet"]})["status"] == "error"


def test_polymorphic_key_must_use_referenced_entity(catalog):
    sql = ("SELECT w.ref_no, CASE WHEN EXISTS (SELECT 1 FROM restrictions r WHERE "
           "r.object_type=5 AND r.object_id=w.ref_no AND r.is_deleted=0) THEN 1 ELSE 0 END AS flag FROM wallet w")
    question = "列出持有人命中会员名单的钱包及命中标记"
    row = validate(catalog, question, sql)
    assert "r.object_id = w.holder_id" in row["sql"]
    for bad in (sql.replace("=5", "=6"), sql.replace("object_type=5 AND r.", "")):
        assert validate(catalog, question, bad)["sql"] == bad


def test_left_scope_and_optional_side_filters_are_separated(catalog):
    sql = ("SELECT r.region, COUNT(w.ref_no) FROM restrictions r LEFT JOIN wallet w ON "
           "r.object_id=w.holder_id AND r.object_type=5 WHERE r.is_deleted=0 GROUP BY r.region")
    row = validate(catalog, "从会员类名单出发统计，排除已删除的名单和钱包", sql)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(holder_id,ref_no,is_deleted);
            CREATE TABLE restrictions(object_type,object_id,is_deleted,region);
            INSERT INTO wallet VALUES ('x','a',1),('y','b',0);
            INSERT INTO restrictions VALUES (5,'x',0,'north'),(5,'y',0,'south'),(6,'y',0,'west');
        """)
        assert sorted(db.execute(row["sql"])) == [("north", 0), ("south", 1)]


def test_left_join_must_keep_entities_with_only_deleted_detail(catalog):
    sql = ("SELECT w.ref_no, COUNT(m.item_no) FROM wallet w LEFT JOIN movements m ON w.ref_no=m.ref_no "
           "WHERE w.is_deleted=0 AND m.is_deleted=0 GROUP BY w.ref_no")
    row = validate(catalog, "未删除的钱包没有流水也要列出，忽略已删除流水", sql)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(ref_no,is_deleted);
            CREATE TABLE movements(ref_no,item_no,is_deleted);
            INSERT INTO wallet VALUES ('x',0),('y',0),('z',0),('v',1);
            INSERT INTO movements VALUES ('x','a',1),('y','b',0);
        """)
        assert sorted(db.execute(row["sql"])) == [("x", 0), ("y", 1), ("z", 0)]
    assert validate(catalog, "只列有未删除流水的钱包", sql)["sql"] == sql
    assert validate(catalog, "列出有未删除流水的钱包，停用钱包也要保留", sql)["sql"] == sql


def test_multiple_roles_and_name_collision(catalog):
    catalog["columns"].extend([
        dict(table_name="movements", column_name="peer_no"),
        dict(table_name="movements", column_name="payer"),
    ])
    sql = ("SELECT a.tier AS payer, b.tier AS payee, COUNT(a.item_no) FROM wallet a JOIN movements m "
           "ON m.peer_no=a.ref_no JOIN wallet b ON b.ref_no=m.ref_no WHERE a.is_deleted=0 AND b.is_deleted=0 "
           "GROUP BY payer, payee")
    result = validate(catalog, "按双方等级统计笔数，双方和流水均需存在且未删除", sql)
    assert result["validation"]["valid"] and "GROUP BY a.tier, b.tier" in result["sql"]
    assert "COUNT(m.item_no)" in result["sql"] and "m.is_deleted = 0" in result["sql"]
    ambiguous = sql.replace("a.item_no", "m.holder_id")
    assert validate(catalog, "按双方等级统计", ambiguous)["sql"] == ambiguous


def test_distinct_entities_count_keys_for_both_projection_and_threshold():
    schema = {"columns": [dict(table_name="samples", column_name=k, column_comment=v)
                          for k, v in [("label", "标签"), ("town_name", "城镇名称"), ("town_code", "城镇编码")]]}
    sql = ("SELECT label, COUNT(DISTINCT s.town_name) FROM samples s GROUP BY label "
           "HAVING COUNT(DISTINCT s.town_name) >= 2")
    question = "覆盖至少两个城镇，返回标签和不同城镇数"
    def run(text):
        return repair_generation(sql, "sqlite", schema, text, binding_errors=[], allow_bridge=False)
    assert run(question)[0].count("s.town_code") == 2
    assert not run(question.replace("城镇数", "城镇名称数"))
    schema["columns"].append(dict(table_name="samples", column_name="town_id", column_comment="城镇ID"))
    assert not run(question)


def test_anti_join_excludes_only_active_restrictions(catalog):
    sql = ("SELECT w.ref_no FROM wallet w LEFT JOIN restrictions r ON w.holder_id=r.object_id "
           "AND r.object_type=5 WHERE w.is_deleted=0 AND r.object_id IS NULL")
    request = "找不受限制的钱包，忽略已删除的钱包和限制记录"
    result = validate(catalog, request, sql)
    assert result["validation"]["valid"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(ref_no,holder_id,is_deleted);
            CREATE TABLE restrictions(object_id,object_type,is_deleted);
            INSERT INTO wallet VALUES ('a',1,0),('b',2,0),('c',3,0),('d',4,1);
            INSERT INTO restrictions VALUES (1,5,0),(2,5,1),(3,6,0);
        """)
        assert sorted(db.execute(result["sql"])) == [("b",), ("c",)]
    for prefix in ("不需", "不要", "不用", "只", "仅"):
        text = request.replace("忽略", prefix + "忽略")
        assert validate(catalog, text, sql)["sql"] == sql


@pytest.mark.parametrize("request_text", [
    "只看流水和双方钱包都未删除的转账",
    "排除流水或任一钱包已删除的情况",
])
def test_self_join_deleted_transfer_is_not_evidence_of_a_payment(catalog, request_text):
    catalog["columns"].append(dict(table_name="movements", column_name="recipient"))
    sql = ("SELECT m.item_no, p.holder_id AS sender, q.holder_id AS receiver FROM movements m "
           "JOIN wallet p ON p.ref_no=m.ref_no JOIN wallet q ON q.ref_no=m.recipient "
           "WHERE p.is_deleted=0 AND q.is_deleted=0")
    out = validate(catalog, request_text, sql)
    assert out["validation"]["valid"] and "m.is_deleted = 0" in out["sql"]
    assert "business_warnings" not in out["validation"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(ref_no,holder_id,is_deleted);
            CREATE TABLE movements(item_no,ref_no,recipient,is_deleted);
            INSERT INTO wallet VALUES ('a',1,0),('b',2,0),('c',3,1);
            INSERT INTO movements VALUES ('i','a','b',0),('j','b','a',1),('k','c','a',0);
        """)
        assert list(db.execute(out["sql"])) == [("i", 1, 2)]
    assert validate(catalog, "只需双方钱包都未删除，流水不限", sql)["sql"] == sql


OPTIONAL_MOVEMENTS = (
    "SELECT w.ref_no, COUNT(m.item_no) AS matches FROM wallet w "
    "LEFT JOIN movements m ON w.ref_no=m.ref_no AND m.state=1 "
    "WHERE w.tier=2 AND m.is_deleted=0 AND w.is_deleted=0 GROUP BY w.ref_no"
)
RETAIN_EMPTY = "按钱包统计成功流水。钱包与流水均排除逻辑删除，无匹配也要展示为零。"


def test_move_only_optional_deletion_flag_when_both_sides_must_be_active(catalog):
    result = validate(catalog, RETAIN_EMPTY, OPTIONAL_MOVEMENTS)
    assert result["raw_response"] == OPTIONAL_MOVEMENTS and result["validation"]["valid"]
    assert result["validation"]["business_adjustments"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE wallet(ref_no,tier,is_deleted);
            CREATE TABLE movements(ref_no,item_no,state,is_deleted);
            INSERT INTO wallet VALUES ('a',2,0),('b',2,0),('c',2,0),('d',2,0),('e',2,1),('f',3,0);
            INSERT INTO movements VALUES ('a','x',1,0),('a','y',1,1),('b','z',1,1),
                ('c','w',2,0),('e','p',1,0),('f','q',1,0);
        """)
        assert list(db.execute(OPTIONAL_MOVEMENTS)) == [("a", 1)]
        assert sorted(db.execute(result["sql"])) == [("a", 1), ("b", 0), ("c", 0), ("d", 0)]
    again = validate(catalog, RETAIN_EMPTY, result["sql"])
    assert again["sql"] == result["sql"] and "business_adjustments" not in again["validation"]


@pytest.mark.parametrize("question", [
    "双方排除逻辑删除，无匹配时无需展示。",
    "无匹配也要展示，双方都不要排除逻辑删除。",
    "双方排除逻辑删除，必须有成功流水。",
    "只排除逻辑删除的钱包，无匹配也要展示。",
])
def test_no_predicate_move_when_preservation_or_deletion_is_not_requested(catalog, question):
    assert validate(catalog, question, OPTIONAL_MOVEMENTS)["sql"] == OPTIONAL_MOVEMENTS


@pytest.mark.parametrize("condition", [
    "m.is_deleted=1",
    "m.is_deleted=0 AND m.item_no='x'",
    "(m.is_deleted=0 OR m.item_no IS NULL)",
])
def test_never_move_conflicting_or_additional_right_side_conditions(catalog, condition):
    sql = OPTIONAL_MOVEMENTS.replace("m.is_deleted=0", condition)
    assert validate(catalog, RETAIN_EMPTY, sql)["sql"] == sql
