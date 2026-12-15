"""D3：地址只能来自登录态。

覆盖三件事：
1. token 解析/过期判断（不验签，只做提前拒绝）；
2. 上游校验失败时的降级策略（强鉴权时 fail closed）；
3. `bind_user` 强制把 user 换成登录地址，并标记"被覆盖"。
"""

from __future__ import annotations

import base64
import json
import time
import unittest
from unittest.mock import patch

from felix_ai import authbind
from felix_ai.authbind import (
    AuthError,
    Authenticator,
    bind_user,
    claimed_address,
    expired,
)

ADDR = "0x1111111111111111111111111111111111111111"
OTHER = "0x2222222222222222222222222222222222222222"


def make_token(address: str = ADDR, exp: int | None = None, sig: str = "sig") -> str:
    payload = {"sub": address, "exp": exp if exp is not None else int(time.time()) + 600}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return "%s.%s" % (body, sig)


class _Client:
    """假的 Go API：可配置 /api/account 与 /api/auth/status 的行为。"""

    def __init__(self, account=None, status=None, error=None):
        self.account = account
        self.status = status
        self.error = error
        self.calls = []

    def get_json(self, path, params=None, timeout=None, token=None):
        self.calls.append((path, token))
        if self.error is not None and path == "/api/account":
            raise RuntimeError(self.error)
        if path == "/api/auth/status":
            if self.status is None:
                raise RuntimeError("cannot reach api")
            return self.status
        if path == "/api/account":
            return self.account
        raise AssertionError("unexpected path %s" % path)


class DecodeTest(unittest.TestCase):
    def test_claimed_address(self) -> None:
        self.assertEqual(claimed_address(make_token()), ADDR.lower())

    def test_garbage_token(self) -> None:
        self.assertIsNone(claimed_address("not-a-token"))
        self.assertIsNone(claimed_address("eyJzdWIiOiJub3BlIn0.sig"))

    def test_expired(self) -> None:
        self.assertTrue(expired(make_token(exp=int(time.time()) - 5)))
        self.assertFalse(expired(make_token(exp=int(time.time()) + 300)))

    def test_expired_field_absent_is_not_expired(self) -> None:
        body = base64.urlsafe_b64encode(json.dumps({"sub": ADDR}).encode()).decode().rstrip("=")
        self.assertFalse(expired(body + ".sig"))


class VerifyTest(unittest.TestCase):
    def test_verified_via_upstream(self) -> None:
        auth = Authenticator(_Client(account={"user": ADDR}), mode="required")
        session = auth.verify(make_token())
        self.assertEqual(session.address, ADDR)
        self.assertTrue(session.verified)

    def test_missing_token(self) -> None:
        auth = Authenticator(_Client(), mode="required")
        with self.assertRaises(AuthError):
            auth.verify("")

    def test_expired_token_rejected_before_network(self) -> None:
        client = _Client(account={"user": ADDR})
        auth = Authenticator(client, mode="required")
        with self.assertRaises(AuthError):
            auth.verify(make_token(exp=int(time.time()) - 1))
        self.assertEqual(client.calls, [])  # 没有白跑一次网络

    def test_401_rejected_even_when_optional(self) -> None:
        auth = Authenticator(_Client(error="HTTP 401 for /api/account: nope"), mode="optional")
        with self.assertRaises(AuthError):
            auth.verify(make_token())

    def test_upstream_down_fails_closed_when_required(self) -> None:
        auth = Authenticator(_Client(error="cannot reach api http://x: connection refused"),
                             mode="required")
        with self.assertRaises(AuthError):
            auth.verify(make_token())

    def test_upstream_down_degrades_when_optional(self) -> None:
        auth = Authenticator(_Client(error="cannot reach api http://x"), mode="optional")
        session = auth.verify(make_token())
        self.assertEqual(session.address, ADDR.lower())
        self.assertFalse(session.verified)  # 明确标记"未经验证"，不带 token 打下游

    def test_upstream_returns_no_address(self) -> None:
        auth = Authenticator(_Client(account={"user": ""}), mode="required")
        with self.assertRaises(AuthError):
            auth.verify(make_token())


class RequiredModeTest(unittest.TestCase):
    def test_auto_follows_upstream_true(self) -> None:
        auth = Authenticator(_Client(status={"required": True}), mode="auto")
        self.assertTrue(auth.required())

    def test_auto_follows_upstream_false(self) -> None:
        auth = Authenticator(_Client(status={"required": False}), mode="auto")
        self.assertFalse(auth.required())

    def test_off_never_requires(self) -> None:
        auth = Authenticator(_Client(status={"required": True}), mode="off")
        self.assertFalse(auth.required())

    def test_status_probe_is_cached(self) -> None:
        client = _Client(status={"required": True})
        auth = Authenticator(client, mode="auto")
        auth.required()
        auth.required()
        self.assertEqual(len([c for c in client.calls if c[0] == "/api/auth/status"]), 1)

    def test_probe_failure_does_not_break_reads(self) -> None:
        auth = Authenticator(_Client(status=None), mode="auto")
        self.assertFalse(auth.required())


class BindUserTest(unittest.TestCase):
    def test_overrides_model_extracted_address(self) -> None:
        session = authbind.Session(address=ADDR, token="t", verified=True)
        params, overridden = bind_user({"user": OTHER, "base": "ETH"}, session)
        self.assertEqual(params["user"], ADDR)
        self.assertTrue(overridden)
        self.assertEqual(params["base"], "ETH")

    def test_same_address_is_not_overridden(self) -> None:
        session = authbind.Session(address=ADDR, token="t", verified=True)
        _, overridden = bind_user({"user": ADDR.upper().replace("0X", "0x")}, session)
        self.assertFalse(overridden)

    def test_fills_missing_user(self) -> None:
        session = authbind.Session(address=ADDR, token="t", verified=True)
        params, overridden = bind_user({}, session)
        self.assertEqual(params["user"], ADDR)
        self.assertFalse(overridden)

    def test_no_session_keeps_params(self) -> None:
        params, overridden = bind_user({"user": OTHER}, None)
        self.assertEqual(params["user"], OTHER)
        self.assertFalse(overridden)

    def test_session_owns(self) -> None:
        session = authbind.Session(address=ADDR, token="t", verified=True)
        self.assertTrue(session.owns(ADDR.upper().replace("0X", "0x")))
        self.assertFalse(session.owns(OTHER))
        self.assertFalse(session.owns(""))


class ProbeLogTest(unittest.TestCase):
    """404 不该刷 WARNING：老版本 Go 没有这个端点属于正常情况。"""

    def test_404_logged_at_debug(self) -> None:
        client = _Client()

        def boom404(path, params=None, timeout=None, token=None):
            if path == "/api/auth/status":
                raise RuntimeError('HTTP 404 for /api/auth/status: {"error":"not found"}')
            return {}

        auth = Authenticator(client, mode="auto")
        with patch.object(client, "get_json", side_effect=boom404), \
                patch.object(authbind.LOG, "warning") as warned:
            self.assertFalse(auth.required())
        self.assertEqual(warned.call_count, 0)

    def test_network_error_still_warns(self) -> None:
        client = _Client()

        def boomnet(path, params=None, timeout=None, token=None):
            raise RuntimeError("cannot reach api http://127.0.0.1:8081: refused")

        auth = Authenticator(client, mode="auto")
        with patch.object(client, "get_json", side_effect=boomnet), \
                patch.object(authbind.LOG, "warning") as warned:
            self.assertFalse(auth.required())
        self.assertEqual(warned.call_count, 1)


if __name__ == "__main__":
    unittest.main()
