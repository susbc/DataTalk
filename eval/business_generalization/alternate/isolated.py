"""Independent supplemental snapshot. No edits to the official snapshots or score.

From the project root, run PYTHONPATH=. .venv/bin/python -B /path/to/isolated.py
to verify the frozen sibling blind/ directory against this extra snapshot.
"""
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
import json
import sqlite3

from eval.business_v1.fixtures import SQLiteClient, fixture
from eval.business_v1.warehouse import _ROLLUPS


def _finance(conn):
    conn.executemany(
        "INSERT INTO users(user_id,rfm_score,orders_30d,support_tickets,event_date,is_churned)"
        " VALUES (?,?,?,?,'2025-07-01',?)",
        [(92001, 50, 4, 0, 0), (92002, 49, 0, 1, 0), (92003, 79, 4, 5, 1),
         (92004, 80, 0, 2, 1), (92005, 60, 2, 4, 0), (92006, 60, 8, 5, 0),
         (92007, 48, 1, 7, 1), (92008, 91, 3, 0, 1), (92009, 57, 0, 8, 1)],
    )
    opened = "2025-02-11 07:00:00"
    accounts = [
        ("W", "CNY", 1, 1980000, 20000, 0), ("Y", "CNY", 2, 2300000, 0, 0),
        ("Z", "CNY", 3, 1000000, 1500000, 0), ("V", "CNY", 2, 2000000, 0, 0),
        ("F", "CNY", 3, 9900000, 0, 1), ("D", "USD", 2, 5500000, 0, 0),
        ("X", "CNY", 1, 400, 25, 0), ("K", "CNY", 3, 0, 10, 0),
    ]
    conn.executemany(
        """INSERT INTO user_account
           (account_no,user_id,currency_code,risk_level,balance,frozen_balance,is_deleted,
            total_income,total_expense,open_channel,create_time,update_time)
           VALUES(?,?,?,?,?,?,?,?,0,'PC',?,?)""",
        [("BX-"+k, "BH-"+k, cur, risk, bal, frz, flag, bal+frz, opened, opened)
         for k, cur, risk, bal, frz, flag in accounts],
    )
    expiry = "2026-11-11 10:00:00"
    entries = [
        ("BX-Y", 2, 3, expiry, "audit-A", 0), ("BX-Z", 2, 1, None, "audit-A", 0),
        ("BX-F", 2, 3, None, "audit-C", 0), ("BX-W", 2, 3, None, "audit-C", 1),
        ("BH-D", 1, 3, expiry, "audit-B", 0), ("BX-D", 2, 1, None, "audit-B", 1),
        ("BH-Z", 2, 1, None, "audit-D", 0), ("BH-Y", 1, 3, None, "audit-D", 1),
    ]
    conn.executemany(
        """INSERT INTO risk_blacklist
           (target_id,target_type,risk_level,block_scene,block_reason,expire_time,
            create_operator,is_deleted,create_time,update_time)
           VALUES(?,?,?,'转账','边界核对',?,?,?,?,?)""",
        [(*row, opened, opened) for row in entries],
    )
    # Account, peer, kind, status, channel, currency, principal, fee, external ref,
    # batch ref, deletion flag, day. Row times differ even on a shared day.
    flows = [
        ("W", None, 1, 2, "wechat", "CNY", 800, 0, "Q1", None, 0, 12),
        ("W", None, 1, 2, "wechat", "CNY", 200, 0, "", "B1", 0, 12),
        ("W", "Y", 3, 2, "wechat", "CNY", 75, 3, "", "", 0, 12),
        ("W", "Y", 3, 2, "wechat", "CNY", 75, 1, None, "B2", 0, 12),
        ("W", None, 2, 2, "wechat", "USD", 200, 8, None, None, 0, 12),
        ("W", None, 2, 2, "wechat", "CNY", 150, 0, "Q2", "", 0, 13),
        ("W", None, 2, 3, "wechat", "CNY", 45, 0, "Q3", "B3", 0, 12),
        ("W", "Y", 3, 2, "alipay", "CNY", 1300, 6, "Q4", None, 1, 12),
        ("Y", None, 1, 3, "unionpay", "CNY", 1500, 0, "", None, 0, 12),
        ("Y", "V", 3, 2, "alipay", "CNY", 130, 2, "Q5", "B4", 0, 12),
        ("Z", None, 1, 2, "alipay", "CNY", 1800, 0, None, "B5", 1, 12),
        ("Z", "F", 3, 2, "alipay", "CNY", 30, 2, "Q6", None, 0, 12),
        ("V", "Z", 3, 2, "unionpay", "CNY", 185, 3, None, "", 0, 12),
        ("D", None, 1, 2, "unionpay", "USD", 1000, 7, "Q7", "", 0, 12),
        ("D", None, 2, 1, "unionpay", "USD", 150, 0, None, None, 0, 12),
        ("F", None, 2, 3, "wechat", "CNY", 750, 0, "Q8", "B6", 0, 12),
        ("X", None, 1, 2, "unionpay", "CNY", 300, 1, "Q9", "", 1, 12),
    ]
    for i, (k, peer, kind, status, channel, cur, amt, fee, ext, batch, flag, day) in enumerate(flows):
        ts = f"2025-02-{day:02} 08:{i:02}:00"
        conn.execute(
            """INSERT INTO transaction_record
               (trans_no,account_no,opposite_account_no,trans_type,trans_status,pay_channel,
                currency_code,trans_amount,fee_amount,actual_amount,out_trans_no,order_batch_no,
                is_deleted,create_time,update_time,balance_after,trans_desc)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'边界核对')""",
            (f"BXTX{i:02}", "BX-"+k, "BX-"+peer if peer else None, kind, status, channel, cur,
             amt, fee, amt-fee if status == 2 else 0, ext, batch, flag, ts, ts, 500+i),
        )


