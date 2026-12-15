"""AI 侧的登录会话绑定（D3）。

原则：**地址只能来自登录态，绝不能来自模型抽取的文本。**

Go 侧的 token 是 `base64url(payload).base64url(hmac)`，payload 为 `{"sub": addr, "exp": unix}`。
HMAC 密钥只在 Go 进程里，所以本模块**从不信任本地解出的 payload** —— 它只用于：
  1. 提前拒绝明显过期的 token（省一次网络往返）；
  2. Go 无法给出权威答复时的兜底展示。

权威校验一律回源 Go：带 `Authorization` 打 `/api/account`（不带 user 参数），
成功即代表 HMAC 通过，响应里的 `user` 就是登录地址。

`AI_AUTH_MODE`：
  - `auto`（默认）：跟随 Go `/api/auth/status` —— Go 要求登录就必须验，否则可选；
  - `required`：无论 Go 怎么配，AI 都必须拿到有效 token，失败即拒连（生产姿态）；
  - `off`：完全不校验（只用于本地调试）。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

LOG = logging.getLogger("felix_ai")
_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class AuthError(RuntimeError):
    """token 缺失、过期、伪造或上游校验失败。"""


@dataclass(frozen=True)
class Session:
    address: str
    token: str
    verified: bool

    def owns(self, user: Optional[str]) -> bool:
        return bool(user) and str(user).lower() == self.address.lower()


def decode_payload(token: str) -> Optional[dict]:
    """解出 payload（**不验签**，仅供提前拒绝与兜底）。"""
    raw = (token or "").strip()
    if not raw or "." not in raw:
        return None
    body = raw.split(".", 1)[0]
    try:
        padded = body + "=" * (-len(body) % 4)
        obj = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def claimed_address(token: str) -> Optional[str]:
    payload = decode_payload(token)
    if not payload:
        return None
    sub = str(payload.get("sub") or "")
    return sub if _ADDR_RE.match(sub) else None


def expired(token: str, now: Optional[float] = None) -> bool:
    payload = decode_payload(token)
    if not payload:
        return False
    exp = payload.get("exp")
    try:
        return float(exp) < (now if now is not None else time.time())
    except (TypeError, ValueError):
        return False


class Authenticator:
    def __init__(self, client: Any, mode: str = "auto") -> None:
        self.client = client
        self.mode = (mode or "auto").lower()
        self._require_upstream: Optional[bool] = None
        self._checked_at = 0.0

    # ---- Go 是否要求登录（缓存 30s，避免每连接都打一次） ----
    def upstream_requires_auth(self) -> bool:
        now = time.time()
        if self._require_upstream is not None and now - self._checked_at < 30:
            return self._require_upstream
        value = False
        try:
            data = self.client.get_json("/api/auth/status", timeout=3.0)
            value = bool(data.get("required"))
        except Exception as e:  # noqa: BLE001 - 探不到就按"不要求"走，绝不因探测失败断路
            detail = str(e)
            if "HTTP 404" in detail:
                # 老版本 Go 没有这个端点，等价于"未启用读鉴权"，属正常情况
                LOG.debug("auth status endpoint absent, assuming no auth")
            else:
                LOG.warning("auth status probe failed: %s", detail[:160])
            value = bool(self._require_upstream)
        self._require_upstream = value
        self._checked_at = now
        return value

    def required(self) -> bool:
        if self.mode == "off":
            return False
        if self.mode == "required":
            return True
        return self.upstream_requires_auth()

    # ---- 校验 ----
    def verify(self, token: str) -> Session:
        raw = (token or "").strip()
        if not raw:
            raise AuthError("missing token")
        if expired(raw):
            raise AuthError("token expired")

        try:
            data = self.client.get_json("/api/account", token=raw, timeout=5.0)
        except Exception as e:  # noqa: BLE001
            detail = str(e)
            if "HTTP 401" in detail or "HTTP 403" in detail:
                raise AuthError("token rejected by api") from e
            # 上游不可用（503/网络）时无法给出权威答复。
            if self.required():
                raise AuthError("cannot verify token: %s" % detail[:120]) from e
            fallback = claimed_address(raw)
            if not fallback:
                raise AuthError("cannot verify token") from e
            LOG.warning("token unverified (upstream down), using claimed address %s", fallback)
            return Session(address=fallback, token=raw, verified=False)

        addr = str((data or {}).get("user") or "")
        if not _ADDR_RE.match(addr):
            raise AuthError("api did not return an address for this token")
        return Session(address=addr, token=raw, verified=True)


def bind_user(params: dict, session: Optional[Session]) -> tuple:
    """把 `user` 参数强制改成登录地址。

    返回 (params, overridden)：overridden 表示模型抽到的地址与会话不一致，
    调用方应当告知用户"已按你的登录账户执行"，而不是静默替换。
    """
    out = dict(params or {})
    if session is None:
        return out, False
    claimed = out.get("user")
    out["user"] = session.address
    overridden = bool(claimed) and str(claimed).lower() != session.address.lower()
    return out, overridden
