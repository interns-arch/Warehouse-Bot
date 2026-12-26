# Warehouse Bot: WhatsApp picking for Bijwasan (Python and FastAPI)

When a Bijwasan sales order (Dealer Portal branch 23) is confirmed, the service makes its picklist on the portal, assigns it to a picker, and sends that picker one WhatsApp message. The message lists the parts and has two buttons:

- **✅ Picking complete:** confirms the picklist with every line picked in full. It then tells `PICKING_REPORT_TO`: `✅ SO 239061 picked — Kalra Motors · 2 lines · by Manish`.
- **⚠️ Short:** asks which part is short and how many pieces. The answer is read by the model, together with the words in `data/learning/slang.json`. No regex reads it. The picklist is then confirmed with that line's `picked_qty` lowered and `material_status: "short"`. `PICKING_REPORT_TO` is told which part, how many were asked, and how many were picked.

Nothing runs until `PICKING_WHATSAPP=on`.

## Who picks: automatic or the manager's choice

`PICKER_CHOICE` decides who gets an order:

- `auto` (default): round-robin over `PICKER_NUMBERS`, as below.
- `manager`: every new order goes to `PICKING_MANAGER` first. The manager gets the order (SO, customer, every part with its quantity and bin) and then a choice of the **free** pickers by name. On OpenWA that's a poll; on the Cloud API it's buttons, or a list when there are more than 3 pickers. The picker chosen is assigned on the portal and gets the usual list with bins and the Complete / Short choice. The manager is told `✅ SO … → <name> ko list bhej di`.
  - **The pickers offered come from the portal** (`GET /warehouse/picker`, active ones only, read at most every 10 minutes; if the portal can't be read, the last list, else `PICKER_NUMBERS`). A poll holds 12 options, so it shows 11 names and **➡️ Aur pickers** for the next set.
  - The portal holds no phone numbers, so a picker's WhatsApp number still comes from `PICKER_NUMBERS`, matched by portal user id. A name marked **📵** has no number: if chosen, they are assigned on the portal, the list goes to the manager to hand over, and the manager taps Complete / Short for them.
  - A picker with an order still open is not offered. If everyone is busy, the manager is told once and asked again when the sweep finds someone free.
  - Only a number in `PICKING_MANAGER` can choose. The first choice wins, and a later one is answered with who already has the order.
  - Several orders can wait at once: each poll is matched to its own order, and a changed vote on a poll already answered is ignored.

### Orders read from the portal

With `ORDER_ALERTS=on` the bot reads `GET /orders/` every `ORDER_ALERTS_SECONDS` (default 60) and tells `ORDER_ALERTS_TO`, or `PICKING_MANAGER` when that is blank, once about every order of `PICKING_BRANCH_ID` from today and the two days before. More than 3 at a time go as one summary. The portal lists by order id, not date, and split orders have very large ids, so the bot reads on until it has every order of the last 7 days.

The portal's picker list does not say who works at which branch. `PICKER_CHOICE_IDS` holds the portal user ids to offer, in that order; blank offers every active picker.

With `PICKING_WHATSAPP=on` and `PICKER_CHOICE=manager`, an order that is ready (order and DO confirmed, SO made, nobody on it yet) comes with the picker choice, at most 5 per read. One that is still `Unallocated` or `Allocated` is asked for when the portal confirms it. If the portal moves an order on while its choice is open, the choice is closed. Nothing is written to the portal until the manager chooses. Then the picklist is made, the picker assigned, and Complete / Short confirms it. If the portal gives no clear answer when the picklist is made, the bot stops and tells the manager, so it never makes a second one.

## Layout

| File | What it does |
|---|---|
| `app/main.py` | FastAPI routes: the WhatsApp webhook, the portal's order-status push, the dashboard, and the background sweep |
| `app/picking.py` | The jobs: begin, assign, send, complete, short, cancel, sweep |
| `app/portal.py` | Dealer Portal client for the warehouse manager login. Handles login (never sends `device_id`), rotating refresh tokens, Cloudflare Access headers, and the warehouse calls |
| `app/whatsapp.py` | WhatsApp Cloud API: sends text and reply buttons, keeps messages outside the 24-hour window, parses the webhook, and checks its signature |
| `app/openwa.py` | The same through a self-hosted OpenWA gateway: text, buttons as a poll, votes back into taps, privacy ids to phone numbers |
| `app/reader.py` | Gemini reader for a picker's words, and the learning store |
| `app/store.py` | One JSON file in `DATA_DIR`, written atomically, so state survives a restart |
| `app/safetext.py` | Removes backend text (HTTP codes, JSON, setting names, links) from anything a person sees |

## WhatsApp: Cloud API or OpenWA

`WHATSAPP_PROVIDER` picks the WhatsApp the bot uses:

- `cloud` (default): Meta's official Cloud API, as described above.
- `openwa`: a self-hosted [OpenWA](https://github.com/rmyndharis/OpenWA) gateway (`app/openwa.py`). Set `OPENWA_URL`, `OPENWA_API_KEY`, `OPENWA_SESSION_ID` and `OPENWA_WEBHOOK_SECRET`, then create an OpenWA webhook to `http://<this host>:3011/webhook/openwa` for the events `message.received` and `poll.vote`, with the same secret.

How OpenWA differs:

- **No reply buttons** on an unofficial client. The two buttons go as a **WhatsApp poll** with the same titles. A vote counts as the tap. Writing `1` / `2`, or the option's words (`short`), counts as the same tap, once per poll.
- **No 24-hour window.** Everything goes at once, so nothing is kept and the dashboard never shows "kept".
- **Privacy ids.** A picker can arrive as `…@lid` instead of a number. The bot uses OpenWA's `senderPhone` when it is sent (`RESOLVE_LID_TO_PHONE=true` on OpenWA), and otherwise asks OpenWA's contacts API once and remembers the answer.
- **Risk.** OpenWA drives WhatsApp Web unofficially, so the number can be restricted. Use a dedicated number that only your pickers write to.

## Endpoints

- `GET /health`
- `GET /webhook/whatsapp`: Meta's verification, using `WHATSAPP_VERIFY_TOKEN`.
- `POST /webhook/whatsapp`: a picker's tap or words. Checks `X-Hub-Signature-256` when `WHATSAPP_APP_SECRET` is set.
- `POST /webhook/openwa`: the same from OpenWA (`message.received`, `poll.vote`). Checks `X-OpenWA-Signature` when `OPENWA_WEBHOOK_SECRET` is set. Answers 404 unless `WHATSAPP_PROVIDER=openwa`.
- `POST /api/portal/order-status`: needs header `x-api-key: PORTAL_STATUS_API_KEY`. The body is `{ "order_id", "status", "seller_dealer_id", "customer_name", "odoo_so_name" }`, or `{ "events": [...] }`.
- `GET /api/picking`: the dashboard. Shows open jobs, jobs waiting for a picker, jobs kept because the picker's chat is closed (never shown as sent), and stuck jobs.

## Rules it keeps

- **One job per portal order:** a repeated event never sends twice.
- **Restarts:** every step is saved before the next. A restart, or a step that failed, is picked up by the sweep (`PICKING_SWEEP_MINUTES`, default 15).
- **Jobs close only when done:** a job closes when it is picked, confirmed short, or cancelled, never on a timeout. A confirm the portal refuses is kept and tried again.
- **24-hour window:** outside it, messages are kept and go when the person next writes. There are no templates. The send returns `held:…`, so nothing is ever marked as sent.
- **Picker choice:** round-robin over `PICKER_NUMBERS`, skipping anyone with an open job. If everyone is busy, the job waits.
- **Secrets:** passwords, tokens and `CF_*` values are never logged. Logs say `login OK as <username>` only.

## Run

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env    # then fill it in
.\.venv\Scripts\python -m uvicorn app.main:app --host 0.0.0.0 --port 3011
```

Tests stub the portal, WhatsApp and the model, so they reach none of them:

```powershell
.\.venv\Scripts\python -m pytest -q
```

Read-only live check. It logs in and lists the pickers, printing the count and names only:

```powershell
.\.venv\Scripts\python -m scripts.check_live
```

## Still to confirm on the portal (on one test order, before going live)

- The body of `POST /warehouse/picklists/import-odoo`: `order_id`, `odoo_so_name` and `user_id`. The portal requires `user_id`; the bot sends the chosen picker, which is not yet proved on a real order.
- Whether `assign-picker` takes the portal order id (sent now) or the picklist id.
- The allowed `material_status` values. `ok`, `short` and `damaged` are assumed.
- Which field names the order's branch, when the push leaves out `seller_dealer_id`.
