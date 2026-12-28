"""JOIN 推荐只消耗详情快照；本文件不使用真实数据库或模型。"""

from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from core.knowledge import join_discovery
from core.knowledge.graph_scope import GraphConflict
from core.knowledge.join_discovery import (
    Candidate, Report, compatible_types, discover, discover_report, internal_table_names, manual_candidate,
)


def _field(name, kind="BIGINT", **kwargs):
    return dict(name=name, data_type=kind, links=[], **kwargs)


def _pk(name="id", kind="BIGINT", **kwargs):
    return _field(name, kind, is_primary_key=True, **kwargs)


def _table(name, *cols, uid=None, **kwargs):
    uid = uid or f"t:{name}"
    for c in cols:
        c.setdefault("uid", f"{uid}.{c['name']}")
    return dict(name=name, uid=uid, columns=list(cols), links=[], **kwargs)


def _data(*tables, **kwargs):
    return dict(uid="db", database_id=0, tables=list(tables), **kwargs)


def _orders(*more):
    return _data(_table("orders", _pk(), _field("customer_id")), _table("customers", _pk(), *more))


def _manual(data):
    return manual_candidate(data, "orders", "customer_id", "customers", "id")


@pytest.mark.parametrize("a,b", [
    (" BIGINT UNSIGNED ", "INT(11)"), ("SMALLINT", "integer"),
    ("NUMBER(19)", "BIGINT"), ("decimal(20, 0)", "INT64"),
    ("varchar(32) COLLATE \"utf8mb4_unicode_ci\"", "CHAR(64) COLLATE utf8mb4_unicode_ci"),
    ("VARCHAR(32) CHARACTER SET utf8mb4 COLLATE `utf8mb4_general_ci`", "STRING"),
    ("character varying(36)", "nvarchar(max)"), ("UUID", "UNIQUEIDENTIFIER"),
])
def test_compatible_keys(a, b):
    assert compatible_types(a, b) and compatible_types(b, a)


@pytest.mark.parametrize("a,b", [
    ("VARCHAR(20)", "INT"), ("VARCHAR(32) COLLATE x", "VARCHAR(32) COLLATE y"),
    ("FLOAT", "FLOAT"), ("DECIMAL(20, 2)", "INT"), ("DATE", "DATE"),
    ("TIMESTAMP", "INT"), ("TINYINT(1)", "BIGINT"), ("BOOLEAN", "INT"),
    ("INT[]", "INT"), ("STRING", "ARRAY<STRING>"), ("UUID", "STRING"),
    ("VARCHAR(12) CHARACTER SET utf8", "VARCHAR(12) CHARACTER SET latin1"),
    ("INT CHARACTER SET utf8", "INTEGER"), ("VARCHAR UNSIGNED", "VARCHAR"),
    ("INT; xyz", "INT"), ("", ""), (None, "STRING"), ("UNKNOWN", "UNKNOWN"),
])
def test_do_not_guess_implicit_casts(a, b):
    assert not compatible_types(a, b) and not compatible_types(b, a)


def test_mysql_entity_names_and_primary_keys():
    data = _data(
        _table("column_schema", _pk(), _field("table_id", "BIGINT UNSIGNED")),
        _table("table_schema", _pk()),
        _table("user_feedback", _field("history_id", " ", type="INT")),
        _table("sql_generation_history", _pk()),
        _table("items", _field("categoryId", "INT")),
        _table("categories", _pk("category_id")),
    )
    before = deepcopy(data)
    reasons = ("single_primary_key", "table_name", "compatible_type")
    rows = discover(data)
    assert rows == [
        Candidate("items", "categoryId", "categories", "category_id", 95,
                  ("single_primary_key", "table_name", "same_business_key", "compatible_type")),
        Candidate("column_schema", "table_id", "table_schema", "id", 90, reasons),
        Candidate("user_feedback", "history_id", "sql_generation_history", "id", 90, reasons),
    ]
    assert data == before
    with pytest.raises(FrozenInstanceError):
        rows[0].score = 0


