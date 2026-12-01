"""Rough disk and WAL volume of a statement: what operations teams run out of during migrations.

* A table rewrite writes a complete new copy (table + indexes) next to the old one; the old
  files are removed only at COMMIT, so the extra disk need is about the table's total size.
  With ``wal_level`` replica or logical the new copy is also written to WAL
  (https://www.postgresql.org/docs/18/runtime-config-wal.html#GUC-WAL-LEVEL).
* An index build writes the new index once to disk and, again, to WAL.
* UPDATE writes a new version of every row (the old one stays until VACUUM: table bloat);
  DELETE only marks rows; both write WAL per row.
* WAL beyond ``max_wal_size`` forces extra checkpoints, and replicas must replay all of it.

These are order-of-magnitude estimates (full-page images, TOAST and fillfactor are not
modelled); the report says so.
"""

from __future__ import annotations

from preflight.i18n import msg

from dataclasses import dataclass

from pglast import ast, parse_sql

from preflight.analyzers.lock_catalog import Work
from preflight.metadata.models import Snapshot, Table

_TUPLE_OVERHEAD = 24 + 4          # heap tuple header + line pointer
_WAL_RECORD_OVERHEAD = 50         # per-row WAL record header (approximate)
_BTREE_FILL = 0.9
_INDEX_ENTRY_OVERHEAD = 8 + 6     # index tuple header + heap TID


@dataclass
class ResourceEstimate:
    disk_bytes: float | None          # extra disk needed while the statement runs (until COMMIT)
    wal_bytes: float | None
    basis: str
    max_wal_size_bytes: float | None = None


def _row_width(table: Table) -> float | None:
    widths = [s.avg_width for s in table.stats if not s.inherited and s.avg_width]
    if widths:
        return sum(widths) + _TUPLE_OVERHEAD
    if table.size_bytes and table.reltuples > 0:
        return table.size_bytes / table.reltuples
    return None


def _setting_bytes(snapshot: Snapshot, name: str) -> float | None:
    info = snapshot.settings.get(name)
    if not info:
        return None
    try:
        value = float(info["setting"])
    except (TypeError, ValueError):
        return None
    unit = (info.get("unit") or "").strip()
    factors = {"B": 1, "kB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "8kB": 8192, "16MB": 16 * 1024 ** 2}
    return value * factors.get(unit, 1)


def _wal_logged(snapshot: Snapshot) -> bool:
    level = (snapshot.settings.get("wal_level") or {}).get("setting")
    return level != "minimal"   # unknown counts as logged (the safe side)


def _index_columns(sql: str) -> list[str] | None:
    try:
        node = parse_sql(sql)[0].stmt
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(node, ast.IndexStmt):
        return None
    cols = [p.name for p in node.indexParams or () if isinstance(p, ast.IndexElem)]
    return cols if all(cols) else None


def estimate_resources(snapshot: Snapshot | None, table: Table | None, work: Work, sql: str,
                       rows: float | None, operation: str | None) -> ResourceEstimate | None:
    if snapshot is None or table is None:
        return None
    logged = _wal_logged(snapshot)
    max_wal = _setting_bytes(snapshot, "max_wal_size")
    if work is Work.REWRITE:
        size = table.total_size_bytes or table.size_bytes
        if not size:
            return None
        return ResourceEstimate(size, size if logged else 0.0,
                                msg("tablo ve indeksleri yeni dosyalara baştan yazılır; eski kopya COMMIT'e kadar durur", "the table and its indexes are written to new files from scratch; the old copy stays until COMMIT"),
                                max_wal)
    if work is Work.INDEX_BUILD:
        cols = _index_columns(sql)
        widths = {s.attname: s.avg_width for s in table.stats if not s.inherited and s.avg_width}
        if cols is None or table.reltuples <= 0:
            return None
        entry = _INDEX_ENTRY_OVERHEAD + sum(widths.get(c, 8) for c in cols)
        size = table.reltuples * entry / _BTREE_FILL
        return ResourceEstimate(size, size if logged else 0.0,
                                msg(f"~{table.reltuples:,.0f} giriş × ~{entry} bayt (B-tree, %90 doluluk)", f"~{table.reltuples:,.0f} entries × ~{entry} bytes (B-tree, 90% fill)"), max_wal)
    if work is Work.ROWS and rows and operation in {"UPDATE", "DELETE"}:
        width = _row_width(table)
        if width is None:
            return None
        if operation == "UPDATE":
            return ResourceEstimate(rows * width, rows * (width + _WAL_RECORD_OVERHEAD) if logged else 0.0,
                                    msg(f"{rows:,.0f} satırın her biri için yeni sürüm (~{width:.0f} bayt); eski "
                                    "sürümler VACUUM'a kadar yer kaplar", f"a new version of each of the {rows:,.0f} rows (~{width:.0f} bytes); old versions "
"take up space until VACUUM"), max_wal)
        return ResourceEstimate(0.0, rows * _WAL_RECORD_OVERHEAD if logged else 0.0,
                                msg(f"{rows:,.0f} satır silinir; yer VACUUM sonrası yeniden kullanılır", f"{rows:,.0f} rows are deleted; the space is reused after VACUUM"), max_wal)
    return None


def fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:,.1f} TB"
