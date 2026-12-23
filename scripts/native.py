"""Run an isolated, foreground lab using native processes."""

import argparse
import fcntl
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
HTTP = build_opener(ProxyHandler({}))
PORTS = {
    "API": ("HEALING_API_PORT", 18080),
    "Orders": ("LAB_ORDERS_PORT", 18081),
    "Inventory": ("LAB_INVENTORY_PORT", 18082),
    "controller": ("LAB_CONTROLLER_PORT", 18083),
    "worker": ("SH_WORKER_METRICS_PORT", 18084),
    "Streamlit": ("HEALING_STREAMLIT_PORT", 8501),
    "Prometheus": ("HEALING_PROMETHEUS_PORT", 19090),
    "Alertmanager": ("HEALING_ALERTMANAGER_PORT", 19093),
    "PostgreSQL exporter": ("SH_BUILD_DB_EXPORTER_PORT", 19187),
}


def loopback(port):
    return f"http://127.0.0.1:{port}"


def write_private(path, contents):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(contents)


def monitor_configs(location, ports, export_db, worker_host, token):
    location.mkdir(parents=True, exist_ok=True, mode=0o700)
    prometheus = (ROOT / "ops/prometheus.yml").read_text()
    alertmanager = (ROOT / "ops/alertmanager.yml").read_text()
    if not export_db:
        prometheus = prometheus.split("\n  - job_name: healing-build-db")[0]
        prometheus = prometheus.replace("  - postgres-alerts.yml\n", "")
    targets = {
        str(default): f'"{worker_host if name == "worker" else "127.0.0.1"}:{ports[name]}"'
        for name, (_, default) in PORTS.items()
        if name in ports
    }
    prometheus = re.sub(r'"127\.0\.0\.1:(\d+)"', lambda match: targets[match[1]], prometheus)
    alertmanager = alertmanager.replace("127.0.0.1:18080", f"127.0.0.1:{ports['API']}")
    write_private(location / "alertmanager.token", token)
    write_private(location / "alertmanager.yml", alertmanager)
    write_private(location / "prometheus.yml", prometheus)
    shutil.copyfile(ROOT / "ops/alerts.yml", location / "alerts.yml")
    if export_db:
        shutil.copyfile(ROOT / "ops/postgres-alerts.yml", location / "postgres-alerts.yml")


def select_ports(env, monitoring, no_ui, export_db, public_host, worker_host):
    ports = {}
    listeners = {}
    for name, (key, default) in PORTS.items():
        if (
            (name == "Streamlit" and no_ui)
            or (name in {"Prometheus", "Alertmanager"} and not monitoring)
            or (name == "PostgreSQL exporter" and not export_db)
        ):
            continue
        try:
            port = int(env.get(key, default))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise SystemExit(f"{name}: {key} must be a port from 1 to 65535") from None
        if port in listeners:
            raise SystemExit(f"{name} port {port} also belongs to {listeners[port]}")
        host = (
            worker_host
            if name == "worker"
            else public_host
            if name in {"API", "Streamlit", "Prometheus", "Alertmanager"}
            else "127.0.0.1"
        )
        try:
            with socket.socket() as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, port))
        except OSError as exc:
            raise SystemExit(f"{name} cannot bind {host}:{port} ({exc.strerror})") from None
        ports[name] = port
        listeners[port] = name
        env[key] = str(port)
    return ports


def app_args(module, port, host="127.0.0.1"):
    return [
        PYTHON,
        "-m",
        "uvicorn",
        module,
        "--host",
        host,
        "--port",
        str(port),
        "--no-access-log",
    ]


