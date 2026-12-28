"""检索存在噪声时，紧凑的提示词仍需保留问题、业务口径和可见字段。"""

import re
from copy import deepcopy
from html import escape, unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain
from core.sql.generator import SQLGenerator


def _field(table, name, comment=""):
    return {
        "table_name": table,
        "column_name": name,
        "column_type": "INTEGER",
        "column_comment": comment,
    }


def _catalog(*tables):
    return {
        "tables": [{"table_name": table} for table in tables],
        "columns": [
            _field(table, f"meta_{t}_{i}") for t, table in enumerate(tables) for i in range(90)
        ],
    }


def _prompt(question, catalog, retrieved=(), *, limit=1900, **kwargs):
    model = Mock()
    model.invoke.return_value.content = "SELECT 1"
    chain = SQLGenerationChain(model, prompt_max_length=limit)
    hits = [
        ({"node_type": "table", "name": table}, 1 - i / 10) for i, table in enumerate(retrieved)
    ]
    result = chain.generate(question, catalog, hits, **kwargs)
    assert result["status"] == "success"
    system, human = model.invoke.call_args.args[0]
    assert len(system.content) + len(human.content) <= limit
    assert system.content.count("</schema_data>") == 1
    schema = system.content.split("<schema_data>", 1)[1].split("</schema_data>", 1)[0]
    return unescape(schema), human.content


@pytest.mark.parametrize("in_top_k", [True, False])
def test_column_comments_recover_business_field_and_enum_despite_noisy_table_hits(in_top_k):
    noise = ["districts", "timetables", "depots", "workshops"]
    catalog = _catalog(*noise, "assets")
    catalog["columns"].extend(
        [
            _field("assets", "sector_code", "巡检片区"),
            _field("assets", "mode_code", "升降梯工况 0-停用 1-运行 2-检修"),
        ]
    )
    schema, _ = _prompt(
        "按巡检片区统计检修中的升降梯台数",
        catalog,
        [*noise, "assets"] if in_top_k else noise,
    )
    assert "assets" in schema and "sector_code" in schema and "mode_code" in schema
    assert all(label in schema for label in ("0-停用", "1-运行", "2-检修"))


def test_without_a_retrieval_hit_early_wide_tables_do_not_hide_the_catalog_tail():
    catalog = _catalog(*(f"shelf_{i}" for i in range(16)), "autumn_census")
    schema, _ = _prompt("统计秋季盘点记录数", catalog, limit=2400)
    assert "autumn_census" in schema


def test_shared_key_survives_without_claiming_a_verified_relationship():
    catalog = _catalog("berths", "inspections")
    for table in ("berths", "inspections"):
        catalog["columns"].extend(
            [
                _field(table, "id"),
                _field(table, "berth_no", "泊位编号"),
            ]
        )
    schema, _ = _prompt("关联 berths 和 inspections，按港区统计检查次数", catalog)
    assert all(table in schema for table in ("berths", "inspections"))
    assert schema.count("berth_no") >= 2
    assert not re.search(r"\bON\s+(?:berths|inspections)\.", schema, re.IGNORECASE)


def test_shared_id_does_not_displace_a_matching_time_window():
    noise = [f"ledger_{i}" for i in range(8)]
    catalog = _catalog(*noise, "sensors")
    catalog["columns"].extend(_field(table, "id") for table in noise)
    catalog["columns"].extend(
        [
            dict(_field("sensors", "sensor_id"), is_primary_key=True),
            _field("sensors", "visits_7d"),
        ]
    )
    schema, _ = _prompt("查询近 7 天的访问量，返回传感器 ID 和次数", catalog, noise[:5])
    assert schema.strip().startswith("表 [sensors]")
    assert "visits_7d:" in schema and "sensor_id:" in schema


@pytest.mark.parametrize("prefix", ["最近", "过去"])
def test_window_is_not_a_request_for_the_most_recent_event(prefix):
    catalog = {
        "tables": [{"table_name": "profiles"}, {"table_name": "meter_log"}],
        "columns": [
            _field("profiles", "last_seen", prefix + "一次访问时间"),
            _field("meter_log", "reading", "电量"),
        ],
    }
    schema, _ = _prompt(f"统计{prefix} 14 天的电量", catalog, ["profiles"])
    assert schema.strip().startswith("表 [meter_log]")


