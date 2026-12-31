"""Run every available analyzer over a SQL script.

Per statement: impact → (shadow: apply DDL and measure its real effect) → locks (using
the measured work) → migration findings → risk. Script level: transaction blocks,
optional plan comparison of ``queries_sql`` before/after the script, overall risk.
"""

from __future__ import annotations

import dataclasses

from preflight.i18n import msg, count

from dataclasses import dataclass, field
from typing import Any

from preflight.analyzers import view_writes
from preflight.analyzers.broken_functions import BrokenFunctions
from preflight.analyzers.dependents import ScriptObjects
from preflight.analyzers.session_state import Session
from preflight.analyzers.estimates import EstimateSource
from preflight.analyzers.impact import ImpactAnalyzer, ImpactReport
from preflight.analyzers.lock_catalog import CacheStats, LockMode, Throughput
from preflight.analyzers.locks import LockAnalyzer, LockReport, ScriptContext, TableLock, fmt_seconds, fmt_upper_bound
from preflight.analyzers.migration import MigrationAnalyzer, MigrationReport, measured_work
from preflight.analyzers.batching import batched_alternative
from preflight.analyzers.correlation import (
    correlation_notes,
    single_condition_bound,
    subquery_bound,
    subquery_notes,
    underestimate_factor,
)
from preflight.analyzers.plan_compare import (
    baseline_plans,
    detect_stats_lost,
    diff_after,
    parse_queries,
    touched_tables,
    update_diff_context,
)
from preflight.analyzers.plan_diff import DiffContext, PlanDiff
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.replication import ReplicationAnalyzer
from preflight.analyzers.search_path import ScriptSearchPath, point_source
from preflight.analyzers.sequences import SequenceAnalyzer
from preflight.analyzers.wraparound import WraparoundAnalyzer
from preflight.common import Note, Severity
from preflight.metadata.models import Snapshot
from preflight.parser import ParsedStatement, ParseResult, StatementCategory, parse
from preflight.scoring import RiskAssessment, RiskLevel, RiskThresholds, assess_script, assess_statement
from preflight.scoring.suppress import apply_acceptance, inline_suppressions

_TX_OPEN = {"BEGIN", "START"}
_TX_CLOSE = {"COMMIT", "ROLLBACK", "PREPARE", "COMMIT PREPARED", "ROLLBACK PREPARED"}


@dataclass
class StatementAnalysis:
    statement: ParsedStatement
    impact: ImpactReport | None = None
    locks: LockReport | None = None
    migration: MigrationReport | None = None
    risk: RiskAssessment | None = None
    notes: list[Note] = field(default_factory=list)


@dataclass
class TransactionBlock:
    begin_statement: int
    end_statement: int | None = None
    statements: list[int] = field(default_factory=list)
    locks: list[TableLock] = field(default_factory=list)
    estimated_seconds: float | None = None
    # as DurationEstimate.default_speed and fast_seconds, for the whole transaction
    default_speed: bool = False
    fast_seconds: float | None = None
    notes: list[Note] = field(default_factory=list)


@dataclass
class ScriptAnalysis:
    parse: ParseResult
    statements: list[StatementAnalysis]
    transactions: list[TransactionBlock] = field(default_factory=list)
    analysis_scope: list[str] = field(default_factory=lambda: ["parse"])
    snapshot: dict[str, Any] | None = None
    estimate_source: str | None = None
    search_path: list[str] | None = None
    plan_diffs: list[PlanDiff] = field(default_factory=list)
    plan_notes: list[Note] = field(default_factory=list)
    risk: RiskAssessment | None = None
    notes: list[Note] = field(default_factory=list)


def _snapshot_summary(snap: Snapshot) -> dict[str, Any]:
    return {
        "database": snap.server.database,
        "server_version": snap.server.version,
        "captured_at": snap.captured_at,
        "tables": len(snap.tables),
    }