@pytest.mark.parametrize("dialect,table,key", [
    ("mysql", "SQL_GENERATION_HISTORY", "history_id"),
    ("mysql", "table_schema", "table_id"), ("SQLite", "Conversations", "conversation_id"),
])
def test_named_connections_exclude_internal_tables_as_both_endpoints(dialect, table, key):
    data = _data(_table("orders", _field(key)), _table(table, _pk()), db_type=dialect)
    assert not internal_table_names(data)
    assert discover(data)
    data["database_id"] = "livedb:test"
    assert table.casefold() in internal_table_names(data)
    assert not discover(data)
    assert manual_candidate(data, "orders", key, table, "id") is None
    assert manual_candidate(data, table, "id", "orders", key) is None


def test_sqlite_only_restrictions_do_not_extend_to_named_mysql_tables():
    data = _data(_table("orders", _field("conversation_id")), _table("conversations", _pk()))
    data.update(database_id="livedb:test", db_type="mysql")
    assert discover(data)


def test_single_named_primary_key_and_ambiguous_targets():
    data = _data(_table("refunds", _field("account_no")), _table("registry", _pk("account_no")))
    assert discover(data) == [
        Candidate("refunds", "account_no", "registry", "account_no", 82,
                  ("single_primary_key", "same_business_key", "compatible_type"))
    ]
    data["tables"].append(_table("staging", _pk("account_no")))
    assert not discover(data)

    data = _orders()
    data["tables"].append(_table("dim_customer", _pk()))
    assert not discover(data)


@pytest.mark.parametrize("at_field", [False, True])
def test_explicit_reference_requires_known_matching_endpoints(at_field):
    data = _data(_table("invoices", _field("buyer_ref")), _table("users", _pk()))
    left, right = data["tables"]
    if at_field:
        left, right = left["columns"][0], right["columns"][0]
    edge = dict(kind="REFERENCES", target=right["uid"])
    left["links"].append(edge)
    if not at_field:
        assert not discover(data)
        edge.update(from_column="buyer_ref", to_column="id")
    assert discover(data) == [
        Candidate("invoices", "buyer_ref", "users", "id", 99,
                  ("explicit_reference", "single_primary_key", "compatible_type"))
    ]
    edge["to_column"] = "wrong"
    assert not discover(data)
    edge.update(to_column="id", is_current=False)
    assert not discover(data)
    edge.update(target="outside", is_current=True)
    assert not discover(data)


def test_competing_candidates_between_two_tables_omit_whole_pair():
    data = _orders()
    orders, customers = data["tables"]
    orders["columns"].append(_field("buyer_ref", uid="c:buyer"))
    orders["links"].append(dict(kind="REFERENCES", target=customers["uid"],
                                from_column="buyer_ref", to_column="id"))
    assert not discover(data)
    assert _manual(data)


def test_unknown_reference_must_not_fall_back_to_different_named_target():
    data = _orders()
    orders, customers = data["tables"]
    refs = orders["columns"][1]["links"]
    refs.append(dict(kind="REFERENCES", target="missing"))
    assert not discover(data)
    refs.append(dict(kind="REFERENCES", target=customers["columns"][0]["uid"]))
    assert not discover(data)


@pytest.mark.parametrize("props", [
    {"database_id": "0"}, {"schema_owner": False}, {"from_database_id": 1},
    {"to_database_id": "0"}, {"schema_retired": True}, {"is_current": False},
    {"has_extra_condition": True}, {"extra_condition": "omitted"},
])
def test_unusable_references_do_not_fall_back_to_lexical_matching(props):
    data = _orders()
    orders, customers = data["tables"]
    edge = dict(kind="REFERENCES", target=customers["uid"], from_column="customer_id",
                to_column="id", from_database_id=0, to_database_id=None, database_id=0)
    orders["links"].append(edge)
    assert discover(data)[0].reasons[0] == "explicit_reference"
    edge.update(props)
    assert not discover(data)


def test_distinct_reference_paths_are_not_partially_recommended():
    data = _orders(_field("tenant_id", is_partition=True))
    orders, customers = data["tables"]
    orders["columns"].append(_field("tenant_id", uid="tenant", is_partition=True))
    for a, b in [("customer_id", "id"), ("tenant_id", "tenant_id")]:
        orders["links"].append(dict(kind="REFERENCES", target=customers["uid"],
                                    from_column=a, to_column=b))
    assert not discover(data)