def shutdown(processes):
    for _, _, process in reversed(processes):
        if process.poll() is None:
            process.terminate()
    deadline = monotonic() + 8
    for _, _, process in reversed(processes):
        try:
            process.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            pass
        # The supervisor owns the workload children in its process group.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitoring", action="store_true")
    parser.add_argument("--no-ui", action="store_true")
    parser.add_argument("--check-monitoring", action="store_true")
    args = parser.parse_args()
    env = {
        **{key: value for key, value in dotenv_values(ROOT / ".env").items() if value is not None},
        **os.environ,
    }
    if env.get("SH_ENVIRONMENT", "lab") != "lab":
        raise SystemExit("native lab requires SH_ENVIRONMENT=lab")
    env.setdefault("SH_MODE", "replay")
    enabled = env.get("SH_BUILD_DB_MONITOR_ENABLED", "").lower() in {"true", "1", "yes", "on"}
    export_db = enabled and args.monitoring
    env["SH_BUILD_DB_MONITOR_ENABLED"] = str(export_db).lower()
    public_host = env.get("HEALING_LAB_LISTEN_HOST", "127.0.0.1")
    worker_host = env.get("SH_WORKER_METRICS_HOST", "127.0.0.1")
    if args.check_monitoring:
        from tempfile import TemporaryDirectory

        ports = {name: int(env.get(key, default)) for name, (key, default) in PORTS.items()}
        with TemporaryDirectory() as temp:
            location = Path(temp)
            for export_db in (False, True):
                monitor_configs(location, ports, export_db, worker_host, "validation-placeholder")
                subprocess.run(
                    ["promtool", "check", "config", str(location / "prometheus.yml")], check=True
                )
                subprocess.run(
                    ["amtool", "check-config", str(location / "alertmanager.yml")], check=True
                )
        return

    ports = select_ports(env, args.monitoring, args.no_ui, export_db, public_host, worker_host)
    env["SH_PROMETHEUS_URL"] = loopback(ports["Prometheus"]) if args.monitoring else ""
    env["SH_LAB_ORIGIN"] = loopback(ports["controller"])
    env["SH_LAB_ORDERS_URL"] = env["LAB_ORDERS_URL"] = loopback(ports["Orders"])
    env["LAB_INVENTORY_URL"] = loopback(ports["Inventory"])
    env["SH_LAB_WRITER_TOKEN"] = env.get("SH_LAB_WRITER_TOKEN") or secrets.token_urlsafe(32)
    env["LAB_ENABLE_WRITES"] = "1"
    env.setdefault("LAB_ADMIN_TOKEN", "local-admin-demo")
    env["LAB_READER_TOKEN"] = env.get("SH_LAB_READER_TOKEN", "local-reader-demo")
    env["LAB_WRITER_TOKEN"] = env["SH_LAB_WRITER_TOKEN"]
    env["LAB_PROBE_TOKEN"] = env.get("SH_LAB_PROBE_TOKEN", "local-probe-demo")
    prometheus = shutil.which("prometheus")
    alertmanager = shutil.which("prometheus-alertmanager") or shutil.which("alertmanager")
    if args.monitoring and (not prometheus or not alertmanager):
        raise SystemExit(
            "Native monitoring requires prometheus and prometheus-alertmanager on PATH"
        )

    lock_dir = ROOT / "artifacts"
    lock_dir.mkdir(exist_ok=True)
    with (lock_dir / f"native-{ports['API']}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"API port {ports['API']} is already reserved by another lab launch"
            ) from None
        run(args, env, ports, public_host, worker_host, export_db, prometheus, alertmanager)


