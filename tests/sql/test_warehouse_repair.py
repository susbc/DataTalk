"""用不同物理字段与内存明细验证修复后的结果，并保留查询作用域。"""

from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from core.sql.warehouse_repair import repair_warehouse


PAIR_Q = "原始订单表里同一会员同日买过的商品对，按字典序排列后统计不同买家数，使用 ds。"
DAY_Q = "每个订单将全部退款都归入最后一天退款时的 ds，每日输出订单量和金额。"
COHORT_Q = "以会员订单日汇总按首单日分组，展示会员人数和跨日复购人数。"
RANK_Q = "类目名次数字越小越好，日期跳空时与上一次有记录的日期相比，列出名次上升的记录。"
MEAN_Q = "按会员性别和商品类目分析人均退款次数。未退款的会员也参与，退款逐笔计。"
MIN_Q = "订单明细里本类目至少三笔订单的买家，统计人数和包含首单的净销售额总和。"
AREA_Q = (
    "按买家注册城市的省编码和退款日期求同日退款及下单后退款的金额，按 ds 判断，逐笔累加，缺少补零。"
)

PAIR = """SELECT MIN(a.book_id) first_key,MAX(a.book_id) second_key,COUNT(DISTINCT b.member_id)
 FROM sales a JOIN sales b ON a.member_id=b.member_id AND a.ds=b.ds AND a.book_id<b.book_id
 GROUP BY first_key,second_key ORDER BY first_key,second_key"""
DAY = """SELECT MAX(r.at_time) AS final_day,COUNT(DISTINCT r.sale_id) AS n,SUM(r.val)
 FROM returns r GROUP BY final_day HAVING n>0"""
COHORT = """SELECT opened,
 COUNT(DISTINCT CASE WHEN ds=opened THEN member_id END) AS participants,
 COUNT(DISTINCT CASE WHEN ds>opened THEN member_id END) AS repeaters
 FROM activity GROUP BY opened"""
RANK = """SELECT business_day,dept_id,
 LAG(pos) OVER(PARTITION BY dept_id ORDER BY business_day) AS before_pos,pos AS now_pos
 FROM board WHERE pos<LAG(pos) OVER(PARTITION BY dept_id ORDER BY business_day)"""
MEAN = """SELECT m.sex,b.dept_id,COUNT(DISTINCT m.member_id),
 CAST(SUM(r.val) AS DOUBLE)/NULLIF(COUNT(DISTINCT m.member_id),0)
 FROM sales s JOIN member_info m ON s.member_id=m.member_id
 JOIN book_info b ON s.book_id=b.book_id LEFT JOIN returns r ON r.sale_id=s.sale_id
 GROUP BY m.sex,b.dept_id"""
MIN = """SELECT dept_id,COUNT(DISTINCT member_id),SUM(net)
 FROM purchases GROUP BY dept_id HAVING COUNT(DISTINCT member_id)>=3"""
AREA = """WITH ledger AS (SELECT at_time AS day_paid,sale_id,val FROM returns)
 SELECT r.day_paid,l.region_code,
 SUM(CASE WHEN r.day_paid=s.ds THEN r.val ELSE 0 END),
 SUM(CASE WHEN r.day_paid>s.ds THEN r.val ELSE 0 END)
 FROM ledger r JOIN sales s ON r.sale_id=s.sale_id
 JOIN place_info l ON s.member_id=l.place_code AND s.ds=l.ds
 WHERE l.region_code IS NOT NULL GROUP BY r.day_paid,l.region_code"""


