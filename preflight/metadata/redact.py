"""Remove sampled data values from a snapshot's column statistics.

pg_stats contains values sampled from the table (most_common_vals, histogram_bounds,
most_common_elems, range histograms). When a snapshot leaves the production network -
e.g. as a CI artifact - these may expose personal data (e-mails, names, ...).
Redaction keeps the value-free statistics (null_frac, avg_width, n_distinct,
correlation): equality estimates then fall back to n_distinct, range estimates to the
planner's defaults, so plans on redacted columns may differ from production.
"""

from __future__ import annotations

from preflight.i18n import msg

import fnmatch
import re

from preflight.common import Note, Severity
from preflight.metadata.models import ColumnStats, Snapshot
from preflight.metadata.pii import classify, parse_pg_array, secret_kinds

_VALUE_FIELDS = (
    "most_common_vals", "most_common_freqs", "histogram_bounds", "most_common_elems",
    "most_common_elem_freqs", "elem_count_histogram", "range_length_histogram",
    "range_bounds_histogram", "range_empty_frac",
)


def _strip(stats: ColumnStats) -> bool:
    changed = False
    for name in _VALUE_FIELDS:
        if getattr(stats, name) is not None:
            setattr(stats, name, None)
            changed = True
    return changed


def unmatched_patterns(snapshot: Snapshot, patterns: list[str]) -> list[str]:
    """Those of ``patterns`` that no column of the snapshot matches: a typing error, most likely."""
    columns = [f"{t.schema}.{t.name}.{c.name}".lower() for t in snapshot.tables for c in t.columns]
    return [p for p in patterns if columns and not any(fnmatch.fnmatchcase(c, p.lower()) for c in columns)]


def redact_snapshot(snapshot: Snapshot, patterns: list[str]) -> int:
    """Strip sampled values of every column matching one of ``patterns``
    (``schema.table.column`` globs, case-insensitive, e.g. ``*.users.email``, ``public.*.*``,
    ``*`` for all). Returns the number of redacted column statistics."""
    pats = [p.lower() for p in patterns]
    count = 0

    def matches(table, column: str) -> bool:
        return any(fnmatch.fnmatchcase(f"{table.schema}.{table.name}.{column}".lower(), p) for p in pats)

    for table in snapshot.tables:
        for s in table.stats:
            if matches(table, s.attname):
                count += _strip(s)
        for idx in table.indexes:
            # expression index statistics (lower(email)) are named after the expression, not the
            # column, but hold the column's values: they go when the index uses a matching column.
            # Without a definition (table locked during the snapshot) any matching column counts.
            used = re.findall(r"\w+", idx.definition) if idx.definition else [c.name for c in table.columns]
            if any(matches(table, w) for w in used) or any(matches(table, s.attname) for s in idx.stats):
                for s in idx.stats:
                    count += _strip(s)
    if count:
        snapshot.notes.append(Note(
            "STATS_REDACTED",
            msg(f"{count} kolon istatistiğinden örnek değerler çıkarıldı ({', '.join(patterns)}); bu kolonlardaki "
                "koşullar için tahminler canlıdan farklı olabilir. Tanımlardaki sabitler (kısmi indeks WHERE, "
                "CHECK, DEFAULT, bölüm sınırları, view ve fonksiyon gövdeleri) çıkarılmaz: gölge veritabanı "
                "onlara ihtiyaç duyar.",
                f"Sampled values were removed from {count} column statistics ({', '.join(patterns)}); estimates for "
                "conditions on these columns may differ from production. Literals in definitions (partial index "
                "WHERE, CHECK, DEFAULT, partition bounds, view and function bodies) are not removed: the shadow "
                "database needs them."),
            Severity.INFO,
        ))
    return count


# ----------------------------------------------------------------- automatic redaction
#
# Column names that usually hold personal or secret data. A column is treated as sensitive when
# its name contains one of _SENSITIVE_PARTS, or one of its '_'-separated words is in
# _SENSITIVE_WORDS (short names like 'tc' or 'ip' would match too much as substrings).
# The list errs on the side of removing values: a redacted column only loses estimate accuracy.

_SENSITIVE_PARTS = (
    "email", "e_mail", "phone", "telefon", "mobile", "cep_tel", "iban", "passw", "sifre", "şifre",
    "secret", "token", "api_key", "apikey", "address", "adres", "kimlik", "national_id", "passport",
    "pasaport", "credit_card", "card_number", "card_no", "kart_no", "birth", "dogum", "doğum",
    "first_name", "last_name", "full_name", "surname", "soyad", "salary", "maas", "maaş", "tax_no",
    "vergi_no", "license_no", "ehliyet",
)
_SENSITIVE_WORDS = {"tc", "tckn", "vkn", "ssn", "gsm", "tel", "ip", "msisdn", "pin", "cvv", "cvc", "dob", "isim"}


