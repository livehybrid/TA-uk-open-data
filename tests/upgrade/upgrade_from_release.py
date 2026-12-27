"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by `pytest tests/` (the file name does not start with test_): CI runs it
on its own, last, because it swaps the add-on under Splunk and restarts it twice.

  1. Install the release tarball over the app directory (local/ and metadata/local.meta
     kept, as an upgrade keeps them) and restart. The NHS inputs are pointed at the
     replay of the NHS site (docker mocknhs, the add-on's [nhs] base_url override).
  2. With the released code: save the Logging tab through the release's own settings
     handler, and create an nhs_ae, an nhs_ambulance and a carbon_intensity_regional
     input through the release's own input handlers. Let each run once: that writes
     the checkpoint files the way the release does and indexes the events.
  3. Install this build the same way and restart. The inputs run again at start-up.

  4. The national carbon_intensity input is the one the release cannot be pointed at a mock
     for (v1.2.0 has no base_url seam), so the release runs it against the real API and
     writes its checkpoint (`last_actual_from`). Before the swap an override pointing at the
     mock (/__mock/requests, periods a pure function of the clock) is written into the
     endpoints conf, which the release ignores. This build then reads the release's
     checkpoint from the mock's side: what it asked for, and what it indexed, are checked
     against the index and the mock's request log, never the add-on's own log. The input is
     then run a second time to show nothing repeats after the upgrade run.

The new code must then use what the release left: the Logging tab's value and the three
inputs (same names, same fields), and it must not index anything again. The oracles are
outside the add-on: the raw `configs/conf-*` endpoints, the checkpoint files read from
the container, the index, and the NHS replay's request log (every request it served).
There is no account, secret or proxy in this add-on, so nothing of that kind to carry over.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN (the
latest release's tarball is downloaded); NEW_BUILD (an unpacked copy of the app to install,
separate from the directory bind-mounted into the container, which this test overwrites);
NHS_REPLAY_SPLUNK_URL (the replay as splunkd reaches it, default http://mocknhs:8080);
MOCKNHS_CONTAINER (default ta_uk_open_data_mocknhs); MOCK_URL and MOCK_URL_IN_SPLUNK (the mock
Carbon Intensity API as the runner and as splunkd reach it).
"""
from __future__ import annotations

import json
import os
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import warnings
from calendar import timegm
from collections import Counter

import pytest

import release_skip

from conftest import CONTAINER

APP = "TA-uk-open-data"
NS = f"/servicesNS/nobody/{APP}"
INPUTS_NS = f"{NS}/data/inputs"
ENDPOINTS = f"{NS}/configs/conf-ta_uk_open_data_endpoints"
LOGGING = f"{NS}/TA_uk_open_data_settings/logging"
LOGGING_CONF = f"{NS}/configs/conf-ta_uk_open_data_settings/logging"
APP_DIR = f"/opt/splunk/etc/apps/{APP}"
CHECKPOINTS = "/opt/splunk/var/lib/splunk/modinputs"
MOCKNHS = os.environ.get("MOCKNHS_CONTAINER", "ta_uk_open_data_mocknhs")
REPLAY_IN_SPLUNK = os.environ.get("NHS_REPLAY_SPLUNK_URL", "http://mocknhs:8080").rstrip("/")
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", "new-build/" + APP))
MOCK = os.environ.get("MOCK_URL", "http://127.0.0.1:8082").rstrip("/")
MOCK_IN_SPLUNK = os.environ.get("MOCK_URL_IN_SPLUNK", "http://mock:8080").rstrip("/")
INDEX = "main"
LOGLEVEL = "DEBUG"  # not the default (INFO), so a lost setting shows

AE, AMB, REG, CI = "up_ae", "up_amb", "up_reg", "up_ci"
INPUTS = {
    "nhs_ae": {"name": AE, "index": INDEX, "interval": "3600", "financial_years": "2026-27"},
    "nhs_ambulance": {"name": AMB, "index": INDEX, "interval": "3600", "since": "2025-01"},
    "carbon_intensity_regional": {"name": REG, "index": INDEX, "interval": "3600", "lookback_days": "1",
                                  "regions": "13"},
    "carbon_intensity": {"name": CI, "index": INDEX, "interval": "3600", "lookback_days": "1"},
}
SOURCETYPES = {"nhs_ae": "nhs:ae:monthly", "nhs_ambulance": "nhs:ambulance:monthly",
               "carbon_intensity_regional": "carbonintensity:regional",
               "carbon_intensity": "carbonintensity:national"}
NAMES = {"nhs_ae": AE, "nhs_ambulance": AMB, "carbon_intensity_regional": REG, "carbon_intensity": CI}
PERIOD = 1800
CI_PROFILE = "normal-up" + uuid.uuid4().hex[:8]


def _docker(*args, user="root", timeout=600):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ta-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError:
        # A job token without contents scope; a public repo's releases need none.
        headers.pop("Authorization", None)
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])

    # The asset API answers with a redirect to a signed download URL, which must be
    # fetched without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=600):
    """Three management API answers in a row. (The KV store is not waited for: this add-on
    keeps its checkpoints in files, and Splunk 10.4's KV store does not start on the runner.)"""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"


def install(splunk, app_dir):
    """Replace the add-on with app_dir as an upgrade does (local/ and metadata/local.meta
    kept), restart Splunk and wait for it. Returns the version the running app reports."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.request("GET", f"/services/apps/local/{APP}", params={"output_mode": "json"})
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def replay_requests():
    """Every request the NHS replay has served so far, in order (its own access log)."""
    out = subprocess.run(["docker", "logs", MOCKNHS], capture_output=True, text=True, timeout=60)
    paths = []
    for line in (out.stdout + "\n" + out.stderr).splitlines():
        if '"GET ' in line:
            paths.append(line.split('"GET ', 1)[1].split(" ", 1)[0])
    return paths


def checkpoint_files():
    """{path: content} of the checkpoint files of this test's three inputs."""
    rc, out = _docker("sh", "-c", f"cd {CHECKPOINTS} 2>/dev/null && find nhs_ae nhs_ambulance carbon_intensity_regional carbon_intensity "
                                  f"-type f 2>/dev/null | sort")
    files = [f for f in out.split() if any(n in f for n in NAMES.values())]
    return {f: _docker("cat", f"{CHECKPOINTS}/{f}")[1] for f in files}


def events(splunk, kind):
    rows = splunk.search(
        f'search index={INDEX} source="{kind}://{NAMES[kind]}" sourcetype="{SOURCETYPES[kind]}" | table _raw',
        earliest="-15y", latest="+1d", count=0)
    return [r["_raw"] for r in rows]


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(epoch))


def epoch(text):
    return timegm(time.strptime(text, "%Y-%m-%dT%H:%MZ"))


def mock_log():
    """Every request the mock Carbon Intensity API served to this test's profile, in order."""
    with urllib.request.urlopen(MOCK + "/__mock/requests", timeout=30) as r:
        rows = json.loads(r.read().decode())["data"]
    return sorted((x for x in rows if x.get("profile") == CI_PROFILE), key=lambda x: x["n"])


def ci_events(splunk, sourcetype):
    rows = splunk.search(
        f'search index={INDEX} source="carbon_intensity://{CI}" sourcetype="{sourcetype}" | table _raw',
        earliest="-15y", latest="+1d", count=0)
    return [json.loads(r["_raw"]) for r in rows]


def ci_state(splunk):
    """The national input as the index, the checkpoint file and the mock see it right now."""
    cps = [json.loads(c) for f, c in checkpoint_files().items() if f.startswith("carbon_intensity/")]
    return {"national": ci_events(splunk, "carbonintensity:national"),
            "generation": ci_events(splunk, "carbonintensity:generation"),
            "checkpoint": cps[0] if len(cps) == 1 else cps,
            "log": mock_log()}


def _ok(log, kind):
    return [r for r in log if r["kind"] == kind and r["status"] == 200]


def input_conf(splunk):
    """The three inputs as splunkd's raw conf holds them."""
    entries = {e["name"]: e["content"] for e in splunk.entries(f"{NS}/configs/conf-inputs", count=0)}
    out = {}
    for kind, name in NAMES.items():
        content = entries.get(f"{kind}://{name}")
        assert content is not None, f"no [{kind}://{name}] in conf-inputs (have {sorted(entries)})"
        out[kind] = {k: content.get(k) for k in ("index", "interval", "disabled", *INPUTS[kind].keys())
                     if k != "name"}
    return out


def _wait(cond, timeout, step=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


def _settle(splunk):
    """Indexed counts and checkpoint files stop moving."""
    last = None
    for _ in range(18):
        now = (tuple(len(events(splunk, k)) for k in NAMES), checkpoint_files())
        if now == last:
            return
        last = now
        time.sleep(10)


@pytest.fixture(scope="module")
def upgrade(splunk):
    release_skip.skip_if_build_is_release()  # this build IS the latest release: nothing to upgrade from
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    release_dir = _extract(_release_tarball(work), work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD)}
    try:
        # 1-2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        st, body = splunk.request("POST", ENDPOINTS, data={"name": "nhs", "base_url": REPLAY_IN_SPLUNK})
        assert st in (200, 201), f"point the NHS inputs at the replay -> {st}: {body[:300]}"
        st, body = splunk.request("POST", LOGGING, params={"output_mode": "json"}, data={"loglevel": LOGLEVEL})
        assert st == 200, f"save the Logging tab with the release -> {st}: {body[:400]}"
        for kind, data in INPUTS.items():
            st, body = splunk.request("POST", f"{INPUTS_NS}/{kind}", data=data)
            assert st in (200, 201), f"create {kind}/{data['name']} with the release -> {st}: {body[:300]}"

        def release_ran():
            files = checkpoint_files()
            return (any(f.startswith("nhs_ae/") for f in files) and any(f.startswith("nhs_ambulance/") for f in files)
                    and events(splunk, "nhs_ae") and events(splunk, "nhs_ambulance"))
        _wait(release_ran, 300)
        _settle(splunk)
        out["release_events"] = {k: events(splunk, k) for k in NAMES}
        out["release_checkpoints"] = checkpoint_files()
        out["release_conf"] = input_conf(splunk)
        out["release_logging"] = splunk.get_json(LOGGING)["entry"][0]["content"].get("loglevel")
        out["release_replay"] = replay_requests()
        out["replay_before"] = len(out["release_replay"])
        out["ci_release"] = ci_state(splunk)
        out["ci_release_at"] = time.time()
        # The release's run settled the newest finished period (its checkpoint). Wait until at least
        # one more period has finished, so there is always a finished period after the checkpoint
        # for this build to pick up whatever the time of day: otherwise a test run late in a half hour
        # has nothing to compare, and the tests could not tell a gap from "nothing to do". At most
        # about 30 minutes; the release's input has an hour's interval, so it does not run meanwhile.
        cp = out["ci_release"]["checkpoint"]
        out["ci_waited"] = 0
        if isinstance(cp, dict) and "last_actual_from" in cp:
            until = int(cp["last_actual_from"]) + 2 * PERIOD + 45
            out["ci_waited"] = int(min(max(0, until - time.time()), 2100))
            time.sleep(out["ci_waited"])
        warnings.warn(f"upgrade timing: the release ran at {iso(out['ci_release_at'])}, checkpoint "
                      f"{cp!r}, waited {out['ci_waited']} s before installing this build")
        # Only now point the carbon inputs at the mock: the release ignores this override (it has
        # no base_url seam), this build reads it, so its first run is a run against the mock.
        base = {"base_url": f"{MOCK_IN_SPLUNK}/p/{CI_PROFILE}"}
        st, body = splunk.request("POST", ENDPOINTS, data={"name": "carbonintensity", **base})
        assert st in (200, 201), f"write the carbonintensity override -> {st}: {body[:300]}"

        # 3: this build over it. The inputs run again when splunkd starts.
        out["installed_new"] = install(splunk, NEW_BUILD)

        def new_ran():
            after = replay_requests()[out["replay_before"]:]
            return (any("ae-attendances-and-emergency-admissions-2026-27" in p for p in after)
                    and any("ambulance-quality-indicators" in p for p in after))
        _wait(new_ran, 300)
        _settle(splunk)
        out["replay_after"] = replay_requests()[out["replay_before"]:]
        out["new_ran"] = new_ran()
        out["new_checkpoints"] = checkpoint_files()
        out["new_conf"] = input_conf(splunk)
        st, body = splunk.request("GET", LOGGING, params={"output_mode": "json"})
        out["new_logging_handler"] = (json.loads(body)["entry"][0]["content"].get("loglevel") if st == 200
                                      else f"HTTP {st}: {body[:200]}")
        out["new_logging_conf"] = splunk.get_json(LOGGING_CONF)["entry"][0]["content"].get("loglevel")
        st, body = splunk.request("GET", f"{NS}/TA_uk_open_data_settings", params={"output_mode": "json"})
        out["settings_list"] = (st, [e["name"] for e in json.loads(body).get("entry", [])] if st == 200 else body[:200])
        out["new_inputs_via_handlers"] = {
            kind: splunk.get_json(f"{INPUTS_NS}/{kind}/{NAMES[kind]}")["entry"][0]["content"] for kind in NAMES}
        # The national input: wait for this build's first run against the mock, then run it again.
        _wait(lambda: _ok(mock_log(), "intensity") and _ok(mock_log(), "generation"), 300)
        _settle(splunk)
        out["ci_first"] = ci_state(splunk)
        splunk.request("POST", f"{INPUTS_NS}/carbon_intensity/{CI}/disable")
        time.sleep(5)
        splunk.request("POST", f"{INPUTS_NS}/carbon_intensity/{CI}/enable")
        _wait(lambda: len(_ok(mock_log(), "intensity")) >= 2 and len(_ok(mock_log(), "generation")) >= 2, 200)
        _settle(splunk)
        out["ci_second"] = ci_state(splunk)
        out["new_events"] = {k: events(splunk, k) for k in NAMES}
        yield out
    finally:
        for kind, name in NAMES.items():
            splunk.request("POST", f"{INPUTS_NS}/{kind}/{name}/disable")
            splunk.request("DELETE", f"{INPUTS_NS}/{kind}/{name}")
        splunk.request("DELETE", f"{ENDPOINTS}/nhs")
        splunk.request("DELETE", f"{ENDPOINTS}/carbonintensity")
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _diag(u):
    return (f"\nrelease {u['release_version']} -> build {u['new_version']}"
            f"\nreplay requests after the upgrade: {u.get('replay_after')}"
            f"\ncheckpoints: release {sorted(u.get('release_checkpoints', {}))} new {sorted(u.get('new_checkpoints', {}))}"
            f"\nevents: release { {k: len(v) for k, v in u.get('release_events', {}).items()} }"
            f" new { {k: len(v) for k, v in u.get('new_events', {}).items()} }")


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_collected_and_checkpointed(upgrade):
    # Precondition for everything below: the release really wrote state to carry over.
    assert upgrade["release_events"]["nhs_ae"], "the release indexed no NHS A&E months" + _diag(upgrade)
    assert upgrade["release_events"]["nhs_ambulance"], "the release indexed no ambulance months" + _diag(upgrade)
    files = upgrade["release_checkpoints"]
    assert any(f.startswith("nhs_ae/") for f in files) and any(f.startswith("nhs_ambulance/") for f in files), sorted(files)
    assert upgrade["release_logging"] == LOGLEVEL, "the release did not save the Logging tab"
    # Positive control for the replay's request log, which the no-re-index tests rely on:
    # it did show the release fetching the month CSVs.
    assert [p for p in upgrade["release_replay"] if p.endswith(".csv") and "AmbSYS" not in p], (
        "the replay's log shows no month CSV fetched by the release: the log reader is blind" + _diag(upgrade))


def test_new_code_ran_its_inputs_after_the_upgrade(upgrade):
    # The replay served the FY page and the ambulance page after the swap: the new code
    # ran, so "nothing was indexed again" below is a result, not an input that never ran.
    assert upgrade["new_ran"], "the upgraded inputs never reached the replay" + _diag(upgrade)


def test_settings_survived_through_the_new_handlers(upgrade):
    assert upgrade["new_logging_conf"] == LOGLEVEL, f"conf-ta_uk_open_data_settings logging.loglevel is {upgrade['new_logging_conf']!r}"
    assert upgrade["new_logging_handler"] == LOGLEVEL, f"the new settings handler reads {upgrade['new_logging_handler']!r}"
    st, names = upgrade["settings_list"]
    assert st == 200 and "logging" in names, f"listing all settings after the upgrade -> {st}: {names}"


def test_inputs_kept_their_names_and_fields(upgrade):
    assert upgrade["new_conf"] == upgrade["release_conf"], f"conf-inputs changed:\n{upgrade['release_conf']}\n->\n{upgrade['new_conf']}"
    for kind, data in INPUTS.items():
        got = upgrade["new_inputs_via_handlers"][kind]
        for key, value in data.items():
            if key != "name":
                assert str(got.get(key)) == value, f"{kind}/{data['name']}: {key}={got.get(key)!r}, was {value!r}"
        assert str(got.get("disabled")) in ("0", "False", "false"), f"{kind}/{data['name']} was disabled by the upgrade"


def test_checkpoint_files_survived_unchanged(upgrade):
    # Same files, same content: the new code found the release's checkpoints and had nothing to add.
    for path, content in upgrade["release_checkpoints"].items():
        if path.startswith(("carbon_intensity_regional/", "carbon_intensity/")):
            continue  # move forward with the clock, see the regional and national tests
        assert path in upgrade["new_checkpoints"], f"{path} is gone after the upgrade" + _diag(upgrade)
        assert upgrade["new_checkpoints"][path] == content, f"{path} changed:\n{content}\n->\n{upgrade['new_checkpoints'][path]}"
    extra = sorted(set(upgrade["new_checkpoints"]) - set(upgrade["release_checkpoints"]))
    assert not extra, f"the new code started checkpoint files of its own: {extra}"


def test_nhs_ae_indexed_nothing_again(upgrade):
    before, after = upgrade["release_events"]["nhs_ae"], upgrade["new_events"]["nhs_ae"]
    assert sorted(after) == sorted(before), f"{len(before)} events before the upgrade, {len(after)} after" + _diag(upgrade)
    # No month CSV was fetched again: every month the release loaded is skipped.
    csvs = [p for p in upgrade["replay_after"] if p.endswith(".csv") and "AmbSYS" not in p]
    assert not csvs, f"the upgraded nhs_ae fetched month CSVs it had already loaded: {csvs}"


def test_nhs_ambulance_indexed_nothing_again(upgrade):
    before, after = upgrade["release_events"]["nhs_ambulance"], upgrade["new_events"]["nhs_ambulance"]
    assert sorted(after) == sorted(before), f"{len(before)} events before the upgrade, {len(after)} after" + _diag(upgrade)


def test_regional_carbon_intensity_resumes_without_duplicates(upgrade):
    # Against the real API (the release has no mock seam), so only what cannot depend on
    # the data: the release's checkpoint moves forward or stays, and no period and region
    # is indexed twice across the upgrade.
    before = upgrade["release_events"]["carbon_intensity_regional"]
    if not before:
        pytest.skip("the release's regional input indexed nothing (the real API did not answer from this runner)")
    keys = [(e["from"], e["regionid"]) for e in map(json.loads, upgrade["new_events"]["carbon_intensity_regional"])]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    assert not dupes, f"indexed twice: {dupes[:5]}"
    assert len(keys) >= len(before), f"{len(before)} events before, {len(keys)} after: events were lost"
    old = [f for f in upgrade["release_checkpoints"] if f.startswith("carbon_intensity_regional/")]
    assert old and all(f in upgrade["new_checkpoints"] for f in old), f"the regional checkpoint file is gone: {old}"
    last_before = max(json.loads(upgrade["release_checkpoints"][f])["last_from"] for f in old)
    last_after = max(json.loads(upgrade["new_checkpoints"][f])["last_from"] for f in old)
    assert last_after >= last_before, f"the checkpoint went back from {last_before} to {last_after}"


# ---------------------------------------------------------------- national carbon_intensity
#
# What the upgrade does to an existing install's national input (the released code and its
# checkpoint came first, against the real API; this build then ran against the mock). The
# oracles are the index and the mock's request log. "Finished" and "actual" come from what the
# mock handed out, not from anything the add-on reports.

def _release_ci(u):
    rel = u["ci_release"]
    if not rel["national"]:
        pytest.skip("the release's national input indexed nothing (the real API did not answer from this runner)")
    return rel


def _release_cp(u):
    """The release's checkpoint: the newest national period that has an actual."""
    cp = _release_ci(u)["checkpoint"]
    assert isinstance(cp, dict) and "last_actual_from" in cp, f"the release left no usable carbon checkpoint: {cp!r}"
    return int(cp["last_actual_from"])


def test_the_release_national_checkpoint_is_what_the_old_format_says(upgrade):
    # Precondition, and a positive control: the old checkpoint is one number, the start of the
    # newest period the release indexed with an actual, so the tests below start from it.
    cp = _release_ci(upgrade)["checkpoint"]
    if isinstance(cp, dict) and "last_generation_from" in cp:
        # Once the latest release is itself past the checkpoint change, there is no old format
        # left to migrate from; the tests below still start from its last_actual_from.
        pytest.skip(f"the latest release already writes the two-key checkpoint ({sorted(cp)}): no old format to check")
    assert set(cp) == {"last_actual_from"}, f"unexpected release checkpoint keys: {cp!r}"
    with_actual = [epoch(e["from"]) for e in _release_ci(upgrade)["national"] if e["actual"] is not None]
    assert with_actual and cp["last_actual_from"] == max(with_actual), (cp, max(with_actual or [0]))
    assert upgrade["ci_release"]["log"] == [], "the release reached the mock: the override was not meant for it"


def test_national_upgrade_reads_the_release_checkpoint_as_it_is(upgrade):
    # Not migrated by a rewrite, not re-read from an earlier point, not skipped ahead:
    # the first request to the mock starts at the release's checkpoint, for both endpoints.
    cp = _release_cp(upgrade)
    first = upgrade["ci_first"]["log"]
    assert first, "this build never reached the mock" + _diag(upgrade)
    raw = _release_ci(upgrade)["checkpoint"]
    # A two-key release checkpoint resumes /generation from its own key, which can be a
    # half hour ahead of last_actual_from; the old one-key format resumes both from cp.
    start = {"intensity": cp, "generation": int(raw.get("last_generation_from", cp))}
    for kind in ("intensity", "generation"):
        req = _ok(first, kind)[0]
        assert req["from"] == iso(start[kind]), (
            f"first /{kind} request asked from {req['from']}, the release's checkpoint for it is {iso(start[kind])}")


def test_national_upgrade_leaves_no_gap(upgrade):
    cp = _release_cp(upgrade)
    first = upgrade["ci_first"]
    finished = {p["from"]: p for r in _ok(first["log"], "intensity") for p in r["served"]
                if p["finished"] and epoch(p["from"]) > cp}
    assert finished, "no finished period after the release's checkpoint was served: nothing to compare"
    # Every period between the release's last run and now is indexed with its actual. (The release
    # never wrote an actual after its own checkpoint, so these events are this build's.)
    with_actual = {e["from"]: e for e in first["national"] if e["actual"] is not None}
    assert set(finished) <= set(with_actual), f"missing national periods: {sorted(set(finished) - set(with_actual))[:5]}"
    for frm, p in finished.items():
        assert with_actual[frm]["actual"] == p["actual"], (frm, with_actual[frm], p)
    # The generation mix of each of them is there, every fuel.
    fuels = Counter(e["from"] for e in first["generation"])
    gen_finished = {p["from"] for r in _ok(first["log"], "generation") for p in r["served"]
                    if p["finished"] and epoch(p["from"]) > cp}
    assert gen_finished, "no finished generation period served"
    short = {f: fuels.get(f, 0) for f in gen_finished if fuels.get(f, 0) < 9}
    assert not short, f"generation periods missing fuels (count of events): {dict(sorted(short.items())[:5])}"


def test_national_upgrade_indexes_no_period_twice_except_what_the_release_already_wrote(upgrade):
    # What an upgrade does to the periods after the release's checkpoint: the release had already
    # written the one in progress at its last run (national without an actual, and its generation
    # mix); the checkpoint did not cover them, so this build writes them once more, with their
    # actual. Nothing else repeats: nothing at or before the checkpoint, no national period with an
    # actual twice, no generation period more than twice, and nothing the release did not write.
    cp = _release_cp(upgrade)
    rel = upgrade["ci_release"]
    rel_nat = {e["from"] for e in rel["national"]}
    rel_gen = {e["from"] for e in rel["generation"]}
    for label, state in (("after the first run", upgrade["ci_first"]), ("after the second run", upgrade["ci_second"])):
        actual = Counter(e["from"] for e in state["national"] if e["actual"] is not None)
        assert {k: v for k, v in actual.items() if v != 1} == {}, f"national periods with an actual indexed twice {label}"
        every = Counter(e["from"] for e in state["national"])
        again = {k for k, v in every.items() if v > 1}
        assert again <= {k for k in rel_nat if epoch(k) > cp}, f"national periods repeated {label} that the release did not write after its checkpoint: {sorted(again)[:5]}"
        assert max(every.values()) <= 2
        gen = Counter((e["from"], e["fuel"]) for e in state["generation"])
        again = {k[0] for k, v in gen.items() if v > 1}
        assert again <= {k for k in rel_gen if epoch(k) > cp}, f"generation periods repeated {label}: {sorted(again)[:5]}"
        assert max(gen.values()) <= 2, f"a generation event indexed more than twice {label}"
    # The release's own events are all still there (nothing deleted or replaced).
    assert len(upgrade["ci_first"]["national"]) >= len(rel["national"])


def test_national_second_run_after_the_upgrade_writes_nothing_twice_and_moves_the_checkpoint(upgrade):
    cp = _release_cp(upgrade)
    first, second = upgrade["ci_first"], upgrade["ci_second"]
    # The checkpoint after the upgrade run: the new format, the old key kept with the same meaning.
    newest = max(epoch(p["from"]) for r in _ok(first["log"], "intensity") for p in r["served"] if p["finished"])
    newest_gen = max(epoch(p["from"]) for r in _ok(first["log"], "generation") for p in r["served"] if p["finished"])
    got = first["checkpoint"]
    assert isinstance(got, dict) and got.get("last_actual_from") == newest, (got, iso(newest))
    assert got.get("last_generation_from") == newest_gen, (got, iso(newest_gen))
    assert newest > cp, "the upgrade run did not move the release's checkpoint forward"
    # The second run asks from where the first one stopped, not from the release's checkpoint.
    req = _ok(second["log"], "intensity")[1]
    assert epoch(req["from"]) >= newest, f"second run asked from {req['from']}, after the upgrade run stopped at {iso(newest)}"
    assert epoch(_ok(second["log"], "generation")[1]["from"]) >= newest_gen
    # Whatever it indexed (a period that finished in between), none of it repeats the first run.
    for kind in ("national", "generation"):
        a = Counter(json.dumps(e, sort_keys=True) for e in first[kind])
        b = Counter(json.dumps(e, sort_keys=True) for e in second[kind])
        assert not any(b[k] > a[k] and a[k] > 0 for k in b), f"the second run repeated {kind} events of the first"