def _warehouse(conn):
    conn.executemany(
        "INSERT INTO user_info(user_id,user_name,gender,city_code,register_time,dt)"
        " VALUES (?,?,?,?,'2026-02-01 12:00:00','2026-12-15')",
        [("N1", "小兰", "F", "C1"), ("N2", "清风", "M", "C1"),
         ("N3", "小兰", "F", "C4"), ("N4", "小池", "M", "C2")],
    )
    orders = [
        ("N1", "G01", 11, 25, [(12, 5), (12, 10)]),
        ("N1", "G01", 11, 27, []), ("N1", "G01", 12, 18, []),
        ("N1", "G02", 12, 12, [(12, 12)]), ("N1", "G04", 13, 47, []),
        ("N2", "G03", 12, 44, [(13, 10)]), ("N2", "G04", 13, 50, [(14, 50)]),
        ("N3", "G01", 12, 38, []), ("N3", "G02", 12, 10, []),
        ("N4", "G09", 13, 32, [(13, 9)]), ("N4", "G09", 14, 30, []),
    ]
    for i, (buyer, product, day, amount, refunds) in enumerate(orders):
        oid = f"NB{i:02}"
        date = f"2026-12-{day:02}"
        conn.execute(
            "INSERT INTO user_order(order_id,user_id,goods_id,pay_amount,pay_status,create_time,dt)"
            " VALUES(?,?,?,?,'paid',?,?)",
            (oid, buyer, product, amount, f"{date} 09:{i:02}:00", date),
        )
        for part, (when, value) in enumerate(refunds):
            date = f"2026-12-{when:02}"
            conn.execute(
                "INSERT INTO order_refund(refund_id,order_id,refund_amount,refund_status,refund_time,dt)"
                " VALUES(?,?,?,'refunded',?,?)",
                (f"NR{i:02}-{part}", oid, value, f"{date} 15:{part:02}:00", date),
            )
    # Recompute every derived layer from the modified base only in the private copy.
    for name in ("dim_city_snapshot", "dim_user_zip", "dim_goods_zip", "dwd_order_detail",
                 "dwm_user_daily_d", "dwm_order_agg_d", "dws_category_sales_d", "dws_city_sales_d",
                 "dws_user_buy_summary", "ads_category_rank_d", "ads_business_dashboard_d"):
        conn.execute("DELETE FROM " + name)
    for sql in _ROLLUPS:
        conn.execute(sql)


