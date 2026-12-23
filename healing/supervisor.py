"""Supervise only the two fixed native lab child processes."""

import os
import signal
import subprocess
import sys
from time import monotonic, sleep

from sqlalchemy.exc import SQLAlchemyError

from healing.lab import bootstrap, state


def spawn(asset, generation, port):
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LAB_DATABASE_URL", "LAB_PROBE_TOKEN", "PYTHONDONTWRITEBYTECODE"}
    }
    env.update(
        {
            key: os.environ[key]
            for key in ("LAB_ORDERS_URL", "LAB_INVENTORY_URL")
            if key in os.environ
        }
    )
    env["LAB_RUNTIME_GENERATION"] = str(generation)
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            f"healing.lab:{asset}",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
        ],
        env=env,
    )


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    bootstrap()
    running = True
    children = {}

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while running:
            for asset, default in (("inventory", 18082), ("orders", 18081)):
                port = int(os.getenv(f"LAB_{asset.upper()}_PORT", str(default)))
                try:
                    generation = state(asset)["generation"]
                except SQLAlchemyError:
                    break
                entry = children.get(asset)
                if entry and entry[1].poll() is not None and monotonic() - entry[2] < 3:
                    raise SystemExit(f"{asset.title()} on port {port} exited during startup")
                if entry and entry[0] == generation and entry[1].poll() is None:
                    continue
                if entry:
                    terminate(entry[1])
                if running:
                    children[asset] = generation, spawn(asset, generation, port), monotonic()
            sleep(0.3)
    finally:
        for _, process, _ in children.values():
            terminate(process)


if __name__ == "__main__":
    main()
