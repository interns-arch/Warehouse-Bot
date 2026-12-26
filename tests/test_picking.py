"""Picking at Bijwasan over WhatsApp. The real service, with the Dealer Portal, WhatsApp and the model stubbed: nothing
here reaches the portal, WhatsApp or Gemini. A temp data dir and blank tokens.

    .venv/Scripts/python -m pytest -q
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.picking import PickingService
from app.portal import Line, Picklist, PortalError
from app.reader import Learning, build_prompt, parse_answer
from app.store import Store

MANISH, RAHUL, BOSS = "919000094001", "919000094002", "919000094099"


class FakePortal:
    def __init__(self):
        self.calls: list[tuple] = []
        self.fails: set[str] = set()
        self.next_pl = 900
        self.lines = [Line(5001, "82202M74LA3", "Door Latch FL", 1, "A-12"), Line(5002, "41602M69R21", "Shocker FL", 2, "C-03")]

    async def import_picklist(self, order_id, odoo, picker_id=None):
        self.calls.append(("import", order_id))
        if "import" in self.fails:
            raise PortalError("POST", "/warehouse/picklists/import-odoo", 502)
        self.next_pl += 1
        return self.next_pl - 1, order_id

    async def assign_picker(self, order_id, picker_id):
        self.calls.append(("assign", order_id, picker_id))
        if "assign" in self.fails:
            raise PortalError("POST", f"/warehouse/orders/{order_id}/assign-picker", 409, "refused")

    async def picklist(self, pid):
        self.calls.append(("read", pid))
        return Picklist(pid, None, "239061", "Kalra Motors", list(self.lines))

    async def confirm_picklist(self, pid, picker_id, lines):
        self.calls.append(("confirm", pid, picker_id, lines))
        if "confirm" in self.fails:
            raise PortalError("POST", f"/warehouse/picklists/{pid}/confirm", 500)

    async def order(self, order_id):
        self.calls.append(("order", order_id))
        return {}  # the branch cannot be told

    def n(self, kind):
        return [c for c in self.calls if c[0] == kind]


class FakeTransport:
    def __init__(self):
        self.sends: list[dict] = []
        self.closed: set[str] = set()

    async def send_text(self, to, text):
        self.sends.append({"kind": "text", "to": to, "text": text})
        return "held:1" if to in self.closed else "wamid.x"

    async def send_buttons(self, to, text, buttons):
        self.sends.append({"kind": "buttons", "to": to, "text": text, "buttons": buttons})
        return "held:1" if to in self.closed else "wamid.x"

    def note_inbound(self, phone):
        self.closed.discard(phone)

    async def flush(self, phone):
        return 0

    def to(self, who, kind=None):
        return [s for s in self.sends if s["to"] == who and (kind is None or s["kind"] == kind)]


class FakeReader:
    def __init__(self):
        self.fn = None  # None = no model
        self.prompts: list[str] = []

    async def read(self, job, text):
        self.prompts.append(build_prompt(job, text, ""))
        return parse_answer(self.fn(job, text)) if self.fn else None


@pytest.fixture
def t(tmp_path):
    s = Settings(_env_file=None, picking_whatsapp="on", picking_branch_id=23, data_dir=str(tmp_path),
                 picker_numbers=f"11:{MANISH}:Manish,12:9000094002:Rahul Bhandari", picking_report_to=f"{BOSS}:Boss",
                 dealer_portal_warehouse_password="", dealer_portal_warehouse_token="", gemini_api_key="", whatsapp_token="")
    store = Store(tmp_path / "state.json")
    portal, wa, reader = FakePortal(), FakeTransport(), FakeReader()
    svc = PickingService(s, store, portal, wa, reader)
    run = lambda c: asyncio.run(c)  # noqa: E731
    return SimpleNamespace(s=s, store=store, portal=portal, wa=wa, reader=reader, svc=svc, run=run, tmp=tmp_path,
                           ev=lambda oid, **k: {"order_id": str(oid), "status": "confirmed", "seller_dealer_id": "23",
                                                "customer_name": "Kalra Motors", "odoo_so_name": "239061", **k},
                           tap=lambda who, bid: run(svc.on_message(who, bid, bid)),
                           say=lambda who, body: run(svc.on_message(who, body, None)),
                           reports=lambda: wa.to(BOSS))


def test_switch_off_does_nothing(t):
    t.s.picking_whatsapp = "off"
    t.run(t.svc.on_portal_event(t.ev(5051)))
    t.run(t.svc.sweep())
    assert t.portal.calls == [] and t.wa.sends == []
    assert t.tap(MANISH, "PICK_DONE 5051") is False


def test_other_branch_and_unknown_branch_ignored(t):
    t.run(t.svc.on_portal_event(t.ev(5052, seller_dealer_id="31")))
    t.run(t.svc.on_portal_event({"order_id": "5053", "status": "confirmed"}))
    assert [c[0] for c in t.portal.calls] == ["order"]  # only the read to tell 5053's branch
    assert t.wa.sends == [] and t.svc.status()["open"] == 0


def test_assign_sends_one_list_with_two_buttons(t):
    t.run(t.svc.on_portal_event(t.ev(5051)))
    assert len(t.portal.n("import")) == 1 and t.portal.n("assign")[0][2] == 11
    msgs = t.wa.to(MANISH, "buttons")
    assert len(t.wa.sends) == 1 and len(msgs) == 1
    m = msgs[0]
    assert [b["title"] for b in m["buttons"]] == ["✅ Picking complete", "⚠️ Short"]
    assert m["text"].startswith("📦 Picking — SO 239061 · Kalra Motors")
    assert "1. 82202M74LA3 — Door Latch FL · 1 pc · Bin A-12" in m["text"]
    assert "2. 41602M69R21 — Shocker FL · 2 pc · Bin C-03" in m["text"]
    assert t.svc.status()["jobs"][0]["delivered"] == "sent"


def test_same_event_twice_one_message(t):
    for _ in range(3):
        t.run(t.svc.on_portal_event(t.ev(5051)))
    t.run(t.svc.sweep())
    assert len(t.wa.sends) == 1 and len(t.portal.n("import")) == 1 and len(t.portal.n("assign")) == 1


def test_complete(t):
    t.run(t.svc.on_portal_event(t.ev(5051)))
    assert t.tap(MANISH, "PICK_DONE 5051") is True
    _, pid, picker, lines = t.portal.n("confirm")[0]
    assert pid == 900 and picker == 11
    assert lines == [{"line_id": 5001, "picked_qty": 1, "status": "ok"}, {"line_id": 5002, "picked_qty": 2, "status": "ok"}]
    assert [r["text"] for r in t.reports()] == ["✅ SO 239061 picked — Kalra Motors · 2 lines · by Manish"]
    assert "confirm ho gayi" in t.wa.to(MANISH, "text")[-1]["text"]
    t.tap(MANISH, "PICK_DONE 5051")  # a second tap
    assert len(t.portal.n("confirm")) == 1 and len(t.reports()) == 1
    assert t.svc.status()["picked"] == 1 and t.svc.status()["open"] == 0
    assert t.tap(RAHUL, "PICK_DONE 5051") is False  # not his


def test_short_with_free_text(t):
    t.run(t.svc.on_portal_event(t.ev(5060)))
    t.tap(MANISH, "PICK_SHORT 5060")
    assert t.wa.to(MANISH, "text")[-1]["text"] == "Kaunsa part kam hai aur kitne pieces? (jaise: 2 pc 41602M69R21)"
    assert t.portal.n("confirm") == []
    t.reader.fn = lambda job, text: {"intent": "short", "items": [{"line": None, "part_no": "41602m69r21", "short_by": 1}]}
    t.say(MANISH, "1 pc kam hai 41602M69R21")
    assert "41602M69R21" in t.reader.prompts[-1] and "1 pc kam hai" in t.reader.prompts[-1]
    lines = t.portal.n("confirm")[0][3]
    assert {"line_id": 5002, "picked_qty": 1, "status": "short"} in lines and {"line_id": 5001, "picked_qty": 1, "status": "ok"} in lines
    assert [r["text"] for r in t.reports()] == ["⚠️ SO 239061 short — 41602M69R21: 2 asked, 1 picked · by Manish"]
    assert t.svc.status()["short"] == 1 and t.svc.status()["open"] == 0


def test_short_by_line_number_then_quantity(t):
    t.run(t.svc.on_portal_event(t.ev(5061)))
    t.tap(MANISH, "PICK_SHORT 5061")
    answers = iter([{"intent": "short", "items": [{"line": 2}]}, {"intent": "short", "items": [{"line": 2, "short_by": 2}]}])
    t.reader.fn = lambda job, text: next(answers)
    t.say(MANISH, "line 2")
    assert t.portal.n("confirm") == [] and "41602M69R21 mein kitne pieces kam hain" in t.wa.to(MANISH, "text")[-1]["text"]
    t.say(MANISH, "2")
    assert "how many pieces of 41602M69R21 are missing" in t.reader.prompts[-1]
    assert {"line_id": 5002, "picked_qty": 0, "status": "short"} in t.portal.n("confirm")[0][3]
    assert "41602M69R21: 2 asked, 0 picked" in t.reports()[0]["text"]


def test_short_naming_no_part_asks_again(t):
    t.run(t.svc.on_portal_event(t.ev(5062)))
    t.tap(MANISH, "PICK_SHORT 5062")
    t.reader.fn = lambda job, text: {"intent": "short", "items": [{"part_no": "ZZZ99999", "short_by": 1}]}
    t.say(MANISH, "1 pc ZZZ99999 kam")
    assert t.portal.n("confirm") == [] and "Part samajh nahi aaya" in t.wa.to(MANISH, "text")[-1]["text"]
    assert t.svc.status()["open"] == 1


def test_no_model_nothing_guessed(t):
    t.run(t.svc.on_portal_event(t.ev(5063)))
    t.tap(MANISH, "PICK_SHORT 5063")
    t.say(MANISH, "2 pcs 41602M69R21 kam hai")
    assert t.portal.n("confirm") == [] and "Samajh nahi paya" in t.wa.to(MANISH, "text")[-1]["text"]
    assert t.svc.status()["open"] == 1


def test_restart_in_the_middle(t):
    t.portal.fails.add("assign")
    t.run(t.svc.on_portal_event(t.ev(5070)))
    assert len(t.portal.n("import")) == 1 and t.wa.sends == []
    saved = json.loads((t.tmp / "state.json").read_text(encoding="utf-8"))["picking"]["so:5070"]
    assert saved["picklist_id"] == 900 and saved["picker"]["user_id"] == 11 and saved["state"] == "generated"
    assert "HTTP" not in saved["last_error"] and "/warehouse" not in saved["last_error"]
    # a new process: the same file, a new service
    t.portal.fails.clear()
    svc2 = PickingService(t.s, Store(t.tmp / "state.json"), t.portal, t.wa, t.reader)
    t.run(svc2.sweep())
    assert len(t.portal.n("import")) == 1
    assert [c[2] for c in t.portal.n("assign")] == [11, 11]
    assert len(t.wa.to(MANISH, "buttons")) == 1 and len(t.wa.sends) == 1
    t.run(svc2.sweep())
    assert len(t.wa.sends) == 1


def test_refused_confirm_is_retried(t):
    t.run(t.svc.on_portal_event(t.ev(5071)))
    t.portal.fails.add("confirm")
    t.tap(MANISH, "PICK_DONE 5071")
    last = t.wa.to(MANISH, "text")[-1]["text"]
    assert "dobara" in last and "HTTP" not in last and "500" not in last
    assert t.svc.status()["open"] == 1 and t.reports() == []
    t.portal.fails.clear()
    t.run(t.svc.sweep())
    assert t.svc.status()["picked"] == 1 and len(t.reports()) == 1


def test_closed_chat_is_kept_not_sent(t):
    t.wa.closed.add(MANISH)
    t.run(t.svc.on_portal_event(t.ev(5072)))
    st = t.svc.status()
    assert st["kept_for_closed_chat"] == 1 and st["jobs"][0]["delivered"] == "kept — chat closed"
    t.say(MANISH, "hi")
    assert t.svc.status()["kept_for_closed_chat"] == 0


def test_round_robin_and_waiting(t):
    for oid in (5080, 5081, 5082):
        t.run(t.svc.on_portal_event(t.ev(oid)))
    assert len(t.wa.to(MANISH, "buttons")) == 1 and len(t.wa.to(RAHUL, "buttons")) == 1
    assert t.svc.status()["waiting_for_picker"] == 1 and len(t.wa.sends) == 2
    t.tap(MANISH, "PICK_DONE 5080")
    t.run(t.svc.sweep())
    assert len(t.wa.to(MANISH, "buttons")) == 2 and t.svc.status()["waiting_for_picker"] == 0


def test_nobody_to_tell(t):
    t.s.picking_report_to = ""
    t.run(t.svc.on_portal_event(t.ev(5090)))
    t.tap(MANISH, "PICK_DONE 5090")
    assert t.svc.status()["picked"] == 1 and t.reports() == []


def test_cancelled_closes_job(t):
    t.run(t.svc.on_portal_event(t.ev(5095)))
    t.run(t.svc.on_portal_event(t.ev(5095, status="cancelled")))
    assert t.svc.status()["open"] == 0 and "cancel ho gayi" in t.wa.to(MANISH, "text")[-1]["text"]


def test_learning_words_reach_the_prompt(t):
    Learning(t.tmp).teach("kam", "missing / short")
    assert '"kam" = missing / short' in Learning(t.tmp).block("2 pc kam hai")
    assert Learning(t.tmp).block("sab mil gaya") == ""


# ---------------------------------------------------------------- the HTTP side
def test_routes(t):
    t.s.portal_status_api_key = "k"
    t.s.whatsapp_verify_token = "v"
    with TestClient(create_app(service=t.svc, settings=t.s, sweep=False)) as c:
        assert c.get("/health").json() == {"ok": True, "picking": True}
        assert c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "v", "hub.challenge": "42"}).text == "42"
        assert c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "42"}).status_code == 403
        assert c.post("/api/portal/order-status", json=t.ev(5100)).status_code == 401
        assert c.post("/api/portal/order-status", json={"order_id": "x"}, headers={"x-api-key": "k"}).status_code == 400
        r = c.post("/api/portal/order-status", json=t.ev(5100), headers={"x-api-key": "k"})
        assert r.json() == {"ok": True, "results": [{"order_id": "5100", "accepted": True}]}
        assert len(t.wa.to(MANISH, "buttons")) == 1  # background task ran
        hook = {"entry": [{"changes": [{"value": {"messages": [{"from": MANISH, "id": "w1", "type": "interactive",
                                                                "interactive": {"type": "button_reply", "button_reply": {"id": "PICK_DONE 5100", "title": "✅ Picking complete"}}}]}}]}]}
        assert c.post("/webhook/whatsapp", json=hook).status_code == 200
        assert t.svc.status()["picked"] == 1
        st = c.get("/api/picking").json()
        assert st["picked"] == 1 and st["on"] is True


def test_webhook_signature(t):
    t.s.whatsapp_app_secret = "secret"
    with TestClient(create_app(service=t.svc, settings=t.s, sweep=False)) as c:
        assert c.post("/webhook/whatsapp", json={}, headers={"x-hub-signature-256": "sha256=bad"}).status_code == 401
