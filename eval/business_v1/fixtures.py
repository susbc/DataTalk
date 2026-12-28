"""独立内存库。除项目种子外，下面各行均为虚构的反例。"""

import json
import re
from contextlib import contextmanager

from core.history.sqlite_client import SQLiteClient

from . import HERE
from .warehouse import fill


def _augment(db):
    # 工单、订单、评分并列，流失与是否下单相互独立。
    db.executemany(
        "INSERT INTO users VALUES (?,?,?,?,?,?)",
        [
            (91001, 80, 3, 0, "2025-01-01", 0),
            (91002, 85, 3, 5, "2025-03-31", 1),
            (91003, 85, 3, 5, "2025-04-01", 0),
            (91004, 20, 0, 20, "2024-12-31", 1),
            (91005, 25, 4, 20, "2025-02-01", 0),
            (91006, 25, 4, 20, "2025-01-15", 0),
            (91007, 97, 1, 0, "2025-09-20", 1),
        ],
    )
    accounts = [
        # 账号后缀、类型、币种、渠道、风险、状态、可用额、冻结额、是否删除
        ("A", 1, "CNY", "APP", 1, 1, 1250000, 100, 0),
        ("B", 1, "CNY", "APP", 3, 2, 1250000, 0, 0),
        ("C", 2, "USD", "APP", 2, 1, 300, 5, 0),
        ("D", 3, "USD", "PC", 1, 1, 300, 5, 0),
        ("E", 2, "CNY", "PC", 2, 1, 5555000, 90, 1),
        ("F", 2, "CNY", "H5", 2, 1, 980000, 0, 0),
        ("G", 1, "CNY", "H5", 3, 3, 7, 3, 0),
        ("H", 1, "USD", "APP", 3, 1, 400, 0, 0),
        ("I", 1, "CNY", "PC", 1, 1, 980000, 0, 0),
        ("J", 1, "CNY", "H5", 2, 1, 0, 0, 0),
        ("K", 1, "CNY", "H5", 2, 2, 0, 0, 0),
        ("L", 1, "CNY", "H5", 2, 1, 0, 0, 1),
    ]
    opened = "2024-01-01 09:00:00"
    db.executemany(
        """INSERT INTO user_account
        (user_id,account_no,account_type,currency_code,open_channel,risk_level,account_status,
         balance,frozen_balance,is_deleted,total_income,total_expense,create_time,update_time)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            (
                "U-" + key,
                "AC-" + key,
                kind,
                cur,
                channel,
                risk,
                status,
                bal,
                frozen,
                deleted,
                bal + frozen + 21,
                21,
                opened,
                opened,
            )
            for key, kind, cur, channel, risk, status, bal, frozen, deleted in accounts
        ],
    )
    # 目标编码相同但对象类型不同，删除标记分别出现在连接的两端。
    later = "2025-04-01 09:00:00"
    expiry = "2027-01-01 00:00:00"
    db.executemany(
        """INSERT INTO risk_blacklist
        (target_id,target_type,risk_level,block_scene,block_reason,expire_time,create_operator,
         is_deleted,create_time,update_time) VALUES (?,?,?,?,'fixture',?,?,?,?,?)""",
        [
            ("U-A", 1, 2, "提现", expiry, "reviewer1", 0, later, later),
            ("U-A", 2, 1, "转账", None, "reviewer2", 0, later, later),
            ("U-B", 1, 3, "全部交易", None, "reviewer1", 0, opened, opened),
            ("U-C", 1, 1, "转账", None, "reviewer2", 1, later, later),
            ("U-D", 2, 2, "提现", expiry, "reviewer2", 0, later, later),
            ("U-E", 1, 3, "提现", None, "reviewer2", 0, later, later),
            ("U-F", 1, 1, "充值", None, "reviewer3", 0, later, later),
            ("U-MISSING", 1, 2, "转账", None, "reviewer1", 0, later, later),
            ("192.0.2.4", 3, 1, "转账", "2025-02-11", "reviewer1", 0, opened, opened),
            ("192.0.2.5", 3, 3, "转账", "2024-08-01", "reviewer1", 1, opened, opened),
        ],
    )
    # 同一时间多笔流水，跨币种、失配、失败、不同对手方与无流水账户。
    flows = [
        # 账号、对方、类型、状态、本金、费用、币种、渠道、删除、风控结果
        ("A", None, 1, 2, 400, 0, "CNY", "wechat", 0, 1),
        ("A", "B", 3, 2, 90, 3, "CNY", "alipay", 0, 1),
        ("B", "A", 4, 2, 90, 0, "CNY", "alipay", 0, 1),
        ("A", None, 2, 2, 10000, 80, "CNY", "unionpay", 0, 1),
        ("B", None, 1, 3, 88, 0, "CNY", "wechat", 0, 2),
        ("B", None, 1, 1, 55, 0, "USD", "alipay", 0, 3),
        ("C", None, 2, 2, 800, 6, "USD", "unionpay", 0, 1),
        ("C", None, 1, 2, 700, 4, "CNY", "unionpay", 0, 1),
        ("C", "D", 3, 2, 800, 6, "USD", "unionpay", 0, 1),
        ("C", "E", 3, 2, 100, 0, "USD", "wechat", 0, 1),
        ("D", "C", 4, 2, 800, 1, "USD", "wechat", 0, 1),
        ("E", "B", 3, 2, 600000, 200, "CNY", "wechat", 0, 1),
        ("F", None, 2, 2, 80000, 80, "CNY", "unionpay", 0, 1),
        ("G", None, 1, 3, 300, 0, "CNY", "unionpay", 0, 1),
        ("G", None, 1, 2, 999999, 99, "CNY", "alipay", 1, 1),
        ("X", "G", 3, 2, 177, 0, "CNY", "wechat", 0, 1),
        ("I", "X", 3, 2, 177, 0, "CNY", "wechat", 0, 1),
        ("I", None, 1, 3, 18, 0, "CNY", "wechat", 1, 1),
    ]
    for i, (key, peer, kind, status, amount, fee, cur, channel, deleted, risk) in enumerate(flows):
        ts = "2024-01-01 14:00:00" if i < 4 else "2025-04-03 14:00:00"
        db.execute(
            """INSERT INTO transaction_record
            (trans_no,out_trans_no,account_no,opposite_account_no,trans_type,trans_status,
             trans_amount,fee_amount,actual_amount,balance_after,currency_code,pay_channel,
             is_deleted,risk_verify_result,create_time,update_time,order_batch_no,trans_desc)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'fixture')""",
            (
                f"TX-{i:02}",
                None if i == 4 else "" if i == 5 else f"EXT-{i}",
                "AC-" + key,
                "AC-" + peer if peer else None,
                kind,
                status,
                amount,
                fee,
                amount - fee if status == 2 else 0,
                73 + i,
                cur,
                channel,
                deleted,
                risk,
                ts,
                ts,
                "batch" if i % 2 else None,
            ),
        )


def _warehouse(db, variant):
    schema = json.loads((HERE / "warehouse_schema.json").read_text())

    def quoted(name):
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", name):
            raise ValueError(name)
        return f'"{name}"'

    tables = [t["table_name"] for t in schema["tables"]]
    for table in tables:
        cols = []
        for c in schema["columns"]:
            if c["table_name"] == table:
                dtype = c["column_type"].upper()
                kind = "INTEGER" if "INT" in dtype else "REAL" if "DECIMAL" in dtype else "TEXT"
                cols.append(f"{quoted(c['column_name'])} {kind}")
        db.execute(f"CREATE TABLE {quoted(table)} ({', '.join(cols)})")
    fill(db, variant)
    return tables


@contextmanager
def fixture(dialect, variant):
    client = SQLiteClient(":memory:")
    if not client.connect():
        raise RuntimeError("无法创建内存库")
    try:
        with client.get_connection() as conn:
            raw = conn.connection.dbapi_connection
            if dialect == "hive":
                tables = _warehouse(raw, variant)
            else:
                tables = [t["table_name"] for t in client.get_schema_snapshot()["tables"]]
                if variant:
                    _augment(raw)
            raw.execute("PRAGMA query_only=ON")
        yield client, tables
    finally:
        client.close()
