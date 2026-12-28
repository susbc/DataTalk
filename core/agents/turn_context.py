"""工作台和工作流共同使用的话题边界与澄清答复。"""
from __future__ import annotations

import re

from core.conversation.context_manager import TaskState

from .response import AgentResponse, AgentStatus
from .router import RouteResult
from .sql_input import split_sql_request


def start_topic(snapshot: dict) -> dict:
    """路由完成后，专业 Agent 也只能看到保留选库和方言的空任务。"""
    previous = snapshot.get("current_task") or {}
    target = snapshot.get("target_database_id")
    task = TaskState(
        database_connection_id=target if target is not None else previous.get("database_connection_id"),
        dialect=snapshot.get("target_dialect") or previous.get("dialect"),
    )
    return {
        **snapshot, "current_task": task.to_dict(), "recent_tables": [], "recent_columns": [],
        "recent_message_ids": [], "has_recent_sql": False, "conversation_context": "",
    }


def finish_turn(route: RouteResult, response: AgentResponse, question: str, previous: dict) -> None:
    if route.diagnostics.get("new_topic") is True:
        response.context_update["reset_topic"] = True
        response.diagnostics["reset_topic"] = True
        task = response.context_update.setdefault("task", {})
        for key in ("database_connection_id", "dialect"):
            task.setdefault(key, previous.get(key))
    pending = _missing_parameter(route, response, question)
    if previous.get("pending_parameters") or pending:
        response.context_update.setdefault("task", {})["pending_parameters"] = pending
        if pending:
            response.diagnostics["pending_parameters"] = pending


def _missing_parameter(route: RouteResult, response: AgentResponse, question: str) -> dict:
    if response.status != AgentStatus.WAITING_FOR_INPUT:
        return {}
    prompt = response.content
    intents = (route.intent, route.diagnostics.get("rule_intent"), route.diagnostics.get("llm_intent"))
    if re.search(r"表名|哪张表|哪个表", prompt) and re.search(r"结构|字段|列名", question):
        return {"slot": "schema_table"}
    if "sql_optimize" in intents and "SQL" in prompt.upper():
        return {"slot": "optimize_sql"}
    if re.search(r"时间|日期", prompt) and re.search(r"按|口径|哪个|哪种|还是", prompt):
        if "sql_generate" in intents:
            return {"slot": "time_field", "question": question}
    return {}


def complete_question(pending: dict, answer: str) -> str:
    """仅对独立、形态明确的答复补回需求，不把上轮模型输出当成新的用户指令。"""
    slot = pending.get("slot")
    text = answer.strip()
    if slot == "schema_table":
        match = re.fullmatch(r"`?([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)`?\s*(?:表)?[。.]?", text, re.ASCII)
        if match and match[1].lower() not in {"sql", "select", "hi", "ok", "no", "yes"}:
            return f"查看 {match[1]} 表结构"
    if slot == "optimize_sql":
        sql, instruction = split_sql_request(text)
        if sql and not instruction.strip() and re.match(r"(?:SELECT|WITH)\b", sql, re.I):
            return f"调优以下 SQL\n{answer}"
    if slot == "time_field" and pending.get("question"):
        if re.fullmatch(r"(?:按|用|以)?[一-鿿a-zA-Z_]{1,16}(?:时间|日期|_time|_date)(?:为准|算|统计)?[。.]?", text):
            if not re.search(r"换个|另外|新问题|查询|查一下", text):
                return f"{pending['question']}\n本轮补充的时间口径为 {text}"
    return answer
