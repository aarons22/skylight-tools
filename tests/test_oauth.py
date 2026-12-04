import asyncio
import base64
import hashlib
import importlib
import json
import os
import secrets
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
from starlette.testclient import TestClient

from skylight_mcp.client import SkylightAuth, SkylightLoginError
from skylight_mcp.oauth import (
    ACCESS_TOKEN_MARGIN_SECONDS,
    ACCOUNT_CLAIM,
    SKYLIGHT_TOKEN_CLAIM,
    LoginRateLimiter,
    SkylightOAuthProvider,
    TokenSealer,
    account_id,
)

SECRET = "x" * 48
BASE_URL = "http://localhost"
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


class TokenSealerTests(unittest.TestCase):
    def test_round_trip(self):
        sealer = TokenSealer(SECRET)
        token = sealer.seal("access", {"a": 1}, ttl=60)
        payload, exp = sealer.unseal("access", token)
        self.assertEqual(payload, {"a": 1})
        self.assertGreater(exp, time.time())

    def test_rejects_wrong_kind_expired_tampered_and_other_key(self):
        sealer = TokenSealer(SECRET)
        token = sealer.seal("access", {"a": 1}, ttl=60)
        self.assertIsNone(sealer.unseal("refresh", token))
        self.assertIsNone(TokenSealer("y" * 48).unseal("access", token))
        self.assertIsNone(sealer.unseal("access", token[:-4] + "AAAA"))
        self.assertIsNone(sealer.unseal("access", sealer.seal("access", {"a": 1}, ttl=-1)))

    def test_requires_long_secret(self):
        with self.assertRaises(ValueError):
            TokenSealer("short")


class LoginRateLimiterTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.limiter = LoginRateLimiter(window=60, per_ip=3, per_email=2, global_limit=5, clock=lambda: self.now)

    def test_per_ip_limit_and_window_expiry(self):
        for i in range(3):
            self.assertTrue(self.limiter.allow_attempt("1.1.1.1", f"{i}@x.com"))
        self.assertFalse(self.limiter.allow_attempt("1.1.1.1", "new@x.com"))
        self.assertTrue(self.limiter.allow_attempt("2.2.2.2", "new@x.com"))
        self.now = 61
        self.assertTrue(self.limiter.allow_attempt("1.1.1.1", "new@x.com"))

    def test_per_email_failures_across_ips(self):
        self.limiter.record_failure("Victim@x.com")
        self.limiter.record_failure("victim@x.com")
        self.assertFalse(self.limiter.allow_attempt("9.9.9.9", "VICTIM@x.com"))
        self.assertTrue(self.limiter.allow_attempt("9.9.9.9", "other@x.com"))


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _mcp_call(client, token, method, params, req_id, session_id=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if session_id:
        headers["mcp-session-id"] = session_id
    body = {"jsonrpc": "2.0", "method": method, "params": params}
    if req_id is not None:
        body["id"] = req_id
    return client.post("/mcp", headers=headers, content=json.dumps(body))


def _sse_json(response):
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:])
    return response.json()


def _txn(provider):
    return provider._sealer.seal(
        "txn",
        {
            "client_id": "c",
            "redirect_uri": REDIRECT_URI,
            "redirect_uri_provided_explicitly": True,
            "state": None,
            "code_challenge": "x",
            "scopes": [],
            "resource": None,
        },
        ttl=60,
    )


class RemoteOAuthFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"SKYLIGHT_MCP_SECRET": SECRET, "SKYLIGHT_MCP_BASE_URL": BASE_URL}):
            import skylight_mcp.remote as remote

            cls.remote = importlib.reload(remote)

    def setUp(self):
        self.remote.auth._login_limiter = LoginRateLimiter()
        self.remote.auth._refresh_results.clear()

    def test_full_flow_reaches_tool_with_users_skylight_token(self):
        app = self.remote.mcp.http_app()
        login = SkylightAuth(access_token="SKY-ACCESS-1", refresh_token="SKY-REFRESH-1", expires_in=86400)
        refreshed_auth = SkylightAuth(access_token="SKY-ACCESS-2", refresh_token="SKY-REFRESH-2", expires_in=86400)
        refresh_calls = []

        def fake_refresh(token):
            refresh_calls.append(token)
            if token != "SKY-REFRESH-1":
                raise AssertionError("unexpected refresh token")
            return refreshed_auth

        self.remote.auth._login = lambda email, password: login
        self.remote.auth._refresh = fake_refresh
        with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
            unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(unauth.status_code, 401)

            reg = client.post(
                "/register",
                json={
                    "redirect_uris": [REDIRECT_URI],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "client_name": "test",
                },
            )
            self.assertEqual(reg.status_code, 201, reg.text)
            client_id = reg.json()["client_id"]

            verifier, challenge = _pkce()
            auth = client.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": REDIRECT_URI,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz",
                },
            )
            self.assertEqual(auth.status_code, 302, auth.text)
            login_url = urlparse(auth.headers["location"])
            self.assertEqual(login_url.path, "/login")
            txn = parse_qs(login_url.query)["txn"][0]
            page = client.get("/login", params={"txn": txn})
            self.assertEqual(page.status_code, 200)
            self.assertIn("Skylight", page.text)

            done = client.post("/login", data={"txn": txn, "email": "a@b.c", "password": "pw"})
            self.assertEqual(done.status_code, 302, done.text)
            self.assertTrue(done.headers["location"].startswith(REDIRECT_URI))
            query = parse_qs(urlparse(done.headers["location"]).query)
            self.assertEqual(query["state"], ["xyz"])

            token_req = {
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": REDIRECT_URI,
                "client_id": client_id,
            }
            bad = client.post("/token", data={**token_req, "code_verifier": "wrong" * 10})
            self.assertEqual(bad.json()["error"], "invalid_grant")
            tok = client.post("/token", data={**token_req, "code_verifier": verifier})
            self.assertEqual(tok.status_code, 200, tok.text)
            tokens = tok.json()
            self.assertNotIn("SKY-", json.dumps(tokens))
            # Expires a few minutes before the Skylight token it carries.
            self.assertLessEqual(tokens["expires_in"], 86400 - ACCESS_TOKEN_MARGIN_SECONDS)
            self.assertGreater(tokens["expires_in"], 86400 - ACCESS_TOKEN_MARGIN_SECONDS - 60)

            # Refresh rotates the Skylight token; a retried refresh returns the same tokens.
            refresh_req = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": client_id}
            r1 = client.post("/token", data=refresh_req)
            self.assertEqual(r1.status_code, 200, r1.text)
            r2 = client.post("/token", data=refresh_req)
            self.assertEqual(r2.status_code, 200, r2.text)
            self.assertEqual(r1.json()["access_token"], r2.json()["access_token"])
            self.assertEqual(refresh_calls, ["SKY-REFRESH-1"])
            access = r1.json()["access_token"]

            loaded = asyncio.run(self.remote.auth.load_access_token(access))
            self.assertEqual(loaded.claims[SKYLIGHT_TOKEN_CLAIM], "SKY-ACCESS-2")
            self.assertEqual(loaded.claims[ACCOUNT_CLAIM], account_id(SECRET, "A@B.c"))

            init = _mcp_call(
                client,
                access,
                "initialize",
                {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                1,
            )
            self.assertEqual(init.status_code, 200, init.text)
            session_id = init.headers.get("mcp-session-id")
            _mcp_call(client, access, "notifications/initialized", {}, None, session_id)

            seen = {}

            def fake_frames(self):
                seen["token"] = self._auth.access_token
                return [{"id": "1", "type": "approved_viewer_frame", "attributes": {"name": "Home", "apps": ["calendar"], "timezone": "America/New_York"}}]

            def fake_lists(self, frame_id=None):
                seen["frame"] = frame_id
                return [{"id": "9", "type": "list", "attributes": {"label": "Grocery List", "kind": "shopping", "default_grocery_list": True}}]

            with patch("skylight_mcp.client.SkylightClient.get_frames", fake_frames), patch(
                "skylight_mcp.client.SkylightClient.get_lists", fake_lists
            ):
                call = _mcp_call(client, access, "tools/call", {"name": "list_lists", "arguments": {}}, 2, session_id)
            self.assertEqual(call.status_code, 200, call.text)
            result = _sse_json(call)["result"]
            self.assertFalse(result.get("isError"), result)
            self.assertEqual(seen, {"token": "SKY-ACCESS-2", "frame": "1"})
            self.assertIn("Grocery List", json.dumps(result))

    def test_expired_skylight_refresh_token_needs_reconnect(self):
        provider = self.remote.auth

        def fail(token):
            raise httpx.HTTPStatusError("bad", request=httpx.Request("POST", "http://x"), response=httpx.Response(400))

        provider._refresh = fail
        tokens = provider._issue_tokens(
            client_id="c", scopes=[], skylight={"sat": "A", "srt": "R", "sexp": int(time.time()) + 100}, account="acct", resource=None
        )
        client = type("Client", (), {"client_id": "c"})()
        rt = asyncio.run(provider.load_refresh_token(client, tokens.refresh_token))
        from mcp.server.auth.provider import TokenError

        with self.assertRaises(TokenError) as ctx:
            asyncio.run(provider.exchange_refresh_token(client, rt, []))
        self.assertEqual(ctx.exception.error, "invalid_grant")

    def test_tokens_split_skylight_secrets(self):
        provider = self.remote.auth
        tokens = provider._issue_tokens(
            client_id="c", scopes=[], skylight={"sat": "A", "srt": "R", "sexp": int(time.time()) + 3600}, account="acct", resource=None
        )
        access, _ = provider._sealer.unseal("access", tokens.access_token)
        refresh, _ = provider._sealer.unseal("refresh", tokens.refresh_token)
        self.assertNotIn("srt", access)
        self.assertNotIn("sat", refresh)
        self.assertIsNone(asyncio.run(provider.load_access_token(tokens.refresh_token)))

    def test_bad_login_rerenders_form(self):
        app = self.remote.mcp.http_app()

        def reject(email, password):
            raise SkylightLoginError("Skylight didn't accept that email and password.")

        self.remote.auth._login = reject
        with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
            resp = client.post("/login", data={"txn": _txn(self.remote.auth), "email": "a@b.c", "password": "bad"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("didn&#x27;t accept", resp.text)
        self.assertNotIn('value="bad"', resp.text)

    def test_login_is_rate_limited(self):
        app = self.remote.mcp.http_app()
        calls = []

        def reject(email, password):
            calls.append(email)
            raise SkylightLoginError("nope")

        self.remote.auth._login = reject
        self.remote.auth._login_limiter = LoginRateLimiter(per_ip=100, per_email=2, global_limit=100)
        txn = _txn(self.remote.auth)
        with TestClient(app, base_url=BASE_URL, follow_redirects=False) as client:
            codes = [
                client.post("/login", data={"txn": txn, "email": "a@b.c", "password": "bad"}).status_code
                for _ in range(3)
            ]
        self.assertEqual(codes, [400, 400, 429])
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
