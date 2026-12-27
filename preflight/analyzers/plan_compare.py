"""Plan comparison workflows on a shadow database.

* :func:`compare_migration` - plan queries, apply a migration, plan them again.
* :func:`compare_rewrite`   - plan the old and the new version of each query.
* :func:`verify_shadow`     - plan the same queries on production (plain EXPLAIN,
  read-only) and on the shadow, to measure how faithful the shadow is.
"""

from __future__ import annotations

from preflight.i18n import msg, count

from dataclasses import dataclass, field
from typing import Any

from preflight.analyzers.estimates import EstimateError, EstimateSource, check_explainable
from preflight.analyzers.plan_diff import DiffContext, PlanDiff, broken_diff, diff_plans, same_shape
from preflight.analyzers import partitions
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.search_path import ScriptSearchPath, point_source
from preflight.common import InputError, Note, Severity
from preflight.metadata.models import Table
from preflight.parser import ParsedStatement, StatementCategory, parse
from preflight.parser.models import TableRef


@dataclass
class MigrationStep:
    index: int
    statement_type: str
    applied: bool
    note: str | None = None


@dataclass
class PlanComparisonReport:
    mode: str                           # migration | rewrite | verify
    diffs: list[PlanDiff] = field(default_factory=list)
    migration_steps: list[MigrationStep] = field(default_factory=list)
    shadow: dict[str, Any] | None = None
    notes: list[Note] = field(default_factory=list)

    @property
    def regressions(self) -> list[PlanDiff]:
        return [d for d in self.diffs if d.verdict in {"regression", "broken"}]


def touched_tables(stmt: ParsedStatement, resolver: Resolver) -> list[str]:
    """Tables whose files / statistics a DDL statement may change."""
    refs: list[TableRef] = list(stmt.tables_written)
    if stmt.ddl and stmt.ddl.target_table is not None:
        refs.append(stmt.ddl.target_table)
    out = [resolver.qualified(r) for r in refs]
    if stmt.ddl and stmt.ddl.operation == "DROP INDEX":
        for name in stmt.ddl.options.get("objects", []):
            found = resolver.index(name)
            if found:
                out.append(found[0].qualified)
    # the tables with rows that ATTACH PARTITION and CREATE TABLE ... PARTITION OF read or index
    read: list[Table] = []
    for sub in stmt.ddl.subcommands if stmt.ddl and stmt.ddl.operation == "ALTER TABLE" else []:
        if sub.raw_type == "AT_AttachPartition" and sub.target:
            read += [t for t in (resolver.table(sub.target), resolver.default_partition(resolver.table(stmt.ddl.target_table))) if t]
    for name in (stmt.ddl.options.get("partition_of") or []) if stmt.ddl else []:
        read += [t for t in [resolver.default_partition(resolver.table(name))] if t]
    out += [leaf.qualified for t in read for leaf in partitions.leaves(resolver, t)]
    return list(dict.fromkeys(out))


def _queries(sql: str, report: PlanComparisonReport, label: str) -> list[ParsedStatement]:
    parsed = parse(sql)
    if not parsed.ok:
        err = parsed.errors[0]
        raise InputError(msg(f"{label}: {err.message} (satır {err.line})", f"{label}: {err.message} (line {err.line})"))
    out = []
    for stmt in parsed.statements:
        try:
            check_explainable(stmt.sql)
            out.append(stmt)
        except EstimateError as exc:
            report.notes.append(Note("QUERY_SKIPPED", msg(f"{label} #{stmt.index} planlanmadı: {exc}", f"{label} #{stmt.index} was not planned: {exc}")))
    return out


def _explain(source: EstimateSource, stmt: ParsedStatement) -> tuple[dict[str, Any] | None, str | None]:
    generic = any(n.code == "PARAMETERS_PRESENT" for n in stmt.notes)
    try:
        return source.explain(stmt.sql, generic=generic), None
    except EstimateError as exc:
        return None, str(exc)


def _label(stmt: ParsedStatement) -> str:
    sql = " ".join(stmt.sql.split())
    return f"#{stmt.index} {sql[:80]}{'...' if len(sql) > 80 else ''}"


def _columns_without_stats(shadow, table: str, had_stats: set[str]) -> list[str]:
    """Columns that had statistics in production and, after the migration, still exist
    (same attnum) but have none - e.g. after ALTER COLUMN TYPE. Renamed columns keep their
    statistics; dropped columns are gone and therefore not reported."""
    schema, _, name = table.partition(".")
    snap_table = shadow.snapshot.table(name, schema)
    attnums = {c.name: c.attnum for c in snap_table.columns} if snap_table else {}
    rows = shadow.conn.execute(
        """
        SELECT a.attnum, EXISTS (SELECT 1 FROM pg_stats s WHERE s.schemaname = %s AND s.tablename = %s
                                  AND s.attname = a.attname)
        FROM pg_attribute a WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
        """, (schema, name, f'"{schema}"."{name}"')).fetchall()
    has_stats = {attnum: ok for attnum, ok in rows}
    return sorted(c for c in had_stats if attnums.get(c) in has_stats and not has_stats[attnums[c]])