def test_explicit_reference_to_unverified_key_does_not_claim_uniqueness():
    data = _data(_table("invoices", _field("payer_ref")), _table("users", _pk(), _field("user_no")))
    left, right = data["tables"]
    left["columns"][0]["links"].append(dict(kind="REFERENCES", target=right["columns"][1]["uid"]))
    edge, = discover(data)
    assert edge.to_column == "user_no"
    assert edge.reasons == ("explicit_reference", "compatible_type", "unverified_key")


@pytest.mark.parametrize("reverse,live,field", [(False, True, False), (True, False, False), (True, True, True)])
def test_existing_connects_either_direction_blocks_whole_pair(reverse, live, field):
    data = _orders()
    left, right = data["tables"][::(-1 if reverse else 1)]
    if field:
        left, right = left["columns"][0], right["columns"][0]
    left["links"].append(dict(kind="CONNECTS", target=right["uid"], from_column="other",
                              to_column="other", is_current=live))
    assert not discover(data)
    assert _manual(data) is None


@pytest.mark.parametrize("kind", ["DERIVES_TO", "DEPENDS_ON"])
def test_hive_same_field_requires_unambiguous_entity_and_no_lineage(kind):
    data = _data(
        _table("dwd_payments", _field("user_id")),
        _table("dim_user_zip", _field("user_id")),
        _table("user_info", _field("user_id")),
        _table("dwd_events", _field("user_id")),
    )
    payments, _, users, events = data["tables"]
    payments["columns"][0]["links"].append(dict(kind=kind, target=users["columns"][0]["uid"]))
    assert discover(data) == [
        Candidate("dwd_events", "user_id", "user_info", "user_id", 60,
                  ("table_name", "same_business_key", "compatible_type", "unverified_key"))
    ]
    events["links"].append(dict(kind=kind, target=users["uid"]))
    assert not discover(data)
    assert manual_candidate(data, "dwd_events", "user_id", "dim_user_zip", "user_id") is None


def test_business_keys_retain_low_confidence_for_manual_review():
    text = 'VARCHAR(32) COLLATE "utf8mb4_unicode_ci"'
    data = _data(_table("transfers", _field("account_no", text)),
                 _table("payments", _field("account_no", "STRING")))
    assert discover(data) == [
        Candidate("payments", "account_no", "transfers", "account_no", 45,
                  ("same_business_key", "compatible_type", "unverified_key"))
    ]
    data["tables"].append(_table("refunds", _field("account_no", text)))
    assert not discover(data)
    data["tables"].append(_table("accounts", _pk(), _field("account_no", text)))
    rows = discover(data)
    assert len(rows) == 3
    assert all(c.to_table == "accounts" and c.score == 60 and "unverified_key" in c.reasons for c in rows)


def test_numbered_keys_with_unrelated_row_ids_are_still_unverified():
    data = _data(_table("payments", _pk(), _field("account_no")),
                 _table("refunds", _pk(), _field("account_no")))
    assert discover(data) == [
        Candidate("payments", "account_no", "refunds", "account_no", 45,
                  ("same_business_key", "compatible_type", "unverified_key"))
    ]


@pytest.mark.parametrize("key", [
    "currency_code", "status_code", "billing_region_code", "province_code", "country_id",
    "channel_number", "language_code", "payment_status_code", "city_no",
])
def test_category_values_cannot_justify_weak_join_even_with_matching_table_name(key):
    left = _table("payments", _field(key))
    assert not discover(_data(left, _table("orders", _field(key))))
    assert not discover(_data(left, _table(key.rpartition("_")[0], _field(key))))


@pytest.mark.parametrize("key", [
    "id", "uid", "uuid", "key", "code", "name", "status", "type_code", "tenant_id", "dt", "ds",
])
def test_unrelated_generic_fields_are_not_evidence(key):
    data = _data(_table("events", _field(key)), _table("registry", _pk(key)))
    assert not discover(data)


@pytest.mark.parametrize("extra", [{}, {"is_partition": True}, {"inactive": True}])
def test_composite_key_never_reduced_to_visible_singleton(extra):
    data = _orders(_pk("version", **extra))
    assert not discover(data)
    assert _manual(data) is None


