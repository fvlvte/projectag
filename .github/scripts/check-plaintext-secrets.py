#!/usr/bin/env python3
"""Scan the committed versions of changed public files, including merge parents."""

from __future__ import annotations

from pathlib import Path

from guard_common import Change, Finding, Policy, Update, changes, read_blobs
from guard_rules import secrets


def scan(blob: bytes, path: str, policy: Policy) -> set[str]:
    # PowerShell scripts and Windows workflow inputs can use UTF-16.
    if blob.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-8"
    return {
        rule for rule, value in secrets(blob.decode(encoding, "replace"))
        if not policy.reviewed(rule, path, value)
    }


def check_entries(entries: list[Change], policy: Policy, repo: Path) -> list[Finding]:
    files = [row for row in entries if not row.deleted and row.mode != "160000" and policy.is_plaintext(row.path)]
    blobs = read_blobs([row.oid for row in files], repo=repo)
    return [Finding("plaintext file", rule) for row in files for rule in sorted(scan(blobs[row.oid], row.path, policy))]


def check(updates: list[Update], commits: list[str], policy: Policy, repo: Path, slug: str | None) -> list[Finding]:
    return check_entries(changes(commits, repo), policy, repo)