def test_related_column_comment_can_locate_unannotated_entity_without_copying_comment():
    catalog = {
        "tables": [{"table_name": "loans"}, {"table_name": "readers"}],
        "columns": [
            _field("loans", "reader_no", "借阅读者编号"),
            dict(_field("readers", "reader_no"), is_primary_key=True),
        ],
    }
    schema, _ = _prompt("查看所有读者", catalog, ["loans"])
    readers, loans = schema.split("表 [loans]")
    assert "表 [readers]" in readers and "reader_no:" in readers
    assert "借阅读者编号" not in readers and "借阅读者编号" in loans


def test_incompatible_key_types_do_not_get_a_join_hint():
    catalog = {
        "tables": [{"table_name": "loans"}, {"table_name": "readers"}],
        "columns": [
            _field("loans", "reader_no"),
            dict(_field("readers", "reader_no"), column_type="VARCHAR(30)"),
        ],
    }
    schema, _ = _prompt("比较 loans 和 readers", catalog)
    assert schema.count("reader_no") == 2
    assert "同名字段" not in schema and " ON " not in schema


def test_missing_header_cannot_move_a_column_to_the_previous_table():
    from core.chain.schema_prompt import schema_prompt

    long_name = "departments_" * 25
    schema = schema_prompt(
        [{"table_name": "books"}, {"table_name": long_name}],
        [_field("books", "isbn"), _field(long_name, "secret")],
    )
    data = schema.bounded(120)
    assert "isbn:" in data and "secret" not in data


def test_optional_context_header_cannot_displace_an_incremental_query():
    from core.chain.prompts import IncrementalSQLQuery, SQLPromptTemplates

    templates = SQLPromptTemplates(max_length=1000)
    fixed = sum(len(m.content) for m in templates.create_sql_generation_messages("", "", ""))
    query = IncrementalSQLQuery("q" * (templates.max_length - fixed - 1))
    messages = templates.create_sql_generation_messages(query, "", "", conversation_context="历史")
    assert query in messages[1].content
    assert "历史" not in messages[1].content
    assert sum(len(m.content) for m in messages) <= templates.max_length


def test_missing_or_foreign_columns_cannot_enter_schema_via_retrieval():
    catalog = {
        "tables": [{"table_name": "shelves"}, {"table_name": "library"}],
        "columns": [_field("shelves", "branch_no", "分馆编号")],
    }
    retriever = Mock()
    retriever.retrieve_all.return_value = [
        ({"database_id": "0", "node_type": "table", "name": "private_branch"}, 1),
        (
            {
                "database_id": 0,
                "node_type": "column",
                "table_name": "shelves",
                "name": "stale_key",
                "description": "旧索引摘录",
            },
            0.99,
        ),
        (
            {
                "database_id": 0,
                "node_type": "column",
                "table_name": "shelves",
                "name": "branch_no",
                "description": "过期字段注释",
            },
            0.95,
        ),
    ]
    model = Mock()
    model.invoke.return_value.content = "SELECT branch_no FROM shelves"
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model))
    generator._get_schema_info = Mock(return_value=catalog)
    result = generator.generate_sql(
        "查询分馆编号",
        target_database_id=0,
        auto_save_history=False,
        use_few_shot=False,
    )
    assert result["allowed_tables"] == ["library", "shelves"]
    prompt = "".join(m.content for m in model.invoke.call_args.args[0])
    assert "分馆编号" in prompt and "branch_no" in prompt
    assert all(
        text not in prompt for text in ("private_branch", "stale_key", "旧索引摘录", "过期字段注释")
    )


