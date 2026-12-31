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
  wait for every older transaction in the database, conflicting or not. They are recognized from
  the parse tree, not from the text (a comment or a table name saying CONCURRENTLY does not count).
* Prepared transactions (``PREPARE TRANSACTION``) keep their locks until someone commits or rolls
  them back; their ``pg_locks`` rows have no ``pid`` (NULL). They are matched through
  ``pg_prepared_xacts`` and always count as blockers: they never end on their own.
  https://www.postgresql.org/docs/18/view-pg-prepared-xacts.html
* Which partitions a query locks depends on partition pruning, which is not worked out: a session that holds any partition
  the query may reach counts, and the note PARTITION_MAY_BE_PRUNED says so.
* A statement whose locks are not all known (a DO block, a volatile function, a CASCADE, ...) makes the verdict
  ``unknown``: "go" would claim something that was not checked. ``allow_unknown`` (``--allow-unknown``) is for
  someone who has looked at those statements; they are still listed.
* Sessions running a statement right now are counted: the duration estimates do not include other load.
  This does not change the verdict; what is usual on this server is not known.
"""

from __future__ import annotations

from preflight.i18n import msg

import statistics
import time
from dataclasses import dataclass, field, replace

import psycopg

from preflight.analyzers.lock_catalog import LockMode, conflicts
from preflight.analyzers.locks import TableLock
from preflight.analyzers.pipeline import ScriptAnalysis
from preflight.common import Note, Severity
from preflight.metadata.role import ACTIVITY_FUNCTION, STATS_SCHEMA
from preflight.scoring import RiskThresholds

_PG_LOCK_MODES = {
    "AccessShareLock": LockMode.ACCESS_SHARE, "RowShareLock": LockMode.ROW_SHARE,
    "RowExclusiveLock": LockMode.ROW_EXCLUSIVE, "ShareUpdateExclusiveLock": LockMode.SHARE_UPDATE_EXCLUSIVE,
    "ShareLock": LockMode.SHARE, "ShareRowExclusiveLock": LockMode.SHARE_ROW_EXCLUSIVE,
    "ExclusiveLock": LockMode.EXCLUSIVE, "AccessExclusiveLock": LockMode.ACCESS_EXCLUSIVE,
}
_LOCKS_SQL = """
SELECT l.pid, l.mode, l.granted, n.nspname || '.' || c.relname AS rel,
       -- a prepared transaction's locks share one virtualtransaction with the ExclusiveLock on its
       -- own transaction id, which is pg_prepared_xacts.transaction (checked on PostgreSQL 18)
       CASE WHEN l.pid IS NULL THEN (SELECT p.gid FROM pg_locks x
                                     JOIN pg_prepared_xacts p ON p.transaction = x.transactionid
                                     WHERE x.locktype = 'transactionid' AND x.pid IS NULL
                                       AND x.virtualtransaction = l.virtualtransaction
                                     LIMIT 1) END AS gid,
       l.virtualtransaction
FROM pg_locks l
JOIN pg_class c ON c.oid = l.relation
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE l.locktype = 'relation'
  AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
  AND l.pid IS DISTINCT FROM pg_backend_pid()   -- prepared transactions have pid NULL
  AND n.nspname || '.' || c.relname = ANY(%s)
