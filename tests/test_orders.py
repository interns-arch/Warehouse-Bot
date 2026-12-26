"""Order alerts: new orders of the branch to WhatsApp. The portal and WhatsApp are stubbed."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from app.config import Settings
from app.orders import IST, OrderWatcher, order_text
from app.store import Store

MGR = "919000094050"
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=IST)


def order(oid, branch=23, days=0.0, **k):
    return {"order_id": oid, "seller_dealer_id": branch, "status": "confirmed", "do_status": "confirmed", "tracker_status": "DO Confirmed",
            "odoo_so_name": f"S{oid}", "company_name": "Kalra Motors", "total_amount": 12340.5, "remarks": None,
            "order_date": (NOW - timedelta(days=days)).replace(tzinfo=None).isoformat(),
            "lines": [{"part_no": "82202M74LA3", "quantity": 1}, {"part_no": "41602M69R21", "quantity": 2}], **k}


class Portal:
    def __init__(self):
        self.rows: list[dict] = []  # newest first, as the portal gives them
        self.reads: list[tuple] = []

    async def orders(self, limit, skip):
        self.reads.append((limit, skip))
        return self.rows[skip:skip + limit]


class WA:
    def __init__(self):
        self.sent: list[tuple] = []
        self.down = False

    async def send_text(self, to, text):
        if self.down:
            raise RuntimeError("down")
        self.sent.append((to, text))
        return "id"


def make(tmp, **k):
    s = Settings(_env_file=None, data_dir=str(tmp), order_alerts="on", picking_manager=f"{MGR}:Owner", **k)
    portal, wa = Portal(), WA()
    return OrderWatcher(s, Store(tmp / "state.json"), portal, wa), portal, wa


def test_new_orders_found_behind_split_orders(tmp_path):
    """As live: 273 old splits with huge ids come first, whatever the date; the new orders are after them."""
    w, portal, wa = make(tmp_path)
    portal.rows = [order(578600000 - i, days=30, tracker_status="delivered") for i in range(273)] + \
                  [order(6116), order(6115, branch=1078)] + [order(6000 - i, days=8 + i / 40) for i in range(300)]
    assert asyncio.run(w.check(NOW)) == 1
    assert [t.split("\n")[0] for _, t in wa.sent] == ["🆕 *Order 6116* · SO S6116"] and wa.sent[0][0] == MGR
    assert asyncio.run(w.check(NOW)) == 0  # never twice
    assert len(portal.reads) == 4  # two pages a read: stops once ordinary orders are older than a week


def test_many_at_once_are_one_summary(tmp_path):
    w, portal, wa = make(tmp_path)
    portal.rows = [order(6000 + i, days=1) for i in range(10)] + [order(5001, days=2.4), order(5000, days=3)]
    assert asyncio.run(w.check(NOW)) == 11  # 23 Dec counts whatever the hour; 22 Dec is history
    assert len(wa.sent) == 1 and "11 orders" in wa.sent[0][1] and "S5001" in wa.sent[0][1] and "S5000" not in wa.sent[0][1]


def test_whatsapp_down_keeps_order_for_next_read(tmp_path):
    w, portal, wa = make(tmp_path)
    portal.rows = [order(2)]
    wa.down = True
    assert asyncio.run(w.check(NOW)) == 0
    wa.down = False
    assert asyncio.run(w.check(NOW)) == 1 and "Order 2" in wa.sent[0][1]


def test_off_and_no_recipient(tmp_path):
    w, portal, wa = make(tmp_path)
    portal.rows = [order(1)]
    w.s.order_alerts = "off"
    assert asyncio.run(w.check(NOW)) == 0 and portal.reads == []
    w.s.order_alerts, w.s.picking_manager = "on", ""
    assert asyncio.run(w.check(NOW)) == 0
    w.s.picking_manager = f"{MGR}:Owner"
    assert asyncio.run(w.check(NOW)) == 1  # not marked while nobody could be told


def test_message_text():
    t = order_text(order(578600003, order_date="2026-12-20T10:55:00"))
    assert "Kalra Motors" in t and "₹12,340" in t and "1. 82202M74LA3 × 1" in t and "2. 41602M69R21 × 2" in t
    assert "2 parts · status: confirmed · DO Confirmed" in t and "20 Dec 10:55 AM" in t  # the portal's time is India time already


def picking_setup(tmp_path, n_pickers=1):
    from app.picking import PickingService
    from tests.test_picking import FakePortal, FakeReader, FakeTransport

    class P(FakePortal, Portal):
        def __init__(self):
            FakePortal.__init__(self)
            Portal.__init__(self)

        async def pickers(self):
            return [{"user_id": 1665 + i, "name": f"Anil{i}", "status": "active"} for i in range(n_pickers)]

    s = Settings(_env_file=None, data_dir=str(tmp_path), order_alerts="on", picking_whatsapp="on", picker_choice="manager",
                 picking_manager=f"{MGR}:Owner")
    store, portal, wa = Store(tmp_path / "state.json"), P(), FakeTransport()
    svc = PickingService(s, store, portal, wa, FakeReader())
    return OrderWatcher(s, store, portal, wa, svc), svc, portal, wa


def test_new_order_to_picker_choice_to_confirm(tmp_path):
    """Portal order -> message and choice; no portal write until chosen; then picklist, assign, list, confirm."""
    w, svc, portal, wa = picking_setup(tmp_path)
    run = asyncio.run
    portal.rows = [order(3, tracker_status="packed"), order(2)]
    assert run(w.check(NOW)) == 2
    assert portal.n("import") == portal.n("assign") == []  # nothing written before the choice
    [ask] = wa.to(MGR, "buttons")  # order 3 is packed already: told, not asked
    assert ask["buttons"][0]["id"] == "ASSIGN 2 1665"
    assert "Order 2" in wa.to(MGR, "text")[0]["text"] and "packed" in wa.to(MGR, "text")[1]["text"]
    assert run(w.check(NOW)) == 0
    run(svc.on_message(MGR, "Anil0", "ASSIGN 2 1665"))
    assert [c[0] for c in portal.calls if c[0] != "order"] == ["import", "assign", "read"]
    assert "Bin A-12" in wa.to(MGR, "buttons")[-1]["text"]  # no number for Anil: his list comes to the manager
    run(svc.on_message(MGR, "", "PICK_DONE 2"))
    assert len(portal.n("confirm")) == 1 and svc.job("2")["state"] == "picked"


def test_unallocated_is_told_then_asked_when_confirmed(tmp_path):
    w, svc, portal, wa = picking_setup(tmp_path)
    portal.rows = [order(2, status="Unallocated", tracker_status="pending")]
    asyncio.run(w.check(NOW))
    assert len(wa.to(MGR, "text")) == 1 and wa.to(MGR, "buttons") == []
    portal.rows = [order(2, days=5)]  # confirmed days later
    asyncio.run(w.check(NOW))
    assert len(wa.to(MGR, "buttons")) == 1


def test_choice_closed_when_portal_moves_on(tmp_path):
    w, svc, portal, wa = picking_setup(tmp_path)
    portal.rows = [order(2)]
    asyncio.run(w.check(NOW))
    portal.rows = [order(2, tracker_status="packed")]
    asyncio.run(w.check(NOW))
    assert svc.job("2")["state"] == "cancelled"
    asyncio.run(svc.on_message(MGR, "", "ASSIGN 2 1665"))  # a late vote
    assert portal.n("import") == []


def test_order_picked_on_the_portal_is_not_asked_nor_made_again(tmp_path):
    """As live: the list says DO Confirmed with no picker; only the order itself names the picker."""
    w, svc, portal, wa = picking_setup(tmp_path)
    taken = {}

    async def one(order_id):
        return {"order_id": order_id, "picker_id": taken.get(str(order_id)), "tracker_status": "DO Confirmed"}

    portal.order = one
    taken["2"] = 1665
    portal.rows = [order(4), order(3), order(2)]
    asyncio.run(w.check(NOW))
    assert svc.job("2") is None and svc.job("3") and svc.job("4")
    taken["3"] = taken["4"] = 1665
    asyncio.run(svc.on_message(MGR, "", "ASSIGN 3 1665"))  # taken on the portal since the last read
    assert portal.n("import") == [] and svc.job("3")["state"] == "cancelled"
    asyncio.run(w.check(NOW))
    assert svc.job("4")["state"] == "cancelled" and "Anil0 ke paas" in wa.to(MGR, "text")[-1]["text"]


def test_a_backlog_is_asked_five_at_a_time(tmp_path):
    w, svc, portal, wa = picking_setup(tmp_path, 20)
    portal.rows = [order(20 - i) for i in range(12)]
    got = [asyncio.run(w.check(NOW)) for _ in range(4)]
    assert got == [5, 5, 2, 0] and len(wa.to(MGR, "buttons")) == 12


def test_unclear_import_is_never_repeated(tmp_path):
    from app.picking import PickingService
    from tests.test_picking import FakePortal, FakeReader, FakeTransport

    class P(FakePortal):
        async def import_picklist(self, order_id, odoo, picker_id=None):
            self.calls.append(("import", order_id))
            return None, None  # taken, but no picklist id in the answer

        async def pickers(self):
            return [{"user_id": 1665, "name": "Anil", "status": "active"}]

    s = Settings(_env_file=None, data_dir=str(tmp_path), picking_whatsapp="on", picker_choice="manager", picking_manager=f"{MGR}:Owner")
    portal, wa = P(), FakeTransport()
    svc = PickingService(s, Store(tmp_path / "state.json"), portal, wa, FakeReader())
    asyncio.run(svc.begin({"order_id": "2", "seller_dealer_id": "23", "summary": "Order 2"}))
    asyncio.run(svc.on_message(MGR, "", "ASSIGN 2 1665"))
    asyncio.run(svc.sweep())
    asyncio.run(svc.sweep())
    assert len(portal.n("import")) == 1
    assert "portal par check" in wa.to(MGR, "text")[-1]["text"]


def test_import_sends_the_picker(tmp_path):
    from app.portal import WarehousePortal
    p, got = WarehousePortal(Settings(_env_file=None, data_dir=str(tmp_path))), []

    async def call(method, path, body=None, **k):
        got.append((method, path, body))
        return {"picklist_id": 9, "order_id": 2}

    p._call = call
    assert asyncio.run(p.import_picklist("2", "S2", 1665)) == (9, 2)
    assert got == [("POST", "/warehouse/picklists/import-odoo", {"order_id": 2, "odoo_so_name": "S2", "user_id": 1665})]


def test_only_listed_pickers_are_offered(tmp_path):
    w, svc, portal, wa = picking_setup(tmp_path, 20)
    svc.s.picker_choice_ids = "1670, 1666, 9999"  # 9999 is not on the portal
    portal.rows = [order(2)]
    asyncio.run(w.check(NOW))
    ids = lambda: [b["id"] for b in wa.to(MGR, "buttons")[-1]["buttons"]]  # noqa: E731
    assert ids() == ["ASSIGN 2 1670", "ASSIGN 2 1666"]
    asyncio.run(svc.on_message(MGR, "", "ASSIGN 2 1665"))  # from an older poll
    assert portal.n("import") == [] and svc.job("2")["picker"] is None
    assert len(wa.to(MGR, "buttons")) == 2 and ids() == ["ASSIGN 2 1670", "ASSIGN 2 1666"]
    asyncio.run(svc.on_message(MGR, "", "ASSIGN 2 1666"))
    assert svc.job("2")["picker"]["user_id"] == 1666
