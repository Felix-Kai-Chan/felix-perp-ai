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

import json
import logging
import time
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Type
from urllib.parse import parse_qs, urlsplit

from . import __version__, contracts, drafts, wsproto
from .alerts import AlertEngine, AlertHub, AlertPoller, parse_rules
from .linkage import LinkageEngine
from .config import Config, load
from .providers.base import LLMProvider
from .providers.mock import MockProvider
from .tools import registry
from .tools.api_client import ApiClient
from .tools.readonly import ToolError

LOG = logging.getLogger("felix_ai")


def _build_llm(cfg: Config) -> Optional[LLMProvider]:
    """按配置构造真实 LLM；缺 key/初始化失败返回 None（由调用方降级 mock）。"""
    kind = (cfg.llm_provider or "mock").lower()
    if kind == "mock":
        return None
    from .providers.llm import GeminiProvider, OpenRouterProvider, ProviderError

    try:
        if kind == "gemini":
            model = cfg.llm_model or "gemini-2.0-flash"
            return GeminiProvider(cfg.gemini_api_key, model=model, timeout=cfg.llm_timeout)
        if kind == "openrouter":
            model = cfg.llm_model or "google/gemini-2.0-flash-001"
            return OpenRouterProvider(cfg.openrouter_api_key, model=model, timeout=cfg.llm_timeout)
    except ProviderError as e:
        LOG.warning("llm provider %s unavailable: %s", kind, e)
        return None
    LOG.warning("unknown AI_LLM_PROVIDER=%s, falling back to mock", kind)
    return None


def build_provider(cfg: Config) -> LLMProvider:
    """真实 provider 优先；任何失败都降级到 mock，保证对话可用。"""
    primary = _build_llm(cfg)
    if primary is None:
        return MockProvider()
    from .providers.llm import FallbackProvider

    return FallbackProvider(  # type: ignore[return-value]
        primary,
        MockProvider(),
        on_error=lambda e: LOG.warning("llm fallback to mock: %s", e),
    )


def build_service(cfg: Config) -> drafts.DraftService:
    if cfg.db_configured():
        store = drafts.PgDraftStore(cfg.psql_bin, cfg.dsn)  # type: ignore[assignment]
    else:
        store = drafts.MemoryDraftStore()
    return drafts.DraftService(store, drafts.DryRunExecutor())  # type: ignore[arg-type]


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


def _describe(action: str, params: dict) -> str:
    if action == "place_order":
        return "将提交 %s %s %s @ %s（账户 %s），确认后执行" % (
            params.get("side"), params.get("qty"), params.get("base"),
            params.get("price"), params.get("user"))
    if action == "cancel_order":
        return "将撤销订单 %s（账户 %s），确认后执行" % (
            params.get("order_id"), params.get("user"))
    return action


def make_handler(cfg: Config, provider: LLMProvider,
                 service: Optional[drafts.DraftService] = None,
                 hub: Optional[AlertHub] = None) -> Type[BaseHTTPRequestHandler]:
    api_client = ApiClient(cfg.api_base)
    svc = service or build_service(cfg)

    class Handler(BaseHTTPRequestHandler):
        server_version = "FelixPerpAI/" + __version__

        # ---------- helpers ----------
        def _json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            LOG.info("%s - %s", self.address_string(), fmt % args)

        # ---------- routes ----------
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
                self._json(200, {"text": text, "intent": provider.parse_intent(text)})
                return

            self._json(404, {"error": "not found", "path": path})

        def _serve_ws(self) -> None:
            sock = self.connection
            if not wsproto.server_handshake(sock, self.headers):
                self._json(400, {"error": "expected websocket upgrade"})
                return
            if hub is not None:
                hub.register(sock)
            LOG.info("ws connected from %s (alerts_clients=%d)",
                     self.address_string(), hub.size() if hub is not None else 0)
            try:
                while True:
                    opcode, payload = wsproto.read_frame(sock)
                    if opcode is None:
                        break
                    if opcode == wsproto.OP_CLOSE:
                        wsproto.send_close(sock)
                        break
                    if opcode == wsproto.OP_PING:
                        wsproto.send_pong(sock, payload)
                        continue
                    if opcode not in (wsproto.OP_TEXT, wsproto.OP_BINARY):
                        continue
                    text = payload.decode("utf-8", "replace")
                    wsproto.send_text(sock, json.dumps(self._handle_client(text), ensure_ascii=False))
            except (ConnectionError, OSError):
                pass
            finally:
                if hub is not None:
                    hub.unregister(sock)
                try:
                    sock.close()
                except OSError:
                    pass
                self.close_connection = True

        # ---------- message handling ----------
        def _handle_client(self, raw: str) -> dict:
            text = (raw or "").strip()
            payload = None
            if text.startswith("{"):
                try:
                    payload = json.loads(text)
                except ValueError:
                    payload = None
            if isinstance(payload, dict):
                typ = payload.get("type")
                if typ == "confirm":
                    return self._control_confirm(payload)
                if typ == "cancel":
                    return self._control_cancel(payload)
                if typ == "chat":
                    return self._handle_message(str(payload.get("text") or ""))
            return self._handle_message(text)

        def _control_confirm(self, payload: dict) -> dict:
            ts = int(time.time())
            try:
                draft_id = int(payload.get("draft_id"))
            except (TypeError, ValueError):
                return {"type": "error", "error": "draft_id required", "ts": ts}
            try:
                out = svc.confirm(draft_id)
            except drafts.DraftError as e:
                return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
            return {"type": "executed", "draft": out["draft"], "result": out["result"], "ts": ts}

        def _control_cancel(self, payload: dict) -> dict:
            ts = int(time.time())
            try:
                draft_id = int(payload.get("draft_id"))
            except (TypeError, ValueError):
                return {"type": "error", "error": "draft_id required", "ts": ts}
            try:
                draft = svc.cancel(draft_id)
            except drafts.DraftError as e:
                return {"type": "error", "draft_id": draft_id, "error": str(e), "ts": ts}
            return {"type": "cancelled", "draft": draft, "ts": ts}

        def _handle_message(self, text: str) -> dict:
            ts = int(time.time())
            intent = provider.parse_intent(text)
            if intent is None:
                return {"type": "message", "text": provider.reply(text), "ts": ts}
            try:
                valid = contracts.validate_intent(intent)
            except contracts.ContractError as e:
                return {"type": "error", "error": "invalid intent: %s" % e, "ts": ts}

            action = valid["action"]
            params = valid.get("params", {})

            if action in contracts.READ_TOOLS:
                try:
                    result = registry.dispatch(action, params, api_client)
                except ToolError as e:
                    return {
                        "type": "message",
                        "action": action,
                        "text": _friendly_error(e),
                        "error": str(e),
                        "ts": ts,
                    }
                return {
                    "type": "result",
                    "action": action,
                    "params": params,
                    "result": result,
                    "say": registry.summarize(action, result),
                    "ts": ts,
                }

            # 写操作：只生成草稿，等待用户 confirm。
            user = str(params.get("user") or "")
            try:
                draft = svc.propose(
                    user=user,
                    action=action,
                    params=params,
                    say=_describe(action, params),
                )
            except drafts.DraftError as e:
                return {"type": "error", "action": action, "error": str(e), "ts": ts}
            return {"type": "draft", "action": action, "draft": draft, "ts": ts}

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
