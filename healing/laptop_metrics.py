"""Read live temperatures from the Linux host running Streamlit."""

import csv
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import streamlit as st

from healing import laptop_monitor

CPU_DRIVERS = {"coretemp", "k10temp", "zenpower", "cpu_thermal", "x86_pkg_temp"}


def cpu_temperatures(root=Path("/sys/class/hwmon")):
    readings = []
    for device in sorted(root.glob("hwmon*")):
        try:
            name = (device / "name").read_text().strip()
        except OSError:
            continue
        if name not in CPU_DRIVERS:
            continue
        for source in sorted(device.glob("temp*_input")):
            try:
                temperature = int(source.read_text().strip()) / 1000
            except (OSError, ValueError):
                continue
            label_file = source.with_name(source.name.replace("_input", "_label"))
            try:
                label = label_file.read_text().strip()
            except OSError:
                label = source.stem
            readings.append((f"{name}: {label}", temperature, str(source)))
    return readings


GPU_FIELDS = (
    "name",
    "temperature.gpu",
    "utilization.gpu",
    "memory.used",
    "memory.total",
    "fan.speed",
    "power.draw",
)


def gpu_metrics():
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=" + ",".join(GPU_FIELDS), "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [
        dict(zip(GPU_FIELDS, (value.strip() for value in row), strict=True))
        for row in csv.reader(result.stdout.splitlines())
        if len(row) == len(GPU_FIELDS)
    ]


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fan_speeds(root=Path("/sys/class/hwmon")):
    readings = []
    for device in sorted(root.glob("hwmon*")):
        for source in sorted(device.glob("fan*_input")):
            try:
                driver = (device / "name").read_text().strip()
                rpm = int(source.read_text().strip())
            except (OSError, ValueError):
                continue
            label_path = source.with_name(source.name.replace("_input", "_label"))
            try:
                label = label_path.read_text().strip()
            except OSError:
                label = source.stem
            readings.append({"Sensor": f"{driver}: {label}", "RPM": rpm, "Source": str(source)})
    return readings


def cpu_times():
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()
        user, nice, system, idle, iowait, irq, softirq, steal = map(int, fields[1:9])
    except (OSError, ValueError, IndexError):
        return None
    return user + nice + system + idle + iowait + irq + softirq + steal, idle + iowait


def ram_usage():
    try:
        values = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable"}:
                values[key] = int(value.split()[0]) * 1024
        total = values["MemTotal"]
        return total - values["MemAvailable"], total
    except (OSError, KeyError, ValueError):
        return None


def gb(value):
    return "Unavailable" if value is None else f"{value / 1_000_000_000:.2f} GB"


def render():
    st.title("Laptop health")
    rules = laptop_monitor.load_rules()
    with st.expander("Alert settings"):
        with st.form("laptop_alert_settings"):
            for metric, (label, unit, direction, _, step) in laptop_monitor.METRICS.items():
                rule = rules[metric]
                enabled, limit, duration = st.columns(3)
                rule["enabled"] = enabled.checkbox(label, value=rule["enabled"], key=metric)
                rule["limit"] = limit.number_input(
                    f"Alert {direction} ({unit})",
                    min_value=0.0,
                    max_value=100.0 if unit == "%" else None,
                    value=float(rule["limit"]),
                    step=step,
                    key=metric + "_limit",
                )
                rule["duration"] = duration.number_input(
                    "Sustained seconds",
                    min_value=0,
                    max_value=3600,
                    value=rule["duration"],
                    key=metric + "_duration",
                )
            if st.form_submit_button("Save alert settings"):
                laptop_monitor.save_json(laptop_monitor.SETTINGS, rules)
                st.success("Saved. The laptop monitor reads updated settings on its next sample.")

    @st.fragment(run_every="2s")
    def live():
        cpu = cpu_temperatures()
        graphics = gpu_metrics()
        gpu = [
            (row["name"], temperature, "nvidia-smi")
            for row in graphics
            if (temperature := number(row["temperature.gpu"])) is not None
        ]
        st.subheader("Live temperatures")
        st.caption(
            f"Host sample at {datetime.now().astimezone():%H:%M:%S %Z} · Refreshes every 2 seconds"
        )
        for heading, readings in (("CPU sensors", cpu), ("NVIDIA GPU", gpu)):
            st.markdown(f"**{heading}**")
            if readings:
                st.table(
                    [
                        {"Sensor": label, "Temperature (°C)": value, "Source": source}
                        for label, value, source in readings
                    ]
                )
            else:
                st.info(f"No readable {heading} temperature on this host.")

        st.subheader("Fans and utilization")
        fans = fan_speeds()
        if fans:
            st.table(fans)
        else:
            st.caption("Linux does not expose fan RPM on this host.")

        current = cpu_times()
        previous = st.session_state.get("laptop_previous_cpu_times")
        st.session_state["laptop_previous_cpu_times"] = current
        cpu_usage = None
        if current and previous and current[0] > previous[0]:
            total_delta = current[0] - previous[0]
            idle_delta = current[1] - previous[1]
            cpu_usage = min(100.0, max(0.0, 100 * (1 - idle_delta / total_delta)))
        memory = ram_usage()
        try:
            disk = shutil.disk_usage("/")
        except OSError:
            disk = None
        cpu_col, ram_col, disk_col = st.columns(3)
        cpu_col.metric("CPU usage", f"{cpu_usage:.1f}%" if cpu_usage is not None else "—")
        ram_col.metric("RAM used", f"{gb(memory[0])} / {gb(memory[1])}" if memory else "—")
        if memory:
            ram_col.caption(f"{gb(memory[1] - memory[0])} available")
        disk_col.metric("Root disk used", f"{gb(disk.used)} / {gb(disk.total)}" if disk else "—")
        if disk:
            disk_col.caption(f"{gb(disk.free)} available")
        st.caption("Capacity uses decimal GB. The existing disk alert limit and reading use GiB.")

        if graphics:
            rows = []
            for row in graphics:
                used = number(row["memory.used"])
                total = number(row["memory.total"])
                available = max(0, total - used) if total is not None and used is not None else None
                rows.append(
                    {
                        "GPU": row["name"],
                        "GPU usage (%)": number(row["utilization.gpu"]),
                        "VRAM used": gb(used * 1024**2 if used is not None else None),
                        "VRAM total": gb(total * 1024**2 if total is not None else None),
                        "VRAM available": gb(
                            available * 1024**2 if available is not None else None
                        ),
                        "GPU fan (%)": number(row["fan.speed"]),
                        "GPU power (W)": number(row["power.draw"]),
                    }
                )
            st.table(rows)
            st.caption("Source: nvidia-smi. Blank values are unavailable from the driver.")

        st.subheader("Current issues")
        snapshot = laptop_monitor.load_json(laptop_monitor.STATUS, {})
        if not snapshot:
            st.info("Start the laptop monitor to evaluate alerts.")
            return
        sampled = datetime.fromisoformat(snapshot["sampled_at"])
        st.caption(f"Monitor sample: {sampled.astimezone():%H:%M:%S %Z}")
        if (datetime.now().astimezone() - sampled).total_seconds() > 15:
            st.warning("Monitor data is stale. Check the laptop monitor process.")
        st.table(
            [
                {
                    "Metric": laptop_monitor.METRICS[metric][0],
                    "Reading": item["value"],
                    "Unit": laptop_monitor.METRICS[metric][1],
                    "Limit": item["limit"],
                    "Alert when": laptop_monitor.METRICS[metric][2],
                    "Sustained seconds": item["duration"],
                    "Status": item["status"],
                }
                for metric, item in snapshot["metrics"].items()
            ]
        )

    live()
