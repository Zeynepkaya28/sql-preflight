"""Per-table query rates from pg_stat_statements, for estimating how many queries a lock blocks.

https://www.postgresql.org/docs/18/pgstatstatements.html

* ``calls`` and ``total_exec_time`` accumulate since ``stats_since`` (PostgreSQL 17+), so
  ``calls / (now() - stats_since)`` is the entry's average rate. Peaks are higher.
* Only top-level statements are counted (``toplevel``), so a query inside a function is not
  counted twice.
* Query texts are normalized (constants replaced by ``$n``), but they may still contain
  comments and, for some statements, literals. They are parsed **in memory** to find the
  tables each statement touches and are **never stored** in the snapshot; only per-table
  numbers are.
* Without privileges, other users' texts read ``<insufficient privilege>``; those entries
  cannot be attributed to a table and the snapshot says so (WORKLOAD_HIDDEN).
"""

from __future__ import annotations

from preflight.i18n import msg, count

from dataclasses import dataclass

import psycopg

from preflight.common import Note, Severity
from preflight.metadata.models import Table, TableWorkload
from preflight.metadata.role import STATS_SCHEMA, STATEMENTS_FUNCTION

_DML = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"}
_HIDDEN = "<insufficient privilege>"
_SHORT_WINDOW_S = 3600

_VIEW_SQL = """
SELECT s.query, s.calls, s.total_exec_time, extract(epoch FROM now() - s.stats_since)::float8 AS age
FROM {schema}.pg_stat_statements s
WHERE s.toplevel AND s.calls > 0
  AND s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
"""


@dataclass
class _Acc:
    read_rate: float = 0.0
    write_rate: float = 0.0
    read_calls: float = 0.0
    read_ms: float = 0.0
    write_calls: float = 0.0
    write_ms: float = 0.0
    window: float | None = None
    entries: int = 0