def analyze_script(
    sql: str,
    snapshot: Snapshot | None = None,
    source: EstimateSource | None = None,
    search_path: list[str] | None = None,
    queries_sql: str | None = None,
    thresholds: RiskThresholds | None = None,
    accepted: dict[str, str] | None = None,
    created_tables: set[str] | None = None,
    throughput: Throughput | None = None,
    data_verifier: Any = None,
    reshaped_tables: set[str] | None = None,
    filled_tables: set[str] | None = None,
    dropped_constraints: set[tuple[str, str]] | None = None,
    script_objects: ScriptObjects | None = None,
) -> ScriptAnalysis:
    """Analyze a script.

    ``source`` gives row estimates; when it is a shadow database (has ``apply_ddl``), the
    script's DDL is applied to it one statement at a time and its real effect (rewrite,
    scan, index build) is measured. ``queries_sql`` - only with a shadow - are planned
    before and after the script to find plan regressions.
    """
    thresholds = thresholds or RiskThresholds()
    parsed = parse(sql)
    result = ScriptAnalysis(parse=parsed, statements=[StatementAnalysis(s) for s in parsed.statements])
    if not parsed.ok:
        return result
    if snapshot is None:
        result.notes.append(Note(
            "SNAPSHOT_MISSING",
            msg("Snapshot verilmedi: yalnızca ayrıştırma yapıldı. Etki, kilit ve migration analizi için "
            "--snapshot veya --dsn kullanın.", "No snapshot given: only parsing was done. Use --snapshot or --dsn for impact, lock and "
"migration analysis."),
            Severity.WARNING,
        ))
        result.analysis_scope = ["parse", "risk"]
        for sa in result.statements:
            _score(sa, thresholds, accepted)
        result.risk = _overall(result, thresholds, accepted)
        return result

    # explicit [throughput] settings win; otherwise the speeds the snapshot measured on production
    if (throughput is None or throughput.source == "varsayılan") and snapshot.throughput:
        throughput = Throughput.from_snapshot(snapshot.throughput) or throughput
    # the cache statistics are production's, not a speed: used whatever the speeds' source
    cache = CacheStats.from_snapshot(snapshot.throughput)
    if cache is not None:
        throughput = dataclasses.replace(throughput or Throughput(), cache=cache)
    resolver = Resolver(snapshot, search_path)
    if created_tables is not None:  # shared across the files of one CI run
        resolver.created_in_script = created_tables
    if reshaped_tables is not None:
        resolver.reshaped_in_script = reshaped_tables
    if filled_tables is not None:
        resolver.filled_in_script = filled_tables
    if dropped_constraints is not None:
        resolver.dropped_constraints = dropped_constraints
    if script_objects is not None:
        resolver.objects = script_objects
        resolver.objects.session = Session()        # the next file has a session of its own
    resolver.track()
    path = ScriptSearchPath(resolver)
    given = search_path is not None     # otherwise the connection's own path is the one the snapshot has
    impact_analyzer = ImpactAnalyzer(resolver, source)
    lock_analyzer = LockAnalyzer(resolver, throughput)
    migration_analyzer = MigrationAnalyzer(resolver)
    sequence_analyzer = SequenceAnalyzer(snapshot, resolver, parsed.statements,
                                         thresholds.sequence_usage_yellow, thresholds.sequence_usage_red)
    replication_analyzer = ReplicationAnalyzer(snapshot, resolver)
    wraparound_analyzer = WraparoundAnalyzer(snapshot, resolver)
    result.notes.extend(wraparound_analyzer.script_notes())
    if snapshot.sequence_usage is None or snapshot.publications is None:
        result.notes.append(Note(
            "OVERFLOW_REPLICATION_NOT_CAPTURED",
            msg("Snapshot eski bir sürümle alınmış: sequence taşması ve mantıksal replikasyon (publication) "
                "analizi yapılmadı. Snapshot'ı yeniden alın.",
                "The snapshot was taken by an older version: sequence overflow and logical replication "
                "(publication) analysis was not done. Take the snapshot again."),
            Severity.INFO,
        ))
    apply_ddl = getattr(source, "apply_ddl", None)
    result.analysis_scope = ["parse", "impact", "locks", "migration", "risk"]
    result.snapshot = _snapshot_summary(snapshot)
    result.estimate_source = source.name if source else None
    result.search_path = resolver.search_path
    if source is None:
        result.notes.append(Note(
            "NO_ESTIMATE_SOURCE",
            msg("Planlayıcı tahmini kaynağı yok: WHERE koşullu ifadelerin satır sayısı tahmin edilemez. "
            "Canlıya salt-okunur bağlantı (--dsn) veya gölge veritabanı (--shadow) kullanın.", "No planner estimate source: the row count of statements with a WHERE clause cannot be estimated. "
"Use a read-only production connection (--dsn) or the shadow database (--shadow)."),
            Severity.WARNING,
        ))

    queries: list[ParsedStatement] = []
    before: dict[int, Any] = {}
    context = DiffContext()
    touched_all: set[str] = set()
    if queries_sql:
        if apply_ddl is None:
            result.notes.append(Note(
                "QUERIES_NEED_SHADOW",
                msg("--queries ile plan karşılaştırması yalnızca gölge veritabanıyla (--shadow) yapılır.", "Plan comparison with --queries only works with the shadow database (--shadow)."),
                Severity.WARNING,
            ))
        else:
            queries, query_notes = parse_queries(queries_sql)
            result.plan_notes.extend(query_notes)
            point_source(source, resolver, None, given)
            before = baseline_plans(source, queries)
            result.analysis_scope.append("plan_diff")

    ctx = ScriptContext()
    broken = BrokenFunctions(resolver)
    local_timeout = False
    schema_changed: list[int] = []
    block: TransactionBlock | None = None
    for sa in result.statements:
        stmt = sa.statement
        if stmt.category is StatementCategory.TRANSACTION:
            if stmt.statement_type in _TX_OPEN and block is None:
                block = TransactionBlock(begin_statement=stmt.index)
                ctx.in_transaction = True
            elif stmt.statement_type in _TX_CLOSE and block is not None:
                block.end_statement = stmt.index
                _finish_block(block, result)
                block = None
                ctx.in_transaction = False
                if local_timeout:
                    ctx.lock_timeout_set, local_timeout = False, False
            sa.locks = lock_analyzer.analyze(stmt, None, ctx)
            _score(sa, thresholds, accepted)
            path.follow(stmt)
            resolver.transaction(stmt)
            continue
        if stmt.statement_type == "SET" and stmt.ddl and stmt.ddl.object_name == "lock_timeout":
            value = (stmt.ddl.options.get("value") or "").strip("'")
            ctx.lock_timeout_set = value not in {"0", ""}
            local_timeout = bool(stmt.ddl.options.get("local"))
        elif stmt.statement_type == "RESET" and stmt.ddl and stmt.ddl.object_name in {"lock_timeout", None}:
            ctx.lock_timeout_set = False

        unsure = point_source(source, resolver, stmt, given)
        stmt = view_writes.expand(stmt, resolver)       # sa.statement stays as it is written
        sa.impact = impact_analyzer.analyze(stmt)
        if stmt is sa.statement:        # its conditions and its text name the table, not a view
            _correlation(sa, resolver, thresholds, result.estimate_source, source)
        if sa.impact is not None and schema_changed and any(n.code == "ESTIMATE_FAILED" for n in sa.impact.notes):
            earlier = ", #".join(map(str, schema_changed))
            sa.impact.info(
                "DEPENDS_ON_EARLIER_DDL",
                msg(f"Bu ifade, script'te daha önce yapılan şema değişikliklerine (#{earlier}) bağlı olabilir; "
                "canlıda henüz olmayan nesneler için tahmin alınamaz. Gölge veritabanı (--shadow) önceki "
                "değişiklikleri uygulayarak bu ifadeyi de tahmin edebilir.", f"This statement may depend on schema changes made earlier in the script (#{earlier}); "
"no estimate is possible for objects that do not exist in production yet. The shadow database (--shadow) "
"applies the earlier changes and can estimate this statement too."),
            )

        effects = None
        if stmt.category is StatementCategory.DDL:
            schema_changed.append(stmt.index)
            if apply_ddl is not None and unsure is None:
                touched = touched_tables(stmt, resolver)
                touched_all |= set(touched)
                update_diff_context(context, stmt)
                effects = apply_ddl(stmt.sql, touched)
                if effects.error:
                    sa.notes.append(Note(
                        "SHADOW_DDL_FAILED",
                        msg(f"İfade gölge veritabanında hata verdi: {effects.error}. Gölge şeması canlıyla aynı "
                        "olduğu için bu ifade canlıda da büyük olasılıkla hata verir.", f"The statement failed in the shadow database: {effects.error}. Since the shadow schema matches "
"production, it will very likely fail in production too."),
                        Severity.WARNING,
                    ))

        work = measured_work(stmt, effects)
        sa.locks = lock_analyzer.analyze(stmt, sa.impact, ctx, work, set(effects.rebuilt_indexes) if work else None,
                                         effects if work else None)
        _duration_range(sa)
        sa.migration = migration_analyzer.analyze(stmt, sa.locks, effects, lock_timeout_set=ctx.lock_timeout_set)
        resolver.note_reshape(stmt)
        broken.follow(sa)
        if stmt is sa.statement:
            _batch_suggestion(sa, resolver, thresholds, ctx)
        sa.notes.extend(sequence_analyzer.analyze(stmt))
        sa.notes.extend(replication_analyzer.analyze(stmt))
        sa.notes.extend(wraparound_analyzer.analyze(stmt, sa.locks))
        if data_verifier is not None:   # --verify-data: counts on production, opt-in
            sa.notes.extend(data_verifier(stmt, resolver))
        _score(sa, thresholds, accepted)
        if block is not None and sa.locks is not None:
            block.statements.append(stmt.index)
            _merge_block_locks(block, sa)
        path.follow(stmt)
    for sa in broken.report():
        _score(sa, thresholds, accepted)
    path.reset()
    point_source(source, resolver, None, given)

    if block is not None:
        block.notes.append(Note(
            "UNCLOSED_TRANSACTION",
            msg(f"#{block.begin_statement}'de açılan transaction script sonunda kapanmıyor; kilitler "
            "COMMIT/ROLLBACK edilene kadar tutulur.", f"The transaction opened at #{block.begin_statement} is not closed by the end of the script; locks "
"are held until COMMIT/ROLLBACK."),
            Severity.WARNING,
        ))
        _finish_block(block, result)

    result.notes.extend(replication_analyzer.limits())
    if queries:
        result.plan_notes.extend(detect_stats_lost(source.shadow, touched_all, context))
        diffs, notes = diff_after(source, queries, before, context)
        result.plan_diffs.extend(diffs)
        result.plan_notes.extend(notes)
    result.risk = _overall(result, thresholds, accepted)
    return result


