"""Read-only triage for alerts from the local laptop monitor."""

import csv
import os
import shutil
import subprocess

from healing.laptop_monitor import METRICS, STATUS, load_json

CHECKS = {
    "cpu_usage": "Review the highest CPU consumers with top and confirm the load persists.",
    "gpu_usage": "Review active GPU workloads with nvidia-smi.",
    "cpu_temperature": "Compare the CPU sensor with sensors and review active CPU workloads.",
    "gpu_temperature": "Compare temperature and active workloads using nvidia-smi.",
    "ram_usage": "Review the largest resident memory consumers and check swap and memory pressure.",
    "vram_usage": "Review the GPU processes and their memory use with nvidia-smi.",
    "disk_free": "Check the affected mount with df -h / and inspect what is growing.",
    "fan_speed": "Cross-check the reported fan RPM and temperature with sensors.",
}


def memory_consumers():
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,rss=,comm=", "--sort=-rss"],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    processes = []
    for line in result.stdout.splitlines()[:5]:
        fields = line.split(maxsplit=2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            pid, rss, name = fields
            processes.append(
                {"pid": int(pid), "rss_mib": round(int(rss) / 1024, 1), "process": name[:80]}
            )
    return processes


def cpu_consumers():
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,pcpu=,comm=", "--sort=-pcpu"],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    processes = []
    for line in result.stdout.splitlines()[:5]:
        fields = line.split(maxsplit=2)
        if len(fields) != 3 or not fields[0].isdigit():
            continue
        try:
            cpu = float(fields[1])
        except ValueError:
            continue
        processes.append(
            {"pid": int(fields[0]), "lifetime_cpu_pct": cpu, "process": fields[2][:80]}
        )
    return processes


def gpu_compute_processes():
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,process_name,used_gpu_memory",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return {"status": "unavailable", "processes": []}
    processes = []
    for row in csv.reader(result.stdout.splitlines()):
        if len(row) == 3 and row[0].strip().isdigit():
            pid, name, memory = (value.strip() for value in row)
            processes.append(
                {
                    "pid": int(pid),
                    "process": os.path.basename(name)[:80],
                    "vram_mib": int(memory) if memory.isdigit() else None,
                }
            )
    return {"status": "available", "processes": processes[:8]}


def ram_diagnostics():
    result = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as source:
            for line in source:
                key, _, value = line.partition(":")
                if key in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                    result[key + "_kib"] = int(value.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    try:
        with open("/proc/pressure/memory", encoding="utf-8") as source:
            result["memory_pressure"] = source.read(512).strip()
    except OSError:
        pass
    return result


def hardware_diagnostics(metric):
    from healing import laptop_metrics as sensors

    details = {}
    if metric in {"cpu_temperature", "fan_speed"}:
        details["cpu_temperatures"] = [
            {"sensor": label, "temperature_c": value, "source": path}
            for label, value, path in sensors.cpu_temperatures()
        ]
    if metric in {"cpu_usage", "cpu_temperature"}:
        details["highest_cpu_processes"] = cpu_consumers()
    if metric in {"gpu_usage", "gpu_temperature", "vram_usage", "fan_speed"}:
        details["gpu_readings"] = sensors.gpu_metrics()
    if metric in {"gpu_usage", "vram_usage", "gpu_temperature"}:
        details["gpu_compute_processes"] = gpu_compute_processes()
    if metric in {"cpu_temperature", "gpu_temperature", "fan_speed"}:
        details["fan_readings"] = sensors.fan_speeds()
    if metric == "ram_usage":
        details["memory"] = ram_diagnostics()
        details["largest_rss_processes"] = memory_consumers()
    return details


def root_disk_usage(root="/", timeout=5):
    """Estimate top-level allocated space on a single filesystem."""
    usage = shutil.disk_usage(root)
    try:
        result = subprocess.run(
            ["du", "--one-file-system", "--max-depth=1", "--block-size=1", "--null", "--", root],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        raw = result.stdout
        status = "complete" if result.returncode == 0 else "partial"
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout or b""
        status = "timed_out"
    except OSError:
        raw = b""
        status = "unavailable"

    directories = []
    normalized_root = os.path.normpath(root)
    for entry in raw.split(b"\0"):
        size, sep, path = entry.partition(b"\t")
        if not sep or not size.isdigit():
            continue
        directory = os.fsdecode(path)
        if os.path.normpath(directory) != normalized_root:
            directories.append({"path": directory, "allocated_bytes": int(size)})
    directories.sort(key=lambda row: (-row["allocated_bytes"], row["path"]))
    return {
        "filesystem": root,
        "free_bytes": usage.free,
        "used_bytes": usage.used,
        "total_bytes": usage.total,
        "scan_status": status,
        "largest_directories": directories[:8],
    }


def collect(alert, summary, cleared=False):
    metric = (alert or {}).get("alertname", "").removeprefix("laptop_")
    data = {"alert": summary, "alert_cleared": cleared}
    check = CHECKS.get(metric, "Review current readings in Laptop health.")
    if metric in METRICS:
        snapshot = load_json(STATUS, {})
        data.update(
            metric=metric,
            sampled_at=snapshot.get("sampled_at"),
            observed_metric=snapshot.get("metrics", {}).get(metric),
        )
    if metric in METRICS and metric != "disk_free" and not cleared:
        data["hardware_diagnostics"] = hardware_diagnostics(metric)
    if metric == "disk_free" and not cleared:
        try:
            data["disk_scan"] = root_disk_usage()
        except OSError:
            data["disk_scan"] = {"scan_status": "unavailable"}
        check = "Review the largest readable directories and identify what is safe to clean up."
    data["next_check"] = check
    return data
