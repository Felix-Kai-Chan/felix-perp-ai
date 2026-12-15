"""叙事层：把工具返回的事实讲成人话，并守住"不许编数字"。

分工是刻意的：
- `registry.summarize` 是**事实层**（确定性、可单测、只读数值）；
- 本模块只负责**措辞**，LLM 不得引入 facts 之外的数字。

流式按句切分：既满足"边说边吐字"，也让每一句都能在发出前做数字白名单校验。
校验不过就整段落回模板 —— 宁可少说，不可说错。
"""

from __future__ import annotations

import re
from typing import Callable, List, Optional, Tuple

NARRATE_SYSTEM = """你是 Felix 永续合约交易站的播报员。
规则：
- 只能使用给定 facts 里出现过的数字，不得新增、推算或换算。
- 不得声称任何操作已执行；下单只能说"已生成草稿，等你确认"。
- 最多三句，口语、简短，不用 Markdown、不用列表符号、不用表情。
- 直接输出正文。"""

_NUM_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_SENT_SPLIT = re.compile(r"(?<=[。！？；!?;\n])")


def number_set(text: str) -> set:
    """抽出文本里的数字并归一化（去千分位、去尾随 0），用于白名单比对。"""
    out = set()
    for raw in _NUM_RE.findall(text or ""):
        token = raw.replace(",", "")
        try:
            from decimal import Decimal

            out.add(str(Decimal(token).normalize()))
        except Exception:  # noqa: BLE001 - 非法数字直接按原文比对
            out.add(token)
    return out


def split_sentences(buffer: str) -> Tuple[List[str], str]:
    """切出完整句子，返回 (完整句列表, 未完成的尾巴)。"""
    if not buffer:
        return [], ""
    parts = _SENT_SPLIT.split(buffer)
    if len(parts) <= 1:
        return [], buffer
    tail = parts[-1]
    sentences = [p for p in parts[:-1] if p.strip()]
    return sentences, tail


def build_messages(facts: str, question: str) -> List[dict]:
    user = (
        "<data>\n%s\n</data>\n\n"
        "用户刚才问：%s\n"
        "请用不超过三句话播报这段数据。" % ((facts or "（无数据）").strip(), (question or "").strip())
    )
    return [
        {"role": "system", "content": NARRATE_SYSTEM},
        {"role": "user", "content": user},
    ]


class Narrator:
    """把 facts 变成一句句人话；provider 不支持流式就整段落回模板。"""

    def __init__(self, provider) -> None:
        self.provider = provider

    def _can_stream(self) -> bool:
        return callable(getattr(self.provider, "stream_text", None))

    def stream(
        self,
        facts: str,
        question: str,
        template: str,
        on_sentence: Callable[[str], None],
        allow_extra: Optional[str] = None,
    ) -> str:
        """逐句回调；返回实际播出的完整文本（可能等于 template）。"""
        allowed = number_set(facts) | number_set(question) | number_set(allow_extra or "")
        emitted: List[str] = []
        bailed = False

        def flush(text: str) -> None:
            nonlocal bailed
            sentence = text.strip()
            if not sentence or bailed:
                return
            extra = number_set(sentence) - allowed
            if extra:
                # LLM 编了 facts 里没有的数字：整段落回模板，且不再继续播。
                bailed = True
                if template and not emitted:
                    emitted.append(template)
                    on_sentence(template)
                return
            emitted.append(sentence)
            on_sentence(sentence)

        if self._can_stream():
            buffer: List[str] = []

            def on_delta(delta: str) -> None:
                buffer.append(delta)
                sentences, rest = split_sentences("".join(buffer))
                if sentences:
                    for s in sentences:
                        flush(s)
                    buffer[:] = [rest]

            try:
                self.provider.stream_text(build_messages(facts, question), on_delta)
                flush("".join(buffer))
            except Exception:  # noqa: BLE001 - 叙事失败必须静默降级
                if not emitted:
                    emitted.append(template)
                    on_sentence(template)
                return "".join(emitted)
        else:
            if template:
                emitted.append(template)
                on_sentence(template)
            return "".join(emitted)

        if not emitted:
            emitted.append(template)
            on_sentence(template)
        return "".join(emitted)
