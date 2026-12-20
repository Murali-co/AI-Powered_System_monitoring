import argparse
import json
import os

import httpx
from dotenv import dotenv_values

SCENARIOS = [
    "orders-local",
    "bad-revision",
    "inventory",
    "database",
    "unrelated",
    "checkout-only",
    "clear-orders-symptom",
    "reset",
]


def main():
    parser = argparse.ArgumentParser(description="Apply a fixed disposable lab fault.")
    parser.add_argument("scenario", choices=SCENARIOS)
    args = parser.parse_args()
    env = {**dotenv_values(".env"), **os.environ}
    response = httpx.post(
        "http://127.0.0.1:18083/faults",
        json={"scenario": args.scenario},
        headers={"Authorization": "Bearer " + env.get("LAB_ADMIN_TOKEN", "local-admin-demo")},
        timeout=4,
        trust_env=False,
    )
    response.raise_for_status()
    print(json.dumps(response.json()))


if __name__ == "__main__":
    main()
