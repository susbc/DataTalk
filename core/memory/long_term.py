"""长期记忆：滚动摘要 + 持久事实的周期性巩固。

每 interval 条助手消息后触发一次巩固：由 LLM 把「现有摘要 + 新增对话」
压缩为新的滚动摘要，并抽取口径/偏好类持久事实（如"按月份拆分""只看
最近 30 天"）。巩固失败只记日志，不影响对话主链路。
"""
import json
import re
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger

from core.conversation.messages import include_in_memory
from core.utils.deadline import deadline_after, invoke_model

_CONSOLIDATE_SYSTEM = """你是对话记忆整理助手，负责为数据分析对话维护长期记忆。

从新增对话中提取：
1. summary：整个会话的滚动摘要（<=200 字），概括分析目标、已得出的关键结论与口径
2. facts：持久事实列表（每条 <=40 字），只保留跨轮有用的口径与偏好，例如：
   - 用户习惯的时间范围、拆分维度、排序方式
   - 已确认的业务口径（如"消费总额=orders.amount 求和"）
   - 用户纠正过的错误理解

输出严格的 JSON，不要输出任何其他文字：
{"summary": "...", "facts": ["...", "..."]}"""


class LongTermMemory:
    """长期记忆巩固器（LLM 驱动，失败静默降级）。"""

    def __init__(self, llm, interval: int = 4, summary_max_chars: int = 600,
                 max_facts: int = 20):
        self.llm = llm
        self.interval = max(1, int(interval))
        self.summary_max_chars = max(100, int(summary_max_chars))
        self.max_facts = max(3, int(max_facts))

    def maybe_consolidate(self, store, conversation_id: str,
                          assistant_message_count: int, *, database_id: str | int | None = None,
                          expected_updated_at: float | None = None) -> bool:
        """达到巩固间隔时执行巩固；返回是否执行。"""
        if assistant_message_count <= 0 or assistant_message_count % self.interval:
            return False
        try:
            return self._consolidate(store, conversation_id, database_id, expected_updated_at)
        except Exception as e:
            logger.warning(f"长期记忆巩固失败（已跳过）：{type(e).__name__}")
            return False

    def _consolidate(self, store, conversation_id: str, database_id, expected_updated_at) -> bool:
        snapshot = store.memory_snapshot(
            conversation_id, limit=self.interval * 2 + 10,
            database_id=database_id, expected_updated_at=expected_updated_at,
        )
        if snapshot is None:
            return False
        memory, messages, revision = snapshot
        turns = self._recent_assistant_turns(messages, self.interval)
        if not turns:
            return False

        existing_summary = memory.get("summary") or "（暂无摘要）"
        existing_facts = memory.get("facts") or []
        prompt = HumanMessage(content=(
            f"现有摘要：\n{existing_summary}\n\n"
            f"现有事实：\n{json.dumps(existing_facts, ensure_ascii=False)}\n\n"
            f"新增对话（最近 {self.interval} 轮）：\n{turns}\n\n"
            "请合并输出更新后的 JSON。"
        ))
        # 摘要是可选步骤，模型不可用时让本轮对话继续。
        with deadline_after(30):
            response = invoke_model(self.llm, [SystemMessage(content=_CONSOLIDATE_SYSTEM), prompt])
        parsed = self._parse_json(response.content or "")
        if (not parsed or not isinstance(parsed.get("summary"), str) or not parsed["summary"].strip()
                or not isinstance(parsed.get("facts"), list) or not all(isinstance(f, str) for f in parsed["facts"])):
            logger.warning("长期记忆巩固失败，模型返回的摘要或事实格式无效")
            return False

        summary = parsed["summary"].strip()[: self.summary_max_chars]
        facts = self._merge_facts(existing_facts, parsed["facts"])
        if not store.update_memory(conversation_id, summary, facts, expected_revision=revision):
            return False
        logger.info(
            f"长期记忆已巩固：conversation_id={conversation_id[:8]}, "
            f"summary_chars={len(summary)}, facts={len(facts)}"
        )
        return True

    @staticmethod
    def _recent_assistant_turns(messages: List[Dict[str, Any]],
                                n_turns: int) -> str:
        """取最近 n_turns 轮（用户消息切分）的对话文本。"""
        user_positions = [
            i for i, m in enumerate(messages) if m.get("role") == "user"
        ]
        if not user_positions:
            start = max(0, len(messages) - n_turns * 2)
        else:
            start = user_positions[-min(n_turns, len(user_positions))]
        lines = []
        for m in messages[start:]:
            if not include_in_memory(m):
                continue
            if m.get("role") == "user":
                lines.append(f"用户：{(m.get('content') or '').strip()}")
            elif m.get("role") == "assistant":
                sql = (m.get("sql") or "").strip()
                if sql:
                    lines.append(f"助手 SQL：{sql[:300]}")
                if m.get("error"):
                    lines.append(f"助手备注：{m['error']}")
        return "\n".join(lines)[-3000:]

    @staticmethod
    def _parse_json(text: str) -> Optional[Dict[str, Any]]:
        if not text:
            return None
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _merge_facts(self, existing: List[str],
                     new: Any) -> List[str]:
        merged: List[str] = []
        for fact in list(existing or []) + list(new or []):
            text = str(fact).strip()[:60]
            if text and text not in merged:
                merged.append(text)
        return merged[-self.max_facts:]
