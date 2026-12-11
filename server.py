#!/usr/bin/env python3
"""Order Desk — local backend.

Serves the single-file ordering console and two real endpoints:
  GET /api/live-status  -> pings each chain's real web endpoint, reports code/ms
  GET /api/tax?zip=NNNNN -> zips to a state/local sales-tax estimate

No mock data in here: whatever a chain's edge actually answers is what the UI shows.
"""
import json
import os
import urllib.request
import urllib.error
import time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Real, public entry points for each chain's ordering surface.
CHAINS = {
    "mcdonalds": "https://www.mcdonalds.com/us/en-us/full-menu.html",
    "tacobell":  "https://www.tacobell.com/food",
    "wendys":    "https://www.wendys.com/",
    "chipotle":  "https://www.chipotle.com/order",
    "dominos":   "https://order.dominos.com/power/store-locator?type=Delivery&z=44101",
}

# State base sales tax (percent). Local add-ons are estimated at the state rate.
STATE_RATE = {
    "AL": 4.0, "AK": 0.0, "AZ": 5.6, "AR": 6.5, "CA": 7.25, "CO": 2.9, "CT": 6.35,
    "DE": 0.0, "DC": 6.0, "FL": 6.0, "GA": 4.0, "HI": 4.0, "ID": 6.0, "IL": 6.25,
    "IN": 7.0, "IA": 6.0, "KS": 6.5, "KY": 6.0, "LA": 4.45, "ME": 5.5, "MD": 6.0,
    "MA": 6.25, "MI": 6.0, "MN": 6.875, "MS": 7.0, "MO": 4.225, "MT": 0.0,
    "NE": 5.5, "NV": 6.85, "NH": 0.0, "NJ": 6.625, "NM": 4.875, "NY": 4.0,
    "NC": 4.75, "ND": 5.0, "OH": 5.75, "OK": 4.5, "OR": 0.0, "PA": 6.0, "RI": 7.0,
    "SC": 6.0, "SD": 4.2, "TN": 7.0, "TX": 6.25, "UT": 6.1, "VT": 6.0, "VA": 5.3,
    "WA": 6.5, "WV": 6.0, "WI": 5.0, "WY": 4.0,
}
ZIP_STATE = [
    (600, 999, "PR"), (1000, 2799, "MA"), (2800, 2999, "RI"), (3000, 3899, "NH"),
    (3900, 4999, "ME"), (5000, 5999, "VT"), (6000, 6999, "CT"), (7000, 8999, "NJ"),
    (10000, 14999, "NY"), (15000, 19699, "PA"), (19700, 19999, "DE"),
    (20000, 20599, "DC"), (20600, 21999, "MD"), (22000, 24699, "VA"),
    (24700, 26899, "WV"), (27000, 28999, "NC"), (29000, 29999, "SC"),
    (30000, 31999, "GA"), (32000, 34999, "FL"), (35000, 36999, "AL"),
    (37000, 38599, "TN"), (38600, 39799, "MS"), (40000, 42799, "KY"),
    (43000, 45899, "OH"), (46000, 47999, "IN"), (48000, 49999, "MI"),
    (50000, 52899, "IA"), (53000, 54999, "WI"), (55000, 56799, "MN"),
    (57000, 57799, "SD"), (58000, 58899, "ND"), (59000, 59999, "MT"),
    (60000, 62999, "IL"), (63000, 65899, "MO"), (66000, 67999, "KS"),
    (68000, 69399, "NE"), (70000, 71499, "LA"), (71600, 72999, "AR"),
    (73000, 74999, "OK"), (75000, 79999, "TX"), (80000, 81699, "CO"),
    (82000, 83199, "WY"), (83200, 83899, "ID"), (84000, 84799, "UT"),
    (85000, 86599, "AZ"), (87000, 88499, "NM"), (88900, 89899, "NV"),
    (90000, 96199, "CA"), (96700, 96899, "HI"), (97000, 97999, "OR"),
    (98000, 99499, "WA"), (99500, 99999, "AK"),
]


def zip_to_state(z):
    try:
        n = int(z)
    except ValueError:
        return None
    for lo, hi, st in ZIP_STATE:
        if lo <= n <= hi:
            return st
    return None


def ping(url):
    t0 = time.time()
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read(1024)
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:  # noqa: BLE001 - network surface, report verbatim
        return {"http": None, "ms": int((time.time() - t0) * 1000),
                "error": type(e).__name__}
    return {"http": code, "ms": int((time.time() - t0) * 1000), "error": None}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        if p.path == "/api/live-status":
            out = {}
            for name, url in CHAINS.items():
                out[name] = {"url": url, **ping(url)}
            return self._json({"checked_at": time.strftime("%H:%M:%S"), "chains": out})

        if p.path == "/api/tax":
            z = (parse_qs(p.query).get("zip") or [""])[0]
            st = zip_to_state(z)
            if not st:
                return self._json({"zip": z, "state": None, "rate": 0.0,
                                   "label": "unknown ZIP"}, 200)
            return self._json({"zip": z, "state": st,
                               "rate": round(STATE_RATE.get(st, 0.0) / 100, 4),
                               "label": f"{st} base rate"})

        if p.path == "/":
            self.path = "/index.html"
        return super().do_GET()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8196"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"order-desk on http://127.0.0.1:{port}  (lan/tailnet: http://0.0.0.0:{port})")
    srv.serve_forever()