def _guard(action, name, arg, database, origin):
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and name.lower() in ("query_only", "writable_schema") and arg is not None:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def challenge(kind):
    """Yield the same client/table interface as fixture(), isolated and read-only."""
    if kind not in ("mysql", "hive"):
        raise ValueError("Expected mysql or hive")
    client = SQLiteClient(":memory:")
    if not client.connect():
        raise RuntimeError("Cannot create supplemental database")
    try:
        with client.get_connection() as target:
            raw = target.connection.dbapi_connection
            with fixture(kind, 1) as (source, names), source.get_connection() as cx:
                cx.connection.dbapi_connection.backup(raw)
            with raw:
                (_finance if kind == "mysql" else _warehouse)(raw)
            raw.execute("PRAGMA query_only=ON")
            raw.set_authorizer(_guard)
        yield client, list(names)
    finally:
        client.close()


def _verify():
    """Only diagnostics for the supplemental data. No changes to official scoring."""
    import runpy
    from eval.business_v1 import digest, dialect
    from eval.business_v1.score import _check, _executor, _reference, _translation, _values

    frozen = Path(__file__).resolve().parent.parent / "blind"

    def require(ok, stage):
        if not ok:
            raise RuntimeError(stage)

    require(digest(frozen / "sha256.json") ==
            "07b9f6bf695a882f6c7c66ea8ba7c90fde0e6f95aab129652a14b2d924c40667", "manifest")
    for name, value in json.loads((frozen / "sha256.json").read_text()).items():
        require(digest(frozen / name) == value, "content digest")
    cases = json.loads((frozen / "cases.json").read_text())
    contrasts = runpy.run_path(str(frozen / "check.py"))["CHANGES"]
    require(len(cases) == len(contrasts) == 18, "case count")
    total = 0
    with ExitStack() as stack:
        for kind in ("mysql", "hive"):
            base = [stack.enter_context(fixture(kind, variant)) for variant in (0, 1)]
            variants = [stack.enter_context(challenge(kind)) for _ in range(2)]
            for client, names in variants:
                require(names == base[1][1], "table names")
                with client.get_connection() as cx:
                    raw = cx.connection.dbapi_connection
                    require(raw.execute("PRAGMA query_only").fetchone() == (1,), "query_only")
                    for statement in ("PRAGMA query_only=OFF", "CREATE TABLE _read_only_probe(k INT)"):
                        try:
                            raw.execute(statement)
                        except sqlite3.DatabaseError:
                            continue
                        raise RuntimeError("write unexpectedly allowed")
            engine = _executor(variants[0][0])
            for case, (before, after) in zip(cases, contrasts, strict=True):
                if dialect(case["id"]) != kind:
                    continue
                key = case["id"]
                x, y, first, second = [
                    _values(_reference(case, db, names)) for db, names in base + variants
                ]
                require(first and Counter(first) not in [Counter(x), Counter(y)], key + " extra variation")
                require(first == second, key + " repeatability")
                ref = case["reference"]
                require(ref.count(before) == 1, key + " contrast")
                for sql, verdict in ((ref, "correct"), (ref.replace(before, after), "mismatch")):
                    converted = _translation(sql, kind)
                    require(converted, key + " dialect")
                    result, _ = _check(case, converted, engine, variants[0][1])
                    require(result["stage"] == verdict, key + " " + verdict)
                total += 1
    require(total == len(cases), "missing cases")
    print(json.dumps(dict(cases=total, distinct_from_both=total, references_passed=total,
                          negative_rejected=total, repeatable=total, read_only=True)))


if __name__ == "__main__":
    _verify()
