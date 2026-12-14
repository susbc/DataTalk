"""记忆上下文组装：长期记忆（摘要+事实）+ 短期记忆（近期对话）。

输出注入 SQL 生成提示词的 <conversation_context> 内容；
所有内容按不可信数据处理，由提示词层转义与限长。
"""
from core.memory.short_term import ShortTermMemory


def build_memory_context(store, conversation_id: str,
                         short_term_turns: int = 10,
                         max_chars: int = 1800, *, before_id: int | None = None,
                         database_id: str | int | None = None, expected_updated_at: float | None = None) -> str:
    """组装会话记忆上下文；无记忆时返回空字符串。"""
    if not store or not conversation_id or max_chars <= 0:
        return ""
    snapshot = store.memory_snapshot(
        conversation_id, limit=short_term_turns * 2 + 20, before_id=before_id,
        database_id=database_id, expected_updated_at=expected_updated_at,
    )
    if snapshot is None:
        return ""
    memory, messages, _ = snapshot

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
        marker = "…[记忆内容已截断]\n"
        if max_chars <= len(marker):
            return text[-max_chars:]
        text = marker + text[-(max_chars - len(marker)):]
    return text
