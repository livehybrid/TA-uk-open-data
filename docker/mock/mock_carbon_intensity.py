#!/usr/bin/env python3
"""Mock Carbon Intensity API (api.carbonintensity.org.uk) for the integration tests.

Synthetic data only. It covers what the real API cannot produce on demand: a known
dataset, 429 and 5xx answers, an empty window.

Endpoints, shaped like the real API (every time is UTC, "YYYY-MM-DDTHH:MMZ"):
  GET /intensity/{from}/{to}            national forecast and actual per half hour
  GET /generation/{from}/{to}           national generation mix per half hour
  GET /regional/intensity/{from}/{to}   18 regions per half hour: intensity and mix

The window follows the request. Every half-hour period from the one containing {from}
up to, but not including, the one starting at {to} is returned. A range over 14 days or a
{to} before {from} is a 400, as is an unparseable date. The response is a pure function
of the request and the period (see below), so a test can compute what any window holds.

Data is a pure function of the period number n = epoch // 1800:
  forecast  = 80 + (n * 37) % 160
  actual    = forecast + (n * 13) % 21 - 10, or null while the period is still running
              (period end after the mock's clock), as the real API does
  region r  = forecast + 3 * r, and its own generation mix
The index band follows the intensity: <40 very low, <120 low, <200 moderate, <280 high,
else very high.

Profiles are a path prefix, /p/<profile>/..., so a base URL of http://mock:8080/p/flaky-x
selects one for every request the add-on makes. The name after the dash is free, and
each distinct name keeps its own counters:
  (none)         normal
  flaky-<name>   the first request to each endpoint answers 429 (Retry-After: 1), the
                 second 503, the rest are normal
  down-<name>    every request answers 503
  empty-<name>   every request answers 200 with {"data": []}
  genfail-<name> the first /generation request answers 503, everything else is normal

Test helpers (no profile prefix):
  GET /__mock/requests   every API request: path, from, to, status, profile, time, and for
                         a 200 the periods handed out (from, to, actual, finished)
  GET /__mock/info       constants of the dataset
  GET /__mock/health
"""
import json
import os
import re
import threading
import time
import urllib.parse
from calendar import timegm
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PERIOD = 1800
MAX_RANGE = 14 * 86400
FUELS = ("biomass", "coal", "imports", "gas", "nuclear", "other", "hydro", "solar", "wind")
REGIONS = [
    (1, "Scottish Hydro Electric Power Distribution", "North Scotland"),
    (2, "SP Distribution", "South Scotland"),
    (3, "Electricity North West", "North West England"),
    (4, "NPG North East", "North East England"),
    (5, "NPG Yorkshire", "Yorkshire"),
    (6, "SP Manweb", "North Wales, Merseyside and Cheshire"),
    (7, "Western Power Distribution South Wales", "South Wales"),
    (8, "Western Power Distribution West Midlands", "West Midlands"),
    (9, "Western Power Distribution East Midlands", "East Midlands"),
    (10, "UK Power Networks East", "East England"),
    (11, "Western Power Distribution South West", "South West England"),
    (12, "Southern Electric Power Distribution", "South England"),
    (13, "UK Power Networks London", "London"),
    (14, "UK Power Networks South East", "South East England"),
    (15, "England", "England"),
    (16, "Scotland", "Scotland"),
    (17, "Wales", "Wales"),
    (18, "GB", "GB"),
]
PATH_RE = re.compile(r"^(?:/p/([A-Za-z0-9_.-]+))?/(intensity|generation|regional/intensity)/([^/]+)/([^/]+)$")
PROFILE_RE = re.compile(r"^(flaky|down|empty|genfail)-")

REQUESTS = []
SEEN = {}
LOCK = threading.Lock()


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(epoch))


def parse_iso(text):
    return timegm(time.strptime(text, "%Y-%m-%dT%H:%MZ"))


def forecast(n, region=0):
    return 80 + (n * 37) % 160 + 3 * region


def actual(n):
    return forecast(n) + (n * 13) % 21 - 10


def band(value):
    for limit, name in ((40, "very low"), (120, "low"), (200, "moderate"), (280, "high")):
        if value < limit:
            return name
    return "very high"


