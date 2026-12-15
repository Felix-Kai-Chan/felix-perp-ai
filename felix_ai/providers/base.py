"""LLM Provider 抽象：可插拔（mock / openai 兼容 / gemini / openrouter）。

任何 Provider 只负责"自然语言 -> 结构化意图"，绝不直接执行交易。
`stream_text` 是可选的：支持流式的 provider 实现它，叙事层会自动探测。
"""

from __future__ import annotations

from typing import Callable, List, Optional, Protocol


class LLMProvider(Protocol):
    name: str

    def parse_intent(self, text: str, history: Optional[List[dict]] = None) -> Optional[dict]:
        """返回符合 contracts.INTENT_SCHEMA 的意图；无法解析时返回 None（纯聊天）。

        history 是最近的对话轮次（[{"role": "user"|"assistant", "text": ..., "intent"?: ...}]），
        用于理解"再买一半"这类指代。
        """
        ...

    def reply(self, text: str) -> str:
        """无意图时的自然语言回复。"""
        ...


class StreamingProvider(Protocol):
    """可选能力：逐块吐字。messages 为 OpenAI 形状的 role/content 列表。"""

    name: str

    def stream_text(self, messages: List[dict], on_delta: Callable[[str], None]) -> str:
        ...
