"""Resolve the repository for GitHub tooling, without contacting GitHub."""

import os
import re
import subprocess
import sys

_SLUG = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+", re.IGNORECASE | re.ASCII)
_REMOTE = re.compile(
    r"(?:https://github\.com/|ssh://git@github\.com(?::22)?/|git@github\.com:)(.+)",
    re.IGNORECASE | re.ASCII,
)


def repository_slug(cwd=None):
    slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not slug:
        try:
            origin = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=cwd, check=True, capture_output=True, text=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            origin = ""
        remote = _REMOTE.fullmatch(origin)
        if remote:
            slug = remote[1].rstrip("/").removesuffix(".git")
    if _SLUG.fullmatch(slug) and not {".", ".."}.intersection(slug.split("/")):
        return slug
    raise ValueError("Set GITHUB_REPOSITORY to owner/repo or configure a GitHub origin remote.")


if __name__ == "__main__":
    try:
        print(repository_slug(sys.argv[1] if len(sys.argv) > 1 else None))
    except ValueError as error:
        sys.exit(str(error))
