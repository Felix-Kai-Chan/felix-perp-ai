"""LLM Provider 抽象：可插拔（mock / ollama / gemini / openrouter）。

任何 Provider 只负责"自然语言 -> 结构化意图"，绝不直接执行交易。
"""

from __future__ import annotations

from typing import Optional, Protocol


class LLMProvider(Protocol):
    name: str

    def parse_intent(self, text: str) -> Optional[dict]:
        """返回符合 contracts.INTENT_SCHEMA 的意图；无法解析时返回 None（纯聊天）。"""
        ...

    def reply(self, text: str) -> str:
        """无意图时的自然语言回复。"""
        ...
