"""The OpenWA transport and webhook, against httpx's MockTransport: no network, no real OpenWA."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.openwa import OpenWATransport, signature_ok
from app.picking import PickingService
from app.store import Store
from tests.test_picking import MANISH, FakePortal, FakeReader

SID = "sess-1"
LID = "254622874751179@lid"


def settings(tmp, **k):
    base = dict(_env_file=None, whatsapp_provider="openwa", openwa_url="http://openwa.test", openwa_api_key="key",
                openwa_session_id=SID, openwa_webhook_secret="sec", data_dir=str(tmp), picking_whatsapp="on",
                picker_numbers=f"11:{MANISH}:Manish", picking_report_to="")
    return Settings(**{**base, **k})


class FakeOpenWA:
    def __init__(self):
        self.calls: list[tuple] = []
        self.n = 0

    def __call__(self, req: httpx.Request):
        assert req.headers["x-api-key"] == "key"
        body = json.loads(req.content or b"{}")
        self.calls.append((req.method, req.url.path, body))
        if req.url.path == f"/api/sessions/{SID}/contacts/{LID}/phone":
            return httpx.Response(200, json={"contactId": LID, "phone": MANISH})
        if req.url.path.endswith("/messages/send-text") or req.url.path.endswith("/messages/send-poll"):
            self.n += 1
            return httpx.Response(201, json={"messageId": f"true_{MANISH}@c.us_M{self.n}", "timestamp": 1})
        return httpx.Response(404, json={"message": "nope"})

    def sent(self, kind):
        return [c[2] for c in self.calls if c[1].endswith(f"/messages/{kind}")]


def make(tmp):
    s = settings(tmp)
    api = FakeOpenWA()
    store = Store(tmp / "state.json")
    wa = OpenWATransport(s, store, httpx.AsyncClient(base_url=s.openwa_url, transport=httpx.MockTransport(api)))
    return s, store, api, wa


BUTTONS = [{"id": "PICK_DONE 5051", "title": "✅ Picking complete"}, {"id": "PICK_SHORT 5051", "title": "⚠️ Short"}]


def received(body, frm=f"{MANISH}@c.us", **k):
    return {"event": "message.received", "sessionId": SID, "idempotencyKey": f"k{time.time_ns()}",
            "data": {"id": "m1", "from": frm, "chatId": frm, "body": body, "fromMe": False, "isGroup": False, **k}}


def test_text_and_buttons_go_as_text_and_poll(tmp_path):
    _, _, api, wa = make(tmp_path)
    mid = asyncio.run(wa.send_text("9000094001", "hello"))
    assert mid and not str(mid).startswith("held:")
    assert api.sent("send-text") == [{"chatId": f"{MANISH}@c.us", "text": "hello"}]
    asyncio.run(wa.send_buttons(MANISH, "📦 SO 239061 — picking ho gayi?", BUTTONS))
    poll = api.sent("send-poll")[0]
    assert poll["options"] == ["✅ Picking complete", "⚠️ Short"] and poll["allowMultipleAnswers"] is False
    assert poll["name"].startswith("📦 SO 239061")


def test_long_list_goes_first_then_a_short_poll(tmp_path):
    _, _, api, wa = make(tmp_path)
    asyncio.run(wa.send_buttons(MANISH, "x" * 600, BUTTONS))
    assert len(api.sent("send-text")) == 1 and len(api.sent("send-poll")) == 1
    assert len(api.sent("send-poll")[0]["name"]) <= 255


def test_vote_number_and_words_become_the_tap_once(tmp_path):
    _, _, _, wa = make(tmp_path)
    run = asyncio.run
    run(wa.send_buttons(MANISH, "pick?", BUTTONS))
    vote = {"event": "poll.vote", "data": {"chatId": f"{MANISH}@c.us", "voterId": LID, "selectedOptions": ["⚠️ Short"], "pollMessageId": "p"}}
    [m] = run(wa.parse(vote))
    assert (m.from_, m.button_id) == (MANISH, "PICK_SHORT 5051")
    # used once: the "2" he writes next (a quantity) is words, not a tap
    [m] = run(wa.parse(received("2")))
    assert m.button_id is None and m.body == "2"
    run(wa.send_buttons(MANISH, "pick?", BUTTONS))
    assert run(wa.parse(received("1")))[0].button_id == "PICK_DONE 5051"
    run(wa.send_buttons(MANISH, "pick?", BUTTONS))
    assert run(wa.parse(received("Short")))[0].button_id == "PICK_SHORT 5051"


def test_privacy_id_is_resolved_and_remembered(tmp_path):
    _, _, api, wa = make(tmp_path)
    [m] = asyncio.run(wa.parse(received("hi", frm=LID)))
    assert m.from_ == MANISH
    asyncio.run(wa.parse(received("again", frm=LID)))
    assert len([c for c in api.calls if c[1].endswith("/phone")]) == 1
    [m] = asyncio.run(wa.parse(received("hi", frm=LID, senderPhone="919000000777")))
    assert m.from_ == "919000000777"


def test_own_group_and_other_events_ignored(tmp_path):
    _, _, _, wa = make(tmp_path)
    run = asyncio.run
    assert run(wa.parse(received("x", fromMe=True))) == []
    assert run(wa.parse(received("x", frm="1203630000@g.us", isGroup=True))) == []
    assert run(wa.parse({"event": "message.ack", "data": {}})) == []
    assert run(wa.parse({"event": "poll.vote", "data": {"chatId": f"{MANISH}@c.us", "voterId": LID, "selectedOptions": []}})) == []


def test_signature():
    raw = b'{"a":1}'
    good = "sha256=" + hmac.new(b"sec", raw, hashlib.sha256).hexdigest()
    assert signature_ok("sec", raw, good) and not signature_ok("sec", raw, "sha256=00") and not signature_ok("sec", raw, None)


def test_whole_flow_through_the_webhook(tmp_path):
    s, store, api, wa = make(tmp_path)
    portal = FakePortal()
    svc = PickingService(s, store, portal, wa, FakeReader())
    client = TestClient(create_app(service=svc, settings=s, sweep=False))

    def post(payload, secret="sec"):
        raw = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return client.post("/webhook/openwa", content=raw, headers={"X-OpenWA-Signature": sig, "Content-Type": "application/json"})

    asyncio.run(svc.on_portal_event({"order_id": "5051", "status": "confirmed", "seller_dealer_id": "23", "odoo_so_name": "239061"}))
    assert len(api.sent("send-poll")) == 1  # the list, as a poll

    assert post(received("hi"), secret="wrong").status_code == 401
    vote = {"event": "poll.vote", "idempotencyKey": "v1",
            "data": {"chatId": f"{MANISH}@c.us", "voterId": LID, "selectedOptions": ["✅ Picking complete"], "pollMessageId": "p"}}
    assert post(vote).status_code == 200
    assert post(vote).json().get("repeat") is True  # OpenWA's retry: handled once
    assert len(portal.n("confirm")) == 1
    assert svc.job("5051")["state"] == "picked"
    assert any("confirm ho gayi" in m["text"] for m in api.sent("send-text"))


def test_route_is_off_for_cloud(tmp_path):
    s = settings(tmp_path, whatsapp_provider="cloud")
    from tests.test_picking import FakeTransport
    svc = PickingService(s, Store(tmp_path / "state.json"), FakePortal(), FakeTransport(), FakeReader())
    client = TestClient(create_app(service=svc, settings=s, sweep=False))
    assert client.post("/webhook/openwa", json=received("hi")).status_code == 404
