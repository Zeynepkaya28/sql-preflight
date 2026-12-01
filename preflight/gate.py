"""Deploy-time gate: is now a good moment to run this migration?

The most common migration outage is not the migration's own work but the *lock queue*: an
ALTER TABLE waits for a long transaction that holds a conflicting lock, and every new query
on the table queues behind the ALTER. Statistics cannot predict that; only the live server
can tell, right before the deploy.

Read-only checks (https://www.postgresql.org/docs/18/view-pg-locks.html,
https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW):

* ``pg_locks`` is readable by every role. Sessions holding a lock that conflicts with a lock
  the migration needs are sampled several times; a session that holds it in every sample has
  held it for at least the sampling window.
* Transaction age, state and application come from ``preflight_stats.activity()``
  (``setup-role --activity``, no query texts) or, for privileged roles, ``pg_stat_activity``.
  Without either, ages are unknown and the report says so.
* ``CREATE INDEX CONCURRENTLY`` / ``REINDEX CONCURRENTLY`` / ``DETACH ... CONCURRENTLY`` also
  wait for every older transaction in the database, conflicting or not.
"""

from __future__ import annotations

from preflight.i18n import msg

import time
from dataclasses import dataclass, field

import psycopg

from preflight.analyzers.lock_catalog import LockMode, conflicts
from preflight.analyzers.pipeline import ScriptAnalysis
from preflight.common import Note, Severity
from preflight.metadata.role import ACTIVITY_FUNCTION, STATS_SCHEMA

_PG_LOCK_MODES = {
    "AccessShareLock": LockMode.ACCESS_SHARE, "RowShareLock": LockMode.ROW_SHARE,
    "RowExclusiveLock": LockMode.ROW_EXCLUSIVE, "ShareUpdateExclusiveLock": LockMode.SHARE_UPDATE_EXCLUSIVE,
    "ShareLock": LockMode.SHARE, "ShareRowExclusiveLock": LockMode.SHARE_ROW_EXCLUSIVE,
    "ExclusiveLock": LockMode.EXCLUSIVE, "AccessExclusiveLock": LockMode.ACCESS_EXCLUSIVE,
}
_LOCKS_SQL = """
SELECT l.pid, l.mode, l.granted, n.nspname || '.' || c.relname AS rel
FROM pg_locks l
JOIN pg_class c ON c.oid = l.relation
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE l.locktype = 'relation'
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND l.pid <> pg_backend_pid()
  AND n.nspname || '.' || c.relname = ANY(%s)
"""
_ACTIVITY_SQL = """
SELECT pid, usename, application_name, state, backend_type,
       extract(epoch FROM now() - xact_start)::float8 AS xact_age
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid()
"""
_CONCURRENT = ("CONCURRENTLY",)


@dataclass
class Session:
    pid: int
    usename: str | None = None
    application_name: str | None = None
    state: str | None = None
    xact_age: float | None = None


@dataclass
class Blocker:
    pid: int
    table: str
    held_mode: str
    needed_mode: str
    granted: bool                 # False: already waiting in the lock queue itself
    seen_in_samples: int
    session: Session | None = None


@dataclass
class GateReport:
    verdict: str                  # go | wait
    needed: dict[str, str] = field(default_factory=dict)       # table -> strongest mode the migration takes
    blockers: list[Blocker] = field(default_factory=list)
    old_transactions: list[Session] = field(default_factory=list)  # for CONCURRENTLY statements
    sampled_seconds: float = 0.0
    activity_source: str | None = None
    notes: list[Note] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)


def needed_locks(analysis: ScriptAnalysis) -> dict[str, LockMode]:
    out: dict[str, LockMode] = {}
    for sa in analysis.statements:
        if sa.locks is None:
            continue
        for lock in sa.locks.tables:
            if lock.conditional:
                continue
            mode = LockMode(lock.level)
            if lock.table not in out or mode > out[lock.table]:
                out[lock.table] = mode
    return out


