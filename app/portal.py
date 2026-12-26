"""The Dealer Portal, as the warehouse manager (one login, one session).

- Login: POST {base}/auth/login {"username", "password"} with the Cloudflare Access headers. NO device_id: sending one
  gets 409 SESSION_ALREADY_ACTIVE while that person is signed in elsewhere.
- The answer carries access_token, a refresh token and an expiry (top level or under "data"). The refresh token rotates:
  each refresh returns a new one and the old one dies, so it is kept. A refresh that fails falls back to a login.
- A fixed DEALER_PORTAL_WAREHOUSE_TOKEN skips the login.
- Never logged: password, tokens, CF secrets. Logged: "login OK as <username>".
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger("portal")

REFRESH_BEFORE_S = 5 * 60
DEFAULT_LIFETIME_S = 60 * 60


class PortalError(Exception):
    """A call the portal refused or never answered. The message is for logs; people get safetext.clean() of it."""

    def __init__(self, method: str, path: str, status: int | None, detail: str = ""):
        self.status = status
        super().__init__(f"Dealer Portal {method} {path} -> HTTP {status}{' ' + detail if detail else ''}" if status else f"Dealer Portal {method} {path}: {detail}")


@dataclass
class Line:
    line_id: Any
    part_no: str
    name: str
    qty: int
    bin: str = ""


@dataclass
class Picklist:
    picklist_id: Any
    order_id: Any = None
    so: str | None = None
    customer: str | None = None
    lines: list[Line] = field(default_factory=list)


def read_auth(data: dict) -> tuple[str | None, str | None, float]:
    """Login and refresh answer alike, at the top level and nested under "data". -> token, refresh, expires (epoch s)."""
    d = (data or {}).get("data") or {}
    if not isinstance(d, dict):
        d = {}
    token = d.get("access_token") or d.get("token") or data.get("access_token") or data.get("token")
    refresh = d.get("refresh_token") or data.get("refresh_token")
    at = d.get("expires_at") or data.get("expires_at")
    expires = 0.0
    if at:
        try:
            from datetime import datetime
            expires = datetime.fromisoformat(str(at).replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires = 0.0
    if not expires:
        ins = float(d.get("expires_in") or data.get("expires_in") or 0)
        expires = time.time() + ins if ins else 0.0
    return token, refresh, expires


def _rows(data: Any, *keys: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in (*keys, "items", "data", "results"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


class WarehousePortal:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.s = settings
        self._client = client
        self._token: str | None = None
        self._refresh: str | None = None
        self._expires = 0.0
        self._renewing: asyncio.Lock = asyncio.Lock()

    # ---------------------------------------------------------------- session
    @property
    def configured(self) -> bool:
        return self.s.has_warehouse_login and bool(self.s.dealer_portal_base_url)

    def _cf(self) -> dict[str, str]:
        i, sec = self.s.dealer_portal_cf_client_id, self.s.dealer_portal_cf_client_secret
        return {"CF-Access-Client-Id": i, "CF-Access-Client-Secret": sec} if i and sec else {}

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.s.dealer_portal_base_url.rstrip("/"), timeout=self.s.dealer_portal_timeout_s)
        return self._client

    async def _login(self) -> str:
        user = self.s.dealer_portal_warehouse_username
        r = await self._http().post(self.s.dealer_portal_login_path, json={"username": user, "password": self.s.dealer_portal_warehouse_password},
                                    headers={"Content-Type": "application/json", **self._cf()})
        if r.status_code >= 400:
            raise PortalError("POST", "login", r.status_code)
        token, refresh, expires = read_auth(r.json())
        if not token:
            raise PortalError("POST", "login", None, "no access_token in the answer")
        self._token, self._refresh = token, refresh
        self._expires = expires or time.time() + DEFAULT_LIFETIME_S
        log.info("Dealer Portal login OK as %s, token good for %d min", user, (self._expires - time.time()) // 60)
        return token

    async def _renew_with_refresh(self) -> bool:
        if not self._refresh:
            return False
        try:
            # No Authorization header on a refresh: the refresh token in the body is the whole credential.
            r = await self._http().post(self.s.dealer_portal_refresh_path, json={"refresh_token": self._refresh},
                                        headers={"Content-Type": "application/json", **self._cf()})
            if r.status_code >= 400:
                raise PortalError("POST", "refresh", r.status_code)
            token, refresh, expires = read_auth(r.json())
            if not token:
                raise PortalError("POST", "refresh", None, "no access_token")
            self._token = token
            if refresh:
                self._refresh = refresh  # it rotates: the old one is dead now
            self._expires = expires or time.time() + DEFAULT_LIFETIME_S
            log.info("warehouse token refreshed without a login")
            return True
        except (PortalError, httpx.HTTPError) as e:
            self._refresh = None  # a spent refresh token is worse than none
            log.warning("warehouse token refresh failed (%s) — logging in", str(e)[:100])
            return False

    async def token(self) -> str:
        fixed = self.s.dealer_portal_warehouse_token
        if fixed:
            return fixed
        if not self.s.dealer_portal_warehouse_username:
            raise PortalError("POST", "login", None, "warehouse login not set")
        if self._token and time.time() < self._expires - REFRESH_BEFORE_S:
            return self._token
        async with self._renewing:  # one renewal at a time: the portal allows one session per user
            if self._token and time.time() < self._expires - REFRESH_BEFORE_S:
                return self._token
            if self._token and await self._renew_with_refresh():
                return self._token  # type: ignore[return-value]
            self._token = None
            return await self._login()

    async def _call(self, method: str, path: str, body: Any = None, timeout: float | None = None, retry: bool = True) -> Any:
        tok = await self.token()
        try:
            r = await self._http().request(method, path, json=body, timeout=timeout or self.s.dealer_portal_timeout_s,
                                           headers={**self._cf(), "Content-Type": "application/json", "Authorization": "Bearer " + tok})
        except httpx.HTTPError as e:
            raise PortalError(method, path, None, e.__class__.__name__) from e
        if r.status_code == 401 and retry and not self.s.dealer_portal_warehouse_token:
            self._token = None  # a token the portal no longer takes: once more, fresh
            return await self._call(method, path, body, timeout, retry=False)
        if r.status_code >= 400:
            detail = ""
            try:
                j = r.json()
                detail = str(j.get("detail") or j.get("message") or "")[:200] if isinstance(j, dict) else ""
            except ValueError:
                pass
            raise PortalError(method, path, r.status_code, detail)
        try:
            return r.json()
        except ValueError:
            return {}

    async def login_ok(self) -> bool:
        try:
            await self.token()
            return True
        except (PortalError, httpx.HTTPError) as e:
            log.warning("warehouse login not ok: %s", str(e)[:100])
            return False

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    # ---------------------------------------------------------------- the warehouse
    async def pickers(self) -> list[dict]:
        """GET /warehouse/picker -> [{user_id, name}]"""
        data = await self._call("GET", "/warehouse/picker")
        out = []
        for r in _rows(data, "pickers"):
            uid = r.get("user_id", r.get("id"))
            if uid is not None:
                # Live, 7 Dec 2026: a row is { user_id, username, display_name, status }.
                out.append({"user_id": int(uid), "name": str(r.get("display_name") or r.get("full_name") or r.get("name") or r.get("username") or "").strip(),
                            "username": str(r.get("username") or "").strip(), "status": r.get("status")})
        return out

    async def import_picklist(self, order_id: Any, odoo_so_name: str | None, picker_id: Any = None) -> tuple[Any, Any]:
        """POST /warehouse/picklists/import-odoo {"order_id", "odoo_so_name", "user_id"}. The portal requires user_id; it is
        taken to be the picker (a picklist carries assigned_to_user_id, and the picker list names its ids user_id).
        -> (picklist_id, portal order_id)"""
        body: dict[str, Any] = {}
        if order_id:
            body["order_id"] = int(order_id) if str(order_id).isdigit() else order_id
        if odoo_so_name:
            body["odoo_so_name"] = odoo_so_name
        if picker_id is not None:
            body["user_id"] = int(picker_id)
        data = await self._call("POST", "/warehouse/picklists/import-odoo", body, timeout=60, retry=False)
        d = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data if isinstance(data, dict) else {}
        pl = d.get("picklist") or (d.get("picklists") or [None])[0] or d
        return (pl.get("picklist_id") or pl.get("id") or d.get("picklist_id"), d.get("order_id") or pl.get("order_id"))

    async def assign_picker(self, order_id: Any, picker_id: int) -> Any:
        """POST /warehouse/orders/{order_id}/assign-picker {"picker_id", "status": "assigned"}"""
        return await self._call("POST", f"/warehouse/orders/{order_id}/assign-picker", {"picker_id": int(picker_id), "status": "assigned"}, retry=False)

    async def picklist(self, picklist_id: Any) -> Picklist:
        """GET /warehouse/picklists/{id}"""
        data = await self._call("GET", f"/warehouse/picklists/{picklist_id}")
        d = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data if isinstance(data, dict) else {}
        lines = []
        for r in _rows(d, "lines", "picklist_lines"):
            lid = r.get("picklist_line_id", r.get("id"))
            if lid is None:
                continue
            qty = r.get("qty", r.get("quantity", r.get("requested_qty", 0)))
            lines.append(Line(lid, str(r.get("part_no") or r.get("part_number") or r.get("sku") or "").strip(),
                              str(r.get("part_name") or r.get("name") or r.get("description") or "").strip(),
                              int(float(qty or 0)), str(r.get("bin") or r.get("bin_location") or r.get("location") or "").strip()))
        return Picklist(d.get("picklist_id") or d.get("id") or picklist_id, d.get("order_id"),
                        d.get("odoo_so_name") or d.get("so_number") or d.get("so_name"),
                        d.get("customer_name") or d.get("buyer_name") or d.get("dealer_name"), lines)

    async def confirm_picklist(self, picklist_id: Any, picker_id: int, lines: list[dict]) -> Any:
        """POST /warehouse/picklists/{id}/confirm
        {"picker_id", "lines": [{"picklist_line_id", "picked_qty", "material_status": good|short|damaged, "damage_reason"}]}"""
        body = {"picker_id": int(picker_id), "lines": [
            {"picklist_line_id": l["line_id"], "picked_qty": int(l["picked_qty"]), "material_status": "good" if l.get("status") in (None, "ok") else l["status"], "damage_reason": l.get("damage_reason")}
            for l in lines]}
        return await self._call("POST", f"/warehouse/picklists/{picklist_id}/confirm", body, timeout=60, retry=False)

    async def orders(self, limit: int = 50, skip: int = 0) -> list[dict]:
        """GET /orders/?limit=&skip= -> the newest orders first, every branch (the portal ignores a branch filter)."""
        data = await self._call("GET", f"/orders/?limit={int(limit)}&skip={int(skip)}")
        return [r for r in _rows(data, "orders") if isinstance(r, dict)]

    async def order(self, order_id: Any) -> dict:
        """GET /orders/{id} — only to tell the branch when the push did not name it."""
        data = await self._call("GET", f"/orders/{order_id}")
        return (data.get("order") or data.get("data") or data) if isinstance(data, dict) else {}
