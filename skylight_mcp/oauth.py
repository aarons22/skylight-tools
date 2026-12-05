"""Stateless OAuth authorization server that turns a Skylight login into an MCP token.

claude.ai custom connectors authenticate with OAuth only, so the remote server acts
as its own tiny authorization server:

1. The client registers dynamically (RFC 7591) and is sent to ``/login``.
2. The user enters their Skylight email/password on that page. The server signs in
   to Skylight (its web OAuth + PKCE flow) and immediately discards the password.
3. The resulting Skylight access and refresh tokens are sealed (encrypted +
   authenticated) into the authorization code, and then into the MCP access and
   refresh tokens handed back to the client.
4. On every MCP request the access token is unsealed to recover that user's
   Skylight access token.

Skylight access tokens expire (24 hours) and its refresh tokens rotate: each use
revokes the old one. So an MCP access token expires a few minutes before the
Skylight token inside it, and refreshing the MCP token refreshes the Skylight
token and seals the new pair into new MCP tokens. A short in-memory cache makes a
repeated refresh of the same token (a client retry) return the same result
instead of failing on the revoked Skylight token.

OAuth artifacts (client_id, login transaction, authorization code, access and
refresh tokens) are Fernet blobs sealed with ``SKYLIGHT_MCP_SECRET``. Nothing is
stored server-side.

Sign-in attempts are rate limited (per client IP, per email, and globally) so
``/login`` can't be used to test stolen Skylight passwords in bulk.

Accepted limitations of the stateless design (fine for a personal server):
- An authorization code can be replayed until it expires (5 minutes). PKCE means a
  replay also needs the original code_verifier.
- Tokens can't be revoked individually; rotate ``SKYLIGHT_MCP_SECRET`` to revoke all.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import time
import zlib
from collections import OrderedDict, deque
from typing import Any, Callable

import anyio
import httpx
from cryptography.fernet import Fernet, InvalidToken
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from fastmcp.server.auth.auth import (
    AccessToken,
    ClientRegistrationOptions,
    OAuthProvider,
)

from . import client as skylight

logger = logging.getLogger("skylight_mcp.oauth")

LOGIN_PATH = "/login"

TXN_TTL_SECONDS = 15 * 60
AUTH_CODE_TTL_SECONDS = 5 * 60
REFRESH_TOKEN_TTL_SECONDS = 365 * 24 * 60 * 60
# MCP access tokens expire this long before the Skylight token they carry, so the
# client refreshes before Skylight starts rejecting requests.
ACCESS_TOKEN_MARGIN_SECONDS = 5 * 60
MIN_ACCESS_TOKEN_TTL_SECONDS = 60
# How long a refresh result is remembered, so a retried refresh still succeeds.
REFRESH_REPLAY_SECONDS = 10 * 60

SKYLIGHT_TOKEN_CLAIM = "skylight_token"
# Keyed hash identifying the Skylight account; keys per-user caches.
ACCOUNT_CLAIM = "skylight_account"

# Sign-in attempt limits (sliding windows). Kept in memory, so they reset when an
# instance restarts; good enough to stop bulk credential testing.
LOGIN_LIMIT_WINDOW_SECONDS = 15 * 60
LOGIN_LIMIT_PER_IP = 10          # attempts per IP per window
LOGIN_LIMIT_PER_EMAIL = 5        # failed attempts per email per window
LOGIN_LIMIT_GLOBAL = 120         # attempts across all callers per window

LoginFn = Callable[[str, str], "skylight.SkylightAuth"]
RefreshFn = Callable[[str], "skylight.SkylightAuth"]


def account_id(secret: str, email: str) -> str:
    """Opaque per-account key: HMAC of the normalized email under the server secret."""
    import hmac

    return hmac.new(secret.encode(), email.strip().lower().encode(), hashlib.sha256).hexdigest()[:32]


class LoginRateLimiter:
    """Sliding-window counters for sign-in attempts.

    ``X-Forwarded-For`` can be spoofed, so the per-IP cap alone isn't enough;
    the global cap bounds total traffic to Skylight regardless of the claimed IP,
    and the per-email cap stops guessing one account's password.
    """

    def __init__(
        self,
        *,
        window: float = LOGIN_LIMIT_WINDOW_SECONDS,
        per_ip: int = LOGIN_LIMIT_PER_IP,
        per_email: int = LOGIN_LIMIT_PER_EMAIL,
        global_limit: int = LOGIN_LIMIT_GLOBAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = window
        self._per_ip = per_ip
        self._per_email = per_email
        self._global_limit = global_limit
        self._clock = clock
        self._ip_hits: dict[str, deque[float]] = {}
        self._email_failures: dict[str, deque[float]] = {}
        self._global_hits: deque[float] = deque()

    def _prune(self, hits: deque[float], now: float) -> deque[float]:
        while hits and hits[0] <= now - self._window:
            hits.popleft()
        return hits

    def _bucket(self, table: dict[str, deque[float]], key: str, now: float) -> deque[float]:
        hits = self._prune(table.setdefault(key, deque()), now)
        if len(table) > 10_000:  # bound memory: drop keys with no recent activity
            for stale in [k for k, v in table.items() if not self._prune(v, now)]:
                del table[stale]
            hits = table.setdefault(key, hits)
        return hits

    def allow_attempt(self, ip: str, email: str) -> bool:
        """Record an attempt and return False if any limit is already reached."""
        now = self._clock()
        ip_hits = self._bucket(self._ip_hits, ip, now)
        email_failures = self._bucket(self._email_failures, email.lower(), now)
        self._prune(self._global_hits, now)
        if (
            len(ip_hits) >= self._per_ip
            or len(email_failures) >= self._per_email
            or len(self._global_hits) >= self._global_limit
        ):
            return False
        ip_hits.append(now)
        self._global_hits.append(now)
        return True

    def record_failure(self, email: str) -> None:
        now = self._clock()
        self._bucket(self._email_failures, email.lower(), now).append(now)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class TokenSealer:
    """Seal/unseal JSON payloads with a typed, expiring Fernet envelope."""

    def __init__(self, secret: str) -> None:
        if not secret or len(secret) < 32:
            raise ValueError("SKYLIGHT_MCP_SECRET must be at least 32 characters")
        # Derive a Fernet key from any sufficiently long secret string.
        key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        self._fernet = Fernet(key)

    def seal(self, kind: str, payload: dict[str, Any], ttl: int | None) -> str:
        body = {"k": kind, "p": payload, "exp": int(time.time()) + ttl if ttl else None}
        raw = zlib.compress(json.dumps(body, separators=(",", ":")).encode())
        return self._fernet.encrypt(raw).decode()

    def unseal(self, kind: str, token: str) -> tuple[dict[str, Any], int | None] | None:
        """Return (payload, expires_at) if the token is valid, of this kind, and unexpired."""
        try:
            body = json.loads(zlib.decompress(self._fernet.decrypt(token.encode())))
        except (InvalidToken, ValueError, zlib.error):
            return None
        if body.get("k") != kind:
            return None
        exp = body.get("exp")
        if exp is not None and exp < time.time():
            return None
        return body["p"], exp


class SkylightOAuthProvider(OAuthProvider):
    """OAuth provider whose "identity provider" is a Skylight email/password login."""

    def __init__(
        self,
        *,
        base_url: AnyHttpUrl | str,
        secret: str,
        login_fn: LoginFn | None = None,
        refresh_fn: RefreshFn | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        )
        self._sealer = TokenSealer(secret)
        self._secret = secret
        self._login_limiter = LoginRateLimiter()
        self._login = login_fn or skylight.login
        self._refresh = refresh_fn or skylight.refresh
        self._refresh_results: OrderedDict[str, tuple[float, OAuthToken]] = OrderedDict()
        self._refresh_lock = anyio.Lock()

    # --- Client registration (client_id *is* the sealed client metadata) ---

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        metadata = client_info.model_dump(mode="json", exclude={"client_id"}, exclude_none=True)
        # The SDK's registration handler returns this same object, so replacing the
        # client_id here is what the client receives.
        client_info.client_id = self._sealer.seal("client", metadata, ttl=None)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        opened = self._sealer.unseal("client", client_id)
        if opened is None:
            return None
        metadata, _ = opened
        return OAuthClientInformationFull.model_validate({**metadata, "client_id": client_id})

    # --- Authorization: hand off to the Skylight login page ---

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        scopes = params.scopes or []
        if client.scope:
            allowed = set(client.scope.split())
            scopes = [s for s in scopes if s in allowed]
        txn = self._sealer.seal(
            "txn",
            {
                "client_id": client.client_id,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "state": params.state,
                "code_challenge": params.code_challenge,
                "scopes": scopes,
                "resource": params.resource,
            },
            ttl=TXN_TTL_SECONDS,
        )
        return construct_redirect_uri(self._login_url(), txn=txn)

    def _login_url(self) -> str:
        return str(self.base_url).rstrip("/") + LOGIN_PATH

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        routes.append(Route(LOGIN_PATH, self._login_endpoint, methods=["GET", "POST"]))
        return routes

    async def _login_endpoint(self, request: Request) -> Response:
        if request.method == "GET":
            txn = request.query_params.get("txn", "")
            if self._sealer.unseal("txn", txn) is None:
                return _error_page("This sign-in link is invalid or has expired. Start again from Claude.")
            return _login_page(txn)

        form = await request.form()
        txn = str(form.get("txn", ""))
        email = str(form.get("email", "")).strip()
        password = str(form.get("password", ""))
        opened = self._sealer.unseal("txn", txn)
        if opened is None:
            return _error_page("This sign-in link is invalid or has expired. Start again from Claude.")
        params, _ = opened
        if not email or not password:
            return _login_page(txn, email=email, error="Enter your Skylight email and password.")

        if not self._login_limiter.allow_attempt(_client_ip(request), email):
            return _login_page(
                txn,
                email=email,
                error="Too many sign-in attempts. Wait a few minutes and try again.",
                status_code=429,
            )

        try:
            auth = await anyio.to_thread.run_sync(self._login, email, password)
        except skylight.SkylightLoginError as exc:
            self._login_limiter.record_failure(email)
            return _login_page(txn, email=email, error=str(exc))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 401, 403, 422):
                self._login_limiter.record_failure(email)
                return _login_page(txn, email=email, error="Skylight didn't accept that email and password.")
            logger.warning("Skylight sign-in failed: HTTP %s", exc.response.status_code)
            return _login_page(txn, email=email, error="Skylight sign-in failed. Try again in a moment.")
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("Skylight sign-in failed: %s", type(exc).__name__)
            return _login_page(txn, email=email, error="Skylight sign-in failed. Try again in a moment.")

        code = self._sealer.seal(
            "code",
            {
                **_skylight_payload(auth),
                "account": account_id(self._secret, email),
                "client_id": params["client_id"],
                "redirect_uri": params["redirect_uri"],
                "redirect_uri_provided_explicitly": params["redirect_uri_provided_explicitly"],
                "code_challenge": params["code_challenge"],
                "scopes": params["scopes"],
                "resource": params["resource"],
            },
            ttl=AUTH_CODE_TTL_SECONDS,
        )
        redirect = construct_redirect_uri(params["redirect_uri"], code=code, state=params["state"])
        return RedirectResponse(redirect, status_code=302)

    # --- Authorization code ---

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        opened = self._sealer.unseal("code", authorization_code)
        if opened is None:
            return None
        data, exp = opened
        if data["client_id"] != client.client_id or not data.get("account"):
            return None
        return AuthorizationCode(
            code=authorization_code,
            client_id=data["client_id"],
            redirect_uri=AnyHttpUrl(data["redirect_uri"]),
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            code_challenge=data["code_challenge"],
            scopes=data["scopes"],
            resource=data.get("resource"),
            expires_at=float(exp or 0),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        opened = self._sealer.unseal("code", authorization_code.code)
        if opened is None:
            raise TokenError("invalid_grant", "Authorization code is invalid or expired.")
        data, _ = opened
        return self._issue_tokens(
            client_id=data["client_id"],
            scopes=authorization_code.scopes,
            skylight=_pick_skylight(data),
            account=data["account"],
            resource=data.get("resource"),
        )

    # --- Refresh token ---

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        opened = self._sealer.unseal("refresh", refresh_token)
        if opened is None:
            return None
        data, exp = opened
        if data["client_id"] != client.client_id or not data.get("account"):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=exp,
            resource=data.get("resource"),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        opened = self._sealer.unseal("refresh", refresh_token.token)
        if opened is None:
            raise TokenError("invalid_grant", "Refresh token is invalid or expired.")
        data, _ = opened
        if not set(scopes).issubset(data["scopes"]):
            raise TokenError("invalid_scope", "Requested scopes exceed the original grant.")
        key = hashlib.sha256(data["srt"].encode()).hexdigest()
        async with self._refresh_lock:
            cached = self._cached_refresh(key)
            if cached is not None:
                return cached
            try:
                auth = await anyio.to_thread.run_sync(self._refresh, data["srt"])
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (400, 401):
                    raise TokenError("invalid_grant", "Skylight sign-in expired; reconnect the connector.") from exc
                raise TokenError("server_error", "Skylight token refresh failed; try again.") from exc
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                raise TokenError("server_error", "Skylight token refresh failed; try again.") from exc
            token = self._issue_tokens(
                client_id=data["client_id"],
                scopes=scopes or data["scopes"],
                skylight=_skylight_payload(auth),
                account=data["account"],
                resource=data.get("resource"),
            )
            self._remember_refresh(key, token)
            return token

    def _cached_refresh(self, key: str) -> OAuthToken | None:
        now = time.monotonic()
        for stale in [k for k, (t, _) in self._refresh_results.items() if t < now]:
            del self._refresh_results[stale]
        entry = self._refresh_results.get(key)
        return entry[1] if entry else None

    def _remember_refresh(self, key: str, token: OAuthToken) -> None:
        self._refresh_results[key] = (time.monotonic() + REFRESH_REPLAY_SECONDS, token)
        while len(self._refresh_results) > 10_000:
            self._refresh_results.popitem(last=False)

    # --- Access token ---

    async def load_access_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        opened = self._sealer.unseal("access", token)
        if opened is None:
            return None
        data, exp = opened
        if not data.get("account") or not data.get("sat"):
            return None
        return AccessToken(
            token=token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=exp,
            resource=data.get("resource"),
            claims={SKYLIGHT_TOKEN_CLAIM: data["sat"], ACCOUNT_CLAIM: data["account"]},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Stateless tokens can't be revoked individually; rotate SKYLIGHT_MCP_SECRET instead.
        return None

    def _issue_tokens(
        self,
        *,
        client_id: str,
        scopes: list[str],
        skylight: dict[str, Any],
        account: str,
        resource: str | None,
    ) -> OAuthToken:
        base = {"client_id": client_id, "scopes": scopes, "account": account, "resource": resource}
        remaining = int(skylight["sexp"] - time.time())
        access_ttl = max(remaining - ACCESS_TOKEN_MARGIN_SECONDS, MIN_ACCESS_TOKEN_TTL_SECONDS)
        return OAuthToken(
            # The access token carries only the Skylight access token; the refresh
            # token carries only the Skylight refresh token.
            access_token=self._sealer.seal("access", {**base, "sat": skylight["sat"]}, ttl=access_ttl),
            token_type="Bearer",
            expires_in=access_ttl,
            refresh_token=self._sealer.seal("refresh", {**base, "srt": skylight["srt"]}, ttl=REFRESH_TOKEN_TTL_SECONDS),
            scope=" ".join(scopes) if scopes else None,
        )


def _skylight_payload(auth: "skylight.SkylightAuth") -> dict[str, Any]:
    if not auth.refresh_token:
        raise ValueError("Skylight did not return a refresh token")
    return {"sat": auth.access_token, "srt": auth.refresh_token, "sexp": int(time.time()) + int(auth.expires_in)}


def _pick_skylight(data: dict[str, Any]) -> dict[str, Any]:
    return {"sat": data["sat"], "srt": data["srt"], "sexp": data["sexp"]}


# --- Login page HTML ---

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect Skylight</title>
<style>
  body {{ font-family: -apple-system, system-ui, sans-serif; background: #f3f5f8; color: #222;
         display: flex; min-height: 100vh; align-items: center; justify-content: center; margin: 0; }}
  main {{ background: #fff; padding: 2rem; border-radius: 12px; width: min(360px, 90vw);
          box-shadow: 0 2px 12px rgba(0,0,0,.08); }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .5rem; }}
  p {{ color: #555; font-size: .9rem; line-height: 1.4; }}
  label {{ display: block; font-size: .85rem; margin: 1rem 0 .25rem; }}
  input {{ width: 100%; box-sizing: border-box; padding: .6rem; font-size: 1rem;
           border: 1px solid #ccc; border-radius: 6px; }}
  button {{ margin-top: 1.25rem; width: 100%; padding: .7rem; font-size: 1rem; border: 0;
            border-radius: 6px; background: #2f6fb3; color: #fff; cursor: pointer; }}
  .error {{ color: #b00020; font-size: .9rem; }}
  .notice {{ background: #eef3f9; border: 1px solid #d3e0ef; border-radius: 8px; padding: .25rem .9rem; margin: 1rem 0; }}
  .notice p {{ margin: .6rem 0; font-size: .85rem; }}
</style>
</head>
<body><main>{body}</main></body>
</html>"""

