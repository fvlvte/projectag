#!/usr/bin/env python3
"""Turn the periodic QA sweep's shard reports into one result that reaches someone.

    qa-periodic-report.py REPORTS_DIR SUMMARY_DIR

REPORTS_DIR holds one directory per shard, each with its qa-report.json. The
expected shards come from QA_PERIODIC_SHARDS ("id=result id=result", the job
results of the workflow). A shard whose job was skipped is recorded as not run,
which is what a shard on the owner's GPU runner does while that runner is off;
any other shard without a report failed. QA_PERIODIC_CHECKS ("id=result") names
the checks that run beside the shards, such as client.windows-playtest-launch:
one that did not succeed is failing under its id, and a skipped one did not run.
QA_PERIODIC_SUITES ("shard=check,check") names the shards that run checks
instead of scenarios. Such a shard has one `cargo agx check --report` file per
check, SHARD/CHECK.json, and is red unless every named check passed: the
matrix gives all macOS shards one result, so that result cannot tell them apart.

Writes SUMMARY_DIR/summary.json, which `cargo agx ci status` reads, and the job
summary. Exits 1 when a scenario failed, a report is incomplete, or a shard has
no report. A report with `"complete": false` is a failure even when every
finished scenario passed. A report that omits `complete` is a finished report.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

def shard_results(text: str) -> dict[str, str]:
    results = {}
    for part in text.split():
        name, _, result = part.partition("=")
        if not name or not result:
            raise ValueError(f"bad QA_PERIODIC_SHARDS entry {part!r}")
        results[name] = result
    return results


def read_report(path: Path) -> dict | None:
    try:
        report = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return report if isinstance(report.get("scenarios"), list) else None


def read_check(path: Path, check: str) -> dict | None:
    try:
        rows = json.loads(path.read_text())["checks"]
        return next((row for row in rows if row["id"] == check), None)
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return None


def build_summary(
    reports_dir: Path, results: dict[str, str], run_url: str, sha: str, checks: dict[str, str] | None = None,
    suites: dict[str, str] | None = None,
) -> dict:
    summary = {
        "schema_version": 1,
        "run_url": run_url,
        "sha": sha,
        "failed": [],
        "missing_shards": [],
        "skipped_shards": [],
        "shards": {},
        "checks": dict(sorted((checks or {}).items())),
    }
    for check, result in summary["checks"].items():
        if result not in ("success", "skipped"):
            summary["failed"].append(check)
    for shard, result in sorted(results.items()):
        ran = {check: read_check(reports_dir / shard / f"{check}.json", check)
               for check in (suites or {}).get(shard, "").split(",") if check}
        if any(ran.values()):
            failed = [check for check, row in ran.items() if not row or row.get("status") != "passed"]
            summary["checks"].update({check: "failure" if check in failed else "success" for check in ran})
            summary["failed"] += failed
            minutes = sum((row or {}).get("duration_ms") or 0 for row in ran.values()) / 60000
            summary["shards"][shard] = {
                "scenarios": 0, "failed": len(failed), "review_pending": 0, "minutes": round(minutes, 1),
            }
            continue
        report = read_report(reports_dir / shard / "qa-report.json")
        if report is None:
            if result == "skipped":
                summary["skipped_shards"].append(shard)
            else:
                summary["missing_shards"].append(shard)
            summary["shards"][shard] = {"scenarios": 0, "failed": 0, "review_pending": 0, "minutes": 0}
            continue
        failed = []
        pending = 0
        minutes = 0.0
        for row in report["scenarios"]:
            minutes += row.get("duration_ms", 0) / 60000
            outcome = row.get("result")
            review = row.get("visual_review") or {}
            if outcome == "pass":
                continue
            if outcome == "blocked" and review.get("automated_result") == "pass" and review.get("requests"):
                pending += 1
                continue
            failed.append(row.get("id", "?"))
        for row in report.get("not_run", []):
            failed.append(row.get("id", "?"))
        if report.get("complete") is False:
            failed.append(f"{shard}:incomplete")
        summary["failed"] += failed
        summary["shards"][shard] = {
            "scenarios": len(report["scenarios"]),
            "failed": len(failed),
            "review_pending": pending,
            "minutes": round(minutes, 1),
        }
    summary["failed"] = sorted(set(summary["failed"]))
    return summary


def is_red(summary: dict) -> bool:
    return bool(summary["failed"] or summary["missing_shards"])


def job_summary(summary: dict) -> str:
    lines = ["## QA periodic sweep", "", "| shard | scenarios | failed | visual review pending | minutes |", "|---|---|---|---|---|"]
    for shard, row in summary["shards"].items():
        lines.append(
            f"| {shard} | {row['scenarios']} | {row['failed']} | {row['review_pending']} | {row['minutes']} |"
        )
    lines += ["", f"Failing scenarios: {len(summary['failed'])}."]
    if summary["missing_shards"]:
        lines.append("No report from: " + ", ".join(summary["missing_shards"]) + ".")
    if summary["skipped_shards"]:
        lines.append("Not run, runner off: " + ", ".join(summary["skipped_shards"]) + ".")
    for check, result in summary["checks"].items():
        lines.append(f"Check {check}: {'not run' if result == 'skipped' else result}.")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reports", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    results = shard_results(os.environ.get("QA_PERIODIC_SHARDS", ""))
    if not results:
        print("QA_PERIODIC_SHARDS is empty", file=sys.stderr)
        return 2
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_url = f"{server}/{repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    checks = shard_results(os.environ.get("QA_PERIODIC_CHECKS", ""))
    suites = shard_results(os.environ.get("QA_PERIODIC_SUITES", ""))
    summary = build_summary(args.reports, results, run_url, os.environ.get("GITHUB_SHA", ""), checks, suites)
    args.summary.mkdir(parents=True, exist_ok=True)
    (args.summary / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    text = job_summary(summary)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            out.write(text)
    return 1 if is_red(summary) else 0


if __name__ == "__main__":
    sys.exit(main())
