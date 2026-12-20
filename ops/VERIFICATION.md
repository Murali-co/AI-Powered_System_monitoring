# Verification record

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

## Scripted policy benchmark

The benchmark uses 13 scenarios and 39 policy-case rows. Denominators come from independent scenario labels.

| Variant | Inappropriate authorizations | Suitable changes applied | Stale cases caught before dispatch | Stale cases caught including provider |
| --- | --- | --- | --- | --- |
| Static allowlist | 6/8 | 5/5 | 0/6 | 2/6 |
| Target revision and expiry | 4/8 | 5/5 | 2/6 | 3/6 |
| Dependency freshness | 1/8 | 5/5 | 5/6 | 6/6 |

On the same scripted outcomes, alert-only closure produced 9/10 false closures among non-recoveries. Functional verification produced 0/10 false closures and verified 3/3 genuine recoveries. These denominators describe the fixture set. Recreate the CSV and JSON with `make benchmark`.
