"""Supervise only the two fixed native lab child processes."""

import os
import signal
import subprocess
import sys
from time import sleep

from healing.lab import bootstrap, state


def spawn(asset, generation, port):
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LAB_DATABASE_URL", "LAB_PROBE_TOKEN", "PYTHONDONTWRITEBYTECODE"}
    }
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
            for asset, port in [("inventory", 18082), ("orders", 18081)]:
                generation = state(asset)["generation"]
                entry = children.get(asset)
                if entry and entry[0] == generation and entry[1].poll() is None:
                    continue
                if entry:
                    terminate(entry[1])
                children[asset] = generation, spawn(asset, generation, port)
            sleep(0.3)
    finally:
        for _, process in children.values():
            terminate(process)


if __name__ == "__main__":
    main()
