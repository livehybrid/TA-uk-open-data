import import_declare_test  # noqa: F401  (path bootstrap — must be first)

import configparser
import json
import os
import re
import sys
import time
import urllib.request
from calendar import timegm

from splunklib.modularinput import Argument, Event, EventWriter, Scheme, Script

API = "https://api.carbonintensity.org.uk"
ENDPOINTS_CONF = "ta_uk_open_data_endpoints"
ST_NATIONAL = "carbonintensity:national"
ST_GENERATION = "carbonintensity:generation"
MAX_WAIT_FOR_ACTUAL = 6 * 3600  # a finished period still without an actual after this is skipped


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(epoch))


def _epoch(iso):
    # "2026-05-09T17:30Z"
    return timegm(time.strptime(iso.replace("Z", "GMT"), "%Y-%m-%dT%H:%M%Z"))


def api_base():
    """Where api.carbonintensity.org.uk is fetched from: the real API unless overridden.

    An optional app conf, ta_uk_open_data_endpoints.conf, stanza [carbonintensity],
    key base_url, replaces the scheme and host of every Carbon Intensity request
    (the same override the NHS inputs have under [nhs]). Read from default/ then
    local/ of this app on every call. Absent or empty means the real API. Used for
    a mirror or proxy, and by CI, which points it at a mock upstream.
    """
    app = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    conf = configparser.ConfigParser(interpolation=None)
    conf.read([os.path.join(app, d, ENDPOINTS_CONF + ".conf") for d in ("default", "local")])
    value = conf.get("carbonintensity", "base_url", fallback="").strip()
    if not value:
        return API
    if not re.match(r"^https?://[^/]+", value):
        raise ValueError("%s.conf [carbonintensity] base_url must be an http(s) URL, got %r" % (ENDPOINTS_CONF, value))
    return value.rstrip("/")


def _get(url):
    """Fetch and parse JSON using the standard library.

    Avoids ``requests``: the modular input runs under Splunk's bundled Python
    (3.9 on Splunk 10.0/10.1), and modern ``requests`` releases use PEP 604
    ``X | Y`` annotations that are evaluated at import time and fail on < 3.10,
    which crashes scheme introspection and blocks the input from registering.
    """
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed api.carbonintensity.org.uk endpoint
        charset = resp.headers.get_content_charset() or "utf-8"
        return json.loads(resp.read().decode(charset))


class CarbonIntensity(Script):
    def get_scheme(self):
        scheme = Scheme("Carbon Intensity")
        scheme.description = "Index UK carbon intensity (national + generation mix) from api.carbonintensity.org.uk."
        scheme.use_external_validation = False
        scheme.streaming_mode_xml = True
        scheme.use_single_instance = False
        # NB: do not declare "index" (or interval/host/source/sourcetype) as a
        # scheme argument — Splunk supplies those natively. Declaring "index"
        # makes splunkd reject the whole kind at startup ("Endpoint argument
        # 'index' is an internal argument"), so the modular input never
        # registers. The index still comes from inputs.conf.
        for name, desc in (
            ("lookback_days", "Days of history to fetch each run."),
        ):
            arg = Argument(name)
            arg.data_type = Argument.data_type_string
            arg.description = desc
            arg.required_on_create = False
            scheme.add_argument(arg)
        return arg and scheme

    def _checkpoint_path(self, inputs, name):
        d = inputs.metadata.get("checkpoint_dir", ".")
        safe = name.replace("://", "_").replace("/", "_")
        return os.path.join(d, "carbon_%s.json" % safe)

    def _load_cp(self, path):
        """Return (national, generation) checkpoints, as epochs of the last period written.

        Releases up to 1.2.0 stored only ``last_actual_from`` and used it for both
        requests, so a file without ``last_generation_from`` is read as is: the
        generation checkpoint starts at the same value.
        """
        try:
            with open(path) as f:
                data = json.load(f)
            national = int(data.get("last_actual_from", 0))
            return national, int(data.get("last_generation_from", national))
        except Exception:
            return 0, 0

    def _save_cp(self, path, national, generation):
        try:
            with open(path, "w") as f:
                json.dump({"last_actual_from": national, "last_generation_from": generation}, f)
        except Exception:
            pass

    def stream_events(self, inputs, ew):
        for name, item in inputs.inputs.items():
            try:
                index = str(item.get("index") or "carbonintensity")
                lookback = max(1, min(30, int(float(item.get("lookback_days") or 2))))
            except (TypeError, ValueError):
                index, lookback = "carbonintensity", 2

            cp_path = self._checkpoint_path(inputs, name)
            national_cp, generation_cp = self._load_cp(cp_path)
            now = int(time.time())
            earliest = now - lookback * 86400
            to = _iso(now)
            emitted = 0
            frm = _iso(max(national_cp, earliest))

            # National first, then generation, each with its own checkpoint saved as soon as its
            # events are written: a failure of the second request must not make the first repeat.
            # Only finished periods are indexed (national: those with an actual), so no period is
            # written before it is complete and none is written twice.
            try:
                ni = _get("%s/intensity/%s/%s" % (api_base(), frm, to))
                new_national = national_cp
                for d in ni.get("data", []):
                    fe = _epoch(d["from"])
                    if fe <= national_cp:
                        continue
                    it = d.get("intensity", {}) or {}
                    if it.get("actual") is None:
                        # Wait for the actual, unless the period ended so long ago it is not coming.
                        if _epoch(d["to"]) < now - MAX_WAIT_FOR_ACTUAL:
                            continue
                        break
                    ev = Event()
                    ev.stanza = name
                    ev.sourceType = ST_NATIONAL
                    ev.index = index
                    ev.time = "%d" % fe
                    ev.data = json.dumps({"from": d["from"], "to": d.get("to"),
                                          "forecast": it.get("forecast"), "actual": it.get("actual"),
                                          "carbon_index": it.get("index")})
                    ew.write_event(ev)
                    emitted += 1
                    new_national = max(new_national, fe)
                if new_national > national_cp:
                    self._save_cp(cp_path, new_national, generation_cp)
                    national_cp = new_national
            except Exception as exc:
                ew.log(EventWriter.ERROR, "carbon_intensity[%s] fetch/index failed: %s" % (name, exc))
                continue

            try:
                ge = _get("%s/generation/%s/%s" % (api_base(), _iso(max(generation_cp, earliest)), to))
                new_generation = generation_cp
                for d in ge.get("data", []):
                    fe = _epoch(d["from"])
                    if fe <= generation_cp or _epoch(d.get("to") or _iso(fe + 1800)) > now:
                        continue
                    for g in (d.get("generationmix") or []):
                        ev = Event()
                        ev.stanza = name
                        ev.sourceType = ST_GENERATION
                        ev.index = index
                        ev.time = "%d" % fe
                        ev.data = json.dumps({"from": d["from"], "fuel": g.get("fuel"), "perc": g.get("perc")})
                        ew.write_event(ev)
                        emitted += 1
                    new_generation = max(new_generation, fe)
                if new_generation > generation_cp:
                    self._save_cp(cp_path, national_cp, new_generation)
            except Exception as exc:
                ew.log(EventWriter.ERROR, "carbon_intensity[%s] fetch/index failed: %s" % (name, exc))
                continue

            ew.log(EventWriter.INFO, "carbon_intensity[%s] emitted %d events (index=%s, window %s..%s)" % (name, emitted, index, frm, to))


if __name__ == "__main__":
    sys.exit(CarbonIntensity().run(sys.argv))
