# Order Desk

A local ordering console for five US fast-food chains — McDonald's, Taco Bell,
Wendy's, Chipotle, Domino's — that puts *real* items into a *real* cart and then
stops one button short of buying them.

The submit click is the human's. Order Desk fills the cart, signs in or skips
sign-in where the chain allows it, and pre-fills payment from test data. It never
presses "place order" and it never spends money.

## What is real here

- **Chain status** — `GET /api/live-status` pings each chain's own ordering
  endpoint and reports the HTTP code and round-trip time. No invented numbers.
- **Tax** — `GET /api/tax?zip=NNNNN` maps a ZIP to state base sales tax.
- **Stores** — calendar-driven lookups use live OSM/Overpass brand data
  (address, distance, phone, opening hours), with Nominatim geocoding and an
  on-disk cache for repeat runs.
- **Calendar** — events come from the installed `gws` CLI (Google Calendar), an
  iCal URL, or a local `.ics` file. No seeded fixtures.

## What it deliberately does not do

- No order submission, no payment authorization, no card entry from you in chat.
- No real card numbers anywhere in the tree — test values only.
- No scraping of prices it cannot verify; the cart shows what the chain returns.

## Files

| File | Role |
|---|---|
| `server.py` | Threading HTTP server: serves `index.html`, `/api/live-status`, `/api/tax` |
| `index.html` | The whole console — single file, no build step |
| `calendar_engine.py` | Calendar → meal cue engine: events, geocoding, store matching, order timing |
| `watch.mjs` | Zero-dependency remotely-driven Chromium viewer (Node ≥ 22) |
| `shots/` | Desktop / tablet / mobile reference captures |

## Run

```bash
python3 server.py                 # http://127.0.0.1:8196  (PORT=… to change)
node watch.mjs --port 8197 --display :0 --size 1280x800 --url http://127.0.0.1:8196/
```

`calendar_engine.py` keeps its config at `~/.config/order-desk/calendar.json` and
its geocode/store cache at `~/.cache/order-desk/geo-cache.json`. Neither is in
this repo.

```bash
python3 - <<'PY'
import calendar_engine as ce
for slot in ce.build_plan()["slots"]:
    print(slot["meal"], slot["status"], slot["chain"], (slot.get("store") or {}).get("addr"))
PY
```

## Requirements

Python 3.12+ (stdlib only), Node 22+ for the viewer, Chrome on `:0` for `watch.mjs`.
Optional: `gws` for Google Calendar reads.

## Etiquette

Nominatim and Overpass are public, rate-limited services. The engine sends a
custom User-Agent (`order-desk/1.0 (… contact zoth@nullai.tech)`), caches
results to disk, and keeps request volume low. If you fork this, keep your own
contact string.

## Status

Working: live chain pings, tax table, store lookup, event parsing.
In progress: end-to-end cart staging per chain, and the meal cue schedule that
matches calendar locations to nearby stores for breakfast, lunch and dinner.

MIT licensed.
