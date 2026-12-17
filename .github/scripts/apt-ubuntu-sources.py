#!/usr/bin/env python3
"""Keep Ubuntu archive entries when a hosted runner's apt refresh fails."""

from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit


LIST_URI = re.compile(r"^\s*deb(?:-src)?\s+(?:\[[^\]]*\]\s+)?(\S+)")
DEB822_URIS = re.compile(r"^URIs:[ \t]*[^\n]*(?:\n[ \t]+[^\n]*)*", re.IGNORECASE | re.MULTILINE)


def ubuntu_uri(uri):
    if uri == "mirror+file:/etc/apt/apt-mirrors.txt":
        return True
    try:
        url = urlsplit(uri)
        host = url.hostname or ""
    except ValueError:
        return False
    return url.scheme in {"http", "https", "mirror", "mirror+http", "mirror+https"} and (
        host == "ubuntu.com" or host.endswith(".ubuntu.com")
    )


def ubuntu_list(source):
    kept = []
    active = False
    for line in source.splitlines(keepends=True):
        match = LIST_URI.match(line)
        if match and ubuntu_uri(match[1]):
            active = True
            kept.append(line)
        elif not line.strip() or line.lstrip().startswith("#"):
            kept.append(line)
    return "".join(kept) if active else ""


def ubuntu_deb822(source):
    kept = []
    for stanza in re.split(r"\n[ \t]*\n", source):
        field = DEB822_URIS.search(stanza)
        if not field:
            continue
        uris = field[0].split(":", 1)[1].split()
        allowed = [uri for uri in uris if ubuntu_uri(uri)]
        if not allowed:
            continue
        if allowed != uris:
            stanza = stanza[:field.start()] + "URIs: " + " ".join(allowed) + stanza[field.end():]
        kept.append(stanza.rstrip("\n"))
    return "\n\n".join(kept) + "\n" if kept else ""


def refresh_sources(apt):
    sources = [apt / "sources.list", *sorted((apt / "sources.list.d").glob("*"))]
    entries = []
    for path in sources:
        if path.suffix not in {".list", ".sources"} or not path.is_file():
            continue
        original = path.read_text(encoding="utf-8")
        keep = ubuntu_deb822 if path.suffix == ".sources" else ubuntu_list
        entries.append((path, original, keep(original)))
    if not any(kept for _, _, kept in entries):
        raise SystemExit("apt retry found no Ubuntu sources")

    for path, original, kept in entries:
        if kept == original:
            continue
        if not kept:
            print(f"notice: disabling runner apt source {path.name} before retry")
            path.replace(path.with_name(path.name + ".disabled"))
        else:
            print(f"notice: retaining Ubuntu entries in {path.name} before retry")
            staged = path.with_name(path.name + ".ubuntu-only")
            try:
                staged.write_text(kept, encoding="utf-8", newline="\n")
                shutil.copymode(path, staged)
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)


if __name__ == "__main__":
    refresh_sources(Path(sys.argv[1]))
