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

Use `make up-monitoring` to include native `prometheus` and `prometheus-alertmanager` on PATH. Their loopback ports are 19090 and 19093. Prometheus scrapes the controller, API and worker. Alertmanager sends authenticated firing and resolved webhooks to FastAPI. The lab defaults to **replay** mode with scripted decisions and real diagnostic reads, provider operations, and database transactions.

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

The verifier requires three spaced successful samples of original symptom recovery, a committed disposable order, the expected change-specific signal, and relevant dependency health. A resolved webhook is recorded as evidence and cannot close an incident by itself.

## Connect live inference

Run OpenClaw in a dedicated private profile with a separate credential and workspace. The example [gateway configuration](ops/openclaw.incident.json) selects the `incident` agent and only the incident tool names. Keep gateway access on loopback or on a trusted private service network. Test the effective allowlist with the installed OpenClaw release. Use a patched supported Node runtime and confirm `openclaw --version` from the shell that launches the gateway. [OpenClaw installation](https://docs.openclaw.ai/install) · [OpenResponses API](https://docs.openclaw.ai/gateway/openresponses-http-api)

Serve `Qwen/Qwen3.5-9B` with a vLLM version that supports it. Choose a context and device memory budget for your server. The model card uses `--enable-auto-tool-choice --tool-call-parser qwen3_coder` for vLLM tool calling. Example on a capable private host:

```bash
vllm serve Qwen/Qwen3.5-9B --host 127.0.0.1 --port 8000 \
  --max-model-len 8192 --reasoning-parser qwen3 \
  --enable-auto-tool-choice --tool-call-parser qwen3_coder
openclaw models list --refresh --provider vllm
```

With `SH_GATEWAY_TOKEN`, `SH_VLLM_URL`, and `SH_VLLM_KEY` already available in the gateway's environment, start the dedicated profile on its own loopback port.

```bash
mkdir -m 700 -p artifacts/incident-gateway
export OPENCLAW_STATE_DIR="$PWD/artifacts/incident-gateway"
export OPENCLAW_CONFIG_PATH="$PWD/ops/openclaw.incident.json"
openclaw config validate
openclaw gateway run --bind loopback --port 18889
```

For this example set `SH_GATEWAY_URL=http://127.0.0.1:18889` in the app environment. Keep gateway and app tokens out of the Streamlit operator session.

Set `SH_MODE=live`, `SH_GATEWAY_URL`, `SH_GATEWAY_TOKEN`, `SH_VLLM_URL`, and `SH_VLLM_KEY`. Select the exact served checkpoint with `SH_MODEL_ID` and update the dedicated gateway model catalog when changing to a separately served checkpoint. The example uses `vllm/Qwen/Qwen3.5-9B`. Check that vLLM exposes the selected model at `/v1/models` and that the gateway enables `/v1/responses`. With the lab running, `make live-smoke` requires a real typed Orders health read and submits the correlated result back to the gateway. [OpenClaw vLLM provider](https://docs.openclaw.ai/providers/vllm) · [Qwen model card](https://huggingface.co/Qwen/Qwen3.5-9B)

## Verification and benchmark

```bash
make lint
HEALING_TEST_DATABASE_URL=postgresql+psycopg://healing:healing-local@127.0.0.1:55432/healing_test make test
HEALING_LAB_TEST=1 make scenarios
make benchmark
HEALING_DRILL_ADMIN_URL=postgresql+psycopg://healing:healing-local@127.0.0.1:55432/postgres make restore-drill
```

For the separate monitor smoke test, start `make up-monitoring` and run
`HEALING_LAB_TEST=1 HEALING_MONITOR_TEST=1 uv run --locked python -m pytest -k prometheus`.
Run the fault suite without the monitor to avoid two incident sources competing over the same disposable service.

The replay benchmark exports per-case CSV and a JSON summary under `artifacts/benchmark`. Approvals, clocks, dependency observations, and recovery outcomes are held constant across policy variants. The late provider revision conflict is accounted for separately from checks before dispatch. `make benchmark-live` uses the configured model to collect recommendations and measured tool calls and latency against the same input scenarios. It produces a separate live export and has no write dispatch.

See [operations and adapter contracts](ops/OPERATIONS.md) for staging, authorization, backup, retention, and an AIOpsLab profile. [Architecture planning](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/architecture) · [Model evaluation planning](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/model-evaluation) · [Implementation brief](https://github.com/Murali-co/Self-Healing-Infrastructure-AI/tree/docs/codex-build-prompt)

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