def _activity(conn: psycopg.Connection) -> tuple[dict[int, Session], str | None]:
    """Sessions with transaction age; the source is None when ages are hidden from this role."""
    function = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = %s AND p.proname = 'activity' AND p.pronargs = 0 "
        "AND has_function_privilege(p.oid, 'EXECUTE') AND has_schema_privilege(n.oid, 'USAGE'))",
        (STATS_SCHEMA,)).fetchone()[0]
    if function:
        sql, source = f"SELECT * FROM {ACTIVITY_FUNCTION}", ACTIVITY_FUNCTION
    else:
        privileged = conn.execute(
            "SELECT rolsuper OR pg_has_role(current_user, 'pg_read_all_stats', 'USAGE') "
            "FROM pg_roles WHERE rolname = current_user").fetchone()[0]
        sql, source = _ACTIVITY_SQL, ("pg_stat_activity" if privileged else None)
    rows = conn.execute(sql).fetchall()
    return {r[0]: Session(r[0], r[1], r[2], r[3], r[5]) for r in rows}, source


def check_gate(conn: psycopg.Connection, analysis: ScriptAnalysis, *, samples: int = 3,
               interval: float = 1.0, lock_timeout_s: float = 2.0, old_xact_s: float = 60.0) -> GateReport:
    needed = needed_locks(analysis)
    report = GateReport(verdict="go", needed={t: m.label for t, m in needed.items()})
    concurrent = any(any(k in sa.statement.sql.upper() for k in _CONCURRENT) for sa in analysis.statements)
    tables = sorted(needed)
    seen: dict[tuple[int, str, str, bool], int] = {}
    started = time.monotonic()
    for i in range(max(1, samples)):
        if i:
            time.sleep(interval)
        for pid, mode, granted, rel in conn.execute(_LOCKS_SQL, (tables,)).fetchall():
            held = _PG_LOCK_MODES.get(mode)
            if held is None or not conflicts(needed[rel], held):
                continue
            key = (pid, rel, mode, granted)
            seen[key] = seen.get(key, 0) + 1
    report.sampled_seconds = time.monotonic() - started
    sessions, report.activity_source = _activity(conn)

    for (pid, rel, mode, granted), count in sorted(seen.items()):
        session = sessions.get(pid)
        age = session.xact_age if session and report.activity_source else None
        persistent = count == max(1, samples)
        long_enough = age is not None and age >= lock_timeout_s
        if long_enough or (age is None and persistent) or not granted:
            report.blockers.append(Blocker(pid, rel, _PG_LOCK_MODES[mode].label, needed[rel].label, granted, count,
                                           session if report.activity_source else None))
    if concurrent and report.activity_source:
        report.old_transactions = sorted(
            (s for s in sessions.values() if s.xact_age is not None and s.xact_age >= old_xact_s),
            key=lambda s: -(s.xact_age or 0))
    elif concurrent:
        report.notes.append(Note(
            "OLD_TRANSACTIONS_UNKNOWN",
            msg("CONCURRENTLY işlemleri veritabanındaki tüm eski transaction'ları bekler; transaction yaşları "
            "görünmediği için kontrol edilemedi ('setup-role --activity').", "CONCURRENTLY operations wait for every older transaction in the database; transaction ages are "
"not visible, so this could not be checked ('setup-role --activity')."), Severity.WARNING))
    if report.activity_source is None:
        report.notes.append(Note(
            "ACTIVITY_HIDDEN",
            msg(f"Oturumların transaction yaşı görünmüyor; {report.sampled_seconds:.0f} sn boyunca her örnekte "
            "çakışan kilidi tutan oturumlar engel sayıldı. Yaşları görmek için 'setup-role --activity'.", f"Transaction ages of sessions are not visible; sessions holding a conflicting lock in every sample "
f"over {report.sampled_seconds:.0f} s were counted as blockers. Use 'setup-role --activity' to see the ages."),
            Severity.INFO))

    if report.blockers or report.old_transactions:
        report.verdict = "wait"
    report.advice.append(
        msg(f"Migration'ı 'SET lock_timeout = '{lock_timeout_s:g}s';' ile ve hata durumunda birkaç kez yeniden "
        "deneyerek çalıştırın: kilit alınamazsa sorgular kuyrukta beklemez, migration hata verip geri çekilir.", f"Run the migration with 'SET lock_timeout = '{lock_timeout_s:g}s';' and retry a few times on failure: "
"if the lock cannot be taken, queries do not queue up behind it; the migration fails and backs off."))
    if report.verdict == "wait":
        report.advice.append(
            msg("Engelleyen transaction'lar bitene kadar bekleyin ya da sahipleriyle görüşün; uzun süredir "
            "'idle in transaction' olan oturumlar genellikle unutulmuş bağlantılardır.", "Wait until the blocking transactions finish, or talk to their owners; sessions that have been "
"'idle in transaction' for a long time are usually forgotten connections."))
    return report
