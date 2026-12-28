"""Two deterministic, fictional warehouse snapshots for result-based acceptance tests.

All timestamps are local strings. Orders contain one product, with a final payment
that need not equal its list price. Each refund row contributes once. Sales reports
attribute refunds to the order date, while the refund table uses the refund date.
One current dimension row per key, one detail row per order. No external reads.
"""

from datetime import datetime, timedelta
import sqlite3


_SNAPSHOT = "2026-12-15"
# City 5 has registered users but no orders in the first set. City 6 is empty.
_CITIES = (
    ("C1", "珊瑚市", "P1", "海湾省"),
    ("C2", "白帆市", "P1", "海湾省"),
    ("C3", "云涧市", "P2", "银山省"),
    ("C4", "星谷市", "P2", "银山省"),
    ("C5", "鸣沙市", "P3", "西陆省"),
    ("C6", "飞泉市", "P4", "林海省"),
)
# (user name, gender, city number in variant 0, city number in variant 1)
_USERS = (
    ("阿桥", "F", 1, 3),
    ("小兰", "F", 1, 2),
    ("阿叶", "M", 3, 3),
    ("东东", "M", 2, 4),
    ("小兰", "M", 3, 2),
    ("阿麦", "F", 4, 5),
    ("春雨", "M", 1, 5),
    ("冬青", "F", 5, 4),
    ("星星", "F", 4, 1),
    ("阿海", "M", 2, 3),
    ("山川", "F", 5, 1),
    ("星星", "M", 3, 3),
)
# (product name, category code, category name, prices in the two snapshots)
_PRODUCTS = (
    ("笔记本", "K1", "文具", 32, 38),
    ("铅笔", "K1", "文具", 12, 12),
    ("墨水", "K1", "文具", 21, 44),
    ("水杯", "K2", "家居", 52, 81),
    ("台灯", "K2", "家居", 125, 105),
    ("花瓶", "K2", "家居", 52, 52),
    ("背包", "K3", "户外", 210, 210),
    ("帽子", "K3", "户外", 65, 72),
    ("毛线", "K4", "手工", 36, 39),
    ("围巾", "K3", "户外", 88, 65),
)
# (user, product, day relative to Dec 1, discount in quarter units,
#  successive refunds in quarter units). Empty tuple means no refund.
_BASE = (
    (1, 1, -33, 0, ()),
    (2, 1, -28, 8, (20,)),
    (3, 8, -18, 0, ()),
    (4, 7, -13, 160, (240, 100)),
    (1, 2, -8, 3, ()),
    (5, 7, -6, 200, ()),
    (3, 3, -1, 16, (4,)),
    (1, 4, 0, 0, (120, 88)),
    (2, 5, 0, 40, ()),
    (1, 1, 0, 0, (64,)),
    (6, 5, 0, 32, ()),
    (4, 3, 1, 0, (48,)),
    (1, 4, 1, 28, ()),
    (5, 5, 1, 60, (100,)),
    (2, 4, 2, 0, ()),
    (3, 4, 2, 0, (40, 20)),
    (6, 4, 2, 24, ()),
    (6, 2, 2, 0, ()),
    (4, 8, 4, 0, ()),
    (1, 2, 4, 48, ()),
    (7, 7, 4, 0, ()),
    (4, 3, 4, 4, (40, 40)),
    (5, 3, 4, 2, ()),
    (5, 5, 5, 60, ()),
    (3, 8, 6, 12, (100,)),
    (9, 7, 7, 44, (160,)),
    (9, 7, 7, 80, ()),
    (2, 8, 8, 0, ()),
    (1, 4, 10, 4, ()),
    (7, 8, 10, 8, ()),
    (9, 1, 12, 12, ()),
    (3, 1, 14, 0, ()),
)
_EXTRA = (
    (8, 5, -14, 40, ()),
    (9, 10, -1, 8, (16, 64)),
    (8, 4, 0, 44, (90, 100)),
    (3, 5, 1, 0, ()),
    (2, 10, 1, 2, ()),
    (3, 10, 1, 144, (12,)),
    (3, 2, 2, 0, ()),
    (6, 1, 3, 0, ()),
    (9, 3, 6, 3, (4, 20)),
    (4, 10, 8, 4, ()),
    (8, 10, 10, 8, ()),
    (7, 5, 13, 0, (100,)),
)


