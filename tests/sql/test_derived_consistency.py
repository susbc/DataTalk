"""生成后计量单位、列绑定、左右边界和反例。"""

from contextlib import closing
import sqlite3
import pytest

from core.sql.contract_repair import repair_contract
from core.sql.account_consistency import repair_account
from core.sql.derived_consistency import repair_derived
from core.sql.semantic_repair import repair_generation


@pytest.fixture
def catalog():
    groups = {
        "people": {"who": "用户ID", "x": "得分", "n": "标签"},
        "sales": {"book_id": "商品ID", "sale_id": "订单ID", "who": "用户ID"},
        "book_info": {"book_id": "商品ID", "cat_code": "品类编码", "name": "品类名称"},
        "refunds": {"sale_id": "订单ID", "serial": "退款单ID"},
    }
    return dict(
        tables=[dict(table_name=t) for t in groups],
        columns=[
            dict(table_name=t, column_name=k, column_type="INT", column_comment=v)
            for t, g in groups.items()
            for k, v in g.items()
        ],
    )


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
        CREATE TABLE people(who,x,n);
        CREATE TABLE sales(book_id,sale_id,who);
        CREATE TABLE book_info(book_id,cat_code,name);
        CREATE TABLE refunds(sale_id,serial);
        INSERT INTO people VALUES(11,4,0),(12,9,1),(13,8,1);
        INSERT INTO sales VALUES(1,100,11),(1,101,12),(2,102,12),(3,103,13);
        INSERT INTO book_info VALUES(1,9,'文学'),(2,9,'文学'),(3,5,'历史'),(4,9,'文学');
        INSERT INTO refunds VALUES(100,1),(100,2),(100,3),(102,4),(103,5);
        PRAGMA query_only = ON;
        """)
        yield conn


RATIO = "SELECT CAST(SUM(CASE WHEN n=1 THEN 1 ELSE 0 END) AS DECIMAL(9,4))/COUNT(who) AS share FROM people"
ONE = "SELECT AVG(CASE WHEN a.n=1 THEN a.x END),AVG(CASE WHEN a.n=0 THEN a.x END),AVG(CASE WHEN a.n=1 THEN a.x END)-AVG(CASE WHEN a.n=0 THEN a.x END) FROM people GROUP BY 1"
ASK = "两组均分和分差放在同一行，第一列减第二列。"
LOOKUP = "按商品资料找买过的不同品类编码，排除买过历史的人。"
DIM = """SELECT u.who,COUNT(DISTINCT b.cat_code)
 FROM people u JOIN (SELECT DISTINCT who,book_id,cat_code FROM sales) b ON u.who=b.who
 WHERE u.who NOT IN (SELECT x.who FROM sales x JOIN book_info c ON c.book_id=x.book_id WHERE c.name='历史')
 GROUP BY u.who"""
ROWS = "找商品同时存在没退款与退款次数至少3次的订单，两种缺一不可，统计两项订单数。"
N = "SUM(CASE WHEN s.sale_id IS NULL THEN 1 ELSE 0 END)"
M = "SUM(CASE WHEN s.serial IS NOT NULL THEN 1 ELSE 0 END)"
EVENTS = f"""SELECT b.book_id,{N},{M} FROM book_info b LEFT JOIN
 (SELECT a.book_id,a.sale_id,r.serial FROM sales a JOIN refunds r ON r.sale_id=a.sale_id GROUP BY a.book_id,a.sale_id,r.serial) s
 ON s.book_id=b.book_id GROUP BY b.book_id HAVING {N}>=1 AND {M}>=1"""


@pytest.mark.parametrize(
    "expr", ["SUM(CASE WHEN n=1 THEN 1 ELSE 0 END)", "COUNT(CASE WHEN n=1 THEN who END)"]
)
def test_conditional_share(db, catalog, expr):
    sql = RATIO.replace("SUM(CASE WHEN n=1 THEN 1 ELSE 0 END)", expr)
    assert db.execute(sql).fetchone() == (0,)
    repaired, notes = repair_contract(
        sql, "sqlite", catalog, "按全部用户计算命中用户比例，输出小数。"
    )
    assert notes and db.execute(repaired).fetchone()[0] == pytest.approx(2 / 3)
    assert not repair_contract(repaired, "sqlite", catalog, "用户比例，输出小数。")


@pytest.mark.parametrize(
    "query", ["求占比，保留两位小数", "小数部分截断", "按整数取整", "计算总人数"]
)
def test_explicit_precision(catalog, query):
    assert not repair_contract(RATIO, "sqlite", catalog, query)


def test_two_scalars(db, catalog):
    sql, notes = repair_account(ONE, ASK, "sqlite", catalog)
    assert notes and db.execute(sql).fetchall() == [(8.5, 4, 4.5)]
    assert repair_account(sql, ASK, "sqlite", catalog) == (sql, [])


@pytest.mark.parametrize(
    "draft",
    [
        ONE.replace("a.n", "b.n"),
        ONE.replace("a.n", "a.missing"),
        ONE.replace("BY 1", "BY n"),
        ONE.replace("people", "people z"),
        ONE.replace("a.x END)-", "a.n END)-"),
    ],
)
def test_no_speculative_alias(draft, catalog):
    assert repair_account(draft, ASK, "sqlite", catalog) == (draft, [])


def test_reuse_dimension_link(db, catalog):
    sql, notes = repair_derived(DIM, LOOKUP, "sqlite", catalog)
    assert notes and db.execute(sql).fetchall() == [(11, 1), (12, 1)]
    assert not repair_derived(sql, LOOKUP, "sqlite", catalog)


def test_preserve_order_unit(db, catalog):
    sql, notes = repair_derived(EVENTS, ROWS, "sqlite", catalog)
    assert notes and db.execute(sql).fetchall() == [(1, 1, 1)]
    assert not repair_derived(sql, ROWS, "sqlite", catalog)
    assert not repair_generation(
        EVENTS, "sqlite", catalog, ROWS, binding_errors=[], allow_bridge=False
    )


@pytest.mark.parametrize(
    "draft,ask",
    [
        (DIM.replace("c.book_id=x.book_id", "c.book_id=x.sale_id"), LOOKUP),
        (DIM.replace("cat_code FROM", "cat_code,x FROM"), LOOKUP),
        (DIM.replace("FROM sales x", "FROM payments x"), LOOKUP),
        (DIM, LOOKUP + "租户范围"),
        (EVENTS.replace("r.sale_id=a.sale_id", "r.sale_id=a.book_id"), ROWS),
        (EVENTS, ROWS + "不要求同时满足"),
        (EVENTS, ROWS + "退款状态为成功"),
        (EVENTS, ROWS + "且至少2次"),
        (EVENTS.replace("s.serial IS NOT NULL", "s.sale_id IS NOT NULL"), ROWS),
    ],
)
def test_reject_other_constraints(draft, ask, catalog):
    assert not repair_derived(draft, ask, "sqlite", catalog)
