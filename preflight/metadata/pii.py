"""Recognize personal data and secrets by their content, not by the column name.

Used before a snapshot is saved: the values pg_stats sampled from a column (most_common_vals,
histogram_bounds, most_common_elems) are checked for e-mail addresses, phone numbers, IBANs,
Turkish national ID numbers, payment card numbers and IP addresses. Checksums are verified where
the format has one (IBAN mod 97, TC kimlik, Luhn), so ordinary numeric keys are not mistaken for
them. A column counts as personal data only when most of its sampled values match one kind.

Function, view and trigger definitions are scanned for things that look like credentials
(passwords in connection strings, API keys, private keys). These are reported, not removed: the
shadow database needs the definitions.

Everything here runs in memory on the snapshot; nothing is sent anywhere.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Iterable

MIN_MATCHES = 2          # at least this many sampled values must match ...
MIN_SHARE = 0.5          # ... and at least this share of them

_EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_PHONE = re.compile(r"^(\+|00|0)[\d\s().-]{8,18}\d$")
_IBAN = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
_DIGITS = re.compile(r"^\d[\d -]*\d$")


def parse_pg_array(text: str | None) -> list[str]:
    """Elements of a one-dimensional PostgreSQL array literal (``{a,"b c",NULL}``)."""
    if not text or len(text) < 2 or text[0] != "{" or text[-1] != "}":
        return []
    out: list[str] = []
    i, body = 0, text[1:-1]
    while i < len(body):
        if body[i] == '"':
            i += 1
            buf = []
            while i < len(body) and body[i] != '"':
                if body[i] == "\\" and i + 1 < len(body):
                    i += 1
                buf.append(body[i])
                i += 1
            out.append("".join(buf))
            i += 1                      # closing quote
        else:
            j = body.find(",", i)
            j = len(body) if j < 0 else j
            item = body[i:j].strip()
            if item and item.upper() != "NULL":
                out.append(item)
            i = j
        if i < len(body) and body[i] == ",":
            i += 1
    return out


def _luhn(digits: str) -> bool:
    total = 0
    for k, ch in enumerate(reversed(digits)):
        d = int(ch)
        if k % 2:
            d *= 2
            d -= 9 if d > 9 else 0
        total += d
    return total % 10 == 0


def _tckn(digits: str) -> bool:
    if len(digits) != 11 or digits[0] == "0":
        return False
    d = [int(c) for c in digits]
    if ((sum(d[0:9:2]) * 7 - sum(d[1:8:2])) % 10) != d[9]:
        return False
    return sum(d[:10]) % 10 == d[10]


def _iban(value: str) -> bool:
    v = value.replace(" ", "").upper()
    if not _IBAN.match(v):
        return False
    moved = v[4:] + v[:4]
    return int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def kind_of(value: str) -> str | None:
    """The kind of personal data a single value looks like, or None."""
    v = value.strip()
    if not v or len(v) > 254:
        return None
    if "@" in v:
        return "email" if _EMAIL.match(v) else None
    if _iban(v):
        return "iban"
    if _DIGITS.match(v):
        digits = re.sub(r"[ -]", "", v)
        if len(digits) == 11 and _tckn(digits):
            return "tc_kimlik"
        if 13 <= len(digits) <= 19 and _luhn(digits) and (len(digits) != len(v) or len(digits) in (15, 16)):
            return "card"
    # digits only count as a phone number with a leading 0 (numeric columns never have one)
    if _PHONE.match(v) and 10 <= len(re.sub(r"\D", "", v)) <= 15 and (not v.isdigit() or v.startswith("0")):
        return "phone"
    if (v.count(".") == 3 or ":" in v) and len(v) >= 7:
        try:
            ipaddress.ip_interface(v)
            return "ip"
        except ValueError:
            return None
    return None


def classify(values: Iterable[str]) -> str | None:
    """The kind of personal data most of these sampled values are, or None."""
    values = [v for v in values if v]
    if not values:
        return None
    counts: dict[str, int] = {}
    for v in values:
        k = kind_of(v)
        if k:
            counts[k] = counts.get(k, 0) + 1
    if not counts:
        return None
    kind, n = max(counts.items(), key=lambda kv: kv[1])
    return kind if n >= MIN_MATCHES and n / len(values) >= MIN_SHARE else None


# ----------------------------------------------------------------- secrets in definitions

_SECRET_PATTERNS = [
    ("password", re.compile(r"\bpassword\s*=\s*'?[^\s'&;]{4,}", re.I)),
    ("connection string", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@']+:[^@\s']+@", re.I)),
    ("api key", re.compile(r"\b(api[_-]?key|secret|access[_-]?token|auth[_-]?token)\b\s*(:=|=>|=|:)\s*'[^']{8,}'", re.I)),
    ("AWS key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


def secret_kinds(text: str | None) -> list[str]:
    """What credential-like things a definition contains (empty when none)."""
    if not text:
        return []
    return [name for name, pattern in _SECRET_PATTERNS if pattern.search(text)]
