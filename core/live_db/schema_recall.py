"""用当前连接的轻量目录检索候选表，只对入选表做完整反射。"""

from __future__ import annotations

import re
from contextlib import nullcontext

from core.sqlite_tables import SQLITE_KEY_KIND, annotate_column_key
from core.utils.deadline import remaining_seconds

# 只用于召回，不向提示词写入推断的业务定义，也不改变表的可见范围。
_ALIASES = {
    "订单": "order orders",
    "明细": "detail details items lines",
    "客户": "customer customers client clients",
    "用户": "user users",
    "账户": "account accounts acct",
    "账号": "account accounts acct",
    "交易": "transaction transactions trade trades txn",
    "流水": "flow flows ledger journal",
    "余额": "balance",
    "冻结": "freeze frozen",
    "风险": "risk",
    "黑名单": "blacklist",
    "商品": "product products goods sku",
    "城市": "city cities",
    "门店": "store stores shop shops",
    "库存": "inventory stock",
    "支付": "pay payment payments",
    "退款": "refund refunds",
    "销售": "sales sale",
    "金额": "amount",
    "销售额": "revenue amount gmv",
}

# 各查询只查指定 Schema 中的元数据。不同协议的目录函数和注释来源不同。
# 第一列是反射器使用的表名，后面三列仅用于打分、恢复表注释。
_CATALOG = {
    "sqlite": (
        """SELECT t.name, '', c.name, ''
           FROM main.sqlite_master t JOIN pragma_table_xinfo(t.name, 'main') c
           WHERE t.type = 'table' AND t.name IN :names""",
        "c.name",
    ),
    "mysql": (
        """SELECT c.table_name, t.table_comment, c.column_name, c.column_comment
           FROM information_schema.columns c JOIN information_schema.tables t
             ON t.table_schema = c.table_schema AND t.table_name = c.table_name
           WHERE c.table_schema = :schema AND c.table_name IN :names""",
        "concat_ws(' ', t.table_comment, c.column_name, c.column_comment)",
    ),
    "postgresql": (
        """SELECT t.relname, obj_description(t.oid, 'pg_class'), c.attname,
                  col_description(t.oid, c.attnum)
           FROM pg_catalog.pg_class t JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
             JOIN pg_catalog.pg_attribute c ON c.attrelid = t.oid
           WHERE n.nspname = :schema AND c.attnum > 0 AND NOT c.attisdropped
             AND has_table_privilege(t.oid, 'SELECT') AND t.relname IN :names""",
        "concat_ws(' ', obj_description(t.oid, 'pg_class'), c.attname, col_description(t.oid, c.attnum))",
    ),
    "oracle": (
        """SELECT c.table_name, t.comments, c.column_name, c.comments
           FROM all_col_comments c JOIN all_tab_comments t
             ON t.owner = c.owner AND t.table_name = c.table_name
           WHERE c.owner = :schema AND c.table_name IN :names""",
        "t.comments || ' ' || c.column_name || ' ' || c.comments",
    ),
}


def annotate_sqlite_keys(connection, columns):
    """批量检查入选表的单列和复合唯一性，不扫描业务记录。"""
    from sqlalchemy import bindparam, text

    fields = {(c["table_name"], c["column_name"]): c for c in columns}
    names = sorted({table for table, key in fields})
    statement = text(f"""
        SELECT m.name, c.name, {SQLITE_KEY_KIND} AS key_kind
        FROM main.sqlite_master m CROSS JOIN pragma_table_xinfo(m.name, 'main') c
        WHERE m.type = 'table' AND m.name IN :names AND c.hidden != 1
    """).bindparams(bindparam("names", expanding=True))
    for start in range(0, len(names), 800):
        remaining_seconds()
        with connection.execute(statement, {"names": names[start:start + 800]}) as rows:
            for table, key, kind in rows:
                if (table, key) in fields:
                    annotate_column_key(fields[table, key], kind)


