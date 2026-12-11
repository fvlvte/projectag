"""Text rules shared by the message guard and the plaintext scan.

`findings(text)` returns `(rule, matched value)` pairs. Callers print the rule
only; the value exists so a reviewed public constant can be recognised by its
fingerprint in `.github/public-guard.json`.
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections import Counter

NOREPLY = re.compile(r"^(?:\d+\+)?[A-Za-z0-9-]+(?:\[bot\])?@users\.noreply\.github\.com$", re.I)
AGENT_NAMES = r"claude|codex|grok|cursor(?:agent)?|paperclip|copilot|chatgpt|gemini|devin|aider|anthropic|openai"
AGENT = re.compile(rf"(?i)(?<![A-Za-z0-9])(?:{AGENT_NAMES})(?![A-Za-z0-9])")

EMAIL = re.compile(r"(?<!\w)\w[\w%+.'!#$&*=?^\x60{|}~\[\]-]*@[\w-]+(?:\.[\w-]+)*", re.I)
_LOCAL_PATH = re.compile(
    r"(?:(?<![\w/:])/(?!/)[^/\s]+/[^/\s]|/(?:Users|home|Volumes|private|mnt|tmp|etc|usr|var|opt|root|srv)/[^/\s]|(?<![a-z0-9])[a-z]:[\\/]|\\\\[^\\\s]+\\)",
    re.I,
)
_IPV4 = re.compile(r"(?<![0-9])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9])")

_SECRETS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY|AGE-SECRET-KEY-1[0-9A-Z]{40,}|PuTTY-User-Key[-]File")),
    ("git-crypt-key", re.compile(r"AEdJVENSWVBU[S]0VZ[A-Za-z0-9+/=]*")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("model-provider-key", re.compile(r"\b(?:(?:sk|xai|key)-|gsk_)[A-Za-z0-9_-]{20,}")),
    ("aws-key-id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("slack-token", re.compile(r"\bxox[abeoprs]-[0-9A-Za-z-]{10,}|hooks\.slack\.com/services/T[\w/]+")),
    ("discord-webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[\w-]{20,}")),
    ("stripe-key", re.compile(r"\b(?:(?:sk|rk)_(?:live|test)_|whsec_)[0-9A-Za-z]{16,}")),
    ("registry-token", re.compile(r"\b(?:npm_[A-Za-z0-9]{30,}|pypi-[A-Za-z0-9_-]{40,}|glpat-[A-Za-z0-9_-]{18,})")),
    ("telegram-token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{32,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("bearer-token", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._\-+/=]{20,})")),
    ("url-credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@'\"]+:([^@\s/$\{%<]{3,})@", re.I)),
]
_ASSIGNED = re.compile(
    r"(?i)(?<![\w.-])[a-z0-9_.-]*(?:key|secret|token|passw(?:or)?d|credential)[a-z0-9_.-]*"
    r"""["']?[ \t]*(?::[ \t]*(?:str|string|bytes)[ \t]*)?(?::=|=>|[:=])\s*(?:[|>][-+]?[ \t]*\r?\n\s*)?"""
    r"""(?:b?(?P<quote>["'])(?P<quoted>[^\r\n]*?)(?P=quote)|(?P<bare>[^\s"'\x60,;{}()]{16,}))"""
)


def entropy(value: str) -> float:
    counts = Counter(value)
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def looks_random(value: str) -> bool:
    """A generated value, not a word, a path or an identifier."""
    body = value.strip("=")
    if len(body) < 16:
        return False
    if re.fullmatch(r"[0-9a-fA-F]{32,}", body):
        return entropy(body.lower()) >= 3.0
    if body.islower() or body.isupper():
        # Lowercase cache keys and storage paths consist of short readable words.
        return entropy(body) >= 4.3 or any(
            len(word) >= 16 and entropy(word) >= 3.7 for word in re.split(r"[-./_]", body)
        )
    return entropy(body) >= 3.5


def secrets(text: str) -> list[tuple[str, str]]:
    out = []
    for rule, pattern in _SECRETS:
        for match in pattern.finditer(text):
            out.append((rule, match.group(match.lastindex or 0)))
    for match in _ASSIGNED.finditer(text):
        value = match["bare"] or match["quoted"]
        # Shell variables, method calls and PowerShell type expressions are references.
        reference = re.fullmatch(r"(?:\$\w+|\$\{\w+(?::\?[^}]+)?\})(?:/[\w./-]+)?|\$\{\{[^}]+\}\}", value)
        if reference or (value.startswith("[") and "]::" in value):
            continue
        if match["bare"] and text[match.end():match.end() + 1] == "(" and value.isidentifier():
            continue
        if looks_random(value):
            out.append(("secret-assignment", value))
    return out


def private(text: str) -> list[tuple[str, str]]:
    """Addresses and paths that identify a person or a machine."""
    out = []
    for match in EMAIL.finditer(text):
        if not NOREPLY.fullmatch(match.group()):
            out.append(("email-address", match.group()))
    out.extend(("local-path", match.group()) for match in _LOCAL_PATH.finditer(text))
    for match in _IPV4.finditer(text):
        try:
            address = ipaddress.IPv4Address(match.group())
        except ValueError:
            continue
        if not (address.is_loopback or address.is_unspecified):
            out.append(("ipv4-address", match.group()))
    return out


def findings(text: str) -> list[tuple[str, str]]:
    return secrets(text) + private(text)
