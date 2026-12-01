"""记忆上下文组装：长期记忆（摘要+事实）+ 短期记忆（近期对话）。

输出注入 SQL 生成提示词的 <conversation_context> 内容；
所有内容按不可信数据处理，由提示词层转义与限长。
"""
from typing import Any, Dict

from core.memory.short_term import ShortTermMemory


def build_memory_context(store, conversation_id: str,
                         short_term_turns: int = 10,
                         max_chars: int = 1800) -> str:
    """组装会话记忆上下文；无记忆时返回空字符串。"""
    if not store or not conversation_id:
        return ""
    memory: Dict[str, Any] = store.get_memory(conversation_id)
    messages = store.get_messages(conversation_id, limit=short_term_turns * 2 + 20)

    blocks = []
    summary = (memory.get("summary") or "").strip()
    facts = [f for f in (memory.get("facts") or []) if str(f).strip()]
    if summary or facts:
        parts = []
        if summary:
            parts.append(f"会话摘要：{summary}")
        if facts:
            parts.append("已确认的口径与偏好：\n- " + "\n- ".join(str(f) for f in facts))
        blocks.append("【长期记忆】\n" + "\n".join(parts))

    short_term = ShortTermMemory(window_turns=short_term_turns).build_context(messages)
    if short_term:
        blocks.append("【近期对话】\n" + short_term)

    text = "\n\n".join(blocks).strip()
    if not text:
        return ""
    if len(text) > max_chars:
        marker = "\n…[记忆内容已截断]"
        text = text[: max_chars - len(marker)] + marker
    return text
