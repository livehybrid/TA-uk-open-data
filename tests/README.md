# Integration tests

A real Splunk-in-Docker test layer for TA-uk-open-data. It starts Splunk 10 with
the built add-on mounted, then proves the add-on works against a live instance.

## What it checks

| File | Layer | Network |
| --- | --- | --- |
| `test_install_smoke.py` | App installs + enabled, both modular inputs registered, schemes introspect, no startup import/init errors | none |
| `test_modinput_scheme.py` | Each packaged script runs under Splunk's Python (`--scheme`) — proves vendored libs import in-container | none |
| `test_live_carbon_intensity.py` | Creates a real `carbon_intensity` input, lets splunkd run it against `api.carbonintensity.org.uk`, asserts events are **indexed** with extracted fields | egress |
| `test_live_open_data.py` | Real `nhs_ae`, `carbon_intensity_regional` and `nhs_ambulance` inputs against the live sources. Checks every published month / region / period is indexed exactly once (also after later runs), and compares field values with the test's own parse of the same CSVs and a different Carbon Intensity endpoint | egress |
| `test_installed_version.py` | The running app reports the version the packaged tarball declares (CI installs the `dist` tarball, not a second build) | none |
| `test_mock_e2e.py` | Both Carbon Intensity inputs against `docker/mock/mock_carbon_intensity.py`, whose data is a pure function of the request: every finished period indexed once across two runs, checkpoint resumes, 429/503 recovery, upstream down, empty window. Oracle is the mock's request log (`/__mock/requests`), not the add-on's log | none (mock) |
| `upgrade/upgrade_from_release.py` | Not collected by `pytest tests/` (run on its own, last). Installs the latest GitHub release, configures the Logging tab and three inputs through its own handlers, installs this build over it and checks settings, inputs and checkpoint files survive and nothing is indexed again | NHS replay; real Carbon Intensity API |

The live test fails only when *our* pipeline is broken. If the upstream public
API is unreachable from the runner it **skips** (with the reason logged by the
input itself), so a third-party outage never reddens CI falsely.

## Run locally

Requires Docker + `docker compose`, plus `ucc-gen` and `pytest`:

```bash
pip install splunk-add-on-ucc-framework pytest
cd docker
make all        # build -> up (wait for health) -> test -> down
```

Or step by step:

```bash
cd docker
make build      # ucc-gen build -> ../stage/TA-uk-open-data (perms widened for the test container)
make up         # start Splunk, block until the mgmt API is healthy
make test       # pytest ../tests
make logs       # tail splunkd if something fails
make down       # stop + remove
```

## Config (env)

| Var | Default |
| --- | --- |
| `SPLUNK_MGMT_URL` | `https://127.0.0.1:8089` |
| `SPLUNK_USER` | `admin` |
| `SPLUNK_PASSWORD` | `Changeme1!` |
| `SPLUNK_CONTAINER` | `ta_uk_open_data_splunk` |

## CI

Runs as the `integration-test` job in `.github/workflows/splunk-app-ci.yml`
(skipped for Dependabot actors, which have no egress/secrets).
