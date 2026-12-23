# Self-Healing Infrastructure AI

Investigate alerts and operator reports, build versioned remediation plans, review changes in Streamlit, and verify recovery through a real transaction. PostgreSQL persists incident history, jobs, model continuations, execution reservations, and probe results. The native lab runs on loopback with separate Orders, Inventory, and PostgreSQL workload state.

## Start the native lab

Install Python 3.12, [uv](https://docs.astral.sh/uv/), and PostgreSQL 16 server and client tools. On Ubuntu the server executables usually live under `/usr/lib/postgresql/16/bin`. If an isolated PostgreSQL instance is already running, configure the platform and workload URLs and start at `make sync`.

From the repository root in Bash:

```bash
export PATH="/usr/lib/postgresql/16/bin:$PATH"
mkdir -p artifacts/native-pg
initdb -D artifacts/native-pg/data -U healing --auth-local=trust \
  --auth-host=scram-sha-256 --pwfile=<(printf '%s\n' healing-local)
pg_ctl -D artifacts/native-pg/data -l artifacts/native-pg/postgres.log \
  -o '-h 127.0.0.1 -p 55432' start
for database in healing workload healing_test; do
  PGPASSWORD=healing-local createdb -h 127.0.0.1 -p 55432 -U healing "$database"
done
cp -n .env.example .env
make sync
make up
```

Open Streamlit at http://127.0.0.1:8501 and enter `local-operator-demo`. The second independent lab operator uses `local-second-demo`. FastAPI listens at http://127.0.0.1:18080. Stop the lab with Ctrl+C. Stop PostgreSQL with `pg_ctl -D artifacts/native-pg/data stop`. Both preserve data. Start an initialized database again with the existing `pg_ctl` command.

Use `make up-monitoring` to include native `prometheus` and `prometheus-alertmanager` on PATH. Their loopback ports are 19090 and 19093. Prometheus scrapes the controller, API and worker. Alertmanager sends authenticated firing and resolved webhooks to FastAPI. The lab defaults to **replay** mode with scripted decisions and real diagnostic reads, provider operations, and database transactions. The launcher waits for each component to become ready and exits on port conflicts or startup failures. If a port is occupied, set the matching variable before launch. The native launch ports are `HEALING_API_PORT`, `LAB_ORDERS_PORT`, `LAB_INVENTORY_PORT`, `LAB_CONTROLLER_PORT`, `SH_WORKER_METRICS_PORT`, `HEALING_STREAMLIT_PORT`, `HEALING_PROMETHEUS_PORT`, and `HEALING_ALERTMANAGER_PORT`. Use `HEALING_MONITOR_STATE_DIR` to give a second lab separate monitoring state, and give it separate platform and workload databases.

## Start the Docker Compose lab

```bash
docker compose -p healing-lab up --build --wait
docker compose -p healing-lab ps
docker compose -p healing-lab exec lab python -m healing.lab_cli orders-local
docker compose -p healing-lab down
```

Open Streamlit at http://127.0.0.1:8501. Compose keeps its two databases and monitoring state in project-specific volumes. To avoid overlapping native ports, set `COMPOSE_API_PORT`, `COMPOSE_UI_PORT`, `COMPOSE_PROMETHEUS_PORT`, and `COMPOSE_ALERTMANAGER_PORT` before startup. The Compose profile runs the core replay lab and leaves the host PostgreSQL exporter disabled.

## Monitor the separate PostgreSQL instance

The Orders dependency `database` still uses `LAB_DATABASE_URL`. Enable monitoring for the separate `healing-build-db` asset on the native lab:

```bash
export SH_BUILD_DB_MONITOR_ENABLED=true
export SH_BUILD_DB_HOST=127.0.0.1 SH_BUILD_DB_PORT=55438
export SH_BUILD_DB_EXPORTER_PORT=19187
# Load SH_BUILD_DB_RECOVERY_URL from your private environment or .env first.
make check-monitoring
make up-monitoring
# In a second terminal
curl -fsS http://127.0.0.1:19187/metrics
```

Set `SH_BUILD_DB_RECOVERY_URL` to a PostgreSQL URL with a dedicated SCRAM login and CONNECT access to a database on the same configured host and port. The account needs no table access. Optionally set `SH_BUILD_DB_READINESS_USER` and `SH_BUILD_DB_READINESS_DATABASE` to valid identifiers for `pg_isready`. Recoveries require fresh healthy readiness and three spaced authenticated, read-only `SELECT 1` samples. Tune spacing with `SH_PROBE_INTERVAL` and the window with `SH_PROBE_WINDOW`. If a dependent application's probe is required, set `SH_BUILD_DB_APPLICATION_PROBE_REQUIRED=true` and supply `SH_PROBE_ADAPTER_URL` and `SH_PROBE_ADAPTER_TOKEN`. A registered application depending on the database also requires that adapter. It must return `{"committed":true}` for an independent functional check scoped to `healing-build-db`.

Prometheus alerts after 30 seconds of sustained readiness failures and separately after 10 seconds of exporter loss. Streamlit shows the asset, owner, runbook, timestamps, and probe reason. A reachable server rejecting connections is failed. An unreachable host, exporter outage, stale sample, or invalid probe is unknown. Use the incident runbook to compare host and in-container connectivity, published ports, container status, and recent logs. Database incidents escalate to Database on-call and have zero registered database operations.

## Exercise the workflow

In a second terminal:

```bash
uv run --locked python -m healing.lab_cli orders-local
```

In Streamlit, report an incident for `orders`, review the restart plan, approve it, and inspect recovery. With monitoring enabled, the Orders alert creates the incident automatically. Use one intake path to avoid opening two independent incidents.

| Lab fault | Expected behavior |
| --- | --- |
| `orders-local` | Approved restart replaces the supervised Orders process. |
| `bad-revision` | Two approvals authorize restoration of the known-compatible stable configuration. |
| `inventory` | Identifies the upstream fault and proposes an Inventory restart. |
| `database` | A real Orders query fails against the disabled workload table. Escalates to Database on-call. |
| `inventory` while an Orders restart awaits approval | The worker records dependency drift and pauses the original version. A fresh investigation can propose a different plan. |
| `checkout-only` and a resolved health alert | A disposable order still fails. The incident stays open. |
| `unrelated` while a restart awaits approval | The scheduler fault is outside the approved dependency set. |

`make reset` resets only lab faults and restores the workload table if disabled. It preserves incidents, audits, operation receipts, and disposable test orders. The lab supervisor restarts the affected child processes when their generation changes.

## Interfaces and access

| Method and path | Purpose |
| --- | --- |
| `POST /v1/alerts` | Alertmanager webhook using a monitor-only bearer credential. Correlates environment, asset, source and fingerprint. |
| `POST /v1/incidents` | Operator report with environment, optional asset, severity and summary. |
| `GET /v1/incidents` | Queue filters `status`, `environment`, `severity`, `service`, `limit` and `offset`. |
| `GET /v1/assets` | Assets visible to the authenticated operator. |
| `GET /v1/incidents/{id}` | Hypotheses, dependencies, evidence, immutable plans, decisions, attempts and probes. |
| `POST /v1/incidents/{id}/plans/{version}/decision` | `{"verdict":"approve","digest":"<plan digest>","comment":""}` or `reject`. |
| `GET /v1/incidents/{id}/timeline` | Append-only audit sequence with `after` pagination. |
| `GET/PUT /v1/control/pause` | Read or change the pause state using a pause-scoped role. |
| `GET /health/live`, `GET /health/ready` | Process liveness, current database schema, and gateway reachability. Run the separate smoke test for inference. |

The server verifies identity and scope. Monitor credentials authorize intake only. The model receives read schemas and bounded incident context, and the worker holds the change credential. A plan locks in conditions, target, order, evidence references, step version, and expiry. Execution rechecks relevant evidence, approval state, pause and the target revision. Uncertain outcomes keep the reservation for manual coordination. Dependency observations and writes across independent systems retain a check-to-write race. The provider's conditional revision check covers target changes in that interval.

The verifier requires three spaced successful samples of the original symptom, the expected change-specific signal, relevant dependency health, and the asset's independent functional check. A resolved webhook is recorded as evidence and cannot close an incident by itself.

## Connect live inference

Run OpenClaw in a dedicated private profile with a separate credential and workspace. The example [gateway configuration](ops/openclaw.incident.json) selects the `incident` agent, exposes typed client schemas directly, and limits the tool list to incident reads. Keep gateway access on loopback or on a trusted private service network. Test the effective allowlist with the installed OpenClaw release. Use a patched supported Node runtime and confirm `openclaw --version` from the shell that launches the gateway. [OpenClaw installation](https://docs.openclaw.ai/install) · [OpenResponses API](https://docs.openclaw.ai/gateway/openresponses-http-api)

Serve `Qwen/Qwen3.5-9B` with a vLLM version that supports it. Choose a context and device memory budget for your server. The model card uses `--enable-auto-tool-choice --tool-call-parser qwen3_coder` for vLLM tool calling. Example on a capable private host:

```bash
vllm serve Qwen/Qwen3.5-9B --host 127.0.0.1 --port 8000 \
  --max-model-len 8192 --reasoning-parser qwen3 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder
```

With `SH_GATEWAY_TOKEN`, `SH_VLLM_URL`, and `SH_VLLM_KEY` already available in the gateway's environment, start the dedicated profile on its own loopback port.

```bash
mkdir -m 700 -p artifacts/incident-gateway
export OPENCLAW_STATE_DIR="$PWD/artifacts/incident-gateway"
export OPENCLAW_CONFIG_PATH="$OPENCLAW_STATE_DIR/openclaw.json"
install -m 600 ops/openclaw.incident.json "$OPENCLAW_CONFIG_PATH"
export SH_SERVED_MODEL_ID=Qwen/Qwen3.5-9B
export SH_MODEL_ID="vllm/$SH_SERVED_MODEL_ID"
openclaw config validate
openclaw models list --refresh --provider vllm
openclaw gateway run --bind loopback --port 18889
```

For this example set `SH_GATEWAY_URL=http://127.0.0.1:18889` in the app environment. Keep gateway and app tokens out of the Streamlit operator session.

For a separately served fine-tuned checkpoint, serve its path with `vllm serve "$CHECKPOINT_PATH" --served-model-name incident-ft` plus the host, port, context, and parser settings above. Start a dedicated gateway with `SH_SERVED_MODEL_ID=incident-ft` and `SH_MODEL_ID=vllm/incident-ft`. The app and gateway must use the same model ID.

In the app shell, load `SH_GATEWAY_TOKEN`, `SH_VLLM_URL` (including `/v1`), `SH_VLLM_KEY` and the selected `SH_MODEL_ID`, then run:

```bash
export SH_MODE=live SH_GATEWAY_URL=http://127.0.0.1:18889
make up-monitoring
# In another shell with the same configuration
make live-smoke
make live-smoke LIVE_SMOKE_ARGS='--asset healing-build-db'
```

The database smoke also needs the optional exporter enabled and `SH_PROMETHEUS_URL` pointing at its Prometheus. Each smoke requires discovery of the configured checkpoint at `/v1/models`, a typed health read for the requested asset, and acknowledgment of the correlated result at `/v1/responses`. [OpenClaw vLLM provider](https://docs.openclaw.ai/providers/vllm) · [Qwen model card](https://huggingface.co/Qwen/Qwen3.5-9B)

## Verification and benchmark

```bash
make lint check-monitoring
HEALING_TEST_DATABASE_URL=postgresql+psycopg://healing:healing-local@127.0.0.1:55432/healing_test make test
HEALING_LAB_TEST=1 make scenarios
make benchmark
HEALING_DRILL_ADMIN_URL=postgresql+psycopg://healing:healing-local@127.0.0.1:55432/postgres make restore-drill
```

The independent PostgreSQL test starts and stops its own disposable clusters and monitoring stack. PostgreSQL server tools, Prometheus, and Alertmanager must be installed. Run it with:

```bash
HEALING_POSTGRES_MONITOR_TEST=1 uv run --locked python -m pytest tests/test_postgres_lab.py -s -ra
```

For the separate Orders monitor smoke test, start `make up-monitoring` and run
`HEALING_LAB_TEST=1 HEALING_MONITOR_TEST=1 uv run --locked python -m pytest -k prometheus`.
Run the fault suite without the monitor to avoid two incident sources competing over the same disposable service.

The replay benchmark exports per-case CSV and a JSON summary under `artifacts/benchmark`. Approvals, clocks, dependency observations, and recovery outcomes are held constant across policy variants. The late provider revision conflict is accounted for separately from checks before dispatch. `make benchmark-live` uses the configured model to collect recommendations and measured tool calls and latency against the same input scenarios. It produces a separate live export and has no write dispatch.

See [operations and adapter contracts](ops/OPERATIONS.md) for staging, authorization, backup, retention, and an AIOpsLab profile. [Architecture planning](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/architecture) · [Model evaluation planning](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/model-evaluation) · [Implementation brief](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/codex-build-prompt)

## Stage in shadow mode

On an authorized deployment with separate incident PostgreSQL, inventory, and scoped identities, load the database, model, OIDC, monitor, read-adapter, and probe-adapter settings described in the [operations runbook](ops/OPERATIONS.md). Start shadow mode with writes disabled:

```bash
export SH_ENVIRONMENT=staging SH_MODE=live SH_ROLLOUT=shadow
export SH_WRITES_ENABLED=false SH_WRITE_ALLOWLIST='[]'
make migrate
uv run --locked uvicorn healing.api:app --host 127.0.0.1 --port 18080
# In a second shell with the same configuration
uv run --locked python -m healing.worker
```

Send a staging Alertmanager event, inspect a diagnostic read and an explicit evidence gap with a scoped operator identity, restore the fault, then confirm three independent recovery samples and zero attempts or change-adapter requests. The same settings apply to production shadow with `SH_ENVIRONMENT=production` and a dedicated production deployment.

## Export source

`make source-archive` exports the committed tree as `self-healing-source.zip`. Docker builds use an allowlisted source context. Keep private configuration, database state, generated tokens, and training output in ignored locations.

## Compare the pretrained model and incident adapter locally

Use the existing CUDA-enabled LLaMA-Factory Python environment and a cached `Qwen/Qwen3.5-2B` snapshot. The evaluator runs inference using one 4-bit model with the adapter disabled and enabled. It uses the same rendered prompt and greedy settings for each pair.

```bash
project_deps=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
source "$HOME/.venvs/llamafactory/bin/activate"
PYTHONPATH="$project_deps" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  python -m scripts.evaluate_qwen --revision 15852e8c16360a2fea060d615a32b45270f8a8fc
```

Each run writes a new `eligibility_contract_*.json` in the adapter's `evaluation/` directory. The report contains 16 original held-out cases, four mixed checks across the database and Inventory pairs, and six added checks. The mixed prompts expose the same two actions and registered restart in every case. Each failed dependency is paired with the shared healthy control. A case with no specified stage is treated as an initial investigation. Missing evidence stays unknown, and a proposal only passes when its steps are eligible.

The report saves the exact prompts, raw responses, checkpoint revision, and separate scores for schema validity, action availability, decision correctness, tool arguments, and nonce and health matches. Use `--output` to choose a new filename.

## Fine-tuning reference

Run training separately in a Qwen3.5-compatible LLaMA-Factory environment with a suitable BF16 GPU. Put reviewed ShareGPT conversations and tool definitions, calls, results, and continuations in `./data/incident_traces.json`. Register the dataset in `./data/dataset_info.json`.

```json
{
  "incident_traces": {
    "file_name": "incident_traces.json",
    "formatting": "sharegpt",
    "columns": {"messages": "conversations", "tools": "tools"}
  }
}
```

```bash
llamafactory-cli train \
  --model_name_or_path Qwen/Qwen3.5-9B \
  --stage sft --do_train --finetuning_type lora \
  --template qwen3_5 --lora_target all \
  --dataset_dir ./data --dataset incident_traces \
  --cutoff_len 2048 --per_device_train_batch_size 1 \
  --gradient_accumulation_steps 8 --learning_rate 1e-4 \
  --num_train_epochs 1 --bf16 --report_to none \
  --output_dir ./adapters/qwen35-incident
```

[LLaMA-Factory Qwen3.5 reference](https://blog.llamafactory.net/posts/qwen3_5_finetuning/) · [Dataset format](https://github.com/hiyouga/LlamaFactory/blob/main/data/README.md)
