"""草稿持久化 + 执行器 + 状态机服务。

关键安全约束：
- 写操作必须先有草稿（draft），并迁移到 pending_confirm 后，只有收到用户显式 confirm 才进入执行。
- 每次迁移用"期望旧状态"做乐观锁，重复确认会失败而不是重复执行。
- 所有关键事件写入审计（ai_audit）。
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any, Dict, List, Optional, Protocol

from . import state
from .db import exec_sql


class DraftError(RuntimeError):
    pass


class DraftNotFound(DraftError):
    pass


class ConfirmRejected(DraftError):
    pass


class Executor(Protocol):
    def execute(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        ...


class DryRunExecutor:
    """默认执行器：不真实下单，仅演示"确认闸门 -> 状态机 -> 结果回写"的闭环。

    真实下单需要持有可签名身份的提交服务（AI 永不持私钥），接入时替换本执行器即可。
    """

    mode = "dry_run"

    def execute(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "executed": False,
            "mode": self.mode,
            "action": action,
            "params": params,
            "note": "signed order submitter not wired; dry-run only",
        }


class DraftStore(Protocol):
    def create(self, *, user: str, action: str, params: Dict[str, Any], say: str, idem_key: str) -> Dict[str, Any]:
        ...

    def get(self, draft_id: int) -> Optional[Dict[str, Any]]:
        ...

    def update_status(self, draft_id: int, expected: str, new: str, result: Optional[Dict[str, Any]]) -> bool:
        ...

    def audit(self, draft_id: Optional[int], user: str, event: str, payload: Dict[str, Any]) -> None:
        ...


class MemoryDraftStore:
    """内存实现：离线演示/单测用。"""

    def __init__(self) -> None:
        self._by_id: Dict[int, Dict[str, Any]] = {}
        self._by_idem: Dict[str, int] = {}
        self._audits: List[Dict[str, Any]] = []
        self._next = 1

    def create(self, *, user: str, action: str, params: Dict[str, Any], say: str, idem_key: str) -> Dict[str, Any]:
        if idem_key in self._by_idem:
            return self.get(self._by_idem[idem_key])  # type: ignore[return-value]
        draft = {
            "id": self._next,
            "user_addr": user,
            "action": action,
            "params": copy.deepcopy(params),
            "say": say,
            "status": state.DRAFT,
            "idem_key": idem_key,
            "result": None,
        }
        self._by_id[self._next] = draft
        self._by_idem[idem_key] = self._next
        self._next += 1
        return copy.deepcopy(draft)

    def get(self, draft_id: int) -> Optional[Dict[str, Any]]:
        d = self._by_id.get(draft_id)
        return copy.deepcopy(d) if d else None

    def update_status(self, draft_id: int, expected: str, new: str, result: Optional[Dict[str, Any]]) -> bool:
        d = self._by_id.get(draft_id)
        if not d or d["status"] != expected:
            return False
        d["status"] = new
        d["result"] = copy.deepcopy(result)
        return True

    def audit(self, draft_id: Optional[int], user: str, event: str, payload: Dict[str, Any]) -> None:
        self._audits.append({
            "draft_id": draft_id,
            "user_addr": user,
            "event": event,
            "payload": copy.deepcopy(payload),
        })

    def audits(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._audits)


class PgDraftStore:
    """psql 实现：本地有 PG 时启用（幂等键 + 乐观锁迁移）。"""

    def __init__(self, psql_bin: str, dsn: str) -> None:
        self.psql_bin = psql_bin
        self.dsn = dsn

    def _sql(self, sql: str, variables: Dict[str, str]) -> str:
        return exec_sql(self.psql_bin, self.dsn, sql, variables=variables)

    def create(self, *, user: str, action: str, params: Dict[str, Any], say: str, idem_key: str) -> Dict[str, Any]:
        sql = """
INSERT INTO ai_drafts (user_addr, action, params, say, status, idem_key)
VALUES (:'user', :'action', :'params'::jsonb, :'say', 'draft', :'idem')
ON CONFLICT (idem_key) DO UPDATE SET updated_at = now()
RETURNING id
""".strip()
        out = self._sql(sql, {
            "user": user,
            "action": action,
            "params": json.dumps(params, ensure_ascii=False),
            "say": say or "",
            "idem": idem_key,
        })
        draft_id = int(out.splitlines()[0].strip())
        got = self.get(draft_id)
        if got is None:
            raise DraftError("failed to load draft %s after insert" % draft_id)
        return got

    def get(self, draft_id: int) -> Optional[Dict[str, Any]]:
        sql = """
