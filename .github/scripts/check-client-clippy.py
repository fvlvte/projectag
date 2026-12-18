#!/usr/bin/env python3
"""Check projectag-client Clippy counts without logging compiler source excerpts."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
BASELINE = ".github/client-clippy-baseline.json"
CLIENT = ROOT / "crates/projectag-client/Cargo.toml"
TEST_TARGETS = ["--lib", "--tests"]
PROFILES = {
    "default": [*TEST_TARGETS, "--bin", "projectag"],
    "editor": [*TEST_TARGETS, "--features", "projectag-editor,engine-test-support"],
    "playtest": [*TEST_TARGETS, "--bin", "playtest-helper", "--features", "gm-playtest-helper"],
    "shipped": [*TEST_TARGETS, "--features", "engine-test-support,raytracing"],
    "webgl2": [
        "--lib", "--bin", "projectag", "--target", "wasm32-unknown-unknown", "--features", "web-webgl2",
    ],
}
CLIPPY_CODE = re.compile(r"clippy::[a-z0-9_]+")


def load_baseline(data):
    baseline = json.loads(data)
    if not isinstance(baseline, dict) or baseline.keys() != PROFILES.keys():
        raise ValueError(f"{BASELINE} must cover every registered profile")
    for profile, counts in baseline.items():
        if not isinstance(counts, dict):
            raise ValueError(f"invalid profile {profile} in {BASELINE}")
        for lint, count in counts.items():
            if not CLIPPY_CODE.fullmatch(lint) or type(count) is not int or count < 0:
                raise ValueError(f"invalid lint count for {profile} in {BASELINE}")
    return baseline


def check_history(baseline, base):
    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"],
        cwd=ROOT, text=True, stderr=subprocess.DEVNULL,
    ).strip()
    previous = subprocess.check_output(
        ["git", "ls-tree", "--name-only", revision, "--", BASELINE], cwd=ROOT, text=True,
    )
    if not previous:
        print(f"Client Clippy is initializing {BASELINE}.")
        return 0
    old = json.loads(subprocess.check_output(["git", "show", f"{revision}:{BASELINE}"], cwd=ROOT))
    errors = []
    for profile, counts in baseline.items():
        for lint, count in counts.items():
            before = old.get(profile, {}).get(lint, 0)
            if count > before:
                errors.append(f"{profile} {lint}: baseline raised from {before} to {count}")
    for error in errors:
        print(f"{error} in {BASELINE}")
    if not errors:
        print(f"Client Clippy budgets in {BASELINE} did not rise.")
    return int(bool(errors))


def collect(output, required_targets):
    counts = Counter()
    warnings = Counter()
    targets = set()
    finished = False
    for line in output.splitlines():
        record = json.loads(line)
        reason = record["reason"]
        if reason == "build-finished":
            finished = record["success"]
            continue
        if reason not in ("compiler-message", "compiler-artifact"):
            continue
        is_client = Path(record["manifest_path"]) == CLIENT
        if is_client and reason == "compiler-artifact":
            targets.add((record["target"]["name"], record["profile"]["test"]))
        if reason != "compiler-message" or not record["package_id"].startswith("path+"):
            continue
        diagnostic = record["message"]
        if diagnostic["level"] != "warning":
            continue
        code = (diagnostic["code"] or {}).get("code", "uncoded warning")
        if is_client and CLIPPY_CODE.fullmatch(code):
            counts[code] += 1
        else:
            warnings[(record["target"]["name"], code)] += 1
    if not finished or not required_targets <= targets:
        raise ValueError("Cargo JSON lacks a completed build of the requested client targets")
    return counts, warnings, sum(is_test for _, is_test in targets)


def check_profile(profile, budget):
    arguments = PROFILES[profile]
    with_tests = "--tests" in arguments
    required_targets = {("projectag_client", False)}
    if with_tests:
        required_targets.add(("projectag_client", True))
    if "--bin" in arguments:
        required_targets.add((arguments[arguments.index("--bin") + 1], False))
    command = [
        "cargo", "clippy", "--locked", "--no-deps", "-p", "projectag-client",
        "--color", "never", "--message-format=json", *arguments,
    ]
    print(" ".join(command), flush=True)
    build = subprocess.run(command, cwd=ROOT, capture_output=True, encoding="utf-8")
    if build.returncode:
        raise ValueError(f"cargo clippy exited {build.returncode}; run the command locally for diagnostics")
    counts, warnings, tests = collect(build.stdout, required_targets)
    cargo_warnings = sum(line.startswith("warning:") for line in build.stderr.splitlines())
    if cargo_warnings:
        warnings[("cargo", "warning")] += cargo_warnings
    for (target, code), count in sorted(warnings.items()):
        print(f"{profile} {target} {code}: {count} unbudgeted build warning(s)")
    mismatches = []
    for lint in sorted(counts.keys() | budget.keys()):
        expected, actual = budget.get(lint, 0), counts[lint]
        if actual > expected:
            mismatches.append(f"{profile} {lint}: {actual} > {expected} in {BASELINE}")
        elif actual < expected:
            mismatches.append(f"{profile} {lint}: {actual} < {expected}; lower {BASELINE} to {actual}")
    for mismatch in mismatches:
        print(mismatch)
    compiled = f"{tests} test target(s)" if with_tests else f"{len(required_targets)} production target(s)"
    print(f"Client Clippy {profile}: {counts.total()} diagnostic(s), {compiled}.")
    return int(bool(warnings or mismatches))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=(*PROFILES, "all"))
    parser.add_argument("--base", help="reject budget increases relative to this commit")
    args = parser.parse_args()
    if not (args.profile or args.base):
        parser.error("specify --profile, --base, or both")
    try:
        baseline = load_baseline((ROOT / BASELINE).read_bytes())
        if args.base and check_history(baseline, args.base):
            return 1
        if args.profile == "all":
            return max(check_profile(profile, baseline[profile]) for profile in PROFILES)
        if args.profile:
            return check_profile(args.profile, baseline[args.profile])
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Client Clippy check did not complete ({type(error).__name__}).", file=sys.stderr)
        if type(error) is ValueError:
            print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
