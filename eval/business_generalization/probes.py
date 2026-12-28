"""用最小内存表复核已知口径。只接受本地归档，独立于原有双快照评分。"""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import argparse

from core.sql.validator import is_safe_read_query, validate_query_scope
from eval.business_v1 import dialect, load_cases
from eval.business_v1.score import _translation
from eval.business_generalization import cases_for

PROBES = {
    "A62": (
        "订单数和工单数按用户预先统计，同额记录不可去重，未满足两个条件的用户不应计入",
        """
        CREATE TABLE users(user_id,orders_30d,support_tickets,is_churned,rfm_score,event_date);
        CREATE TABLE transaction_record(account_no,trans_no,create_time);
        INSERT INTO users VALUES (1,3,4,0,90,'2025-07-01'),(2,3,4,0,50,'2025-07-01');
        """,
        """
        INSERT INTO users VALUES (3,4,0,0,10,'2025-07-01'),(4,0,2,1,65,'2025-07-01'),
            (5,2,1,1,72,'2025-07-01');
        """,
    ),
    "D20": (
        "同城两位买家各买一种，合并后有两种商品，但两人均未达标",
        """
        CREATE TABLE user_info(user_id,city_code);
        CREATE TABLE user_order(user_id,goods_id);
        INSERT INTO user_info VALUES (1,'X'),(2,'Y'),(3,'Y');
        INSERT INTO user_order VALUES (1,'p'),(1,'q'),(2,'p'),(2,'p');
        """,
        "INSERT INTO user_order VALUES (3,'q')",
    ),
    "T64": (
        "同一账号发生不同币种的成功提现",
        """
        CREATE TABLE user_account(account_no,account_type,currency_code,is_deleted);
        CREATE TABLE transaction_record(account_no,trans_type,trans_status,currency_code,is_deleted,fee_amount,trans_amount);
        INSERT INTO user_account VALUES ('a',1,'CNY',0);
        INSERT INTO transaction_record VALUES ('a',2,2,'CNY',0,1,100);
        """,
        "INSERT INTO transaction_record VALUES ('a',2,2,'USD',0,3,500)",
    ),
    "D63": (
        "同类目另一订单只有零元退款",
        """
        CREATE TABLE user_order(order_id,goods_id);
        CREATE TABLE goods_info(goods_id,category_id,price);
        CREATE TABLE order_refund(order_id,refund_amount);
        INSERT INTO goods_info VALUES ('g1','x',55),('g2','x',90);
        INSERT INTO user_order VALUES ('o1','g1'),('o2','g2');
        INSERT INTO order_refund VALUES ('o1',5),('o1',8);
        """,
        "INSERT INTO order_refund VALUES ('o2',0)",
    ),
    "D64": (
        "假设宽表仍为旧类目，商品资料已更新",
        """
        CREATE TABLE user_order(order_id,user_id,goods_id,pay_amount);
        CREATE TABLE user_info(user_id,city_code);
        CREATE TABLE goods_info(goods_id,category_name);
        CREATE TABLE city_info(city_code,city_name);
        CREATE TABLE dwd_order_detail(order_id,user_id,goods_id,city_code,category_name,pay_amount);
        INSERT INTO city_info VALUES ('C','甲');
        INSERT INTO user_info VALUES ('u','C');
        INSERT INTO goods_info VALUES ('g1','文具'),('g2','文具');
        INSERT INTO user_order VALUES ('o1','u','g1',5),('o2','u','g2',15);
        INSERT INTO dwd_order_detail VALUES ('o1','u','g1','C','文具',5),('o2','u','g2','C','文具',15);
        """,
        "UPDATE goods_info SET category_name='日用' WHERE goods_id='g2'",
    ),
}



def _run_one(db, stmt, scope):
    if not stmt or not is_safe_read_query(stmt, "sqlite"):
        return {"error": "invalid"}
    if not validate_query_scope(stmt, allowed_tables=scope, allowed_schemas=[], dialect="sqlite")["valid"]:
        return {"error": "scope"}
    db.set_progress_handler(lambda: 1, 100000)
    try:
        return sorted(db.execute(stmt).fetchmany(501))
    except sqlite3.Error:
        return {"error": "execution"}
    finally:
        db.set_progress_handler(None, 0)


def run(before: Path, after: Path):
    cases = {c["id"]: c for c in load_cases() + cases_for("holdout")}
    output = {}
    for key, (scenario, setup, change) in PROBES.items():
        sql = {"reference": cases[key]["reference"]}
        for name, folder in [("before", before), ("after", after)]:
            if key != "D20":
                folder = folder / "independent" / folder.name.rsplit("-", 1)[-1]
            file = folder / "answers.jsonl"
            answer = next(x for x in map(json.loads, file.read_text().splitlines()) if x["id"] == key)
            valid = answer["status"] == "success" and answer["valid"] and answer.get("sql")
            sql[name] = _translation(answer["sql"], dialect(key)) if valid else None
        output[key] = {"scenario": scenario}
        for control in (True, False):
            with closing(sqlite3.connect(":memory:")) as db:
                db.executescript(setup)
                if not control:
                    db.executescript(change)
                db.execute("PRAGMA query_only=ON")
                scope = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                results = {name: _run_one(db, stmt, scope) for name, stmt in sql.items()}
                expected = results["reference"]
                if not expected or isinstance(expected, dict):
                    raise ValueError(f"参考查询无法验证 {key}")
                output[key]["control" if control else "probe"] = results
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    print(json.dumps(run(args.before, args.after), ensure_ascii=False, indent=2))
