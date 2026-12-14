"""短期记忆：对话窗口内最近若干轮对话的紧凑表示。

以「轮」为单位（一轮 = 用户提问 + 助手回答），
超出窗口的旧轮次丢弃（由长期记忆承接），进入提示词前做字符预算截断。
"""
from typing import Any, Dict, List

from core.conversation.messages import include_in_memory


class ShortTermMemory:
    """短期工作记忆：保留最近 window_turns 轮对话。"""

    def __init__(self, window_turns: int = 10, max_chars: int = 1500):
        self.window_turns = max(1, int(window_turns))
        self.max_chars = max(200, int(max_chars))

    def build_context(self, messages: List[Dict[str, Any]]) -> str:
        """从消息列表构造短期记忆文本（不含当前提问）。"""
        turns = self._take_last_turns(messages, self.window_turns)
        if not turns:
            return ""
        return self._render(turns)

    @staticmethod
    def _take_last_turns(messages: List[Dict[str, Any]],
                         window_turns: int) -> List[Dict[str, Any]]:
        """以用户消息为轮边界，取最近 window_turns 轮的全部消息。"""
        user_positions = [
            i for i, m in enumerate(messages) if m.get("role") == "user"
        ]
        if not user_positions:
            return messages[-window_turns:] if messages else []
        start = user_positions[-min(window_turns, len(user_positions))]
        return messages[start:]

    def _render(self, turns: List[Dict[str, Any]]) -> str:
        lines: List[str] = []
        for msg in turns:
            if not include_in_memory(msg):
                continue
            role = msg.get("role")
            if role == "user":
                lines.append(f"用户：{msg.get('content', '').strip()}")
            elif role == "assistant":
                lines.append(f"助手：{self._summarize_assistant(msg)}")
        text = "\n".join(line for line in lines if line.strip())
        if len(text) <= self.max_chars:
            return text
        marker = "…[早期对话已省略]\n"
        budget = self.max_chars - len(marker)
        # 优先保留完整的最近消息。单条超长时仍保留末尾的最新修正。
        kept = []
        for line in reversed(lines):
            cost = len(line) + bool(kept)
            if cost > budget:
                if not kept:
                    kept.append(line[-budget:])
                break
            kept.append(line)
            budget -= cost
        return marker + "\n".join(reversed(kept))

    @staticmethod
    def _summarize_assistant(msg: Dict[str, Any]) -> str:
        sql = (msg.get("sql") or "").strip()
        status = msg.get("status") or ""
        error = (msg.get("error") or "").strip()
        if error:
            return f"生成失败（{error}）"
        if sql:
            first_line = sql.splitlines()[0]
            if len(first_line) > 120:
                first_line = first_line[:120] + "…"
            suffix = "，执行成功" if status == "executed" else ""
            return f"生成 SQL{suffix}：{first_line}"
        return (msg.get("content") or "").strip()[:120]
