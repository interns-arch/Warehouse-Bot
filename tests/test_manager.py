"""PICKER_CHOICE=manager: every new order goes to the manager with the free pickers; the one chosen gets the list.
Portal, WhatsApp and the model are stubbed, as in test_picking."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.config import Settings
from app.openwa import OpenWATransport
from app.picking import PickingService
from app.store import Store
from tests.test_picking import BOSS, MANISH, RAHUL, FakePortal, FakeReader, FakeTransport

MGR = "919000094050"


@pytest.fixture
def m(tmp_path):
    s = Settings(_env_file=None, picking_whatsapp="on", picking_branch_id=23, data_dir=str(tmp_path),
                 picker_numbers=f"11:{MANISH}:Manish,12:9000094002:Rahul Bhandari", picking_report_to=f"{BOSS}:Boss",
                 picker_choice="manager", picking_manager=f"{MGR}:Owner", gemini_api_key="", whatsapp_token="")
    portal, wa = FakePortal(), FakeTransport()
    svc = PickingService(s, Store(tmp_path / "state.json"), portal, wa, FakeReader())
    run = lambda c: asyncio.run(c)  # noqa: E731
    ev = lambda oid: {"order_id": str(oid), "status": "confirmed", "seller_dealer_id": "23", "customer_name": "Kalra Motors", "odoo_so_name": str(oid)}  # noqa: E731
    return SimpleNamespace(s=s, portal=portal, wa=wa, svc=svc, run=run, ev=ev,
                           tap=lambda who, bid: run(svc.on_message(who, bid, bid)))


def test_new_order_goes_to_manager_with_parts_and_pickers(m):
    async def one(order_id):
        return {"order_id": order_id, "picker_id": None, "lines": [{"part_no": "82202M74LA3", "quantity": 1}]}

    m.portal.order = one
    m.run(m.svc.on_portal_event(m.ev(5051)))
    job = m.svc.job("5051")
    assert job["state"] == "choosing" and job["picker"] is None
    assert m.portal.n("import") == m.portal.n("assign") == [] and m.wa.to(MANISH) == []  # nobody given it yet
    summary = m.wa.to(MGR, "text")[0]["text"]
    assert "SO 5051" in summary and "82202M74LA3" in summary  # bins come with the picklist, after the choice
    [ask] = m.wa.to(MGR, "buttons")
    assert [b["title"] for b in ask["buttons"]] == ["Manish", "Rahul Bhandari"]
    assert ask["buttons"][1]["id"] == "ASSIGN 5051 12"
    assert m.svc.status()["waiting_for_manager"] == 1


def test_manager_choice_assigns_and_sends_picker_the_list(m):
    m.run(m.svc.on_portal_event(m.ev(5051)))
    assert m.tap(MGR, "ASSIGN 5051 12") is True
    job = m.svc.job("5051")
    assert job["picker"]["name"] == "Rahul Bhandari" and job["state"] == "sent"
    assert m.portal.n("assign")[0][2] == 12
    [lst] = m.wa.to(RAHUL, "buttons")
    assert "Bin A-12" in lst["text"] and [b["id"] for b in lst["buttons"]] == ["PICK_DONE 5051", "PICK_SHORT 5051"]
    assert "Rahul Bhandari ko list bhej di" in m.wa.to(MGR, "text")[-1]["text"]
    # the picker finishes as before
    assert m.tap(RAHUL, "PICK_DONE 5051") is True
    assert m.svc.job("5051")["state"] == "picked"


def test_only_manager_can_choose_and_only_once(m):
    m.run(m.svc.on_portal_event(m.ev(5051)))
    assert m.tap(MANISH, "ASSIGN 5051 11") is False  # a picker cannot give himself the order
    assert m.svc.job("5051")["picker"] is None
    m.tap(MGR, "ASSIGN 5051 11")
    m.tap(MGR, "ASSIGN 5051 12")
    assert m.svc.job("5051")["picker"]["name"] == "Manish"
    assert "pehle hi Manish" in m.wa.to(MGR, "text")[-1]["text"]
    assert len(m.portal.n("assign")) == 1


def test_busy_pickers_not_offered_and_all_busy_waits(m):
    m.run(m.svc.on_portal_event(m.ev(5051)))
    m.tap(MGR, "ASSIGN 5051 11")
    m.run(m.svc.on_portal_event(m.ev(5052)))
    assert [b["title"] for b in m.wa.to(MGR, "buttons")[-1]["buttons"]] == ["Rahul Bhandari"]
    m.tap(MGR, "ASSIGN 5052 12")
    m.run(m.svc.on_portal_event(m.ev(5053)))
    assert m.svc.job("5053")["state"] == "waiting"
    assert "sab pickers busy" in m.wa.to(MGR, "text")[-1]["text"]
    m.tap(MANISH, "PICK_DONE 5051")  # Manish is free again
    m.run(m.svc.sweep())
    assert m.svc.job("5053")["state"] == "choosing"
    assert [b["title"] for b in m.wa.to(MGR, "buttons")[-1]["buttons"]] == ["Manish"]


def test_choosing_a_busy_picker_asks_again(m):
    m.run(m.svc.on_portal_event(m.ev(5051)))
    m.run(m.svc.on_portal_event(m.ev(5052)))
    m.tap(MGR, "ASSIGN 5051 11")
    m.tap(MGR, "ASSIGN 5052 11")  # the old poll still offered Manish
    assert m.svc.job("5052")["picker"] is None
    assert "Manish ke paas abhi ek order khula hai" in " ".join(x["text"] for x in m.wa.to(MGR, "text"))
    assert [b["title"] for b in m.wa.to(MGR, "buttons")[-1]["buttons"]] == ["Rahul Bhandari"]


def test_auto_mode_unchanged(m):
    m.s.picker_choice = "auto"
    m.run(m.svc.on_portal_event(m.ev(5051)))
    assert m.wa.to(MGR) == [] and m.svc.job("5051")["picker"]["name"] == "Manish"


def test_openwa_keeps_each_poll_apart(tmp_path):
    """Two orders waiting: a vote on the first poll chooses for the first order, not the newest."""
    n = {"i": 0}

    def api(req: httpx.Request):
        n["i"] += 1
        return httpx.Response(201, json={"messageId": f"true_{MGR}@c.us_POLL{n['i']}"})

    s = Settings(_env_file=None, whatsapp_provider="openwa", openwa_url="http://o.test", openwa_api_key="k", openwa_session_id="s",
                 data_dir=str(tmp_path))
    wa = OpenWATransport(s, Store(tmp_path / "st.json"), httpx.AsyncClient(base_url="http://o.test", transport=httpx.MockTransport(api)))
    run = asyncio.run
    b1 = [{"id": "ASSIGN 1 11", "title": "Manish"}, {"id": "ASSIGN 1 12", "title": "Rahul"}]
    b2 = [{"id": "ASSIGN 2 11", "title": "Manish"}, {"id": "ASSIGN 2 12", "title": "Rahul"}]
    first = run(wa.send_buttons(MGR, "SO 1?", b1))
    run(wa.send_buttons(MGR, "SO 2?", b2))
    vote = lambda pid, opt: {"event": "poll.vote", "data": {"chatId": "x@lid", "voterId": f"{MGR}@c.us", "selectedOptions": [opt],  # noqa: E731
                                                            "pollMessageId": pid}}
    # the vote names the poll by its chat's privacy id: the same message key still finds it
    [msg] = run(wa.parse(vote(first.replace(f"{MGR}@c.us", "254622874751179@lid"), "Rahul")))
    assert msg.button_id == "ASSIGN 1 12"
    # the second poll is still open; the first is used up
    assert run(wa.parse(vote(first, "Manish"))) == []  # a changed vote on the answered poll: ignored, never order 2
    # a vote whose id shape is unknown falls back only to the single open poll offering that option
    [msg] = run(wa.parse(vote("some-other-id-shape", "Manish")))
    assert msg.button_id == "ASSIGN 2 11"
    assert json.dumps(wa.prompts.get(MGR)).count("ASSIGN 1") == 0


class PortalWithPickers(FakePortal):
    """The portal's /warehouse/picker: ids and names only, no phones (as live)."""
    def __init__(self, n=14):
        super().__init__()
        self.rows = [{"user_id": 11, "name": "Manish", "status": "active"}, {"user_id": 12, "name": "Rahul Bhandari", "status": "active"}] + \
                    [{"user_id": 100 + i, "name": f"P{i}", "status": "active"} for i in range(n - 2)] + \
                    [{"user_id": 999, "name": "Gone", "status": "inactive"}]

    async def pickers(self):
        self.calls.append(("pickers",))
        return list(self.rows)


