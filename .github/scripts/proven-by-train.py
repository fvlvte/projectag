#!/usr/bin/env python3
"""Has the merge train already proved this master push? (owner, 2026-12-07)

The orchestrator runs the exact master workflows on `train/<name>` by
workflow_dispatch and fast-forwards master to the commit they passed, so the
master push run would repeat the same work on the same tree. The `proven`
job of qa-linux, master-packages and qa-windows-harness runs this script; the
push run skips every other job only when all of these hold:

* the event is a push to refs/heads/master;
* a workflow_dispatch run of this same workflow file, on a train/* branch of
  this repository, for exactly this commit, completed with success;
* the push changed no input of a cache key the workflow writes (CACHE_INPUTS).
  Only master writes the Actions caches that every branch restores, so a push
  that changes a key still runs fully and saves the new entry.

Anything else, including an API error, runs every job, as before.

Environment: GITHUB_REPOSITORY, GITHUB_EVENT_NAME, GITHUB_REF, GITHUB_SHA,
GITHUB_WORKFLOW_REF, GITHUB_OUTPUT, GITHUB_STEP_SUMMARY (optional), GH_TOKEN
(for `gh api`), PUSH_BEFORE (github.event.before) and CACHE_INPUTS
(whitespace-separated patterns: `name` matches that file name in any
directory, `dir/` anything below that directory at any depth, any other
`a/b` exactly that path). Outputs: proven=true|false, run_url.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Callable

MASTER_REF = "refs/heads/master"
TRAIN_PREFIX = "train/"
ZERO_SHA = "0" * 40
# The compare API lists at most 300 files; a longer list may be cut short.
MAX_COMPARE_FILES = 300

Api = Callable[[str], dict]


class Decision:
    def __init__(self, proven: bool, reason: str, run_url: str = ""):
        self.proven = proven
        self.reason = reason
        self.run_url = run_url


def workflow_path(workflow_ref: str, repo: str) -> str:
    """`.github/workflows/x.yml` from `owner/repo/.github/workflows/x.yml@ref`."""
    path = workflow_ref.split("@", 1)[0]
    prefix = f"{repo}/"
    if not path.startswith(prefix) or not path.startswith(f"{prefix}.github/workflows/"):
        raise ValueError(f"workflow ref {workflow_ref!r} is not a workflow of {repo}")
    return path[len(prefix):]


def proving_run(runs: list[dict], repo: str, sha: str, path: str) -> dict | None:
    """The newest green same-repository train/* dispatch of `path` at `sha`."""
    best = None
    for run in runs:
        branch = run.get("head_branch") or ""
        if (
            (run.get("head_repository") or {}).get("full_name") == repo
            and run.get("head_sha") == sha
            and run.get("path") == path
            and run.get("event") == "workflow_dispatch"
            and branch.startswith(TRAIN_PREFIX)
            and len(branch) > len(TRAIN_PREFIX)
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and (best is None or run["id"] > best["id"])
        ):
            best = run
    return best


def matches(path: str, pattern: str) -> bool:
    if pattern.endswith("/"):
        return f"/{path}".find(f"/{pattern}") != -1
    if "/" in pattern:
        return path == pattern
    return path.rsplit("/", 1)[-1] == pattern


def cache_inputs_changed(files: list[dict], patterns: list[str]) -> list[str]:
    hits = []
    for entry in files:
        for name in (entry.get("filename"), entry.get("previous_filename")):
            if name and name not in hits and any(matches(name, p) for p in patterns):
                hits.append(name)
    return hits


def decide(env: dict, api: Api) -> Decision:
    event = env.get("GITHUB_EVENT_NAME", "")
    ref = env.get("GITHUB_REF", "")
    if event != "push" or ref != MASTER_REF:
        return Decision(False, f"{event} on {ref} is not a push to master: every job runs")
    repo = env["GITHUB_REPOSITORY"]
    sha = env["GITHUB_SHA"]
    path = workflow_path(env["GITHUB_WORKFLOW_REF"], repo)
    file = path.rsplit("/", 1)[-1]
    listed = api(
        f"repos/{repo}/actions/workflows/{file}/runs"
        f"?head_sha={sha}&event=workflow_dispatch&status=success&per_page=100"
    )
    run = proving_run(listed.get("workflow_runs") or [], repo, sha, path)
    if run is None:
        return Decision(
            False,
            f"no green {TRAIN_PREFIX}* workflow_dispatch run of {path} for {sha[:12]}: every job runs",
        )
    url = run.get("html_url", "")
    proof = f"{url} ({run.get('head_branch')}, same commit {sha[:12]})"
    before = env.get("PUSH_BEFORE", "")
    if not before or before == ZERO_SHA:
        return Decision(False, f"proved by {proof}, but the push has no previous commit to compare: every job runs", url)
    compared = api(f"repos/{repo}/compare/{before}...{sha}")
    status = compared.get("status")
    files = compared.get("files")
    if status != "ahead" or not isinstance(files, list) or len(files) >= MAX_COMPARE_FILES:
        return Decision(
            False,
            f"proved by {proof}, but the files changed since {before[:12]} cannot be listed ({status}): every job runs",
            url,
        )
    patterns = env.get("CACHE_INPUTS", "").split()
    hits = cache_inputs_changed(files, patterns)
    if hits:
        shown = ", ".join(hits[:5]) + (f" and {len(hits) - 5} more" if len(hits) > 5 else "")
        return Decision(
            False,
            f"proved by {proof}, but the push changes cache inputs ({shown}): every job runs and saves master's caches",
            url,
        )
    return Decision(True, f"proved by {proof}: every other job is skipped", url)


def gh_api(path: str) -> dict:
    out = subprocess.run(
        ["gh", "api", path],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "GH_NO_COLOR": "1", "NO_COLOR": "1", "GH_FORCE_TTY": "0"},
    )
    return json.loads(out.stdout)


def main() -> int:
    env = dict(os.environ)
    try:
        decision = decide(env, gh_api)
    except Exception as err:
        # Any failure to prove the commit means a full run, never a skip.
        decision = Decision(False, f"could not check for a train proof ({type(err).__name__}: {err}): every job runs")
    print(decision.reason)
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"proven={'true' if decision.proven else 'false'}\n")
        out.write(f"run_url={decision.run_url}\n")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            title = "Proven by the merge train" if decision.proven else "Full run"
            out.write(f"### {title}\n\n{decision.reason}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
