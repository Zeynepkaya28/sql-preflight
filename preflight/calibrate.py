"""Suggest ``[throughput]`` values from the production server's own history.

pg_stat_statements also tracks utility statements (``pg_stat_statements.track_utility``, on by
default; https://www.postgresql.org/docs/18/pgstatstatements.html). Past ``CREATE INDEX`` /
``ALTER TABLE`` runs give MB/s for the work they did (classified with the same rules as the lock
analysis), and large ``UPDATE`` / ``DELETE`` statements give rows/s (``rows`` column).

* ``min_exec_time`` is used for DDL: the mean includes time spent waiting for the lock.
* Table sizes are today's, not those at the time of the run; the report says so.
* ``CONCURRENTLY`` statements are skipped: they wait for other transactions by design.
* Query texts are parsed in memory and never printed or stored; only table names and numbers are.
* The suggestion is the median rate times a safety factor (0.5 by default), like the benchmark.
"""

from __future__ import annotations

from preflight.i18n import msg, count

import statistics
from dataclasses import dataclass, field

import psycopg

from preflight.analyzers.lock_catalog import DEFAULT_THROUGHPUT, Work
from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.resolver import Resolver
from preflight.common import Note, Severity
from preflight.metadata.models import Snapshot
from preflight.metadata.role import DURATIONS_FUNCTION, STATS_SCHEMA

SAFETY_FACTOR = 0.5
MIN_AUTO_SAMPLES = 3       # a snapshot applies a measured speed on its own only with this many samples
MIN_TABLE_MB = 10.0
MIN_ROWS_PER_CALL = 1000
_HIDDEN = "<insufficient privilege>"
_FIELDS = {Work.SCAN: "scan_mb_per_s", Work.INDEX_BUILD: "index_build_mb_per_s", Work.REWRITE: "rewrite_mb_per_s"}

_SQL = r"""
SELECT s.query, s.calls, s.rows, s.min_exec_time, s.mean_exec_time
FROM {schema}.pg_stat_statements s
WHERE s.toplevel AND s.calls > 0
  AND s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
  -- only statements that can give a sample (or show that texts are hidden), so taking a
  -- snapshot does not parse the whole workload
  AND (s.query = '<insufficient privilege>'
       OR s.query ~* '^\s*(update|delete|with|create|alter|vacuum|cluster|reindex|refresh)\M')
"""


@dataclass
class Sample:
    field: str              # [throughput] key
    table: str
    amount: float           # MB, or rows per call
    seconds: float
    rate: float
    calls: int


@dataclass
class CalibrationReport:
    samples: list[Sample] = field(default_factory=list)
    suggested: dict[str, float] = field(default_factory=dict)
    # the median rate itself (suggested = median * safety_factor): the typical speed
    medians: dict[str, float] = field(default_factory=dict)
    defaults: dict[str, float] = field(default_factory=dict)
    safety_factor: float = SAFETY_FACTOR
    notes: list[Note] = field(default_factory=list)

    def toml(self) -> str:
        lines = ["[throughput]"]
        for key, value in self.suggested.items():
            n = sum(1 for s in self.samples if s.field == key)
            lines.append(msg(f"{key} = {value:.0f}   # {n} örnek, medyanın %{self.safety_factor * 100:.0f}'i", f"{key} = {value:.0f}   # {n} samples, {self.safety_factor * 100:.0f}% of the median"))
        return "\n".join(lines)


