"""检查 JOIN 路径优先级、提示词预算及错误直连的实际结果。"""

import sqlite3
from copy import deepcopy
from html import escape

import pytest

from core.chain.schema_prompt import schema_prompt


def _schema(*bridges, shared="tenant_id"):
    fields = {"books": ["book_no", shared], "readers": ["reader_id", shared]}
    fields.update({name: ["book_no", "reader_id", shared] for name in bridges})
    return {
        "tables": [{"table_name": table} for table in fields],
        "columns": [
            {
                "table_name": table, "column_name": name, "column_type": "INTEGER",
                "is_primary_key": table in ("books", "readers") and name != shared,
            }
            for table, names in fields.items() for name in names
        ],
    }


def _hints(schema, query="books readers", **kwargs):
    prompt = schema_prompt(**schema, query=query, **kwargs)
    return [line for line in str(prompt).splitlines() if "候选关联键" in line]


@pytest.mark.parametrize("shared", ["tenant_id", "workspace_id", "region_id"])
def test_shared_attribute_does_not_hide_a_stronger_business_path(shared):
    schema = _schema("loans", shared=shared)
    before = deepcopy(schema)
    [hint] = _hints(schema)
    assert "books.book_no ↔ loans.book_no" in hint
    assert "loans.reader_id ↔ readers.reader_id" in hint
    assert shared not in hint and "未验证" in hint and " ON " not in hint
    assert schema == before


def test_tenant_scope_does_not_identify_a_loan_even_as_part_of_a_composite_key():
    schema = _schema()
    for field in schema["columns"]:
        field["is_primary_key"] = True
    assert not _hints(schema)
    schema["tables"].append({"table_name": "tenants"})
    schema["columns"].append({
        "table_name": "tenants", "column_name": "tenant_id", "column_type": "INTEGER",
        "is_primary_key": True,
    })
    [hint] = _hints(schema, "books tenants")
    assert "books.tenant_id ↔ tenants.tenant_id" in hint


@pytest.mark.parametrize("bridges", [("loans", "holds"), ("holds", "loans")])
def test_business_match_resolves_competing_bridges_but_order_alone_cannot(bridges):
    schema = _schema(*bridges)
    for table in schema["tables"]:
        table["table_comment"] = {"loans": "借阅流水", "holds": "预约登记"}.get(table["table_name"])
    assert not _hints(schema)
    [hint] = _hints(schema, "books readers 的借阅记录",
                    knowledge_results=[({"node_type": "table", "name": "holds"}, 0.99)])
    assert "loans.book_no" in hint and "holds." not in hint
    [hint] = _hints(schema, "books readers 的预约记录")
    assert "holds.book_no" in hint and "loans." not in hint


def test_weak_bridge_cannot_override_a_primary_key_direct_link():
    schema = _schema("loans", shared="common_id")
    schema["columns"][1]["is_primary_key"] = True
    [hint] = _hints(schema)
    assert "books.common_id ↔ readers.common_id" in hint and "loans." not in hint


def test_verified_bridge_is_atomic_even_when_retrieval_puts_unrelated_edges_first():
    schema = _schema("loans", "other")
    schema["relationships"] = [
        dict(from_table="books", to_table="other", from_column="book_no",
             to_column="book_no", weight=99),
        dict(from_table="books", to_table="readers", weight=500),
        dict(from_table="loans", to_table="books", from_column="book_no",
             to_column="book_no", extra_condition="loans.tenant_id = books.tenant_id"),
        dict(from_table="readers", to_table="loans", from_column="reader_id",
             to_column="reader_id", extra_condition="readers.tenant_id = loans.tenant_id AND loans.book_no < 3"),
    ]
    schema["tables"][0]["table_comment"] = "冗长的表说明" * 100
    hits = [({"node_type": "table", "name": name}, 0.9) for name in ("other", "loans")]
    prompt = schema_prompt(**schema, query="books readers", knowledge_results=hits)
    full = escape(str(prompt), quote=False)
    part1 = "loans.book_no = books.book_no"
    part2 = "readers.reader_id = loans.reader_id"
    assert "候选关联键" not in full
    assert full.index(part1) < full.index(part2) < full.index("books.book_no = other.book_no")
    assert prompt.bounded(len(full)) == full
    assert part2 in prompt.bounded(360)
    for cap in range(len(full)):
        text = prompt.bounded(cap)
        assert len(text) <= cap
        assert (part1 in text) == (part2 in text)
        if part1 in text:
            assert "loans.tenant_id = books.tenant_id" in text
            assert "readers.tenant_id = loans.tenant_id AND loans.book_no &lt; 3" in text


