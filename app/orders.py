"""ORDER ALERTS — every new order of the branch to WhatsApp, and the picker choice when it is ready (ORDER_ALERTS=on).

The portal is read every ORDER_ALERTS_SECONDS (GET /orders/). It lists by ORDER ID, not by date: a split order's id is
its parent's times 100000, so splits fill the first pages for good and a new order comes after them. So pages are read
until the ordinary ids, which do run by date, are older than READ_DAYS, and orders are chosen by date.

Each order of PICKING_BRANCH_ID is told once to ORDER_ALERTS_TO (else PICKING_MANAGER). With PICKING_WHATSAPP=on and
PICKER_CHOICE=manager, one that is ready to pick goes to picking.begin: the same message, then the pickers to choose
from. One that is not ready yet (Unallocated, Allocated) is asked for when the portal confirms it. If the portal moves
an order on while its choice is open, that choice is closed.

Reading is all this does on the portal: it is written to only after the manager chooses.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Settings
from .safetext import plain
from .store import Store

log = logging.getLogger("orders")

PAGE = 200
MAX_PAGES = 10
SPLIT_ID = 10_000_000  # ids from here up are split orders (parent id * 100000 + n)
READ_DAYS = 7  # orders read, so one told while unallocated is still asked for when it is confirmed
NEW_DAYS = 2  # today and this many days before it; an older order never told is history
MAX_ASK = 5  # picker choices sent per read; the rest go on the next ones
MAX_SINGLE = 3  # more news than this at once goes as one summary
KEEP_SEEN = 5000
IST = timezone(timedelta(hours=5, minutes=30))
READY = {"", "pending", "do confirmed"}  # tracker_status before anybody works on the order


def low(o: dict, k: str) -> str:
    return str(o.get(k) or "").strip().lower()


def to_pick(o: dict) -> bool:
    """Confirmed, its delivery order confirmed, an SO made, and nobody working on it yet."""
    return low(o, "status") == "confirmed" and low(o, "do_status") == "confirmed" and low(o, "tracker_status") in READY \
        and bool(o.get("odoo_so_name")) and not o.get("picker_id") and not o.get("is_closed")


def not_ready_yet(o: dict) -> bool:
    return not to_pick(o) and not o.get("picker_id") and low(o, "tracker_status") in READY and low(o, "status") not in {"cancelled", "returned", "completed"}


def stage(o: dict) -> str:
    """Where the order stands, in the portal's own word."""
    if o.get("picker_id") and low(o, "tracker_status") in READY:
        return "picker assigned"
    return str((o.get("status") if not_ready_yet(o) else o.get("tracker_status")) or o.get("status") or "").replace("_", " ")


def placed(o: dict) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(o.get("order_date")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=IST)).astimezone(IST)


def when(v: Any) -> str:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=IST)  # the portal's times carry no zone and are India time (orders 9:00 to 23:59)
        return d.astimezone(IST).strftime("%d %b %I:%M %p")
    except (TypeError, ValueError):
        return ""


def money(v: Any) -> str:
    try:
        return f"₹{float(v):,.0f}"
    except (TypeError, ValueError):
        return ""


def order_text(o: dict) -> str:
    lines = [l for l in (o.get("lines") or []) if isinstance(l, dict)]
    head = f"🆕 *Order {o.get('order_id')}*" + (f" · SO {o['odoo_so_name']}" if o.get("odoo_so_name") else "")
    meta = " · ".join(x for x in [str(o.get("company_name") or "").strip(), when(o.get("order_date")), money(o.get("total_amount"))] if x)
    rows = [f"{i + 1}. {l.get('part_no') or '?'} × {l.get('quantity') if l.get('quantity') is not None else '?'}" for i, l in enumerate(lines[:60])]
    if len(lines) > 60:
        rows.append(f"…aur {len(lines) - 60} parts")
    tail = f"{len(lines)} part{'' if len(lines) == 1 else 's'} · status: {o.get('status') or '?'}"
    if o.get("tracker_status"):
        tail += f" · {str(o['tracker_status']).replace('_', ' ')}"
    if o.get("remarks"):
        tail += f"\nRemarks: {str(o['remarks'])[:200]}"
    return "\n".join([head, *([meta] if meta else []), "", *rows, "", tail])


def summary_text(orders: list[dict]) -> list[str]:
    """Many orders at once, a line each, in messages of at most 40."""
    rows = ["• " + " · ".join(x for x in [f"SO {o['odoo_so_name']}" if o.get("odoo_so_name") else f"Order {o.get('order_id')}",
                                          str(o.get("company_name") or "").strip()[:30], when(o.get("order_date")), stage(o)] if x)
            for o in orders]
    return [f"📋 *{len(orders)} orders*" + (f" ({i // 40 + 1})" if len(rows) > 40 else "") + "\n" + "\n".join(rows[i:i + 40])
            for i in range(0, len(rows), 40)]