def compare_migration(shadow, queries_sql: str, migration_sql: str,
                      search_path: list[str] | None = None) -> PlanComparisonReport:
    from preflight.shadow import ShadowExplainSource

    report = PlanComparisonReport(mode="migration")
    source = ShadowExplainSource(shadow)
    resolver = Resolver(shadow.snapshot, search_path)
    queries = _queries(queries_sql, report, msg("Sorgu", "Query"))
    migration = parse(migration_sql)
    if not migration.ok:
        err = migration.errors[0]
        raise InputError(msg(f"Migration: {err.message} (satır {err.line})", f"Migration: {err.message} (line {err.line})"))

    point_source(source, resolver, None, search_path is not None)
    before = {q.index: _explain(source, q) for q in queries}

    context = DiffContext()
    touched_all: set[str] = set()
    path = ScriptSearchPath(resolver)
    previous: ParsedStatement | None = None
    for stmt in migration.statements:
        if previous is not None:
            path.follow(previous)
        previous = stmt
        if stmt.category is StatementCategory.TRANSACTION:
            report.migration_steps.append(MigrationStep(stmt.index, stmt.statement_type, False,
                                                        msg("Gölgede her ifade ayrı uygulanır.", "Each statement is applied to the shadow separately.")))
            continue
        if stmt.category in (StatementCategory.DML, StatementCategory.QUERY):
            report.migration_steps.append(MigrationStep(stmt.index, stmt.statement_type, False,
                                                        msg("Veri değiştiren ifadeler gölgede uygulanmaz.", "Data-modifying statements are not applied to the shadow.")))
            continue
        if stmt.ddl is not None and stmt.ddl.operation in {"SET", "RESET"} and stmt.ddl.object_name in {"search_path", None}:
            # it would stay in force for the queries planned afterwards, which the application sends in its own session
            report.migration_steps.append(MigrationStep(stmt.index, stmt.statement_type, False,
                                                        msg("search_path yalnızca migration'ın sonraki ifadelerine uygulanır.",
                                                            "search_path is applied to the migration's later statements only.")))
            continue
        why = point_source(source, resolver, stmt, search_path is not None)
        if why is not None:
            report.migration_steps.append(MigrationStep(stmt.index, stmt.statement_type, False, why))
            report.notes.append(Note("MIGRATION_STEP_SKIPPED",
                                     msg(f"Migration #{stmt.index} ({stmt.statement_type}) gölgede uygulanmadı: {why}.",
                                         f"Migration #{stmt.index} ({stmt.statement_type}) was not applied to the shadow: {why}."),
                                     Severity.WARNING))
            continue
        update_diff_context(context, stmt)
        touched = touched_tables(stmt, resolver)
        touched_all |= set(touched)
        note = source.apply_ddl(stmt.sql, touched).note
        report.migration_steps.append(MigrationStep(stmt.index, stmt.statement_type, note is None,
                                                    note.message if note else None))
        if note is not None:
            report.notes.append(Note(
                "MIGRATION_STEP_FAILED",
                msg(f"Migration #{stmt.index} ({stmt.statement_type}) gölgede hata verdi; gölge şeması canlıyla "
                f"aynı olduğu için canlıda da büyük olasılıkla hata verir. {note.message}", f"Migration #{stmt.index} ({stmt.statement_type}) failed in the shadow; since the shadow schema matches "
f"production, it will very likely fail in production too. {note.message}"),
                Severity.WARNING))

    path.reset()
    point_source(source, resolver, None, search_path is not None)
    report.notes.extend(detect_stats_lost(shadow, touched_all, context))
    diffs, notes = diff_after(source, queries, before, context)
    report.diffs.extend(diffs)
    report.notes.extend(notes)
    report.shadow = shadow_summary(shadow)
    return report


def update_diff_context(context: DiffContext, stmt: ParsedStatement) -> None:
    """Remember which indexes a migration statement drops / creates."""
    ddl = stmt.ddl
    if ddl is None:
        return
    if ddl.operation == "DROP INDEX":
        for name in ddl.options.get("objects", []):
            context.dropped_indexes[name.rsplit(".", 1)[-1]] = stmt.index
    if ddl.operation == "CREATE INDEX" and ddl.object_name:
        context.created_indexes[ddl.object_name] = stmt.index
    for sub in ddl.subcommands:
        is_key = sub.details.get("constraint_type") in {"PRIMARY", "UNIQUE"}
        if sub.raw_type == "AT_AddConstraint" and is_key and sub.target:
            context.created_indexes[sub.target] = stmt.index
        if sub.raw_type == "AT_DropConstraint" and sub.target:
            context.dropped_indexes[sub.target] = stmt.index