def run(args, env, ports, public_host, worker_host, export_db, prometheus, alertmanager):
    processes = []
    stop = False

    def stop_lab(*_):
        nonlocal stop
        stop = True

    def launch(name, command, child_env):
        if stop:
            raise InterruptedError
        process = subprocess.Popen(command, cwd=ROOT, env=child_env, start_new_session=True)
        if name != "bootstrap":
            processes.append((name, ports.get(name), process))
        return process

    exporter_exit_reported = False

    def check_children(starting=True):
        nonlocal exporter_exit_reported
        for name, port, process in processes:
            if process.poll() is not None:
                where = f" on port {port}" if port else ""
                message = f"{name}{where} exited with code {process.returncode}"
                if name == "PostgreSQL exporter" and not starting:
                    if not exporter_exit_reported:
                        print(message, file=sys.stderr, flush=True)
                        exporter_exit_reported = True
                    continue
                raise SystemExit(message)

    def ready(paths):
        pending = dict(paths)
        deadline = monotonic() + 35
        while pending and monotonic() < deadline and not stop:
            check_children()
            for name, path in list(pending.items()):
                try:
                    host = (
                        worker_host
                        if name == "worker" and worker_host != "0.0.0.0"
                        else "127.0.0.1"
                    )
                    with HTTP.open(f"http://{host}:{ports[name]}{path}", timeout=0.5):
                        del pending[name]
                except (URLError, TimeoutError, ConnectionError):
                    pass
            if pending:
                sleep(0.15)
        if stop:
            raise InterruptedError
        check_children()
        if pending:
            names = ", ".join(f"{name} on port {ports[name]}" for name in pending)
            raise SystemExit(f"Startup timed out waiting for {names}")

    signal.signal(signal.SIGINT, stop_lab)
    signal.signal(signal.SIGTERM, stop_lab)
    try:
        bootstrap = launch("bootstrap", [PYTHON, "-m", "healing.bootstrap"], env)
        processes.append(("bootstrap", None, bootstrap))
        deadline = monotonic() + 35
        while bootstrap.poll() is None and monotonic() < deadline and not stop:
            sleep(0.15)
        if stop:
            raise InterruptedError
        if bootstrap.poll() != 0:
            raise SystemExit("Platform database bootstrap failed or timed out")
        processes.pop()

        controller_env = {
            key: value
            for key, value in env.items()
            if key.startswith("LAB_") or key in {"PATH", "LANG"}
        }
        platform_env = {key: value for key, value in env.items() if not key.startswith("LAB_")}
        launch("supervisor", [PYTHON, "-m", "healing.supervisor"], controller_env)
        launch(
            "controller", app_args("healing.lab:controller", ports["controller"]), controller_env
        )
        launch(
            "API",
            app_args("healing.api:app", ports["API"], public_host),
            {**platform_env, "SH_LAB_WRITER_TOKEN": "", "SH_BUILD_DB_RECOVERY_URL": ""},
        )
        launch("worker", [PYTHON, "-m", "healing.worker"], platform_env)
        paths = {
            "controller": "/health",
            "API": "/health/ready",
            "worker": "/metrics",
            "Orders": "/health/live",
            "Inventory": "/health/live",
        }
        if not args.no_ui:
            launch(
                "Streamlit",
                [
                    PYTHON,
                    "-m",
                    "streamlit",
                    "run",
                    "healing/dashboard.py",
                    "--server.headless",
                    "true",
                    "--server.address",
                    public_host,
                    "--server.port",
                    str(ports["Streamlit"]),
                ],
                {
                    "PATH": env["PATH"],
                    "LANG": env.get("LANG", "C.UTF-8"),
                    "HEALING_API_URL": loopback(ports["API"]),
                },
            )
            paths["Streamlit"] = "/_stcore/health"
        ready(paths)
        if args.monitoring:
            location = Path(
                env.get("HEALING_MONITOR_STATE_DIR", str(ROOT / "artifacts/native-monitoring"))
            ).resolve()
            monitor_configs(
                location,
                ports,
                export_db,
                worker_host,
                env.get("SH_LAB_MONITOR_TOKEN", "local-monitor-demo"),
            )
            if export_db:
                launch(
                    "PostgreSQL exporter",
                    [PYTHON, "-m", "healing.postgres_monitor"],
                    {
                        **{key: env[key] for key in ("PATH", "LANG") if key in env},
                        **{
                            key: value
                            for key, value in env.items()
                            if key
                            in {
                                "SH_BUILD_DB_HOST",
                                "SH_BUILD_DB_PORT",
                                "SH_BUILD_DB_EXPORTER_PORT",
                                "SH_BUILD_DB_READINESS_USER",
                                "SH_BUILD_DB_READINESS_DATABASE",
                            }
                        },
                    },
                )
            launch(
                "Alertmanager",
                [
                    alertmanager,
                    f"--config.file={location}/alertmanager.yml",
                    f"--storage.path={location}/alertmanager",
                    f"--web.listen-address={public_host}:{ports['Alertmanager']}",
                    "--cluster.listen-address=",
                ],
                env,
            )
            launch(
                "Prometheus",
                [
                    prometheus,
                    f"--config.file={location}/prometheus.yml",
                    f"--storage.tsdb.path={location}/prometheus",
                    f"--web.listen-address={public_host}:{ports['Prometheus']}",
                ],
                env,
            )
            paths = {"Alertmanager": "/-/ready", "Prometheus": "/-/ready"}
            if export_db:
                paths["PostgreSQL exporter"] = "/-/ready"
            ready(paths)
        print(
            f"Native lab started in {env['SH_MODE'].upper()} mode. API {loopback(ports['API'])}",
            flush=True,
        )
        while not stop:
            check_children(starting=False)
            sleep(0.25)
    except InterruptedError:
        pass
    finally:
        shutdown(processes)


if __name__ == "__main__":
    main()