def test_unrelated_known_edge_does_not_block_the_requested_bridge():
    schema = _schema("loans")
    schema["tables"].append(dict(table_name="publishers"))
    schema["relationships"] = [
        dict(from_table="books", to_table="publishers", from_column="publisher_id", to_column="id")
    ]
    [hint] = _hints(schema)
    assert "loans.book_no" in hint and "loans.reader_id" in hint


def test_tenant_only_join_overcounts_actual_loans():
    # 独立手写两条查询，仅在测试库对比结果。提示中的候选不能直接授权执行。
    [hint] = _hints(_schema("loans"))
    assert "books.book_no ↔ loans.book_no" in hint and "loans.reader_id ↔ readers.reader_id" in hint
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript("""
            CREATE TABLE books (tenant_id INTEGER, book_no INTEGER);
            CREATE TABLE readers (tenant_id INTEGER, reader_id INTEGER);
            CREATE TABLE loans (tenant_id INTEGER, book_no INTEGER, reader_id INTEGER);
            INSERT INTO books VALUES (1, 101), (1, 102), (2, 101);
            INSERT INTO readers VALUES (1, 11), (1, 12), (2, 11);
            INSERT INTO loans VALUES (1, 101, 12), (2, 101, 11);
        """)
        direct = conn.execute("SELECT COUNT(*) FROM books JOIN readers USING (tenant_id)").fetchone()
        via_loans = conn.execute("""
            SELECT b.tenant_id, b.book_no, r.reader_id FROM books b
            JOIN loans l ON l.book_no=b.book_no AND l.tenant_id=b.tenant_id
            JOIN readers r ON l.reader_id=r.reader_id AND l.tenant_id=r.tenant_id
            ORDER BY b.tenant_id
        """).fetchall()
        assert direct == (5,)
        assert via_loans == [(1, 101, 12), (2, 101, 11)]
    finally:
        conn.close()


def test_lexical_hit_on_bridge_column_cannot_displace_explicit_endpoints():
    schema = _schema("loans")
    schema["tables"].insert(0, schema["tables"].pop())
    schema["columns"].append({
        "table_name": "loans", "column_name": "borrowed_at", "column_type": "DATE",
    })
    [hint] = _hints(schema, "查询 books 和 readers，列出 borrowed_at")
    assert "books.book_no ↔ loans.book_no" in hint and "loans.reader_id ↔ readers.reader_id" in hint
    assert "核对租户范围" in hint


def test_partial_graph_constraint_is_never_replaced_by_a_heuristic_key():
    schema = _schema("loans")
    schema["relationships"] = [
        dict(from_table="loans", from_column="owner", to_table="readers",
             to_column="reader_id", extra_condition="loans.enabled = 1")
    ]
    text = str(schema_prompt(**schema, query="books readers"))
    assert "loans.owner = readers.reader_id" in text and "loans.enabled = 1" in text
    assert "loans.reader_id ↔ readers.reader_id" not in text


def test_polymorphic_key_wins_over_shared_scope_and_keeps_discriminator_in_budget():
    schema = {
        "tables": [{"table_name": name} for name in ("inspections", "fleet")],
        "columns": [
            dict(table_name=table, column_name=field, column_type="INT", column_comment=comment)
            for table, field, comment in (
                ("inspections", "tenant_id", ""),
                ("inspections", "subject_type", "类型 4-船舶 7-人员"),
                ("inspections", "subject_id", "对象：船舶ID/人员ID"),
                ("fleet", "tenant_id", ""),
                ("fleet", "ship_id", "船舶编号"),
            )
        ],
    }
    prompt = schema_prompt(**schema, query="inspections fleet 检查船舶")
    assert "inspections.subject_type=4" in str(prompt)
    for cap in range(len(str(prompt)) + 1):
        data = prompt.bounded(cap)
        if "候选关联键" in data:
            assert "subject_type:INT" in data and "inspections.subject_type=4" in data
            assert data.count("tenant_id:INT") == 2


