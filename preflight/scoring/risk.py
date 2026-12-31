"""Turn all findings into a 🟢 / 🟡 / 🔴 risk level with written reasons.

Principles:
* Every level comes with the reasons that produced it; 🟢 also says what was checked.
* An incomplete analysis is never 🟢: unknown row counts, triggers that cannot be
  analyzed, missing snapshot etc. raise the level to at least 🟡.
* A statement that will (or will very likely) fail is 🔴.
Thresholds live in :class:`RiskThresholds` so CI can tune them (phase 5).
"""

from __future__ import annotations

from preflight.i18n import msg

import enum
from dataclasses import dataclass, field
from typing import Any

from preflight.analyzers.lock_catalog import LockMode
from preflight.analyzers.locks import fmt_seconds
from preflight.common import Severity


class RiskLevel(str, enum.Enum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"

    @property
    def rank(self) -> int:
        return {"green": 0, "yellow": 1, "red": 2}[self.value]

    @property
    def emoji(self) -> str:
        return {"green": "🟢", "yellow": "🟡", "red": "🔴"}[self.value]

    @property
    def label(self) -> str:
        return {"green": msg("Düşük risk", "Low risk"), "yellow": msg("Dikkat", "Caution"), "red": msg("Yüksek risk", "High risk")}[self.value]


@dataclass(frozen=True)
class RiskThresholds:
    rows_yellow: float = 10_000
    rows_red: float = 1_000_000
    percent_red: float = 50.0          # ... of a table with at least rows_yellow rows
    lock_seconds_yellow: float = 1.0
    lock_seconds_red: float = 10.0
    plan_cost_ratio_red: float = 10.0
    blocked_queries_yellow: float = 500       # queries that wait behind a lock (pg_stat_statements)
    blocked_queries_red: float = 10_000
    disk_gb_yellow: float = 10.0               # extra disk a statement needs until COMMIT
    sequence_usage_yellow: float = 0.75        # share of a key sequence's limit already used
    sequence_usage_red: float = 0.90
    # sessions running a statement at once from which `preflight gate` warns (SERVER_BUSY). 8 is the smallest load
    # measured in the load benchmark (benchmarks/RESULTS.md): 8 clients on 16 CPUs made the statements a median
    # 1.2x slower, 32 clients 1.6x and at most 2.9x
    busy_sessions_yellow: float = 8


@dataclass
class RiskReason:
    level: RiskLevel
    code: str
    message: str
    source: str            # parser | impact | locks | migration | plan | transaction | analysis


@dataclass
class AcceptedRisk:
    """A risk the team accepted explicitly (inline comment or config), with its reason."""

    level: RiskLevel
    code: str
    message: str
    reason: str
    origin: str            # inline | config


@dataclass
class RiskAssessment:
    level: RiskLevel = RiskLevel.GREEN
    reasons: list[RiskReason] = field(default_factory=list)
    accepted: list[AcceptedRisk] = field(default_factory=list)

    def add(self, level: RiskLevel, code: str, message: str, source: str) -> None:
        if any(r.code == code and r.message == message for r in self.reasons):
            return
        self.reasons.append(RiskReason(level, code, message, source))
        if level.rank > self.level.rank:
            self.level = level

    def finish(self) -> "RiskAssessment":
        self.reasons.sort(key=lambda r: -r.level.rank)
        return self


def _fmt_rows(rows: float) -> str:
    return f"~{rows:,.0f}"


# Notes whose mere presence sets a level (code -> level).
_NOTE_LEVELS = {
    "DATA_VIOLATES_NOW": RiskLevel.YELLOW,
    "DATA_NOT_VERIFIED": RiskLevel.YELLOW,
    "DYNAMIC_CODE": RiskLevel.YELLOW,
    "EXPLAIN_ANALYZE_EXECUTES": RiskLevel.YELLOW,
    "OPAQUE_CALL": RiskLevel.YELLOW,
    "UNCLASSIFIED_STATEMENT": RiskLevel.YELLOW,
    "FK_RESTRICT": RiskLevel.YELLOW,
    "FK_NOT_INDEXED": RiskLevel.YELLOW,
    "FUNCTION_BREAKS": RiskLevel.YELLOW,
    "FUNCTION_MAY_BREAK": RiskLevel.YELLOW,
    "TRUNCATE_REFERENCED": RiskLevel.RED,
    "DROP_REFERENCED": RiskLevel.RED,
    "CASCADE_DROPS_FOREIGN_KEYS": RiskLevel.YELLOW,
    "CONSTRAINT_MAY_BE_REFERENCED": RiskLevel.YELLOW,
    "RULE_REWRITES": RiskLevel.YELLOW,
    "STRONG_LOCK_IN_FUNCTION": RiskLevel.YELLOW,
    "SHADOW_DDL_FAILED": RiskLevel.RED,
    "ESTIMATE_MAY_BE_LOW": RiskLevel.YELLOW,
    "EXT_STATS_NOT_IN_SHADOW": RiskLevel.YELLOW,
    "NO_WHERE_CLAUSE": RiskLevel.YELLOW,
    "SEQUENCE_OVERFLOW_RISK": RiskLevel.RED,
    "SEQUENCE_NEAR_LIMIT": RiskLevel.YELLOW,
    "SEQUENCE_NOT_WIDENED": RiskLevel.YELLOW,
    "REPLICA_IDENTITY_REMOVED": RiskLevel.RED,
    "PUBLISHED_TABLE_DDL": RiskLevel.YELLOW,
    "ANTI_WRAPAROUND_VACUUM": RiskLevel.YELLOW,
    "WRAPAROUND_FAILSAFE": RiskLevel.RED,      # UPDATE / DELETE on every row: never 🟢, whatever else is known
}


def assess_statement(sa: Any, thresholds: RiskThresholds = RiskThresholds()) -> RiskAssessment:
    """``sa`` is a pipeline.StatementAnalysis."""
    stmt = sa.statement
    risk = RiskAssessment()
    t = thresholds

    # -- notes from every analyzer
    all_notes = [(n, "parser") for n in stmt.notes] + [(n, "analysis") for n in sa.notes]
    if sa.impact is not None:
        all_notes += [(n, "impact") for n in sa.impact.notes]
    if sa.locks is not None:
        all_notes += [(n, "locks") for n in sa.locks.notes]
    for note, source in all_notes:
        if note.severity is Severity.ERROR:
            risk.add(RiskLevel.RED, note.code, msg(f"İfade hata verecek: {note.message}", f"The statement will fail: {note.message}"), source)
        elif note.code in _NOTE_LEVELS:
            if note.code == "FK_NOT_INDEXED" and note.severity is not Severity.WARNING:
                continue  # small child table: informational only
            risk.add(_NOTE_LEVELS[note.code], note.code, note.message, source)

    # -- impact: how many rows
    if sa.impact is None and stmt.modifications:
        # No snapshot: rows, cascades, triggers and locks of a data-modifying statement are all
        # unknown. An incomplete analysis is never 🟢 (also for the statement on its own, which is
        # what the editor and the PR report show next to it).
        risk.add(RiskLevel.YELLOW, "IMPACT_UNKNOWN",
                 msg("Snapshot olmadığı için etkilenecek satırlar, cascade'ler, trigger'lar ve kilitler "
                     "analiz edilemedi.",
                     "Without a snapshot, the affected rows, cascades, triggers and locks could not be "
                     "analyzed."), "analysis")
    if sa.impact is not None:
        impact = sa.impact
        for m in impact.modifications:
            est = m.estimate
            if est.rows is None:
                continue
            rows, pct = est.rows, est.percent
            no_where = est.source == "no_where" or m.operation == "TRUNCATE"
            if m.operation == "TRUNCATE":
                level = RiskLevel.RED if rows > 0 else RiskLevel.YELLOW
                risk.add(level, "DATA_DELETED", msg(f"TRUNCATE {m.table}: {_fmt_rows(rows)} satırın tamamı silinir.", f"TRUNCATE {m.table}: all {_fmt_rows(rows)} rows are deleted."), "impact")
            elif rows >= t.rows_red or (pct is not None and pct >= t.percent_red and rows >= t.rows_yellow):
                where = msg("WHERE koşulu olmadan ", "without a WHERE clause ") if no_where else ""
                risk.add(RiskLevel.RED, "MANY_ROWS",
                         msg(f"{m.operation} {m.table}: {where}{_fmt_rows(rows)} satır etkilenir", f"{m.operation} {m.table}: {where}{_fmt_rows(rows)} rows affected")
                         + (msg(f" (tablonun %{pct:.0f}'i).", f" ({pct:.0f}% of the table).") if pct is not None else "."), "impact")
            elif rows >= t.rows_yellow or (no_where and rows > 0):
                risk.add(RiskLevel.YELLOW, "MANY_ROWS",
                         msg(f"{m.operation} {m.table}: {_fmt_rows(rows)} satır etkilenir", f"{m.operation} {m.table}: {_fmt_rows(rows)} rows affected")
                         + (msg(f" (tablonun %{pct:.0f}'i).", f" ({pct:.0f}% of the table).") if pct is not None else "."), "impact")
        cascade = impact.total_cascade_rows()
        if cascade is not None and cascade >= t.rows_yellow:
            level = RiskLevel.RED if cascade >= t.rows_red else RiskLevel.YELLOW
            risk.add(level, "CASCADE_ROWS", msg(f"FK cascade ile {_fmt_rows(cascade)} satır daha silinir/güncellenir.", f"FK cascades delete/update {_fmt_rows(cascade)} more rows."), "impact")
        upper = impact.total_cascade_rows(upper=True)
        if cascade is not None and upper is not None and cascade < t.rows_red <= upper:
            risk.add(RiskLevel.YELLOW, "CASCADE_MAY_BE_HIGHER",
                     msg(f"Cascade tahmini ~{_fmt_rows(cascade)} satır; yalnızca alt satırı olan üst satırlar "
                         f"etkileniyorsa ~{_fmt_rows(upper)} satıra çıkar ve yüksek risk eşiğini aşar "
                         "(CASCADE_FANOUT_RANGE notuna bakın).",
                         f"The cascade estimate is ~{_fmt_rows(cascade)} rows; if only parents that have children "
                         f"are affected it is ~{_fmt_rows(upper)} rows, above the high-risk threshold "
                         "(see the CASCADE_FANOUT_RANGE note)."), "impact")
        if not impact.complete:
            missing = [n.message for n in impact.notes if n.severity is Severity.WARNING and n.code not in _NOTE_LEVELS]
            risk.add(RiskLevel.YELLOW, "IMPACT_INCOMPLETE",
                     msg("Etki tam analiz edilemedi: ", "Impact could not be fully analyzed: ") + (missing[0] if missing else msg("ayrıntılar notlarda.", "details in the notes.")), "analysis")

    # -- locks: how strong and for how long
    if sa.locks is not None and sa.locks.tables:
        locks = sa.locks
        strongest = locks.tables[0]
        seconds = locks.duration.seconds if locks.duration else None
        fast = locks.duration.fast_seconds if locks.duration else None
        if fast is not None and fmt_seconds(fast) == fmt_seconds(seconds):
            fast = None
        fast_tr = f" (hızlı bir sunucuda, veri bellekteyken ~{fmt_seconds(fast)})" if fast is not None else ""
        fast_en = f" (~{fmt_seconds(fast)} on a fast server with the data in memory)" if fast is not None else ""
        # the level stays: a cautious answer is not hidden, but the reader learns it is an upper bound
        upper = msg(f" Süre varsayılan (temkinli) hızlarla hesaplandı ve bir üst sınırdır{fast_tr}; canlının hızları için "
                    "`preflight calibrate` çalıştırın ya da `.preflight.toml` dosyasına [throughput] ekleyin.",
                    f" The duration uses the default (conservative) speeds and is an upper bound{fast_en}; for production's "
                    "speeds run `preflight calibrate` or add [throughput] to `.preflight.toml`.") \
            if locks.duration is not None and locks.duration.default_speed and seconds else ""
        if strongest.level >= int(LockMode.SHARE) and not strongest.conditional:
            what = msg("tüm sorguları", "all queries") if strongest.level == int(LockMode.ACCESS_EXCLUSIVE) else msg("yazmaları", "writes")
            if seconds is None:
                risk.add(RiskLevel.YELLOW, "STRONG_LOCK_UNKNOWN_DURATION",
                         msg(f"{strongest.table}: {strongest.mode} kilidi {what} bloklar; süresi tahmin edilemedi.", f"{strongest.table}: the {strongest.mode} lock blocks {what}; its duration could not be estimated."), "locks")
            elif seconds >= t.lock_seconds_red:
                risk.add(RiskLevel.RED, "LONG_BLOCKING_LOCK",
                         msg(f"{strongest.table}: {strongest.mode} kilidi {what} tahminen ~{seconds:,.0f} sn bloklar.", f"{strongest.table}: the {strongest.mode} lock blocks {what} for ~{seconds:,.0f} s (estimated).") + upper, "locks")
            elif seconds >= t.lock_seconds_yellow:
                risk.add(RiskLevel.YELLOW, "LONG_BLOCKING_LOCK",
                         msg(f"{strongest.table}: {strongest.mode} kilidi {what} tahminen ~{seconds:,.1f} sn bloklar.", f"{strongest.table}: the {strongest.mode} lock blocks {what} for ~{seconds:,.1f} s (estimated).") + upper, "locks")
            migration_report = getattr(sa, "migration", None)
            if migration_report is not None and any(f.code == "LOCK_TIMEOUT_MISSING" for f in migration_report.findings):
                risk.add(RiskLevel.YELLOW, "LOCK_QUEUE",
                         msg(f"{strongest.table}: lock_timeout olmadan ACCESS EXCLUSIVE; kilit beklenirken tüm sorgular "
                             "kuyrukta bekler. Deploy'dan hemen önce `preflight gate` çalıştırın.",
                             f"{strongest.table}: ACCESS EXCLUSIVE without lock_timeout; while the lock is awaited, "
                             "every query queues up behind it. Run `preflight gate` right before the deploy."), "locks")
        elif seconds is not None and seconds >= t.lock_seconds_red and locks.row_locks:
            risk.add(RiskLevel.YELLOW, "LONG_ROW_LOCKS",
                     msg(f"Satır kilitleri tahminen ~{seconds:,.0f} sn tutulur; aynı satırlara yazan işlemler bekler.", f"Row locks are held for ~{seconds:,.0f} s (estimated); transactions writing the same rows wait.") + upper, "locks")
        elif (seconds is not None and locks.row_locks and locks.duration.upper_seconds is not None
              and locks.duration.upper_seconds >= t.lock_seconds_red):
            longer = locks.duration.upper_seconds
            risk.add(RiskLevel.YELLOW, "LONG_ROW_LOCKS",
                     msg(f"Satır kilitleri tahminen ~{seconds:,.1f} sn tutulur, ama satır tahmini düşük olabilir: "
                         f"~{longer:,.0f} sn'ye kadar; aynı satırlara yazan işlemler bekler.",
                         f"Row locks are held for ~{seconds:,.1f} s (estimated), but the row estimate may be low: up "
                         f"to ~{longer:,.0f} s; transactions writing the same rows wait.") + upper, "locks")
        elif (seconds is not None and locks.row_locks and locks.duration.cold_seconds is not None
              and locks.duration.cold_seconds >= t.lock_seconds_red):
            cold = locks.duration.cold_seconds
            risk.add(RiskLevel.YELLOW, "LONG_ROW_LOCKS",
                     msg(f"Satır kilitleri tahminen ~{seconds:,.1f} sn tutulur, ama önbellek soğuksa ~{cold:,.0f} sn'ye "
                         f"kadar: plan satırları indeksle tek tek buluyor ve her arama bir disk okuması olabilir.",
                         f"Row locks are held for ~{seconds:,.1f} s (estimated), but up to ~{cold:,.0f} s with a cold "
                         f"cache: the plan finds the rows one index search at a time, and each can be a disk read.")
                     + upper, "locks")
        if locks.resources is not None and locks.resources.disk_bytes \
                and locks.resources.disk_bytes >= t.disk_gb_yellow * 1024 ** 3:
            risk.add(RiskLevel.YELLOW, "LARGE_DISK_USAGE",
                     msg(f"İfade çalışırken ~{locks.resources.disk_bytes / 1024 ** 3:,.1f} GB ek disk gerekir "
                     f"({locks.resources.basis}); boş alanı kontrol edin.", f"The statement needs ~{locks.resources.disk_bytes / 1024 ** 3:,.1f} GB of extra disk while it runs "
f"({locks.resources.basis}); check the free space."), "locks")
        for w in locks.workload:
            if w.blocked_queries is None or w.conditional:
                continue
            level = (RiskLevel.RED if w.blocked_queries >= t.blocked_queries_red else
                     RiskLevel.YELLOW if w.blocked_queries >= t.blocked_queries_yellow else None)
            if level is not None:
                risk.add(level, "BLOCKED_QUERIES", w.message, "locks")

    # also when no lock is listed: that a statement's locks are unknown does not mean that it takes none
    if sa.locks is not None and not sa.locks.complete:
        why = sa.locks.locks_unknown
        risk.add(RiskLevel.YELLOW, "LOCKS_INCOMPLETE",
                 msg("Alınacak kilitler tam analiz edilemedi", "The locks to be taken could not be fully analyzed")
                 + (f": {why[0]}" if why else "."), "analysis")

    # -- migration findings
    migration = getattr(sa, "migration", None)
    if migration is not None:
        for f in migration.findings:
            if f.severity is Severity.ERROR:
                risk.add(RiskLevel.RED, f.code, msg(f"İfade büyük olasılıkla hata verecek: {f.message}", f"The statement will very likely fail: {f.message}"), "migration")
            elif f.severity is Severity.WARNING and f.code not in {"LOCK_TIMEOUT_MISSING"}:
                level = RiskLevel.YELLOW
                if f.code == "DATA_LOSS" and stmt.ddl is not None and stmt.ddl.operation in {"DROP TABLE", "DROP SCHEMA"}:
                    level = RiskLevel.RED
                risk.add(level, f.code, f.message, "migration")

    return risk.finish()


def assess_script(result: Any, thresholds: RiskThresholds = RiskThresholds()) -> RiskAssessment:
    """Overall risk of a pipeline.ScriptAnalysis (statements, transactions, plan diffs)."""
    overall = RiskAssessment()
    for note in result.notes:
        if note.code in {"SNAPSHOT_MISSING", "NO_ESTIMATE_SOURCE"}:
            overall.add(RiskLevel.YELLOW, note.code, note.message, "analysis")
        elif note.code == "WRAPAROUND_IMMINENT":
            overall.add(RiskLevel.RED, note.code, note.message, "analysis")
    grouped: dict[tuple[str, RiskLevel], list[tuple[int, RiskReason]]] = {}
    for sa in result.statements:
        if sa.risk is None:
            continue
        for a in sa.risk.accepted:
            overall.accepted.append(AcceptedRisk(a.level, a.code, f"#{sa.statement.index}: {a.message}", a.reason, a.origin))
        for r in sa.risk.reasons:
            if r.level is not RiskLevel.GREEN:
                grouped.setdefault((r.code, r.level), []).append((sa.statement.index, r))
    for (code, level), items in grouped.items():
        if len(items) >= 3:  # same kind of finding in many statements: report once
            refs = ", ".join(f"#{i}" for i, _ in items)
            overall.add(level, code, msg(f"{refs}: {items[0][1].message} (ve {len(items) - 1} benzeri)", f"{refs}: {items[0][1].message} (and {len(items) - 1} similar)"), items[0][1].source)
        else:
            for index, r in items:
                overall.add(level, code, f"#{index}: {r.message}", r.source)
    t = thresholds
    for block in result.transactions:
        held = [n for n in block.notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS"]
        if held and block.estimated_seconds is not None:
            level = (RiskLevel.RED if block.estimated_seconds >= t.lock_seconds_red else
                     RiskLevel.YELLOW if block.estimated_seconds >= t.lock_seconds_yellow else None)
            if level:
                overall.add(level, "LOCK_HELD_ACROSS_STATEMENTS", held[0].message, "transaction")
        elif held:
            overall.add(RiskLevel.YELLOW, "LOCK_HELD_ACROSS_STATEMENTS", held[0].message, "transaction")
        for n in block.notes:
            if n.code == "UNCLOSED_TRANSACTION":
                overall.add(RiskLevel.YELLOW, n.code, n.message, "transaction")
    for diff in result.plan_diffs:
        if diff.verdict == "broken":
            overall.add(RiskLevel.RED, "QUERY_BREAKS", f"{diff.label}: {diff.changes[0].message if diff.changes else ''}", "plan")
        elif diff.verdict == "regression":
            ratio = diff.cost_ratio or 0
            level = RiskLevel.RED if ratio >= t.plan_cost_ratio_red else RiskLevel.YELLOW
            main = next((c.message for c in diff.changes if c.impact == "regression"), msg("plan geriledi", "plan regressed"))
            overall.add(level, "PLAN_REGRESSION", f"{diff.label}: {main}", "plan")
    for note in result.plan_notes:
        if note.code in {"STATS_LOST_AFTER_MIGRATION"}:
            overall.add(RiskLevel.YELLOW, note.code, note.message, "plan")
    if overall.level is RiskLevel.GREEN:
        scope = ", ".join(result.analysis_scope)
        overall.add(RiskLevel.GREEN, "NO_RISK_FOUND",
                    msg(f"Yapılan analizlerde ({scope}) belirgin bir risk bulunmadı.", f"No significant risk was found by the analyses performed ({scope})."), "analysis")
    return overall.finish()