def _tokens(value: str) -> set[str]:
    terms = set(re.findall(r"[a-z][a-z0-9]+", value.casefold()))
    for word in re.findall(r"[一-鿿]+", value):
        terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def _catalog_rows(connection, schema, names, terms):
    """使用绑定参数批量过滤候选，不对整个库逐表调用 get_columns。"""
    from sqlalchemy import bindparam, text
    from sqlalchemy.exc import SQLAlchemyError

    dialect = connection.dialect
    backend = dialect.name
    if not terms or backend not in _CATALOG or not schema:
        return
    if backend == "sqlite" and schema != "main":
        return

    query, search = _CATALOG[backend]
    # 限制长问题、上一轮 SQL 的搜索成本；精确标识符优先于扩展词。
    params = {
        f"term{i}": "%" + token.replace("_", "!_") + "%" for i, token in enumerate(terms[:16])
    }
    predicates = " OR ".join(f"lower({search}) LIKE :{key} ESCAPE '!'" for key in params)
    limit = "AND rownum <= 2048" if backend == "oracle" else "LIMIT 2048"
    statement = text(f"{query} AND ({predicates}) {limit}").bindparams(
        bindparam("names", expanding=True)
    )
    if backend != "sqlite":
        params["schema"] = dialect.denormalize_name(schema) if backend == "oracle" else schema

    # 小于 Oracle IN 和老 SQLite 参数个数上限。查询结果只在本次调用内使用。
    for start in range(0, len(names), 800):
        remaining_seconds()
        batch = names[start : start + 800]
        params["names"] = (
            [dialect.denormalize_name(name) for name in batch] if backend == "oracle" else batch
        )
        try:
            # PostgreSQL 的可选目录查询失败时，回滚到保存点，保留后续正常反射。
            with connection.begin_nested() if backend == "postgresql" else nullcontext():
                with connection.execute(statement, params) as rows:
                    for name, comment, field, description in rows:
                        if backend == "oracle":
                            name = dialect.normalize_name(name)
                        yield name, comment or "", field, description or ""
        except SQLAlchemyError as exc:
            # 兼容不支持目录视图的驱动；断开的连接须由原反射逻辑处理。
            if getattr(exc, "connection_invalidated", False):
                raise
            return


def query_tables(
    names: list[str],
    query: str,
    top_k: int,
    *,
    connection=None,
    schema=None,
    comments=None,
) -> list[str]:
    """显式表名优先，其次使用字段、注释和中英文词匹配。未命中时沿用常规反射预算。"""
    top_k = max(1, top_k)
    # 增量修改中可能带有 SQL 字面量，不能用这些值检索元数据或发送给目录查询。
    source = re.sub(r"'(?:''|[^'])*'", " ", query).casefold()
    identifiers = set(re.findall(r"[a-z0-9_$]+", source))
    words = {word for token in identifiers for word in token.split("_") if len(word) >= 3}
    aliases = {word for key, values in _ALIASES.items() if key in source for word in values.split()}
    terms = aliases | _tokens(source)
    named = []
    scores = {}
    for name in names:
        key = name.casefold()
        if key in identifiers or (not re.fullmatch(r"[a-z0-9_$]+", key) and key in source):
            named.append(name)
            continue
        # 表名与显式标识符共享的词优先于推断出的同义词。
        scores[name] = (
            0,
            len(words.intersection(key.split("_"))),
            len(terms & _tokens(key)),
            0,
            int(key in aliases),
        )

    if len(named) >= top_k:
        return named
    if connection is not None and len(names) > top_k:
        # 只传入有限长度的词项，不把完整问题或 SQL 传给数据库。
        keys = sorted(
            (k for k in identifiers if 3 <= len(k) <= 128 and not k.isnumeric()),
            key=lambda k: (-len(k), k),
        )
        keys.extend(k for k in _ALIASES if k in source)
        keys.extend(sorted(aliases - identifiers))
        keys.extend(sorted(t for t in terms if not t.isascii() and t not in _ALIASES))
        for name, comment, field, description in _catalog_rows(connection, schema, names, keys):
            if name not in scores and name not in named:
                continue
            if comments is not None and comment:
                comments[name] = comment
            if name in scores:
                _, overlap, _, _, alias = scores[name]
                scores[name] = max(
                    scores[name],
                    (
                        int(field.casefold() in identifiers),
                        overlap,
                        len(terms & (_tokens(name) | _tokens(comment))),
                        len(terms & (_tokens(field) | _tokens(description))),
                        alias,
                    ),
                )
    if not named and not any(any(score) for score in scores.values()):
        return names
    return (named + sorted(scores, key=scores.__getitem__, reverse=True))[:top_k]
