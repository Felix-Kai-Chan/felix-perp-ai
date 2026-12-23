"""HTTP + WebSocket 服务入口（纯标准库）。

端点：
- GET  /healthz        健康检查
- GET  /api/ai/tools   工具与意图 JSON 契约（白名单）
- GET  /api/ai/intent  调试用：?text=... -> 当前 provider 的意图
- WS   /ws/chat        对话通道（含主动播报推送）

WS 消息协议：
- 纯文本 或 {"type":"chat","text":"..."}          -> 自然语言（只读直接返回；写操作生成草稿）
- {"type":"confirm","draft_id":123}               -> 用户确认，状态机推进并执行（dry-run 执行器）
- {"type":"cancel","draft_id":123}                -> 用户取消草稿
- 服务端主动推送 {"type":"alert","alert":{...}}   -> 规则引擎触发的播报
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import time
import uuid
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Type
from urllib.parse import parse_qs, urlsplit

from . import __version__, authbind, contracts, drafts, narrate, wsproto
from .alerts import AlertEngine, AlertHub, AlertPoller, parse_rules
from .linkage import LinkageEngine
from .config import Config, load
from .memory import ConversationMemory
from .providers.base import LLMProvider
from .providers.mock import MockProvider
from .tools import registry
from .tools.api_client import ApiClient, ApiError
from .tools.readonly import ToolError

LOG = logging.getLogger("felix_ai")

_RID = itertools.count(1)

# 短期记忆：按会话（钱包地址 / 连接 id）保留最近若干轮，支撑"再买一半"这类指代。
MEMORY = ConversationMemory()

# 浏览器没法给 WebSocket 加请求头，token 只能走 query；访问日志必须打码。
_TOKEN_RE = re.compile(r"(token=)([^&\s\"]+)", re.IGNORECASE)
# 前端随消息带来的钱包地址，仅在 demo（无鉴权）模式下用于只读查询补全。
_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _addr_ok(addr: Optional[str]) -> bool:
    return bool(addr) and bool(_ADDR_RE.match(str(addr)))


def _parse_intent(provider: Any, text: str, history: Optional[list] = None) -> Any:
    """兼容只接受 text 的简单 provider（测试/自定义实现）。"""
    try:
        return provider.parse_intent(text, history=history)
    except TypeError:
        return provider.parse_intent(text)


def _redact(text: str) -> str:
    return _TOKEN_RE.sub(r"\1***", text)

# 运行期 LLM 健康状态：供 /healthz 暴露"是否真的在调模型"，而不是靠日志翻。
LLM_STATE: Dict[str, Any] = {
    "provider": "mock",
    "degraded": False,
    "error_count": 0,
    "last_error": "",
}


def _note_llm_error(exc: Exception) -> None:
    LLM_STATE["degraded"] = True
    LLM_STATE["error_count"] = int(LLM_STATE.get("error_count") or 0) + 1
    LLM_STATE["last_error"] = str(exc)[:300]
    LOG.warning("llm fallback to mock: %s", exc)


def _build_llm(cfg: Config) -> Optional[LLMProvider]:
    """按配置构造真实 LLM；缺 key/初始化失败返回 None（由调用方降级 mock）。"""
    kind = (cfg.llm_provider or "mock").lower()
    if kind == "mock":
        return None
    from .providers.llm import (
        DEFAULT_MODELS,
        GeminiProvider,
        OpenAICompatProvider,
        OpenRouterProvider,
        ProviderError,
    )

    try:
        if kind == "openai":
            model = cfg.llm_model or DEFAULT_MODELS["openai"]
            return OpenAICompatProvider(
                cfg.openai_api_key, model=model,
                timeout=cfg.llm_timeout, base_url=cfg.openai_base_url,
            )
        if kind == "gemini":
            model = cfg.llm_model or DEFAULT_MODELS["gemini"]
            return GeminiProvider(cfg.gemini_api_key, model=model, timeout=cfg.llm_timeout)
        if kind == "openrouter":
            model = cfg.llm_model or DEFAULT_MODELS["openrouter"]
            return OpenRouterProvider(cfg.openrouter_api_key, model=model, timeout=cfg.llm_timeout)
    except ProviderError as e:
        LOG.warning("llm provider %s unavailable: %s", kind, e)
        LLM_STATE["last_error"] = str(e)[:300]
        LLM_STATE["degraded"] = True
        return None
    LOG.warning("unknown AI_LLM_PROVIDER=%s, falling back to mock", kind)
    LLM_STATE["last_error"] = "unknown AI_LLM_PROVIDER=%s" % kind
    LLM_STATE["degraded"] = True
    return None


def build_provider(cfg: Config) -> LLMProvider:
    """真实 provider 优先；任何失败都降级到 mock，保证对话可用。"""
    primary = _build_llm(cfg)
    if primary is None:
        LLM_STATE["provider"] = "mock"
        return MockProvider()
    from .providers.llm import FallbackProvider

    provider = FallbackProvider(  # type: ignore[return-value]
        primary,
        MockProvider(),
        on_error=_note_llm_error,
    )
    LLM_STATE["provider"] = provider.name
    return provider


def build_service(cfg: Config, client: Any | None = None) -> drafts.DraftService:
    if cfg.db_configured():
        store = drafts.PgDraftStore(cfg.psql_bin, cfg.dsn)  # type: ignore[assignment]
    else:
        store = drafts.MemoryDraftStore()
    if cfg.ai_write_mode == "live":
        if client is None:
            client = ApiClient(cfg.api_base, token=cfg.api_token)
        executor = drafts.GoApiExecutor(client)  # type: ignore[arg-type]
    else:
        executor = drafts.DryRunExecutor()
    return drafts.DraftService(store, executor)


def _to_dec(raw: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _liquidation_distance(liq: Dict[str, Any]) -> Optional[str]:
    """把持仓表转成"最近的强平距离百分比"（越小越危险）。"""
    mark = _to_dec(liq.get("mark_price"))
    if mark is None or mark <= 0:
        return None
    best: Optional[Decimal] = None
    for row in liq.get("positions") or []:
        price = _to_dec(row.get("liquidation_price"))
        if price is None:
            continue
        distance = abs(price - mark) / mark * Decimal(100)
        if best is None or distance < best:
            best = distance
    if best is None:
        return None
    return format(best.quantize(Decimal("0.01")), "f")


def _market_snapshot(api_client: ApiClient, rules, user: str) -> Callable[[], Dict[str, Any]]:
    def fetch() -> Dict[str, Any]:
        marks: Dict[str, Any] = {}
        symbols = sorted({r.symbol for r in rules if r.symbol})
        for sym in symbols:
            try:
                res = registry.dispatch("get_price", {"symbol": sym}, api_client)
            except Exception:  # noqa: BLE001 - 单个符号失败不影响其它规则
                continue
            if isinstance(res, dict) and res.get("price") is not None:
                marks[sym] = res["price"]
        snap: Dict[str, Any] = {"marks": marks}
        if user:
            try:
                liq = registry.dispatch("get_liquidation_price", {"user": user}, api_client)
            except Exception:  # noqa: BLE001
                liq = None
            dist = _liquidation_distance(liq) if isinstance(liq, dict) else None
            if dist is not None:
                snap["liquidation"] = {"distance_pct": dist, "symbol": ""}
        return snap

    return fetch


def _friendly_error(exc: Exception) -> str:
    detail = str(exc)
    low = detail.lower()
    if "timed out" in low or "timeout" in low:
        return "行情服务这次响应超时了，请再说一次或稍后重试。"
    if "cannot reach api" in low or "connection" in low:
        return "暂时连不上行情后端，请确认 felix-perp-api 正在运行。"
    if "http 5" in low:
        return "行情服务内部异常，请稍后重试。"
    return "这次没取到数据：%s" % detail[:160]


def _ack_text(text: str) -> str:
    """模型开口前的第一句。固定话术，0 延迟，不依赖任何外部调用。"""
    body = (text or "").strip()
    if any(k in body for k in ("下单", "买入", "卖出", "撤单", "做多", "做空")):
        return "收到，我先把这笔操作整理成草稿…"
    if any(k in body for k in ("持仓", "仓位", "强平", "余额", "账户")):
        return "收到，我去查一下你的账户数据…"
    if any(k in body for k in ("价", "行情", "多少钱", "涨", "跌", "盘口", "k线", "K线")):
        return "收到，我看一下最新行情…"
    return "收到，我想一下…"


def _override_note(overridden: bool, session: Any) -> str:
    """模型给的地址与登录地址不一致时的显式提示（不静默替换）。"""
    if not overridden or session is None:
        return ""
    return "（你话里的地址与当前登录账户不一致，已按登录账户 %s… 处理）" % session.address[:8]


def _describe(action: str, params: dict) -> str:
    if action == "place_order":
        return "将提交 %s %s %s @ %s（账户 %s），确认后执行" % (
            params.get("side"), params.get("qty"), params.get("base"),
            params.get("price"), params.get("user"))
    if action == "cancel_order":
        return "将撤销订单 %s（账户 %s），确认后执行" % (
            params.get("order_id"), params.get("user"))
    if action == "update_bot_config":
        parts = ["Bot %s" % params.get("bot_id")]
        if "enabled" in params:
            parts.append("开关=%s" % ("开" if str(params.get("enabled")).lower() == "true" else "关"))
        for k, zh in (("buy_trigger_price", "买入触发价"), ("sell_trigger_price", "卖出触发价")):
            if params.get(k):
                parts.append("%s=%s" % (zh, params[k]))
        return "将更新 %s，确认后生效" % "，".join(parts)
    if action == "start_bot":
        return "将启动 Bot %s 进程（按 /api/bots 配置盯价并触发交易），确认后执行" % params.get("bot_id")
    if action == "stop_bot":
        return "将停止 Bot %s 进程，确认后执行" % params.get("bot_id")
    return action


# ---------- 下单前预检 ----------

# 与 felix-perp-orderbook/pkg/margin 完全一致的口径（引擎用它算 /api/margin 的 liquidation_price）。
# 该包是逐仓模型：equity = initialMargin + pnl，强平价只取决于开仓均价，与账户余额无关。
AI_PRECOMMIT_LEVERAGE = 10
AI_PRECOMMIT_MMR = Decimal("0.005")  # 0.5%，万倍基准 50/10000

# 与 felix-perp-orderbook/pkg/types/order.go 的 MinPrice1e8 / MaxPrice1e8 一致（1e8 标度 → 人读 USDT）。
# Go API 会拒绝区间外的订单，这里在下单草稿里先给出可见预警。
AI_MIN_PRICE_USDT = Decimal("100")
AI_MAX_PRICE_USDT = Decimal("150000")


def _dec_str(value: Any) -> str:
    """Decimal → 不带科学计数法、去掉多余尾零的普通十进制字符串。"""
    try:
        text = format(Decimal(str(value)).normalize(), "f")
    except (InvalidOperation, ValueError, TypeError):
        return str(value)
    return "0" if text in ("-0", "") else text


def _engine_liq_price(avg_price: Decimal, side: str) -> Optional[Decimal]:
    """与 orderbook/pkg/margin.LiquidationPrice 同构的反解公式：
    LONG : avg * (L-1) / (L * (1-MMR))
    SHORT: avg * (L+1) / (L * (1+MMR))
    """
    if avg_price is None or avg_price <= 0 or side not in ("long", "short"):
        return None
    lev = Decimal(AI_PRECOMMIT_LEVERAGE)
    if side == "long":
        liq = avg_price * (lev - 1) / (lev * (1 - AI_PRECOMMIT_MMR))
    else:
        liq = avg_price * (lev + 1) / (lev * (1 + AI_PRECOMMIT_MMR))
    return liq.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _scale18(value: Any) -> Decimal:
    """账本口径（1e18 整数字符串）→ 人读小数。"""
    try:
        return Decimal(str(value)) / Decimal(10**18)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _existing_position(client: ApiClient, user: str) -> dict:
    """读该地址当前持仓（当前只上线单一市场，取第一条有效持仓）。"""
    empty = {"qty": Decimal(0), "avg": Decimal(0), "side": "", "liq": None}
    try:
        data = client.get_json("/api/margin", timeout=2.0)
    except Exception:  # noqa: BLE001 - 持仓读不到就按无持仓处理
        return empty
    want = (user or "").lower()
    for it in data.get("positions") or []:
        if want and str(it.get("user_addr", "")).lower() != want:
            continue
        try:
            qty = Decimal(str(it.get("qty") or "0"))
            avg = Decimal(str(it.get("avg_price") or "0"))
        except (InvalidOperation, ValueError):
            continue
        if qty <= 0:
            continue
        liq = None
        try:
            if it.get("liquidation_price") is not None:
                liq = Decimal(str(it["liquidation_price"]))
        except (InvalidOperation, ValueError):
            liq = None
        return {"qty": qty, "avg": avg, "side": str(it.get("side") or "").lower(), "liq": liq}
    return empty


def _precheck_order(client: ApiClient, params: dict) -> Optional[dict]:
    """下单前预检（与引擎逐仓口径一致）：

    - 名义价值 / 需要保证金：与 Go `margin.RequiredMargin` 同式（notional / leverage）
    - 下单后强平价：先把新单叠加到现有同向持仓上得到合并均价，再套引擎的
      `margin.LiquidationPrice` 反解公式（LONG 与 SHORT 分母不同，不可混用）
    - 反向单按"先平后开"处理：数量不超过现有持仓时视为减仓，不新增保证金
    """
    try:
        side = str(params.get("side", "")).lower()
        price = Decimal(str(params.get("price") or "0"))
        qty = Decimal(str(params.get("qty") or "0"))
        if side not in ("buy", "sell") or price <= 0 or qty <= 0:
            return None
        # 标记价：只作参考展示，失败不影响预检
        mark_price = None
        try:
            mark = client.get_json("/api/price", timeout=2.0)
            if mark.get("mark_price") is not None:
                mark_price = Decimal(str(mark["mark_price"]))
        except Exception:  # noqa: BLE001
            pass
        # 账户可用（1e18 口径）
        user = str(params.get("user") or "")
        available = None
        try:
            acct = client.get_json("/api/account", {"user": user}, timeout=2.0)
            available = _scale18(acct.get("available"))
        except Exception:  # noqa: BLE001 - 余额查不出来不影响其他项
            pass

        notional = price * qty
        required = notional / Decimal(AI_PRECOMMIT_LEVERAGE)
        want_long = side == "buy"

        existing = _existing_position(client, user)
        ex_qty, ex_avg, ex_side, ex_liq = existing["qty"], existing["avg"], existing["side"], existing["liq"]
        if ex_qty <= 0:
            post_qty, post_avg, post_side = qty, price, "long" if want_long else "short"
        elif (ex_side == "long") == want_long:
            post_qty = ex_qty + qty
            post_avg = (ex_qty * ex_avg + qty * price) / post_qty
            post_side = "long" if want_long else "short"
        elif qty >= ex_qty:
            # 先平后反向开仓：剩余仓位按本次成交价起算
            post_qty = qty - ex_qty
            post_avg = price
            post_side = "long" if want_long else "short"
        else:
            # 纯减仓：剩余仓位均价与原方向不变，不新增保证金
            post_qty = ex_qty - qty
            post_avg = ex_avg
            post_side = ex_side or ("long" if want_long else "short")
            required = Decimal(0)

        est_liq = _engine_liq_price(post_avg, post_side)
        can_open = None if available is None else available >= required
        return {
            "mark_price": _dec_str(mark_price) if mark_price is not None else None,
            "notional_usdt": _dec_str(notional),
            "required_margin_usdt": _dec_str(required),
            "available_usdt": _dec_str(available) if available is not None else None,
            "can_open": can_open,
            "price_in_range": AI_MIN_PRICE_USDT <= price <= AI_MAX_PRICE_USDT,
            "price_min_usdt": _dec_str(AI_MIN_PRICE_USDT),
            "price_max_usdt": _dec_str(AI_MAX_PRICE_USDT),
            "est_liq_price": _dec_str(est_liq) if est_liq is not None else None,
            "current_liq_price": _dec_str(ex_liq) if ex_liq is not None else None,
            "post_avg_price": _dec_str(post_avg),
            "post_qty": _dec_str(post_qty),
            "leverage": AI_PRECOMMIT_LEVERAGE,
            "mmr_pct": float(AI_PRECOMMIT_MMR * 100),
        }
    except Exception:  # noqa: BLE001 - 预检失败不应阻断下单草稿
        return None


def make_handler(cfg: Config, provider: LLMProvider,
                 service: Optional[drafts.DraftService] = None,
                 hub: Optional[AlertHub] = None) -> Type[BaseHTTPRequestHandler]:
    api_client = ApiClient(cfg.api_base, token=cfg.api_token)
    authenticator = authbind.Authenticator(api_client, cfg.auth_mode)
    svc = service or build_service(cfg, client=api_client)
    narrator = narrate.Narrator(provider)

    class Handler(BaseHTTPRequestHandler):
        server_version = "FelixPerpAI/" + __version__

        # ---------- helpers ----------
        def _cors_headers(self) -> None:
            # 前端 (:5174) 与 AI (:8095) 不同源；直接放开跨域，避免依赖 Vite 代理。
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            LOG.info("%s - %s", self.address_string(), _redact(fmt % args))

        # ---------- routes ----------
        def do_OPTIONS(self) -> None:  # noqa: N802 - CORS preflight for cross-origin frontend
            self.send_response(200)
            self._cors_headers()
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802 - stdlib 约定
            parts = urlsplit(self.path)
            path = parts.path

            if path == "/ws/chat":
                self._serve_ws()
                return

            if path == "/healthz":
                self._json(200, {
                    "status": "ok",
                    "service": "felix-perp-ai",
                    "version": __version__,
                    "provider": provider.name,
                    "llm_degraded": bool(LLM_STATE.get("degraded")),
                    "llm_error_count": int(LLM_STATE.get("error_count") or 0),
                    "llm_last_error": str(LLM_STATE.get("last_error") or ""),
                    "llm_streaming": bool(cfg.llm_streaming),
                    "auth_mode": cfg.auth_mode,
                    "auth_required": authenticator.required(),
                    "ai_write_mode": cfg.ai_write_mode,
                    "db": "configured" if cfg.db_configured() else "unset",
                    "store": type(svc.store).__name__,
                    "alerts": "on" if hub is not None else "off",
                })
                return

            if path == "/api/ai/tools":
                self._json(200, contracts.list_tools())
                return

            if path == "/api/ai/intent":
                q = parse_qs(parts.query)
                text = (q.get("text") or [""])[0]
                self._json(200, {"text": text, "intent": _parse_intent(provider, text)})
                return

            self._json(404, {"error": "not found", "path": path})

        def _serve_ws(self) -> None:
            sock = self.connection
            if not wsproto.server_handshake(sock, self.headers):
                self._json(400, {"error": "expected websocket upgrade"})
                return
            sender = wsproto.SendLock()
            if hub is not None:
                hub.register(sock, sender)
            LOG.info("ws connected from %s (auth=%s, alerts_clients=%d)",
                     self.address_string(), cfg.auth_mode,
                     hub.size() if hub is not None else 0)

            def send(obj: dict) -> None:
                sender.text(sock, json.dumps(obj, ensure_ascii=False))

            # 连接级会话：地址只能来自 token，绝不从对话文本里取。
            session = {"value": None, "conn_id": str(uuid.uuid4())}

            query = parse_qs(urlsplit(self.path).query)
            initial = (query.get("token") or [""])[0].strip()
            if initial:
                if not self._attach_session(initial, session, send):
                    sender.close()
                    try:
                        sock.close()
                    except OSError:
                        pass
                    self.close_connection = True
                    return
            elif authenticator.required():
                send({"type": "error", "error": "需要登录后才能使用交易助理",
                      "code": "auth_required", "ts": int(time.time())})
                sender.close()
                try:
                    sock.close()
                except OSError:
                    pass
                self.close_connection = True
                return

            # 会话记忆键：已鉴权用钱包地址（跨重连保留），未鉴权用本连接 id。
            hist_key = str(session["value"].address).lower() if (session.get("value") and getattr(session["value"], "address", None)) else str(session["conn_id"])

            try:
                while True:
                    opcode, payload = wsproto.read_frame(sock)
                    if opcode is None:
                        break
                    if opcode == wsproto.OP_CLOSE:
                        sender.call(lambda: wsproto.send_close(sock))
                        break
                    if opcode == wsproto.OP_PING:
                        sender.call(lambda p=payload: wsproto.send_pong(sock, p))
                        continue
                    if opcode not in (wsproto.OP_TEXT, wsproto.OP_BINARY):
                        continue
                    text = payload.decode("utf-8", "replace")
                    try:
                        self._handle_client(text, send, session, hist_key)
                    except (ConnectionError, OSError):
                        raise
                    except Exception:  # noqa: BLE001 - 单条消息失败不能拖垮连接
                        LOG.exception("ws handler crashed")
                        send({"type": "error", "error": "服务内部异常，请重试", "ts": int(time.time())})
            except (ConnectionError, OSError):
                pass
            finally:
                sender.close()
                if hub is not None:
                    hub.unregister(sock)
                try:
                    sock.close()
                except OSError:
                    pass
                self.close_connection = True

        def _attach_session(self, token: str, session: dict,
                            send: Callable[[dict], None]) -> bool:
            """校验 token 并绑定到连接；返回是否可以继续。"""
            try:
                bound = authenticator.verify(token)
            except authbind.AuthError as e:
                if authenticator.required():
                    send({"type": "error", "error": str(e), "code": "auth_failed",
                          "ts": int(time.time())})
                    return False
                # 非强鉴权环境：退回匿名，但绝不把 token 里的地址当成已登录。
                LOG.info("token ignored in %s mode: %s", cfg.auth_mode, e)
                send({"type": "notice", "text": "登录态无法校验，本次以匿名模式使用。",
                      "ts": int(time.time())})
                return True
            session["value"] = bound
            send({"type": "authed", "address": bound.address,
                  "verified": bound.verified, "ts": int(time.time())})
            return True

        # ---------- message handling ----------
        def _handle_client(self, raw: str, send: Optional[Callable[[dict], None]] = None,
                           session: Optional[dict] = None,
                           hist_key: Optional[str] = None) -> None:
            if send is None:
                send = lambda obj: None  # noqa: E731 - 只用于无连接场景
            if session is None:
                session = {"value": None}
            text = (raw or "").strip()
            payload = None
            if text.startswith("{"):
                try:
                    payload = json.loads(text)
                except ValueError:
                    payload = None
            if isinstance(payload, dict):
                typ = payload.get("type")
                if typ == "auth":
                    self._attach_session(str(payload.get("token") or ""), session, send)
                    return
                if typ == "confirm":
                    return send(self._control_confirm(payload, session))
                if typ == "cancel":
                    return send(self._control_cancel(payload, session))
                if typ == "chat":
                    if authenticator.required() and session.get("value") is None:
                        return send({"type": "error", "error": "需要登录后才能使用交易助理",
                                     "code": "auth_required", "ts": int(time.time())})
                    msg = str(payload.get("text") or "")
                    # demo 模式（无需鉴权）下，前端随消息带来的已连钱包地址用于只读补全
                    client_user = payload.get("user")
                    client_user = str(client_user) if _addr_ok(client_user) else None
                    # 流式需要客户端显式声明：老客户端继续走一次性回包。
                    if payload.get("stream") is True and cfg.llm_streaming:
                        return self._handle_chat_stream(msg, send, session.get("value"), client_user, hist_key)
                    return send(self._handle_message(msg, session.get("value"), client_user, hist_key))
            return send(self._handle_message(text, session.get("value"), None, hist_key))

        def _handle_chat_stream(self, text: str, send: Callable[[dict], None],
                                session: Any = None,
                                client_user: Optional[str] = None,
                                hist_key: Optional[str] = None) -> None:
            """ack -> 抽取 -> 取数 -> 逐句 narrate -> done。

            ack 不经过 LLM：用户必须在模型开口之前就看到反馈。
            """
            ts = int(time.time())
            rid = "r%d-%d" % (ts, next(_RID))
            send({"type": "ack", "id": rid, "action": "thinking",
                  "text": _ack_text(text), "ts": ts})

            def delta(sentence: str) -> None:
                send({"type": "delta", "id": rid, "text": sentence, "ts": int(time.time())})

            MEMORY.append(hist_key, "user", text)
            intent = _parse_intent(provider, text, MEMORY.history(hist_key))
            if intent is None:
                reply = provider.reply(text)
                said = narrator.stream(reply, text, reply, delta, allow_extra=text)
                MEMORY.append(hist_key, "assistant", said, "chat")
                send({"type": "done", "id": rid, "action": "chat", "say": said, "ts": int(time.time())})
                return

            try:
                intent2, overridden = self._prefill(intent, session, client_user)
                valid = contracts.validate_intent(intent2)
            except contracts.ContractError as e:
                # 未登录且缺必填参数（如 user）：返回友好提示，而非原始校验错误
                if session is None and "missing required param" in str(e):
                    action_name = intent.get("action", "chat") if isinstance(intent, dict) else "chat"
                    said = "请先连接钱包登录，我才能帮你查账户/持仓/强平等信息。"
                    MEMORY.append(hist_key, "assistant", said, action_name)
                    send({"type": "message", "id": rid, "action": action_name,
                          "text": said, "ts": int(time.time())})
                    return
                send({"type": "error", "id": rid, "error": "invalid intent: %s" % e, "ts": int(time.time())})
                return

            action = valid["action"]
            params = valid.get("params", {})
            params, overridden2, denied = self._bind(action, params, session)
            if denied:
                MEMORY.append(hist_key, "assistant", denied, {"action": action})
                send({"type": "message", "id": rid, "action": action,
                      "text": denied, "ts": int(time.time())})
                return
            note = _override_note(overridden or overridden2, session)

            if action in contracts.READ_TOOLS:
                try:
                    result = registry.dispatch(action, params, self._client_for(session))
                except ToolError as e:
                    said = _friendly_error(e)
                    MEMORY.append(hist_key, "assistant", said, {"action": action})
                    send({"type": "message", "id": rid, "action": action,
                          "text": said, "error": str(e), "ts": int(time.time())})
                    return
                facts = registry.summarize(action, result)
                said = narrator.stream(facts, text, facts + note, delta)
                MEMORY.append(hist_key, "assistant", said, {"action": action, "params": params})
                send({"type": "done", "id": rid, "action": action, "params": params,
                      "result": result, "say": said, "ts": int(time.time())})
                return

            try:
                params = self._resolve_cancel_params(action, params, session)
            except drafts.DraftError as e:
                send({"type": "error", "id": rid, "action": action, "error": str(e), "ts": int(time.time())})
                return
            user = str(params.get("user") or "")
            if not user and session is not None:
                user = str(getattr(session, "address", "") or "")
            try:
                draft = svc.propose(user=user, action=action, params=params,
                                    say=_describe(action, params))
            except drafts.DraftError as e:
                send({"type": "error", "id": rid, "action": action, "error": str(e), "ts": int(time.time())})
                return
            MEMORY.append(hist_key, "assistant", str(draft.get("say") or _describe(action, params)), {"action": action, "params": params})
            precheck = _precheck_order(self._client_for(session), params) if action == "place_order" else None
            send({"type": "draft", "id": rid, "action": action, "draft": draft,
                  "precheck": precheck, "ts": int(time.time())})

        def _control_confirm(self, payload: dict, session: Optional[dict] = None) -> dict:
            ts = int(time.time())
            try:
                draft_id = int(payload.get("draft_id"))
            except (TypeError, ValueError):
                return {"type": "error", "error": "draft_id required", "ts": ts}
            bound = (session or {}).get("value")
            draft = None
            if bound is not None:
                try:
                    draft = svc.get(draft_id)
                except drafts.DraftError as e:
                    return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
                if not bound.owns(draft.get("user_addr")):
                    return {"type": "error", "draft_id": draft_id,
                            "error": "该草稿不属于当前登录账户", "ts": ts}
            # 钱包在 confirm 时补充的签名订单（EIP-712），仅用于本次提交，不落库。
            signed_order = {k: payload[k] for k in (
                "signature", "nonce", "expiry", "client_order_id",
                "maker", "taker", "symbol", "base_token", "quote_token",
                "is_long", "price", "qty", "fee_rate", "tif", "order_id",
            ) if k in payload and payload[k] not in (None, "")}
            # live 模式下单/撤单前要求钱包签名；dry_run 演示模式不执行真实操作，无需签名。
            if (cfg.ai_write_mode == "live" and draft
                    and draft.get("action") in ("place_order", "cancel_order")
                    and not signed_order):
                return {"type": "error", "draft_id": draft_id,
                        "error": "请先在钱包中签名这笔操作", "ts": ts}
            bound_addr = str(bound.address).lower() if (bound and getattr(bound, "address", None)) else None
            try:
                out = svc.confirm(draft_id, signed_order=signed_order, address=bound_addr)
            except drafts.DraftError as e:
                return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
            return {"type": "executed", "draft": out["draft"], "result": out["result"], "ts": ts}

        def _control_cancel(self, payload: dict, session: Optional[dict] = None) -> dict:
            ts = int(time.time())
            try:
                draft_id = int(payload.get("draft_id"))
            except (TypeError, ValueError):
                return {"type": "error", "error": "draft_id required", "ts": ts}
            bound = (session or {}).get("value")
            if bound is not None:
                try:
                    draft_row = svc.get(draft_id)
                except drafts.DraftError as e:
                    return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
                if not bound.owns(draft_row.get("user_addr")):
                    return {"type": "error", "draft_id": draft_id,
                            "error": "该草稿不属于当前登录账户", "ts": ts}
            try:
                draft = svc.cancel(draft_id)
            except drafts.DraftError as e:
                return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
            return {"type": "cancelled", "draft": draft, "ts": ts}

        def _client_for(self, session: Any) -> ApiClient:
            """带登录 token 的客户端。

            Go 开启读鉴权后，连只读动作也必须带 Bearer —— 用共享的匿名客户端会 401。
            """
            if session is None or not getattr(session, "token", ""):
                return api_client
            return ApiClient(api_client.base_url, timeout=api_client.timeout,
                             token=session.token)

        def _resolve_cancel_params(self, action: str, params: dict, session: Any) -> dict:
            """撤单：把描述（如"44000 BTC的做空"）在**生成草稿时**就解析成真实 order_id。

            这样草稿展示、前端签名、后端验证三处用的是同一个订单号，
            避免前端对描述做 keccak、后端对真实 ID 做 keccak 导致签名恢复出错误地址。
            """
            if action != "cancel_order":
                return params
            oid = str(params.get("order_id") or "").strip()
            if not oid:
                return params
            user = str(params.get("user") or "") or str(getattr(session, "address", "") or "")
            try:
                resolved = drafts.GoApiExecutor(self._client_for(session))._resolve_order_id(oid, params, user)
            except drafts.ExecutorError as e:
                raise drafts.DraftError(str(e)) from e
            if resolved and resolved != oid:
                return {**params, "order_id": resolved}
            return params

        def _prefill(self, intent: dict, session: Any, client_user: Optional[str] = None) -> Any:
            """在**校验之前**把 user 填成登录地址。

            顺序很关键：`get_account` 等动作的 `user` 是必填，
            若等到校验后再改，登录用户说"查我的余额"会先被拒。

            demo 模式（后端不要求鉴权）下无 session，此时若前端随消息带来了
            已连钱包地址（client_user），用它补全只读查询；地址格式严格校验。
            """
            if not isinstance(intent, dict):
                return intent, False
            spec = contracts.ALL_TOOLS.get(intent.get("action"), {}).get("params", {})
            if "user" not in spec:
                return intent, False
            params = dict(intent.get("params") or {})
            if session is not None:
                params, overridden = authbind.bind_user(params, session)
                return {**intent, "params": params}, overridden
            if client_user and _addr_ok(client_user) and not params.get("user"):
                params["user"] = client_user
            return {**intent, "params": params}, False

        def _bind(self, action: str, params: dict, session: Any) -> Any:
            """兜底：未登录且缺必填地址时给出可执行的提示。"""
            spec = contracts.ALL_TOOLS.get(action, {}).get("params", {})
            if "user" not in spec:
                return params, False, None
            if session is not None:
                bound, overridden = authbind.bind_user(params, session)
                return bound, overridden, None
            if spec["user"].get("required") and not params.get("user"):
                return params, False, "这条请求需要先连接钱包登录，我才能确认是你的账户。"
            return params, False, None

        def _handle_message(self, text: str, session: Any = None,
                            client_user: Optional[str] = None,
                            hist_key: Optional[str] = None) -> dict:
            ts = int(time.time())
            intent = _parse_intent(provider, text, MEMORY.history(hist_key))
            if intent is None:
                said = provider.reply(text)
                MEMORY.append(hist_key, "user", text)
                MEMORY.append(hist_key, "assistant", said, "chat")
                return {"type": "message", "text": said, "ts": ts}
            intent, overridden = self._prefill(intent, session, client_user)
            try:
                valid = contracts.validate_intent(intent)
            except contracts.ContractError as e:
                if session is None and "missing required param" in str(e):
                    action_name = intent.get("action", "chat") if isinstance(intent, dict) else "chat"
                    said = "请先连接钱包登录，我才能帮你查账户/持仓/强平等信息。"
                    MEMORY.append(hist_key, "user", text)
                    MEMORY.append(hist_key, "assistant", said, {"action": action_name})
                    return {"type": "message", "action": action_name,
                            "text": said, "ts": ts}
                return {"type": "error", "error": "invalid intent: %s" % e, "ts": ts}

            action = valid["action"]
            params = valid.get("params", {})
            params, overridden2, denied = self._bind(action, params, session)
            if denied:
                MEMORY.append(hist_key, "user", text)
                MEMORY.append(hist_key, "assistant", denied, {"action": action})
                return {"type": "message", "action": action, "text": denied, "ts": ts}
            note = _override_note(overridden or overridden2, session)

            if action in contracts.READ_TOOLS:
                try:
                    result = registry.dispatch(action, params, self._client_for(session))
                except ToolError as e:
                    said = _friendly_error(e)
                    MEMORY.append(hist_key, "user", text)
                    MEMORY.append(hist_key, "assistant", said, {"action": action})
                    return {
                        "type": "message",
                        "action": action,
                        "text": said,
                        "error": str(e),
                        "ts": ts,
                    }
                facts = registry.summarize(action, result)
                said = facts + note
                MEMORY.append(hist_key, "user", text)
                MEMORY.append(hist_key, "assistant", said, {"action": action, "params": params})
                return {
                    "type": "result",
                    "action": action,
                    "params": params,
                    "result": result,
                    "say": said,
                    "ts": ts,
                }

            # 写操作：只生成草稿，等待用户 confirm。
            try:
                params = self._resolve_cancel_params(action, params, session)
            except drafts.DraftError as e:
                MEMORY.append(hist_key, "user", text)
                return {"type": "error", "action": action, "error": str(e), "ts": ts}
            user = str(params.get("user") or "")
            if not user and session is not None:
                user = str(getattr(session, "address", "") or "")
            try:
                draft = svc.propose(
                    user=user,
                    action=action,
                    params=params,
                    say=_describe(action, params),
                )
            except drafts.DraftError as e:
                MEMORY.append(hist_key, "user", text)
                return {"type": "error", "action": action, "error": str(e), "ts": ts}
            MEMORY.append(hist_key, "user", text)
            MEMORY.append(hist_key, "assistant", str(draft.get("say") or _describe(action, params)), {"action": action, "params": params})
            precheck = _precheck_order(self._client_for(session), params) if action == "place_order" else None
            return {"type": "draft", "action": action, "draft": draft,
                    "precheck": precheck, "ts": ts}

    return Handler


def make_server(cfg: Config, provider: Optional[LLMProvider] = None,
                service: Optional[drafts.DraftService] = None,
                hub: Optional[AlertHub] = None) -> ThreadingHTTPServer:
    prov = provider or build_provider(cfg)
    handler = make_handler(cfg, prov, service, hub)
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    httpd.daemon_threads = True
    return httpd


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load()
    prov = build_provider(cfg)

    hub: Optional[AlertHub] = None
    poller: Optional[AlertPoller] = None
    rules = parse_rules(cfg.alert_rules)
    if rules:
        hub = AlertHub()
        engine = AlertEngine(rules)
        api_client = ApiClient(cfg.api_base)
        fetcher = _market_snapshot(api_client, rules, cfg.alert_user)
        on_alert = None
        if cfg.linkage_enabled and cfg.alert_user:
            try:
                ratio = Decimal(cfg.linkage_reduce_ratio)
            except InvalidOperation:
                ratio = Decimal("0.3")
            service = build_service(cfg)
            linkage = LinkageEngine(
                service, hub, cfg.alert_user,
                api_client=api_client,
                base=cfg.linkage_base,
                reduce_ratio=ratio,
                dedupe_seconds=cfg.linkage_dedupe,
            )
            on_alert = linkage.on_alert
            LOG.info("linkage enabled: reduce_ratio=%s dedupe=%ds", ratio, cfg.linkage_dedupe)
        poller = AlertPoller(engine, hub, fetcher, interval=cfg.alert_interval, on_alert=on_alert)
        poller.start()
        LOG.info("alerts enabled: %d rules, interval=%.1fs", len(rules), cfg.alert_interval)

    httpd = make_server(cfg, prov, hub=hub)
    LOG.info("felix-perp-ai listening on http://%s:%d (provider=%s)",
             cfg.host, httpd.server_address[1], prov.name)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOG.info("shutting down")
    finally:
        if poller is not None:
            poller.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