def fill(conn: sqlite3.Connection, variant: int) -> None:
    """Populate 16 existing empty tables. The caller owns the transaction."""
    if variant not in (0, 1):
        raise ValueError("variant must be 0 or 1")
    conn.executemany(
        "INSERT INTO city_info (city_code, city_name, province_code, province_name, dt) "
        "VALUES (?, ?, ?, ?, ?)",
        [(*row, _SNAPSHOT) for row in _CITIES],
    )
    conn.executemany(
        "INSERT INTO user_info (user_id, user_name, gender, city_code, register_time, dt) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                f"U{i:02}",
                name,
                gender,
                f"C{cities[variant]}",
                f"2026-03-{2 * i:02} 10:15:00",
                _SNAPSHOT,
            )
            for i, (name, gender, *cities) in enumerate(_USERS, 1)
        ],
    )
    conn.executemany(
        "INSERT INTO goods_info (goods_id, goods_name, category_id, category_name, price, dt) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (f"G{i:02}", name, code, category, prices[variant], _SNAPSHOT)
            for i, (name, code, category, *prices) in enumerate(_PRODUCTS, 1)
        ],
    )
    rows = _BASE if not variant else _BASE[1:] + _EXTRA
    for i, (user, product, days, discount, refunds) in enumerate(rows):
        timestamp = datetime(2026, 12, 1, 8) + timedelta(days=days, minutes=17 * i)
        # IDs are not chronological. A purchase may be free or refunded in full.
        oid = f"O{(29 * i + 51) % 97:03}"
        payment = _PRODUCTS[product - 1][3 + variant] - discount / 4
        if sum(refunds) / 4 > payment:
            raise ValueError("refund exceeds the order payment")
        conn.execute(
            "INSERT INTO user_order (order_id,user_id,goods_id,pay_amount,pay_status,create_time,dt) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                oid,
                f"U{user:02}",
                f"G{product:02}",
                payment,
                "paid",
                str(timestamp),
                str(timestamp.date()),
            ),
        )
        for j, amount in enumerate(refunds):
            when = timestamp + timedelta(days=i % 3 + j, hours=1)
            conn.execute(
                "INSERT INTO order_refund (refund_id,order_id,refund_amount,refund_status,refund_time,dt) "
                "VALUES (?,?,?,?,?,?)",
                (f"R{i:02}{j}", oid, amount / 4, "refunded", str(when), str(when.date())),
            )
    for statement in _ROLLUPS:
        conn.execute(statement)


