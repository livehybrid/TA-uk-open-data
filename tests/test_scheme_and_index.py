"""
Network-free unit tests for the modular input scripts (no Splunk, no docker).

* The scheme must not declare any argument Splunk reserves (Splunk 10.9 rejects
  'index' with "Endpoint argument 'index' is an internal argument").
* stream_events must still write events to the index in the input item.

Needs the splunk-sdk (splunklib): the built app's lib/ (stage/ in CI, output/ after a\nlocal ucc-gen build) is put on the path when present.
"""
from __future__ import annotations

import importlib
import os
import sys
import xml.etree.ElementTree as ET

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BIN = os.path.join(ROOT, "package", "bin")
sys.path.insert(0, BIN)
# splunklib, solnlib and requests are vendored by ucc-gen into the built app's
# lib/, not into package/lib (which holds only requirements.txt). CI builds the
# app into stage/ before pytest runs; a local `ucc-gen build` writes output/.
for _lib in (os.path.join(ROOT, "stage", "TA-uk-open-data", "lib"),
             os.path.join(ROOT, "output", "TA-uk-open-data", "lib")):
    if os.path.isdir(_lib):
        sys.path.insert(1, _lib)
        break

RESERVED = {"index", "host", "source", "sourcetype", "interval", "disabled"}
SCRIPTS = {
    "nhs_ae": "NhsAE",
    "carbon_intensity": "CarbonIntensity",
    "carbon_intensity_regional": "CarbonIntensityRegional",
    "nhs_ambulance": "NhsAmbulance",
}


def _load(module):
    return importlib.import_module(module)


def _script(module):
    mod = _load(module)
    cls = [v for k, v in vars(mod).items()
           if isinstance(v, type) and v.__module__ == mod.__name__ and hasattr(v, "get_scheme")]
    assert len(cls) == 1, cls
    return mod, cls[0]()


@pytest.mark.parametrize("module", SCRIPTS)
def test_scheme_declares_no_reserved_argument(module):
    _, script = _script(module)
    # Go through the generated XML, as splunkd does, not the Python list.
    xml = ET.tostring(script.get_scheme().to_xml(), encoding="unicode")
    names = [a.get("name") for a in ET.fromstring(xml).iter("arg")]
    assert names, "scheme declares no arguments at all; test would be vacuous"
    assert not RESERVED & set(names), "reserved argument(s) declared: %s" % sorted(RESERVED & set(names))


class FakeEW:
    def __init__(self):
        self.events, self.logs = [], []

    def write_event(self, ev):
        self.events.append(ev)

    def log(self, severity, msg):
        self.logs.append((severity, msg))


class FakeInputs:
    def __init__(self, items, ckdir):
        self.inputs = items
        self.metadata = {"checkpoint_dir": str(ckdir)}


def _run(script, items, tmp_path):
    ew = FakeEW()
    script.stream_events(FakeInputs(items, tmp_path), ew)
    return ew


NHS_PAGE = '<a href="/files/April-2026-Revised-CSV.csv">csv</a>'
NHS_CSV = (
    "Period,Org Code,Parent Org,Org name,A&E attendances Type 1,A&E attendances Type 2,"
    "A&E attendances Other A&E Department,Attendances over 4hrs Type 1,"
    "Attendances over 4hrs Type 2,Attendances over 4hrs Other Department\n"
    "APRIL 2026,RAA,Y56,Some Trust,100,10,5,20,1,0\n"
    "APRIL 2026,TOTAL,,England,100,10,5,20,1,0\n"
)


@pytest.mark.parametrize("item,expected", [
    ({"index": "custom_nhs", "financial_years": "2026-27"}, "custom_nhs"),
    ({"financial_years": "2026-27"}, "nhsengland"),
])
def test_nhs_ae_writes_to_item_index(monkeypatch, tmp_path, item, expected):
    mod, script = _script("nhs_ae")
    monkeypatch.setattr(mod, "_fetch_text",
                        lambda url, timeout: NHS_PAGE if url.endswith("/") else NHS_CSV)
    ew = _run(script, {"nhs_ae://t": item}, tmp_path)
    assert ew.events, "no events written; logs: %s" % ew.logs
    assert {e.index for e in ew.events} == {expected}


@pytest.mark.parametrize("item,expected", [
    ({"index": "custom_carbon"}, "custom_carbon"),
    ({}, "carbonintensity"),
])
def test_carbon_intensity_writes_to_item_index(monkeypatch, tmp_path, item, expected):
    mod, script = _script("carbon_intensity")
    now = mod.time.time()
    stamp = mod._iso(now - 3600)

    def fake_get(url):
        if "/generation/" in url:
            return {"data": [{"from": stamp, "to": stamp,
                              "generationmix": [{"fuel": "wind", "perc": 40.0}]}]}
        return {"data": [{"from": stamp, "to": stamp,
                          "intensity": {"forecast": 100, "actual": 90, "index": "low"}}]}

    monkeypatch.setattr(mod, "_get", fake_get)
    ew = _run(script, {"carbon_intensity://t": dict(item)}, tmp_path)
    assert len(ew.events) == 2, "logs: %s" % ew.logs
    assert {e.index for e in ew.events} == {expected}
