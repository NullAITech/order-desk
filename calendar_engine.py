#!/usr/bin/env python3
"""Calendar -> meal cue engine for Order Desk.

Real sources, no fixtures:
  * Google Calendar through the already-installed `gws` CLI (JSON output)
  * any iCalendar feed over HTTP (Google's "secret address in iCal format" works)
  * a local .ics file on disk

Location handling is real geography, not string fudging:
  * event LOCATION  -> Nominatim geocode (cached on disk)
  * geocoded point  -> OSM/Overpass store lookup by brand, with distance,
                       address, phone and opening hours straight from the map

The engine only ever returns a *plan*: which chain, which store, when to have
the cart staged, and how long until that moment. It never places an order.
"""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

CONFIG_PATH = os.path.expanduser("~/.config/order-desk/calendar.json")
CACHE_PATH = os.path.expanduser("~/.cache/order-desk/geo-cache.json")
UA = "order-desk/1.0 (meal cue engine; contact zoth@nullai.tech)"

DEFAULTS = {
    "google": True,                 # use `gws calendar +agenda --format json`
    "ics_url": "",                  # any iCal feed URL
    "ics_path": "",                 # or a local .ics file
    "home_address": "",             # where to send meals with no matching event
    "home_zip": "44101",
    "radius_m": 2500,               # how far a store may be from the event
    "meals": {
        "breakfast": {"start": "06:30", "end": "09:30", "target": "07:45", "lead": 25},
        "lunch":     {"start": "11:00", "end": "13:45", "target": "12:00", "lead": 35},
        "dinner":    {"start": "17:00", "end": "20:45", "target": "18:30", "lead": 40},
    },
}

# OSM brand tags (the strings actually present in the map data).
BRANDS = {
    "mcdonalds": ["McDonald's", "McDonalds"],
    "tacobell":  ["Taco Bell"],
    "wendys":    ["Wendy's", "Wendys"],
    "chipotle":  ["Chipotle", "Chipotle Mexican Grill"],
    "dominos":   ["Domino's", "Dominos", "Domino's Pizza"],
}


# --------------------------------------------------------------------------- io
def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONFIG_PATH) as f:
            user = json.load(f)
        for k, v in user.items():
            if k == "meals" and isinstance(v, dict):
                for meal, spec in v.items():
                    cfg["meals"].setdefault(meal, {}).update(spec)
            else:
                cfg[k] = v
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001 - surface bad config instead of dying
        cfg["_config_error"] = f"{type(e).__name__}: {e}"
    return cfg


def save_config(patch):
    cfg = load_config()
    cfg.pop("_config_error", None)
    for k, v in (patch or {}).items():
        if k == "meals" and isinstance(v, dict):
            for meal, spec in v.items():
                if meal in cfg["meals"] and isinstance(spec, dict):
                    cfg["meals"][meal].update(spec)
        elif k in DEFAULTS:
            cfg[k] = v
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)
    return cfg


def _cache():
    try:
        with open(CACHE_PATH) as f:
            return json.load(f)
    except Exception:
        return {"geocode": {}, "stores": {}}


def _cache_put(kind, key, value, ttl):
    c = _cache()
    c.setdefault(kind, {})[key] = {"t": int(time.time()), "v": value, "ttl": ttl}
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(c, f)
    os.replace(tmp, CACHE_PATH)


def _cache_get(kind, key):
    entry = _cache().get(kind, {}).get(key)
    if not entry:
        return None
    if time.time() - entry["t"] > entry.get("ttl", 86400):
        return None
    return entry["v"]


def _http(url, data=None, timeout=25):
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA,
        "Accept": "application/json,text/calendar,*/*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# ----------------------------------------------------------------- ical parsing
