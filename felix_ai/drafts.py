"""草稿持久化 + 执行器 + 状态机服务。

关键安全约束：
- 写操作必须先有草稿（draft），并迁移到 pending_confirm 后，只有收到用户显式 confirm 才进入执行。
- 每次迁移用"期望旧状态"做乐观锁，重复确认会失败而不是重复执行。
- 所有关键事件写入审计（ai_audit）。
"""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Protocol

from . import state
from .db import exec_sql
from .tools.api_client import ApiClient, ApiError


class DraftError(RuntimeError):
    pass


class DraftNotFound(DraftError):
    pass


class ConfirmRejected(DraftError):
    pass


class Executor(Protocol):
    def execute(self, action: str, params: Dict[str, Any],
                *, idem_key: Optional[str] = None,
                signed_order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        ...


class DryRunExecutor:
    """默认执行器：不真实下单，仅演示"确认闸门 -> 状态机 -> 结果回写"的闭环。

    真实下单需要持有可签名身份的提交服务（AI 永不持私钥），接入时替换本执行器即可。
    """

    mode = "dry_run"

    def execute(self, action: str, params: Dict[str, Any],
                *, idem_key: Optional[str] = None,
                signed_order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {
            "executed": False,
            "mode": self.mode,
            "action": action,
            "params": params,
            "note": "signed order submitter not wired; dry-run only",
        }


class ExecutorError(RuntimeError):
    """执行器失败（上游拒绝/不支持）：由 DraftService 转成 failed 草稿。"""


class GoApiExecutor:
    """Sepolia 真实下单执行器：把草稿转成对现有 Go API 的请求。

    AI 永不持私钥：EIP-712 订单签名必须由前端钱包（MetaMask）在 confirm 时提供，
    这里只负责把已签字段透传到 `/api/orders`；未签名的订单会被 Go 以 400 拒绝，
    状态机记为 failed 并把错误回给用户。
    """

    mode = "live"

    def __init__(self, client: ApiClient) -> None:
        self.client = client

    def execute(self, action: str, params: Dict[str, Any],
                *, idem_key: Optional[str] = None,
                signed_order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if action == "place_order":
            return self._place_order(params, idem_key, signed_order)
        if action == "cancel_order":
            return self._cancel_order(params, idem_key, signed_order)
        if action == "update_bot_config":
            return self._update_bot_config(params, idem_key)
        if action == "start_bot":
            return self._start_bot(params, idem_key)
        if action == "stop_bot":
            return self._stop_bot(params, idem_key)
        raise ExecutorError("live 模式不支持动作：%s" % action)

    @staticmethod
    def _friendly_api_error(err: str) -> str:
        """把 Go 侧签名/参数报错翻译成可读中文，避免用户面对原始 HTTP 400。"""
        low = err.lower()
        if "outside configured market range" in low:
            # 区间来自 felix-perp-orderbook/pkg/types/order.go 的 MinPrice1e8 / MaxPrice1e8（1e8 标度）
            return "价格超出允许范围（100 ~ 150,000 USDT）：请检查数量和价格是否填反，把价格改到区间内再试。"
        if "price must be a positive decimal integer" in low or "price must be positive" in low:
            return "价格无效：请填写大于 0 的价格（如 45000）。"
        if "qty must be a positive decimal integer" in low or "qty must be positive" in low:
            return "数量无效：请填写大于 0 的数量（如 0.4）。"
        if "maker mismatch" in low:
            return "签名账户与订单 maker 不一致：钱包实际用另一个账户签名了。请切换到登录账户（账户面板显示的那个）后重新签名。"
        if "order expired" in low or "expired" in low:
            return "撤单/下单签名已过期，请重新点击确认并尽快在钱包中签名。"
        if "signature invalid" in low:
            return "签名无效：请确认钱包用的是登录账户、且网络为 Sepolia。"
        return err

    @staticmethod
    def _to_1e8(value: Any) -> str:
        """人类可读小数（0.5 / 3200）→ Go 端要求的 1e8 精度整数字符串。"""
        text = str(value if value is not None else "").strip()
        if not text:
            return "0"
        try:
            scaled = Decimal(text) * Decimal(100000000)
        except (InvalidOperation, ValueError):
            return "0"
        return str(int(scaled))

    @staticmethod
    def _to_1e18(value: Any) -> str:
        """人类可读小数（45000 / 0.5）→ Go bot 配置要求的 1e18 精度整数字符串。"""
        text = str(value if value is not None else "").strip()
        if not text:
            return ""
        try:
            scaled = Decimal(text) * Decimal(1000000000000000000)
        except (InvalidOperation, ValueError):
            return ""
        return str(int(scaled))

    # bot 配置里需要转 1e18 的字段（价格/数量）
    _BOT_MONEY_FIELDS = (
        "buy_trigger_price", "buy_limit_price", "buy_order_qty",
        "sell_trigger_price", "sell_limit_price", "sell_order_qty",
        "min_order_qty", "max_order_qty", "min_order_price", "max_order_price",
    )
    _BOT_BOOL_FIELDS = ("enabled", "buy_trigger_enabled", "sell_trigger_enabled")

    def _resolve_order_id(self, order_id: str, params: Dict[str, Any], user: str) -> str:
        """若 order_id 不是真实订单号（如"BTC 0.5 3200"描述），匹配账户开放订单返回真实 order_id。

        Go 订单没有 base/symbol 字段，价格与数量为 1e8 缩放整数字符串
        （price / original_qty / remaining_qty），因此按价格+数量匹配。
        """
        if re.match(r'^(ord[-_][A-Za-z0-9]+|[0-9a-fA-F]{8,}|[0-9]{6,})$', order_id):
            return order_id
        try:
            from felix_ai.providers.mock import _NUM_IN_TEXT
            nums = [float(m) for m in _NUM_IN_TEXT.findall(order_id)]
        except Exception:
            nums = []
        price_c = [n for n in nums if n > 1000]
        qty_c = [n for n in nums if 0 < n <= 1000]
        price_scale = str(int(price_c[0] * 100000000)) if price_c else None
        qty_scale = str(int(qty_c[0] * 100000000)) if qty_c else None
        if not price_scale and not qty_scale:
            return order_id  # 无法解析，原样交给 Go 报错

        try:
            resp = self.client.get_json("/api/orders", {"user": user, "status": "OPEN"}, timeout=5.0)
        except ApiError as e:
            raise ExecutorError("查询开放订单失败：%s" % e)
        orders = resp.get("orders") if isinstance(resp, dict) else resp
        orders = orders or []

        # 解析方向（做空/卖出 → sell，做多/买入 → buy），缩小匹配范围
        side = None
        low_order = order_id.lower()
        if "做空" in order_id or "卖出" in order_id or low_order == "sell" or "sell" in low_order.split():
            side = "sell"
        elif "做多" in order_id or "买入" in order_id or low_order == "buy" or "buy" in low_order.split():
            side = "buy"

        def _matches(o: Dict[str, Any]) -> bool:
            if price_scale and str(o.get("price") or "") != price_scale:
                return False
            if qty_scale:
                rem = str(o.get("remaining_qty") or o.get("original_qty") or "")
                orig = str(o.get("original_qty") or "")
                if qty_scale not in (rem, orig):
                    return False
            if side and str(o.get("side") or "").lower() != side:
                return False
            return True

        matches = [o for o in orders if _matches(o)]
        if not matches:
            raise ExecutorError("账户 %s 没有匹配该价格/数量的开放订单可撤销，请确认价格/数量或订单号。" % user)
        if len(matches) == 1:
            return str(matches[0].get("order_id") or matches[0].get("id"))
        # 多个相同订单时，取最新提交的那笔（用户刚下的）
        matches.sort(key=lambda o: str(o.get("created_at") or ""), reverse=True)
        return str(matches[0].get("order_id") or matches[0].get("id"))

    def _update_bot_config(self, params: Dict[str, Any],
                           idem_key: Optional[str]) -> Dict[str, Any]:
        """把草稿里的 patch 合并进现有 Bot 配置后 PUT /api/bots/{id}。

        Go 端 Upsert 会整体覆盖，所以必须先 GET 现有配置再合并，
        否则未提及的字段会被清空。
        """
        bot_id = str(params.get("bot_id") or "").strip().upper()
        if bot_id not in ("W", "X", "Y", "Z"):
            raise ExecutorError("bot_id 必须是 W/X/Y/Z")
        try:
            current = self.client.get_json("/api/bots/" + bot_id) or {}
        except ApiError as e:
            raise ExecutorError(str(e)) from e
        merged: Dict[str, Any] = dict(current)
        merged["bot_id"] = bot_id

        # 先把用户本次提交的 patch 合并进 merged（bool/价格/数量/字符串），
        # 这样后续的默认补全和 order_qty 校验都基于“现有配置 + 本次 patch”的合并态。
        for key, value in params.items():
            if key == "bot_id":
                continue
            if key in self._BOT_BOOL_FIELDS:
                merged[key] = str(value).strip().lower() in ("true", "1", "yes", "on")
            elif key in self._BOT_MONEY_FIELDS:
                merged[key] = self._to_1e18(value)
            else:
                merged[key] = str(value)

        # 触发方向/类型/限价若未给，按“买入低于等于/市价/限价=触发价；卖出高于等于/市价/限价=触发价”补全默认，
        # 避免 Go Validate 因缺字段返回 400（MARKET 触发以 IOC 限价单执行，limit_price 为执行上限，必须给正数）。
        side_dir_default = {"buy_": ("BELOW_OR_EQUAL", "MARKET"), "sell_": ("ABOVE_OR_EQUAL", "MARKET")}
        for side_prefix, (dflt_dir, dflt_type) in side_dir_default.items():
            if str(merged.get(side_prefix + "trigger_enabled") or "").strip().lower() in ("true", "1", "yes", "on"):
                merged.setdefault(side_prefix + "trigger_direction", dflt_dir)
                merged.setdefault(side_prefix + "trigger_order_type", dflt_type)
                tp = merged.get(side_prefix + "trigger_price") or params.get(side_prefix + "trigger_price")
                lp = merged.get(side_prefix + "limit_price") or params.get(side_prefix + "limit_price")
                if tp:
                    merged.setdefault(side_prefix + "limit_price", tp)
                if lp:
                    merged.setdefault(side_prefix + "trigger_price", lp)

        # order_qty 由用户明确给出，AI 不编造数量；缺失直接拒绝，提示用户补数量。
        # 检查合并后的 merged（含现有配置），若已有 order_qty 则无需再给。
        for side_prefix in ("buy_", "sell_"):
            if str(merged.get(side_prefix + "trigger_enabled") or "").strip().lower() in ("true", "1", "yes", "on"):
                if not str(merged.get(side_prefix + "order_qty") or "").strip():
                    raise ExecutorError(side_prefix.capitalize() + "触发已开启，请补充下单数量（如“买入数量 0.1”）。")
        try:
            res = self.client.put_json("/api/bots/" + bot_id, merged)
        except ApiError as e:
            raise ExecutorError(str(e)) from e
        return {"executed": True, "mode": self.mode, "action": "update_bot_config",
                "params": params, "result": res}

    @staticmethod
    def _bot_id(params: Dict[str, Any]) -> str:
        bot_id = str(params.get("bot_id") or "").strip().upper()
        if bot_id not in ("W", "X", "Y", "Z"):
            raise ExecutorError("bot_id 必须是 W/X/Y/Z")
        return bot_id

    def _start_bot(self, params: Dict[str, Any],
                   idem_key: Optional[str]) -> Dict[str, Any]:
        """POST /api/bots/{id}/start：真正拉起 Bot 子进程。

        服务端会同时把配置开关置为 enabled=true，避免进程起来后立即因
        enabled=false 退出；Bot 进程再按 /api/bots/{id} 的触发条件盯价下单。
        """
        bot_id = self._bot_id(params)
        try:
            res = self.client.post_json("/api/bots/" + bot_id + "/start", {}, timeout=15.0)
        except ApiError as e:
            raise ExecutorError("启动 Bot %s 失败：%s" % (bot_id, e)) from e
        return {"executed": True, "mode": self.mode, "action": "start_bot",
                "params": params, "result": res}

    def _stop_bot(self, params: Dict[str, Any],
                  idem_key: Optional[str]) -> Dict[str, Any]:
        """POST /api/bots/{id}/stop：结束 Bot 子进程（并关闭配置开关）。"""
        bot_id = self._bot_id(params)
        try:
            res = self.client.post_json("/api/bots/" + bot_id + "/stop", {}, timeout=15.0)
        except ApiError as e:
            raise ExecutorError("停止 Bot %s 失败：%s" % (bot_id, e)) from e
        return {"executed": True, "mode": self.mode, "action": "stop_bot",
                "params": params, "result": res}

    def _place_order(self, params: Dict[str, Any], idem_key: Optional[str],
                     signed_order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        # 价格/数量按 Go 端 Validate 要求转 1e8 精度整数；signature/nonce/expiry
        # 由前端钱包签名后填入（signed_order），Python 侧不碰私钥。
        # signed_order 若已给 1e8 整数则原样透传，避免二次换算。
        signed = dict(signed_order or {})
        price = signed.get("price") if str(signed.get("price") or "").strip() else self._to_1e8(params.get("price"))
        qty = signed.get("qty") if str(signed.get("qty") or "").strip() else self._to_1e8(params.get("qty"))
        nonce = str(signed.get("nonce") or params.get("nonce") or uuid.uuid4().hex)
        expiry = int(signed.get("expiry") or params.get("expiry") or (time.time() + 3600))
        order = {
            "client_order_id": str(signed.get("client_order_id") or idem_key or uuid.uuid4().hex),
            "symbol": str(signed.get("symbol") or "BTC-PERP"),
            "maker": str(signed.get("maker") or params.get("user", "")),
            "taker": str(signed.get("taker") or ""),
            "base_token": str(signed.get("base_token") or ""),
            "quote_token": str(signed.get("quote_token") or ""),
            "is_long": bool(signed.get("is_long")) if signed.get("is_long") is not None
            else str(params.get("side", "")).lower() == "buy",
            "price": str(price),
            "qty": str(qty),
            "nonce": nonce,
            "expiry": expiry,
            "fee_rate": str(signed.get("fee_rate") or params.get("fee_rate") or "0"),
            "tif": str(signed.get("tif") or params.get("tif") or "GTC"),
            "signature": str(signed.get("signature") or ""),
        }
        headers: Dict[str, str] = {}
        if order["client_order_id"]:
            headers["Idempotency-Key"] = order["client_order_id"]
        try:
            res = self.client.post_json("/api/orders", order, extra_headers=headers)
        except ApiError as e:
            raise ExecutorError(self._friendly_api_error(str(e))) from e
        return {"executed": True, "mode": self.mode, "action": "place_order",
                "params": params, "order": order, "result": res}

    def _cancel_order(self, params: Dict[str, Any], idem_key: Optional[str],
                      signed_order: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """DELETE /api/orders，撤单签名由前端钱包提供（signed_order）。

        需要 order_id / maker / sig / nonce / expiry，由前端 eth_signTypedData_v4
        CancelOrder 载荷产出，Python 侧不碰私钥。
        """
        signed = dict(signed_order or {})
        order_id = str(signed.get("order_id") or params.get("order_id") or "").strip()
        maker = str(signed.get("maker") or params.get("user") or "")
        sig = str(signed.get("signature") or "")
        nonce = str(signed.get("nonce") or params.get("nonce") or uuid.uuid4().hex)
        expiry = str(signed.get("expiry") or params.get("expiry") or "")
        if not expiry:
            expiry = str(int(time.time() + 3600))
        if not order_id:
            raise ExecutorError("撤单缺少 order_id")
        if not maker:
            raise ExecutorError("撤单缺少 maker 账户")
        if not sig:
            raise ExecutorError("撤单缺少签名，请先在钱包中确认")
        # 若用户给的不是完整 order_id，而是资产/价格/数量描述（如"撤单 BTC 0.5 3200"），
        # 则去账户开放订单里按“资产+价格+数量”匹配，拿到真实 order_id 再撤单。
        order_id = self._resolve_order_id(order_id, params, maker)
        try:
            res = self.client.cancel_order(
                order_id=order_id, maker=maker, sig=sig,
                nonce=nonce, expiry=expiry, token=self.client.token,
                timeout=self.client.timeout, idem_key=idem_key,
            )
        except ApiError as e:
            raise ExecutorError(self._friendly_api_error(str(e))) from e
        return {"executed": True, "mode": self.mode, "action": "cancel_order",
                "params": params, "result": res}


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

    def confirm(self, draft_id: int,
                signed_order: Optional[Dict[str, Any]] = None,
                address: Optional[str] = None) -> Dict[str, Any]:
        draft = self._require(draft_id)
        if draft["status"] != state.PENDING:
            raise ConfirmRejected("draft %s is %s, expected pending_confirm" % (draft_id, draft["status"]))
        user = draft.get("user_addr") or ""
        # 前端钱包在 confirm 时补充的签名订单（EIP-712），仅用于本次提交。
        # 只有下单类动作（place_order）强制要求签名并做"签名订单 == 用户看到的草稿"
        # 的一致性校验；Bot 配置等写动作只需用户确认闸门，不要求签名。
        signed_order = signed_order or {}
        if draft.get("action") == "place_order" and signed_order:
            try:
                from .executor import OrderMismatch, verify_signed_order
                verify_signed_order(draft, signed_order, address)
            except OrderMismatch as exc:
                raise ConfirmRejected(str(exc)) from exc
        # 撤单：签名账号必须与登录账号一致，避免 MetaMask 多账户时误签他人账户的订单
        if draft.get("action") == "cancel_order" and signed_order:
            signer = str(signed_order.get("maker") or "")
            if address and signer.lower() != address.lower():
                raise ConfirmRejected("签名账号与登录账号不一致，请用登录账号（%s）在钱包中签名后再确认。" % address)
        self._transition(draft_id, state.PENDING, state.CONFIRMED, None)
        self.store.audit(draft_id, user, "confirmed", {})

        self._transition(draft_id, state.CONFIRMED, state.SUBMITTED, None)
        try:
            result = self.executor.execute(draft["action"], draft["params"],
                                           idem_key=draft.get("idem_key"),
                                           signed_order=signed_order)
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

    def get(self, draft_id: int) -> Dict[str, Any]:
        """读取草稿（不存在时抛 DraftNotFound）；供调用方做归属校验。"""
        return self._require(draft_id)

    def _require(self, draft_id: int) -> Dict[str, Any]:
        draft = self.store.get(draft_id)
        if draft is None:
            raise DraftNotFound("draft %s not found" % draft_id)
        return draft

    def _transition(self, draft_id: int, expected: str, new: str, result: Optional[Dict[str, Any]]) -> None:
        state.require_transition(expected, new)
        if not self.store.update_status(draft_id, expected, new, result):
            raise DraftError("state conflict: draft %s is not %s" % (draft_id, expected))
