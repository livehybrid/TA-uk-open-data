"""
End to end against a mock Carbon Intensity API (docker/mock/mock_carbon_intensity.py).

The live tests (test_live_*) prove the add-on against the real upstream. They cannot make
the upstream fail, replay a known dataset or count what was handed out. This module runs
the real inputs inside splunkd against a mock whose data is a pure function of the
request, then checks the index against the mock.

Oracle. What the add-on should have indexed is read from the mock: GET /__mock/requests
lists every request with the periods it handed out, and the same API answers a direct
query for the field values. Nothing here reads the add-on's own log, except to confirm an
error was reported. The window is checked against the test's own clock.

How a "run" is counted: an input is created with a short interval and splunkd runs it
again each interval. The test waits until the mock has seen the requests of N runs, then
disables the input and lets indexing settle.

The add-on is pointed at the mock through ta_uk_open_data_endpoints.conf [carbonintensity]
base_url, written over REST into the app's local/. A profile (/p/<profile>) selects the
mock's behaviour and keeps the request log of one test apart from the next. There is no
credential in this add-on (the API is open), so there is no secret to keep out of the logs.

Two tests are strict xfails: they state what the add-on should do and it does not today
(see their reasons). They fail the suite if they ever pass, so the fix must remove the mark.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter

import pytest

APP = "TA-uk-open-data"
INDEX = "main"
APP_NS = f"/servicesNS/nobody/{APP}/data/inputs"
ENDPOINTS = f"/servicesNS/nobody/{APP}/configs/conf-ta_uk_open_data_endpoints"
MOCK = os.environ.get("MOCK_URL", "http://127.0.0.1:8082").rstrip("/")
# The mock as splunkd reaches it (a compose service), not as the runner does.
MOCK_IN_SPLUNK = os.environ.get("MOCK_URL_IN_SPLUNK", "http://mock:8080").rstrip("/")

INTERVAL = 30
PERIOD = 1800
LOOKBACK_DAYS = 1


# ------------------------------------------------------------------ the mock

def mock_get(path):
    with urllib.request.urlopen(MOCK + path, timeout=30) as r:
        return json.loads(r.read().decode())


def mock_status(path):
    try:
        with urllib.request.urlopen(MOCK + path, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code


def mock_log(profile, kind=None):
    rows = [r for r in mock_get("/__mock/requests")["data"] if r.get("profile") == profile]
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    return sorted(rows, key=lambda r: r["n"])


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(epoch))


def epoch(text):
    from calendar import timegm
    return timegm(time.strptime(text, "%Y-%m-%dT%H:%MZ"))


@pytest.fixture(scope="module")
def mock():
    try:
        assert mock_get("/__mock/health")["ok"]
    except Exception as exc:  # noqa: BLE001 - any failure to reach the mock
        if os.environ.get("CI"):
            pytest.fail(f"the mock upstream is not reachable at {MOCK}: {exc!r}")
        pytest.skip(f"no mock upstream at {MOCK} (docker compose up mock): {exc!r}")
    return mock_get("/__mock/info")


# ------------------------------------------------------------------ splunk helpers

def wait_for(predicate, timeout, every=3, what="condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(every)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


@pytest.fixture(scope="module")
def endpoint(splunk, mock):
    """Point the add-on at the mock; remove the override afterwards."""
    def point(profile):
        data = {"base_url": f"{MOCK_IN_SPLUNK}/p/{profile}"}
        st, body = splunk.request("POST", f"{ENDPOINTS}/carbonintensity", data=data)
        if st == 404:
            st, body = splunk.request("POST", ENDPOINTS, data={"name": "carbonintensity", **data})
        assert st in (200, 201), f"write the carbonintensity endpoint override -> {st}: {body[:300]}"
    yield point
    splunk.request("DELETE", f"{ENDPOINTS}/carbonintensity")


class Inputs:
    """Inputs created by one test, removed at the end."""

    def __init__(self, splunk):
        self.splunk = splunk
        self.created = []

    def create(self, kind, name, **params):
        data = {"name": name, "index": INDEX, "interval": str(INTERVAL), "lookback_days": str(LOOKBACK_DAYS), **params}
        st, body = self.splunk.request("POST", f"{APP_NS}/{kind}", data=data)
        assert st in (200, 201), f"create {kind}/{name} -> {st}: {body[:300]}"
        self.created.append((kind, name))
        st, body = self.splunk.request("POST", f"{APP_NS}/{kind}/{name}/enable")
        assert st in (200, 201), f"enable {kind}/{name} -> {st}: {body[:300]}"

    def disable_all(self):
        for kind, name in self.created:
            self.splunk.request("POST", f"{APP_NS}/{kind}/{name}/disable")

    def delete_all(self):
        for kind, name in self.created:
            self.splunk.request("DELETE", f"{APP_NS}/{kind}/{name}")


@pytest.fixture
def inputs(splunk):
    box = Inputs(splunk)
    yield box
    box.disable_all()
    box.delete_all()


def new_profile(mode):
    return f"{mode}-{uuid.uuid4().hex[:8]}"


def events(splunk, kind, name, sourcetype):
    rows = splunk.search(
        f'search index={INDEX} source="{kind}://{name}" sourcetype="{sourcetype}" | table _raw',
        earliest="-15y", latest="+1d", count=0,
    )
    return [json.loads(r["_raw"]) for r in rows]


def settle(splunk, profile, watch):
    """After disabling: no new mock request for a while, then the indexed counts stop moving."""
    def quiet():
        n = len(mock_log(profile))
        time.sleep(12)
        return n == len(mock_log(profile))
    wait_for(quiet, 120, every=1, what="the inputs to stop calling the mock")
    last = None
    for _ in range(12):
        now = tuple(len(events(splunk, *w)) for w in watch)
        if now == last:
            return now
        last = now
        time.sleep(5)
    return last


def ok_requests(profile, kind):
    return [r for r in mock_log(profile, kind) if r["status"] == 200]


# ------------------------------------------------------------------ the mock itself

def test_mock_honours_the_request(mock):
    """A mock that ignored its parameters would hide windowing bugs (the Octopus mock did)."""
    base = "/p/normal-self/intensity/"
    three = mock_get(base + "2026-06-01T10:00Z/2026-06-01T13:00Z")["data"]
    assert [p["from"] for p in three] == ["2026-06-01T10:00Z", "2026-06-01T10:30Z", "2026-06-01T11:00Z",
                                          "2026-06-01T11:30Z", "2026-06-01T12:00Z", "2026-06-01T12:30Z"]
    # {from} inside a period returns that period; the period starting at {to} is not included.
    mid = mock_get(base + "2026-06-01T10:10Z/2026-06-01T11:10Z")["data"]
    assert [p["from"] for p in mid] == ["2026-06-01T10:00Z", "2026-06-01T10:30Z", "2026-06-01T11:00Z"]
    # The same period carries the same values whichever window asked for it.
    assert three[0] == mid[0] and three[1] == mid[1]
    assert mock_get(base + "2026-06-01T10:00Z/2026-06-01T13:00Z")["data"] == three
    # Both ends are honoured, and the regional and generation endpoints follow suit.
    assert len(mock_get("/p/normal-self/generation/2026-06-01T10:00Z/2026-06-01T12:00Z")["data"]) == 4
    regional = mock_get("/p/normal-self/regional/intensity/2026-06-01T10:00Z/2026-06-01T11:00Z")["data"]
    assert len(regional) == 2 and len(regional[0]["regions"]) == 18
    assert mock_status(base + "2026-06-01T10:00Z/2026-06-20T10:00Z") == 400, "a range over 14 days is refused"
    assert mock_status(base + "2026-06-01T10:00Z/2026-05-31T10:00Z") == 400, "to before from is refused"
    assert mock_status(base + "yesterday/today") == 400


# ------------------------------------------------------------------ two runs, normal profile

@pytest.fixture(scope="module")
def two_runs(splunk, endpoint):
    """National and regional inputs, two runs each, against the normal profile."""
    profile = new_profile("normal")
    endpoint(profile)
    box = Inputs(splunk)
    nat, reg = f"mock_nat_{profile[-8:]}", f"mock_reg_{profile[-8:]}"
    t_start = time.time()
    try:
        box.create("carbon_intensity", nat)
        box.create("carbon_intensity_regional", reg, regions="1, 13")

        def two_runs_seen():
            return all(len(ok_requests(profile, k)) >= 2 for k in ("intensity", "generation", "regional/intensity"))
        wait_for(two_runs_seen, 300, what="two runs of each input to reach the mock")
        box.disable_all()
        watch = (("carbon_intensity", nat, "carbonintensity:national"),
                 ("carbon_intensity", nat, "carbonintensity:generation"),
                 ("carbon_intensity_regional", reg, "carbonintensity:regional"))
        settle(splunk, profile, watch)
        data = {
            "profile": profile, "t_start": t_start, "nat": nat, "reg": reg,
            "national": events(splunk, "carbon_intensity", nat, "carbonintensity:national"),
            "generation": events(splunk, "carbon_intensity", nat, "carbonintensity:generation"),
            "regional": events(splunk, "carbon_intensity_regional", reg, "carbonintensity:regional"),
        }
        yield data
    finally:
        box.disable_all()
        box.delete_all()


def served(profile, kind):
    """{period_from: [served entry, ...]} over every 200 answer, and the first answer's entries."""
    out = {}
    for req in ok_requests(profile, kind):
        for p in req["served"]:
            out.setdefault(p["from"], []).append(p)
    return out