def _merge_block_locks(block: TransactionBlock, sa: StatementAnalysis) -> None:
    existing = {l.table: l for l in block.locks}
    for lock in sa.locks.tables:
        reason = f"#{sa.statement.index} {sa.statement.statement_type}"
        cur = existing.get(lock.table)
        if cur is None:
            new = TableLock(lock.table, lock.mode, lock.level, lock.provenance, [reason], lock.conditional, lock.may_be_pruned)
            block.locks.append(new)
            existing[lock.table] = new
        else:
            if reason not in cur.reasons:
                cur.reasons.append(reason)
            if lock.level > cur.level:
                cur.mode, cur.level, cur.provenance = lock.mode, lock.level, lock.provenance
            cur.conditional = cur.conditional and lock.conditional
            cur.may_be_pruned = cur.may_be_pruned and lock.may_be_pruned


def _finish_block(block: TransactionBlock, result: ScriptAnalysis) -> None:
    by_index = {sa.statement.index: sa for sa in result.statements}
    seconds: float | None = 0.0
    fast = 0.0
    upper = False
    for idx in block.statements:
        d = by_index[idx].locks.duration if by_index[idx].locks else None
        if d is None or d.seconds is None:
            seconds = None
            break
        seconds += d.seconds
        fast += d.seconds if d.usual_seconds is None else d.usual_seconds
        upper = upper or (d.default_speed and d.seconds > 0)
    block.estimated_seconds = seconds
    if seconds and upper:
        block.default_speed, block.fast_seconds = True, fast if fast < seconds else None
    block.locks.sort(key=lambda l: (-l.level, l.table))
    for lock in block.locks:
        if lock.level < int(LockMode.SHARE):
            continue
        first = lock.reasons[0]
        first_idx = int(first.split()[0].lstrip("#"))
        later = [i for i in block.statements if i > first_idx]
        if later:
            span = msg("süresi bilinmiyor", "duration unknown") if seconds is None else (
                fmt_upper_bound(seconds, fast) if upper else f"~{fmt_seconds(seconds)}")
            block.notes.append(Note(
                "LOCK_HELD_ACROSS_STATEMENTS",
                msg(f"{lock.table}: {lock.mode} kilidi {first}'de alınıp transaction sonuna kadar "
                f"({len(later)} ifade daha) tutulur; toplam {span}.", f"{lock.table}: the {lock.mode} lock taken at {first} is held until the end of the transaction "
f"({count(len(later), "more statement")}); {span} in total."),
                Severity.WARNING,
            ))
    result.transactions.append(block)


