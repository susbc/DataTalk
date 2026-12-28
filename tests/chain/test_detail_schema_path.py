"""以合成的检验业务库检查原始明细、宽表和快照之间的选择。"""

import re
from copy import deepcopy
from html import escape

import pytest

from core.chain.schema_prompt import schema_prompt


@pytest.fixture
def lab():
    # 宽表命中全部业务词且最先召回，真正的明细关联只存在于其余四张表。
    fields = {
        "dwd_lab_wide": {
            "wide_score": "风险评分",
            "wide_text": "诊所名称患者姓名就诊项目样本浓度",
            "visit_id": "就诊编号",
            "patient_id": "患者编号",
            "sample_id": "样本编号",
            "clinic_id": "诊所编号",
        },
        "dim_patient_snapshot": {"snapshot_value": "患者姓名", "patient_id": "患者编号"},
        "dws_lab_daily": {"daily_total": "就诊项目"},
        "clinic_info": {"clinic_id": "诊所编号", "clinic_name": "诊所名称"},
        "patient_info": {
            "patient_id": "患者编号",
            "patient_name": "患者姓名",
            "clinic_id": "诊所编号",
        },
        "visit": {"visit_id": "就诊编号", "procedure_name": "就诊项目", "patient_id": "患者编号"},
        "sample": {"sample_id": "样本编号", "visit_id": "就诊编号", "density": "样本浓度"},
    }
    return {
        "tables": [{"table_name": name} for name in fields],
        "columns": [
            dict(table_name=name, column_name=key, column_type="INT", column_comment=label)
            for name, columns in fields.items()
            for key, label in columns.items()
        ],
        "knowledge_results": [({"node_type": "table", "name": "dwd_lab_wide"}, 0.99)],
    }


def _joins(text):
    [line] = [line for line in text.splitlines() if "候选关联键" in line]
    assert "未验证" in line and " ON " not in line
    return {frozenset(link) for link in re.findall(r"(\w+\.\w+) ↔ (\w+\.\w+)", line)}


_SAMPLE_VISIT = frozenset(("sample.visit_id", "visit.visit_id"))
_VISIT_PATIENT = frozenset(("visit.patient_id", "patient_info.patient_id"))
_PATIENT_CLINIC = frozenset(("patient_info.clinic_id", "clinic_info.clinic_id"))


@pytest.mark.parametrize(
    ("query", "links"),
    [
        ("列出患者姓名、就诊项目和样本浓度", {_SAMPLE_VISIT, _VISIT_PATIENT}),
        (
            "列出诊所名称、患者姓名、就诊项目和样本浓度",
            {_SAMPLE_VISIT, _VISIT_PATIENT, _PATIENT_CLINIC},
        ),
        ("按诊所名称列出样本浓度", {_SAMPLE_VISIT, _VISIT_PATIENT, _PATIENT_CLINIC}),
        # “患者”同时匹配多张表的键注释，需要按实体本身识别端点。
        ("患者样本", {_SAMPLE_VISIT, _VISIT_PATIENT}),
    ],
)
def test_detail_path_recovers_entities_and_bridges_despite_wide_table_hit(lab, query, links):
    before = deepcopy(lab)
    text = str(schema_prompt(**lab, query=query))
    assert _joins(text) == links
    assert "patient_name:" in text and "density:" in text and "procedure_name:" in text
    for table, field in (
        ("dwd_lab_wide", "wide_score"),
        ("dws_lab_daily", "daily_total"),
        ("dim_patient_snapshot", "snapshot_value"),
    ):
        assert f"表 [{table}]" in text
        assert f"{field}:" not in text
    assert lab == before


def test_four_table_hint_is_atomic_with_all_visible_keys_even_when_budget_is_tight(lab):
    prompt = schema_prompt(**lab, query="列出诊所名称、样本浓度")
    full = escape(str(prompt), quote=False)
    assert _joins(full) == {_SAMPLE_VISIT, _VISIT_PATIENT, _PATIENT_CLINIC}
    for cap in range(len(full) + 1):
        rendered = prompt.bounded(cap)
        assert len(rendered) <= cap
        if "候选关联键" in rendered:
            assert _joins(rendered) == _joins(full)
            assert all(
                rendered.count(f"{key}:") == 2 for key in ("visit_id", "patient_id", "clinic_id")
            )


@pytest.mark.parametrize(
    ("instruction", "expected"),
    [
        ("使用 dwd_lab_wide", "wide_score:"),
        ("同时返回 wide_score", "wide_score:"),
        ("按日报统计", "daily_total:"),
        ("核对历史快照", "snapshot_value:"),
        ("查询最近 7 天", "wide_text:"),
        ("统计近 7 天每天", "wide_text:"),
    ],
)
def test_specific_table_column_summary_snapshot_or_period_keeps_requested_schema(
    lab, instruction, expected
):
    text = str(schema_prompt(**lab, query=f"{instruction}，列出患者姓名、就诊项目和样本浓度"))
    assert expected in text


def test_existing_relationship_and_its_extra_constraint_take_precedence(lab):
    lab["relationships"] = [
        dict(
            from_table="dwd_lab_wide",
            from_column="sample_id",
            to_table="sample",
            to_column="sample_id",
            extra_condition="dwd_lab_wide.wide_score > 0",
        )
    ]
    text = str(schema_prompt(**lab, query="列出患者姓名、就诊项目和样本浓度"))
    assert "wide_score:" in text
    assert "dwd_lab_wide.sample_id = sample.sample_id" in text
    assert "dwd_lab_wide.wide_score > 0" in text
    assert "候选关联键" not in text


def test_partial_path_does_not_hide_wide_table_when_an_entity_is_unreachable(lab):
    for column in lab["columns"]:
        if column["table_name"] == "visit" and column["column_name"] == "patient_id":
            column["column_type"] = "VARCHAR"
    text = str(schema_prompt(**lab, query="列出诊所名称、患者姓名、就诊项目和样本浓度"))
    assert "wide_text:" in text
    assert "visit.patient_id ↔ patient_info.patient_id" not in text
    assert "patient_info.patient_id ↔ visit.patient_id" not in text


def test_one_entity_does_not_trigger_a_multi_table_replacement(lab):
    text = str(schema_prompt(**lab, query="列出患者姓名"))
    assert "wide_text:" in text and "snapshot_value:" in text
    assert "候选关联键" not in text


def test_wide_table_keeps_a_requested_metric_missing_from_the_detail_path(lab):
    # 用户只提中文指标名，靠显式表名或列名保护此处无法生效。
    text = str(schema_prompt(**lab, query="列出患者姓名、就诊项目和风险评分"))
    assert "patient_name:" in text and "procedure_name:" in text
    assert "wide_score:INT 风险评分" in text