_DETAILS_URL = "https://github.com/aarons22/skylight-tools#remote-server-claudeai-connector"


def _login_page(
    txn: str,
    *,
    email: str = "",
    error: str | None = None,
    status_code: int | None = None,
) -> HTMLResponse:
    error_html = f'<p class="error">{html.escape(error)}</p>' if error else ""
    body = f"""
<h1>Connect your Skylight account</h1>
<div class="notice">
  <p><strong>Unofficial.</strong> Not affiliated with Skylight; it uses an undocumented API that may break.
  Your password is sent to Skylight once and isn't stored. Nothing about your calendar is stored on this server.</p>
  <p><a href="{_DETAILS_URL}" target="_blank" rel="noopener">How your data is handled</a></p>
</div>
{error_html}
<form method="post" action="{LOGIN_PATH}">
  <input type="hidden" name="txn" value="{html.escape(txn)}">
  <label for="email">Skylight email</label>
  <input id="email" name="email" type="email" autocomplete="username" required value="{html.escape(email)}">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Connect</button>
</form>"""
    if status_code is None:
        status_code = 400 if error else 200
    return HTMLResponse(_PAGE.format(body=body), status_code=status_code)


def _error_page(message: str) -> HTMLResponse:
    body = f"<h1>Can't connect Skylight</h1><p>{html.escape(message)}</p>"
    return HTMLResponse(_PAGE.format(body=body), status_code=400)
