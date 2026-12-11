"""Real unit & HTTP contract tests for Order Desk (server.py + calendar_engine.py)."""
import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import calendar_engine as CE
import server as SRV


def test_zip_to_state_mapping_and_invalid_input():
    assert SRV.zip_to_state("23451") == "VA"
    assert SRV.zip_to_state("10001") == "NY"
    assert SRV.zip_to_state("02138") == "MA"
    assert SRV.zip_to_state("19711") == "DE"
    assert SRV.zip_to_state("90210") == "CA"
    assert SRV.zip_to_state("not-a-zip") is None


def test_calendar_engine_ics_parsing_and_haversine():
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "SUMMARY:Lunch meeting\r\n"
        "DTSTART:20261211T120000\r\n"
        "DTEND:20261211T130000\r\n"
        "LOCATION:Virginia Beach, VA\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    events = CE.parse_ics(ics, calendar_name="unit-test")
    assert len(events) == 1
    assert events[0]["summary"] == "Lunch meeting"
    assert "Virginia Beach" in events[0]["location"]
    assert CE._haversine_m((36.85, -75.98), (36.85, -75.98)) == 0.0
    assert CE._haversine_m((36.85, -75.98), (36.86, -75.98)) > 1000.0


def test_http_server_index_and_tax_endpoint_ephemeral_port():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SRV.Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/tax?zip=23451")
        r = conn.getresponse()
        body = json.loads(r.read().decode())
        assert r.status == 200
        assert body["state"] == "VA"
        assert abs(body["rate"] - (SRV.STATE_RATE["VA"] / 100.0)) < 1e-6

        conn.request("GET", "/api/tax?zip=invalid")
        r2 = conn.getresponse()
        body2 = json.loads(r2.read().decode())
        assert r2.status == 200
        assert body2["state"] is None and body2["rate"] == 0.0

        conn.request("GET", "/")
        r3 = conn.getresponse()
        html = r3.read().decode("utf-8", "ignore")
        assert r3.status == 200
        assert "<html" in html.lower()
        conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