class OrderWatcher:
    def __init__(self, settings: Settings, store: Store, portal: Any, transport: Any, picking: Any = None):
        self.s = settings
        self.picking = picking  # PickingService: with PICKER_CHOICE=manager a ready order also asks who picks it
        self.portal = portal
        self.wa = transport
        self.seen = store.slot("orders.seen")  # "ids": told; "waiting": told before they were ready to pick

    @property
    def on(self) -> bool:
        return self.s.order_alerts_on

    @property
    def asks(self) -> bool:
        return bool(self.picking and self.picking.on and self.s.manager_chooses and self.s.managers)

    def _ids(self, key: str = "ids") -> list[str]:
        return (self.seen.get(key) or {}).get("list", [])

    def _mark(self, ids: list[str], key: str = "ids") -> None:
        have = self._ids(key)
        new = [i for i in ids if i not in have]
        if new:
            self.seen.set(key, {"list": (have + new)[-KEEP_SEEN:]})

    async def recent(self, now: datetime) -> list[dict]:
        """The branch's orders of the last READ_DAYS, oldest first."""
        since = now - timedelta(days=READ_DAYS)
        out: dict[str, dict] = {}
        for page in range(MAX_PAGES):
            rows = await self.portal.orders(PAGE, page * PAGE)
            for o in rows:
                d = placed(o)
                if o.get("order_id") and d and d >= since and str(o.get("seller_dealer_id") or "") == str(self.s.picking_branch_id):
                    out[str(o["order_id"])] = o
            plain_dates = [placed(o) for o in rows if int(o.get("order_id") or 0) < SPLIT_ID]
            if len(rows) < PAGE or any(d and d < since for d in plain_dates):
                break
        else:
            log.warning("order alerts: %d pages read and older orders not reached — some may be missed", MAX_PAGES)
        return sorted(out.values(), key=lambda o: placed(o) or now)

    def plan(self, rows: list[dict], now: datetime) -> tuple[list[dict], list[dict]]:
        """-> (orders to ask a picker for, orders only to tell). Nothing is sent or saved here."""
        seen, waiting = set(self._ids()), set(self._ids("waiting"))
        first_day = (now.astimezone(IST) - timedelta(days=NEW_DAYS)).date()
        fresh = {str(o["order_id"]) for o in rows if (placed(o) or now).date() >= first_day}
        ask = [o for o in rows if self.asks and to_pick(o) and (str(o["order_id"]) in fresh or str(o["order_id"]) in waiting)
               and not self.picking.job(o["order_id"])]
        news = [o for o in rows if str(o["order_id"]) in fresh and str(o["order_id"]) not in seen and not (self.asks and to_pick(o))]
        return ask, news

    async def fill_pickers(self, rows: list[dict], now: datetime) -> list[dict]:
        """The order LIST always leaves picker_id empty, so an order somebody has already picked can look ready. The order
        itself tells: read for each one about to be asked for or still being asked. One that cannot be read waits."""
        ready = {str(o["order_id"]) for o in self.plan(rows, now)[0]} | {
            str(o["order_id"]) for o in rows if to_pick(o) and (self.picking.job(o["order_id"]) or {}).get("state") in {"new", "choosing"}}
        kept = []
        for o in rows:
            if str(o["order_id"]) in ready:
                try:
                    d = await self.portal.order(o["order_id"])
                except Exception as e:  # noqa: BLE001
                    log.warning("order %s: not read, asked for later: %s", o["order_id"], plain(e))
                    continue
                o = {**o, **{k: d[k] for k in ("picker_id", "tracker_status", "status", "do_status") if k in d}}
            kept.append(o)
        return kept

    async def _tell(self, text: str) -> bool:
        ok = False
        for t in self.s.alert_numbers:
            try:
                await self.wa.send_text(t, text)
                ok = True
            except Exception as e:  # noqa: BLE001
                log.warning("alert to …%s not sent: %s", t[-4:], plain(e))
        return ok

    async def check(self, now: datetime | None = None) -> int:
        """One read of the portal. -> orders told or asked for."""
        if not self.on:
            return 0
        if not self.s.alert_numbers:
            log.info("ORDER_ALERTS_TO and PICKING_MANAGER are empty — nobody to send to")
            return 0
        now = now or datetime.now(IST)
        rows = await self.recent(now)
        if self.asks:
            rows = await self.fill_pickers(rows, now)
            for o in rows:
                if not to_pick(o) and self.picking.job(o["order_id"]):
                    await self.picking.moved_on(str(o["order_id"]), await self.picking.held_by(o["picker_id"]) if o.get("picker_id") else stage(o))
        ask, news = self.plan(rows, now)
        done = 0
        for o in ask[:MAX_ASK]:
            await self.picking.begin({"order_id": str(o["order_id"]), "seller_dealer_id": o.get("seller_dealer_id"),
                                      "odoo_so_name": o.get("odoo_so_name"), "customer_name": o.get("company_name"), "summary": order_text(o)})
            self._mark([str(o["order_id"])])  # the job is saved: a message that did not go is tried again by the sweep
            done += 1
        texts = [(news, summary_text(news))] if len(news) > MAX_SINGLE else [([o], [order_text(o)]) for o in news]
        for batch, parts in texts:
            if not all([await self._tell(t) for t in parts]):
                break  # WhatsApp is down: these go on the next read
            self._mark([str(o["order_id"]) for o in batch])
            self._mark([str(o["order_id"]) for o in batch if not_ready_yet(o)], "waiting")
            done += len(batch)
        if done:
            log.info("order alerts: %d order(s) told or asked for", done)
        return done