def test_first_run_asks_for_the_lookback_window(two_runs):
    first = ok_requests(two_runs["profile"], "intensity")[0]
    # The test's own clock: the window opens LOOKBACK_DAYS before the input was created
    # (a minute of slack for the minute-resolution timestamp and for splunkd's start-up).
    want = two_runs["t_start"] - LOOKBACK_DAYS * 86400
    assert abs(epoch(first["from"]) - want) <= 150, f"first request from={first['from']}, wanted about {iso(want)}"
    assert abs(epoch(first["to"]) - time.time()) <= 900, f"first request to={first['to']} is not about now"
    finished = [p for p in first["served"] if p["finished"]]
    assert len(finished) >= 47, f"the mock handed out only {len(finished)} finished periods for a one day window"


def test_national_finished_periods_indexed_once_with_their_actual(two_runs):
    profile = two_runs["profile"]
    first = ok_requests(profile, "intensity")[0]
    done_at_first = {p["from"] for p in first["served"] if p["finished"]}
    with_actual = Counter(e["from"] for e in two_runs["national"] if e["actual"] is not None)
    assert set(with_actual) >= done_at_first, f"periods the mock handed out but nothing indexed: {sorted(done_at_first - set(with_actual))[:5]}"
    twice = {k: v for k, v in with_actual.items() if v != 1}
    assert not twice, f"periods indexed with an actual more or less than once: {twice}"
    # What was indexed is what the mock holds: ask the mock directly for the same window.
    lo, hi = min(with_actual), max(with_actual)
    oracle = {p["from"]: p for p in mock_get(f"/p/oracle-nat/intensity/{lo}/{iso(epoch(hi) + 60)}")["data"]}
    for e in two_runs["national"]:
        if e["actual"] is None:
            continue
        want = oracle[e["from"]]
        assert (e["to"], e["forecast"], e["actual"], e["carbon_index"]) == (
            want["to"], want["intensity"]["forecast"], want["intensity"]["actual"], want["intensity"]["index"]), e["from"]