@pytest.fixture
def mp(m):
    m.portal = PortalWithPickers()
    m.svc.portal = m.portal
    return m


def test_choices_come_from_portal_list_paged(mp):
    mp.run(mp.svc.on_portal_event(mp.ev(5051)))
    [ask] = mp.wa.to(MGR, "buttons")
    titles = [b["title"] for b in ask["buttons"]]
    assert len(titles) == 12 and titles[0] == "Manish" and titles[2] == "P0 📵"  # no number for P0
    assert titles[-1].startswith("➡️ Aur pickers (2/2)") and "Gone" not in " ".join(titles)
    assert mp.tap(MGR, ask["buttons"][-1]["id"]) is True  # next page
    nxt = mp.wa.to(MGR, "buttons")[-1]
    assert [b["title"] for b in nxt["buttons"]][:3] == ["P9 📵", "P10 📵", "P11 📵"]
    assert len(mp.wa.to(MGR, "text")) == 1  # the order summary is not sent again
    assert len(mp.portal.n("pickers")) == 1  # the portal list is read once, then kept


def test_picker_with_number_gets_list(mp):
    mp.run(mp.svc.on_portal_event(mp.ev(5051)))
    mp.tap(MGR, "ASSIGN 5051 12")
    assert mp.portal.n("assign")[0][2] == 12 and len(mp.wa.to(RAHUL, "buttons")) == 1


def test_picker_without_number_list_goes_to_manager(mp):
    mp.run(mp.svc.on_portal_event(mp.ev(5051)))
    mp.tap(MGR, "ASSIGN 5051 100")
    job = mp.svc.job("5051")
    assert mp.portal.n("assign")[0][2] == 100  # assigned to P0 on the portal
    assert job["picker"]["name"] == "P0" and job["picker"]["via_manager"] is True
    assert any("ka WhatsApp number set nahi" in x["text"] for x in mp.wa.to(MGR, "text"))
    assert [b["id"] for b in mp.wa.to(MGR, "buttons")[-1]["buttons"]] == ["PICK_DONE 5051", "PICK_SHORT 5051"]
    # the manager answers for P0
    assert mp.tap(MGR, "PICK_DONE 5051") is True and mp.svc.job("5051")["state"] == "picked"


def test_busy_is_by_portal_id(mp):
    mp.run(mp.svc.on_portal_event(mp.ev(5051)))
    mp.tap(MGR, "ASSIGN 5051 100")
    mp.run(mp.svc.on_portal_event(mp.ev(5052)))
    titles = [b["title"] for b in mp.wa.to(MGR, "buttons")[-1]["buttons"]]
    assert "P0 📵" not in titles and "P1 📵" in titles
