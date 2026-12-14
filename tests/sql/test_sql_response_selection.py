"""模型给出草稿、备选方案或含特殊字面量的查询时，只采用明确的最终结果。"""

from unittest.mock import AsyncMock, Mock

import pytest

from core.chain.sql_chain import SQLGenerationChain


@pytest.mark.parametrize(
    "answer, expected",
    [
        (None, None),
        ("SELECT 1\n<sql>SELECT 2</sql>", None),
        ("```sql\nSELECT '<sql>值</sql>'\n```", "SELECT '<sql>值</sql>'"),
        ("<sql>SELECT '```'</sql>", "SELECT '```'"),
        ("<sql>SELECT '<think>原文</think>'</sql>", "SELECT '<think>原文</think>'"),
        ("<thinking>```sql\nSELECT 1\n```</thinking>没有答案", None),
        ("<sql>SELECT 1</sql>\n```sql\nSELECT 2\n```", None),
        ("<sql>SELECT 1</sql>\nSELECT 2", None),
        ("INSUFFICIENT_INFO\n<sql>SELECT 2</sql>", None),
        ("SQL: SELECT 1\n<sql>SELECT 2</sql>", None),
        ("SQL： SELECT 1\n```sql\nSELECT 2\n```", None),
        ("```sql\nSELECT 1\n```\nINSUFFICIENT_INFO", None),
        ("SELECT 1; SELECT 2;", None),
        ("<sql>SELECT 1; SELECT 2</sql>", None),
        ("SELECT 'A;B' AS label;", "SELECT 'A;B' AS label"),
        ("SELECT [a;b] FROM orders", "SELECT [a;b] FROM orders"),
        ("SELECT `a;b` FROM orders", "SELECT `a;b` FROM orders"),
        ("<thinking><sql>SELECT 1</sql></thinking><sql>SELECT 2</sql>", "SELECT 2"),
        ("<think>\n```sql\nSELECT 1\n```\n</think>\nSELECT 2", "SELECT 2"),
        ("<thinking>\nSELECT 1\n", None),
        ("<sql>SELECT 1</sql>\n<sql>SELECT 2</sql>", None),
        ("```sql\nSELECT 1\n```\n或者\n```sql\nSELECT 2\n```", None),
        ("<sql>SELECT 'INSUFFICIENT_INFO' AS status</sql>", "SELECT 'INSUFFICIENT_INFO' AS status"),
        ("<thinking>INSUFFICIENT_INFO</thinking>\n<sql>SELECT 3</sql>", "SELECT 3"),
        ("SELECT '<sql>draft</sql>' AS label;", "SELECT '<sql>draft</sql>' AS label"),
        ("<sql>\n```postgresql\nSELECT 3;\n```\n</sql>", "SELECT 3"),
        ("<thinking>无法查询</thinking>\nINSUFFICIENT_INFO - 缺少表", "INSUFFICIENT_INFO"),
        ("<sql>INSUFFICIENT_INFO</sql>", "INSUFFICIENT_INFO"),
        ("<sql>\nSELECT 4", None),
    ],
)
def test_selects_only_unambiguous_final_answer(answer, expected):
    assert SQLGenerationChain(Mock())._extract_sql(answer) == expected


def test_only_initial_thinking_tags_are_displayed_as_a_draft():
    chain = SQLGenerationChain(Mock())
    assert chain._extract_thinking("  <think>草稿</think>SELECT 1") == "草稿"
    assert chain._extract_thinking("<sql>SELECT '<thinking>原文</thinking>'</sql>") is None


@pytest.mark.asyncio
async def test_ambiguous_generation_and_repair_do_not_publish_a_candidate():
    model = Mock()
    model.invoke.return_value.content = "<sql>SELECT 1</sql><sql>SELECT 2</sql>"
    model.ainvoke = AsyncMock(return_value=model.invoke.return_value)
    chain = SQLGenerationChain(model)
    for result in (chain.generate("原问题", {}), await chain.generate_async("原问题", {})):
        assert result["status"] == "extraction_failed"
        assert result["sql"] is None
    for result in (
        chain.fix_sql("SELECT 3", "", {}),
        await chain.fix_sql_async("SELECT 3", "", {}),
    ):
        assert result["status"] == "fix_failed"
        assert result["sql"] is None