def mix(n, seed=0):
    weights = [((n + 1 + seed) * (i + 3) * 2654435761) % 97 + 1 for i in range(len(FUELS))]
    total = sum(weights)
    perc = [round(100.0 * w / total, 1) for w in weights]
    perc[-1] = round(100.0 - sum(perc[:-1]), 1)
    return [{"fuel": f, "perc": p} for f, p in zip(FUELS, perc)]


def period_starts(frm, to):
    """Start epochs of the periods from the one containing frm up to (excluding) the one at `to`."""
    first = frm - frm % PERIOD
    last = to - 1 if to > frm else frm
    return list(range(first, last - last % PERIOD + PERIOD, PERIOD))


def period_row(kind, start, now):
    n = start // PERIOD
    end = start + PERIOD
    row = {"from": iso(start), "to": iso(end)}
    finished = end <= now
    if kind == "intensity":
        a = actual(n) if finished else None
        row["intensity"] = {"forecast": forecast(n), "actual": a, "index": band(forecast(n))}
    elif kind == "generation":
        row["generationmix"] = mix(n)
    else:
        row["regions"] = [
            {"regionid": rid, "dnoregion": dno, "shortname": short,
             "intensity": {"forecast": forecast(n, rid), "index": band(forecast(n, rid))},
             "generationmix": mix(n, rid)}
            for rid, dno, short in REGIONS
        ]
    return row, finished


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, status=200, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _record(self, **entry):
        with LOCK:
            entry["n"] = len(REQUESTS) + 1
            entry["t"] = time.time()
            REQUESTS.append(entry)

    def _fail(self, entry, status, message, headers=None):
        self._record(status=status, **entry)
        self._send({"error": {"code": "%d" % status, "message": message}}, status, headers)

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/__mock/requests":
            with LOCK:
                return self._send({"data": list(REQUESTS)})
        if path == "/__mock/info":
            return self._send({"period_seconds": PERIOD, "max_range_days": 14, "regions": [r[0] for r in REGIONS],
                               "fuels": list(FUELS), "now": time.time()})
        if path == "/__mock/health":
            return self._send({"ok": True})

        m = PATH_RE.match(path)
        if not m:
            return self._fail({"path": path, "kind": None, "profile": None, "from": None, "to": None}, 404, "Not found")
        profile, kind, raw_from, raw_to = m.groups()
        entry = {"path": path, "kind": kind, "profile": profile, "from": raw_from, "to": raw_to}

        pm = PROFILE_RE.match(profile or "")
        mode = pm.group(1) if pm else "normal"
        if mode == "down":
            return self._fail(entry, 503, "Service unavailable")
        if mode == "genfail" and kind == "generation":
            with LOCK:
                seen = SEEN.get((profile, kind), 0)
                SEEN[(profile, kind)] = seen + 1
            if seen == 0:
                return self._fail(entry, 503, "Service unavailable")
        if mode == "flaky":
            with LOCK:
                seen = SEEN.get((profile, kind), 0)
                SEEN[(profile, kind)] = seen + 1
            if seen == 0:
                return self._fail(entry, 429, "Too many requests", {"Retry-After": "1"})
            if seen == 1:
                return self._fail(entry, 503, "Service unavailable")

        try:
            frm, to = parse_iso(raw_from), parse_iso(raw_to)
        except ValueError:
            return self._fail(entry, 400, "Please enter valid date, format YYYY-MM-DDTHH:MMZ")
        if to < frm:
            return self._fail(entry, 400, "End date must be after start date")
        if to - frm > MAX_RANGE:
            return self._fail(entry, 400, "Date range must not be longer than 14 days")

        now = time.time()
        served, rows = [], []
        if mode != "empty":
            for start in period_starts(frm, to):
                row, finished = period_row(kind, start, now)
                rows.append(row)
                a = row["intensity"]["actual"] if kind == "intensity" else None
                served.append({"from": row["from"], "to": row["to"], "finished": finished, "actual": a})
        self._record(status=200, served=served, **entry)
        self._send({"data": rows})

    def log_message(self, fmt, *args):
        pass  # /__mock/requests holds the request log


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("MOCK_PORT", "8080"))), Handler).serve_forever()
