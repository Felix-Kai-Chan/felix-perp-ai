"""短期记忆：按会话保存最近 N 轮对话，供意图解析理解"再买一半"这类指代。

设计取舍：
- 进程内存储（dict），单实例演示够用；多实例部署时应换成 Redis/DB。
- 会话键：已鉴权用钱包地址（跨重连保留），未鉴权用连接 id（同连接内保留）。
- 助手轮次可携带结构化意图（action+params），因为用户指代的是**上一次的意图**
  而不只是上一次的措辞。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

MAX_TURNS = 6


class ConversationMemory:
    def __init__(self, max_turns: int = MAX_TURNS) -> None:
        self.max_turns = max_turns
        self._by_key: Dict[str, List[Dict[str, Any]]] = {}

    def history(self, key: Optional[str]) -> List[Dict[str, Any]]:
        if not key:
            return []
        return [dict(it) for it in self._by_key.get(key, [])]

    def append(self, key: Optional[str], role: str, text: str,
               intent: Optional[Dict[str, Any]] = None) -> None:
        if not key or not text:
            return
        items = self._by_key.setdefault(key, [])
        entry: Dict[str, Any] = {"role": role, "text": str(text)}
        if intent:
            entry["intent"] = dict(intent) if isinstance(intent, dict) else {"action": str(intent)}
        items.append(entry)
        limit = self.max_turns * 2
        if len(items) > limit:
            del items[: len(items) - limit]

    def last_intent(self, key: Optional[str]) -> Optional[Dict[str, Any]]:
        for it in reversed(self._by_key.get(key or "", [])):
            got = it.get("intent")
            if got:
                return dict(got)
        return None

    def clear(self, key: Optional[str]) -> None:
        self._by_key.pop(key or "", None)


def render_history(items: List[Dict[str, Any]], max_turns: int = MAX_TURNS) -> str:
    """把历史渲染成给模型看的文本（用户/助手逐行）。"""
    if not items:
        return ""
    lines = []
    for it in items[-max_turns * 2:]:
        who = "用户" if it.get("role") == "user" else "助手"
        intent = it.get("intent")
        extra = ""
        if isinstance(intent, dict) and intent.get("action"):
            extra = "（意图:%s）" % intent["action"]
        lines.append("%s：%s%s" % (who, it.get("text", ""), extra))
    return "\n".join(lines)
