from __future__ import annotations

import json
import os
import re
import secrets
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urljoin, urlparse

import httpx


APP_URL = "https://app.ourskylight.com"
OAUTH_URL = f"{APP_URL}/oauth/token"
CLIENT_ID = "skylight-mobile"
REDIRECT_URI = "https://ourskylight.com/welcome"
USER_AGENT = "SkylightMobile (web)"
DEFAULT_TOKEN_TTL = 86400


class SkylightLoginError(ValueError):
    """Skylight rejected the email and password (or needs a step we can't do)."""


@dataclass
class SkylightAuth:
    access_token: str
    refresh_token: str
    expires_in: int = DEFAULT_TOKEN_TTL


def _auth_from_token_response(data: Dict[str, Any], fallback_refresh: str = "") -> SkylightAuth:
    if not data.get("access_token"):
        raise ValueError("Skylight token response is missing an access token")
    return SkylightAuth(
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token") or fallback_refresh,
        expires_in=int(data.get("expires_in") or DEFAULT_TOKEN_TTL),
    )


def login(email: str, password: str, *, timeout: float = 15.0) -> SkylightAuth:
    """Sign in with email/password through Skylight's web OAuth (PKCE) flow.

    Uses its own cookie jar, so concurrent logins never share a session.
    Raises SkylightLoginError when Skylight doesn't accept the credentials.
    """
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = urlsafe_b64encode(sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=timeout, headers=headers) as http:
        login_page = http.get(f"{APP_URL}/auth/session/new")
        login_page.raise_for_status()
        match = re.search(r'<meta name="csrf-token" content="([^"]+)"', login_page.text)
        if not match:
            raise ValueError("Could not find the Skylight login token")

        session = http.post(
            f"{APP_URL}/auth/session",
            data={"authenticity_token": match.group(1), "email": email, "password": password},
            headers={"Referer": f"{APP_URL}/auth/session/new"},
            follow_redirects=False,
        )
        location = session.headers.get("Location", "")
        if session.status_code in (401, 403, 422) or location.rstrip("/").endswith("/auth/session/new"):
            raise SkylightLoginError("Skylight didn't accept that email and password.")
        if session.status_code >= 400:
            session.raise_for_status()
        if session.status_code in (301, 302, 303, 307, 308) and "success" not in location:
            raise SkylightLoginError(
                "Skylight asked for an extra sign-in step (such as two-factor verification), which isn't supported."
            )

        authorize = http.get(
            f"{APP_URL}/oauth/authorize",
            params={
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "scope": "everything",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        code = ""
        for _ in range(10):
            location = authorize.headers.get("Location", "")
            code = parse_qs(urlparse(location).query).get("code", [""])[0]
            if code:
                break
            if not location or authorize.status_code not in (301, 302, 303, 307, 308):
                raise SkylightLoginError("Skylight login did not return an authorization code; check credentials")
            if location.rstrip("/").endswith("/auth/session/new"):
                raise SkylightLoginError("Skylight didn't accept that email and password.")
            authorize = http.get(urljoin(str(authorize.request.url), location), follow_redirects=False)
        if not code:
            raise ValueError("Skylight login redirected too many times")

        token_response = http.post(
            OAUTH_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": CLIENT_ID,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "scope": "everything",
                "code_verifier": code_verifier,
            },
        )
        token_response.raise_for_status()
        return _auth_from_token_response(token_response.json())


def refresh(refresh_token: str, *, timeout: float = 15.0) -> SkylightAuth:
    """Exchange a refresh token for a new token pair.

    Skylight rotates refresh tokens: the one passed in is revoked once this succeeds.
    """
    resp = httpx.post(
        OAUTH_URL,
        data={
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": refresh_token,
            "scope": "everything",
        },
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
    )
    resp.raise_for_status()
    return _auth_from_token_response(resp.json(), fallback_refresh=refresh_token)


class SkylightAPIError(RuntimeError):
    """A Skylight API call failed; the message includes Skylight's error text."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class SkylightClient:
    BASE_URL = f"{APP_URL}/api"

    def __init__(
        self,
        email: str = "",
        password: str = "",
        token_cache_path: Optional[Path] = None,
        default_frame_id: Optional[str] = None,
        *,
        access_token: Optional[str] = None,
    ) -> None:
        """Either sign in with email/password (cached at token_cache_path), or use an
        existing ``access_token`` (as the hosted server does)."""
        self.email = email
        self.password = password
        self.token_cache_path = token_cache_path
        self.default_frame_id = default_frame_id
        self._auth: Optional[SkylightAuth] = (
            SkylightAuth(access_token=access_token, refresh_token="") if access_token else None
        )
        self._static_token = bool(access_token)
        self._client = httpx.Client(timeout=20.0)
        self._frames_cache: Optional[List[Dict[str, Any]]] = None
        self._lists_cache: Optional[List[Dict[str, Any]]] = None
        self._categories_cache: Optional[List[Dict[str, Any]]] = None

    def _load_cached_token(self) -> Optional[SkylightAuth]:
        if not self.token_cache_path or not self.token_cache_path.exists():
            return None
        try:
            data = json.loads(self.token_cache_path.read_text())
            if data.get("email") != self.email:
                return None
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")
            expires_at = data.get("expires_at", 0)
            if not access_token or not refresh_token:
                return None
            # If token is expired (or about to expire in 60s), try to refresh
            if time.time() >= expires_at - 60:
                return self._do_refresh(refresh_token)
            return SkylightAuth(access_token=access_token, refresh_token=refresh_token)
        except Exception:
            return None

    def _cache_token(self, auth: SkylightAuth) -> None:
        if not self.token_cache_path:
            return
        payload = {
            "email": self.email,
            "access_token": auth.access_token,
            "refresh_token": auth.refresh_token,
            "expires_at": int(time.time()) + auth.expires_in,
        }
        self.token_cache_path.write_text(json.dumps(payload))
        os.chmod(self.token_cache_path, 0o600)

    def _do_refresh(self, refresh_token: str) -> Optional[SkylightAuth]:
        if not refresh_token:
            return None
        try:
            auth = refresh(refresh_token)
        except Exception:
            return None
        self._cache_token(auth)
        return auth

    def _do_login(self) -> SkylightAuth:
        auth = login(self.email, self.password)
        self._cache_token(auth)
        return auth

    def _ensure_auth(self) -> SkylightAuth:
        if self._auth:
            return self._auth
        token = os.getenv("SKYLIGHT_TOKEN")
        if token:
            self._auth = SkylightAuth(access_token=token, refresh_token="")
            return self._auth
        cached = self._load_cached_token()
        if cached:
            self._auth = cached
            return cached
        self._auth = self._do_login()
        return self._auth

    def _request(
        self,
        method: str,
        endpoint: str,
        json_body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Any:
        auth = self._ensure_auth()
        url = f"{self.BASE_URL}{endpoint}"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {auth.access_token}",
            "User-Agent": USER_AGENT,
        }

        resp = self._client.request(method, url, json=json_body, params=params, headers=headers)

        if resp.status_code == 401 and self._static_token:
            raise SkylightAPIError(401, "Skylight rejected the sign-in token; reconnect the Skylight connector.")
        if resp.status_code == 401 and self.token_cache_path:
            # Token expired — attempt refresh and retry once
            data = json.loads(self.token_cache_path.read_text()) if self.token_cache_path.exists() else {}
            refreshed = self._do_refresh(data.get("refresh_token", ""))
            if refreshed:
                self._auth = refreshed
                headers["Authorization"] = f"Bearer {refreshed.access_token}"
                resp = self._client.request(method, url, json=json_body, params=params, headers=headers)
            else:
                self._auth = None
                if self.token_cache_path.exists():
                    self.token_cache_path.unlink()

        if resp.status_code >= 400:
            detail = resp.text.strip()[:300]
            raise SkylightAPIError(
                resp.status_code,
                f"Skylight API {method} {endpoint} failed with HTTP {resp.status_code}" + (f": {detail}" if detail else ""),
            )
        if not resp.text.strip():
            return {}
        return resp.json()

    # ---- Frames ----
    def get_frames(self) -> List[Dict[str, Any]]:
        result = self._request("GET", "/frames")
        if isinstance(result, dict):
            return result.get("data", [])
        if isinstance(result, list):
            return result
        return []

    def resolve_frame_id(self, frame_id: Optional[str]) -> str:
        if frame_id:
            return frame_id
        if self.default_frame_id:
            return self.default_frame_id
        if not self._frames_cache:
            self._frames_cache = self.get_frames()
        if len(self._frames_cache) == 1:
            return str(self._frames_cache[0].get("id") or self._frames_cache[0].get("frame_id"))
        raise ValueError("Multiple frames found. Provide frame_id explicitly.")

    # ---- Lists ----
    def get_lists(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        result = self._request("GET", f"/frames/{frame_id}/lists")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, list):
                return data
            if "lists" in result:
                return result["lists"]
        if isinstance(result, list):
            return result
        return []

    def _cache_lists(self, frame_id: str) -> None:
        self._lists_cache = self.get_lists(frame_id)

    def resolve_list_id(self, frame_id: str, list_id: Optional[str], list_name: Optional[str]) -> str:
        if list_id:
            return list_id
        if not list_name:
            raise ValueError("list_id or list_name is required")
        if self._lists_cache is None:
            self._cache_lists(frame_id)
        for item in self._lists_cache or []:
            attrs = item.get("attributes", {})
            name = attrs.get("name") or attrs.get("label")
            if name == list_name:
                return str(item.get("id"))
        raise ValueError(f"List not found: {list_name}")

    def get_list_items(self, frame_id: Optional[str], list_id: Optional[str], list_name: Optional[str]) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        list_id = self.resolve_list_id(frame_id, list_id, list_name)
        result = self._request("GET", f"/frames/{frame_id}/lists/{list_id}/list_items")
        return _data_list(result)

    def create_list_item(
        self,
        frame_id: Optional[str],
        list_id: Optional[str],
        list_name: Optional[str],
        name: str,
        checked: bool = False,
        section: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Add an item. The API takes flat ``label``/``status`` fields (not JSON:API)."""
        frame_id = self.resolve_frame_id(frame_id)
        list_id = self.resolve_list_id(frame_id, list_id, list_name)
        payload: Dict[str, Any] = {"label": name, "status": "completed" if checked else "pending"}
        if section:
            payload["section"] = section
        return self._request("POST", f"/frames/{frame_id}/lists/{list_id}/list_items", payload)

    def update_list_item(
        self,
        frame_id: Optional[str],
        list_id: Optional[str],
        list_name: Optional[str],
        item_id: str,
        name: Optional[str],
        checked: Optional[bool],
        section: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Rename, move to a section, or (un)check an item.

        The API silently ignores a JSON:API ``name``/``checked`` body; it needs flat
        ``label``/``status`` fields.
        """
        frame_id = self.resolve_frame_id(frame_id)
        list_id = self.resolve_list_id(frame_id, list_id, list_name)
        body: Dict[str, Any] = {}
        if name is not None:
            body["label"] = name
        if checked is not None:
            body["status"] = "completed" if checked else "pending"
        if section is not None:
            body["section"] = section or None
        return self._request("PATCH", f"/frames/{frame_id}/lists/{list_id}/list_items/{item_id}", body)

    def delete_list_items(self, frame_id: Optional[str], list_id: Optional[str], list_name: Optional[str], ids: List[str]) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        list_id = self.resolve_list_id(frame_id, list_id, list_name)
        payload = {"ids": ids}
        return self._request("DELETE", f"/frames/{frame_id}/lists/{list_id}/list_items/bulk_destroy", payload)

    # ---- Categories (Family Member Profiles) ----
    def get_categories(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        result = self._request("GET", f"/frames/{frame_id}/categories")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, list):
                return data
        if isinstance(result, list):
            return result
        return []

    def resolve_category_id(
        self, frame_id: str, category_id: Optional[str], profile_name: Optional[str]
    ) -> Optional[str]:
        if category_id:
            return category_id
        if not profile_name:
            return None
        if self._categories_cache is None:
            self._categories_cache = self.get_categories(frame_id)
        target = profile_name.lower()
        for item in self._categories_cache:
            label = (item.get("attributes", {}).get("label") or "").lower()
            if label == target:
                return str(item.get("id"))
        raise ValueError(f"Profile not found: {profile_name}")

    # ---- Task Box Items ----
    def get_task_box_items(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        result = self._request("GET", f"/frames/{frame_id}/task_box/items")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, list):
                return data
        if isinstance(result, list):
            return result
        return []

    def create_task_box_item(
        self,
        frame_id: Optional[str] = None,
        summary: str = "",
        emoji_icon: Optional[str] = None,
        routine: bool = False,
        reward_points: Optional[int] = None,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        payload: Dict[str, Any] = {
            "summary": summary,
            "routine": routine,
        }
        if emoji_icon is not None:
            payload["emoji_icon"] = emoji_icon
        if reward_points is not None:
            payload["reward_points"] = reward_points
        return self._request("POST", f"/frames/{frame_id}/task_box/items", payload)

    def update_task_box_item(
        self,
        frame_id: Optional[str] = None,
        item_id: str = "",
        summary: Optional[str] = None,
        emoji_icon: Optional[str] = None,
        routine: Optional[bool] = None,
        reward_points: Optional[int] = None,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        payload: Dict[str, Any] = {}
        if summary is not None:
            payload["summary"] = summary
        if emoji_icon is not None:
            payload["emoji_icon"] = emoji_icon
        if routine is not None:
            payload["routine"] = routine
        if reward_points is not None:
            payload["reward_points"] = reward_points
        return self._request("PATCH", f"/frames/{frame_id}/task_box/items/{item_id}", payload)

    def delete_task_box_item(self, frame_id: Optional[str] = None, item_id: str = "") -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("DELETE", f"/frames/{frame_id}/task_box/items/{item_id}")

    # ---- Chores ----
    def get_chores(
        self,
        frame_id: Optional[str] = None,
        after: Optional[str] = None,
        before: Optional[str] = None,
        include_late: Optional[bool] = None,
        filter_profile: Optional[str] = None,
    ) -> Any:
        frame_id = self.resolve_frame_id(frame_id)
        params: Dict[str, Any] = {}
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        if include_late is not None:
            params["include_late"] = str(include_late).lower()
        category_id = self.resolve_category_id(frame_id, None, filter_profile)
        if category_id:
            params["category_id"] = category_id
        return self._request("GET", f"/frames/{frame_id}/chores", params=params)

    def create_chore(
        self,
        frame_id: Optional[str] = None,
        summary: str = "",
        start: str = "",
        routine: bool = False,
        start_time: Optional[str] = None,
        recurrence_set: Optional[Any] = None,
        emoji_icon: Optional[str] = None,
        recurring_until: Optional[str] = None,
        reward_points: Optional[int] = None,
        category_ids: Optional[List[str]] = None,
        category_id: Optional[str] = None,
        profile_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        resolved_cat = self.resolve_category_id(frame_id, category_id, profile_name)
        cat_ids = category_ids or ([resolved_cat] if resolved_cat else [])
        payload: Dict[str, Any] = {
            "summary": summary,
            "start": start,
            "routine": routine,
            "category_ids": cat_ids,
        }
        if start_time is not None:
            payload["start_time"] = start_time
        if recurrence_set is not None:
            payload["recurrence_set"] = _rrule_list(recurrence_set)
        if emoji_icon is not None:
            payload["emoji_icon"] = emoji_icon
        if recurring_until is not None:
            payload["recurring_until"] = recurring_until
        if reward_points is not None:
            payload["reward_points"] = reward_points
        return self._request("POST", f"/frames/{frame_id}/chores/create_multiple", payload)

    def update_chore(
        self,
        frame_id: Optional[str] = None,
        chore_id: str = "",
        summary: Optional[str] = None,
        emoji_icon: Optional[str] = None,
        reward_points: Optional[int] = None,
        start: Optional[str] = None,
        start_time: Optional[str] = None,
        recurrence_set: Optional[str] = None,
        recurring_until: Optional[str] = None,
        routine: Optional[bool] = None,
        category_id: Optional[str] = None,
        profile_name: Optional[str] = None,
        up_for_grabs: Optional[bool] = None,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        resolved_cat = self.resolve_category_id(frame_id, category_id, profile_name)
        payload: Dict[str, Any] = {}
        if summary is not None:
            payload["summary"] = summary
        if emoji_icon is not None:
            payload["emoji_icon"] = emoji_icon
        if reward_points is not None:
            payload["reward_points"] = reward_points
        if start is not None:
            payload["start"] = start
        if start_time is not None:
            payload["start_time"] = start_time
        if recurrence_set is not None:
            payload["recurrence_set"] = _rrule_list(recurrence_set)
        if recurring_until is not None:
            payload["recurring_until"] = recurring_until
        if routine is not None:
            payload["routine"] = routine
        if resolved_cat is not None:
            payload["category_id"] = resolved_cat
        if up_for_grabs is not None:
            payload["up_for_grabs"] = up_for_grabs
        return self._request("PUT", f"/frames/{frame_id}/chores/{chore_id}", payload)

    def complete_chore(self, frame_id: Optional[str] = None, chore_id: str = "") -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("PUT", f"/frames/{frame_id}/chores/{chore_id}", {"status": "complete"})

    def delete_chore(
        self, frame_id: Optional[str] = None, chore_id: str = "", apply_to: Optional[str] = "one"
    ) -> Dict[str, Any]:
        """Delete a chore.

        ``apply_to`` ("one" or "all") applies to repeating chores; the API rejects it
        for one-time chores (HTTP 400), so it is retried without it. Note the first
        occurrence of a repeating chore has a bare numeric ID, like a one-time chore.
        """
        frame_id = self.resolve_frame_id(frame_id)
        path = f"/frames/{frame_id}/chores/{chore_id}"
        if not apply_to:
            return self._request("DELETE", path)
        try:
            return self._request("DELETE", path, params={"apply_to": apply_to})
        except SkylightAPIError as exc:
            if exc.status_code == 400 and "apply_to" in str(exc):
                return self._request("DELETE", path)
            raise

    # ---- Reward Points ----
    def get_reward_points(self, frame_id: Optional[str] = None) -> Any:
        frame_id = self.resolve_frame_id(frame_id)
        result = self._request("GET", f"/frames/{frame_id}/reward_points")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, list):
                return data
        if isinstance(result, list):
            return result
        return result

    # ---- Meals ----
    def get_meal_categories(self, frame_id: Optional[str]) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        result = self._request("GET", f"/frames/{frame_id}/meals/categories")
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            return result["data"]
        if isinstance(result, list):
            return result
        return []

    def resolve_meal_category_id(self, frame_id: str, meal_category_id: Optional[str], meal_type: Optional[str]) -> str:
        if meal_category_id:
            return meal_category_id
        if not meal_type:
            raise ValueError("meal_category_id or meal_type is required")
        categories = self.get_meal_categories(frame_id)
        target = meal_type.lower()
        for item in categories:
            if item.get("type") != "meal_category":
                continue
            label = (item.get("attributes", {}).get("label") or "").lower()
            if label == target:
                return str(item.get("id"))
        raise ValueError(f"Meal category not found for type: {meal_type}")

    def get_meal_recipes(self, frame_id: Optional[str]) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("GET", f"/frames/{frame_id}/meals/recipes", params={"include": "meal_category"})

    def get_meal_recipe(self, frame_id: Optional[str], recipe_id: str) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("GET", f"/frames/{frame_id}/meals/recipes/{recipe_id}", params={"include": "meal_category"})

    def create_meal_recipe(self, frame_id: Optional[str], summary: str, description: Optional[str], meal_category_id: Optional[str], meal_type: Optional[str]) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        category_id = self.resolve_meal_category_id(frame_id, meal_category_id, meal_type)
        payload = {
            "meal_category_id": category_id,
            "summary": summary,
            "description": description,
        }
        return self._request("POST", f"/frames/{frame_id}/meals/recipes", payload, params={"include": "meal_category"})

    def update_meal_recipe(self, frame_id: Optional[str], recipe_id: str, summary: str, description: Optional[str], meal_category_id: Optional[str], meal_type: Optional[str]) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        category_id = self.resolve_meal_category_id(frame_id, meal_category_id, meal_type)
        payload = {
            "meal_category_id": category_id,
            "summary": summary,
            "description": description,
        }
        return self._request("PATCH", f"/frames/{frame_id}/meals/recipes/{recipe_id}", payload, params={"include": "meal_category"})

    def add_recipe_to_grocery_list(self, frame_id: Optional[str], recipe_id: str) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("POST", f"/frames/{frame_id}/meals/recipes/{recipe_id}/add_to_grocery_list")

    def get_meal_sittings(self, frame_id: Optional[str], date_min: date, date_max: date) -> Dict[str, Any]:
        """Sittings from date_min through date_max, inclusive.

        The API treats ``date_max`` as exclusive (date_min == date_max returns
        nothing), so one day is added before sending it.
        """
        frame_id = self.resolve_frame_id(frame_id)
        params = {
            "date_min": date_min.isoformat(),
            "date_max": (date_max + timedelta(days=1)).isoformat(),
            "include": "meal_category,meal_recipe",
        }
        return self._request("GET", f"/frames/{frame_id}/meals/sittings", params=params)

    def create_meal_sitting(
        self,
        frame_id: Optional[str],
        date_value: date,
        meal_category_id: Optional[str],
        meal_type: Optional[str],
        meal_recipe_id: Optional[str],
        summary: Optional[str],
        note: Optional[str],
        description: Optional[str],
        add_to_grocery_list: bool = False,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        category_id = self.resolve_meal_category_id(frame_id, meal_category_id, meal_type)
        payload = {
            "meal_recipe_id": meal_recipe_id,
            "meal_category_id": category_id,
            "add_to_grocery_list": add_to_grocery_list,
            "date": date_value.isoformat(),
            "note": note,
            "rrule": None,
            "description": description,
        }
        # summary must be blank when meal_recipe_id is set
        if meal_recipe_id:
            payload["summary"] = None
        else:
            payload["summary"] = summary
        params = {
            "date_min": date_value.isoformat(),
            "date_max": (date_value + timedelta(days=1)).isoformat(),
            "include": "meal_category,meal_recipe",
        }
        return self._request("POST", f"/frames/{frame_id}/meals/sittings", payload, params=params)

    def update_meal_sitting(
        self,
        frame_id: Optional[str],
        sitting_id: str,
        date_value: date,
        meal_category_id: Optional[str],
        meal_type: Optional[str],
        meal_recipe_id: Optional[str],
        summary: Optional[str],
        note: Optional[str],
        description: Optional[str],
        add_to_grocery_list: bool = False,
    ) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        category_id = self.resolve_meal_category_id(frame_id, meal_category_id, meal_type)
        payload = {
            "meal_recipe_id": meal_recipe_id,
            "meal_category_id": category_id,
            "add_to_grocery_list": add_to_grocery_list,
            "date": date_value.isoformat(),
            "note": note,
            "rrule": None,
            "description": description,
        }
        if meal_recipe_id:
            payload["summary"] = None
        else:
            payload["summary"] = summary

        params = {
            "date_min": date_value.isoformat(),
            "date_max": (date_value + timedelta(days=1)).isoformat(),
            "include": "meal_category,meal_recipe",
        }
        return self._request(
            "PATCH",
            f"/frames/{frame_id}/meals/sittings/{sitting_id}/instances/{date_value.isoformat()}",
            payload,
            params=params,
        )

    def delete_meal_sitting(self, frame_id: Optional[str], sitting_id: str, date_value: date) -> Dict[str, Any]:
        """Delete one dated instance of a meal sitting (the only supported delete)."""
        frame_id = self.resolve_frame_id(frame_id)
        params = {
            "date_min": date_value.isoformat(),
            "date_max": (date_value + timedelta(days=1)).isoformat(),
            "include": "meal_category,meal_recipe",
        }
        return self._request(
            "DELETE",
            f"/frames/{frame_id}/meals/sittings/{sitting_id}/instances/{date_value.isoformat()}",
            params=params,
        )

    def delete_meal_recipe(self, frame_id: Optional[str], recipe_id: str) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("DELETE", f"/frames/{frame_id}/meals/recipes/{recipe_id}")

    # ---- Account, frames, devices, calendar ----
    def get_user(self) -> Dict[str, Any]:
        return self._request("GET", "/user")

    def get_plus_access(self) -> Dict[str, Any]:
        return self._request("GET", "/plus_access")

    def get_frame(self, frame_id: Optional[str] = None) -> Dict[str, Any]:
        frame_id = self.resolve_frame_id(frame_id)
        return self._request("GET", f"/frames/{frame_id}")

    def get_devices(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        return _data_list(self._request("GET", f"/frames/{frame_id}/devices"))

    def get_source_calendars(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        return _data_list(self._request("GET", f"/frames/{frame_id}/source_calendars"))

    def get_calendar_events(
        self,
        frame_id: Optional[str],
        date_min: date,
        date_max: date,
        timezone: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Events from date_min through date_max, inclusive (``date_max`` is exclusive in the API)."""
        frame_id = self.resolve_frame_id(frame_id)
        params: Dict[str, Any] = {
            "date_min": date_min.isoformat(),
            "date_max": (date_max + timedelta(days=1)).isoformat(),
        }
        if timezone:
            params["timezone"] = timezone
        return self._request("GET", f"/frames/{frame_id}/calendar_events", params=params)

    def get_rewards(self, frame_id: Optional[str] = None) -> List[Dict[str, Any]]:
        frame_id = self.resolve_frame_id(frame_id)
        return _data_list(self._request("GET", f"/frames/{frame_id}/rewards"))


def _rrule_list(recurrence_set: Any) -> List[str]:
    """The chores API wants ``recurrence_set`` as a JSON array of RRULE strings; a
    bare string is rejected (422), and with ``recurring_until`` it causes a 500."""
    if isinstance(recurrence_set, (list, tuple)):
        return [str(r) for r in recurrence_set]
    return [str(recurrence_set)]


def _data_list(result: Any) -> List[Dict[str, Any]]:
    """Return the resources of a ``{data: [...]}`` or raw-list response."""
    if isinstance(result, dict) and isinstance(result.get("data"), list):
        return result["data"]
    if isinstance(result, list):
        return result
    return []