_ROLLUPS = (
    """INSERT INTO dim_city_snapshot (city_name,city_code,province_name,province_code,dt)
       SELECT city_name,city_code,province_name,province_code,dt FROM city_info""",
    """INSERT INTO dim_user_zip (user_id,user_name,gender,city_code,register_time,start_date,end_date)
       SELECT user_id,user_name,gender,city_code,register_time,DATE(register_time),'9999-12-31'
       FROM user_info""",
    """INSERT INTO dim_goods_zip (goods_id,goods_name,category_id,category_name,price,start_date,end_date)
       SELECT goods_id,goods_name,category_id,category_name,price,'2026-01-01','9999-12-31'
       FROM goods_info""",
    """INSERT INTO dwd_order_detail (order_id,user_id,user_name,gender,city_code,goods_id,goods_name,
          category_id,category_name,pay_status,pay_amount,refund_status,refund_amount,
          net_sales_amount,create_time,dt)
       SELECT o.order_id,o.user_id,u.user_name,u.gender,u.city_code,o.goods_id,g.goods_name,
          g.category_id,g.category_name,o.pay_status,o.pay_amount,r.refund_status,
          COALESCE(r.amt,0),o.pay_amount-COALESCE(r.amt,0),o.create_time,o.dt
       FROM user_order o JOIN user_info u ON o.user_id=u.user_id
       JOIN goods_info g ON o.goods_id=g.goods_id
       LEFT JOIN (
           SELECT order_id,MAX(refund_status) AS refund_status,SUM(refund_amount) AS amt
           FROM order_refund GROUP BY order_id
       ) r ON o.order_id=r.order_id""",
    """INSERT INTO dwm_user_daily_d (dt,user_id,day_order_cnt,day_pay_amount,first_order_date,last_order_date)
       SELECT dt,user_id,COUNT(*),SUM(pay_amount),MIN(dt) OVER (PARTITION BY user_id),dt
       FROM user_order GROUP BY dt,user_id""",
    """INSERT INTO dwm_order_agg_d (dt,user_id,city_code,category_id,category_name,order_cnt,
          buyer_cnt,pay_amount,refund_amount,net_sales_amount)
       SELECT dt,user_id,city_code,category_id,category_name,COUNT(*),COUNT(DISTINCT user_id),
          SUM(pay_amount),SUM(refund_amount),SUM(net_sales_amount)
       FROM dwd_order_detail GROUP BY dt,user_id,city_code,category_id,category_name""",
    """INSERT INTO dws_category_sales_d (dt,category_id,category_name,order_cnt,buyer_cnt,
          pay_amount,refund_amount,net_sales_amount)
       SELECT dt,category_id,category_name,COUNT(*),COUNT(DISTINCT user_id),
          SUM(pay_amount),SUM(refund_amount),SUM(net_sales_amount)
       FROM dwd_order_detail GROUP BY dt,category_id,category_name""",
    """INSERT INTO dws_city_sales_d (dt,city_code,city_name,province_name,order_cnt,buyer_cnt,
          pay_amount,refund_amount,net_sales_amount)
       SELECT d.dt,c.city_code,c.city_name,c.province_name,COUNT(*),COUNT(DISTINCT d.user_id),
          SUM(d.pay_amount),SUM(d.refund_amount),SUM(d.net_sales_amount)
       FROM dwd_order_detail d JOIN city_info c ON d.city_code=c.city_code
       GROUP BY d.dt,c.city_code,c.city_name,c.province_name""",
    """INSERT INTO dws_user_buy_summary (dt,user_id,user_name,gender,city_code,
          total_order_cnt,total_pay_amount,total_net_amount)
       SELECT MAX(u.dt),u.user_id,u.user_name,u.gender,u.city_code,COUNT(*),
          SUM(d.pay_amount),SUM(d.net_sales_amount)
       FROM dwd_order_detail d JOIN user_info u ON d.user_id=u.user_id
       GROUP BY u.user_id,u.user_name,u.gender,u.city_code""",
    """INSERT INTO ads_category_rank_d (dt,stat_date,category_id,category_name,net_sales_amount,rank_no)
       SELECT dt,dt,category_id,category_name,net_sales_amount,
          RANK() OVER(PARTITION BY dt ORDER BY net_sales_amount DESC)
       FROM dws_category_sales_d""",
    """INSERT INTO ads_business_dashboard_d
         (dt,stat_date,user_id,city_code,city_name,category_id,category_name,
          category_order_cnt,category_buyer_cnt,category_net_sales,city_order_cnt,city_net_sales,
          global_buyer_cnt,global_order_cnt,global_net_sales,total_order_cnt,total_pay_amount)
       SELECT a.dt,a.dt,a.user_id,a.city_code,c.city_name,a.category_id,a.category_name,
          k.order_cnt,k.buyer_cnt,k.net_sales_amount,c.order_cnt,c.net_sales_amount,
          d.buyers,d.orders,d.net,
          (SELECT COUNT(*) FROM user_order o WHERE o.user_id=a.user_id AND o.dt<=a.dt),
          (SELECT SUM(pay_amount) FROM user_order o WHERE o.user_id=a.user_id AND o.dt<=a.dt)
       FROM dwm_order_agg_d a
       JOIN dws_category_sales_d k ON a.dt=k.dt AND a.category_id=k.category_id
       JOIN dws_city_sales_d c ON a.dt=c.dt AND a.city_code=c.city_code
       JOIN (SELECT dt,COUNT(DISTINCT user_id) AS buyers,COUNT(*) AS orders,SUM(net_sales_amount) AS net
             FROM dwd_order_detail GROUP BY dt) d ON a.dt=d.dt""",
)