def _durations_function(conn: psycopg.Connection) -> bool:
    """Whether the least-privilege role's preflight_stats.durations() (setup-role --workload) can be used."""
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s AND p.proname = 'durations' AND p.pronargs = 0
              AND has_function_privilege(p.oid, 'EXECUTE') AND has_schema_privilege(n.oid, 'USAGE'))
        """, (STATS_SCHEMA,)).fetchone()
    return bool(row[0])


def _rows(conn: psycopg.Connection) -> list[tuple] | None:
    row = conn.execute("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                       "WHERE e.extname = 'pg_stat_statements'").fetchone()
    if row is None:
        return None
    if _durations_function(conn):
        return conn.execute(f"SELECT * FROM {DURATIONS_FUNCTION}").fetchall()
    schema = '"' + row[0].replace('"', '""') + '"'
    return conn.execute(_SQL.format(schema=schema)).fetchall()


def _normalized(query: str) -> str:
    return " ".join(query.split()).rstrip(";").lower()


def calibrate(conn: psycopg.Connection, snapshot: Snapshot, safety_factor: float = SAFETY_FACTOR,
              min_table_mb: float = MIN_TABLE_MB, exclude: set[str] | None = None) -> CalibrationReport:
    """``exclude``: query texts whose past runs are left out (compared ignoring case and spacing). The
    benchmark predicts each statement from the history of all the others (leave-one-out)."""
    excluded = {_normalized(q) for q in exclude or ()}
    report = CalibrationReport(safety_factor=safety_factor, defaults={
        "scan_mb_per_s": DEFAULT_THROUGHPUT.scan_mb_per_s,
        "index_build_mb_per_s": DEFAULT_THROUGHPUT.index_build_mb_per_s,
        "index_key_mb_per_s": DEFAULT_THROUGHPUT.index_key_mb_per_s,
        "gin_mb_per_s": DEFAULT_THROUGHPUT.gin_mb_per_s,
        "rewrite_mb_per_s": DEFAULT_THROUGHPUT.rewrite_mb_per_s,
        "dml_rows_per_s": DEFAULT_THROUGHPUT.dml_rows_per_s,
    })
    try:
        rows = _rows(conn)
    except psycopg.Error as exc:
        report.notes.append(Note("WORKLOAD_UNAVAILABLE", msg(f"pg_stat_statements okunamadı: {str(exc).splitlines()[0]}", f"Could not read pg_stat_statements: {str(exc).splitlines()[0]}"),
                                 Severity.WARNING))
        return report
    if rows is None:
        report.notes.append(Note("WORKLOAD_UNAVAILABLE", msg("pg_stat_statements kurulu değil; kalibrasyon yapılamaz.", "pg_stat_statements is not installed; calibration is not possible."),
                                 Severity.WARNING))
        return report
    resolver = Resolver(snapshot)
    hidden = small = concurrent = 0
    for query, calls, total_rows, min_ms, mean_ms in rows:
        if excluded and _normalized(query) in excluded:
            continue
        if query == _HIDDEN:
            hidden += 1
            continue
        try:
            analysis = analyze_script(query, snapshot)
        except Exception:  # noqa: BLE001 - unparsable entries simply do not count
            continue
        if not analysis.parse.ok or len(analysis.statements) != 1:
            continue
        sa = analysis.statements[0]
        stmt = sa.statement
        if stmt.statement_type in {"UPDATE", "DELETE"}:
            per_call = total_rows / calls
            if per_call >= MIN_ROWS_PER_CALL and mean_ms > 0:
                table = stmt.tables_written[0] if stmt.tables_written else None
                report.samples.append(Sample("dml_rows_per_s", resolver.qualified(table) if table else "?",
                                             per_call, mean_ms / 1000, per_call / (mean_ms / 1000), calls))
            continue
        if "CONCURRENTLY" in query.upper():
            concurrent += 1
            continue
        if sa.locks is None or sa.locks.duration is None or stmt.ddl is None or stmt.ddl.target_table is None:
            continue
        if sa.locks.duration.verifies_foreign_key:
            continue    # the join with the other table is in the time (5 million rows: 15x a scan's)
        work = Work(sa.locks.duration.work)
        key = _FIELDS.get(work)
        table = resolver.table(stmt.ddl.target_table)
        if key is None or table is None or min_ms <= 0:
            continue
        size = (table.total_size_bytes if work is Work.REWRITE and table.total_size_bytes else table.size_bytes) or 0
        mb = size / 1024 / 1024
        if mb < min_table_mb:
            small += 1
            continue
        if work is Work.INDEX_BUILD and sa.locks.duration.work_mb:
            # B-tree and GIN: the MB of entries / values the model divides (locks._index_duration), over the
            # whole run. The table scan is in the time too, so the speed comes out low: on the safe side,
            # as the duration adds the scan again. One index per statement only (REINDEX TABLE: several).
            if len(sa.locks.duration.work_mb) != 1:
                continue
            key, mb = sa.locks.duration.work_mb[0]
            if key == "scan_mb_per_s":
                # BRIN reads the table faster than a scan that checks every row (flight delays: 3,300 MB/s
                # against 2,100 for a CHECK): as a scan sample it made later scan figures too low
                continue
        report.samples.append(Sample(key, table.qualified, mb, min_ms / 1000, mb / (min_ms / 1000), calls))

    for key in report.defaults:
        rates = [s.rate for s in report.samples if s.field == key]
        if rates:
            report.medians[key] = statistics.median(rates)
            report.suggested[key] = report.medians[key] * safety_factor
    if hidden:
        report.notes.append(Note(
            "WORKLOAD_HIDDEN", msg(f"{hidden} girdinin sorgu metni yetki nedeniyle görünmüyor. En az yetkili rol için "
            "'preflight setup-role --workload' betiğini (yeniden) çalıştırın; ya da superuser veya pg_read_all_stats "
            "üyesi bir rol kullanın.",
            f"The query text of {count(hidden, 'entry', 'entries')} is hidden from this role. For the least-privilege "
            "role, (re)run the 'preflight setup-role --workload' script; or use a superuser or a member of "
            "pg_read_all_stats."), Severity.WARNING))
    if small:
        report.notes.append(Note("SMALL_TABLES_SKIPPED", msg(f"{small} ifade {min_table_mb:g} MB'tan küçük tablolarda "
                                 "çalıştığı için sayılmadı (sabit maliyetler hızı bozar).", f"{count(small, 'statement')} not counted: {'it' if small == 1 else 'they'} ran on tables smaller than {min_table_mb:g} MB "
"(fixed costs distort the rate)."), Severity.INFO))
    if concurrent:
        report.notes.append(Note("CONCURRENTLY_SKIPPED", msg(f"{concurrent} CONCURRENTLY ifadesi sayılmadı: diğer "
                                 "transaction'ları beklediği için süresi işi yansıtmaz.", f"{count(concurrent, 'CONCURRENTLY statement')} not counted: such statements wait for other transactions, so "
"their duration does not reflect the work."), Severity.INFO))
    report.notes.append(Note(
        "CURRENT_SIZES", msg("Hızlar tabloların bugünkü boyutuyla hesaplandı; ifade çalıştığında tablo daha küçük "
        "idiyse gerçek hız daha düşüktür.", "Rates were computed with today's table sizes; if a table was smaller when the statement ran, "
"the real rate is lower."), Severity.INFO))
    missing = [k for k in report.defaults if k not in report.suggested]
    if missing:
        report.notes.append(Note("NO_SAMPLES", msg(f"Örnek bulunamadı, varsayılan kalır: {', '.join(missing)}.", f"No samples found, the default stays: {', '.join(missing)}."),
                                 Severity.INFO))
    return report