def _correlation(sa: StatementAnalysis, resolver: Resolver, thresholds: RiskThresholds,
                 source: str | None, estimates: EstimateSource | None = None) -> None:
    if sa.impact is None or resolver.snapshot is None:
        return
    top = [m for m in sa.impact.modifications if not m.nested]
    if len(top) != 1 or top[0].operation not in {"UPDATE", "DELETE"}:
        return
    table = resolver.table(top[0].table)
    if table is None:
        return
    rows = top[0].estimate.rows
    # several conditions on different columns: each one's own estimate bounds the rows from above
    bound = single_condition_bound(sa.statement, table, estimates) \
        if rows is not None and len(sa.statement.where) > 1 else None
    notes = correlation_notes(sa.statement, table, resolver.snapshot, rows, source, thresholds.rows_red, bound)
    sa.impact.notes.extend(notes)
    factor = underestimate_factor(sa.statement, table, notes, rows, bound)
    # correlated conditions in an IN (SELECT ...) subquery: the statement's rows follow the subquery's
    inner = subquery_bound(sa.statement, resolver.table, estimates) if rows is not None else None
    if inner is not None and inner.factor > 1:
        sa.impact.notes.extend(subquery_notes(inner, resolver.snapshot, rows, table, source, thresholds.rows_red))
        factor = max(factor or 1.0, inner.factor)
    if factor and rows and table.reltuples > 0:
        # no more rows than the table has
        sa.impact.rows_may_be_low_by = max(1.0, min(rows * factor, table.reltuples) / rows) \
            if rows < table.reltuples else None


