"""WhatsApp Cloud API: send text and reply buttons, read the webhook, keep the 24-hour rule honestly.

A plain message reaches a person only within 24 hours of their last message to us. No templates: outside that window a
message is KEPT (persisted) and goes when they next write. A kept send returns "held:<n>" — never a message id — so
nothing calls it "sent". HOLD_OUTSIDE_WINDOW=off sends regardless.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from .config import Settings, norm_phone
from .safetext import clean
from .store import Store

log = logging.getLogger("whatsapp")

WINDOW_S = 24 * 60 * 60
KEEP_S = 7 * 24 * 60 * 60


class Transport(Protocol):
    async def send_text(self, to: str, text: str) -> str | None: ...
    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> str | None: ...
    def note_inbound(self, phone: str) -> None: ...
    async def flush(self, phone: str) -> int: ...


def is_held(msg_id: Any) -> bool:
    return str(msg_id or "").startswith("held:")


def _pieces(text: str, n: int = 4000) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > n and cur:
            out.append(cur)
            cur = ""
        cur = (cur + "\n" + line) if cur else line
    return out + ([cur] if cur else [])


class CloudTransport:
    def __init__(self, settings: Settings, store: Store, client: httpx.AsyncClient | None = None):
        self.s = settings
        self.inbound = store.slot("wa.inbound")  # phone -> {"t": last inbound epoch s}
        self.kept = store.slot("wa.kept")  # phone -> [{kind, text, buttons, t}]
        self._client = client

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=f"https://graph.facebook.com/{self.s.whatsapp_graph_version}", timeout=30)
        return self._client

    # ---------------------------------------------------------------- the 24 hours
    def note_inbound(self, phone: str) -> None:
        self.inbound.set(norm_phone(phone), {"t": time.time()})

    def window_open(self, phone: str) -> bool:
        return time.time() - float((self.inbound.get(norm_phone(phone)) or {}).get("t", 0)) < WINDOW_S

    def _hold(self, to: str, item: dict) -> str | None:
        if self.s.hold_outside_window.strip().lower() == "off" or self.window_open(to):
            return None
        q = [x for x in (self.kept.get(to) or []) if time.time() - x.get("t", 0) < KEEP_S]
        q.append({**item, "t": time.time()})
        self.kept.set(to, q[-200:])
        log.info("kept for %s (chat closed, 24 hours): %s", to[-4:], item.get("text", "")[:60].replace("\n", " | "))
        return f"held:{len(q)}"

    async def flush(self, phone: str) -> int:
        """They wrote: everything kept for them goes now, oldest first, before they are answered."""
        to = norm_phone(phone)
        q = [x for x in (self.kept.get(to) or []) if time.time() - x.get("t", 0) < KEEP_S]
        if not q:
            return 0
        self.kept.delete(to)
        n = 0
        for it in q:
            try:
                if it["kind"] == "buttons":
                    await self._post_buttons(to, it["text"], it["buttons"])
                else:
                    await self._post_text(to, it["text"])
                n += 1
            except httpx.HTTPError as e:
                log.warning("kept message to %s not sent: %s", to[-4:], e.__class__.__name__)
        return n

    # ---------------------------------------------------------------- sending
    async def _post(self, body: dict) -> str | None:
        r = await self._http().post(f"/{self.s.whatsapp_phone_number_id}/messages", json={"messaging_product": "whatsapp", **body},
                                    headers={"Authorization": "Bearer " + self.s.whatsapp_token})
        if r.status_code >= 400:
            raise httpx.HTTPStatusError(f"Cloud API refused ({r.status_code})", request=r.request, response=r)
        msgs = (r.json() or {}).get("messages") or [{}]
        return msgs[0].get("id")

    async def _post_text(self, to: str, text: str) -> str | None:
        mid = None
        for piece in _pieces(text):
            mid = await self._post({"to": to, "type": "text", "text": {"body": piece, "preview_url": False}}) or mid
        return mid

    async def _post_buttons(self, to: str, text: str, buttons: list[dict]) -> str | None:
        if len(buttons) > 3:  # a button message holds 3: more go as a list (10 rows), read back as list_reply
            return await self._post({"to": to, "type": "interactive", "interactive": {
                "type": "list", "body": {"text": text[:1024] or "Choose one:"},
                "action": {"button": "Chuno", "sections": [{"title": "Options", "rows": [
                    {"id": str(b["id"])[:200], "title": str(b["title"])[:24]} for b in buttons[:10]]}]}}})
        return await self._post({"to": to, "type": "interactive", "interactive": {
            "type": "button", "body": {"text": text[:1024] or "Choose one:"},
            "action": {"buttons": [{"type": "reply", "reply": {"id": str(b["id"])[:256], "title": str(b["title"])[:20]}} for b in buttons[:3]]}}})

    async def send_text(self, to: str, text: str) -> str | None:
        to, text = norm_phone(to), clean(text)
        held = self._hold(to, {"kind": "text", "text": text})
        if held:
            return held
        mid = await self._post_text(to, text)
        log.info("send -> %s: %s", to[-4:], text[:100].replace("\n", " | "))
        return mid

    async def send_buttons(self, to: str, text: str, buttons: list[dict]) -> str | None:
        to, text = norm_phone(to), clean(text)
        held = self._hold(to, {"kind": "buttons", "text": text, "buttons": buttons})
        if held:
            return held
        mid = await self._post_buttons(to, text, buttons)
        log.info("send -> %s: [%s] %s", to[-4:], "/".join(b["title"] for b in buttons), text[:80].replace("\n", " | "))
        return mid

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()


# ---------------------------------------------------------------- the webhook
@dataclass
class Inbound:
    from_: str
    body: str
    button_id: str | None
    msg_id: str | None


def signature_ok(app_secret: str, raw: bytes, header: str | None) -> bool:
    if not app_secret:
        return True
    want = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header or "")


def parse_webhook(payload: dict) -> list[Inbound]:
    """Cloud API webhook -> the messages in it (status updates are left out)."""
    out: list[Inbound] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            for m in (change.get("value") or {}).get("messages") or []:
                t = m.get("type")
                body, button = "", None
                if t == "text":
                    body = (m.get("text") or {}).get("body", "")
                elif t == "interactive":
                    i = m.get("interactive") or {}
                    rep = i.get("button_reply") or i.get("list_reply") or {}
                    button, body = rep.get("id"), rep.get("title", "")
                elif t == "button":  # a template's quick reply
                    b = m.get("button") or {}
                    button, body = b.get("payload"), b.get("text", "")
                out.append(Inbound(norm_phone(m.get("from", "")), body or "", button, m.get("id")))
    return out