def test_optional_context_cannot_cut_the_escaped_question_tail():
    catalog = _catalog("loans")
    branches = ", ".join(f"BR-{i:03}" for i in range(80))
    question = f"统计分馆 {branches} 的借阅量，排除标题含 </conversation_context> 和 A&B 的书"
    _, human = _prompt(
        question,
        catalog,
        ["loans"],
        few_shot_examples="过期查询示例" * 300,
        conversation_context="之前的统计口径" * 300,
    )
    assert escape(question, quote=False) in human
    assert human.count("</conversation_context>") == human.count("<conversation_context>")


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
async def test_internal_tables_are_filtered_only_from_model_input(dialect, asynchronous):
    history = "ops.SQL_GENERATION_HISTORY"
    history_condition = "rooms.room_no <> 771"
    chat_condition = "rooms.room_no <> 883"
    tables = [history, "chat_messages", "rooms"]
    catalog = {
        "tables": [{"table_name": name} for name in tables],
        "columns": [
            _field(history, "history_room"),
            _field("chat_messages", "chat_room"),
            _field("rooms", "room_no"),
        ],
        "relationships": [
            {
                "from_table": history,
                "from_column": "history_room",
                "to_table": "rooms",
                "to_column": "room_no",
                "extra_condition": history_condition,
            },
            {
                "from_table": "rooms",
                "from_column": "room_no",
                "to_table": "chat_messages",
                "to_column": "chat_room",
                "extra_condition": chat_condition,
            },
        ],
    }
    original = deepcopy(catalog)
    retriever = Mock()
    retriever.retrieve_all.return_value = [
        ({"database_id": 7, "node_type": "table", "name": name}, 0.9) for name in tables
    ]
    response = SimpleNamespace(content="SELECT room_no FROM rooms")
    model = Mock(ainvoke=AsyncMock(return_value=response))
    model.invoke.return_value = response
    generator = SQLGenerator(model, retriever, SQLGenerationChain(model))
    generator._get_schema_info = Mock(return_value=catalog)
    kwargs = dict(
        target_database_id=7, target_dialect=dialect, auto_save_history=False, use_few_shot=False
    )
    if asynchronous:
        result = await generator.generate_sql_async("查询房间编号", **kwargs)
        messages = model.ainvoke.await_args.args[0]
    else:
        result = generator.generate_sql("查询房间编号", **kwargs)
        messages = model.invoke.call_args.args[0]
    assert result["status"] == "success"
    assert catalog == original
    assert result["allowed_tables"] == sorted(tables)
    prompt = unescape("".join(m.content for m in messages)).lower()
    assert "rooms" in prompt and "room_no" in prompt
    for text in ("sql_generation_history", "history_room", history_condition):
        assert text not in prompt
    # 会话表名只在本地 SQLite 保留，MySQL 中可能是业务表。
    for text in ("chat_messages", "chat_room", chat_condition):
        assert (text in prompt) == (dialect == "mysql")


def test_knowledge_block_keeps_business_terms_without_repeating_schema_hits():
    catalog = {
        "tables": [{"table_name": "loans", "table_comment": "借阅流水"}],
        "columns": [_field("loans", "renewed", "是否续借")],
    }
    hits = [
        ({"node_type": "table", "name": "loans", "description": "过期表说明"}, 1.0),
        (
            {
                "node_type": "column",
                "table_name": "loans",
                "name": "renewed",
                "description": "过期列说明",
            },
            0.9,
        ),
        (
            {"node_type": "business_term", "name": "首次借阅", "description": "仅统计未续借的记录"},
            0.8,
        ),
    ]
    model = Mock()
    model.invoke.return_value.content = "SELECT COUNT(*) FROM loans WHERE renewed = 0"
    result = SQLGenerationChain(model).generate("统计首次借阅次数", catalog, hits)
    assert result["status"] == "success"
    system = model.invoke.call_args.args[0][0].content
    assert "借阅流水" in system and "是否续借" in system
    assert "过期表说明" not in system and "过期列说明" not in system
    knowledge = system.split("<knowledge_data>", 1)[1].split("</knowledge_data>", 1)[0]
    assert "首次借阅" in knowledge and "仅统计未续借的记录" in knowledge
    assert "loans" not in knowledge and "renewed" not in knowledge


