"""The real portal client and WhatsApp sender, against httpx's MockTransport: no network."""
from __future__ import annotations

import asyncio
import json
import time

import httpx

from app.config import Settings
from app.portal import WarehousePortal
from app.store import Store
from app.whatsapp import CloudTransport, is_held, parse_webhook


def settings(tmp, **k):
    base = dict(_env_file=None, dealer_portal_base_url="https://portal.test/api/v1", dealer_portal_warehouse_username="wh_user",
                dealer_portal_warehouse_password="pw", dealer_portal_cf_client_id="cfid", dealer_portal_cf_client_secret="cfsec",
                whatsapp_token="tok", whatsapp_phone_number_id="123", data_dir=str(tmp))
    return Settings(**{**base, **k})


def test_portal_login_refresh_and_calls(tmp_path):
    seen = []
    state = {"refresh": "r1", "logins": 0}

    def handler(req: httpx.Request):
        body = json.loads(req.content or b"{}")
        seen.append((req.method, req.url.path, dict(req.headers), body))
        if req.url.path.endswith("/auth/login"):
            state["logins"] += 1
            return httpx.Response(200, json={"data": {"access_token": "a1", "refresh_token": "r1", "expires_in": 1}})
        if req.url.path.endswith("/auth/refresh"):
            assert body == {"refresh_token": state["refresh"]} and "authorization" not in req.headers
            state["refresh"] = "r2"
            return httpx.Response(200, json={"access_token": "a2", "refresh_token": "r2", "expires_in": 3600})
        if req.url.path.endswith("/warehouse/picker"):
            return httpx.Response(200, json=[{"user_id": 1665, "full_name": "Anil"}, {"id": 7, "name": "Manish"}])
        if req.url.path.endswith("/warehouse/picklists/900"):
            return httpx.Response(200, json={"data": {"picklist_id": 900, "customer_name": "Kalra Motors", "lines": [
                {"picklist_line_id": 1, "part_no": "82202M74LA3", "part_name": "Door Latch FL", "qty": 1, "bin_location": "A-12"}]}})
        if req.url.path.endswith("/confirm"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"detail": "nope"})

    s = settings(tmp_path)
    client = httpx.AsyncClient(base_url=s.dealer_portal_base_url, transport=httpx.MockTransport(handler))
    p = WarehousePortal(s, client)

    async def go():
        pickers = await p.pickers()  # logs in (token lives 1 s: renewed by refresh on the next call)
        pl = await p.picklist(900)
        await p.confirm_picklist(900, 7, [{"line_id": 1, "picked_qty": 1, "status": "ok"}])
        return pickers, pl

    pickers, pl = asyncio.run(go())
    assert [(p["user_id"], p["name"]) for p in pickers] == [(1665, "Anil"), (7, "Manish")]
    login = next(x for x in seen if x[1].endswith("/auth/login"))
    assert login[3] == {"username": "wh_user", "password": "pw"}  # no device_id
    assert login[2]["cf-access-client-id"] == "cfid"
    assert state["logins"] == 1 and any(x[1].endswith("/auth/refresh") for x in seen)
    call = next(x for x in seen if x[1].endswith("/picklists/900"))
    assert call[2]["authorization"] == "Bearer a2" and call[2]["cf-access-client-secret"] == "cfsec"
    assert pl.customer == "Kalra Motors" and pl.lines[0].bin == "A-12"
    conf = next(x for x in seen if x[1].endswith("/confirm"))
    assert conf[3] == {"picker_id": 7, "lines": [{"picklist_line_id": 1, "picked_qty": 1, "material_status": "good", "damage_reason": None}]}


def test_whatsapp_holds_outside_window_and_flushes(tmp_path):
    posts = []

    def handler(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(posts)}"}]})

    s = settings(tmp_path)
    wa = CloudTransport(s, Store(tmp_path / "state.json"), httpx.AsyncClient(base_url="https://graph.test", transport=httpx.MockTransport(handler)))

    async def go():
        a = await wa.send_buttons("9000094001", "list", [{"id": "PICK_DONE 1", "title": "✅ Picking complete"}])
        assert is_held(a) and posts == []  # never written to, so the 24 hours are shut
        wa.note_inbound("919000094001")
        assert await wa.flush("919000094001") == 1
        b = await wa.send_text("919000094001", "hello HTTP 502")
        return b

    b = asyncio.run(go())
    assert posts[0]["type"] == "interactive" and posts[0]["to"] == "919000094001"
    assert posts[0]["interactive"]["action"]["buttons"][0]["reply"]["id"] == "PICK_DONE 1"
    assert b == "wamid.2" and posts[1]["text"]["body"] == "hello"  # backend words cleaned


def test_parse_webhook():
    payload = {"entry": [{"changes": [{"value": {"messages": [
        {"from": "919000094001", "id": "a", "type": "text", "text": {"body": "2 pc kam"}},
        {"from": "919000094001", "id": "b", "type": "interactive", "interactive": {"button_reply": {"id": "PICK_SHORT 5", "title": "⚠️ Short"}}}],
        "statuses": [{"id": "x"}]}}]}]}
    m = parse_webhook(payload)
    assert [(x.body, x.button_id) for x in m] == [("2 pc kam", None), ("⚠️ Short", "PICK_SHORT 5")]
