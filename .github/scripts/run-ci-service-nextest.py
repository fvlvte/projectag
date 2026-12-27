#!/usr/bin/env python3
"""Run a database-free service fixture check with per-test timeouts in CI."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[2]
SERIAL = "--test-threads=1"
# nextest starts one process per test, so the catalog, world registry, staff
# roster and environment that make the in-process runner serial are not shared.
# Only suites whose tests share no fixed port or folder belong here.
WORKERS = {"backend.projectag-service": 2}


def run_suite(check):
    argv = check["command"]
    if (
        argv[:2] != ["cargo", "test"]
        or check["workspace"] != "backend"
        or check["deny_warnings"] != "always"
        or check.get("needs")
        or check.get("features")
    ):
        raise SystemExit(f'{check["id"]}: expected a standalone backend Cargo test check')

    split = argv.index("--") if "--" in argv else len(argv)
    cargo_args = [arg for arg in argv[2:split] if arg != "{filter}"]
    harness_args = argv[split + 1:]
    threads = [f'--test-threads={WORKERS.get(check["id"], 1)}'] if SERIAL in harness_args else []
    filters = check.get("filters", [])
    selection = [*filters, *(arg for arg in harness_args if arg != SERIAL)]
    test_args = ["--", *selection] if selection else []
    options = ["--config-file", str(ROOT / ".github/qa-service-nextest.toml"), *cargo_args]
    execution = {
        "cwd": ROOT / "backend",
        "env": dict(os.environ, CARGO_BUILD_WARNINGS="deny", AETHERFORGE_STRUCT_LAYOUT="original"),
    }

    if filters:
        listing = subprocess.run(
            ["cargo", "nextest", "list", *options, "--message-format", "json", *test_args],
            check=True, stdout=subprocess.PIPE, **execution,
        )
        selected = {
            name
            for suite in json.loads(listing.stdout)["rust-suites"].values()
            for name, case in suite["testcases"].items()
            if case["filter-match"]["status"] == "matches" and not case["ignored"]
        }
        # AGX previously required a non-empty run for every individual filter.
        missing = [pattern for pattern in filters if not any(pattern in name for name in selected)]
        if missing:
            raise SystemExit(f'{check["id"]}: filters selected no runnable tests: {", ".join(missing)}')

    command = [
        "cargo", "nextest", "run", *options, "--profile", "ci-services", "--no-tests=fail",
        *threads, *test_args,
    ]
    return subprocess.run(command, check=False, **execution).returncode


def main(check_id):
    with (ROOT / "checks.toml").open("rb") as manifest:
        checks = tomllib.load(manifest)["check"]
    for check in checks:
        if check["id"] == check_id:
            return run_suite(check)
    raise SystemExit(f"unknown service fixture check {check_id!r}")


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1]))
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode)
