#!/usr/bin/env python3
"""Scan Git tree names and changed public content, including merge parents."""

from __future__ import annotations

from pathlib import Path

from guard_common import Change, Finding, Needles, Policy, Update, changes, load_needles, read_blobs, tree
from guard_rules import secrets


def scan(blob: bytes, path: str, policy: Policy, titles: Needles | None = None) -> set[str]:
    # PowerShell scripts and Windows workflow inputs can use UTF-16.
    if blob.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-8"
    text = blob.decode(encoding, "replace")
    found = {rule for rule, value in secrets(text) if not policy.reviewed(rule, path, value)}
    if titles is not None:
        found.update(rule for rule, _ in titles.findings(text))
    return found


def check_entries(
    entries: list[Change], policy: Policy, repo: Path, titles: Needles | None = None,
) -> list[Finding]:
    files = [row for row in entries if not row.deleted and row.mode != "160000" and policy.is_plaintext(row.path)]
    blobs = read_blobs([row.oid for row in files], repo=repo)
    return [Finding("plaintext file", rule) for row in files for rule in sorted(scan(blobs[row.oid], row.path, policy, titles))]


def check(updates: list[Update], commits: list[str], policy: Policy, repo: Path, slug: str | None) -> list[Finding]:
    titles = None
    if policy.needles_file and (repo / policy.needles_file).is_file():
        needles = load_needles(policy, repo)
        titles = Needles(needles.available, [
            (rule, pattern) for rule, pattern in needles.rules if rule in {"private-title", "private-title-code"}
        ])
    findings = check_entries(changes(commits, repo), policy, repo, titles)
    if titles is not None and titles.available:
        # Git tree names are plaintext even when the contents are encrypted.
        paths = {row.path for commit in commits for row in tree(commit, repo)}
        matched = {rule for path in paths for rule, _ in titles.findings(path)}
        findings.extend(Finding("repository path", rule) for rule in sorted(matched))
    return findings
