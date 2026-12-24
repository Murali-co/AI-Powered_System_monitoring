# Self-Healing Infrastructure AI project report

[Architecture](#architecture) · [Incident workflow](#incident-workflow) · [PostgreSQL monitoring](#independent-postgresql-monitoring) · [Delivered changes](#changes-delivered-in-this-implementation) · [Cross-verification](#how-to-cross-verify-locally) · [Benchmark](#benchmark-interpretation)

## Project status

The project accepts infrastructure alerts and operator reports, gathers diagnostic evidence, proposes bounded changes, records operator decisions, and verifies recovery. Streamlit gives operators one place to inspect the incident, evidence, plan, attempts, and audit trail. The shipped lab demonstrates the full workflow with disposable Orders, Inventory, and PostgreSQL services.

| Area | Delivery and verification |
| --- | --- |
| Local deployment | Native and Docker Compose startup, health checks, and shutdown verified. A fresh native startup also exercised port conflicts, partial failure, Ctrl+C, and restart. |
| Automated suite | **47 passed, 0 failed, 0 skipped** in the full run against disposable PostgreSQL before the strict smoke change. Runtime was 174.50 seconds with one Starlette TestClient deprecation warning. After the smoke change, 15 targeted tests passed. |
| Orders workflow | Eight workload scenarios and one Prometheus/Alertmanager integration test passed. Replay supplied decisions while the lab performed real diagnostic reads, process changes, and functional transactions. |
| Separate PostgreSQL monitor | Healthy, sustained readiness rejection, exporter loss, authenticated recovery, Streamlit evidence, and restart persistence passed. Both generated incidents had zero remediation attempts. |
| Model integration | The dedicated gateway passed with a deterministic provider. The real `qwen35-2b` checkpoint later passed strict typed reads and nonce verification for Orders and PostgreSQL. |
| Shadow mode | The staging fixture used a separate PostgreSQL database, scoped test identity, and fixture model and adapters. A proposed change yielded zero dispatches. Real staging and production validation require deployment access, credentials, and reachable adapters. |
| Benchmark and restore drill | The scripted benchmark covered 13 scenarios and 39 policy-case rows. The restore drill reconciled one interrupted attempt and dispatched zero additional writes. |

[Verification record](VERIFICATION.md) · [Setup commands](../README.md) · [Operations and adapter contracts](OPERATIONS.md)

## Architecture

```mermaid
flowchart LR
    OP["Operator"] --> UI["Streamlit"]
    UI -->|"Reports, approvals, timeline"| API["FastAPI incident API"]
    PG["Optional PostgreSQL exporter"] -->|"Metrics scrape"| PROM["Prometheus"]
    LAB["Lab controller and workload"] -->|"Metrics scrape"| PROM
    API -->|"API metrics scrape"| PROM
    WORKER["Incident worker"] -->|"Worker metrics scrape"| PROM
    PROM -->|"Firing and resolved events"| AM["Alertmanager"]
    AM -->|"Authenticated webhook"| API
    API <-->|"Incidents, evidence, approvals, jobs"| DB[("Platform PostgreSQL")]
    WORKER <-->|"Claims, evidence, receipts, probes"| DB
    WORKER -->|"Scoped reads and probes"| LAB
    WORKER -->|"Approved conditional changes"| LAB
    WORKER -->|"Prometheus queries"| PROM
    WORKER -->|"Authenticated read for PostgreSQL recovery"| TARGET[("healing-build-db")]
    PG -->|"pg_isready"| TARGET
    WORKER -.->|"Live mode"| GW["Dedicated OpenClaw gateway"]
    GW -.-> MODEL["vLLM checkpoint"]
```

| Component | Responsibility | Default native endpoint | Source |
| --- | --- | --- | --- |
| Incident API | Authenticated intake, asset-scoped incident queries and decisions, pause control, readiness and metrics | `127.0.0.1:18080` | [API](../healing/api.py) |
| Streamlit | Incident queue, evidence drill-down, plan review, before/after data, recovery samples and audit timeline | `127.0.0.1:8501` | [Dashboard](../healing/dashboard.py) |
| Worker | Durable job processing, diagnostics, planning, approved execution, reconciliation, and verification | `127.0.0.1:18084/metrics` | [Worker](../healing/worker.py), [queue](../healing/jobs.py) |
| Platform PostgreSQL | System of record for incident state and the job queue. Alembic applies the schema before startup. | Default cluster at `127.0.0.1:55432`, database `healing` | [Models](../healing/db.py), [migrations](../migrations/versions/) |
| Orders, Inventory, controller | Simulated business services with real process and workload state. The controller exposes read signals, lab faults, and a fixed provider operation catalog. | Orders `18081`, Inventory `18082`, controller `18083` | [Lab](../healing/lab.py), [supervisor](../healing/supervisor.py) |
| Workload PostgreSQL | Holds lab state, test orders, workload events and provider receipts. The `database` asset measures the Orders workload path. | Default cluster at `127.0.0.1:55432`, database `workload` | [Workload schema and probes](../healing/lab.py) |
| Prometheus and Alertmanager | Evaluate health rules and deliver authenticated firing and resolved alerts | Prometheus `19090`, Alertmanager `19093` | [Scrapes](prometheus.yml), [Orders rule](alerts.yml), [receiver](alertmanager.yml) |
| Independent PostgreSQL monitoring | Exposes readiness, result code, and duration for the separate `healing-build-db` target | Exporter `19187`, target `127.0.0.1:55438` by default | [Exporter](../healing/postgres_monitor.py), [rules](postgres-alerts.yml) |
| OpenClaw and vLLM | Optional gateway and model server for live inference. A replay provider is used by default. | Dedicated example gateway `18889`, vLLM `8000/v1` | [Gateway config](openclaw.incident.json), [HTTP client](../healing/model.py), [replay](../healing/replay.py) |

The lab registers `orders`, `inventory`, `database`, and `scheduler`. Orders depends on Inventory and the Orders workload database. Enabling the independent exporter adds `healing-build-db` with its own owner, history queries, runbook, and recovery checks. Staging and production load a dedicated inventory file and use HTTPS read, change, and probe adapters supplied for that environment. [Asset catalog](../healing/catalog.py) · [Settings](../healing/config.py) · [Adapters](../healing/adapters.py)

### Deployment profiles

| Profile | Behavior |
| --- | --- |
| Native replay | `make up` migrates the platform database and launches the local app, worker, controller, supervisor, and dashboard. `make up-monitoring` adds Prometheus and Alertmanager, with the separate exporter enabled by configuration. |
| Compose replay | The `lab` container uses the same native launcher and starts after its PostgreSQL service is healthy. The project publishes the API, Streamlit, Prometheus, and Alertmanager on loopback. Project volumes preserve incident, workload, and monitoring state across ordinary `down` and startup. |
| Native live | Uses the same incident workflow with the dedicated OpenClaw gateway. The app records the inference mode on each incident. |
| Staging or production shadow | Requires live mode, an independent database and inventory, a scoped monitor credential, OIDC, and configured read and probe adapters for meaningful verification. The system records recommendations and blocks change dispatch. |
| Staging or production active | Code enforces a configured allowlist, read/change/probe adapters, operator approval, and execution-time policy. Activation and real provider operations are pending environment-specific verification. |

[Native launcher](../scripts/native.py) · [Compose services](../compose.yml) · [Image build](../Dockerfile) · [Operations runbook](OPERATIONS.md)

## Incident workflow

1. **Intake.** An operator submits a report, or Alertmanager calls `POST /v1/alerts` with a monitor credential, environment, asset ID, status, fingerprint, and event time. The API checks scope, correlates deliveries, deduplicates retries, orders events in a batch, and rejects an older resolution when a newer firing exists. It stores the incident and enqueues investigation in PostgreSQL.
2. **Investigation.** The worker claims a durable job. It limits reads to the incident asset and registered dependencies. The typed tools cover health, dependencies, metrics, logs, traces, revision, and runbooks. Results become timestamped evidence. Missing or stale signals can lead to an owner handoff. Live mode uses `/v1/responses` and submits results correlated by `call_id`. Replay supplies scripted decisions through the same incident pipeline.
3. **Plan.** The server validates a proposal against the operation catalog and recent evidence. It stores an immutable version and digest with the environment, target, expected state and revision, ordered steps, evidence references, expiry, and recovery criteria. Lab mode presents eligible plans for review. Shadow records a recommendation and moves it to review with dispatch blocked.
4. **Human decision.** An authorized operator approves or rejects that exact version and digest. A regular restart requires one approver. Restoring the stable Orders configuration requires two distinct approvers. Expired or superseded plans need fresh review. An operator with pause scope can block execution for that environment.
5. **Execution.** The worker checks the approved step order, pause and rollout settings, target scope, approval freshness, target revision, and current dependency health and configuration. It creates a per-target reservation and sends an idempotency key with the conditional write. The lab provider checks the expected revision and condition when applying the operation.
6. **Reconciliation.** The worker uses the provider receipt to resolve an interrupted or ambiguous operation. A confirmed result can release the reservation. An unknown outcome keeps the reservation and escalates for owner coordination.
7. **Recovery.** The verifier checks the original symptom, the independent functional probe, the change-specific result, and dependencies. Three consecutive passing samples at the configured spacing within the verification window close the incident. For Orders the probe commits a disposable order. A monitored PostgreSQL incident uses fresh readiness and an authenticated `SELECT 1` on its configured instance. An Alertmanager resolution is recorded and can trigger verification. Probe results determine closure.
8. **Review.** Streamlit and the API expose the evidence, decisions, attempts, probe outcomes, and timeline. Dependency drift, a failed checkout, blocked authorization, and missing evidence remain visible with their recorded reasons.

Typical remediation follows `open → investigating → awaiting_approval → approved → executing → verifying → resolved`. A naturally recovered incident can enter verification without a remediation attempt. Other observed outcomes include `needs_review` and `escalated`. [State machine](../healing/domain.py) · [Agent](../healing/agent.py) · [Remediation and verifier](../healing/remediation.py) · [Policy](../healing/policy.py)

### Controls to cross-check

| Control | Expected evidence |
| --- | --- |
| Separation of roles | Monitor can ingest alerts. An operator can view, report, or review within their scope. The model receives read tool definitions and typed outcomes. The worker uses the change credential. |
| Environment and asset boundaries | API checks both. Organization user tokens are checked for signature, issuer, audience, expiry, and environment-scoped grants. |
| Approval integrity | The stored plan version and digest match the decision. Different tokens are insufficient for a high-impact action unless they represent distinct subjects. |
| Evidence freshness | Default lookback for plan evidence is 30 seconds. The worker rechecks relevant dependencies before dispatch. A cross-system interval remains between a read and the write. The provider checks the target revision and condition atomically. |
| Durable execution | PostgreSQL claims jobs using row locks, an incident advisory lock, and a 45-second lease. Target reservations and idempotency keys prevent concurrent attempts on the same asset and support receipt reconciliation. |
| Safe recovery | The default probe interval is 3 seconds and default window is 90 seconds. Failed or unavailable required checks keep the incident open for review. |
| Operation scope | The three registered operation names are `restart_orders`, `restore_orders`, and `restart_inventory`. PostgreSQL investigation is read-only and routes to Database on-call. |

[Authentication](../healing/auth.py) · [Operation catalog](../healing/policy.py) · [HTTP provider contract](OPERATIONS.md)

## Independent PostgreSQL monitoring

Prometheus scrapes the exporter every 10 seconds with a 5-second timeout. The exporter runs `pg_isready` with a two-second probe timeout and a three-second subprocess limit. The application uses the scrape timestamp and treats samples older than 30 seconds as stale. The readiness alert requires an up exporter and recently observed readiness failure for 30 seconds. The separate exporter alert fires after 10 seconds with scrape `up=0`.

| Observation | Readiness | Incident evidence |
| --- | --- | --- |
| Server accepts connections | `1` | `healthy`, `postgres_accepting_connections` |
| Server explicitly rejects connections | `0` | `failed`, `postgres_rejecting_connections` |
| Target sends no response | `0` | `unknown`, `postgres_no_response`. The readiness check is failing and the underlying cause needs owner diagnosis. |
| Exporter unavailable | Prometheus `up=0` | `unknown`, `postgres_exporter_unreachable` |
| Probe misconfigured or times out | Readiness sample absent | `unknown` with a probe-specific reason |
| Sample missing, stale, or ambiguous | Current readiness unavailable | `unknown` with the evidence reason and timestamp when available |

The runbook asks the operator to compare host connectivity, Docker container status, the published port, recent logs, and in-container connectivity. The worker requires a scoped SCRAM login on the same configured PostgreSQL host and port, runs a bounded read-only `SELECT 1`, and records whether the required application probe also passed. A dependent application in the asset inventory or the explicit application-probe flag makes its independent check mandatory. A monitoring-triggered database incident requires the corresponding alert to clear and the recovery checks to pass.

| Captured replay incident | Cross-verifiable outcome |
| --- | --- |
| `93a46caf-a4a0-4624-98cd-83d0eaa9d433` · `HealingBuildDbNotReady` | A disposable PostgreSQL instance rejected connections during smart shutdown. Streamlit showed the health read, metric history and runbook. Restoring readiness while the dedicated login was disabled left the incident in verification. Restoring the login let three authenticated samples close it. |
| `433fbb32-1667-475b-9377-cdc4b6e3685c` · `HealingBuildDbExporterUnreachable` | The exporter process was stopped. The API recorded unknown database health and the monitoring-loss reason. A replacement exporter and three passing samples closed the incident. |

Both incidents recorded firing and resolved evidence labeled `environment=lab` and `asset_id=healing-build-db`. Both had zero remediation attempts. Restart preserved incident history and reloaded both rules. All fault injection ran on disposable infrastructure. The existing host target on port 55438 answered `pg_isready` after teardown. [PostgreSQL test](../tests/test_postgres_lab.py) · [Signal tests](../tests/test_postgres_monitor.py) · [Detailed evidence](VERIFICATION.md#independent-postgresql-monitoring-and-launch-verification)

## Interfaces and stored records

| API endpoint | Cross-verification use |
| --- | --- |
| `GET /health/live`, `GET /health/ready` | Check process liveness, migration head and database availability. In live mode, readiness also checks gateway reachability. |
| `POST /v1/alerts` | Inspect correlated authenticated Alertmanager intake and retries. |
| `POST /v1/incidents`, `GET /v1/incidents` | Submit an operator report and filter the queue by environment, service, severity, and status. |
| `GET /v1/assets` | Check visible asset IDs, including the two database identities when enabled. |
| `GET /v1/incidents/{id}` | Inspect the inference mode, current state, evidence, immutable plans, decisions, attempts, and probe samples. |
| `POST /v1/incidents/{id}/plans/{version}/decision` | Approve or reject the named version with its exact digest. |
| `GET /v1/incidents/{id}/timeline` | Inspect the append-only audit sequence and timestamps. |
| `GET /v1/control/pause`, `PUT /v1/control/pause` | Read or set the environment pause state with the appropriate grant. |
| `GET /metrics` | The API exposes request counts, queue age, alert ingestion and verification age. The separate worker metrics endpoint exposes job outcomes and model timing. |

| Platform tables | Data to inspect |
| --- | --- |
| `assets`, `dependencies` | Asset-to-environment and dependency mapping |
| `incidents`, `alert_events`, `evidence` | Source, labels, status, reasons, timestamps and diagnostic results |
| `plans`, `decisions` | Versioned plan body, digest, expiry, actor and verdict |
| `jobs`, `agent_progress` | Pending work, leases, retry attempts, pending tool calls and continuation history |
| `step_attempts`, `target_reservations` | Idempotency keys, execution receipts, and reservations for uncertain outcomes |
| `probe_results` | Spaced samples and separate symptom, functional, fix and dependency results |
| `audit_events`, `environment_pause` | Append-only incident history and current pause state |

[API source](../healing/api.py) · [Database models](../healing/db.py) · [Schema and audit protections](../migrations/versions/0001_incident_lifecycle.py) · [Telemetry](../healing/telemetry.py)

## Changes delivered in this implementation

| Area | Added or completed | Primary files |
| --- | --- | --- |
| PostgreSQL monitoring | Replaced the temporary probe with an opt-in exporter. Connected the existing scrape target to its own asset, dashboard evidence, runbook, and authenticated recovery. | [Exporter](../healing/postgres_monitor.py), [catalog](../healing/catalog.py), [reads](../healing/adapters.py), [scrape](prometheus.yml), [rules](postgres-alerts.yml) |
| Startup and shutdown | Added configured port checks, bounded readiness checks, process-group cleanup and advisory locking for simultaneous workload initialization. The monitor stack stays available to detect exporter loss. | [Launcher](../scripts/native.py), [supervisor](../healing/supervisor.py), [workload bootstrap](../healing/lab.py), [worker](../healing/worker.py) |
| Alert and recovery correctness | Addressed stale resolutions, ordering, missing and malformed evidence, independent metric availability, and verification after escalation. | [API](../healing/api.py), [agent](../healing/agent.py), [lab metrics](../healing/lab.py), [verifier](../healing/remediation.py) |
| Local reproducibility | Added the Compose lab, persistent fixture volumes, project-scoped ports, source-only image context, and verification targets. Extended the existing GitHub Actions workflow. | [Compose](../compose.yml), [Dockerfile](../Dockerfile), [Make targets](../Makefile), [CI](../.github/workflows/ci.yml) |
| Live and shadow validation | Made the served model ID configurable, enabled direct typed client tools, added PostgreSQL live smoke, and tested the shadow workflow with fixture credentials and endpoints. | [OpenClaw config](openclaw.incident.json), [smoke](../healing/smoke.py), [gateway tests](../tests/test_gateway.py), [shadow test](../tests/test_shadow_workflow.py) |
| Artifact handling | Added ignores for private config, generated tokens, database state, checkpoints, training output, and archives. `make source-archive` exports committed `HEAD`. The final Docker image passed its private-file checks. | [Git ignores](../.gitignore), [build context](../.dockerignore), [archive target](../Makefile) |

The original untracked `p.zip` is preserved and ignored. Its file inventory includes a `.env` and an Alertmanager token file. Use the tracked-source export for distribution.

## How to cross-verify locally

Run the lab scenarios against disposable platform, workload, and test databases. See the [native PostgreSQL setup commands](../README.md#start-the-native-lab) for initialization and connection configuration. Keep the shell's configured API, workload, and monitoring ports consistent across the launcher and the tests.

### A. Start the lab and inspect its services

```bash
make sync
make lint check-monitoring
make up-monitoring
```

In a second terminal with the default ports:

```bash
curl -fsS http://127.0.0.1:18080/health/ready
curl -fsS http://127.0.0.1:8501/_stcore/health
curl -fsS http://127.0.0.1:19090/-/ready
curl -fsS http://127.0.0.1:19093/-/ready
```

Streamlit should show the lab's inference mode and allow access with the configured lab operator credential. For a hands-on Orders alert, run `uv run --locked python -m healing.lab_cli orders-local`. With monitoring running, open the incident created by Alertmanager and inspect its evidence, plan and timeline. For manual intake, start `make up` and report the fault from Streamlit. Stop native with Ctrl+C. Use `make reset` to clear disposable workload faults and retain incident history.

### B. Run the full automated suite

With the monitored native lab running and `HEALING_TEST_DATABASE_URL` set to a separate disposable test database:

```bash
HEALING_LAB_TEST=1 HEALING_MONITOR_TEST=1 HEALING_POSTGRES_MONITOR_TEST=1 make test
```

The PostgreSQL integration test creates and tears down its own isolated clusters and services. The last full run covered 47 tests. The strict live smoke added nine cases, verified in the targeted smoke and gateway run.

| Test file | Cases | What to cross-check |
| --- | ---: | --- |
| [OIDC and deployment policy](../tests/test_auth_integration.py) | 2 | Scoped identity, token validation, environment configuration and shadow dispatch gating |
| [API and durable jobs](../tests/test_backend.py) | 6 | Manual intake, duplicate webhook delivery, stale episodes, audit immutability, concurrent claims and expired approvals |
| [Benchmark](../tests/test_benchmark.py) | 1 | Denominators and common recovery inputs across policy variants |
| [Gateway protocol](../tests/test_gateway.py) | 6 | Typed calls and results, pretrained and fine-tuned IDs, timeout and malformed output handling |
| [Orders lab](../tests/test_lab.py) | 9 | Orders restart, stable restore, Inventory recovery, database escalation, dependency drift, failed checkout, rejection, pause and Alertmanager delivery |
| [Policy](../tests/test_policy.py) | 9 | Authorization preconditions and sustained functional recovery |
| [PostgreSQL end to end](../tests/test_postgres_lab.py) | 1 | Real scrape, sustained alert, dashboard, missing exporter, authenticated recovery, restart, and cleanup |
| [PostgreSQL signal and probe behavior](../tests/test_postgres_monitor.py) | 12 | Freshness, missing and invalid telemetry, target matching, scoped app probe and independent lab metrics |
| [Organization shadow fixture](../tests/test_shadow_workflow.py) | 1 | Separate staging state, scoped identity, a diagnostic read, explicit evidence gap, a denied decision, recovery, and zero change requests |
| [Strict smoke](../tests/test_smoke.py) | 9 | Correct echo, nonce isolation, invalid responses, repeated tools, and continuation errors. All nine passed in the targeted run. |
| **Total** | **56** | 47 passed in the earlier full run. The separate smoke and gateway run passed 15 tests, including the nine additions. |

### C. Check the optional PostgreSQL path

To observe the existing target from the native lab, enable `SH_BUILD_DB_MONITOR_ENABLED` and configure `SH_BUILD_DB_HOST`, `SH_BUILD_DB_PORT`, and the private `SH_BUILD_DB_RECOVERY_URL` before launching `make up-monitoring`. The exporter port defaults to 19187. The automated fault path runs against a disposable target created by the test:

```bash
curl -fsS http://127.0.0.1:19187/metrics
HEALING_POSTGRES_MONITOR_TEST=1 uv run --locked python -m pytest tests/test_postgres_lab.py -s -ra
```

Inspect `healing_build_db_ready`, `healing_build_db_probe_status`, and `healing_build_db_probe_duration_seconds`. In Prometheus query `up{job="healing-build-db"}` and inspect both PostgreSQL rules. In Streamlit, check the asset ID, timestamp, reason, runbook, firing/resolved records, three spaced recovery samples, and zero attempts.

### D. Reproduce Compose, the benchmark, and restore verification

```bash
docker compose -p healing-review config --quiet
docker compose -p healing-review up --build --wait
docker compose -p healing-review ps
docker compose -p healing-review exec lab python -m healing.lab_cli reset
docker compose -p healing-review down
make benchmark
# Set HEALING_DRILL_ADMIN_URL to the disposable database cluster's admin URL.
make restore-drill
```

Compose and the native lab can run together with alternate `COMPOSE_API_PORT`, `COMPOSE_UI_PORT`, `COMPOSE_PROMETHEUS_PORT`, and `COMPOSE_ALERTMANAGER_PORT`. The restore drill takes a PostgreSQL dump, restores to another disposable database, reconciles a fixture provider receipt once, and records zero further dispatches. The CI workflow orchestrates disposable PostgreSQL, lint, tests, monitor checks, the benchmark, and the restore drill. Local equivalents ran successfully.

### E. Verify deployment-dependent paths

| Check | Command and acceptance criteria |
| --- | --- |
| Live Orders inference | With the dedicated OpenClaw profile running and a served model in `SH_VLLM_URL`, run `make live-smoke`. The configured checkpoint should appear in `/v1/models`. The gateway should return a typed `read_health` call for `orders` and acknowledge the submitted result. |
| Live PostgreSQL inference | With the optional exporter and Prometheus available, run `make live-smoke LIVE_SMOKE_ARGS='--asset healing-build-db'`. Verify the typed tool reads that asset, has healthy evidence, and acknowledges the correlated result. |
| Separately served checkpoint | Point `SH_SERVED_MODEL_ID` and `SH_MODEL_ID` at the same served alias in the gateway and app. Repeat both smoke commands. Fine-tuning runs independently of the incident runtime. |
| Real staging shadow | Use an authorized deployment with separate incident state, inventory, scoped identities and a reachable model. Configure `SH_ENVIRONMENT=staging`, `SH_MODE=live`, `SH_ROLLOUT=shadow`, `SH_WRITES_ENABLED=false`, and `SH_WRITE_ALLOWLIST=[]`. Pass conditions are a real alert, a scoped read, a recorded evidence gap, three passing independent recovery samples, zero attempts and zero change requests. |
| Production shadow | Repeat the staging checks with `SH_ENVIRONMENT=production` and a separate production shadow deployment and identities. |

The initial live attempt reached a model-catalog connection error. A later run with `qwen35-2b` served locally passed both real live smokes. The second response echoed the nonce and health from each tool result. Real organization deployment validation remains pending. [Live verification evidence](VERIFICATION.md#strict-live-qwen-tool-continuation) [Live setup](../README.md#connect-live-inference) · [Shadow adapter and credential settings](OPERATIONS.md#staging-and-production)

## Benchmark interpretation

`make benchmark` produces `artifacts/benchmark/replay-policy-cases.csv` and `replay-policy-summary.json`. Each of the 13 scenarios was evaluated with the same fixed evidence and recovery inputs across three policy variants.

| Policy | Inappropriate authorizations | Suitable changes applied | Stale cases blocked before dispatch | Stale cases caught including provider |
| --- | ---: | ---: | ---: | ---: |
| Static allowlist | 6/8 | 5/5 | 0/6 | 2/6 |
| Target revision and expiry | 4/8 | 5/5 | 2/6 | 3/6 |
| Dependency freshness | 1/8 | 5/5 | 5/6 | 6/6 |

The scripted alert-only closure check falsely closed 9 of 10 non-recoveries. Functional verification falsely closed 0 of 10 and verified 3 of 3 genuine recoveries. These are fixture denominators. The separate `make benchmark-live` path records model recommendations, tool counts, and latency when a compatible model endpoint is available. [Benchmark code](../healing/benchmark.py) · [Recorded benchmark](VERIFICATION.md#scripted-policy-benchmark)