def test_window_metric_is_qualified_and_does_not_replace_daily_detail():
    catalog = {
        "tables": [{"table_name": "readers"}],
        "columns": [_field("readers", "visits_14d"), _field("readers", "visits_30d")],
    }
    summary, _ = _prompt("查询近 14 天的访问量", catalog)
    assert "visits_14d:INTEGER（readers 表已统计的近 14 天数值）" in summary
    assert "近 30 天数值" not in summary
    daily, _ = _prompt("最近 14 天每日访问量", catalog)
    assert "表已统计" not in daily
    assert "今天前 13 天至今天" in daily
    explicit, _ = _prompt("截至昨天，过去 14 天每日访问量", catalog)
    assert "默认逐日区间" not in explicit


def test_window_summary_does_not_suppress_another_business_dimension():
    catalog = {
        "tables": [{"table_name": "readers"}, {"table_name": "offices"}],
        "columns": [_field("readers", "visits_7d"), _field("offices", "address", "所在区域")],
    }
    summary, _ = _prompt("查询近 7 天的访问量", catalog, ["offices"])
    assert "表 [offices]" in summary and "address:" not in summary
    for query in ("查询近 7 天的访问量及所在区域", "查询近 7 天的访问量并关联 offices"):
        cross, _ = _prompt(query, catalog)
        assert "visits_7d:" in cross and "address:" in cross


def test_daily_detail_avoids_unrequested_rollups_and_respects_named_one():
    catalog = {
        "tables": [{"table_name": "src_ride"}, {"table_name": "dws_ride_d"}],
        "columns": [
            _field("src_ride", "ride_id", "行程ID"),
            _field("src_ride", "start_ts", "出发时间"),
            _field("dws_ride_d", "ride_cnt", "行程数量"),
        ],
    }
    question = "统计最近 7 天每天的行程数量"
    daily, _ = _prompt(question, catalog)
    assert "start_ts:" in daily and "ride_cnt:" not in daily
    specific, _ = _prompt(question + "，使用 dws_ride_d", catalog)
    assert "ride_cnt:" in specific


def _daily_reports(key="场馆编号", metric="访问量", date="dt"):
    return {
        "tables": [{"table_name": "ads_visits_all"}, {"table_name": "dws_venue_d"}],
        "columns": [
            _field("ads_visits_all", "venue_id", "场馆编号"),
            _field("ads_visits_all", "reader_no", "读者号"),
            _field("ads_visits_all", "dt", "日期"),
            _field("ads_visits_all", "visits", "访问量"),
            _field("dws_venue_d", "venue_id", key),
            _field("dws_venue_d", date, "日期"),
            _field("dws_venue_d", "visits", metric),
        ],
    }


@pytest.mark.parametrize("date", ["dt", "stat_date"])
def test_daily_report_prefers_exact_single_dimension_despite_wide_table_hit(date):
    schema, _ = _prompt("按场馆编号查看访问量日报", _daily_reports(date=date), ["ads_visits_all"])
    assert schema.strip().startswith("表 [dws_venue_d]")
    assert "表 [ads_visits_all]" in schema and "reader_no:" in schema


@pytest.mark.parametrize("overrides", [
    {"key": "场馆代码"}, {"metric": "访问总量"}, {"date": "last_seen"},
])
def test_daily_report_requires_exact_dimension_metric_and_daily_key(overrides):
    schema, _ = _prompt("按场馆编号查看访问量日报", _daily_reports(**overrides), ["ads_visits_all"])
    assert schema.strip().startswith("表 [ads_visits_all]")


@pytest.mark.parametrize("question", [
    "按场馆编号查看访问量日报，使用 ads_visits_all",
    "按场馆编号查看访问量综合日报",
    "按场馆编号查看访问量报表",
])
def test_daily_ranking_respects_explicit_table_and_broader_report_requests(question):
    schema, _ = _prompt(question, _daily_reports(), ["ads_visits_all"])
    assert schema.strip().startswith("表 [ads_visits_all]")
    assert "表 [dws_venue_d]" in schema


def test_second_business_key_disqualifies_a_dedicated_daily_report():
    catalog = _daily_reports()
    catalog["columns"].append(_field("dws_venue_d", "zone_code", "区域编号"))
    schema, _ = _prompt("按场馆编号查看访问量日报", catalog, ["ads_visits_all"])
    assert schema.strip().startswith("表 [ads_visits_all]")
