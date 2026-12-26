"""PICKING OVER WHATSAPP — THE BIJWASAN WAREHOUSE ONLY (Dealer Portal branch 23).

An order confirmed at Bijwasan -> the picklist is made on the portal, given to a picker, and the picker gets one
WhatsApp message with the parts and two buttons: "✅ Picking complete" and "⚠️ Short".
  Complete: the picklist is confirmed with every line in full; PICKING_REPORT_TO is told.
  Short:    he is asked which part and how many pieces; his words are read by the model (reader.py) — no pattern reads
            them — and the picklist is confirmed with that line's picked_qty lowered and material_status "short".

OFF unless PICKING_WHATSAPP=on. Off: nothing is read, made, assigned or sent.

A JOB CLOSES ONLY WHEN IT IS DONE (picked, short, cancelled) — never on a timeout. Every step is saved before the next,
so a restart in the middle carries on; the sweep finishes what a failed step left. One job per portal order: the same
event twice sends once.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from .config import Settings, norm_phone
from .orders import order_text
from .portal import PortalError
from .reader import Reader
from .safetext import plain
from .store import Store
from .whatsapp import Transport, is_held

log = logging.getLogger("picking")

OPEN = {"new", "generated", "waiting", "choosing", "assigned", "sent", "asking"}
DAY_S = 24 * 60 * 60
PICKER_LIST_S = 10 * 60  # the portal's picker list is read again after this
PER_POLL = 11  # a poll holds 12 options: 11 pickers and "Aur pickers"
ASK_SHORT = "Kaunsa part kam hai aur kitne pieces? (jaise: 2 pc 41602M69R21)"
NOT_THROUGH = "Confirm abhi nahi ho paya — thodi der mein khud dobara karunga."
TAP_HINT = "Picking complete ya Short — button dabao."
TAP_HINT_POLL = "Picking complete ya Short — poll mein chuno, ya 1 / 2 likho."


def ten(p: Any) -> str:
    return "".join(ch for ch in str(p or "") if ch.isdigit())[-10:]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def is_open(j: dict | None) -> bool:
    return bool(j) and j.get("state") in OPEN


def norm_part(s: Any) -> str:
    return "".join(ch for ch in str(s or "").upper() if ch.isalnum())


def done_report(j: dict) -> str:
    n = len(j["lines"])
    return f"✅ SO {j['so']} picked — {j.get('customer') or 'customer'} · {n} line{'' if n == 1 else 's'} · by {j['picker']['name']}"


def short_report(j: dict) -> str:
    parts = [f"{l['part_no']}: {l['qty']} asked, {l['picked_qty']} picked" for l in j["lines"] if l.get("status") == "short"]
    return f"⚠️ SO {j['so']} short — {'; '.join(parts)} · by {j['picker']['name']}"


def list_text(j: dict) -> tuple[str, list[str]]:
    rows = [f"{i + 1}. {l['part_no'] or '?'}{' — ' + l['name'][:40] if l['name'] else ''} · {l['qty']} pc{' · Bin ' + l['bin'] if l.get('bin') else ''}"
            for i, l in enumerate(j["lines"])]
    return f"📦 Picking — SO {j['so']}{' · ' + j['customer'] if j.get('customer') else ''}", rows


def resolve(job: dict, items: list[dict]) -> tuple[list[tuple[dict, int]], list[dict], int]:
    """What the model named, matched to the job's own lines. This checks the answer against the list; it reads nothing.
    -> (found [(line, picked_qty)], lines whose quantity is still unknown, how many named no line)"""
    found, need, lost = [], [], 0
    for it in items or []:
        line = None
        try:
            n = int(it.get("line")) if it.get("line") is not None else None
        except (TypeError, ValueError):
            n = None
        if n is not None and 1 <= n <= len(job["lines"]):
            line = job["lines"][n - 1]
        if line is None and it.get("part_no"):
            w = norm_part(it["part_no"])
            line = next((l for l in job["lines"] if norm_part(l["part_no"]) == w), None)
            if line is None and len(w) >= 5:
                near = [l for l in job["lines"] if w in norm_part(l["part_no"]) or norm_part(l["part_no"]) in w]
                line = near[0] if len(near) == 1 else None
        if line is None:
            lost += 1
            continue
        picked = None
        for key, f in (("picked", lambda v: v), ("short_by", lambda v: line["qty"] - v)):
            v = it.get(key)
            if v not in (None, ""):
                try:
                    picked = f(float(v))
                    break
                except (TypeError, ValueError):
                    pass
        if picked is None:
            need.append(line)
            continue
        found.append((line, max(0, min(line["qty"], round(picked)))))
    return found, need, lost


class PickingService:
    def __init__(self, settings: Settings, store: Store, portal: Any, transport: Transport, reader: Reader):
        self.s = settings
        self.portal = portal
        self.wa = transport
        self.reader = reader
        self.jobs = store.slot("picking")
        self.meta = store.slot("picking.meta")
        self.not_mine = store.slot("picking.notmine")  # order id -> {"t"}: another branch's, not asked again for a day
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ---------------------------------------------------------------- basics
    @property
    def on(self) -> bool:
        return self.s.picking_on

    @property
    def tap_hint(self) -> str:
        return TAP_HINT_POLL if self.s.use_openwa else TAP_HINT

    def job(self, order_id: Any) -> dict | None:
        return self.jobs.get(f"so:{order_id}")

    def save(self, job: dict) -> dict:
        job["updated"] = now_iso()
        self.jobs.set(f"so:{job['order_id']}", job)
        return job

    def all_jobs(self) -> list[dict]:
        return [j for j in self.jobs.values() if j and j.get("order_id") is not None]

    def picker_of(self, phone: str):
        return next((p for p in self.s.pickers if ten(p.phone) == ten(phone)), None)

    def open_job_for(self, phone: str) -> dict | None:
        """The open job a phone's words are about. A manager answering for pickers with no number can hold several:
        the one asking "which part is short" comes first."""
        mine = [j for j in self.all_jobs() if is_open(j) and j.get("picker") and ten(j["picker"]["phone"]) == ten(phone)]
        return next((j for j in mine if j["state"] == "asking"), None) or (mine[0] if mine else None)

    def next_picker(self) -> dict | None:
        """Round-robin over PICKER_NUMBERS, skipping anyone with an open job. Nobody free: None (the job waits)."""
        pickers = self.s.pickers
        if not pickers:
            return None
        busy = {ten(j["picker"]["phone"]) for j in self.all_jobs() if is_open(j) and j.get("picker")}
        last = int((self.meta.get("rr") or {}).get("last", -1))
        for i in range(1, len(pickers) + 1):
            idx = (last + i) % len(pickers)
            if ten(pickers[idx].phone) not in busy:
                self.meta.set("rr", {"last": idx})
                p = pickers[idx]
                return {"user_id": p.user_id, "phone": norm_phone(p.phone), "name": p.name}
        return None

    async def say(self, to: str, text: str) -> Any:
        return await self.wa.send_text(to, text)

    async def report(self, job: dict, kind: str, text: str) -> None:
        """To PICKING_REPORT_TO, once per job and kind."""
        rep = job.setdefault("reported", {})
        if rep.get(kind):
            return
        to = self.s.report_to
        if not to:
            log.info("SO %s: %s — nobody to tell (PICKING_REPORT_TO is empty), kept on the dashboard", job["so"], kind)
            rep[kind] = "nobody"
            self.save(job)
            return
        sent = held = 0
        for t in to:
            try:
                mid = await self.wa.send_text(t, text)
                held, sent = (held + 1, sent) if is_held(mid) else (held, sent + 1)
            except Exception as e:  # noqa: BLE001 — one refused number must not stop the others
                log.warning("SO %s: report to …%s not sent: %s", job["so"], t[-4:], plain(e))
        if sent or held:
            rep[kind] = "sent" if sent else "held"
        self.save(job)
        log.info("SO %s: %s report — %d sent, %d kept until their chat opens", job["so"], kind, sent, held)

    # ---------------------------------------------------------------- making the job
    async def branch_of(self, ev: dict) -> int | None:
        """The branch an order is picked at: the push names it (seller_dealer_id), else the order is read. Unknown: None."""
        if ev.get("seller_dealer_id"):
            return int(ev["seller_dealer_id"])
        try:
            o = await self.portal.order(ev["order_id"])
        except Exception:  # noqa: BLE001
            return None
        b = o.get("seller_dealer_id") or o.get("source_branch_dealer_id") or o.get("fulfilling_dealer_id") or o.get("branch_dealer_id")
        return int(b) if b else None

    async def begin(self, ev: dict) -> dict | None:
        """An order confirmed (or the sweep finding one). -> its job, or None when it is not for us."""
        if not self.on or not ev or not ev.get("order_id"):
            return None
        oid = str(ev["order_id"])
        if self.job(oid):
            return await self.advance_locked(oid)  # the same event again: carried on, never sent twice
        seen = self.not_mine.get(oid)
        if seen and time.time() - seen.get("t", 0) < DAY_S:
            return None
        branch = await self.branch_of(ev)
        if branch != self.s.picking_branch_id:
            self.not_mine.set(oid, {"t": time.time()})
            if branch is None:
                log.info("order %s: branch not known — not picked", oid)
            return None
        async with self._locks[oid]:
            if self.job(oid):
                return self.job(oid)  # made while this one waited its turn
            job = self.save({"order_id": oid, "portal_order_id": None, "odoo_so": ev.get("odoo_so_name"), "so": ev.get("odoo_so_name") or oid,
                             "customer": ev.get("customer_name") or ev.get("buyer_name") or "", "picklist_id": None, "picker": None,
                             "assigned": False, "lines": [], "state": "new", "sent_to": None, "reported": {}, "first_seen": now_iso(),
                             "summary": ev.get("summary")})
            log.info("order %s: picking job made (SO %s)", oid, job["so"])
            return await self.advance(job)

    async def advance_locked(self, order_id: str) -> dict | None:
        async with self._locks[str(order_id)]:
            j = self.job(order_id)
            return await self.advance(j) if j else None

    async def advance(self, job: dict) -> dict:
        """Every step is saved before the next, so a failed or interrupted one is picked up where it stopped."""
        if not is_open(job) or job["state"] == "asking":
            return job
        if job.get("import_unclear"):
            return job  # a picklist may exist already: asking again could make a second one
        try:
            if not job["picker"] and self.s.manager_chooses:
                if not job.get("summary"):  # the portal's push names no parts: the order itself does
                    o = await self.portal.order(job["order_id"])
                    job["summary"] = order_text({"order_id": job["order_id"], "odoo_so_name": job.get("odoo_so"), "company_name": job.get("customer"), **o})
                return await self.ask_manager(job)  # nothing is written on the portal before the choice (on_assign carries on)
            if not job["picker"]:
                p = self.next_picker()
                if not p:
                    if job["state"] != "waiting":
                        log.info("SO %s: every picker has a job open — waiting for one to finish", job["so"])
                    job["state"] = "waiting"
                    return self.save(job)
                job.update(picker=p, state="generated")
                self.save(job)
            if not job["picklist_id"]:
                o = await self.portal.order(job["order_id"])
                if o.get("picker_id"):  # somebody made its picklist on the portal: a second one must not be made
                    await self.close_elsewhere(job, await self.held_by(o["picker_id"]))
                    return job
                try:
                    pid, poid = await self.portal.import_picklist(job["order_id"], job.get("odoo_so"), job["picker"]["user_id"])
                    if not pid:
                        raise PortalError("POST", "import-odoo", None, "the portal gave no picklist")
                except PortalError as e:
                    if e.status is None or e.status >= 500:  # no clear answer: it may have been made
                        job["import_unclear"] = True
                    raise
                job.update(picklist_id=pid, portal_order_id=poid or job.get("portal_order_id"), state="generated")
                self.save(job)
                log.info("SO %s: picklist made on the portal", job["so"])
            if not job["assigned"]:
                o = await self.portal.order(job["order_id"])
                if str(o.get("picker_id")) != str(job["picker"]["user_id"]) or str(o.get("tracker_status")).lower() != "assigned":
                    await self.portal.assign_picker(job.get("portal_order_id") or job["order_id"], job["picker"]["user_id"])
                job.update(assigned=True, state="assigned")
                self.save(job)
                log.info("SO %s: given to %s on the portal", job["so"], job["picker"]["name"])
            if not job["lines"]:
                await self.read_lines(job)
            if not job["sent_to"]:
                await self.send_list(job)
            if job.get("pending"):
                await self.finish_pending(job)
        except Exception as e:  # noqa: BLE001 — kept on the job; the sweep tries again
            job["last_error"] = plain(e)
            self.save(job)
            log.warning("SO %s: stopped at %s — %s — the sweep tries again", job["so"], job["state"], job["last_error"])
        return job

    async def read_lines(self, job: dict) -> None:
        pl = await self.portal.picklist(job["picklist_id"])
        job["lines"] = [{"line_id": l.line_id, "part_no": l.part_no, "name": l.name, "qty": l.qty, "bin": l.bin, "picked_qty": None, "status": None}
                        for l in pl.lines]
        if pl.customer and not job.get("customer"):
            job["customer"] = pl.customer
        if pl.so and not job.get("odoo_so"):
            job.update(odoo_so=pl.so, so=pl.so)
        if not job["lines"]:
            raise PortalError("GET", "picklist", None, "the picklist has no lines yet")
        self.save(job)

    # ---------------------------------------------------------------- the manager chooses (PICKER_CHOICE=manager)
    def busy_ids(self) -> set[int]:
        """Pickers (portal user ids) with an order still open."""
        return {int(j["picker"]["user_id"]) for j in self.all_jobs() if is_open(j) and j.get("picker")}

    def busy_phones(self) -> set[str]:
        return {ten(j["picker"]["phone"]) for j in self.all_jobs() if is_open(j) and j.get("picker") and not j["picker"].get("via_manager")}

    def is_manager(self, phone: str) -> bool:
        return any(ten(m) == ten(phone) for m in self.s.managers)

    def phone_for(self, user_id: Any) -> str | None:
        """A picker's WhatsApp number: from PICKER_NUMBERS, by portal user id (the portal does not hold phones)."""
        p = next((x for x in self.s.pickers if str(x.user_id) == str(user_id)), None)
        return norm_phone(p.phone) if p else None

    async def portal_pickers(self) -> list[dict]:
        """The active pickers on the portal ({user_id, name}), read at most every 10 minutes. The portal cannot be read:
        the last list read, else PICKER_NUMBERS."""
        cached = self.meta.get("portal_pickers") or {}
        if cached.get("list") and time.time() - cached.get("t", 0) < PICKER_LIST_S:
            return cached["list"]
        try:
            rows = await self.portal.pickers()
            out = [{"user_id": int(r["user_id"]), "name": r.get("name") or r.get("username") or f"Picker {r['user_id']}"}
                   for r in rows if str(r.get("status") or "active").lower() == "active"]
            if out:
                self.meta.set("portal_pickers", {"t": time.time(), "list": out})
                return out
        except Exception as e:  # noqa: BLE001
            log.warning("picker list not read from the portal: %s — using the last one", plain(e))
        return cached.get("list") or [{"user_id": x.user_id, "name": x.name} for x in self.s.pickers]

    async def choice_pickers(self) -> list[dict]:
        """The pickers the manager may choose: PICKER_CHOICE_IDS in that order (the portal's list names no branch), else all."""
        every = await self.portal_pickers()
        if not self.s.choice_ids:
            return every
        by_id = {x["user_id"]: x for x in every}
        return [by_id[i] for i in self.s.choice_ids if i in by_id]

    async def ask_manager(self, job: dict, page: int = 0, only: str | None = None) -> dict:
        """The order, its parts and bins, and the free pickers from the portal as choices, to PICKING_MANAGER.
        A poll holds 12 options: 11 names and "Aur pickers" for the next ones. Asked once per job; when nobody is free
        the manager is told once, and asked when the sweep finds someone free."""
        if job["state"] == "choosing" and only is None:
            return job  # asked already: waiting for the answer
        if not self.s.managers:
            log.info("SO %s: PICKER_CHOICE=manager but PICKING_MANAGER is empty — nobody to ask", job["so"])
            job["state"] = "waiting"
            return self.save(job)
        if not job["lines"] and not job.get("summary"):
            await self.read_lines(job)
        busy = self.busy_ids()
        free = [x for x in await self.choice_pickers() if x["user_id"] not in busy]
        to = [only] if only else self.s.managers
        if not free:
            if not job.get("told_busy"):
                for m in to:
                    await self.say(m, f"🆕 SO {job['so']} aaya — sab pickers busy hain. Koi free hote hi poochunga.")
                job["told_busy"] = True
            job["state"] = "waiting"
            return self.save(job)
        pages = max(1, -(-len(free) // PER_POLL))
        page = page % pages
        chunk = free[page * PER_POLL:(page + 1) * PER_POLL]
        buttons = [{"id": f"ASSIGN {job['order_id']} {x['user_id']}", "title": x["name"] + ("" if self.phone_for(x["user_id"]) else " 📵")}
                   for x in chunk]
        if pages > 1:
            buttons.append({"id": f"MORE {job['order_id']} {(page + 1) % pages}", "title": f"➡️ Aur pickers ({(page + 1) % pages + 1}/{pages})"})
        question = f"SO {job['so']} — kaun pick karega?" + (f" ({page + 1}/{pages})" if pages > 1 else "")
        if page == 0 and only is None:
            head, rows = list_text(job)
            summary = job.get("summary") or "\n".join([f"🆕 Naya order — SO {job['so']}" + (f" · {job['customer']}" if job.get("customer") else ""), *rows])
        for m in to:
            if page == 0 and only is None:
                await self.wa.send_text(m, summary)
            await self.wa.send_buttons(m, question, buttons)
        job.update(state="choosing", asked_manager=now_iso())
        self.save(job)
        log.info("SO %s: manager asked to choose (page %d/%d, %d free)", job["so"], page + 1, pages, len(free))
        return job

    async def moved_on(self, order_id: str, status: str) -> None:
        """The portal moved an order on (picked there, packed, cancelled) while its picker was still to be chosen: closed,
        so a late choice cannot make a second picklist."""
        job = self.job(order_id)
        if not is_open(job) or job.get("picker"):
            return
        async with self._locks[str(order_id)]:
            job = self.job(order_id)
            if not is_open(job) or job.get("picker"):
                return
            await self.close_elsewhere(job, status)

    async def held_by(self, picker_id: Any) -> str:
        name = next((p["name"] for p in await self.portal_pickers() if str(p["user_id"]) == str(picker_id)), None)
        return f"{name or 'kisi picker'} ke paas"

    async def close_elsewhere(self, job: dict, status: str) -> None:
        job.update(state="cancelled", closed=now_iso(), closed_why=f"portal: {status}", last_error=None)
        self.save(job)
        log.info("SO %s: %s on the portal — closed here", job["so"], status)
        for m in self.s.managers:
            try:
                await self.say(m, f"SO {job['so']} portal par ab '{status}' hai — picker chunne ki zaroorat nahi.")
            except Exception as e:  # noqa: BLE001
                log.warning("SO %s: manager not told: %s", job["so"], plain(e))

    async def on_more(self, frm: str, order_id: str, page: str) -> bool:
        if not self.is_manager(frm):
            return False
        async with self._locks[str(order_id)]:
            job = self.job(order_id)
            if not is_open(job) or job.get("picker"):
                await self.say(frm, f"SO {(job or {}).get('so', order_id)} ab chunne ke liye khuli nahi hai.")
                return True
            await self.ask_manager(job, page=int(page) if str(page).isdigit() else 0, only=frm)
        return True

    async def on_assign(self, frm: str, order_id: str, user_id: str) -> bool:
        """The manager chose a picker for an order: assigned on the portal, and the picker gets the list. A picker with no
        number in PICKER_NUMBERS: the list goes to the manager to hand over, and the manager answers for him."""
        if not self.is_manager(frm):
            return False
        async with self._locks[str(order_id)]:
            job = self.job(order_id)
            if not is_open(job):
                await self.say(frm, f"SO {(job or {}).get('so', order_id)} ab khuli nahi hai.")
                return True
            if job.get("picker"):
                await self.say(frm, f"SO {job['so']} pehle hi {job['picker']['name']} ko di ja chuki hai.")
                return True
            p = next((x for x in await self.choice_pickers() if str(x["user_id"]) == str(user_id)), None)
            if not p:  # an older poll still shows names no longer offered
                await self.say(frm, "Yeh picker ab list mein nahi hai — neeche se chuno.")
                await self.ask_manager(job, only=frm)
                return True
            if p["user_id"] in self.busy_ids():
                await self.say(frm, f"{p['name']} ke paas abhi ek order khula hai — kisi aur ko chuno.")
                job["state"] = "generated"  # ask again, with who is free now
                await self.ask_manager(job, only=frm)
                return True
            phone = self.phone_for(p["user_id"])
            job.update(picker={"user_id": p["user_id"], "phone": phone or norm_phone(frm), "name": p["name"], "via_manager": not phone},
                       state="generated", chosen_by=ten(frm))
            self.save(job)
            log.info("SO %s: manager chose %s%s", job["so"], p["name"], "" if phone else " (no number: the list goes to the manager)")
            if not phone:
                await self.say(frm, f"📵 {p['name']} ka WhatsApp number set nahi hai (PICKER_NUMBERS). List aapko bhej raha hoon — "
                                    f"unhe de dijiye, aur picking ke baad yahin Complete / Short chuniye.")
            job = await self.advance(job)
            if job.get("sent_to") and phone:
                await self.say(frm, f"✅ SO {job['so']} → {p['name']} ko list bhej di.")
            elif not is_open(job):
                pass  # already said why it was closed
            elif job.get("import_unclear"):
                await self.say(frm, f"⚠️ SO {job['so']}: picklist bani ya nahi, portal se saaf jawab nahi mila. "
                                    f"Dobara nahi karunga (double picklist na bane) — portal par check kar lijiye.")
            elif not job.get("sent_to"):
                await self.say(frm, f"SO {job['so']} {p['name']} ko di — portal abhi nahi maana, thodi der mein khud dobara karunga.")
            return True

    async def send_list(self, job: dict) -> None:
        head, rows = list_text(job)
        buttons = [{"id": f"PICK_DONE {job['order_id']}", "title": "✅ Picking complete"}, {"id": f"PICK_SHORT {job['order_id']}", "title": "⚠️ Short"}]
        full = "\n".join([head, *rows])
        to = job["picker"]["phone"]
        if len(full) > 950:  # a button message holds 1024 characters: the list first, the buttons under it
            await self.wa.send_text(to, full)
            mid = await self.wa.send_buttons(to, f"📦 SO {job['so']} — picking ho gayi?", buttons)
        else:
            mid = await self.wa.send_buttons(to, full, buttons)
        job.update(sent_to="held" if is_held(mid) else "sent", state="sent")
        self.save(job)
        if job["sent_to"] == "held":
            log.info("SO %s: %s's chat is closed (24 hours) — the list is kept and goes when they write. NOT delivered yet", job["so"], job["picker"]["name"])
        else:
            log.info("SO %s: list sent to %s", job["so"], job["picker"]["name"])

    # ---------------------------------------------------------------- closing the job
    async def finish_pending(self, job: dict) -> dict:
        p = job.get("pending")
        if not p:
            return job
        short = {str(x["line_id"]): x["picked_qty"] for x in p.get("lines", [])}
        body = [{"line_id": l["line_id"], "picked_qty": short[str(l["line_id"])], "status": "short"} if str(l["line_id"]) in short
                else {"line_id": l["line_id"], "picked_qty": l["qty"], "status": "ok"} for l in job["lines"]]
        await self.portal.confirm_picklist(job["picklist_id"], job["picker"]["user_id"], body)
        for b, l in zip(body, job["lines"]):
            l.update(picked_qty=b["picked_qty"], status=b["status"])
        job.update(state="picked" if p["kind"] == "done" else "short", closed=now_iso())
        job.pop("pending", None)
        job.pop("partial", None)
        self.save(job)
        log.info("SO %s: confirmed on the portal — %s", job["so"], job["state"])
        await self.report(job, job["state"], done_report(job) if job["state"] == "picked" else short_report(job))
        return job

    async def confirm_with(self, job: dict, kind: str, lines: list[dict]) -> bool:
        """Saved first, so a refusal is retried by the sweep. -> True when the portal took it."""
        job["pending"] = {"kind": kind, "lines": lines}
        self.save(job)
        try:
            await self.finish_pending(job)
            return True
        except Exception as e:  # noqa: BLE001
            job["last_error"] = plain(e)
            self.save(job)
            log.warning("SO %s: not confirmed on the portal — %s — kept, the sweep tries again", job["so"], job["last_error"])
            return False

    # ---------------------------------------------------------------- a picker writes
    async def read_words(self, job: dict, text: str) -> None:
        to = job["picker"]["phone"]
        if not text.strip():
            await self.say(to, ASK_SHORT if job["state"] == "asking" else self.tap_hint)
            return
        r = await self.reader.read(job, text)
        if not r:
            await self.say(to, "Samajh nahi paya — thodi der baad dobara likho, ya button dabao.")
            return
        if r["intent"] == "done":
            ok = await self.confirm_with(job, "done", [])
            await self.say(to, f"✅ SO {job['so']} picking confirm ho gayi." if ok else NOT_THROUGH)
            return
        if r["intent"] == "unclear":
            await self.say(to, r.get("say") or (ASK_SHORT if job["state"] == "asking" else self.tap_hint))
            return
        found, need, lost = resolve(job, r["items"])
        have = {str(x["line_id"]): x["picked_qty"] for x in (job.get("partial") or {}).get("found", [])}
        for line, q in found:
            have[str(line["line_id"])] = q
        if lost or (not found and not need):
            job["state"] = "asking"
            self.save(job)
            hint = "\n".join(f"{i + 1}. {l['part_no']} · {l['qty']} pc" for i, l in enumerate(job["lines"]))[:800]
            await self.say(to, "Part samajh nahi aaya. Line number ya part number likho, aur kitne pieces kam hain.\n" + hint)
            return
        if need:
            l = need[0]
            job.update(state="asking", partial={"need": l["line_id"], "found": [{"line_id": k, "picked_qty": v} for k, v in have.items()]})
            self.save(job)
            await self.say(to, f"{l['part_no']} mein kitne pieces kam hain? (asked {l['qty']})")
            return
        qty = {str(l["line_id"]): l["qty"] for l in job["lines"]}
        lines = [{"line_id": k, "picked_qty": v} for k, v in have.items() if k in qty and v < qty[k]]
        if not lines:
            job["state"] = "asking"
            self.save(job)
            await self.say(to, "Itne pieces to poore hain. " + ASK_SHORT)
            return
        ok = await self.confirm_with(job, "short", lines)
        await self.say(to, f"⚠️ SO {job['so']} short ke saath confirm ho gayi." if ok else NOT_THROUGH)

    async def on_message(self, frm: str, body: str = "", button_id: str | None = None) -> bool:
        """A tap or words from a 1:1 chat. -> True when it was a picker's (and was answered here)."""
        if not self.on:
            return False
        tap = None
        parts = str(button_id or "").split()
        if len(parts) == 3 and parts[0].upper() == "ASSIGN" and parts[1].isdigit():
            return await self.on_assign(frm, parts[1], parts[2])
        if len(parts) == 3 and parts[0].upper() == "MORE" and parts[1].isdigit():
            return await self.on_more(frm, parts[1], parts[2])
        if len(parts) == 2 and parts[0].upper() in {"PICK_DONE", "PICK_SHORT"} and parts[1].isdigit():
            tap = (parts[0].upper(), parts[1])
        if not tap and not self.picker_of(frm) and not self.open_job_for(frm):
            return False
        job = self.job(tap[1]) if tap else self.open_job_for(frm)
        if not job or (tap and (not job.get("picker") or ten(job["picker"]["phone"]) != ten(frm))):
            return False  # not theirs
        if job.get("sent_to") == "held" and job["state"] == "sent":
            job["sent_to"] = "sent"  # they wrote: what was kept for them went before this
            self.save(job)
        if not is_open(job):
            word = {"picked": "picked", "short": "short ke saath confirm"}.get(job["state"], "close")
            await self.say(frm, f"SO {job['so']} pehle hi {word} ho chuki hai.")
            return True
        async with self._locks[job["order_id"]]:
            job = self.job(job["order_id"]) or job
            if not is_open(job):
                return True  # closed while this waited: nothing said twice
            if not job["lines"] or not job["picklist_id"]:
                await self.say(frm, "List abhi taiyar ho rahi hai — thodi der mein.")
                return True
            if tap and tap[0] == "PICK_DONE":
                ok = await self.confirm_with(job, "done", [])
                await self.say(frm, f"✅ SO {job['so']} picking confirm ho gayi. Shukriya." if ok else NOT_THROUGH)
            elif tap:
                job.update(state="asking", partial=None)
                self.save(job)
                await self.say(frm, ASK_SHORT)
            else:
                await self.read_words(job, body)
            return True

    # ---------------------------------------------------------------- the portal's push
    async def on_portal_event(self, ev: dict) -> dict | None:
        """Confirmed starts a job (Bijwasan only); cancelled closes an open one."""
        if not self.on or not ev.get("order_id"):
            return None
        if ev.get("status") == "confirmed":
            return await self.begin(ev)
        if ev.get("status") == "cancelled":
            async with self._locks[str(ev["order_id"])]:
                job = self.job(ev["order_id"])
                if not is_open(job):
                    return None
                job.update(state="cancelled", closed=now_iso())
                self.save(job)
            log.info("SO %s: cancelled on the portal — job closed", job["so"])
            if job.get("picker") and job.get("sent_to"):
                try:
                    await self.say(job["picker"]["phone"], f"SO {job['so']} cancel ho gayi — picking mat karo.")
                except Exception:  # noqa: BLE001
                    pass
            await self.report(job, "cancelled", f"SO {job['so']} cancelled — picking band{' · ' + job['picker']['name'] if job.get('picker') else ''}")
            return job
        return None

    # ---------------------------------------------------------------- sweep, dashboard
    async def sweep(self) -> int:
        """Jobs a step left half done, confirms the portal refused, reports nobody got. -> jobs carried on."""
        if not self.on:
            return 0
        n = 0
        for j in self.all_jobs():
            if not is_open(j) or j["state"] == "asking" or (j["state"] == "sent" and not j.get("pending")):
                continue
            await self.advance_locked(j["order_id"])
            n += 1
        for j in self.all_jobs():
            rep = j.get("reported") or {}
            if j["state"] == "picked" and not rep.get("picked"):
                await self.report(j, "picked", done_report(j))
            if j["state"] == "short" and not rep.get("short"):
                await self.report(j, "short", short_report(j))
        return n

    def status(self) -> dict:
        jobs = self.all_jobs()
        count = lambda f: sum(1 for j in jobs if f(j))  # noqa: E731
        return {
            "on": self.on, "branch_id": self.s.picking_branch_id, "pickers": len(self.s.pickers), "report_to": len(self.s.report_to),
            "login_set": self.s.has_warehouse_login,
            "open": count(is_open), "waiting_for_picker": count(lambda j: j["state"] == "waiting"),
            "kept_for_closed_chat": count(lambda j: is_open(j) and j.get("sent_to") == "held"),
            "waiting_for_manager": count(lambda j: j["state"] == "choosing"),
            "stuck": count(lambda j: is_open(j) and j.get("last_error") and j["state"] in {"new", "generated", "assigned"}),
            "picked": count(lambda j: j["state"] == "picked"), "short": count(lambda j: j["state"] == "short"),
            "jobs": [{"order": j["order_id"], "so": j["so"], "customer": j.get("customer"), "state": j["state"],
                      "picker": (j.get("picker") or {}).get("name"),
                      "delivered": {"held": "kept — chat closed", "sent": "sent"}.get(j.get("sent_to") or ""), "error": j.get("last_error")}
                     for j in jobs[-30:]],
        }