"""
_PREPARED_SQL = """
SELECT gid, owner, extract(epoch FROM now() - prepared)::float8 AS age
FROM pg_prepared_xacts WHERE database = current_database()
"""
_ACTIVITY_SQL = """
SELECT pid, usename, application_name, state, backend_type,
       extract(epoch FROM now() - xact_start)::float8 AS xact_age
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid()
"""


@dataclass
class Session:
    pid: int
    usename: str | None = None
    application_name: str | None = None
    state: str | None = None
    xact_age: float | None = None
    backend_type: str | None = None


@dataclass
class PreparedXact:
    gid: str
    owner: str | None
    age: float | None


@dataclass
class Blocker:
    pid: int | None               # None: a prepared transaction (see ``prepared``)
    table: str
    held_mode: str
    needed_mode: str
    granted: bool                 # False: already waiting in the lock queue itself
    seen_in_samples: int
    session: Session | None = None
    prepared: str | None = None   # gid of the prepared transaction holding the lock
    may_be_pruned: bool = False   # a partition that the migration's query may not reach (TableLock.may_be_pruned)


@dataclass
class UncheckedStatement:
    """A statement that may take locks the gate does not know."""

    index: int
    statement_type: str
    reason: str


@dataclass
class GateReport:
    verdict: str                  # go | wait | unknown (no blocker found, but not every lock is known)
    needed: dict[str, str] = field(default_factory=dict)       # table -> strongest mode the migration takes
    blockers: list[Blocker] = field(default_factory=list)
    old_transactions: list[Session] = field(default_factory=list)  # for CONCURRENTLY statements
    prepared: list[PreparedXact] = field(default_factory=list)      # prepared transactions in this database
    sampled_seconds: float = 0.0
    activity_source: str | None = None
    active_sessions: int | None = None      # running a statement in this database (median of the samples)
    notes: list[Note] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)
    unchecked: list[UncheckedStatement] = field(default_factory=list)


def waits_for_older_transactions(analysis: ScriptAnalysis) -> bool:
    """Statements that wait for every older transaction in the database, from the parse tree."""
    for sa in analysis.statements:
        ddl = sa.statement.ddl
        if ddl is None:
            continue
        if ddl.operation == "CREATE INDEX" or ddl.operation.startswith("REINDEX"):
            if ddl.options.get("concurrent"):
                return True
        if any(s.raw_type == "AT_DetachPartition" and s.details.get("concurrent") for s in ddl.subcommands):
            return True
    return False


def _counts(lock: TableLock) -> bool:
    """A lock that is perhaps not taken, such as that of a foreign key check, counts when it is one that ordinary writes
    wait for: a trigger that runs TRUNCATE."""
    return not lock.conditional or lock.level >= int(LockMode.SHARE_UPDATE_EXCLUSIVE)


def needed_locks(analysis: ScriptAnalysis) -> dict[str, LockMode]:
    out: dict[str, LockMode] = {}
    for sa in analysis.statements:
        if sa.locks is None:
            continue
        for lock in sa.locks.tables:
            if not _counts(lock):
                continue
            mode = LockMode(lock.level)
            if lock.table not in out or mode > out[lock.table]:
                out[lock.table] = mode
    return out


def prunable_partitions(analysis: ScriptAnalysis) -> set[str]:
    """The partitions that are only locked if partition pruning does not leave them out."""
    locks = [lock for sa in analysis.statements if sa.locks is not None for lock in sa.locks.tables if _counts(lock)]
    return {lock.table for lock in locks if lock.may_be_pruned} - {lock.table for lock in locks if not lock.may_be_pruned}


def unchecked_statements(analysis: ScriptAnalysis) -> list[UncheckedStatement]:
    return [UncheckedStatement(sa.statement.index, sa.statement.statement_type, reason)
            for sa in analysis.statements if sa.locks is not None for reason in sa.locks.locks_unknown]


def failing_statements(analysis: ScriptAnalysis) -> list[int]:
    """The statements that PostgreSQL refuses with the schema of the snapshot (analyzers/refused.py)."""
    return [sa.statement.index for sa in analysis.statements if sa.locks is not None and any(n.severity == Severity.ERROR for n in sa.locks.notes)]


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
    return {r[0]: Session(r[0], r[1], r[2], r[3], r[5], r[4]) for r in rows}, source


def check_gate(conn: psycopg.Connection, analysis: ScriptAnalysis, *, samples: int = 3,
               interval: float = 1.0, lock_timeout_s: float = 2.0, old_xact_s: float = 60.0,
               busy_sessions: float = RiskThresholds.busy_sessions_yellow, allow_unknown: bool = False) -> GateReport:
    needed = needed_locks(analysis)
    report = GateReport(verdict="go", needed={t: m.label for t, m in needed.items()}, unchecked=unchecked_statements(analysis))
    concurrent = waits_for_older_transactions(analysis)
    tables = sorted(needed)
    seen: dict[tuple[int | None, str, str, bool, str | None], int] = {}
    # When a transaction was first and last seen with the lock, by the clock of this computer: the age that the server gives
    # is too small, even negative, when its clock is set back (measured in a container under load). virtualtransaction is
    # another one for each transaction of a session: https://www.postgresql.org/docs/18/view-pg-locks.html
    spans: dict[tuple, tuple[float, float]] = {}
    active: list[int] = []
    started = time.monotonic()
    for i in range(max(1, samples)):
        if i:
            time.sleep(interval)
        asked = time.monotonic()
        for pid, mode, granted, rel, gid, transaction in conn.execute(_LOCKS_SQL, (tables,)).fetchall():
            held = _PG_LOCK_MODES.get(mode)
            if held is None or not conflicts(needed[rel], held):
                continue
            key = (pid, rel, mode, granted, gid)
            seen[key] = seen.get(key, 0) + 1
            spans[key, transaction] = (spans.get((key, transaction), (asked, asked))[0], asked)
        sessions, report.activity_source = _activity(conn)
        active.append(sum(s.state == "active" and s.backend_type == "client backend" for s in sessions.values()))
    report.sampled_seconds = time.monotonic() - started
    if report.activity_source:
        report.active_sessions = int(statistics.median(active))
    report.prepared = [PreparedXact(*row) for row in conn.execute(_PREPARED_SQL).fetchall()]

    watched: dict[tuple, float] = {}
    for (key, _), (first, last) in spans.items():
        watched[key] = max(watched.get(key, 0.0), last - first)
    prunable = prunable_partitions(analysis)
    for (pid, rel, mode, granted, gid), count in sorted(seen.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1:3])):
        if pid is None:   # prepared transaction: holds the lock until someone ends it
            report.blockers.append(Blocker(None, rel, _PG_LOCK_MODES[mode].label, needed[rel].label, granted,
                                           count, None, gid or "?", rel in prunable))
            continue
        session = sessions.get(pid)
        age = session.xact_age if session and report.activity_source else None
        if session and age is not None and age < (held_for := watched[pid, rel, mode, granted, gid]):
            age = held_for
            session = replace(session, xact_age=age)
        persistent = count == max(1, samples)
        long_enough = age is not None and age >= lock_timeout_s
        if long_enough or (age is None and persistent) or not granted:
            report.blockers.append(Blocker(pid, rel, _PG_LOCK_MODES[mode].label, needed[rel].label, granted, count,
                                           session if report.activity_source else None, None, rel in prunable))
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
    if pruned := sorted({b.table for b in report.blockers if b.may_be_pruned}):
        report.notes.append(Note(
            "PARTITION_MAY_BE_PRUNED",
            msg(f"{', '.join(pruned)}: bölümlenmiş bir tablonun bölümü. İfadenin WHERE koşulu ya da eklediği satırlar ona ulaşmıyorsa kilitlenmez ve "
                "bu bir engel değildir; hangi bölümlerin kalacağı burada hesaplanmaz.",
                f"{', '.join(pruned)}: a partition of a partitioned table. If the statement's WHERE clause rules it out, or no inserted row "
                "goes there, it is not locked and this is no blocker; which partitions remain is not worked out here."),
            Severity.INFO))
    if failing := failing_statements(analysis):
        numbers = ", ".join(f"#{i}" for i in failing)
        report.notes.append(Note(
            "STATEMENTS_FAIL",
            msg(f"Rapora göre şu ifadeler hata verir: {numbers}. Yeniden denemek bunu değiştirmez; nedenleri 'preflight analyze' raporundadır.",
                f"According to the report these statements fail: {numbers}. Trying again does not change that; the 'preflight analyze' report gives the reasons."),
            Severity.WARNING))
    if report.prepared:
        names = ", ".join(f"'{p.gid}' ({p.age:,.0f} s)" if p.age is not None else f"'{p.gid}'" for p in report.prepared)
        report.notes.append(Note(
            "PREPARED_TRANSACTIONS",
            msg(f"Veritabanında bekleyen prepared transaction var: {names}. Kilitlerini COMMIT PREPARED / "
                "ROLLBACK PREPARED yapılana kadar tutarlar ve CONCURRENTLY işlemleri onları da bekler.",
                f"There are pending prepared transactions in the database: {names}. They hold their locks until "
                "COMMIT PREPARED / ROLLBACK PREPARED, and CONCURRENTLY operations wait for them too."),
            Severity.WARNING))
    if report.active_sessions is not None and report.active_sessions >= busy_sessions:
        n = report.active_sessions
        report.notes.append(Note(
            "SERVER_BUSY",
            msg(f"Şu anda bu veritabanında {n} oturum ifade çalıştırıyor. Süre tahminleri diğer yükü hesaba katmaz: "
                "benchmark'ta 16 CPU'da 8 istemci ifadeleri medyan 1,2 kat, 32 istemci 1,6 kat (en çok 2,9 kat) "
                "yavaşlattı. Kilit de o kadar uzun tutulur; daha sakin bir an seçebilirsiniz.",
                f"{n} sessions are running a statement in this database now. Duration estimates do not include other "
                "load: in the benchmark, on 16 CPUs, 8 clients made statements a median 1.2x slower and 32 clients "
                "1.6x (at most 2.9x). The lock is held that much longer too; consider a quieter moment."),
            Severity.WARNING))
    if report.activity_source is None:
        report.notes.append(Note(
            "ACTIVITY_HIDDEN",
            msg(f"Oturumların transaction yaşı görünmüyor; {report.sampled_seconds:.0f} sn boyunca her örnekte "
            "çakışan kilidi tutan oturumlar engel sayıldı. Sunucunun ne kadar meşgul olduğu da bilinmiyor. İkisini de görmek için 'setup-role --activity'.", f"Transaction ages of sessions are not visible; sessions holding a conflicting lock in every sample "
f"over {report.sampled_seconds:.0f} s were counted as blockers. How busy the server is is not known either. Use 'setup-role --activity' to see both."),
            Severity.INFO))

    if report.blockers or report.old_transactions or (concurrent and report.prepared):
        report.verdict = "wait"
    elif report.unchecked and not allow_unknown:
        report.verdict = "unknown"
    report.advice.append(
        msg(f"Migration'ı 'SET lock_timeout = '{lock_timeout_s:g}s';' ile ve hata durumunda birkaç kez yeniden "
        "deneyerek çalıştırın: kilit alınamazsa sorgular kuyrukta beklemez, migration hata verip geri çekilir.", f"Run the migration with 'SET lock_timeout = '{lock_timeout_s:g}s';' and retry a few times on failure: "
"if the lock cannot be taken, queries do not queue up behind it; the migration fails and backs off."))
    if report.verdict == "wait":
        report.advice.append(
            msg("Engelleyen transaction'lar bitene kadar bekleyin ya da sahipleriyle görüşün; uzun süredir "
            "'idle in transaction' olan oturumlar genellikle unutulmuş bağlantılardır.", "Wait until the blocking transactions finish, or talk to their owners; sessions that have been "
"'idle in transaction' for a long time are usually forgotten connections."))
    if report.verdict == "unknown":
        report.advice.append(
            msg("Bu ifadelerin hangi tabloları kilitlediğine kendiniz bakın. Uygunsa '--allow-unknown' ile yeniden çalıştırın: "
                "bilinen kilitler yine denetlenir, bu ifadeler yine listelenir.",
                "Check yourself which tables these statements lock. If that is fine, run again with '--allow-unknown': the known "
                "locks are still checked and these statements are still listed."))
    return report