@pytest.fixture
def schema():
    cols = {
        "sales": {"sale_id": "订单ID", "member_id": "用户ID", "book_id": "商品ID", "ds": ""},
        "returns": {"sale_id": "订单ID", "ds": "", "at_time": "退款时间", "val": "退款金额"},
        "member_info": {"member_id": "用户ID", "place_code": "城市编码", "sex": "性别"},
        "place_info": {"place_code": "城市编码", "region_code": "省编码", "ds": ""},
        "book_info": {"book_id": "商品ID", "dept_id": "类目ID"},
        "purchases": {
            "sale_id": "订单ID",
            "member_id": "用户ID",
            "dept_id": "类目ID",
            "net": "净销售额",
        },
        "activity": {"member_id": "用户ID", "opened": "首次下单日期", "ds": ""},
        "board": {"business_day": "统计日期", "dept_id": "类目ID", "pos": "销售排名"},
    }
    return {
        "tables": [dict(table_name=t) for t in cols],
        "columns": [
            dict(
                table_name=t,
                column_name=c,
                column_comment=v,
                column_type="TEXT" if c in {"book_id", "sex"} else "INT",
            )
            for t, f in cols.items()
            for c, v in f.items()
        ],
    }


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
          CREATE TABLE sales(sale_id INT,member_id INT,book_id TEXT,ds INT);
          INSERT INTO sales VALUES(1,1,'10',1),(2,1,'2',1),(3,1,'10',2),(4,1,'2',2),
              (5,2,'10',1),(6,2,'2',1),(7,3,'1',1),(8,3,'10',2),(9,1,'2',1);
          CREATE TABLE returns(sale_id INT,ds INT,at_time INT,val INT);
          INSERT INTO returns VALUES(1,1,101,5),(1,3,302,8),(1,3,304,2),(2,2,205,4),(4,2,206,10),(7,2,207,3);
          CREATE TABLE member_info(member_id INT,place_code INT,sex TEXT);
          INSERT INTO member_info VALUES(1,11,'F'),(2,12,'F'),(3,13,'M');
          CREATE TABLE place_info(place_code INT,region_code INT,ds INT);
          INSERT INTO place_info VALUES(11,9,8),(12,9,8),(13,NULL,8);
          CREATE TABLE book_info(book_id TEXT,dept_id INT);
          INSERT INTO book_info VALUES('10',1),('2',1),('1',2);
          CREATE TABLE purchases(sale_id INT,member_id INT,dept_id INT,net INT);
          INSERT INTO purchases VALUES(1,1,10,11),(2,1,10,12),(3,1,10,-1),(4,1,20,40),
             (5,2,10,15),(5,2,10,16),(6,2,10,17),(7,2,20,20),(8,3,20,30);
          CREATE TABLE activity(member_id INT,opened INT,ds INT);
          INSERT INTO activity VALUES(1,1,1),(1,1,2),(2,1,1),(2,1,1),(3,1,2),(4,2,2);
          CREATE TABLE board(business_day INT,dept_id INT,pos INT);
          INSERT INTO board VALUES(1,1,4),(3,1,3),(4,1,6),(5,1,6),(1,2,1),(3,2,5),(8,2,1);
        """)
        yield db


@pytest.mark.parametrize("dialect", ["hive", "sqlite", "mysql"])
@pytest.mark.parametrize(
    "query,question,expected",
    [
        (PAIR, PAIR_Q, [("10", "2", 2)]),
        (
            PAIR.replace(
                "GROUP BY first_key,second_key", "GROUP BY a.ds,MIN(a.book_id),MAX(a.book_id)"
            ),
            PAIR_Q,
            [("10", "2", 2)],
        ),
        (COHORT, COHORT_Q, [(1, 3, 2), (2, 1, 0)]),
        (DAY, DAY_Q, [(2, 3, 17), (3, 1, 15)]),
        (RANK, RANK_Q, [(3, 1, 4, 3), (8, 2, 5, 1)]),
        (MIN, MIN_Q, [(10, 1, 22)]),
        (AREA, AREA_Q + "排除省编码为空的记录。", [(1, 9, 5, 0), (2, 9, 10, 4), (3, 9, 0, 10)]),
        (MEAN, MEAN_Q, [("F", 1, 2, 2.5), ("M", 1, 1, 0.0), ("M", 2, 1, 1.0)]),
    ],
)
def test_repaired_results(db, schema, query, question, expected, dialect):
    original = deepcopy(schema)
    repaired = repair_warehouse(query, dialect, schema, question)
    assert repaired and repaired[1]
    assert schema == original
    cursor = db.execute(repaired[0])
    if query == AREA:
        assert cursor.description[0][0] == "day_paid"
    assert sorted(cursor) == expected
    assert repair_warehouse(repaired[0], dialect, schema, question) is None


@pytest.mark.parametrize(
    "query,question",
    [
        (PAIR.replace("a.book_id<b.book_id", "a.book_id!=b.book_id"), PAIR_Q),
        (PAIR.replace("a.ds=b.ds", "a.ds<b.ds"), PAIR_Q),
        (PAIR.replace("first_key", "member_id"), PAIR_Q),
        (PAIR, PAIR_Q + "每天分别列出。"),
        (DAY.replace("n>0", "n>2"), DAY_Q),
        (DAY.replace("GROUP BY", "WHERE r.val>0 GROUP BY"), DAY_Q),
        (DAY.replace("r.at_time", "r.sale_id"), DAY_Q),
        (DAY, DAY_Q + "仅统计成功退款。"),
        (COHORT.replace("ds>opened", "ds>=opened"), COHORT_Q),
        (COHORT.replace("THEN member_id END", "THEN member_id ELSE 0 END"), COHORT_Q),
        (COHORT, COHORT_Q + "要求首日有记录。"),
        (RANK + " AND pos<=5", RANK_Q),
        (RANK.replace("LAG(pos)", "LAG(pos,2)"), RANK_Q),
        (RANK.replace("BY business_day", "BY business_day DESC"), RANK_Q),
        (MIN, MIN_Q.replace("三", "四")),
        (MIN.replace(">=3", ">3"), MIN_Q),
        (MIN + " LIMIT 10", MIN_Q),
        (MEAN.replace("LEFT JOIN", "JOIN"), MEAN_Q),
        (MEAN.replace("GROUP BY", "WHERE r.val>0 GROUP BY"), MEAN_Q),
        (MEAN.replace("SUM(r.val)", "COUNT(r.sale_id)"), MEAN_Q),
        (AREA.replace("FROM returns", "FROM returns WHERE val>0"), AREA_Q),
        (AREA.replace("s.ds=l.ds", "s.ds>l.ds"), AREA_Q),
        (AREA.replace("s.member_id=l.place_code", "s.sale_id=l.place_code"), AREA_Q),
        (AREA.replace("IS NOT NULL", "IS NOT NULL OR l.ds=1"), AREA_Q),
        (AREA.replace("FROM returns", "FROM db.returns"), AREA_Q),
        (AREA, AREA_Q + "分区必须一致。"),
        (AREA + "; SELECT 1", AREA_Q),
    ],
)
def test_rejects_conflicting_scope_and_conditions(schema, query, question):
    assert repair_warehouse(query, "hive", schema, question) is None


@pytest.mark.parametrize("case", ["role", "tenant", "scope", "path", "partition", "declared"])
def test_region_requires_one_unambiguous_base_path(schema, case):
    cols = schema["columns"]
    if case == "role":
        cols.append(
            dict(table_name="member_info", column_name="home_place_code", column_type="INT")
        )
    elif case == "tenant":
        cols.append(dict(table_name="member_info", column_name="tenant_id", column_type="INT"))
    elif case == "scope":
        for table in schema["tables"]:
            table["database_name"] = "one" if table["table_name"] == "member_info" else "two"
    elif case == "path":
        schema["tables"].append(dict(table_name="members"))
        cols.extend(
            [dict(c, table_name="members") for c in cols if c["table_name"] == "member_info"]
        )
    elif case == "partition":
        next(c for c in cols if c["table_name"] == "place_info" and c["column_name"] == "ds")[
            "is_partition"
        ] = True
    else:
        schema["relationships"] = [dict(from_table="sales", to_table="member_info")]
    assert repair_warehouse(AREA, "hive", schema, AREA_Q) is None


@pytest.mark.parametrize(
    "extra,keep",
    [
        ("", True),
        ("省编码缺失仍保留。", True),
        ("不排除空省份。", True),
        ("省编码不要求非空。", True),
        ("只列有退款的日期和省份组合。", True),
        ("按省编码非空的数据统计。", False),
        ("省编码不为 NULL。", False),
        ("忽略缺失省份。", False),
    ],
)
def test_null_group_uses_explicit_region_scope(db, schema, extra, keep):
    sql, notes = repair_warehouse(AREA, "hive", schema, AREA_Q + extra)
    expected = {(1, 9, 5, 0), (2, 9, 10, 4), (3, 9, 0, 10)}
    if keep:
        expected.add((2, None, 0, 3))
    assert set(db.execute(sql)) == expected
    assert notes
