"""真实 LLM Provider（零第三方依赖）。

支持三类端点：
- OpenAI 官方 / 任意 OpenAI 兼容网关（`/chat/completions`，含 SSE 流式）
- Gemini（generativelanguage.googleapis.com，v1beta generateContent）
- OpenRouter（OpenAI 兼容）

设计要点：
- 模型输出永远是"不可信输入"：先抽取 JSON，再走 contracts.validate_intent。
- 任何异常（网络/超时/解析/校验）都重试一次，仍失败则抛出，由 FallbackProvider 降级到 mock。
- 密钥只出现在请求头/URL 中，绝不写日志、绝不进异常文本。
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .. import contracts
from .base import LLMProvider


class ProviderError(RuntimeError):
    pass


DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "openrouter": "google/gemini-2.0-flash-001",
    "gemini": "gemini-2.0-flash",
}

SYSTEM_PROMPT = """你是 Felix 永续合约交易站的意图解析器。只输出一个 JSON 对象，不要解释、不要 Markdown。
可用动作与参数（严格遵守）：
- {"action":"get_price","params":{}}
- {"action":"get_positions","params":{"user":"0x..."}}
- {"action":"get_liquidation_price","params":{"user":"0x..."}}
- {"action":"get_account","params":{"user":"0x..."}}
- {"action":"get_funding_rate","params":{}}
- {"action":"place_order","params":{"user":"0x...","base":"ETH","side":"buy|sell","qty":"0.5","price":"3200"}}
- {"action":"cancel_order","params":{"user":"0x...","order_id":"abc"}}
规则：
- 只使用上面出现的动作，不要发明新字段。
- 地址必须是消息中出现的 0x 开头 40 位十六进制；没有地址就不要猜测。
- 缺少必要参数时输出 {"action":"none","params":{}}。
- place_order 的 qty 与 price 按语义抽取，不要按出现顺序硬套：数量通常是小数字（如 0.4 BTC），价格通常是大数字（如 45000）。"buy 45000 0.4 BTC" 是 qty=0.4、price=45000。
- 下单/撤单只生成草稿，绝不声称已执行。"""


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(raw[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except ValueError:
            return None
    return None


def extract_delta(chunk: Dict[str, Any]) -> str:
    """从流式分片中取出增量文本，兼容 OpenAI / Gemini 两种形状。"""
    try:
        choices = chunk.get("choices")
        if isinstance(choices, list) and choices:
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str):
                return content
        candidates = chunk.get("candidates")
        if isinstance(candidates, list) and candidates:
            parts = (candidates[0].get("content") or {}).get("parts") or []
            if parts and isinstance(parts[0].get("text"), str):
                return parts[0]["text"]
    except (AttributeError, IndexError, TypeError):
        return ""
    return ""


class _HTTPMixin:
    timeout: float = 20.0

    def _headers(self) -> Dict[str, str]:
        return {}

    def _post(self, url: str, body: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:300]
            except Exception:  # noqa: BLE001
                pass
            raise ProviderError("http %s: %s" % (e.code, detail)) from e
        except (urllib.error.URLError, socket.timeout) as e:
            raise ProviderError("network error: %s" % e) from e
        except ValueError as e:
            raise ProviderError("invalid json response: %s" % e) from e

    def _stream_post(
        self,
        url: str,
        body: Dict[str, Any],
        headers: Dict[str, str],
        on_delta: Callable[[str], None],
    ) -> str:
        """POST 并逐块消费 SSE；返回拼接后的完整文本。"""
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "text/event-stream")
        for k, v in headers.items():
            req.add_header(k, v)
        parts = []
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    payload = line[len("data:"):].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except ValueError:
                        continue
                    delta = extract_delta(chunk)
                    if delta:
                        parts.append(delta)
                        on_delta(delta)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")[:300]
            except Exception:  # noqa: BLE001
                pass
            raise ProviderError("http %s: %s" % (e.code, detail)) from e
        except (urllib.error.URLError, socket.timeout) as e:
            raise ProviderError("network error: %s" % e) from e
        return "".join(parts)


class OpenAICompatProvider(_HTTPMixin):
    """OpenAI `/chat/completions` 及所有兼容网关（OpenRouter / DeepSeek / 自建）。"""

    name = "openai"

    def __init__(
        self,
        api_key: str,
        model: str = "",
        timeout: float = 20.0,
        base_url: str = "https://api.openai.com/v1",
    ) -> None:
        if not api_key:
            raise ProviderError("OPENAI_API_KEY is empty")
        self.api_key = api_key
        self.model = model or DEFAULT_MODELS["openai"]
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.max_history = 6

    @property
    def _endpoint(self) -> str:
        return self.base_url + "/chat/completions"

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": "Bearer " + self.api_key}

    def _request(self, text: str, history: Optional[List[dict]] = None) -> str:
        messages: List[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if history:
            for it in history[-self.max_history:]:
                role = "user" if it.get("role") == "user" else "assistant"
                content = str(it.get("text", ""))
                intent = it.get("intent")
                if isinstance(intent, dict) and intent.get("action"):
                    content += "（上一轮意图:%s）" % intent["action"]
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": text})
        body = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        try:
            resp = self._post(self._endpoint, body, self._headers())
        except ProviderError as e:
            # 某些兼容网关不支持 response_format=json_object，去掉后重试一次
            msg = str(e).lower()
            if (
                "response_format" in msg
                or "json_object" in msg
                or " 400 " in msg
            ) and body.get("response_format"):
                body.pop("response_format")
                resp = self._post(self._endpoint, body, self._headers())
            else:
                raise
        try:
            return resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError("unexpected chat completion shape") from e

    def parse_intent(self, text: str, history: Optional[List[dict]] = None) -> Optional[Dict[str, Any]]:
        return parse_with_retry(lambda t: self._request(t, history), text)

    def stream_text(self, messages: list, on_delta: Callable[[str], None]) -> str:
        """自然语言流式输出。注意：**不能**带 response_format=json_object，
        否则前端会看到 JSON 片段而不是人话。"""
        body = {
            "model": self.model,
            "temperature": 0.3,
            "stream": True,
            "messages": messages,
        }
        return self._stream_post(self._endpoint, body, self._headers(), on_delta)

    def reply(self, text: str) -> str:
        return default_reply(text)


class GeminiProvider(_HTTPMixin):
    name = "gemini"

    def __init__(self, api_key: str, model: str = "", timeout: float = 20.0) -> None:
        if not api_key:
            raise ProviderError("GEMINI_API_KEY is empty")
        self.api_key = api_key
        self.model = model or DEFAULT_MODELS["gemini"]
        self.timeout = timeout

    def _endpoint(self) -> str:
        return (
            "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
            % (self.model, self.api_key)
        )

    def _request(self, text: str, history: Optional[List[dict]] = None) -> str:
        contents: List[dict] = []
        for it in (history or [])[-6:]:
            role = "user" if it.get("role") == "user" else "model"
            contents.append({"role": role, "parts": [{"text": str(it.get("text", ""))}]})
        contents.append({"role": "user", "parts": [{"text": text}]})
        body = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }
        resp = self._post(self._endpoint(), body, {})
        try:
            return resp["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError("unexpected gemini response shape") from e

    def parse_intent(self, text: str, history: Optional[List[dict]] = None) -> Optional[Dict[str, Any]]:
        return parse_with_retry(lambda t: self._request(t, history), text)

    def reply(self, text: str) -> str:
        return default_reply(text)


class OpenRouterProvider(OpenAICompatProvider):
    name = "openrouter"

    def __init__(
        self,
        api_key: str,
        model: str = "",
        timeout: float = 20.0,
        base_url: str = "https://openrouter.ai/api/v1",
    ) -> None:
        super().__init__(
            api_key=api_key,
            model=model or DEFAULT_MODELS["openrouter"],
            timeout=timeout,
            base_url=base_url,
        )


class FallbackProvider:
    """真实 provider 失败时降级到 mock，保证对话不中断。"""

    def __init__(
        self,
        primary: LLMProvider,
        fallback: LLMProvider,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.on_error = on_error
        self.name = "%s+fallback" % getattr(primary, "name", "llm")

    def _fail(self, exc: Exception) -> None:
        if self.on_error:
            self.on_error(exc)

    def parse_intent(self, text: str, history: Optional[List[dict]] = None) -> Optional[Dict[str, Any]]:
        try:
            return self.primary.parse_intent(text, history=history)
        except Exception as e:  # noqa: BLE001 - 降级必须兜住所有异常
            self._fail(e)
            return self.fallback.parse_intent(text, history=history)

    def stream_text(self, messages: list, on_delta: Callable[[str], None]) -> str:
        """流式**不**中途降级：一旦已经吐字，换 provider 会重复/串话。
        因此只在首字之前失败才切兜底。"""
        streamer = getattr(self.primary, "stream_text", None)
        if streamer is None:
            raise ProviderError("primary provider has no streaming support")
        emitted = []

        def guard(delta: str) -> None:
            emitted.append(delta)
            on_delta(delta)

        try:
            return streamer(messages, guard)
        except Exception as e:  # noqa: BLE001
            self._fail(e)
            if emitted:
                raise
            fallback_streamer = getattr(self.fallback, "stream_text", None)
            if fallback_streamer is None:
                raise
            return fallback_streamer(messages, on_delta)

    def reply(self, text: str) -> str:
        try:
            return self.primary.reply(text)
        except Exception:  # noqa: BLE001
            return self.fallback.reply(text)


def parse_with_retry(
    request: Callable[[str], str],
    text: str,
    *,
    attempts: int = 2,
    delay: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """调用模型并校验；失败重试一次（默认 delay=0，测试不等待）。"""
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            content = request(text)
            intent = extract_json(content)
            if intent is None:
                raise ProviderError("no json object in model output")
            if intent.get("action") == "none":
                return None
            return contracts.validate_intent(intent)
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt + 1 < attempts and delay > 0:
                time.sleep(delay)
    raise ProviderError("llm failed after retry: %s" % last)


def default_reply(text: str) -> str:
    return "（LLM）请提供更明确的信息，例如：查价 / 查强平 0x... / 下单 buy ETH 0.5 3200 0x..."
