"""草稿状态机：draft -> pending_confirm -> confirmed -> submitted -> done/failed/cancelled。

任何状态迁移都必须显式声明并在执行层再次校验，杜绝"重复确认/越权执行"。
"""

from __future__ import annotations

DRAFT = "draft"
PENDING = "pending_confirm"
CONFIRMED = "confirmed"
SUBMITTED = "submitted"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

ALL_STATES = {DRAFT, PENDING, CONFIRMED, SUBMITTED, DONE, FAILED, CANCELLED}
TERMINAL_STATES = {DONE, FAILED, CANCELLED}

TRANSITIONS = {
    DRAFT: {PENDING, CANCELLED},
    PENDING: {CONFIRMED, CANCELLED},
    CONFIRMED: {SUBMITTED, FAILED},
    SUBMITTED: {DONE, FAILED},
    DONE: set(),
    FAILED: set(),
    CANCELLED: set(),
}


class TransitionError(ValueError):
    """非法的状态迁移。"""


def can_transition(src: str, dst: str) -> bool:
    return dst in TRANSITIONS.get(src, set())


def require_transition(src: str, dst: str) -> None:
    if not can_transition(src, dst):
        raise TransitionError("illegal transition: %s -> %s" % (src, dst))