def detect_stats_lost(shadow, tables: set[str], context: DiffContext) -> list[Note]:
    notes = []
    for table in sorted(tables):
        snap_table = shadow.snapshot.table(*reversed(table.split(".", 1))) if "." in table else None
        if snap_table is None:
            continue
        lost = _columns_without_stats(shadow, table, {s.attname for s in snap_table.stats if not s.inherited})
        if lost:
            context.stats_lost[table] = lost
            notes.append(Note(
                "STATS_LOST_AFTER_MIGRATION",
                msg(f"{table}: migration sonrası {', '.join(lost)} kolon(lar)ının istatistiği silinir; canlıda "
                "ANALYZE çalışana kadar planlayıcı varsayılan seçicilik kullanır. Migration'dan hemen sonra "
                f"ANALYZE {table} çalıştırmayı düşünün.", f"{table}: after the migration the statistics of column(s) {', '.join(lost)} are gone; until ANALYZE "
"runs in production the planner uses default selectivities. Consider running "
f"ANALYZE {table} right after the migration."),
                Severity.WARNING))
    return notes


def baseline_plans(source: EstimateSource, queries: list[ParsedStatement]) -> dict[int, tuple[Any, Any]]:
    return {q.index: _explain(source, q) for q in queries}


def diff_after(source: EstimateSource, queries: list[ParsedStatement], before: dict[int, tuple[Any, Any]],
               context: DiffContext) -> tuple[list[PlanDiff], list[Note]]:
    diffs, notes = [], []
    for q in queries:
        b_plan, b_err = before[q.index]
        a_plan, a_err = _explain(source, q)
        if b_plan is not None and a_plan is not None:
            diffs.append(diff_plans(_label(q), b_plan, a_plan, context))
        elif a_err:
            diffs.append(broken_diff(_label(q), b_plan, a_err, before_error=b_err))
        else:
            notes.append(Note("QUERY_FAILS_BEFORE", msg(f"{_label(q)} migration öncesinde planlanamadı: {b_err}", f"{_label(q)} could not be planned before the migration: {b_err}"),
                              Severity.WARNING))
    return diffs, notes


def parse_queries(sql: str) -> tuple[list[ParsedStatement], list[Note]]:
    report = PlanComparisonReport(mode="migration")
    return _queries(sql, report, msg("Sorgu", "Query")), report.notes


def compare_rewrite(shadow, before_sql: str, after_sql: str) -> PlanComparisonReport:
    from preflight.shadow import ShadowExplainSource

    report = PlanComparisonReport(mode="rewrite")
    source = ShadowExplainSource(shadow)
    old = _queries(before_sql, report, msg("Eski", "Old"))
    new = _queries(after_sql, report, msg("Yeni", "New"))
    if len(old) != len(new):
        report.notes.append(Note(
            "QUERY_COUNT_MISMATCH",
            msg(f"Eski dosyada {len(old)}, yeni dosyada {len(new)} planlanabilir ifade var; sırayla eşleştirildi.", f"The old file has {count(len(old), 'plannable statement')} and the new file {len(new)}; they were matched in order."),
            Severity.WARNING))
    for o, n in zip(old, new):
        o_plan, o_err = _explain(source, o)
        n_plan, n_err = _explain(source, n)
        label = _label(n)
        if o_plan is not None and n_plan is not None:
            report.diffs.append(diff_plans(label, o_plan, n_plan))
        else:
            report.diffs.append(broken_diff(label, o_plan, n_err or o_err or "?", before_error=o_err))
    report.shadow = shadow_summary(shadow)
    return report


def verify_shadow(shadow, production: EstimateSource, queries_sql: str) -> PlanComparisonReport:
    """``before`` = production plan, ``after`` = shadow plan. Differences are fidelity gaps."""
    from preflight.shadow import ShadowExplainSource

    report = PlanComparisonReport(mode="verify")
    source = ShadowExplainSource(shadow)
    for q in _queries(queries_sql, report, msg("Sorgu", "Query")):
        p_plan, p_err = _explain(production, q)
        s_plan, s_err = _explain(source, q)
        if p_plan is None or s_plan is None:
            report.notes.append(Note("VERIFY_FAILED", f"{_label(q)}: {p_err or s_err}", Severity.WARNING))
            continue
        diff = diff_plans(_label(q), p_plan, s_plan)
        diff.verdict = "same" if same_shape(p_plan, s_plan) else "different"
        report.diffs.append(diff)
    same = sum(1 for d in report.diffs if d.verdict == "same")
    if report.diffs:
        level = Severity.INFO if same == len(report.diffs) else Severity.WARNING
        report.notes.append(Note("SHADOW_FIDELITY",
                                 msg(f"Gölge veritabanı {len(report.diffs)} sorgunun {same} tanesinde canlıyla aynı planı üretti.", f"The shadow database produced the same plan as production for {same} of {len(report.diffs)} queries."),
                                 level))
    report.shadow = shadow_summary(shadow)
    return report


def shadow_summary(shadow) -> dict[str, Any]:
    r = shadow.report
    return {
        "objects_created": r.created,
        "objects_failed": r.failed,
        "objects_skipped": r.skipped,
        "stats_problems": r.stats_problems,
        "settings_applied": r.settings_applied,
        "notes": [{"code": n.code, "message": n.message, "severity": n.severity.value} for n in r.notes],
    }