def test_generation_periods_finished_at_the_first_run_are_indexed_once_per_fuel(two_runs, mock):
    profile = two_runs["profile"]
    first = ok_requests(profile, "generation")[0]
    done_at_first = {p["from"] for p in first["served"] if p["finished"]}
    counts = Counter((e["from"], e["fuel"]) for e in two_runs["generation"])
    for period in done_at_first:
        for fuel in mock["fuels"]:
            assert counts[(period, fuel)] == 1, f"{period} {fuel} indexed {counts[(period, fuel)]} times"
    lo, hi = min(done_at_first), max(done_at_first)
    oracle = {p["from"]: {m["fuel"]: m["perc"] for m in p["generationmix"]}
              for p in mock_get(f"/p/oracle-gen/generation/{lo}/{iso(epoch(hi) + 60)}")["data"]}
    for e in two_runs["generation"]:
        if e["from"] in oracle:
            assert e["perc"] == oracle[e["from"]][e["fuel"]], (e["from"], e["fuel"])


def test_checkpoint_resumes_the_second_run(two_runs):
    profile = two_runs["profile"]
    nat = ok_requests(profile, "intensity")
    # National: the checkpoint is the newest period that had an actual.
    newest_actual = max(p["from"] for p in nat[0]["served"] if p["actual"] is not None)
    assert nat[1]["from"] == newest_actual, f"second national run asked from {nat[1]['from']}, not the checkpoint {newest_actual}"
    gen = ok_requests(profile, "generation")
    assert gen[1]["from"] == newest_actual
    # Regional: the checkpoint is the newest finished period.
    reg = ok_requests(profile, "regional/intensity")
    newest_finished = max(p["from"] for p in reg[0]["served"] if p["finished"])
    assert reg[1]["from"] == newest_finished, f"second regional run asked from {reg[1]['from']}, not {newest_finished}"
    # Nothing after the first run goes back over the day.
    for kind_requests in (nat, gen, reg):
        for later in kind_requests[1:]:
            span = epoch(later["to"]) - epoch(later["from"])
            assert span < 2 * 3600, f"a later run asked for {span} s of data: {later['from']}..{later['to']}"