def _duration_range(sa: StatementAnalysis) -> None:
    """If the row estimate may be too low, so may the duration: give the higher figure too."""
    factor = sa.impact.rows_may_be_low_by if sa.impact is not None else None
    d = sa.locks.duration if sa.locks is not None else None
    if not factor or factor <= 1 or d is None or not d.seconds:
        return
    # only the part that grows with the rows: a full scan that finds them takes as long either way. Scaling the
    # whole figure gave the flight delays' D2 122 s for 0.63 s real (benchmarks/RESULTS.md)
    rows_part = d.rows_seconds if d.rows_seconds is not None else d.seconds
    d.upper_seconds = d.seconds + rows_part * (factor - 1)
    d.basis += msg(f"; satır tahmini {factor:.3g} kata kadar düşük olabilir: ~{d.upper_seconds:,.1f} sn'ye kadar",
                   f"; the row estimate can be up to {factor:.3g}x too low: up to ~{d.upper_seconds:,.1f} s")


def _batch_suggestion(sa: StatementAnalysis, resolver: Resolver, thresholds: RiskThresholds,
                      ctx: ScriptContext) -> None:
    """A large UPDATE / DELETE gets a batched alternative (batching.py)."""
    stmt = sa.statement
    if stmt.statement_type not in {"UPDATE", "DELETE"} or sa.impact is None or ctx.in_transaction:
        return
    top = [m for m in sa.impact.modifications if not m.nested]
    if len(top) != 1 or top[0].estimate.rows is None or top[0].estimate.rows < thresholds.rows_yellow:
        return
    table = resolver.table(top[0].table)
    if table is None:
        return
    alternative = batched_alternative(stmt.sql, table, top[0].estimate.rows)
    if alternative is None:
        return
    if sa.migration is None:
        sa.migration = MigrationReport(work="rows", work_source="rules")
    sa.migration.add("BATCH_ALTERNATIVE", Severity.INFO,
                     msg(f"{stmt.statement_type} {top[0].table}: ~{top[0].estimate.rows:,.0f} satır tek transaction'da "
                     "değişir; satır kilitleri ve WAL ifade bitene kadar birikir. Toplu çalıştırma önerilir.", f"{stmt.statement_type} {top[0].table}: ~{top[0].estimate.rows:,.0f} rows change in one transaction; "
"row locks and WAL accumulate until the statement ends. Running in batches is recommended."),
                     alternative)


def _score(sa: StatementAnalysis, thresholds: RiskThresholds, accepted: dict[str, str] | None) -> None:
    sa.risk = assess_statement(sa, thresholds)
    inline, notes = inline_suppressions(sa.statement.leading_comments)
    sa.notes.extend(n for n in notes if n not in sa.notes)
    apply_acceptance(sa.risk, inline, origin="inline")
    apply_acceptance(sa.risk, accepted or {}, origin="config")


def _overall(result: ScriptAnalysis, thresholds: RiskThresholds, accepted: dict[str, str] | None) -> RiskAssessment:
    risk = apply_acceptance(assess_script(result, thresholds), accepted or {}, origin="config")
    if risk.level is RiskLevel.GREEN and not risk.reasons:
        risk.add(RiskLevel.GREEN, "NO_RISK_FOUND",
                 msg("Kabul edilen riskler dışında belirgin bir risk bulunmadı.", "No significant risk was found apart from the accepted ones."), "analysis")
    return risk
