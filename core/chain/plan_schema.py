"""关系计划的本地与生成时约束。原生格式仅作用于本次规划调用。"""

from __future__ import annotations

import json


def plan_format():
    expr = dict(type="string", minLength=1, maxLength=768)
    source = dict(type="string", minLength=1, maxLength=135)
    join = dict(
        type="object",
        additionalProperties=False,
        required=["type", "source", "on"],
        properties=dict(type={"type": "string", "enum": ["inner", "left"]}, source=source, on=expr),
    )

    def expressions(n):
        return dict(type="array", minItems=1, maxItems=n, items=expr)

    step = dict(
        type="object",
        additionalProperties=False,
        required=["grain", "source", "select"],
        properties=dict(
            grain={"type": "string", "enum": ["rows", "aggregate", "window"]},
            source=source,
            joins=dict(type="array", items=join, minItems=1, maxItems=5),
            select=expressions(24),
            filter=expr,
            group=expressions(12),
            having=expr,
            distinct=dict(type="boolean"),
            order=expressions(12),
            limit=dict(type="integer", minimum=1, maximum=10000),
        ),
    )
    return dict(
        type="object",
        additionalProperties=False,
        required=["steps"],
        properties=dict(steps=dict(type="array", items=step, maxItems=6)),
    )


def supports_format(model):
    return getattr(model, "_llm_type", None) == "ollama-chat" or callable(
        getattr(type(model), "with_plan_schema", None)
    )


def constrained(model):
    # ChatOllama 从实例构造顶层 format 参数。复制实例以保留其超时、认证及其余生成配置。
    if getattr(model, "_llm_type", None) == "ollama-chat":
        clone = getattr(model, "model_copy", None) or model.copy
        return clone(update={"format": plan_format()})
    return model.with_plan_schema(plan_format())


def accepts(content):
    if not isinstance(content, str) or not 0 < len(content) <= 8192:
        return False
    from jsonschema import Draft202012Validator

    try:
        return Draft202012Validator(plan_format()).is_valid(json.loads(content))
    except (ValueError, RecursionError):
        return False


def stages(intent):
    """按输入行、统计行、窗口行及结果筛选的依赖顺序给出最少步骤。"""
    operations = {w.operation for w in intent.windows}
    totals = intent.has("合计|总额|求和|总和|之和|笔数|总量|总金额|汇总")
    extremum = intent.has("前[一二三四五六七八九十1-9]|最高|最低|最多|最少|首位|冠军")
    if (
        "rank" in operations
        and totals
        and extremum
        and not intent.has("单笔|单条|单次|累计|一笔|一单|单价")
    ):
        return ("aggregate", "window", "rows")
    if (
        totals
        and intent.has("日均|每日平均|按日平均|每天平均")
        and intent.has("每月|月份|年月|按月")
    ):
        return ("aggregate", "aggregate")
    if (
        "previous" in operations
        and intent.has("高于|大于|低于|少于|超过|下降|上升")
        and intent.has("只列|筛选|只保留|找出|只取")
    ):
        return ("window", "rows")
    return ()


def ordered(content, expected):
    """允许关联前的清洗等附加步骤，不能颠倒有依赖关系的步骤。"""
    if not expected:
        return True
    steps = iter(item.get("grain") for item in json.loads(content)["steps"])
    return all(kind in steps for kind in expected)
