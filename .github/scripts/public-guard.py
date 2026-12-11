#!/usr/bin/env python3
"""Run the configured public repository checks against Git objects."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import guard_common as common
from guard_common import Finding, GuardError, Update

OBJECT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def resolve(revision: str, repo: Path) -> str:
    return common.git("rev-parse", "--verify", "--end-of-options", revision, repo=repo).decode().strip()


def range_update(value: str, repo: Path, ref: str = "") -> Update:
    left, separator, right = value.partition("..")
    if not left or not separator or not right or right.startswith(".") or ".." in right:
        raise GuardError("the range must have the form A..B")
    return Update(ref, resolve(right, repo), [resolve(f"{left}^{{commit}}", repo)])


def push_updates(url: str, lines: list[str], repo: Path) -> list[Update]:
    rows = []
    for line in lines:
        columns = line.split()
        if len(columns) != 4 or not all(OBJECT_ID.fullmatch(columns[i]) for i in (1, 3)):
            raise GuardError("invalid Git pre-push input")
        _, new, ref, old = columns
        if not common.ZERO.fullmatch(new):
            rows.append((ref, new, old))
    known = []
    if any(common.ZERO.fullmatch(old) for _, _, old in rows):
        # Only the destination server can say which refs are already public.
        # Stale tracking refs could hide commits on a new or rewritten remote.
        advertised = common.git("ls-remote", "--refs", "--heads", "--tags", "--", url, repo=repo)
        object_ids = [line.partition(b"\t")[0] for line in advertised.splitlines()]
        if any(not OBJECT_ID.fullmatch(oid.decode("ascii")) for oid in object_ids):
            raise GuardError("invalid object ID advertised by the destination")
        if object_ids:
            resolved = common.git(
                "cat-file", "--batch-check=%(objectname) %(objecttype)", repo=repo,
                data=b"".join(oid + b"^{commit}\n" for oid in dict.fromkeys(object_ids)),
                env={"GIT_NO_LAZY_FETCH": "1"},
            )
            known = [line.split()[0].decode("ascii") for line in resolved.splitlines() if line.endswith(b" commit")]
    return [
        Update(ref, new, known if common.ZERO.fullmatch(old) else [old] if common.has_commit(old, repo) else [])
        for ref, new, old in rows
    ]


def event_updates(path: Path, repo: Path) -> list[Update]:
    event = json.loads(path.read_text(encoding="utf-8"))
    ref = os.environ["GITHUB_REF"]
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        return [range_update(f"{event['inputs']['base']}..{os.environ['GITHUB_SHA']}", repo, ref)]
    if os.environ["GITHUB_EVENT_NAME"] != "push":
        raise GuardError("unsupported public guard event")
    new, old = event["after"], event["before"]
    if not all(OBJECT_ID.fullmatch(oid) for oid in (new, old)):
        raise GuardError("invalid push event object ID")
    if common.ZERO.fullmatch(new):
        return []
    if ref.startswith("refs/tags/"):
        # A checkout may expose a peeled SHA. Verify the tag is still the one
        # for this event before inspecting its annotated message.
        tag = resolve(ref, repo)
        if new not in (tag, resolve(f"{tag}^{{commit}}", repo)):
            raise GuardError("pushed tag moved after the event")
        new = tag
    if not common.ZERO.fullmatch(old):
        return [Update(ref, new, [old] if common.has_commit(old, repo) else [])]
    default = event["repository"]["default_branch"]
    remote_default = f"refs/remotes/origin/{default}"
    known = []
    if ref != f"refs/heads/{default}" and common.has_commit(remote_default, repo):
        known.append(resolve(remote_default, repo))
    return [Update(ref, new, known)]


def check_hook(repo: Path) -> bool:
    hook = repo / ".githooks/pre-push"
    return (
        common.git("config", "--get", "core.hooksPath", repo=repo).strip() == b".githooks"
        and hook.is_file()
        and os.access(hook, os.X_OK)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--range", help="check revisions A..B")
    scope.add_argument("--pre-push", metavar="URL", help="read Git's pre-push updates on stdin")
    scope.add_argument("--event", type=Path, help="check the GitHub Actions event payload")
    scope.add_argument("--check-hook", action="store_true", help="verify the agent push will use the repository hook")
    args = parser.parse_args()
    repo = common.ROOT
    try:
        if args.check_hook:
            return 0 if check_hook(repo) else 2
        policy = common.load_policy(repo)
        slug = common.repository_slug(repo=repo)
        if args.pre_push:
            slug = common.remote_slug(args.pre_push)
            updates = push_updates(args.pre_push, sys.stdin.read().splitlines(), repo)
        elif args.event:
            updates = event_updates(args.event, repo)
        else:
            ref = ""
            if common.git_ok("symbolic-ref", "-q", "HEAD", repo=repo):
                ref = common.git("symbolic-ref", "-q", "HEAD", repo=repo).decode().strip()
            updates = [range_update(args.range, repo, ref)]
        if updates and common.git("rev-parse", "--is-shallow-repository", repo=repo).strip() == b"true":
            raise GuardError("a shallow checkout cannot verify the commit range")
        commits = common.new_commits(updates, repo)
    except GuardError as error:
        common.report_findings("public-guard", [Finding("guard", str(error))])
        return 2
    except (KeyError, OSError, TypeError, ValueError):
        common.report_findings("public-guard", [Finding("guard", "could not read the scope or repository policy")])
        return 2

    status = 0
    for name in policy.checks:
        label = f"check-{name}"
        try:
            spec = importlib.util.spec_from_file_location(label, Path(__file__).with_name(f"{label}.py"))
            if spec is None or spec.loader is None:
                raise GuardError("check module could not be loaded")
            module = importlib.util.module_from_spec(spec)
            sys.modules[label] = module
            spec.loader.exec_module(module)
            findings = module.check(updates, commits, policy, repo, slug)
        except GuardError as error:
            common.report_findings(label, [Finding("guard", str(error))])
            status = 2
        except Exception:
            # Tracebacks can include commit contents, paths or private patterns.
            common.report_findings(label, [Finding("guard", "check could not be evaluated")])
            status = 2
        else:
            common.report_findings(label, findings)
            if findings:
                status = max(status, 1)
            else:
                print(f"{label}: {len(commits)} commits clean")
    return status


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
