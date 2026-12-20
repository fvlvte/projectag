#!/usr/bin/env python3
"""Print every Cargo workspace root that the static job formats, one per line.

`cargo fmt` from a workspace root covers all of its members, so a new workspace needs no entry anywhere: each maintained
manifest that owns a `[workspace]` counts, also before its first commit. vendor/ keeps third-party copies close to upstream
and output/ holds dated evidence; neither is maintained first-party source. scripts/mystery-ci.sh formats its own roots.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def roots(repository: pathlib.Path) -> list[str]:
    listed = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*Cargo.toml"],
                            cwd=repository, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.split("\0")
    private = (repository / "scripts/mystery-ci.sh").read_text(encoding="utf-8")
    loop = re.search(r'for root in ([^;]+); do\s+\(cd "\$root" && cargo fmt --check\)', private)
    if not loop:
        sys.exit("format-roots: scripts/mystery-ci.sh has no formatting loop")
    own = set(loop.group(1).split())
    found = set()
    for path in filter(None, listed):
        manifest, root = repository / path, str(pathlib.PurePosixPath(path).parent)
        if path.startswith(("vendor/", "output/")) or root in own or not manifest.exists():
            continue
        if root == "." or re.search(r"^\[workspace\]$", manifest.read_text(encoding="utf-8"), re.M):
            found.add(root)
    return sorted(found)


if __name__ == "__main__":
    print("\n".join(roots(ROOT)))
