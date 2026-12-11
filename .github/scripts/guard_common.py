"""Shared parts of the public-repository guards.

Everything pushed to a public repository is public at once, so the guards read
git objects, never the working tree: what a push carries is what they judge.
Standard library only (Python 3.9+), because the same files run in the local
pre-push hook, in the agent hooks and in `.github/workflows/public-guard.yml`.

Policy that may be public is `.github/public-guard.json`. Private needles
(host names, addresses, names) are in an encrypted file that this module reads
with the git-crypt key when one is available; without the key the generic rules
still run. Findings name a field and a rule and never quote the text.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CRYPT_MAGIC = b"\0GITCRYPT\0"
KEY_MAGIC = b"\0GITCRYPTKEY"
ZERO = re.compile(r"^0+$")


class GuardError(RuntimeError):
    """The guard could not judge the push. Callers fail, they never pass."""


# --- git ------------------------------------------------------------------


def git(*args: str, repo: Path | None = None, data: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo or ROOT), *args],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", **(env or {})},
    )
    if proc.returncode != 0:
        raise GuardError(f"git {args[0]} failed")
    return proc.stdout


def git_ok(*args: str, repo: Path | None = None) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo or ROOT), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
        ).returncode
        == 0
    )


def has_commit(sha: str, repo: Path | None = None) -> bool:
    return bool(sha) and not ZERO.match(sha) and git_ok("cat-file", "-e", f"{sha}^{{commit}}", repo=repo)


def prefetch(oids: list[str], repo: Path | None = None) -> None:
    """Fetch missing blobs of a partial clone in one request, not one by one."""
    if not oids or not git_ok("config", "--get-regexp", r"^remote\..*\.promisor$", repo=repo):
        return
    listed = git(
        "cat-file", "--batch-check=%(objectname)", repo=repo, data="\n".join(oids).encode() + b"\n",
        env={"GIT_NO_LAZY_FETCH": "1"},
    )
    missing = [line.split()[0] for line in listed.decode().splitlines() if line.endswith(" missing")]
    if missing:
        git(
            "-c", "fetch.negotiationAlgorithm=noop", "fetch", "-q", "origin", "--no-tags", "--no-write-fetch-head",
            "--recurse-submodules=no", "--filter=blob:none", "--stdin",
            repo=repo, data="\n".join(missing).encode() + b"\n",
        )


def read_blobs(
    oids: list[str], limit: int | None = None, repo: Path | None = None, *, full: set[str] | None = None,
) -> dict[str, bytes]:
    """Blob contents by object id through one `git cat-file --batch`.

    `limit` keeps only the first bytes of each blob, so a header check over a
    whole tree does not hold the tree in memory. Object IDs in `full` are read
    in full in the same batch, even when there is a prefix limit.
    """
    unique = list(dict.fromkeys(oids))
    prefetch(unique, repo)
    out: dict[str, bytes] = {}
    if not unique:
        return out
    proc = subprocess.Popen(
        ["git", "-C", str(repo or ROOT), "cat-file", "--batch", "--buffer"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"},
    )
    assert proc.stdin and proc.stdout

    def feed() -> None:
        try:
            with proc.stdin:
                proc.stdin.write("\n".join(unique).encode() + b"\n")
        except BrokenPipeError:
            # The reader reports the failed or incomplete batch.
            return

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        for oid in unique:
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[:2] != [oid.encode(), b"blob"] or not header[2].isdigit():
                raise GuardError("git cat-file did not return the expected blob")
            size = int(header[2])
            keep = size if limit is None or oid in (full or ()) else min(size, limit)
            out[oid] = proc.stdout.read(keep)
            if len(out[oid]) != keep:
                raise GuardError("git cat-file returned an incomplete blob")
            left = size - keep
            while left:
                chunk = proc.stdout.read(min(left, 1 << 20))
                if not chunk:
                    raise GuardError("git cat-file returned an incomplete blob")
                left -= len(chunk)
            if proc.stdout.read(1) != b"\n":
                raise GuardError("git cat-file returned an invalid blob boundary")
        if proc.wait() != 0:
            raise GuardError("git cat-file --batch failed")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        writer.join()
        proc.wait()
    return out


# --- what a push adds -----------------------------------------------------


@dataclass
class Update:
    """One ref a push creates or moves. `known` are commits already public."""

    ref: str
    new: str
    known: list[str] = field(default_factory=list)


@dataclass
class Change:
    commit: str
    mode: str
    oid: str
    path: str

    @property
    def deleted(self) -> bool:
        return self.mode == "000000"


def remote_slug(url: str) -> str | None:
    """`owner/name` of a GitHub URL, or None for anything else."""
    match = re.match(r"^(?:https://|ssh://)?(?:[^@/]+@)?(?:ssh\.)?github\.com(?::\d+)?[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", url.strip(), re.I)
    return f"{match.group(1)}/{match.group(2)}".lower() if match else None


def repository_slug(remote: str = "origin", repo: Path | None = None) -> str | None:
    """The repository a check is for: GITHUB_REPOSITORY in Actions, else the remote."""
    if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"].lower()
    proc = subprocess.run(
        ["git", "-C", str(repo or ROOT), "remote", "get-url", "--push", remote], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    return remote_slug(proc.stdout.decode()) if proc.returncode == 0 else None


def new_commits(updates: list[Update], repo: Path | None = None) -> list[str]:
    """Commits the push publishes, oldest first."""
    out: dict[str, None] = {}
    for update in updates:
        if not git_ok("rev-parse", "-q", "--verify", f"{update.new}^{{commit}}", repo=repo):
            raise GuardError("the updated ref does not resolve to a commit")
        args = ["rev-list", "--topo-order", "--reverse", f"{update.new}^{{commit}}"]
        if update.known:
            args += ["--not", *update.known]
        for sha in git(*args, repo=repo).decode().split():
            out.setdefault(sha, None)
    return list(out)


def changes(commits: list[str], repo: Path | None = None) -> list[Change]:
    """Every file version the commits add, against each parent, once per path and blob.

    A deletion is listed with mode `000000`, because deleting `.gitattributes`
    changes what git-crypt covers.
    """
    if not commits:
        return []
    raw = git(
        "diff-tree", "--stdin", "-r", "--root", "-m", "--raw", "-z", "--no-renames", "--no-abbrev",
        repo=repo, data="\n".join(commits).encode() + b"\n",
    )
    out: dict[tuple[str, ...], Change] = {}
    commit = ""
    parts = iter(raw.split(b"\0"))
    for part in parts:
        if part.startswith(b":"):
            _, mode, _, oid, _ = part.decode().split()
            path = next(parts).decode("utf-8", "surrogateescape")
            # An attribute file is judged with the whole tree of its commit.
            own = commit if path.rsplit("/", 1)[-1] == ".gitattributes" else ""
            out.setdefault((path, oid, mode, own), Change(commit, mode, oid, path))
        elif part.strip():
            commit = part.decode().split()[0]
    return list(out.values())


def tree(commit: str, repo: Path | None = None) -> list[Change]:
    out = []
    for entry in git("ls-tree", "-r", "-z", commit, repo=repo).split(b"\0"):
        if entry:
            meta, path = entry.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            out.append(Change(commit, mode, oid, path.decode("utf-8", "surrogateescape")))
    return out


# --- git-crypt reading ----------------------------------------------------


def _sbox() -> list[int]:
    box, p, q = [0] * 256, 1, 1
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        box[p] = q ^ _rotl(q, 1) ^ _rotl(q, 2) ^ _rotl(q, 3) ^ _rotl(q, 4) ^ 0x63
        if p == 1:
            break
    box[0] = 0x63
    return box


def _rotl(value: int, bits: int) -> int:
    return ((value << bits) | (value >> (8 - bits))) & 0xFF


_SBOX = _sbox()


def _xtime(value: int) -> int:
    return ((value << 1) ^ (0x1B if value & 0x80 else 0)) & 0xFF


def _round_keys(key: bytes) -> list[list[int]]:
    words = [list(key[i : i + 4]) for i in range(0, 32, 4)]
    rcon = 1
    for i in range(8, 60):
        word = list(words[i - 1])
        if i % 8 == 0:
            word = [_SBOX[b] for b in word[1:] + word[:1]]
            word[0] ^= rcon
            rcon = _xtime(rcon)
        elif i % 8 == 4:
            word = [_SBOX[b] for b in word]
        words.append([a ^ b for a, b in zip(words[i - 8], word)])
    return [sum(words[i : i + 4], []) for i in range(0, 60, 4)]


def aes256_block(keys: list[list[int]], block: bytes) -> bytes:
    state = [a ^ b for a, b in zip(block, keys[0])]
    for number, key in enumerate(keys[1:], 1):
        state = [_SBOX[state[(i + 4 * (i % 4)) % 16]] for i in range(16)]
        if number < 14:
            mixed = []
            for c in range(0, 16, 4):
                col = state[c : c + 4]
                total = col[0] ^ col[1] ^ col[2] ^ col[3]
                mixed += [col[i] ^ total ^ _xtime(col[i] ^ col[(i + 1) % 4]) for i in range(4)]
            state = mixed
        state = [a ^ b for a, b in zip(state, key)]
    return bytes(state)


def _parse_key(raw: bytes) -> tuple[bytes, bytes]:
    """AES and HMAC key of a git-crypt key file (format version 2)."""
    if not raw.startswith(KEY_MAGIC) or raw[12:16] != b"\0\0\0\x02":
        raise GuardError("the git-crypt key has an unknown format")
    aes = mac = b""
    pos = 16
    while pos + 4 <= len(raw):
        kind = int.from_bytes(raw[pos : pos + 4], "big")
        pos += 4
        if kind == 0:
            if aes and mac:
                break
            continue
        size = int.from_bytes(raw[pos : pos + 4], "big")
        value = raw[pos + 4 : pos + 4 + size]
        pos += 4 + size
        if kind == 3:
            aes = value
        elif kind == 5:
            mac = value
    if len(aes) != 32 or not mac:
        raise GuardError("the git-crypt key holds no usable key")
    return aes, mac


def crypt_key(repo: Path | None = None) -> tuple[bytes, bytes] | None:
    """The key from GITCRYPT_KEY_B64 (Actions) or the unlocked clone, else None."""
    encoded = "".join(os.environ.get("GITCRYPT_KEY_B64", "").split())
    if encoded:
        try:
            return _parse_key(base64.b64decode(encoded, validate=True))
        except binascii.Error as error:
            raise GuardError("the git-crypt key is not valid base64") from error
    common = Path(git("rev-parse", "--git-common-dir", repo=repo).decode().strip())
    own = Path(git("rev-parse", "--absolute-git-dir", repo=repo).decode().strip())
    for base in (own, common if common.is_absolute() else (repo or ROOT) / common):
        path = base / "git-crypt/keys/default"
        if path.is_file():
            return _parse_key(path.read_bytes())
    return None


def decrypt(blob: bytes, key: tuple[bytes, bytes]) -> bytes:
    if not blob.startswith(CRYPT_MAGIC):
        return blob
    aes, mac = key
    nonce, body = blob[10:22], blob[22:]
    keys = _round_keys(aes)
    stream = b"".join(aes256_block(keys, nonce + i.to_bytes(4, "big")) for i in range((len(body) + 15) // 16))
    plain = bytes(a ^ b for a, b in zip(body, stream))
    if not hmac.compare_digest(hmac.new(mac, plain, hashlib.sha1).digest()[:12], nonce):
        raise GuardError("an encrypted file does not match the git-crypt key")
    return plain


# --- policy and needles ---------------------------------------------------


def path_matches(pattern: str, path: str) -> bool:
    return path == pattern or (pattern.endswith("/**") and path.startswith(pattern[:-2]))


@dataclass
class Policy:
    plaintext: list[str]
    legacy_messages: list[str]
    needles_file: str
    reviewed_constants: list[dict]
    checks: dict[str, dict] = field(default_factory=dict)
    repositories: dict[str, dict[str, bool]] = field(default_factory=dict)

    def is_plaintext(self, path: str) -> bool:
        return any(path_matches(p, path) for p in self.plaintext)

    def reviewed(self, rule: str, path: str, value: str) -> bool:
        """A value someone judged public in this file, recorded by fingerprint."""
        return any(
            entry["rule"] == rule and entry["fingerprint"] == fingerprint(value)
            and any(path_matches(p, path) for p in entry["paths"])
            for entry in self.reviewed_constants
        )

    def strict_messages(self, slug: str | None) -> bool:
        """Unknown repositories are strict; only a listed one keeps old habits."""
        return self.repository_switch(slug, "strict_messages")

    def no_agent_trailers(self, slug: str | None) -> bool:
        return self.repository_switch(slug, "no_agent_trailers")

    def repository_switch(self, slug: str | None, switch: str) -> bool:
        name = (slug or "").lower()
        return self.repositories.get(name, {}).get(switch, name not in self.legacy_messages)


def load_policy(root: Path | None = None) -> Policy:
    try:
        data = json.loads(((root or ROOT) / ".github/public-guard.json").read_text(encoding="utf-8"))
        paths = data["plaintext_paths"]
        if any(not entry["path"].strip() or not entry["reason"].strip() for entry in paths):
            raise ValueError
        checks = data["checks"]
        if "gitcrypt" not in checks or not all(
            re.fullmatch(r"[a-z][a-z0-9-]*", name) and isinstance(section, dict)
            for name, section in checks.items()
        ):
            raise ValueError
        repositories = data.get("repositories", {})
        if any(type(value) is not bool for switches in repositories.values() for value in switches.values()):
            raise ValueError
        return Policy(
            plaintext=[entry["path"] for entry in paths],
            legacy_messages=[slug.lower() for slug in data.get("legacy_message_repositories", [])],
            needles_file=data.get("private_needles", ""),
            reviewed_constants=data.get("reviewed_constants", []),
            checks=checks,
            repositories=repositories,
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        raise GuardError("invalid public guard policy") from error


@dataclass
class Needles:
    """Private patterns by rule name. `available` is False without the key."""

    available: bool
    rules: list[tuple[str, re.Pattern[str]]] = field(default_factory=list)

    def findings(self, text: str) -> list[tuple[str, str]]:
        return [(rule, m.group()) for rule, pattern in self.rules for m in pattern.finditer(text)]


def parse_needles(text: str) -> list[tuple[str, re.Pattern[str]]]:
    """`rule<TAB>value` lines; `#` starts a comment line.

    A plain value and an `re:` pattern match between word boundaries where `_`
    counts as a separator, so a name inside `snake_case` is found. `raw:` is
    used as written. Case never matters.
    """
    rules = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        rule, _, value = line.partition("\t")
        if not re.fullmatch(r"private-[a-z-]+", rule) or not value.strip():
            raise GuardError(f"private needles line {number} is not `private-<kind><TAB><pattern>`")
        value = value.strip()
        if value.startswith("raw:"):
            body = value[4:]
        else:
            body = value[3:] if value.startswith("re:") else re.escape(value)
            body = rf"(?<![A-Za-z0-9])(?:{body})(?![A-Za-z0-9])"
        try:
            rules.append((rule, re.compile(body, re.I)))
        except re.error as error:
            raise GuardError(f"private needles line {number} is not a valid pattern") from error
    if not rules:
        raise GuardError("the private needles file is empty")
    return rules


def load_needles(policy: Policy, root: Path | None = None) -> Needles:
    path = (root or ROOT) / policy.needles_file
    if not path.is_file():
        raise GuardError(f"{policy.needles_file} is missing; the private rules cannot run")
    raw = path.read_bytes()
    if raw.startswith(CRYPT_MAGIC):
        key = crypt_key(root)
        if key is None:
            return Needles(available=False)
        raw = decrypt(raw, key)
    return Needles(available=True, rules=parse_needles(raw.decode("utf-8")))


# --- findings -------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """`where` names a field or a public path. It never carries matched text."""

    where: str
    rule: str

    def __str__(self) -> str:
        return f"{self.where}: {self.rule}"


def report_findings(check: str, findings: list[Finding]) -> None:
    """Print field labels and rule names, never the text under inspection."""
    for finding in dict.fromkeys(findings):
        print(f"{check}: {finding}", file=sys.stderr)


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()[:16]