def _unfold(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", text)


def _unescape(v):
    return (v.replace("\\n", "\n").replace("\\N", "\n")
             .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _parse_dt(raw, tzid=None):
    """Return (iso_local_string, all_day). Floating times are taken as local."""
    raw = raw.strip()
    if raw.endswith("Z"):
        dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
        # UTC -> local wall clock
        epoch = time.mktime(time.strptime(raw[:15], "%Y%m%dT%H%M%S")) - time.timezone
        return datetime.fromtimestamp(epoch).isoformat(timespec="minutes"), False
    if "T" in raw:
        dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
        return dt.isoformat(timespec="minutes"), False
    dt = datetime.strptime(raw[:8], "%Y%m%d")
    return dt.isoformat(timespec="minutes"), True


def parse_ics(text, calendar_name="ical"):
    """Minimal but correct-enough VEVENT reader (SUMMARY/DESCRIPTION/LOCATION)."""
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", _unfold(text), re.S):
        props = {}
        for line in block.strip().split("\n"):
            if ":" not in line:
                continue
            head, _, val = line.partition(":")
            name = head.split(";")[0].upper()
            params = head.split(";")[1:]
            if name in ("SUMMARY", "LOCATION", "DESCRIPTION", "UID", "DTSTART", "DTEND", "STATUS"):
                tzid = None
                for p in params:
                    if p.upper().startswith("TZID="):
                        tzid = p.split("=", 1)[1]
                props[name] = (val, tzid)
        if "DTSTART" not in props:
            continue
        start, all_day = _parse_dt(*props["DTSTART"])
        end = _parse_dt(*props["DTEND"])[0] if "DTEND" in props else start
        events.append({
            "uid": props.get("UID", ("", None))[0],
            "summary": _unescape(props.get("SUMMARY", ("(untitled)", None))[0]).strip(),
            "location": _unescape(props.get("LOCATION", ("", None))[0]).strip(),
            "description": _unescape(props.get("DESCRIPTION", ("", None))[0]).strip()[:600],
            "start": start,
            "end": end,
            "all_day": all_day,
            "calendar": calendar_name,
            "source": calendar_name,
        })
    return events


def _gws_events(days):
    """Google Calendar through gws. Returns (events, note)."""
    try:
        out = subprocess.run(
            ["gws", "calendar", "+agenda", "--days", str(days), "--format", "json"],
            capture_output=True, text=True, timeout=45,
        )
    except FileNotFoundError:
        return [], "gws CLI not installed"
    except subprocess.TimeoutExpired:
        return [], "gws timed out after 45s"
    if out.returncode != 0:
        err = (out.stderr or out.stdout or "").strip().split("\n")
        err = next((l for l in err if l.strip()), "gws failed")
        return [], re.sub(r"\s+", " ", err)[:300]
    try:
        raw = json.loads(out.stdout)
    except json.JSONDecodeError:
        return [], "gws returned non-JSON output"
    return _normalise_google(raw), None


def _normalise_google(raw):
    """Accept whatever shape gws emits: list, {events:[...]}, or {calendars:[...]}."""
    items = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("events", "items", "data", "agenda"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
        else:
            for cal in raw.get("calendars") or []:
                for ev in cal.get("events") or []:
                    ev.setdefault("calendar", cal.get("summary") or cal.get("id"))
                    items.append(ev)
    out = []
    for ev in items:
        if not isinstance(ev, dict):
            continue
        start = ev.get("start") or {}
        end = ev.get("end") or {}
        s = start.get("dateTime") or start.get("date") or ev.get("start_time") or ""
        e = end.get("dateTime") or end.get("date") or ev.get("end_time") or ""
        if not s:
            continue
        all_day = "T" not in str(s)
        out.append({
            "uid": ev.get("id") or ev.get("uid") or "",
            "summary": (ev.get("summary") or ev.get("title") or "(untitled)").strip(),
            "location": (ev.get("location") or "").strip(),
            "description": (ev.get("description") or "")[:600],
            "start": str(s)[:16],
            "end": str(e)[:16] or str(s)[:16],
            "all_day": all_day,
            "calendar": ev.get("calendar") or ev.get("calendarSummary") or "Google",
            "source": "google",
        })
    return out


# ------------------------------------------------------------------- geo/store
OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


def _overpass(query, timeout=45, attempts=2):
    """Ask each mirror in turn, twice; real Overpass is flaky under load.

    overpass.osm.ch is deliberately absent: it holds a Europe-only extract, so a
    US lookup returns a valid-but-empty answer that would read as 'no stores'.
    """
    last = None
    for i in range(attempts):
        for url in OVERPASS_MIRRORS:
            try:
                r = json.loads(_http(url, data=urllib.parse.urlencode({"data": query}).encode(),
                                     timeout=timeout))
                if r.get("elements") or r.get("remark"):
                    return r
                last = f"{url}: empty result"
            except Exception as e:  # noqa: BLE001 - try the next mirror
                last = f"{url}: {type(e).__name__}: {e}"
    raise RuntimeError(last or "all overpass mirrors failed")


def _geocode_one(query, timeout=20):
    url = ("https://nominatim.openstreetmap.org/search?" +
           urllib.parse.urlencode({"q": query, "format": "jsonv2", "limit": 1,
                                   "addressdetails": 1}))
    data = json.loads(_http(url, timeout=timeout))
    return data[0] if data else None


def _geocode_ladder(query):
    """Venue names usually beat street addresses in real events; try shaped variants."""
    q = query.strip()
    cands = [q]
    parts = [p.strip() for p in q.split(",") if p.strip()]
    if len(parts) > 1:
        cands.append(", ".join(parts[-3:]))          # drop the venue name
        cands.append(", ".join(parts[-2:]))
    numbered = [p for p in parts if re.match(r"^\d+\s+\S", p)]
    if numbered:
        rest = [p for p in parts if p not in numbered][-1:]
        cands.append(", ".join(numbered[:1] + rest))
        cands.append(numbered[0])
    ziponly = re.findall(r"\b(\d{5})\b", q)
    if ziponly:
        cands.append(f"{ziponly[-1]}, USA")
    seen, ordered = set(), []
    for c in cands:
        if c and c.lower() not in seen:
            seen.add(c.lower())
            ordered.append(c)
    for c in ordered:
        try:
            hit = _geocode_one(c)
        except Exception:  # noqa: BLE001
            continue
        if hit:
            return c, hit
    return None, None


def geocode(query):
    q = query.strip()
    if not q:
        return None
    hit = _cache_get("geocode", q)
    if hit:
        return hit
    try:
        matched, d = _geocode_ladder(q)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}", "query": q}
    if not d:
        result = {"query": q, "lat": None, "lon": None, "label": None,
                  "error": "no geocoder match"}
        _cache_put("geocode", q, result, 3600)
        return result
    addr = d.get("address") or {}
    result = {
        "query": q,
        "matched_query": matched,
        "lat": float(d["lat"]),
        "lon": float(d["lon"]),
        "label": d.get("display_name", q),
        "postcode": addr.get("postcode"),
        "city": addr.get("city") or addr.get("town") or addr.get("suburb"),
        "type": d.get("addresstype") or d.get("type"),
    }
    _cache_put("geocode", q, result, 7 * 86400)
    return result


def _haversine_m(a, b):
    from math import asin, cos, radians, sin, sqrt
    lat1, lon1, lat2, lon2 = map(radians, [a[0], a[1], b[0], b[1]])
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return int(2 * 6367000 * asin(sqrt(h)))


_MATCH = {
    "mcdonalds": ("mcdonald",),
    "tacobell":  ("taco bell", "tacobell"),
    "wendys":    ("wendy",),
    "chipotle":  ("chipotle",),
    "dominos":   ("domino",),
}


def _norm(s):
    s = (s or "").lower().replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _chain_of(text):
    t = _norm(text)
    for cid, keys in _MATCH.items():
        if any(k in t for k in keys):
            return cid
    return None


def _re_esc(s):
    """Escape regex specials only — re.escape() also escapes spaces, which
    Overpass rejects inside a regex string and yields zero elements."""
    return re.sub(r"([.^$*+?()\[\]{}|\\/])", r"\\\1", s)


BRAND_RE = "^(" + "|".join(_re_esc(b) for names in BRANDS.values() for b in names) + ")$"


def stores_near(lat, lon, radius_m=2500):
    """Brand or name tag matched against the five chains we can order from."""
    key = f"v3|{round(lat, 4)},{round(lon, 4)},{radius_m}"
    hit = _cache_get("stores", key)
    if hit:
        return hit
    q = (f'[out:json][timeout:40];('
         f'nwr["brand"~"{BRAND_RE}"](around:{radius_m},{lat},{lon});'
         f'nwr["name"~"{BRAND_RE}"](around:{radius_m},{lat},{lon});'
         f');out tags center 120;')
    try:
        raw = _overpass(q, timeout=55)
    except Exception as e:  # noqa: BLE001
        err = {"error": f"{type(e).__name__}: {e}", "by_chain": {},
               "query_point": [lat, lon], "radius_m": radius_m}
        _cache_put("stores", key, err, 120)   # brief backoff, don't hammer mirrors
        return err

    by_chain = {c: [] for c in BRANDS}
    seen = set()
    for el in raw.get("elements", []):
        oid = f'{el.get("type")}/{el.get("id")}'
        if oid in seen:
            continue
        tags = el.get("tags") or {}
        chain = _chain_of(tags.get("brand") or "") or _chain_of(tags.get("name") or "")
        if not chain:
            continue
        c_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        c_lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if c_lat is None:
            continue
        seen.add(oid)
        street = " ".join(x for x in [tags.get("addr:housenumber"), tags.get("addr:street")] if x)
        by_chain[chain].append({
            "osm": oid,
            "name": tags.get("name") or tags.get("brand"),
            "addr": ", ".join(x for x in [street, tags.get("addr:city"),
                                          tags.get("addr:state"), tags.get("addr:postcode")] if x),
            "phone": tags.get("phone") or tags.get("contact:phone") or "",
            "hours": tags.get("opening_hours") or "",
            "lat": c_lat, "lon": c_lon,
            "dist_m": _haversine_m((lat, lon), (c_lat, c_lon)),
        })
    for cid in by_chain:
        by_chain[cid].sort(key=lambda s: s["dist_m"])
    result = {"by_chain": by_chain, "query_point": [lat, lon], "radius_m": radius_m,
              "scanned": len(raw.get("elements", [])),
              "attribution": "OpenStreetMap contributors (ODbL)"}
    _cache_put("stores", key, result, 86400)
    return result


# ---------------------------------------------------------------- event source
def get_events(days=2, cfg=None):
    cfg = cfg or load_config()
    notes = []
    events = []
    sources = []

    if cfg.get("ics_url"):
        try:
            events += parse_ics(_http(cfg["ics_url"], timeout=30), "ical feed")
            sources.append("ical feed")
        except Exception as e:  # noqa: BLE001
            notes.append(f"ical feed failed: {type(e).__name__}: {e}")

    if cfg.get("ics_path"):
        try:
            with open(os.path.expanduser(cfg["ics_path"]), encoding="utf-8", errors="replace") as f:
                events += parse_ics(f.read(), os.path.basename(cfg["ics_path"]))
            sources.append("local .ics")
        except Exception as e:  # noqa: BLE001
            notes.append(f"local .ics failed: {type(e).__name__}: {e}")

    if cfg.get("google"):
        gev, note = _gws_events(days)
        if note:
            notes.append(f"google: {note}")
        else:
            events += gev
            sources.append("google calendar")

    if not sources:
        notes.append("no calendar connected yet")

    # keep only the requested window, drop all-day placeholders with no time
    now = datetime.now()
    horizon = now + timedelta(days=days)
    keep = []
    for e in events:
        try:
            s = datetime.fromisoformat(e["start"])
        except ValueError:
            continue
        if s < now - timedelta(hours=6) or s > horizon:
            continue
        keep.append(e)
    keep.sort(key=lambda x: x["start"])
    return {"sources": sources, "notes": notes, "events": keep,
            "fetched_at": now.isoformat(timespec="seconds")}


# --------------------------------------------------------------- meal planning
def _dt(day, hhmm):
    h, m = hhmm.split(":")
    return day.replace(hour=int(h), minute=int(m), second=0, microsecond=0)


def _default_chain(meal):
    return {"breakfast": "mcdonalds", "lunch": "chipotle", "dinner": "dominos"}.get(meal, "chipotle")


def build_plan(day=None, cfg=None, events=None):
    cfg = cfg or load_config()
    now = datetime.now()
    day = day or now
    if isinstance(day, str):
        day = datetime.fromisoformat(day)
    day = day.replace(hour=0, minute=0, second=0, microsecond=0)

    if events is None:
        events = get_events(days=2, cfg=cfg)
    timed = [e for e in events["events"] if not e.get("all_day")]

    home = geocode(cfg["home_address"]) if cfg.get("home_address") else None
    if not home or not home.get("lat"):
        home = geocode(f'{cfg.get("home_zip", "44101")}, USA')

    slots = []
    for meal, spec in cfg["meals"].items():
        w_start, w_end = _dt(day, spec["start"]), _dt(day, spec["end"])
        target = _dt(day, spec["target"])
        lead = int(spec["lead"])

        anchor = None
        for e in timed:
            s = datetime.fromisoformat(e["start"])
            en = datetime.fromisoformat(e["end"] or e["start"])
            if s <= w_end and en >= w_start:
                anchor = e
                break

        place = None
        place_source = None
        if anchor and anchor.get("location"):
            g = geocode(anchor["location"])
            if g and g.get("lat"):
                place = {"label": anchor["location"], "lat": g["lat"], "lon": g["lon"],
                         "resolved": g.get("label")}
                place_source = "event location"
            else:
                place_source = "event location un-geocodable"
        if place is None and home and home.get("lat"):
            place = {"label": cfg.get("home_address") or f'ZIP {cfg.get("home_zip")}',
                     "lat": home["lat"], "lon": home["lon"], "resolved": home.get("label")}
            place_source = place_source or "home"

        arrive_by = target
        if anchor:
            a_start = datetime.fromisoformat(anchor["start"])
            if w_start <= a_start <= w_end:
                arrive_by = a_start
        arm_at = arrive_by - timedelta(minutes=lead + 5)

        store_block = None
        chain = _default_chain(meal)
        if place:
            near = stores_near(place["lat"], place["lon"], int(cfg.get("radius_m", 2500)))
            if near.get("error"):
                store_block = {"error": near["error"]}
            else:
                best = None
                for cid, stores in near["by_chain"].items():
                    if stores and (best is None or stores[0]["dist_m"] < best[1]["dist_m"]):
                        best = (cid, stores[0], len(stores))
                if best:
                    chain = best[0]
                    store_block = {**best[1], "candidates": best[2]}
                else:
                    store_block = {"none_within_m": int(cfg.get("radius_m", 2500))}

        if now > arrive_by + timedelta(minutes=15):
            status = "past"
        elif arm_at <= now <= arrive_by + timedelta(minutes=15):
            status = "due"
        else:
            status = "upcoming"

        slots.append({
            "meal": meal,
            "window": [w_start.isoformat(timespec="minutes"), w_end.isoformat(timespec="minutes")],
            "target": target.isoformat(timespec="minutes"),
            "anchor_event": ({k: anchor[k] for k in ("summary", "location", "start", "end", "calendar")}
                             if anchor else None),
            "place": place,
            "place_source": place_source,
            "chain": chain,
            "store": store_block,
            "lead_minutes": lead,
            "arm_at": arm_at.isoformat(timespec="minutes"),
            "arrive_by": arrive_by.isoformat(timespec="minutes"),
            "status": status,
            "minutes_until_arm": int((arm_at - now).total_seconds() // 60),
        })

    return {"date": day.date().isoformat(), "generated_at": now.isoformat(timespec="seconds"),
            "sources": events["sources"], "notes": events["notes"], "slots": slots}


if __name__ == "__main__":
    import sys
    what = sys.argv[1] if len(sys.argv) > 1 else "plan"
    cfg = load_config()
    if what == "events":
        print(json.dumps(get_events(2, cfg), indent=2))
    elif what == "geo":
        print(json.dumps(geocode(" ".join(sys.argv[2:])), indent=2))
    else:
        print(json.dumps(build_plan(cfg=cfg), indent=2))
