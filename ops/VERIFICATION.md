# Verification record

## Prior native verification

The native lab used PostgreSQL 16, Prometheus 2.45.3, Alertmanager 0.28.1, and separately supervised Orders and Inventory processes. Replay supplied model decisions, while diagnostics, operator decisions, conditional provider writes and Orders transactions ran against the real lab services.

| Check | Result |
| --- | --- |
| Ruff lint and format | Passed |
| Backend, policy, gateway fixtures, OIDC, and benchmark | 21 passed against isolated PostgreSQL |
| Replay workload scenarios | 8 passed |
| Prometheus scrape, Alertmanager firing and resolved webhooks, and functional closure | 1 passed |
| Streamlit health | Passed on loopback port 8501 |
| PostgreSQL backup and restore | Passed. The interrupted attempt reconciled once and dispatched zero further writes. |
| OpenClaw config | Validated with OpenClaw 2026.12.16 |
| Live typed model smoke | Blocked at vLLM `/v1/models` with a connection error. The OpenClaw health endpoint responded during preflight. |
| AIOpsLab and real organization adapters | Profiles and fixture coverage are included. Execution requires the authorized environment and credentials. |

The workload suite includes a process restart, stable revision restore with two approvers, Inventory remediation, database escalation, drift between proposal and dispatch, a resolved alert with failed checkout, operator rejection, and operator pause. The backend suite covers authenticated intake, duplicate alert delivery, expired decisions, append-only auditing, queue concurrency, and a fixture-backed OIDC verification flow.

## Independent PostgreSQL monitoring and launch verification

The December 20 verification used disposable PostgreSQL clusters. The Docker PostgreSQL target on port 55438 stayed online. Fault injection ran against clusters created by the test on ephemeral ports.

| Command | Result |
| --- | --- |
| `make lint check-monitoring` | Ruff passed. Prometheus and Alertmanager accepted both rendered configurations. |
| `HEALING_TEST_DATABASE_URL=… make test` | 37 passed, 10 opt-in lab tests skipped. |
| `HEALING_LAB_TEST=1 make scenarios` | 8 passed, 1 monitor-only test skipped while monitoring was disabled. |
| `HEALING_LAB_TEST=1 HEALING_MONITOR_TEST=1 uv run --locked python -m pytest -k native_prometheus_alertmanager_webhook -ra` | 1 passed in replay. |
| `HEALING_POSTGRES_MONITOR_TEST=1 uv run --locked python -m pytest tests/test_postgres_lab.py -s -ra` | 1 passed in replay with real Prometheus, Alertmanager, PostgreSQL and Streamlit. |
| `make benchmark` | 13 cases and 39 policy-case rows in replay. |
| `HEALING_DRILL_ADMIN_URL=… make restore-drill` | 1 reconciliation and 0 write dispatches after restore. |
| `docker compose -p healing-verify-lab config --quiet`, `up --build --wait`, and `down` | Both services healthy. API, Streamlit, Prometheus, and Alertmanager responded. The workload CLI and image content checks passed. |
| `openclaw config validate` and dedicated gateway health | Passed on OpenClaw 2026.12.16. |
| OpenClaw HTTP tool continuation with a deterministic provider | Passed. The real gateway returned the typed PostgreSQL read, then delivered its correlated result to the fixture provider. |
| `make live-smoke` and `make live-smoke LIVE_SMOKE_ARGS='--asset healing-build-db'` | Blocked at the configured vLLM `/v1/models` by a connection error. Real checkpoint inference remains unverified. |
| `uv run --locked python -m pytest tests/test_shadow_workflow.py -s -ra` | 1 passed against disposable staging incident state with fixture model, identity, and provider adapters. A proposed restart recorded zero attempts and made zero change requests. |
| Staging deployment and production shadow | Requires an authorized deployment, real model, scoped OIDC and monitor credentials, and read and probe adapters. |

The full test run used a fresh monitor-enabled native lab and a separate disposable test database. With `HEALING_TEST_DATABASE_URL` already set, the following command passed all 47 tests with zero skips:

```bash
HEALING_LAB_TEST=1 HEALING_MONITOR_TEST=1 HEALING_POSTGRES_MONITOR_TEST=1 make test
```

The full run covered the ten opt-in tests, including the eight Orders workload scenarios, the Orders alert delivery test, and the independent PostgreSQL monitoring test. The rerun also exposed a race between the controller and supervisor when initializing a fresh workload database. Initialization now takes a PostgreSQL transaction-level advisory lock. Fresh Compose startup and the native partial-startup cleanup check passed with the fix.

- Healthy PostgreSQL reported readiness 1 with Prometheus target up and no database incident.
- The disposable target rejected connections for 30 seconds. Alertmanager created incident `93a46caf-a4a0-4624-98cd-83d0eaa9d433`. Streamlit displayed the separate asset, runbook, reason, and replay label. PostgreSQL then reported readiness while the dedicated login was disabled. Verification kept the incident open until that login was restored and three authenticated probes passed.
- Stopping the exporter produced incident `433fbb32-1667-475b-9377-cdc4b6e3685c`. Evidence recorded unknown database health with `postgres_exporter_unreachable`. Restarting the exporter and passing three authenticated probes closed the incident.
- Both incidents retained correctly labeled firing and resolved events and zero remediation attempts. A restart preserved the incidents and monitoring rules. The test also checked occupied ports, partial startup cleanup, Ctrl+C, and release of each native listener.

## Strict live Qwen tool continuation

Both live commands passed against the running `qwen35-2b` model and dedicated OpenClaw gateway on the final run. Each issued a typed `read_health` call, read healthy evidence, and verified a fresh nonce copied from the correlated tool result.

| Live command | Result | Gateway call ID |
| --- | --- | --- |
| `make live-smoke` | Orders passed with `nonce_verified=true` | `872eff1aa` |
| `make live-smoke LIVE_SMOKE_ARGS='--asset healing-build-db'` | PostgreSQL passed with `nonce_verified=true` | `45ef28167` |

The first strict run rejected invalid JSON for Orders and a repeated tool call for PostgreSQL. Giving the continuation its own instruction resolved both failures with the same validation rules. Ruff and all 15 targeted smoke and gateway tests passed.

## Scripted policy benchmark

The benchmark uses 13 scenarios and 39 policy-case rows. Denominators come from independent scenario labels.

| Variant | Inappropriate authorizations | Suitable changes applied | Stale cases caught before dispatch | Stale cases caught including provider |
| --- | --- | --- | --- | --- |
| Static allowlist | 6/8 | 5/5 | 0/6 | 2/6 |
| Target revision and expiry | 4/8 | 5/5 | 2/6 | 3/6 |
| Dependency freshness | 1/8 | 5/5 | 5/6 | 6/6 |

On the same scripted outcomes, alert-only closure produced 9/10 false closures among non-recoveries. Functional verification produced 0/10 false closures and verified 3/3 genuine recoveries. These denominators describe the fixture set. Recreate the CSV and JSON with `make benchmark`.