def _function_available(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s AND p.proname = 'statements' AND p.pronargs = 0
              AND has_function_privilege(p.oid, 'EXECUTE') AND has_schema_privilege(n.oid, 'USAGE'))
        """, (STATS_SCHEMA,)).fetchone()
    return bool(row[0])


def _extension_schema(conn: psycopg.Connection) -> str | None:
    row = conn.execute(
        "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'pg_stat_statements'").fetchone()
    return row[0] if row else None


def _fetch(conn: psycopg.Connection) -> tuple[list[tuple], str | None, Note | None]:
    """Rows (query, calls, total_exec_time_ms, age_s), the source used, or a note why not."""
    try:
        if _function_available(conn):
            return conn.execute(f"SELECT * FROM {STATEMENTS_FUNCTION}").fetchall(), STATEMENTS_FUNCTION, None
        schema = _extension_schema(conn)
        if schema is None:
            return [], None, Note(
                "WORKLOAD_UNAVAILABLE",
                msg("pg_stat_statements kurulu değil; kilitlerin kaç sorguyu bekleteceği hesaplanamaz.", "pg_stat_statements is not installed; how many queries the locks would block cannot be computed."), Severity.INFO)
        quoted = '"' + schema.replace('"', '""') + '"'
        return conn.execute(_VIEW_SQL.format(schema=quoted)).fetchall(), f"{schema}.pg_stat_statements", None
    except psycopg.Error as exc:
        return [], None, Note(
            "WORKLOAD_UNAVAILABLE",
            msg(f"pg_stat_statements okunamadı ({str(exc).splitlines()[0]}); kilitlerin kaç sorguyu "
            "bekleteceği hesaplanamaz.", f"Could not read pg_stat_statements ({str(exc).splitlines()[0]}); how many queries the locks would "
"block cannot be computed."), Severity.INFO)


def _resolver(tables: list[Table]):
    by_qualified = {t.qualified: t for t in tables}
    by_name: dict[str, list[Table]] = {}
    for t in tables:
        by_name.setdefault(t.name, []).append(t)

    def resolve(schema: str | None, name: str) -> Table | None | str:
        if schema:
            return by_qualified.get(f"{schema}.{name}")
        candidates = by_name.get(name, [])
        if len(candidates) > 1:
            return "ambiguous"
        return candidates[0] if candidates else None

    return resolve


def capture_workload(conn: psycopg.Connection, tables: list[Table]) -> list[Note]:
    """Set ``Table.workload`` from pg_stat_statements; return notes on what could not be used."""
    from preflight.parser import parse

    rows, source, note = _fetch(conn)
    if note is not None:
        return [note]
    resolve = _resolver(tables)
    acc: dict[str, _Acc] = {}
    hidden = unparsable = ambiguous = 0
    for query, calls, total_ms, age in rows:
        if query == _HIDDEN:
            hidden += 1
            continue
        if not age or age <= 0 or not calls:
            continue
        try:
            result = parse(query)
        except Exception:  # noqa: BLE001 - any parser failure just means "not attributable"
            result = None
        if result is None or not result.ok or not result.statements:
            unparsable += 1
            continue
        rate = calls / age
        for stmt in result.statements:
            if stmt.statement_type not in _DML:
                continue
            written: set[str] = set()
            for ref in stmt.tables_written:
                t = resolve(ref.schema, ref.name)
                if t == "ambiguous":
                    ambiguous += 1
                elif t is not None:
                    written.add(t.qualified)
            read: set[str] = set()
            for ref in stmt.tables_read:
                t = resolve(ref.schema, ref.name)
                if t == "ambiguous":
                    ambiguous += 1
                elif t is not None and t.qualified not in written:
                    read.add(t.qualified)
            for name, is_write in [(n, True) for n in written] + [(n, False) for n in read]:
                a = acc.setdefault(name, _Acc())
                a.entries += 1
                a.window = age if a.window is None else min(a.window, age)
                if is_write:
                    a.write_rate += rate
                    a.write_calls += calls
                    a.write_ms += total_ms
                else:
                    a.read_rate += rate
                    a.read_calls += calls
                    a.read_ms += total_ms
    by_name = {t.qualified: t for t in tables}
    for name, a in acc.items():
        by_name[name].workload = TableWorkload(
            reads_per_s=a.read_rate,
            writes_per_s=a.write_rate,
            read_mean_ms=a.read_ms / a.read_calls if a.read_calls else None,
            write_mean_ms=a.write_ms / a.write_calls if a.write_calls else None,
            observed_seconds=a.window or 0.0,
            statements=a.entries,
        )
    for t in tables:  # observed and idle: a zero rate is information too
        if t.workload is None and t.kind in {"r", "p", "m"}:
            t.workload = TableWorkload(0.0, 0.0, None, None,
                                       min((r[3] for r in rows if r[3]), default=0.0), 0)

    notes = [Note("WORKLOAD_CAPTURED",
                  msg(f"Tablo başına sorgu hızları {source} üzerinden alındı ({len(rows)} girdi). Sorgu metinleri "
                  "saklanmadı.", f"Per-table query rates were taken from {source} ({len(rows)} entries). Query texts were "
"not stored."), Severity.INFO)]
    if hidden:
        notes.append(Note(
            "WORKLOAD_HIDDEN",
            msg(f"{hidden} pg_stat_statements girdisinin sorgu metni yetki nedeniyle görünmüyor; bu sorgular "
            "sayılmadı, yük az tahmin edilir. 'preflight setup-role --workload' ile çözülür.", f"The query text of {count(hidden, 'pg_stat_statements entry', 'pg_stat_statements entries')} is hidden from this role; those queries "
"were not counted, so the load is underestimated. 'preflight setup-role --workload' fixes this."), Severity.WARNING))
    if unparsable or ambiguous:
        notes.append(Note(
            "WORKLOAD_PARTIAL",
            msg(f"{unparsable} sorgu ayrıştırılamadı, {ambiguous} tablo adı birden fazla şemada var; bunlar "
            "hiçbir tabloya sayılmadı.", f"{unparsable} queries could not be parsed, {ambiguous} table names exist in more than one schema; these "
"were not counted for any table."), Severity.INFO))
    windows = [a.window for a in acc.values() if a.window]
    if windows and min(windows) < _SHORT_WINDOW_S:
        notes.append(Note(
            "WORKLOAD_SHORT_WINDOW",
            msg("pg_stat_statements kısa süre önce sıfırlanmış; sorgu hızları kısa bir döneme dayanıyor.", "pg_stat_statements was reset recently; the query rates rest on a short period."),
            Severity.INFO))
    return notes
