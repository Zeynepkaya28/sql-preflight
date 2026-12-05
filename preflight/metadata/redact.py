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


def redact_snapshot(snapshot: Snapshot, patterns: list[str]) -> int:
    """Strip sampled values of every column matching one of ``patterns``
    (``schema.table.column`` globs, case-insensitive, e.g. ``*.users.email``, ``public.*.*``,
    ``*`` for all). Returns the number of redacted column statistics."""
    pats = [p.lower() for p in patterns]
    count = 0
    for table in snapshot.tables:
        for s in table.stats:
            if any(fnmatch.fnmatchcase(f"{table.schema}.{table.name}.{s.attname}".lower(), p) for p in pats):
                count += _strip(s)
        for idx in table.indexes:  # expression index statistics hold values too
            for s in idx.stats:
                if any(fnmatch.fnmatchcase(f"{table.schema}.{table.name}.{s.attname}".lower(), p) for p in pats):
                    count += _strip(s)
    if count:
        snapshot.notes.append(Note(
            "STATS_REDACTED",
            msg(f"{count} kolon istatistiğinden örnek değerler çıkarıldı ({', '.join(patterns)}); bu kolonlardaki "
            "koşullar için tahminler canlıdan farklı olabilir.", f"Sampled values were removed from {count} column statistics ({', '.join(patterns)}); estimates for "
"conditions on these columns may differ from production."),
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


def auto_redact_snapshot(snapshot: Snapshot) -> list[str]:
    """Strip the sampled values of every column whose name looks sensitive (see
    ``is_sensitive_column``). Returns the ``schema.table.column`` names that were redacted."""
    columns: list[str] = []

    def add(name: str) -> None:
        if name not in columns:
            columns.append(name)

    for table in snapshot.tables:
        for s in table.stats:
            if is_sensitive_column(s.attname) and _strip(s):
                add(f"{table.schema}.{table.name}.{s.attname}")
        for idx in table.indexes:
            # expression index statistics (e.g. lower(email)) hold values of the columns they use;
            # without a definition (table locked during the snapshot) they are stripped to be safe
            used = re.findall(r"\w+", idx.definition or "")
            sensitive = idx.definition is None or any(is_sensitive_column(w) for w in used)
            for s in idx.stats:
                if sensitive and _strip(s):
                    add(f"{table.schema}.{idx.name}.{s.attname}")
    if columns:
        shown = ", ".join(columns[:10]) + (f" (+{len(columns) - 10})" if len(columns) > 10 else "")
        snapshot.notes.append(Note(
            "STATS_AUTO_REDACTED",
            msg(f"Adı hassas veri çağrıştıran {len(columns)} kolonun örnek değerleri otomatik çıkarıldı: {shown}. "
                "Bu kolonlardaki koşullar için tahminler canlıdan farklı olabilir; kapatmak için "
                "--no-auto-redact.",
                f"The sampled values of {len(columns)} column(s) whose names suggest sensitive data were removed "
                f"automatically: {shown}. Estimates for conditions on these columns may differ from production; "
                "turn this off with --no-auto-redact."),
            Severity.INFO,
        ))
    return columns
