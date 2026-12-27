#!/usr/bin/env python3
"""Verify stored git-crypt headers and effective attributes in committed trees."""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

import guard_common as common
from guard_common import Change, Finding, GuardError, Policy, Update

ATTRIBUTES = ".gitattributes"
REGULAR_MODES = {"100644", "100755"}
# git-crypt puts a 12-byte nonce behind its magic and then the content.
CRYPT_HEADER = len(common.CRYPT_MAGIC) + 12


def filters(paths: dict[str, str], attributes: dict[str, bytes]) -> dict[str, bytes]:
    """Resolve committed attributes without machine-specific Git configuration."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")

    def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(root), *args], input=data, capture_output=True, env=env,
        )
        if result.returncode:
            raise GuardError("git could not evaluate committed attributes")
        return result.stdout

    with tempfile.TemporaryDirectory(prefix="gitcrypt-guard-") as scratch:
        root = Path(scratch)
        git(root, "init", "-q", "--template=")
        for path, content in attributes.items():
            if any(part.lower() in ("", ".", "..", ".git") for part in path.split("/")):
                raise GuardError("invalid committed attributes path")
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        raw = git(
            root, "-c", f"core.attributesFile={os.devnull}", "check-attr", "-z", "--stdin", "filter",
            data=b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths),
        )
    parts = raw.split(b"\0")
    if len(parts) != 3 * len(paths) + 1:
        raise GuardError("git returned incomplete committed attributes")
    return {
        parts[i].decode("utf-8", "surrogateescape"): parts[i + 2]
        for i in range(0, len(parts) - 1, 3)
    }


def check_commits(commits: list[str], policy: Policy, repo: Path | None = None) -> list[Finding]:
    # Combine identical file versions and attribute configurations across the
    # range. The path union for a configuration includes unchanged files.
    versions: dict[tuple[str, str, str], Change] = {}
    configurations: dict[tuple[tuple[str, str], ...], dict[str, str]] = {}
    for commit in commits:
        entries = common.tree(commit, repo)
        attrs = tuple(
            (entry.path, entry.oid) for entry in entries
            if entry.path.rsplit("/", 1)[-1] == ATTRIBUTES and entry.mode in REGULAR_MODES
        )
        paths = configurations.setdefault(attrs, {})
        for entry in entries:
            versions.setdefault((entry.path, entry.mode, entry.oid), entry)
            paths.setdefault(entry.path, commit)

    attributes = {oid for attrs in configurations for _, oid in attrs}
    blobs = common.read_blobs(
        [entry.oid for entry in versions.values() if entry.mode != "160000"],
        CRYPT_HEADER + 1, repo, full=attributes,
    )
    findings = []
    for entry in versions.values():
        where = f"commit {entry.commit[:12]} file"
        plaintext = policy.is_plaintext(entry.path)
        encrypted = entry.mode in REGULAR_MODES and blobs[entry.oid].startswith(common.CRYPT_MAGIC)
        if plaintext and encrypted:
            findings.append(Finding(where, "ciphertext where GitHub needs plaintext"))
        elif not plaintext and not encrypted:
            findings.append(Finding(where, "plaintext where ciphertext is required"))
        elif encrypted and len(blobs[entry.oid]) == CRYPT_HEADER:
            # Git distrusts a zero-byte checkout of a stored file with content:
            # it reports a change and rewrites its index on every status.
            findings.append(Finding(where, "empty file cannot be stored encrypted"))

    key = common.crypt_key(repo) if any(blobs[oid].startswith(common.CRYPT_MAGIC) for oid in attributes) else None
    for attrs, paths in configurations.items():
        # An unchanged attribute set can be shared by many commits.
        commit = next(iter(paths.values()), commits[0])
        where = f"commit {commit[:12]} attributes"
        if ATTRIBUTES not in dict(attrs):
            findings.append(Finding(where, "root attributes are missing"))
            continue
        if key is None and any(blobs[oid].startswith(common.CRYPT_MAGIC) for _, oid in attrs):
            findings.append(Finding(where, "encrypted attributes require the git-crypt key"))
            continue
        effective = filters(paths, {path: common.decrypt(blobs[oid], key) if key else blobs[oid] for path, oid in attrs})
        for path, value in effective.items():
            plaintext = policy.is_plaintext(path)
            if not plaintext and value != b"git-crypt":
                findings.append(Finding(f"commit {paths[path][:12]} attributes", "file uncovered by git-crypt"))
            elif plaintext and value == b"git-crypt":
                findings.append(Finding(f"commit {paths[path][:12]} attributes", "plaintext exception uses git-crypt"))
    return findings


def check(updates: list[Update], commits: list[str], policy: Policy, repo: Path, slug: str | None) -> list[Finding]:
    return check_commits(commits, policy, repo)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--range", help="revision range to check")
    scope.add_argument("--tree", help="one complete tree to check")
    args = parser.parse_args()
    try:
        policy = common.load_policy()
        if args.tree:
            commits = [common.git("rev-parse", "--verify", "--end-of-options", f"{args.tree}^{{commit}}").decode().strip()]
        else:
            commits = common.git("rev-list", "--reverse", "--end-of-options", args.range).decode().split()
        findings = check_commits(commits, policy)
    except (GuardError, OSError):
        common.report_findings("check-gitcrypt", [Finding("guard", "could not evaluate git-crypt coverage")])
        return 2
    common.report_findings("check-gitcrypt", findings)
    if not findings:
        print(f"check-gitcrypt: {len(commits)} commits clean")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
