# Incident pilot for Qwen3.5-2B

This archive contains 60 training examples and 16 held-out evaluation examples.
Two training examples were transcribed and compacted from lab screenshots. The
other 74 examples are synthetic and need operator review before use. These
are compact decision and acknowledgment examples in Alpaca format. A tool
selection target is JSON text. The archive does not encode native multi-turn
function calls, provider call IDs, or tool responses as separate chat turns.

The held-out scenario families are absent from training. Repetitions
within each training family are scenario variations, not independent incidents.
Keep the held-out files out of training. The evaluation is small and intended
as a sanity check. For nonce scoring also use the project's dynamic nonce smoke
test, which supplies fresh values. Free-form summary and reason text can differ
if the action and underlying rationale match.

## Stage and run

Extract the archive into the project directory. It creates a new folder called
infrastructure_incidents_v1. Run the command below from the project directory after the
llama.cpp server is stopped and GPU memory is available.

```bash
(
  set -e
  source "$HOME/.venvs/llamafactory/bin/activate"
  mkdir -p training_runs
  output_dir="$(mktemp -d training_runs/qwen35-incident-pilot-XXXXXX)"
  llamafactory-cli train \
    --model_name_or_path Qwen/Qwen3.5-2B \
    --stage sft --do_train true \
    --finetuning_type lora --quantization_bit 4 \
    --lora_target q_proj,v_proj --lora_rank 8 \
    --template qwen3_5 \
    --dataset_dir infrastructure_incidents_v1 --dataset incident_pilot_train \
    --cutoff_len 512 --per_device_train_batch_size 1 \
    --gradient_accumulation_steps 4 --num_train_epochs 1 \
    --learning_rate 0.0001 --bf16 true \
    --logging_steps 1 --report_to none \
    --output_dir "$output_dir"
  test -s "$output_dir/adapter_model.safetensors"
  printf 'Saved adapter to %s\n' "$output_dir"
)
```

The 512-token cutoff is a starting setting. Inspect preprocessing output for
truncation and keep the complete target reply. Train from the original base
checkpoint. Reuse equivalent serving settings when comparing the adapter to
the base model. Record valid JSON rate, correct action and arguments, and the
dynamic nonce check separately. Keep production writes disabled during model
evaluation. The held-out examples use the same compact representation as
training. They complement the separate live gateway smoke and fixture tests.


## Coverage and action scope

The archive includes host CPU, memory, storage, power and hardware, GPU,
DNS and networking, services and containers, deployments, databases,
queues and scheduled jobs, identity and certificates, defensive security
signals, monitoring, and recovery verification. The broad host and
organization examples assume there are no registered mutations, so they
mostly train escalation. They do not add collectors, permissions, or
remediation tools to the application. The compact Alpaca tool-selection
example is a text decision and is best evaluated separately from actual
tool-call transport. Held-out scenarios differ by failure mode. Topic
areas may appear in both splits.