def is_sensitive_column(name: str) -> bool:
    lowered = name.lower()
    if any(part in lowered for part in _SENSITIVE_PARTS):
        return True
    words = {w for w in lowered.replace("-", "_").split("_") if w}
    return bool(words & _SENSITIVE_WORDS)


def _sampled_values(stats: ColumnStats) -> list[str]:
    return [*parse_pg_array(stats.most_common_vals), *parse_pg_array(stats.histogram_bounds),
            *parse_pg_array(stats.most_common_elems)]


def auto_redact_snapshot(snapshot: Snapshot) -> list[str]:
    """Strip the sampled values of every column whose name looks sensitive (see
    ``is_sensitive_column``) or whose sampled values are mostly personal data (see
    ``preflight.metadata.pii``). Returns the ``schema.table.column`` names that were redacted."""
    columns: list[str] = []
    by_content: list[str] = []

    def add(name: str, content: str | None) -> None:
        if name not in columns:
            columns.append(name)
            if content:
                by_content.append(f"{name} ({content})")

    for table in snapshot.tables:
        for s in table.stats:
            content = None if is_sensitive_column(s.attname) else classify(_sampled_values(s))
            if (content or is_sensitive_column(s.attname)) and _strip(s):
                add(f"{table.schema}.{table.name}.{s.attname}", content)
        for idx in table.indexes:
            # expression index statistics (e.g. lower(email)) hold values of the columns they use;
            # without a definition (table locked during the snapshot) they are stripped to be safe
            used = re.findall(r"\w+", idx.definition or "")
            by_name = idx.definition is None or any(is_sensitive_column(w) for w in used)
            for s in idx.stats:
                content = None if by_name else classify(_sampled_values(s))
                if (by_name or content) and _strip(s):
                    add(f"{table.schema}.{idx.name}.{s.attname}", content)
    if columns:
        shown = ", ".join(columns[:10]) + (f" (+{len(columns) - 10})" if len(columns) > 10 else "")
        snapshot.notes.append(Note(
            "STATS_AUTO_REDACTED",
            msg(f"Adı ya da değerleri kişisel veri çağrıştıran {len(columns)} kolonun örnek değerleri otomatik "
                f"çıkarıldı: {shown}. Bu kolonlardaki koşullar için tahminler canlıdan farklı olabilir; kapatmak "
                "için --no-auto-redact.",
                f"The sampled values of {len(columns)} column(s) whose names or values suggest personal data were "
                f"removed automatically: {shown}. Estimates for conditions on these columns may differ from "
                "production; turn this off with --no-auto-redact."),
            Severity.INFO,
        ))
    if by_content:
        snapshot.notes.append(Note(
            "PII_BY_CONTENT",
            msg(f"Adı sıradan görünen ama örnek değerleri kişisel veri olan kolonlar: {', '.join(by_content)}.",
                f"Columns with ordinary-looking names whose sampled values are personal data: "
                f"{', '.join(by_content)}."),
            Severity.INFO,
        ))
    return columns


def scan_definitions(snapshot: Snapshot) -> list[str]:
    """Functions, views and triggers whose definitions look like they contain credentials.
    They are reported, not removed: the shadow database needs the definitions."""
    found: list[str] = []
    for f in snapshot.functions:
        kinds = secret_kinds(f.definition)
        if kinds:
            found.append(f"{f.schema}.{f.name} ({', '.join(kinds)})")
    for v in snapshot.views:
        kinds = secret_kinds(v.definition)
        if kinds:
            found.append(f"{v.schema}.{v.name} ({', '.join(kinds)})")
    for t in (*snapshot.tables, *snapshot.views):
        for part in (*(t.triggers or ()), *(t.rules or ())):
            kinds = secret_kinds(part.definition)
            if kinds:
                found.append(f"{t.schema}.{t.name}.{part.name} ({', '.join(kinds)})")
    scanned = {f"{f.schema}.{f.name}" for f in snapshot.functions}
    for e in snapshot.event_triggers or ():
        if e.function not in scanned and (kinds := secret_kinds(e.function_definition)):
            found.append(f"{e.function} ({', '.join(kinds)})")
    if found:
        snapshot.notes.append(Note(
            "SECRETS_IN_DEFINITIONS",
            msg(f"Şu tanımlar parola ya da anahtar içeriyor olabilir: {', '.join(found)}. Snapshot'ı paylaşmadan "
                "önce kontrol edin; tanımlar gölge veritabanı için gerektiğinden otomatik çıkarılmaz.",
                f"These definitions may contain a password or key: {', '.join(found)}. Check before sharing the "
                "snapshot; definitions are not removed automatically because the shadow database needs them."),
            Severity.WARNING,
        ))
    return found
