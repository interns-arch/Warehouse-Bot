"""Warehouse Bot — picking at Bijwasan over WhatsApp, as a FastAPI service.

  GET  /health                       alive, and whether picking is on (no secrets)
  GET  /webhook/whatsapp             Meta's webhook verification (hub.challenge)
  POST /webhook/whatsapp             a picker's tap or words
  POST /webhook/openwa               the same, from a self-hosted OpenWA gateway (WHATSAPP_PROVIDER=openwa)
  POST /api/portal/order-status      the Dealer Portal's push: { order_id, status, seller_dealer_id, ... } or { events: [...] }
  GET  /api/picking                  the dashboard: open jobs, waiting, kept for a closed chat (never shown as sent)

Run:  uvicorn app.main:app --host 0.0.0.0 --port 3011
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from .config import Settings, get_settings
from .picking import PickingService
from .portal import WarehousePortal
from .safetext import plain
from .reader import GeminiReader, Learning
from .store import Store
from .openwa import OpenWATransport
from .orders import OrderWatcher
from .openwa import signature_ok as openwa_signature_ok
from .whatsapp import CloudTransport, parse_webhook, signature_ok

log = logging.getLogger("app")

STATUSES = {
    "confirmed": "confirmed", "confirm": "confirmed", "punched": "confirmed", "order_punched": "confirmed", "so_created": "confirmed",
    "so_confirmed": "confirmed", "allocated": "confirmed", "invoiced": "invoiced", "dispatched": "dispatched", "delivered": "delivered",
    "pod_uploaded": "pod", "cancelled": "cancelled", "canceled": "cancelled", "returned": "returned",
}


def _id(v: Any) -> str | None:
    s = str(v).strip() if v is not None else ""
    return s if re.fullmatch(r"\d{1,12}", s) else None


def check_event(e: Any) -> tuple[dict | None, str | None]:
    if not isinstance(e, dict):
        return None, "an event must be an object"
    oid = _id(e.get("order_id"))
    if not oid:
        return None, "order_id must be the portal order number"
    st = STATUSES.get(re.sub(r"[\s-]+", "_", str(e.get("status") or "").strip().lower()))
    if not st:
        return None, "status must be one of: confirmed, invoiced, dispatched, delivered, pod_uploaded, cancelled, returned"
    s = lambda k, n=80: (str(e[k]).strip()[:n] or None) if e.get(k) is not None else None  # noqa: E731
    return {"order_id": oid, "status": st, "seller_dealer_id": _id(e.get("seller_dealer_id")), "buyer_id": _id(e.get("buyer_id")),
            "customer_name": s("customer_name"), "buyer_name": s("buyer_name"), "odoo_so_name": s("odoo_so_name", 40)}, None


def same(a: str, b: str) -> bool:
    return bool(a) and hmac.compare_digest(a.encode(), b.encode())


def build_service(settings: Settings) -> PickingService:
    store = Store(settings.data_path / "state.json")
    wa = OpenWATransport(settings, store) if settings.use_openwa else CloudTransport(settings, store)
    return PickingService(settings, store, WarehousePortal(settings), wa,
                          GeminiReader(settings, Learning(settings.data_path)))


def create_app(service: PickingService | None = None, settings: Settings | None = None, sweep: bool = True) -> FastAPI:
    settings = settings or get_settings()
    svc = service or build_service(settings)
    watcher = OrderWatcher(settings, svc.jobs._s, svc.portal, svc.wa, svc)  # the same state file as the picking jobs

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if sweep and svc.on:
            if settings.manager_chooses:
                log.info("picking on — branch %s, the manager chooses (%d manager number(s)) from the portal's pickers; "
                         "%d picker number(s) in PICKER_NUMBERS%s", settings.picking_branch_id, len(settings.managers), len(settings.pickers),
                         "" if settings.managers else " — PICKING_MANAGER is empty, nobody will be asked")
            else:
                log.info("picking on — branch %s, %d picker(s), %d to be told%s", settings.picking_branch_id, len(settings.pickers),
                         len(settings.report_to), "" if settings.pickers else " — PICKER_NUMBERS is empty, nothing can be given out")

            async def loop():
                await asyncio.sleep(60)  # a restart in the middle picks up here
                while True:
                    try:
                        await svc.sweep()
                    except Exception as e:  # noqa: BLE001
                        log.warning("sweep failed: %s", e.__class__.__name__)
                    await asyncio.sleep(max(5, settings.picking_sweep_minutes) * 60)

            task = asyncio.create_task(loop())
        elif sweep:
            log.info("picking over WhatsApp is off (PICKING_WHATSAPP)")
        alerts = None
        if sweep and watcher.on:
            log.info("order alerts on — branch %s, every %d s, to %d number(s)%s", settings.picking_branch_id, settings.order_alerts_seconds,
                     len(settings.alert_numbers), "" if settings.alert_numbers else " — ORDER_ALERTS_TO and PICKING_MANAGER are empty")

            async def watch():
                while True:
                    try:
                        await watcher.check()
                    except Exception as e:  # noqa: BLE001
                        log.warning("order alerts: portal not read — %s", plain(e))
                    await asyncio.sleep(max(20, settings.order_alerts_seconds))

            alerts = asyncio.create_task(watch())
        yield
        for t in (task, alerts):
            if t:
                t.cancel()
        for c in (svc.portal, svc.wa):
            if hasattr(c, "aclose"):
                await c.aclose()

    app = FastAPI(title="Warehouse Bot — picking over WhatsApp", lifespan=lifespan)
    app.state.picking = svc

    @app.get("/health")
    async def health():
        return {"ok": True, "picking": svc.on}

    @app.get("/webhook/whatsapp", response_class=PlainTextResponse)
    async def verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"), challenge: str = Query("", alias="hub.challenge")):
        if mode == "subscribe" and same(settings.whatsapp_verify_token, token):
            return challenge
        raise HTTPException(403, "verification failed")

    @app.post("/webhook/whatsapp")
    async def webhook(request: Request, bg: BackgroundTasks, x_hub_signature_256: str | None = Header(None)):
        raw = await request.body()
        if not signature_ok(settings.whatsapp_app_secret, raw, x_hub_signature_256):
            raise HTTPException(401, "bad signature")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "not JSON")

        async def handle():
            for m in parse_webhook(payload):
                svc.wa.note_inbound(m.from_)  # they wrote: their 24 hours are open
                try:
                    await svc.wa.flush(m.from_)  # what was kept for them goes first
                    await svc.on_message(m.from_, m.body, m.button_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("message from …%s failed: %s", m.from_[-4:], e.__class__.__name__)

        bg.add_task(handle)
        return {"ok": True}  # Meta gets its 200 at once

    seen_openwa: dict[str, None] = {}  # OpenWA retries a delivery: each idempotencyKey is handled once

    @app.post("/webhook/openwa")
    async def webhook_openwa(request: Request, bg: BackgroundTasks, x_openwa_signature: str | None = Header(None)):
        if not settings.use_openwa or not isinstance(svc.wa, OpenWATransport):
            raise HTTPException(404, "OpenWA is not the WhatsApp in use here (WHATSAPP_PROVIDER)")
        raw = await request.body()
        if not openwa_signature_ok(settings.openwa_webhook_secret, raw, x_openwa_signature):
            raise HTTPException(401, "bad signature")
        try:
            payload = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "not JSON")
        key = str(payload.get("idempotencyKey") or "")
        if key:
            if key in seen_openwa:
                return {"ok": True, "repeat": True}
            seen_openwa[key] = None
            while len(seen_openwa) > 5000:
                seen_openwa.pop(next(iter(seen_openwa)))

        async def handle():
            try:
                msgs = await svc.wa.parse(payload)
            except Exception as e:  # noqa: BLE001
                log.warning("OpenWA delivery not read: %s", e.__class__.__name__)
                return
            for m in msgs:
                try:
                    await svc.on_message(m.from_, m.body, m.button_id)
                except Exception as e:  # noqa: BLE001
                    log.warning("message from …%s failed: %s", m.from_[-4:], e.__class__.__name__)

        bg.add_task(handle)
        return {"ok": True}  # OpenWA gets its 200 at once

    @app.post("/api/portal/order-status")
    async def order_status(request: Request, bg: BackgroundTasks, x_api_key: str = Header("")):
        if not settings.portal_status_api_key:
            raise HTTPException(503, "the order status API is not switched on here")
        if not same(settings.portal_status_api_key, x_api_key):
            raise HTTPException(401, "wrong or missing x-api-key")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "not JSON")
        events = body.get("events") if isinstance(body, dict) and isinstance(body.get("events"), list) else body if isinstance(body, list) else [body]
        if not events or len(events) > 100:
            raise HTTPException(400, "send one event, or \"events\" with 1 to 100")
        checked = [check_event(e) for e in events]
        if len(events) == 1 and checked[0][1]:
            raise HTTPException(400, checked[0][1])

        async def handle():
            for ev, err in checked:
                if ev:
                    try:
                        await svc.on_portal_event(ev)
                    except Exception as e:  # noqa: BLE001
                        log.warning("order %s: failed — %s", ev["order_id"], e.__class__.__name__)

        bg.add_task(handle)  # the portal never waits for WhatsApp
        return {"ok": True, "results": [{"order_id": ev["order_id"], "accepted": True} if ev else
                                        {"order_id": (events[i] or {}).get("order_id") if isinstance(events[i], dict) else None, "accepted": False, "why": err}
                                        for i, (ev, err) in enumerate(checked)]}

    @app.get("/api/picking")
    async def dashboard(x_api_key: str = Header("")):
        if settings.dashboard_api_key and not same(settings.dashboard_api_key, x_api_key):
            raise HTTPException(401, "wrong or missing x-api-key")
        return svc.status()

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")


def __getattr__(name: str):  # `uvicorn app.main:app` builds the app on first use, so importing this module stays cheap
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