def test_regional_indexes_every_finished_period_once_for_the_chosen_regions(two_runs):
    profile = two_runs["profile"]
    finished = {p["from"] for r in ok_requests(profile, "regional/intensity") for p in r["served"] if p["finished"]}
    assert len(finished) >= 47
    counts = Counter((e["from"], e["regionid"]) for e in two_runs["regional"])
    assert {rid for _, rid in counts} == {1, 13}, f"regions indexed: {sorted({rid for _, rid in counts})}"
    assert {f for f, _ in counts} == finished, (
        f"periods only in the mock: {sorted(finished - {f for f, _ in counts})[:5]}; "
        f"periods only in the index (not finished?): {sorted({f for f, _ in counts} - finished)[:5]}")
    assert set(counts.values()) == {1}, f"indexed more than once: { {k: v for k, v in counts.items() if v != 1} }"
    lo, hi = min(finished), max(finished)
    oracle = {p["from"]: {r["regionid"]: r for r in p["regions"]}
              for p in mock_get(f"/p/oracle-reg/regional/intensity/{lo}/{iso(epoch(hi) + 60)}")["data"]}
    for e in two_runs["regional"]:
        want = oracle[e["from"]][e["regionid"]]
        mix = {m["fuel"]: m["perc"] for m in want["generationmix"]}
        assert (e["shortname"], e["forecast"], e["carbon_index"], e["gen_wind"], e["gen_gas"]) == (
            want["shortname"], want["intensity"]["forecast"], want["intensity"]["index"], mix["wind"], mix["gas"]), e["from"]


@pytest.mark.xfail(strict=True, reason=(
    "carbon_intensity indexes the half hour in progress on every run (its actual is null, so the "
    "checkpoint stays behind it) and writes the generation mix of every period after the checkpoint "
    "again. Two runs inside one half hour index it twice. Fixed when the period is skipped until it "
    "has finished, or the checkpoint follows it; then remove this mark."))
def test_national_and_generation_no_event_indexed_twice(two_runs):
    first = ok_requests(two_runs["profile"], "intensity")[0]
    if all(p["finished"] for p in first["served"]):
        # A run in the first minute of a half hour asks up to the minute the period starts, which the
        # API leaves out, so nothing is in progress. Not the case this test is about.
        pytest.skip("the first run started in the first minute of a half hour: no period was in progress")
    raw = Counter(json.dumps(e, sort_keys=True) for e in two_runs["national"] + two_runs["generation"])
    repeated = {k: v for k, v in raw.items() if v > 1}
    assert not repeated, f"{len(repeated)} national or generation events were indexed more than once"


# ------------------------------------------------------------------ upstream failures

def test_429_then_503_then_recovery_loses_and_repeats_nothing(splunk, endpoint, inputs):
    profile = new_profile("flaky")
    endpoint(profile)
    reg = f"mock_flaky_{profile[-8:]}"
    t_start = time.time()
    inputs.create("carbon_intensity_regional", reg, interval="20", regions="13")
    wait_for(lambda: len(mock_log(profile, "regional/intensity")) >= 3, 200, what="429, 503 and a good answer")
    inputs.disable_all()
    settle(splunk, profile, (("carbon_intensity_regional", reg, "carbonintensity:regional"),))

    log = mock_log(profile, "regional/intensity")
    assert [r["status"] for r in log[:3]] == [429, 503, 200], [r["status"] for r in log]
    # One request per run: a failure is not retried in a loop inside the run.
    gaps = [b["t"] - a["t"] for a, b in zip(log, log[1:3])]
    assert min(gaps) >= 12, f"requests only {gaps} s apart on a 20 s interval: the input is retrying in a tight loop"
    # The failed runs did not move the checkpoint: the recovered run still covers the whole day.
    good = ok_requests(profile, "regional/intensity")[0]
    assert abs(epoch(good["from"]) - (t_start - LOOKBACK_DAYS * 86400)) <= 300, good["from"]
    finished = {p["from"] for r in ok_requests(profile, "regional/intensity") for p in r["served"] if p["finished"]}
    got = Counter(e["from"] for e in events(splunk, "carbon_intensity_regional", reg, "carbonintensity:regional"))
    assert set(got) == finished and len(finished) >= 47, f"missing {sorted(finished - set(got))[:5]}, extra {sorted(set(got) - finished)[:5]}"
    assert set(got.values()) == {1}, f"periods indexed more than once: { {k: v for k, v in got.items() if v != 1} }"
    # The failures were reported, not swallowed (the log is only used to confirm that).
    errors = splunk.search(
        f'search index=_internal source=*splunkd.log* "carbon_intensity_regional[carbon_intensity_regional://{reg}]" "fetch/index failed"',
        earliest="-30m", count=50)
    texts = " ".join(r.get("_raw", "") for r in errors)
    assert "429" in texts and "503" in texts, f"the input did not report both failures: {texts[:300]!r}"


