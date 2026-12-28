"""Thin worker client. Only the controller may submit or cancel jobs."""
import argparse
import json
import os
import sys
import time
from uuid import uuid4

from core.hitl_tool_client import HitlToolClientError, post_to_runtime, runtime_error


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hitl-slurm")
    commands = parser.add_subparsers(dest="operation", required=True)
    listing = commands.add_parser("list", help="Show all active experiments in this run")
    listing.add_argument("--all", action="store_true",
                         help="Also show every inactive experiment in this run")
    submit = commands.add_parser("submit")
    submit.add_argument("script")
    submit.add_argument("--key", default=uuid4().hex, help="Reuse this key after a lost response")
    for name in ("status", "wait", "cancel"):
        commands.add_parser(name).add_argument("id")
    payload = vars(parser.parse_args(argv))
    payload["owner"] = os.environ.get("NEURICO_SLURM_OWNER")
    wait = payload["operation"] == "wait"
    if wait:
        payload["operation"] = "status"
        started = time.monotonic()
        last_report = started
        previous = None
    try:
        while True:
            result = post_to_runtime("/slurm", payload)
            if payload["operation"] == "submit" and result["state"] == "SUBMISSION_FAILED":
                result["ok"] = False
                print(json.dumps(result))
                print("Check outputs and correct any errors. If still needed, submit again without --key.",
                      file=sys.stderr)
                return 1
            if not wait or result["done"]:
                print(json.dumps(result))
                return int(wait and result["state"] != "COMPLETED")
            now = time.monotonic()
            current = result["state"], result.get("reason")
            if current != previous or now - last_report >= 300:
                details = [f"Job {result['id']} {result['state']}"]
                if current[1]:
                    details.append(current[1])
                if result.get("elapsed_seconds") is not None:
                    details.append(f"elapsed {result['elapsed_seconds']}s")
                details.append(f"waiting {int(now - started)}s")
                print(" — ".join(details), file=sys.stderr, flush=True)
                previous, last_report = current, now
            time.sleep(15)
    except HitlToolClientError as exc:
        if "key" in payload and not str(exc).startswith(("HITL_WORKER_REQUEST_ACTIVE", "HITL_RUN_STOPPED")):
            print(str(exc), file=sys.stderr)
            print(f"If retrying this submission, use only --key {payload['key']}", file=sys.stderr)
            return 2
        return runtime_error("hitl-slurm", str(exc))


if __name__ == "__main__":
    sys.exit(main())
