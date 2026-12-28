"""对话消息的校验状态。旧版曾将含 SQL 的失败响应保存为 success。"""
from typing import Any, Literal


def current_topic(messages: list[dict]) -> list[dict]:
    """保留切题当轮的用户问题和答复。切题标记随助手答复原子写入。"""
    for index in range(len(messages) - 1, -1, -1):
        msg = messages[index]
        meta = msg.get("meta") or {}
        if msg.get("role") == "assistant" and (meta.get("diagnostics") or {}).get("reset_topic") is True:
            if index and messages[index - 1].get("role") == "user":
                index -= 1
            return messages[index:]
    return messages


def sql_validation_state(msg: dict[str, Any]) -> tuple[
    Literal["failed", "pending", "passed", "legacy"], str
]:
    """读取新旧消息中的校验信号。历史记录没有校验字段时由执行层复核。"""
    meta = msg.get("meta") or {}
    diagnostics = meta.get("diagnostics") or {}
    candidate = next(
        (a.get("data") or {} for a in meta.get("artifacts") or [] if a.get("type") == "sql"), {}
    )
    validation = candidate.get("validation") or {}
    if (
        msg.get("status") == "error" or meta.get("agent_status") == "failed"
        or diagnostics.get("generation_status") == "error"
        or diagnostics.get("validation_valid") is False or diagnostics.get("executable") is False
        or validation.get("valid") is False or candidate.get("executable") is False
    ):
        errors = validation.get("errors") or []
        issues = validation.get("issues") or []
        issue = next((i.get("message") for i in issues if isinstance(i, dict) and i.get("message")), "")
        return "failed", msg.get("error") or issue or (errors[0] if errors else "")
    if validation.get("valid") is True or diagnostics.get("validation_valid") is True:
        return "passed", ""
    if "validation" in candidate or "validation_valid" in diagnostics:
        return "pending", ""
    return "legacy", ""


def include_in_memory(msg: dict[str, Any]) -> bool:
    """历史预览只在页面展示，失败的助手候选也不能成为后续生成或长期摘要的依据。"""
    if (msg.get("meta") or {}).get("history_preview"):
        return False
    return msg.get("role") != "assistant" or sql_validation_state(msg)[0] not in {"failed", "pending"}
