#!/usr/bin/env python3
"""Check public Git metadata. Release publishers pass title and body as JSON on stdin."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import guard_common as common
from guard_common import Finding, GuardError, Needles, Policy, Update
import guard_rules as rules

SUBJECT = re.compile(r"[a-z0-9-]+\([a-z0-9/._-]+\): \S.*")
# These exact synthetic tip subjects select the runner matrix in claude-ci.yml.
CI_REF = re.compile(r"refs/heads/claude/ci(?:-mac|-win|-gpu)?/[^/]+")
CI_SUBJECT = re.compile(r"ci(?:-shards-[2-8])?: \S.*")
COAUTHOR = re.compile(r"^[ \t]*co-authored-by[ \t]*:[ \t]*(.*(?:\n[ \t]+[^\n]*)*)", re.I | re.M)
AGENT_LOGIN = re.compile(r"(?:\[bot\]|(?:cursoragent|claudecode|codexagent)|(?:^|[-+_. ])bot(?:$|[-@_. ]))", re.I)
OBJECT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def agent(value: str) -> bool:
    return bool(rules.AGENT.search(value) or AGENT_LOGIN.search(value))


def public_field(field: str, value: str, needles: Needles, agents: bool) -> list[Finding]:
    failures = {rule for rule, _ in rules.findings(value) + needles.findings(value)}
    if agents and any(agent(m.group()) for m in rules.EMAIL.finditer(value)):
        failures.add("agent-address")
    return [Finding(field, rule) for rule in sorted(failures)]


def identity(field: str, name: str, email: str, needles: Needles, agents: bool) -> list[Finding]:
    found = public_field(field + " name", name, needles, agents)
    found += public_field(field + " email", email, needles, agents)
    if not rules.NOREPLY.fullmatch(email):
        found.append(Finding(field + " email", "github-noreply-required"))
    if agents and agent(name):
        found.append(Finding(field + " name", "agent-identity"))
    return found


def message_fields(message: str, needles: Needles, strict: bool, agents: bool, ci_tip: bool) -> list[Finding]:
    found = public_field("commit message", message, needles, agents)
    if agents and any(agent(match[1]) for match in COAUTHOR.finditer(message)):
        found.append(Finding("commit message", "agent-coauthor"))
    if strict:
        lines = message.removesuffix("\n").split("\n")
        subject = lines[0]
        if len(subject) > 72:
            found.append(Finding("commit subject", "subject-length"))
        if not (SUBJECT.fullmatch(subject) or (ci_tip and CI_SUBJECT.fullmatch(subject))):
            found.append(Finding("commit subject", "subject-format"))
        body = lines[1:]
        if body and not body[0]:
            body = body[1:]
        if len(body) > 3:
            found.append(Finding("commit body", "body-lines"))
    return found


def release_fields(title: str, body: str, needles: Needles, strict: bool, agents: bool) -> list[Finding]:
    found = public_field("release title", title, needles, agents) + public_field("release body", body, needles, agents)
    if strict and (not title.strip() or len(title) > 72 or len(title.splitlines()) != 1 or "\n" in title or "\r" in title):
        found.append(Finding("release title", "short-title-required"))
    if strict and body:
        found.append(Finding("release body", "empty-body-required"))
    return found


def ref_fields(update: Update, repo: Path, needles: Needles, strict: bool, agents: bool) -> list[Finding]:
    kind = "tag" if update.ref.startswith("refs/tags/") else "branch"
    name = re.sub(r"^refs/(?:tags|heads)/", "", update.ref)
    found = public_field(kind + " name", name, needles, agents)
    oid = update.new
    while common.git("cat-file", "-t", oid, repo=repo).strip() == b"tag":
        raw = common.git("cat-file", "tag", oid, repo=repo).decode("utf-8", "replace")
        headers, sep, message = raw.partition("\n\n")
        fields = dict(line.split(" ", 1) for line in headers.splitlines())
        oid = fields.get("object", "")
        if not sep or not OBJECT_ID.fullmatch(oid):
            raise GuardError("invalid annotated tag")
        found += public_field("tag name", fields["tag"], needles, agents)
        if "tagger" in fields:
            who = re.fullmatch(r"(.*) <([^>]*)> -?\d+ [+-]\d{4}", fields["tagger"])
            if not who:
                raise GuardError("invalid tagger identity")
            found += identity("tagger", who[1], who[2], needles, agents)
        found += public_field("tag message", message, needles, agents)
        if strict and len(message.splitlines()) > 1:
            found.append(Finding("tag message", "tag-message-lines"))
    return found


def check(updates: list[Update], commits: list[str], policy: Policy, repo: Path, slug: str | None) -> list[Finding]:
    strict = policy.strict_messages(slug)
    agents = strict or policy.no_agent_trailers(slug)
    needles = common.load_needles(policy, repo)
    found = []
    for update in updates:
        found += ref_fields(update, repo, needles, strict, agents)
    if not commits:
        return found
    # NUL separates every field. Refuse a malformed record instead of shifting identity columns.
    data = common.git(
        "log", "--no-walk=unsorted", "--stdin", "--no-mailmap", "--no-notes", "--no-show-signature",
        "--no-decorate", "--color=never", "--encoding=UTF-8", "-z", "--format=%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B",
        repo=repo, data="\n".join(commits).encode() + b"\n",
    ).decode("utf-8", "replace").split("\0")
    if len(data) != 6 * len(commits) + 1 or data[-1]:
        raise GuardError("invalid commit metadata")
    ci_tips = {u.new for u in updates} if all(CI_REF.fullmatch(u.ref) for u in updates) else set()
    for i, sha in enumerate(commits):
        start = 6 * i
        actual, an, ae, cn, ce, message = data[start:start + 6]
        if actual != sha:
            raise GuardError("unexpected commit metadata")
        found += identity("author", an, ae, needles, agents)
        found += identity("committer", cn, ce, needles, agents)
        found += message_fields(message, needles, strict, agents, sha in ci_tips)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-json", required=True, action="store_true")
    parser.add_argument("--repository")
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict) or any(type(payload.get(f)) is not str for f in ("title", "body")):
            raise ValueError
        policy = common.load_policy()
        slug = args.repository or common.repository_slug()
        strict = policy.strict_messages(slug)
        found = release_fields(payload["title"], payload["body"], common.load_needles(policy), strict,
                               strict or policy.no_agent_trailers(slug))
    except (GuardError, OSError, ValueError, TypeError):
        common.report_findings("public-text", [Finding("release", "cannot-check-metadata")])
        return 2
    common.report_findings("public-text", found)
    return int(bool(found))


if __name__ == "__main__":
    raise SystemExit(main())
