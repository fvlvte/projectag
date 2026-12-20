#!/usr/bin/env python3
"""Print every Cargo workspace root that the static job formats, one per line.

`cargo fmt` from a workspace root covers all of its members, so a new workspace needs no entry anywhere: each maintained
manifest that owns a `[workspace]` counts, also before its first commit. vendor/ keeps third-party copies close to upstream
and output/ holds dated evidence; neither is maintained first-party source. scripts/mystery-ci.sh formats its own roots.

--check-unlisted runs `cargo fmt --check` in the roots without a check of their own in checks.toml: its check fmt.unlisted.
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


def unlisted(repository: pathlib.Path) -> list[str]:
    checks = (repository / "checks.toml").read_text(encoding="utf-8").split("[[check]]")
    own = {found.group(1) for block in checks if 'command = ["cargo", "fmt", "--check"]' in block
           and (found := re.search(r'^workspace = "(.+)"$', block, re.M))}
    return [root for root in roots(repository) if root not in own]


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-unlisted"]:
        failed = [root for root in unlisted(ROOT) if subprocess.run(["cargo", "fmt", "--check"], cwd=ROOT / root).returncode]
        sys.exit(f"not formatted: {', '.join(failed)}" if failed else 0)
    print("\n".join(roots(ROOT)))
