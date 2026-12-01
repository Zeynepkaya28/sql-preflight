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