def test_upstream_down_indexes_nothing_and_reports_it(splunk, endpoint, inputs):
    profile = new_profile("down")
    endpoint(profile)
    name = f"mock_down_{profile[-8:]}"
    inputs.create("carbon_intensity", name, interval="20")
    wait_for(lambda: len(mock_log(profile, "intensity")) >= 2, 150, what="two failing runs")
    inputs.disable_all()
    settle(splunk, profile, (("carbon_intensity", name, "carbonintensity:national"),))
    log = mock_log(profile)
    assert {r["status"] for r in log} == {503}
    # A failed first request must not go on to the second endpoint or index anything.
    assert {r["kind"] for r in log} == {"intensity"}
    for st in ("carbonintensity:national", "carbonintensity:generation"):
        assert events(splunk, "carbon_intensity", name, st) == []
    errors = splunk.search(
        f'search index=_internal source=*splunkd.log* "carbon_intensity[carbon_intensity://{name}]" "fetch/index failed" "503"',
        earliest="-30m", count=50)
    assert errors, "the input did not report the 503"


def test_empty_window_indexes_nothing_and_does_not_move_the_checkpoint(splunk, endpoint, inputs):
    profile = new_profile("empty")
    endpoint(profile)
    nat, reg = f"mock_empty_nat_{profile[-8:]}", f"mock_empty_reg_{profile[-8:]}"
    inputs.create("carbon_intensity", nat, interval="20")
    inputs.create("carbon_intensity_regional", reg, interval="20")
    wait_for(lambda: all(len(mock_log(profile, k)) >= 2 for k in ("intensity", "regional/intensity")), 150, what="two runs each")
    inputs.disable_all()
    settle(splunk, profile, (("carbon_intensity", nat, "carbonintensity:national"),
                             ("carbon_intensity_regional", reg, "carbonintensity:regional")))
    assert events(splunk, "carbon_intensity", nat, "carbonintensity:national") == []
    assert events(splunk, "carbon_intensity_regional", reg, "carbonintensity:regional") == []
    for kind in ("intensity", "regional/intensity"):
        log = mock_log(profile, kind)
        assert {r["status"] for r in log} == {200}
        # Nothing was handed out, so the checkpoint stays at zero and the window stays a day wide.
        for r in log:
            assert epoch(r["to"]) - epoch(r["from"]) >= LOOKBACK_DAYS * 86400 - 300, (kind, r["from"], r["to"])
    errors = splunk.search(
        f'search index=_internal source=*splunkd.log* "[carbon_intensity://{nat}]" "failed"', earliest="-30m", count=10)
    assert not errors, "an empty answer was reported as a failure"


@pytest.mark.xfail(strict=True, reason=(
    "carbon_intensity writes the national events, then asks for the generation mix; if that request "
    "fails it logs the error and leaves the checkpoint where it was, so the next run writes every "
    "national event again. Fixed when the checkpoint is saved after the events of a request are "
    "written, or both requests are made before anything is written; then remove this mark."))
def test_generation_failure_after_national_events_does_not_duplicate_them(splunk, endpoint, inputs):
    profile = new_profile("genfail")
    endpoint(profile)
    name = f"mock_genfail_{profile[-8:]}"
    inputs.create("carbon_intensity", name, interval="20")
    wait_for(lambda: len(ok_requests(profile, "generation")) >= 1, 200, what="the generation request to recover")
    inputs.disable_all()
    settle(splunk, profile, (("carbon_intensity", name, "carbonintensity:national"),))
    statuses = [r["status"] for r in mock_log(profile, "generation")]
    assert statuses[0] == 503 and statuses[-1] == 200, statuses
    first = ok_requests(profile, "intensity")[0]
    done = {p["from"] for p in first["served"] if p["finished"]}
    counts = Counter(e["from"] for e in events(splunk, "carbon_intensity", name, "carbonintensity:national") if e["actual"] is not None)
    twice = {k: v for k, v in counts.items() if k in done and v != 1}
    assert not twice, f"{len(twice)} finished periods indexed more than once after the generation failure"