def _network(**tables):
    return {
        "tables": [{"table_name": t} for t in tables],
        "columns": [
            dict(table_name=t, column_name=key, column_type="INT")
            for t, keys in tables.items() for key in keys.split()
        ],
    }


def test_two_bridges_survive_reversed_metadata_and_prompt_budget():
    schema = _network(
        clinics="clinic_id tenant_id", visits="visit_id patient_id tenant_id",
        patients="patient_id clinic_id tenant_id", samples="sample_id visit_id tenant_id",
    )
    for reverse in (False, True):
        if reverse:
            schema["columns"].reverse()
        prompt = schema_prompt(**schema, query="clinics samples")
        [hint] = _hints(schema, "clinics samples")
        assert "clinics.clinic_id ↔ patients.clinic_id" in hint
        assert "patients.patient_id ↔ visits.patient_id" in hint
        assert "visits.visit_id ↔ samples.visit_id" in hint
        for cap in range(len(str(prompt)) + 1):
            text = prompt.bounded(cap)
            assert len(text) <= cap
            if "候选关联键" in text:
                assert hint in text and text.count("tenant_id:") == 4
    key = next(c for c in schema["columns"]
               if c["table_name"] == "visits" and c["column_name"] == "patient_id")
    key["column_type"] = "TEXT"
    assert not _hints(schema, "clinics samples")


def test_known_four_table_path_retains_all_conditions_and_directions_as_a_unit():
    schema = _network(branches="b", devices="d", events="device sensor", sensors="s branch")
    schema["relationships"] = [
        dict(from_table=left, to_table=right, from_column=src, to_column=dst, extra_condition=extra)
        for left, right, src, dst, extra in (
            ("events", "sensors", "sensor", "s", "events.kind = 3"),
            ("devices", "events", "d", "device", "devices.valid = 1"),
            ("sensors", "branches", "branch", "b", "sensors.status = 2"),
        )
    ]
    prompt = schema_prompt(**schema, query="branches devices")
    assert "候选关联键" not in str(prompt)
    assert "events.sensor = sensors.s" in str(prompt)
    full = escape(str(prompt), quote=False)
    for cap in range(len(full) + 1):
        text = prompt.bounded(cap)
        assert text.count(" ON ") in (0, 3)
        if " ON " in text:
            assert all(edge["extra_condition"] in text for edge in schema["relationships"])


def test_named_entities_beat_an_unrequested_shortcut_and_attach_multiple_dimensions():
    schema = _network(
        clinics="clinic_id", samples="sample_id visit_id", patients="patient_id clinic_id",
        visits="visit_id patient_id", dwd_lab="clinic_id visit_id",
    )
    [hint] = _hints(schema, "clinics samples patients visits")
    assert hint.count("↔") == 3 and "dwd_lab" not in hint
    star = _network(
        visits="patient_id clinic_id doctor_id", doctors="doctor_id",
        clinics="clinic_id", patients="patient_id",
    )
    [hint] = _hints(star, "visits doctors clinics patients")
    assert hint.count("↔") == 3
    assert all(f"visits.{key}_id" in hint for key in ("patient", "clinic", "doctor"))


def test_two_prefixed_roles_require_evidence_and_do_not_become_one_joint_key():
    schema = _network(routes="origin_station_id destination_station_id", stations="station_id")
    assert not _hints(schema, "routes stations")
    [hint] = _hints(schema, "routes stations 起点和终点")
    assert "routes.origin_station_id ↔ stations.station_id" in hint
    assert "routes.destination_station_id ↔ stations.station_id" in hint
    assert "分角色取别名" in hint
    schema["columns"].append(dict(schema["columns"][0], column_name="via_station_id"))
    assert not _hints(schema, "routes stations 起点和终点")
