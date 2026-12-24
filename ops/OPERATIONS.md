# Operations and adapter contracts

## Capability matrix

| Domain | Implementation |
| --- | --- |
| Applications | Orders and Inventory direct health, supervised lab restart, independent test order, normalized production read/change contracts |
| Deployments | Versioned lab configuration and operator-approved restore to the compatible stable revision |
| Databases | Orders workload connectivity plus opt-in monitoring and authenticated recovery for `healing-build-db`. Database owner handles remediation. |
| Scheduled work | Scheduler observation in the lab and normalized production read contract |
| Hosts, networks, DNS, certificates, identity, queues and containers | Registered asset types and normalized HTTPS read contract. Service owners supply implementations and runbooks. |
| Metrics and alerts | Prometheus health range query and authenticated Alertmanager webhook |
| Logs and traces | Bounded event codes and trace summaries through the read adapter, plus optional OTLP export for platform traces |

## Staging and production

Run separate application, worker, gateway, PostgreSQL database, queue, credentials, and inventory per environment. Migrate and seed using `python -m healing.bootstrap` before starting `uvicorn healing.api:app` and `python -m healing.worker`. Use separate deployment identities. Give only the worker the change adapter and probe credentials. Keep the gateway token and model endpoint private. Set `SH_ENVIRONMENT` to `staging` or `production` and `SH_MODE=live`. Begin with `SH_ROLLOUT=shadow` to record recommendations while blocking dispatch. The API requires the configured issuer, audience, JWKS endpoint and environment-scoped inventory. Use an OIDC access token with the issuer-managed claim:

```json
{"healing_grants":{"staging":{"read":["orders","inventory"],"report":["orders"],"approve":["orders"]}}}
```

Issue an environment-wide `pause` grant separately for the on-call lead. Use independent approver subjects for high-impact actions. Fixture-based tests cover signature verification, issuer, audience, expiry and scoped grants. An organization's identity lifecycle and real OIDC connectivity need deployment verification.

For shadow validation, set `SH_WRITES_ENABLED=false`, `SH_WRITE_ALLOWLIST=[]`, and leave `SH_CHANGE_ADAPTER_URL` and `SH_CHANGE_ADAPTER_TOKEN` empty. Provide `SH_DATABASE_URL`, `SH_INVENTORY_FILE`, `SH_OIDC_ISSUER`, `SH_OIDC_AUDIENCE`, `SH_OIDC_JWKS_URL`, `SH_SERVICE_MONITOR_TOKEN`, `SH_READ_ADAPTER_URL`, `SH_READ_ADAPTER_TOKEN`, `SH_PROBE_ADAPTER_URL`, `SH_PROBE_ADAPTER_TOKEN`, and the dedicated `SH_GATEWAY_URL`, `SH_GATEWAY_TOKEN`, and `SH_MODEL_ID`. Use `SH_VLLM_URL` and `SH_VLLM_KEY` to check catalog discovery. Set `SH_PROMETHEUS_URL` if the model needs metric history.

1. Route a real Alertmanager firing event to `/v1/alerts` with `environment` and `asset_id` labels matching the inventory and a separate alert-only credential.
2. Use the scoped OIDC identity to confirm the alert, diagnostic results, and recorded recommendation. Exercise one intentionally unavailable diagnostic source and confirm that it appears as missing or unknown evidence.
3. Restore service and confirm the resolved webhook. Verify that the independent probe fails while functional service is unavailable and that three spaced successful samples resolve the incident once service recovers.
4. Confirm that the incident has zero attempts, any approval request for the shadow proposal returns a conflict, and the change-adapter receives zero requests. Save anonymized incident and adapter records as deployment evidence.

An inventory file is a JSON array of assets. Bind asset IDs to the stable environment inventory. Example:

```json
[
  {"id":"orders","service":"orders","kind":"application","owner":"Orders","dependencies":["inventory"]},
  {"id":"inventory","service":"inventory","kind":"application","owner":"Inventory","dependencies":[]}
]
```

Use a trusted HTTPS adapter in `SH_READ_ADAPTER_URL`. `GET /signals/{asset_id}` returns `asset_id`, `health`, `revision`, `configuration`, `generation`, and a normalized cause. The observation revision is a monotonically increasing target version. `GET /events/{asset_id}?limit=10` returns bounded event codes. `GET /traces/{asset_id}?limit=10` returns normalized `{"traces":[{"latency_ms":25,"outcome":"ok"}]}` summaries when an organization trace source is configured. Keep secret-bearing raw diagnostics in the owner's tooling. A Prometheus backend can supply `healing_asset_healthy{asset_id,environment}` for production. Read evidence gaps become explicit handoffs.

To enable staged writes, configure distinct authenticated URLs for read, change, and probe adapters, then set `SH_ROLLOUT=active` and explicit entries in `SH_WRITE_ALLOWLIST`, for example `["orders:restart_orders"]`. The initial operation catalog recognizes the three named Orders/Inventory operations. Add organization-specific operation types and provider contracts in code before granting write capabilities to other assets.

The change adapter implements `POST /operations` and `GET /operations/{idempotency_key}`. It must durably associate the key with exactly one operation and apply the stored revision and condition check atomically at the target. A terminal response contains the same `key` and a `status` of `applied`, `revision_conflict`, or `condition_conflict`. Lookup must return the existing terminal receipt when one exists. The probe adapter implements `POST /probe` and returns `{"committed":true}` only if its independent functional transaction succeeds. Both must be tested with trusted owner credentials in an authorized environment before activation.

## Failure response and recovery

Check API readiness, gateway reachability, vLLM catalog and worker health. Scrape the worker metrics listener separately on its trusted network. Suggested starting alert thresholds are queue age above 30 seconds for five minutes, alert ingestion p95 above 30 seconds for five minutes, repeated model or worker job errors for five minutes, and verification age above its configured window plus one polling interval. Use dashboard timeline and the correlated incident ID for triage. In production, protect metrics, logs, database and audit exports using organization access policy.

Set the environment pause control for manual takeover. Inspect the immutable plan, recorded decisions, step attempts and provider receipts. An uncertain attempt reserves its target until an owner confirms the external outcome. Reconcile the provider receipt and observed target status before releasing a reservation through an authorized backend maintenance procedure. Keep audit records of maintenance and any manual operation. An altered target or scope requires a new reviewed plan. Known-good revision restoration is an explicit plan operation. The shipped lab catalog has no automatic failure-triggered compensation.

For production, use organization-managed highly available PostgreSQL where required, physical/base backups with archived WAL for point-in-time recovery, and regular recovery exercises. Choose retention and recovery objectives with asset owners. The lab drill dumps and restores the platform database into a separate disposable database, then checks that an interrupted step is reconciled against its provider receipt without dispatching again. It uses a fixture receipt to exercise a lost response deterministically. A provider may have advanced beyond the restored database; reconcile outstanding attempts and confirm the measurement window after restoration.

## AIOpsLab profile

Run [AIOpsLab](https://github.com/aiopslab/AIOpsLab) only on an authorized disposable Kubernetes sandbox. Allocate a separate inventory, monitoring receiver, model configuration, and incident database. Map named synthetic faults and affected workload IDs into Alertmanager and the read adapter. Configure an independent transaction probe and preserve the injected fault and recovery labels outside the agent's evidence. Begin in shadow mode, then run named, approved operations only in the isolated sandbox. Export live scores independently of scripted replay, using the same scenario labels and denominators. The native lab does not depend on Kubernetes.
