"""基于元数据的候选关联必须与图谱关系、执行授权分开。"""

from copy import deepcopy

import pytest

from core.chain.schema_prompt import schema_prompt


def catalog(**tables):
    return {
        "tables": [{"table_name": name} for name in tables],
        "columns": [
            dict(table_name=name, column_name=key, column_type="STRING", column_comment=comment)
            for name, columns in tables.items()
            for key, comment in columns.items()
        ],
    }


def hints(result):
    return [line for line in str(result).splitlines() if "候选关联键" in line]


def test_two_hop_path_recovers_unretrieved_bridge_without_mutating_schema():
    data = catalog(
        books={"id": "", "book_no": "", "title": "书名"},
        readers={"id": "", "reader_id": "", "name": "姓名"},
        dws_weekly={"book_no": "", "reader_id": ""},
        borrows={"book_no": "", "reader_id": ""},
    )
    original = deepcopy(data)
    prompt = schema_prompt(**data, query="列出 books 和 readers 的借阅关系")
    [line] = hints(prompt)
    assert "未验证" in line
    assert "books.book_no ↔ borrows.book_no" in line
    assert "borrows.reader_id ↔ readers.reader_id" in line
    assert "dws_weekly" not in line and " ON " not in str(prompt)
    assert original == data
    for cap in range(len(str(prompt)) + 1):
        subset = prompt.bounded(cap)
        assert len(subset) <= cap
        if "候选关联键" in subset:
            assert line in subset
            assert "表 [borrows]" in subset
            assert subset.count("book_no:") >= 2 and subset.count("reader_id:") >= 2


def test_verified_edges_through_bridge_take_precedence_and_keep_direction():
    data = catalog(
        books={"code": ""},
        readers={"card": ""},
        loans={"bk": "", "owner": ""},
        noise={"code": ""},
    )
    data["relationships"] = [
        dict(from_table="books", from_column="code", to_table="noise", to_column="code", weight=5),
        dict(
            from_table="loans",
            from_column="bk",
            to_table="books",
            to_column="code",
            extra_condition="loans.enabled=1",
        ),
        dict(from_table="loans", from_column="owner", to_table="readers", to_column="card"),
    ]
    prompt = schema_prompt(**data, query="books readers")
    text = str(prompt)
    assert not hints(prompt)
    assert text.index("loans.bk = books.code") < text.index("books.code = noise.code")
    assert text.index("loans.owner = readers.card") < text.index("books.code = noise.code")
    assert "loans.enabled=1" in text and text.count("loans.owner") == 1


def test_roles_are_hints_not_joint_conditions():
    data = catalog(
        transfers={"office_id": "", "other_office_id": "", "currency_code": ""},
        office={"office_id": "", "currency_code": ""},
    )
    [one] = hints(schema_prompt(**data, query="transfers office"))
    assert "currency_code" not in one and "other_office_id" not in one
    [both] = hints(schema_prompt(**data, query="transfers office 双方所在机构"))
    assert "transfers.other_office_id ↔ office.office_id" in both and "另取别名" in both


@pytest.mark.parametrize("kind", ["missing_enum", "wrong_type", "ambiguous", "no_entity", "ok"])
def test_polymorphic_key_requires_matching_enum_comment_entity_and_type(kind):
    data = catalog(
        inspections={"subject_id": "对象：船舶ID/人员ID", "subject_type": "类型 4-船舶 7-人员"},
        fleet={"ship_id": "船舶唯一编号"},
    )
    if kind == "missing_enum":
        data["columns"][1]["column_comment"] = ""
    elif kind == "wrong_type":
        data["columns"][-1]["column_type"] = "INT"
    elif kind == "ambiguous":
        data["columns"].append(dict(data["columns"][-1], column_name="parent_id"))
    query = "inspections fleet" + (" 检查船舶" if kind != "no_entity" else "")
    rows = hints(schema_prompt(**data, query=query))
    if kind == "ok":
        [line] = rows
        assert "inspections.subject_id ↔ fleet.ship_id" in line
        assert "inspections.subject_type=4" in line
    else:
        assert not rows


def test_city_code_can_link_to_the_entity_but_generic_keys_cannot():
    data = catalog(
        addresses={"city_code": "", "id": "", "dt": ""},
        city_info={"city_code": "", "id": "", "dt": ""},
    )
    [line] = hints(schema_prompt(**data, query="addresses city_info"))
    assert "addresses.city_code ↔ city_info.city_code" in line
    data["columns"] = [c for c in data["columns"] if c["column_name"] != "city_code"]
    assert not hints(schema_prompt(**data, query="addresses city_info"))


def test_tied_keys_do_not_turn_into_a_made_up_join():
    data = catalog(refunds={"a_id": "", "b_id": ""}, sales={"a_id": "", "b_id": ""})
    assert not hints(schema_prompt(**data, query="refunds sales"))


def test_explicit_history_and_aggregate_tables_remain_available():
    data = catalog(
        dws_locations={"location_name": "港口名称"},
        dim_history={"location_name": "港口名称", "start_date": "", "end_date": ""},
        offices={"location_name": "港口名称"},
    )
    assert str(schema_prompt(**data, query="港口名称")).startswith("表 [offices]")
    for name in ("dws_locations", "dim_history"):
        assert str(schema_prompt(**data, query=name + "港口名称")).startswith(f"表 [{name}]")
