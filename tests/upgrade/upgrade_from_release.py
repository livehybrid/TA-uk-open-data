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

The new code must then use what the release left: the Logging tab's value and the three
inputs (same names, same fields), and it must not index anything again. The oracles are
outside the add-on: the raw `configs/conf-*` endpoints, the checkpoint files read from
the container, the index, and the NHS replay's request log (every request it served).
There is no account, secret or proxy in this add-on, so nothing of that kind to carry over.

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN (the
latest release's tarball is downloaded); NEW_BUILD (an unpacked copy of the app to install,
separate from the directory bind-mounted into the container, which this test overwrites);
NHS_REPLAY_SPLUNK_URL (the replay as splunkd reaches it, default http://mocknhs:8080);
MOCKNHS_CONTAINER (default ta_uk_open_data_mocknhs).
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

import pytest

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
INDEX = "main"
LOGLEVEL = "DEBUG"  # not the default (INFO), so a lost setting shows

AE, AMB, REG = "up_ae", "up_amb", "up_reg"
INPUTS = {
    "nhs_ae": {"name": AE, "index": INDEX, "interval": "3600", "financial_years": "2026-27"},
    "nhs_ambulance": {"name": AMB, "index": INDEX, "interval": "3600", "since": "2025-01"},
    "carbon_intensity_regional": {"name": REG, "index": INDEX, "interval": "3600", "lookback_days": "1",
                                  "regions": "13"},
}
SOURCETYPES = {"nhs_ae": "nhs:ae:monthly", "nhs_ambulance": "nhs:ambulance:monthly",
               "carbon_intensity_regional": "carbonintensity:regional"}
NAMES = {"nhs_ae": AE, "nhs_ambulance": AMB, "carbon_intensity_regional": REG}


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
    """Three management API answers in a row, then the KV store ready."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, _ = splunk.request("GET", "/services/server/info", params={"output_mode": "json"})
            good = good + 1 if st == 200 else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "Splunk did not come back after the restart"
    while time.time() < deadline:
        st, body = splunk.request("GET", "/services/kvstore/status", params={"output_mode": "json"})
        if st == 200 and json.loads(body)["entry"][0]["content"]["current"]["status"] == "ready":
            return
        time.sleep(5)
    raise AssertionError("KV store not ready after the restart")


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
    rc, out = _docker("sh", "-c", f"cd {CHECKPOINTS} 2>/dev/null && find nhs_ae nhs_ambulance carbon_intensity_regional "
                                  f"-type f 2>/dev/null | sort")
    files = [f for f in out.split() if any(n in f for n in NAMES.values())]
    return {f: _docker("cat", f"{CHECKPOINTS}/{f}")[1] for f in files}


def events(splunk, kind):
    rows = splunk.search(
        f'search index={INDEX} source="{kind}://{NAMES[kind]}" sourcetype="{SOURCETYPES[kind]}" | table _raw',
        earliest="-15y", latest="+1d", count=0)
    return [r["_raw"] for r in rows]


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
        out["new_events"] = {k: events(splunk, k) for k in NAMES}
        out["new_checkpoints"] = checkpoint_files()
        out["new_conf"] = input_conf(splunk)
        out["new_logging_handler"] = splunk.get_json(LOGGING)["entry"][0]["content"].get("loglevel")
        out["new_logging_conf"] = splunk.get_json(LOGGING_CONF)["entry"][0]["content"].get("loglevel")
        st, body = splunk.request("GET", f"{NS}/TA_uk_open_data_settings", params={"output_mode": "json"})
        out["settings_list"] = (st, [e["name"] for e in json.loads(body).get("entry", [])] if st == 200 else body[:200])
        out["new_inputs_via_handlers"] = {
            kind: splunk.get_json(f"{INPUTS_NS}/{kind}/{NAMES[kind]}")["entry"][0]["content"] for kind in NAMES}
        yield out
    finally:
        for kind, name in NAMES.items():
            splunk.request("POST", f"{INPUTS_NS}/{kind}/{name}/disable")
            splunk.request("DELETE", f"{INPUTS_NS}/{kind}/{name}")
        splunk.request("DELETE", f"{ENDPOINTS}/nhs")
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
        if path.startswith("carbon_intensity_regional/"):
            continue  # moves forward with the clock, see the regional test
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
