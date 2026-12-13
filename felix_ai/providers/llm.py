"""真实 LLM Provider（零第三方依赖）。

支持两家免费额度友好的端点：
- Gemini（generativelanguage.googleapis.com，v1beta generateContent）
- OpenRouter（openrouter.ai/api/v1/chat/completions，OpenAI 兼容）

设计要点：
- 模型输出永远是"不可信输入"：先抽取 JSON，再走 contracts.validate_intent。
- 任何异常（网络/超时/解析/校验）都重试一次，仍失败则抛出，由 FallbackProvider 降级到 mock。
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

from .. import contracts
from .base import LLMProvider


class ProviderError(RuntimeError):
    pass


SYSTEM_PROMPT = """你是 Felix 永续合约交易站的意图解析器。只输出一个 JSON 对象，不要解释。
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


class _HTTPMixin:
    timeout: float = 20.0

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


class GeminiProvider(_HTTPMixin):
    name = "gemini"

    def __init__(self, api_key: str, model: str = "gemini-2.0-flash", timeout: float = 20.0) -> None:
        if not api_key:
            raise ProviderError("GEMINI_API_KEY is empty")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def _endpoint(self) -> str:
        return (
            "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
            % (self.model, self.api_key)
        )

    def _request(self, text: str) -> str:
        body = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
        }
        resp = self._post(self._endpoint(), body, {})
        try:
            return resp["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError("unexpected gemini response shape") from e

    def parse_intent(self, text: str) -> Optional[Dict[str, Any]]:
        return parse_with_retry(self._request, text)

    def reply(self, text: str) -> str:
        return default_reply(text)


class OpenRouterProvider(_HTTPMixin):
    name = "openrouter"

    def __init__(
        self,
        api_key: str,
        model: str = "google/gemini-2.0-flash-001",
        timeout: float = 20.0,
        base_url: str = "https://openrouter.ai/api/v1",
    ) -> None:
        if not api_key:
            raise ProviderError("OPENROUTER_API_KEY is empty")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")

    def _request(self, text: str) -> str:
        body = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        }
        resp = self._post(
            self.base_url + "/chat/completions",
            body,
            {"Authorization": "Bearer " + self.api_key},
        )
        try:
            return resp["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError("unexpected openrouter response shape") from e

    def parse_intent(self, text: str) -> Optional[Dict[str, Any]]:
        return parse_with_retry(self._request, text)

    def reply(self, text: str) -> str:
        return default_reply(text)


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

    def parse_intent(self, text: str) -> Optional[Dict[str, Any]]:
        try:
            return self.primary.parse_intent(text)
        except Exception as e:  # noqa: BLE001 - 降级必须兜住所有异常
            if self.on_error:
                self.on_error(e)
            return self.fallback.parse_intent(text)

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
