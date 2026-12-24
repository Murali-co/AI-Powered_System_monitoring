"""Local laptop alert monitor. Run separately from the Streamlit process."""

import json
import math
import os
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1] / "artifacts"
SETTINGS = ROOT / "laptop-alert-settings.json"
STATUS = ROOT / "laptop-alert-status.json"

# (Label, unit, comparison, initial limit, step)
METRICS = {
    "cpu_usage": ("CPU usage", "%", "above", 85.0, 1.0),
    "gpu_usage": ("GPU usage", "%", "above", 95.0, 1.0),
    "cpu_temperature": ("CPU temperature", "°C", "above", 85.0, 1.0),
    "gpu_temperature": ("GPU temperature", "°C", "above", 85.0, 1.0),
    "ram_usage": ("RAM usage", "%", "above", 90.0, 1.0),
    "vram_usage": ("VRAM usage", "%", "above", 95.0, 1.0),
    "disk_free": ("Root disk free", "GiB", "below", 10.0, 1.0),
    "fan_speed": ("Lowest reported fan speed", "RPM", "below", 500.0, 50.0),
}


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            json.dump(value, temporary, indent=2)
            temporary.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def load_rules():
    defaults = {
        metric: {"enabled": metric != "fan_speed", "limit": limit, "duration": 15}
        for metric, (_, _, _, limit, _) in METRICS.items()
    }
    saved = load_json(SETTINGS, {})
    for metric, rule in defaults.items():
        rule.update(saved.get(metric, {}))
        limit = rule["limit"]
        duration = rule["duration"]
        if (
            type(rule["enabled"]) is not bool
            or type(limit) not in (int, float)
            or not math.isfinite(limit)
            or limit < 0
            or (METRICS[metric][1] == "%" and limit > 100)
            or type(duration) is not int
            or not 0 <= duration <= 3600
        ):
            raise ValueError(f"Invalid laptop alert rule: {metric}")
    return defaults


@dataclass
class Condition:
    rule: tuple | None = None
    started: float | None = None
    event: dict | None = None

    def evaluate(self, metric, rule, value, tick, timestamp, publish):
        label, unit, direction, _, _ = METRICS[metric]
        signature = rule["enabled"], rule["limit"], rule["duration"]
        if signature != self.rule:
            if self.event:
                publish({**self.event, "status": "resolved", "endsAt": timestamp})
                self.event = None
            self.rule, self.started = signature, None

        if value is None and rule["enabled"]:
            self.started = None
            return "Unavailable"

        breach = rule["enabled"] and (
            value > rule["limit"] if direction == "above" else value < rule["limit"]
        )
        if not breach:
            self.started = None
            if self.event:
                resolution = {**self.event, "status": "resolved", "endsAt": timestamp}
                publish(resolution)
                self.event = None
            return "Normal" if rule["enabled"] else "Disabled"

        if self.started is None:
            self.started = tick
        if tick - self.started < rule["duration"] and self.event is None:
            return "Pending"

        if self.event is None:
            self.event = {
                "status": "firing",
                "labels": {
                    "environment": "lab",
                    "asset_id": "laptop",
                    "alertname": f"laptop_{metric}",
                    "severity": "warning",
                },
                "annotations": {
                    "summary": (
                        f"{label}: {value:.1f} {unit} is {direction} the configured "
                        f"limit of {rule['limit']:g} {unit} for {rule['duration']} seconds"
                    )
                },
                "fingerprint": f"laptop:{metric}",
                "startsAt": timestamp,
            }
        # The intake deduplicates repeated deliveries with the same start time.
        publish(self.event)
        return "Alerting"


def samples(previous):
    from healing import laptop_metrics as hardware

    current = hardware.cpu_times()
    cpu = None
    if previous and current and current[0] > previous[0]:
        cpu = min(
            100.0, max(0.0, 100 * (1 - (current[1] - previous[1]) / (current[0] - previous[0])))
        )
    memory = hardware.ram_usage()
    graphics = hardware.gpu_metrics()

    def gpu_max(key):
        return max(
            (value for row in graphics if (value := hardware.number(row[key])) is not None),
            default=None,
        )

    vram = []
    for row in graphics:
        used = hardware.number(row["memory.used"])
        total = hardware.number(row["memory.total"])
        if used is not None and total:
            vram.append(100 * used / total)

    return current, {
        "cpu_usage": cpu,
        "gpu_usage": gpu_max("utilization.gpu"),
        "cpu_temperature": max((row[1] for row in hardware.cpu_temperatures()), default=None),
        "gpu_temperature": gpu_max("temperature.gpu"),
        "ram_usage": 100 * memory[0] / memory[1] if memory and memory[1] else None,
        "vram_usage": max(vram, default=None),
        "disk_free": shutil.disk_usage("/").free / 1024**3,
        "fan_speed": min((row["RPM"] for row in hardware.fan_speeds()), default=None),
    }


def main():
    env = {**dotenv_values(".env"), **os.environ}
    url = env.get("HEALING_API_URL") or "http://127.0.0.1:18080"
    token = env.get("SH_LAB_MONITOR_TOKEN") or "local-monitor-demo"
    previous = None
    conditions = {metric: Condition() for metric in METRICS}
    delivered = {}
    with httpx.Client(timeout=3, trust_env=False) as client:

        def publish(event):
            label = event["labels"]["alertname"]
            key = event["status"], event["startsAt"]
            if delivered.get(label) == key:
                return
            response = client.post(
                url.rstrip("/") + "/v1/alerts",
                headers={"Authorization": f"Bearer {token}"},
                json={"alerts": [event]},
            )
            response.raise_for_status()
            delivered[label] = key
            print(event["status"], event["annotations"]["summary"], flush=True)

        print("Laptop monitor running; reloads saved limits every 2 seconds", flush=True)
        while True:
            rules = load_rules()
            previous, readings = samples(previous)
            tick = monotonic()
            timestamp = datetime.now(UTC).isoformat()
            snapshot = {}
            for metric, value in readings.items():
                rule = rules[metric]
                try:
                    status = conditions[metric].evaluate(
                        metric, rule, value, tick, timestamp, publish
                    )
                except httpx.HTTPError as exc:
                    status = "Delivery retry"
                    print(
                        f"{metric}: incident API delivery failed ({type(exc).__name__})", flush=True
                    )
                snapshot[metric] = {"value": value, "status": status, **rule}
            save_json(STATUS, {"sampled_at": timestamp, "metrics": snapshot})
            sleep(2)


if __name__ == "__main__":
    main()