@pytest.mark.parametrize("node,updates", [
    ("table", {"inactive": True}), ("table", {"schema_retired": True}),
    ("table", {"hidden_columns": 1}), ("table", {"detached": True}),
    ("table", {"database_id": "0"}), ("table", {"schema_owner": False}),
    ("table", {"snapshot_managed": True}), ("table", {"uid": "db"}),
    ("table", {"uid": "t:orders"}), ("table", {"uid": ""}),
    ("field", {"inactive": True}), ("field", {"database_id": False}),
    ("field", {"schema_owner": "0"}), ("field", {"table_name": "other"}),
    ("field", {"snapshot_managed": True}), ("field", {"is_partition": True}),
    ("field", {"is_primary_key": "true"}), ("field", {"data_type": "STRING"}),
    ("field", {"uid": "t:orders.id"}), ("field", {"uid": None}),
    ("db", {"snapshot_managed": True}), ("db", {"source": "git_semantic_model"}),
    ("db", {"is_current": False}), ("db", {"schema_retired": True}),
])
def test_manual_and_automatic_apply_same_scope_guards(node, updates):
    data = _orders()
    customers = data["tables"][1]
    target = {"db": data, "table": customers, "field": customers["columns"][0]}[node]
    target.update(updates)
    assert not discover(data)
    assert _manual(data) is None


def test_ambiguous_or_unsafe_identifiers():
    data = _orders(_field("ID"))
    assert not discover(data) and not _manual(data)
    data = _orders()
    data["tables"].append(_table("CUSTOMERS", _pk(), schema="other"))
    assert not discover(data) and not _manual(data)
    data = _orders()
    data["tables"][0]["name"] = "orders; DELETE"
    assert not discover(data)
    assert manual_candidate(data, "orders; DELETE", "customer_id", "customers", "id") is None


def test_manual_allows_unconventional_key_pair_but_honors_boundaries():
    data = _data(_table("left_table", _pk(), _field("outer", "STRING")),
                 _table("right_table", _pk(), _field("inner", "VARCHAR(64)")))
    assert not discover(data)
    assert manual_candidate(data, "left_table", "id", "right_table", "id") == Candidate(
        "left_table", "id", "right_table", "id", 70,
        ("manual_key", "single_primary_key", "compatible_type"),
    )
    assert manual_candidate(data, "left_table", "outer", "right_table", "inner") == Candidate(
        "left_table", "outer", "right_table", "inner", 45,
        ("manual_key", "compatible_type", "unverified_key"),
    )
    for table, field in [("left_table", "outer"), ("right_table", "missing"),
                         ("other", "inner"), ("right_table", "id"), ([], None)]:
        assert manual_candidate(data, "left_table", "outer", table, field) is None


def test_invalid_id_and_limit_rejected():
    data = _orders()
    for limit in [False, -1, "2"]:
        with pytest.raises(ValueError):
            discover_report(data, limit=limit)
    for db in [None, False, "", "live:ignored"]:
        data["database_id"] = db
        with pytest.raises(GraphConflict):
            discover(data)


def test_unique_index_and_bounded_deterministic_display(monkeypatch):
    calls = 0

    def count(a, b):
        nonlocal calls
        calls += 1
        return compatible_types(a, b)

    monkeypatch.setattr(join_discovery, "compatible_types", count)
    data = _data(*(_table(f"f{i:03d}", _field("customer_id"), _field("account_no"))
                   for i in range(250)), _table("customers", _pk()))
    report = discover_report(data)
    assert calls == 250  # 每个来源只核对一次主键，重复业务键不做两两枚举。
    assert len(report.candidates) == 200 and report.truncated and report.total == 250
    assert report.candidates[0].from_table == "f000"
    assert report.candidates[-1].from_table == "f199"
    data["tables"].reverse()
    for table in data["tables"]:
        table["columns"].reverse()
    assert discover_report(data) == report
    assert discover(data) == list(report.candidates)
    assert discover_report(data, limit=0) == Report((), True, 250)
    assert discover_report(data, limit=1) == Report(report.candidates[:1], True, 250)
    assert not discover_report(data, limit=250).truncated