SELECT row_to_json(t)::text FROM (
  SELECT id, user_addr, action, params, say, status, idem_key, result
  FROM ai_drafts WHERE id = :'id'::bigint
) t
""".strip()
        out = self._sql(sql, {"id": str(draft_id)})
        if not out:
            return None
        row = json.loads(out.splitlines()[0])
        return {
            "id": row.get("id"),
            "user_addr": row.get("user_addr"),
            "action": row.get("action"),
            "params": row.get("params") or {},
            "say": row.get("say"),
            "status": row.get("status"),
            "idem_key": row.get("idem_key"),
            "result": row.get("result"),
        }

    def update_status(self, draft_id: int, expected: str, new: str, result: Optional[Dict[str, Any]]) -> bool:
        sql = """
UPDATE ai_drafts SET status = :'new', result = :'result'::jsonb, updated_at = now()
WHERE id = :'id'::bigint AND status = :'expected'
RETURNING id
""".strip()
        out = self._sql(sql, {
            "id": str(draft_id),
            "expected": expected,
            "new": new,
            "result": json.dumps(result or {}, ensure_ascii=False),
        })
        return bool(out.strip())

    def audit(self, draft_id: Optional[int], user: str, event: str, payload: Dict[str, Any]) -> None:
        sql = """
INSERT INTO ai_audit (draft_id, user_addr, event, payload)
VALUES (NULLIF(:'draft_id', '')::bigint, :'user', :'event', :'payload'::jsonb)
""".strip()
        self._sql(sql, {
            "draft_id": "" if draft_id is None else str(draft_id),
            "user": user or "",
            "event": event,
            "payload": json.dumps(payload, ensure_ascii=False),
        })


class DraftService:
    def __init__(self, store: DraftStore, executor: Executor) -> None:
        self.store = store
        self.executor = executor

    # ---- 提案 ----

    def propose(
        self,
        *,
        user: str,
        action: str,
        params: Dict[str, Any],
        say: str = "",
        idem_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = idem_key or uuid.uuid4().hex
        draft = self.store.create(user=user, action=action, params=params, say=say, idem_key=key)
        if draft["status"] == state.DRAFT:
            self._transition(draft["id"], state.DRAFT, state.PENDING, None)
            draft = self.store.get(draft["id"]) or draft
            self.store.audit(draft["id"], user, "proposed", {"action": action, "params": params})
        return draft

    # ---- 确认 / 取消 ----

    def confirm(self, draft_id: int) -> Dict[str, Any]:
        draft = self._require(draft_id)
        if draft["status"] != state.PENDING:
            raise ConfirmRejected("draft %s is %s, expected pending_confirm" % (draft_id, draft["status"]))
        user = draft.get("user_addr") or ""
        self._transition(draft_id, state.PENDING, state.CONFIRMED, None)
        self.store.audit(draft_id, user, "confirmed", {})

        self._transition(draft_id, state.CONFIRMED, state.SUBMITTED, None)
        try:
            result = self.executor.execute(draft["action"], draft["params"])
        except Exception as exc:  # noqa: BLE001 - 执行器任何异常都转为失败态
            err = {"error": str(exc)}
            self._transition(draft_id, state.SUBMITTED, state.FAILED, err)
            self.store.audit(draft_id, user, "failed", err)
            return {"draft": self.store.get(draft_id), "result": {"ok": False, **err}}

        self._transition(draft_id, state.SUBMITTED, state.DONE, result)
        self.store.audit(draft_id, user, "done", result)
        return {"draft": self.store.get(draft_id), "result": {"ok": True, **(result or {})}}

    def cancel(self, draft_id: int) -> Dict[str, Any]:
        draft = self._require(draft_id)
        if draft["status"] == state.DRAFT:
            self._transition(draft_id, state.DRAFT, state.CANCELLED, None)
        elif draft["status"] == state.PENDING:
            self._transition(draft_id, state.PENDING, state.CANCELLED, None)
        else:
            raise DraftError("cannot cancel draft in state %s" % draft["status"])
        self.store.audit(draft_id, draft.get("user_addr") or "", "cancelled", {})
        return self.store.get(draft_id)  # type: ignore[return-value]

    # ---- 内部 ----

    def _require(self, draft_id: int) -> Dict[str, Any]:
        draft = self.store.get(draft_id)
        if draft is None:
            raise DraftNotFound("draft %s not found" % draft_id)
        return draft

    def _transition(self, draft_id: int, expected: str, new: str, result: Optional[Dict[str, Any]]) -> None:
        state.require_transition(expected, new)
        if not self.store.update_status(draft_id, expected, new, result):
            raise DraftError("state conflict: draft %s is not %s" % (draft_id, expected))
