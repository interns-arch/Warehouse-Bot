"""WhatsApp through a self-hosted OpenWA gateway (WHATSAPP_PROVIDER=openwa), in place of Meta's Cloud API.

Same Transport as whatsapp.CloudTransport, so picking.py does not change. What differs:

  * No reply buttons on an unofficial client. A button message goes as a WhatsApp POLL with the buttons' titles as its
    options. A vote (OpenWA's `poll.vote`) is turned back into the button's id, so picking.py sees the same tap.
    Writing the option's number ("1", "2") or its words ("short") counts as the same tap.
  * No 24-hour window: every message goes at once, nothing is kept, nothing returns "held:".
  * A sender can arrive as a WhatsApp privacy id (`…@lid`), not a phone number. OpenWA's `senderPhone` is used when it is
    there (RESOLVE_LID_TO_PHONE=true on OpenWA), else the id is resolved through OpenWA's contacts API.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import unicodedata
from typing import Any

import httpx

from .config import Settings, norm_phone
from .safetext import clean
from .store import Store
from .whatsapp import Inbound, _pieces

log = logging.getLogger("openwa")

POLL_NAME_MAX = 255
OPTION_MAX = 100


def chat_id(phone: str) -> str:
    return f"{norm_phone(phone)}@c.us"


def _words(s: str) -> str:
    """'⚠️ Short' -> 'short': letters, digits and spaces only, lower case."""
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s or "") if ch.isalnum() or ch.isspace())
    return re.sub(r"\s+", " ", s).strip().lower()


def signature_ok(secret: str, raw: bytes, header: str | None) -> bool:
    if not secret:
        return True
    want = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header or "")


class OpenWATransport:
    def __init__(self, settings: Settings, store: Store, client: httpx.AsyncClient | None = None):
        self.s = settings
        self.prompts = store.slot("openwa.prompts")  # phone -> {"poll_id", "buttons": [{id, title}]}: the last poll sent
        self.lids = store.slot("openwa.lids")  # "<id>@lid" -> phone digits, once resolved
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=self.s.openwa_url.rstrip("/"), timeout=30)
        return self._client

    def _path(self, tail: str) -> str:
        return f"/api/sessions/{self.s.openwa_session_id}/{tail}"

    async def _post(self, tail: str, body: dict) -> dict:
        r = await self._http().post(self._path(tail), json=body, headers={"X-API-Key": self.s.openwa_api_key})
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(f"OpenWA refused ({r.status_code})", request=r.request, response=r)
        return r.json() if r.content else {}

    # ---------------------------------------------------------------- the Transport
    def note_inbound(self, phone: str) -> None:
        """No 24-hour window on OpenWA: nothing to open."""

    async def flush(self, phone: str) -> int:
        return 0  # nothing is ever kept

    async def send_text(self, to: str, text: str) -> str | None:
        to, text = norm_phone(to), clean(text)
        mid = None
        for piece in _pieces(text):
            mid = (await self._post("messages/send-text", {"chatId": chat_id(to), "text": piece})).get("messageId") or mid
        log.info("send -> %s: %s", to[-4:], text[:100].replace("\n", " | "))
        return mid

    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> str | None:
        """The buttons as a poll. A text too long for a poll's question goes first as its own message."""
        to, text = norm_phone(to), clean(text)
        buttons = [{"id": str(b["id"]), "title": str(b["title"])[:OPTION_MAX]} for b in buttons[:12]]
        name = text
        if len(text) > POLL_NAME_MAX:
            await self.send_text(to, text)
            name = "Chuno 👇"
        options = [b["title"] for b in buttons]
        res = await self._post("messages/send-poll", {"chatId": chat_id(to), "name": name, "options": options, "allowMultipleAnswers": False})
        mid = res.get("messageId")
        self.prompts.set(to, {"poll_id": mid, "buttons": buttons})
        log.info("send -> %s: poll [%s] %s", to[-4:], "/".join(options), name[:80].replace("\n", " | "))
        return mid

    # ---------------------------------------------------------------- who wrote
    async def phone_of(self, wid: str | None, sender_phone: str | None = None) -> str:
        """A WhatsApp id -> phone digits. '…@c.us' is the number itself; '…@lid' is looked up (and remembered)."""
        if sender_phone:
            return norm_phone(sender_phone)
        wid = str(wid or "")
        if not wid.endswith("@lid"):
            return norm_phone(wid.split("@")[0])
        known = self.lids.get(wid)
        if known:
            return known
        try:
            r = await self._http().get(self._path(f"contacts/{wid}/phone"), headers={"X-API-Key": self.s.openwa_api_key})
            phone = (r.json() or {}).get("phone") if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            phone = None
        if not phone:
            log.warning("could not tell the phone number behind a privacy id (…%s)", wid[-8:])
            return ""
        phone = norm_phone(phone)
        self.lids.set(wid, phone)
        return phone

    def _tap(self, phone: str, picked: str) -> str | None:
        """The option chosen (by vote, number or words) -> the button id of the last poll sent to this phone. Used once."""
        p = self.prompts.get(phone)
        if not p:
            return None
        buttons, w = p["buttons"], _words(picked)
        hit = None
        if w.isdigit() and 1 <= int(w) <= len(buttons):
            hit = buttons[int(w) - 1]
        else:
            hit = next((b for b in buttons if _words(b["title"]) == w), None) or \
                  next((b for b in buttons if w and len(w) >= 4 and w in _words(b["title"])), None)
        if hit:
            self.prompts.delete(phone)  # a later "2" (say, a quantity) is words again, not this tap
            return hit["id"]
        return None

    async def parse(self, payload: dict) -> list[Inbound]:
        """An OpenWA webhook delivery -> the messages in it, shaped like the Cloud API's."""
        ev, d = payload.get("event"), payload.get("data") or {}
        if ev == "message.received":
            if d.get("fromMe") or d.get("isGroup") or str(d.get("chatId") or d.get("from") or "").endswith("@g.us"):
                return []
            phone = await self.phone_of(d.get("from"), d.get("senderPhone"))
            if not phone:
                return []
            body = str(d.get("body") or "")
            button = None
            if d.get("button"):  # Baileys: a tapped Business prompt
                button = (d["button"] or {}).get("id")
            button = button or self._tap(phone, body)
            return [Inbound(phone, body, button, d.get("id"))]
        if ev == "poll.vote":
            chosen = d.get("selectedOptions") or []
            if not chosen or str(d.get("chatId") or "").endswith("@g.us"):
                return []  # a vote cleared, or a group's
            phone = await self.phone_of(d.get("voterId") or d.get("chatId"))
            if not phone:
                return []
            text = str(chosen[0] if isinstance(chosen[0], str) else (chosen[0] or {}).get("name", ""))
            button = self._tap(phone, text)
            return [Inbound(phone, text, button, d.get("pollMessageId"))] if button else []
        return []

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
