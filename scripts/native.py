"""Run an isolated, foreground lab using native loopback processes."""

import argparse
import os
import secrets
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from time import sleep

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def launch(args, env, processes):
    process = subprocess.Popen(args, cwd=ROOT, env=env)
    processes.append(process)
    return process


def app_args(module, port):
    return [
        PYTHON,
        "-m",
        "uvicorn",
        module,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-access-log",
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitoring", action="store_true")
    parser.add_argument("--no-ui", action="store_true")
    args = parser.parse_args()
    env = {
        **{key: value for key, value in dotenv_values(ROOT / ".env").items() if value is not None},
        **os.environ,
    }
    if env.get("SH_ENVIRONMENT", "lab") != "lab":
        raise SystemExit("native lab requires SH_ENVIRONMENT=lab")
    env.setdefault("SH_MODE", "replay")
    monitor_url = env.get("SH_PROMETHEUS_URL", "http://127.0.0.1:19090")
    env["SH_PROMETHEUS_URL"] = monitor_url if args.monitoring else ""
    env["SH_LAB_WRITER_TOKEN"] = env.get("SH_LAB_WRITER_TOKEN") or secrets.token_urlsafe(32)
    env["LAB_ENABLE_WRITES"] = "1"
    env.setdefault("SH_WORKER_METRICS_PORT", "18084")
    env["LAB_ADMIN_TOKEN"] = env.get("LAB_ADMIN_TOKEN", "local-admin-demo")
    env["LAB_READER_TOKEN"] = env.get("SH_LAB_READER_TOKEN", "local-reader-demo")
    env["LAB_WRITER_TOKEN"] = env["SH_LAB_WRITER_TOKEN"]
    env["LAB_PROBE_TOKEN"] = env.get("SH_LAB_PROBE_TOKEN", "local-probe-demo")
    if args.monitoring:
        for name in ("prometheus", "prometheus-alertmanager"):
            if not shutil.which(name):
                raise SystemExit(f"Native monitoring requires {name} on PATH")
    subprocess.run([PYTHON, "-m", "healing.bootstrap"], env=env, cwd=ROOT, check=True)
    processes = []
    stop = False

    def stop_lab(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, stop_lab)
    signal.signal(signal.SIGTERM, stop_lab)
    try:
        controller_env = {
            key: value
            for key, value in env.items()
            if key.startswith("LAB_") or key in {"PATH", "LANG"}
        }
        platform_env = {key: value for key, value in env.items() if not key.startswith("LAB_")}
        api_env = {**platform_env, "SH_LAB_WRITER_TOKEN": ""}
        launch([PYTHON, "-m", "healing.supervisor"], controller_env, processes)
        launch(app_args("healing.lab:controller", 18083), controller_env, processes)
        launch(app_args("healing.api:app", 18080), api_env, processes)
        launch([PYTHON, "-m", "healing.worker"], platform_env, processes)
        if not args.no_ui:
            launch(
                [
                    PYTHON,
                    "-m",
                    "streamlit",
                    "run",
                    "healing/dashboard.py",
                    "--server.headless",
                    "true",
                ],
                {
                    "PATH": env["PATH"],
                    "LANG": env.get("LANG", "C.UTF-8"),
                    "HEALING_API_URL": env.get("HEALING_API_URL", "http://127.0.0.1:18080"),
                },
                processes,
            )
        if args.monitoring:
            location = Path(
                env.get("HEALING_MONITOR_STATE_DIR", str(ROOT / "artifacts" / "native-monitoring"))
            ).resolve()
            location.mkdir(parents=True, exist_ok=True, mode=0o700)
            for name in ("alerts", "alertmanager", "prometheus"):
                shutil.copyfile(ROOT / "ops" / f"{name}.yml", location / f"{name}.yml")
            token_path = location / "alertmanager.token"
            with os.fdopen(
                os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
            ) as token:
                token.write(env.get("SH_LAB_MONITOR_TOKEN", "local-monitor-demo"))
            launch(
                [
                    "prometheus-alertmanager",
                    f"--config.file={location}/alertmanager.yml",
                    f"--storage.path={location}/alertmanager",
                    "--web.listen-address=127.0.0.1:19093",
                    "--cluster.listen-address=",
                ],
                env,
                processes,
            )
            launch(
                [
                    "prometheus",
                    f"--config.file={location}/prometheus.yml",
                    f"--storage.tsdb.path={location}/prometheus",
                    "--web.listen-address=127.0.0.1:19090",
                ],
                env,
                processes,
            )
        print(
            f"Native lab started in {env['SH_MODE'].upper()} mode. API http://127.0.0.1:18080",
            flush=True,
        )
        while not stop:
            if any(process.poll() is not None for process in processes):
                raise SystemExit("A lab process exited; check the service output above.")
            sleep(0.3)
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.terminate()
        for process in reversed(processes):
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
