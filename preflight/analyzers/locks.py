"""Lock analysis: which table locks a statement takes, what they block, for how long.

Lock levels come from lock_catalog.py (each rule carries its provenance). Locks set
off indirectly - FK checks, FK cascades, trigger writes - are included and marked
``conditional`` when they only happen if rows are actually affected.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, NamedTuple

from preflight.i18n import msg

from dataclasses import dataclass, field, replace

from pglast import ast as _ast, enums as _enums, parse_sql as _parse_sql

from preflight.analyzers.impact import CascadeNode, ImpactAnalyzer, ImpactReport
from preflight.analyzers.lock_catalog import (
    DEFAULT_KEY_WIDTH,
    DEFAULT_THROUGHPUT,
    GIN_VALUE_FACTOR,
    HASH_DUPLICATE_SECONDS,
    NUMERIC_KEY_EXTRA,
    TEXT_KEY_EXTRA,
    INDEX_TUPLE_OVERHEAD,
    IndexSpec,
    STATEMENT_LOCKS,
    Throughput,
    LockMode,
    LockRule,
    Work,
    alter_subcommand_lock,
    alter_subcommand_work,
    blocked_operations,
    conflicts,
)
from preflight.analyzers import catalog_statements, constraint_names, dependents, event_triggers, functions, hidden_calls, inheritance, partitions, refused, view_writes
from preflight.analyzers.resolver import Resolver, TypeChange
from preflight.analyzers.resources import ResourceEstimate, estimate_resources, fmt_bytes
from preflight.analyzers.triggers import ROW_OPERATIONS, InnerStatement, analyze_function_body
from preflight.common import Note, Severity
from preflight.metadata.models import Column, ForeignKey, Index, Table, View
from preflight.parser import parse as parse_sql_script
from preflight.parser.models import ParsedStatement, StatementCategory, TableRef, cut

LONG_LOCK_SECONDS = 1.0
def _WORK_TR() -> dict:
    # a function, not a constant: messages follow the current language
    return {
    Work.NONE: msg("tabloda iş yok", "no work on the table"), Work.METADATA: msg("yalnızca katalog değişikliği", "catalog change only"), Work.ROWS: msg("satır işleme", "row processing"),
    Work.SCAN: msg("tam tablo taraması", "full table scan"), Work.INDEX_BUILD: msg("indeks oluşturma", "index build"), Work.REWRITE: msg("tablo yeniden yazımı", "table rewrite"),
    Work.UNKNOWN: msg("bilinmiyor", "unknown"),
}
def _equivalent_index(ix, method: str, columns: list[str], unique: bool) -> bool:
    """An existing partition index that CREATE INDEX on the parent would attach: same method,
    plain columns in the same order, same uniqueness, no predicate, valid, not attached to
    another parent index, and not backing a constraint."""
    from preflight.parser.parse import plain_index_columns

    if (ix.method or "").lower() != method or list(ix.columns) != columns or bool(ix.is_unique) != unique \
            or ix.is_partial or not ix.is_valid or ix.is_inherited or ix.is_primary or ix.constraint:
        return False
    try:
        stmt = _parse_sql(ix.definition)[0].stmt
    except Exception:   # noqa: BLE001 - an unparsable definition is simply not claimed as equivalent
        return False
    return isinstance(stmt, _ast.IndexStmt) and plain_index_columns(stmt) \
        and not getattr(stmt, "nulls_not_distinct", False)


_WORK_ORDER = [Work.NONE, Work.METADATA, Work.ROWS, Work.SCAN, Work.INDEX_BUILD, Work.REWRITE]
# below this many extra seconds the cold-cache figure is not worth showing
COLD_MIN_SECONDS = 1.0

_SPEED_KEYS = {Work.SCAN: "scan_mb_per_s", Work.INDEX_BUILD: "index_build_mb_per_s", Work.REWRITE: "rewrite_mb_per_s"}


@dataclass
class TableLock:
    table: str
    mode: str
    level: int
    provenance: str
    reasons: list[str] = field(default_factory=list)
    conditional: bool = False
    # a partition of a table that the statement names: locked unless partition pruning leaves it out, which is not
    # worked out here. The gate checks it.
    may_be_pruned: bool = False


@dataclass
class RowLockInfo:
    table: str
    kind: str
    estimated_rows: float | None


@dataclass
class DurationEstimate:
    seconds: float | None
    work: str
    basis: str
    confidence: str = "low"
    # computed with a built-in speed: those are deliberately slow (the benchmark measured 4-16x faster
    # on its machine, benchmarks/RESULTS.md), so the value is an upper bound rather than an estimate
    default_speed: bool = False
    # with the median speeds measured on production instead of the cautious ones (50% of the median,
    # 25% with one or two samples): what the statement typically takes. None when a speed was not
    # measured. The risk level still uses ``seconds``.
    expected_seconds: float | None = None
    # when ``default_speed``: what the statement took on a fast server with the data in memory (lock_catalog.FAST_SERVER).
    # A typical value for such a server, not a lower bound; the risk level does not use it.
    fast_seconds: float | None = None
    # with a cold cache: the duration plus one random disk read per page the plan's index searches read
    # (random_read_ms). None when the plan has no index searches worth it.
    cold_seconds: float | None = None
    # a foreign key is verified, or a partition attached or detached: the time is no measure of the speed at
    # which the statement's own table is read (calibration skips it)
    verifies_foreign_key: bool = False
    # DML: the part of ``seconds`` that grows with the row count (the full scans that find the rows do not)
    rows_seconds: float | None = None
    # (speed key, MB) the figure divided, for index builds: calibration turns past runs into speeds with it
    work_mb: tuple[tuple[str, float], ...] = ()
    random_reads: float | None = None
    # with production's cache hit ratios: the reads the table's history suggests, and the duration with them
    likely_reads: float | None = None
    likely_cold_seconds: float | None = None
    # when the row estimate may be too low (impact.rows_may_be_low_by): the duration with that many
    # rows; None otherwise
    upper_seconds: float | None = None

    def settle(self, throughput: Throughput) -> None:
        """``expected_seconds`` was added up with Throughput.usual_for: say which figure it is."""
        usual, self.expected_seconds = self.expected_seconds, None
        if not self.seconds or usual is None:
            return
        if not self.default_speed:
            self.expected_seconds = usual if throughput.source == "ölçüldü" else None
        elif usual < self.seconds:
            self.fast_seconds = usual

    @property
    def usual_seconds(self) -> float | None:
        """The figure below ``seconds``, if there is one."""
        return self.fast_seconds if self.default_speed else self.expected_seconds


@dataclass
class BlockedWorkload:
    """Production queries that would wait behind a lock (rates from pg_stat_statements)."""

    table: str
    blocks: str                       # all | writes
    queries_per_s: float              # average rate of the blocked kinds of queries
    seconds: float | None             # how long the lock is held (None: unknown)
    blocked_queries: float | None     # queries_per_s * seconds
    observed_seconds: float
    conditional: bool
    message: str


@dataclass
class LockReport:
    tables: list[TableLock] = field(default_factory=list)
    strongest: str | None = None
    blocked_operations: list[str] = field(default_factory=list)
    row_locks: list[RowLockInfo] = field(default_factory=list)
    duration: DurationEstimate | None = None
    held_until: str = "statement"   # statement | transaction
    workload: list[BlockedWorkload] = field(default_factory=list)
    resources: ResourceEstimate | None = None
    notes: list[Note] = field(default_factory=list)
    complete: bool = True
    # why ``tables`` may not list every lock the statement takes; empty when it does. ``preflight gate`` does not say
    # "go" on a statement that has any. ``complete`` is also False when only the duration is unknown.
    locks_unknown: list[str] = field(default_factory=list)

    def warn(self, code: str, message: str, *, incomplete: bool = False, locks_known: bool = False) -> None:
        """``incomplete``: something is missing from the analysis - a lock, unless ``locks_known`` says it is only the
        duration."""
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.WARNING))
        if incomplete:
            self.complete = False
            if not locks_known and message not in self.locks_unknown:
                self.locks_unknown.append(message)

    def error(self, code: str, message: str) -> None:
        self.notes.append(Note(code, message, Severity.ERROR))

    def info(self, code: str, message: str) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.INFO))


class _FkCheck(NamedTuple):
    """A foreign key whose existing rows a statement verifies."""

    name: str
    child: str
    columns: tuple[str, ...]
    parent: str
    parent_columns: tuple[str, ...]
    again: bool = False      # already valid, verified again by a rewrite
    validated: bool = False
    enforced: bool = True


@dataclass
class _Cost:
    """The time of several pieces of work, added up."""

    seconds: float = 0.0
    expected: float | None = 0.0
    parts: list[str] = field(default_factory=list)
    default_speed: bool = False
    unknown: set[str] = field(default_factory=set)      # tables whose size is not known

    def add(self, seconds: float, expected: float | None, default_speed: bool) -> None:
        self.seconds += seconds
        self.expected = self.expected + expected if self.expected is not None and expected is not None else None
        self.default_speed = self.default_speed or default_speed


class _FkSide(NamedTuple):
    mb: float
    rows: float
    entry_mb: float          # the keys of its rows as B-tree entries


@dataclass
class ScriptContext:
    in_transaction: bool = False
    lock_timeout_set: bool = False


class _LockSet:
    def __init__(self) -> None:
        self.locks: dict[str, TableLock] = {}

    def add(self, table: str, rule: LockRule, reason: str, *, conditional: bool = False, may_be_pruned: bool = False) -> None:
        current = self.locks.get(table)
        if current is None:
            self.locks[table] = TableLock(table, rule.mode.label, int(rule.mode), rule.provenance, [reason], conditional, may_be_pruned)
            return
        if reason not in current.reasons:
            current.reasons.append(reason)
        current.conditional = current.conditional and conditional
        current.may_be_pruned = current.may_be_pruned and may_be_pruned
        if int(rule.mode) > current.level:
            current.mode, current.level, current.provenance = rule.mode.label, int(rule.mode), rule.provenance


# ALTER TABLE subcommands that also lock the sequence of an identity (or serial) column
_SEQUENCE_LOCKS = {"AT_DropColumn": "OWNED SEQUENCE", "AT_DropIdentity": "OWNED SEQUENCE", "AT_AlterColumnType": "ALTER SEQUENCE",
                   "AT_SetIdentity": "ALTER SEQUENCE"}


# ALTER TABLE subcommands on a partitioned table that lock only the parent, measured in pg_locks on
# PostgreSQL 18.7 (tests/test_partitions.py). Subcommands not listed are assumed to reach every
# partition: a lock too many is a cautious answer, a missing one is a wrong "go".
_NOT_RECURSING = {
    "AT_AttachPartition", "AT_DetachPartition", "AT_ReplicaIdentity", "AT_SetTableSpace", "AT_ChangeOwner",
    "AT_SetOptions", "AT_ResetOptions", "AT_SetCompression", "AT_SetAccessMethod",
    "AT_EnableRowSecurity", "AT_DisableRowSecurity", "AT_ForceRowSecurity", "AT_NoForceRowSecurity",
}   # ENABLE/DISABLE TRIGGER does reach the partitions when the parent has triggers


def _together(table: Table, children: list[Table]) -> Table:
    """``table`` with the size of its inheritance children added; an unknown size makes the total unknown."""
    if not children:
        return table
    every = [table, *children]

    def total(name: str) -> int | None:
        sizes = [getattr(t, name) for t in every]
        return None if None in sizes else sum(sizes)

    return replace(table, size_bytes=total("size_bytes"), total_size_bytes=total("total_size_bytes"),
                   relpages=sum(max(t.relpages, 0) for t in every),
                   reltuples=-1 if any(t.reltuples < 0 for t in every) else sum(t.reltuples for t in every))


_SYSTEM_SCHEMAS = {"pg_catalog", "information_schema", "pg_toast"}
# subcommands that evaluate their expression for the rows (SET DEFAULT only stores it; NOT VALID puts it off)
_RUNS_EXPRESSIONS = {"AT_AddColumn", "AT_AlterColumnType", "AT_AddConstraint", "AT_SetExpression"}


def _rule(mode: LockMode, provenance: str) -> LockRule:
    return LockRule(mode, provenance)


def _changes_schema(stmt: ParsedStatement) -> bool:
    """Whether what comes after the statement meets another schema; a temporary table is the code's own."""
    if stmt.category is not StatementCategory.DDL or stmt.statement_type in {"TRUNCATE", "REFRESH MATERIALIZED VIEW", "ANALYZE", "VACUUM", "REINDEX"}:
        return False
    node = _parse_sql(stmt.sql)[0].stmt
    made = getattr(node, "relation", None) or getattr(getattr(node, "into", None), "rel", None)
    return getattr(made, "relpersistence", None) != "t"


class LockAnalyzer:
    def __init__(self, resolver: Resolver, throughput: Throughput | None = None) -> None:
        self.resolver = resolver
        self.throughput = throughput or DEFAULT_THROUGHPUT
        # constraints the script added: (table, name) -> the foreign key, None for another kind of constraint
        self._script_constraints: dict[tuple[str, str | None], _FkCheck | None] = {}
        # INHERIT (True) and NO INHERIT (False) of the script: (parent, child)
        self._inherit_changes: dict[tuple[str, str], bool] = {}
        # functions the script creates or replaces: the snapshot does not describe them
        self.redefined: set[str] = resolver.functions_in_script
        # the queries of the materialized views it creates
        self.script_queries: dict[str, ParsedStatement] = {}
        # views the script creates or replaces: the tables under them are not followed
        self.views_in_script: set[str] = set()
        self._said_no_event_triggers = False
        self._inside: frozenset[tuple] = frozenset()    # the function statements that are being followed
        self._own: set[str] = set()                     # the tables that the body around them creates
        resolver.tracked += [self._script_constraints, self._inherit_changes, self.script_queries, self.views_in_script]

    def analyze(
        self, stmt: ParsedStatement, impact: ImpactReport | None, ctx: ScriptContext,
        measured: Work | None = None, rebuilt: set[str] | None = None, effects: Any = None,
    ) -> LockReport | None:
        """``measured``: the work the statement really did in the shadow database (if known);
        it replaces the rule-based estimate used for the lock duration. ``rebuilt``: the existing
        indexes it rebuilt there. ``effects``: everything that was measured there."""
        if stmt.category is StatementCategory.TRANSACTION or stmt.statement_type in {"SET", "RESET", "SHOW"}:
            setting = LockReport(held_until="transaction" if ctx.in_transaction else "statement")
            refused.check_setting(self, stmt, setting)
            return setting if setting.notes else None
        report = LockReport(held_until="transaction" if ctx.in_transaction else "statement")
        locks = _LockSet()
        gone = frozenset(self.resolver.dropped_constraints)
        work, work_table, work_notes = self._dispatch(stmt, impact, ctx, locks, report)
        self._ddl_calls(stmt, measured or work, work_table, locks, report)
        self._event_triggers(stmt, measured or work, locks, report)
        self._row_types(stmt, locks)
        self._missing_tables(stmt, locks, report)
        refused.check(self, stmt, report, work, gone)

        report.tables = sorted(locks.locks.values(), key=lambda l: (-l.level, l.table))
        if report.tables:
            strongest = LockMode(report.tables[0].level)
            report.strongest = strongest.label
            report.blocked_operations = blocked_operations(strongest)
        if measured is not None and work not in (Work.ROWS, Work.NONE):
            if work_table is None and stmt.ddl is not None and stmt.ddl.target_table is not None:
                work_table = self.resolver.table(stmt.ddl.target_table)
            work, work_notes = measured, []
            report.info("WORK_MEASURED", msg(f"Yapılacak iş gölge veritabanında ölçüldü: {_WORK_TR()[measured]}.", f"The work was measured in the shadow database: {_WORK_TR()[measured]}."))
        for note in work_notes:
            report.info("WORK_CAVEAT", note)
        changes = self.resolver.type_changes(stmt.ddl, rebuilt) if work is Work.INDEX_BUILD and stmt.ddl else []
        specs = self._index_specs(stmt, work_table, changes) if work is Work.INDEX_BUILD else None
        if specs:
            work_table = self._with_new_collations(changes, work_table)
        others = self._children_work(stmt, work, work_table, measured is not None)
        if work in (Work.SCAN, Work.REWRITE):       # the same work on the children: one table of their total size
            work_table = _together(work_table, [t for t, w in others if w is work])
            others = [(t, w) for t, w in others if w is not work]
        report.duration = self._duration(work, work_table, impact, specs)
        for child, child_work in others:
            self._add_child(stmt, child, child_work, report.duration)
        if any(c is not None and c.rechecked for c in changes):
            self._add_check_scan(report.duration, work_table)
        if stmt.ddl is not None and stmt.ddl.operation == "ALTER TABLE" and work_table is not None:
            self._add_foreign_keys(stmt.ddl, work_table, work, report)
            names = {fk.name for fk in self.resolver.foreign_keys_from(work_table)}
            report.duration.verifies_foreign_key = bool(self._foreign_keys_verified(stmt.ddl, work_table)[0]) or any(
                s.raw_type == "AT_ValidateConstraint" and s.target in names for s in stmt.ddl.subcommands)
        partition_work = self._partition_duration(stmt, effects, report)
        if partition_work is not None:
            report.duration = partition_work
        report.duration.settle(self.throughput)
        report.workload = self._blocked_workload(report)
        report.resources = self._resources(stmt, work, work_table, impact, report)
        self._advice(report, ctx)
        return report

    def _row_types(self, stmt: ParsedStatement, locks: _LockSet) -> None:
        """A column can have the row type of a table (https://www.postgresql.org/docs/18/rowtypes.html); making one reads
        that table's columns under ACCESS SHARE."""
        builtin = getattr(self.resolver.snapshot, "type_names", None)
        if stmt.ddl is None or builtin is None or stmt.ddl.operation not in {"CREATE TABLE", "CREATE FOREIGN TABLE", "ALTER TABLE", "CREATE TYPE"}:
            return
        node = _parse_sql(stmt.sql)[0].stmt
        columns = [getattr(e, "def_", None) or e for e in
                   getattr(node, "tableElts", None) or getattr(node, "cmds", None) or getattr(node, "coldeflist", None) or ()]
        for column in columns:
            if not isinstance(column, _ast.ColumnDef) or column.typeName is None or column.typeName.pct_type:
                continue
            *schema, name = [n.sval for n in column.typeName.names]
            if schema == ["pg_catalog"] or (not schema and f"pg_catalog.{name}" in builtin):
                continue
            table, there = self.resolver.relation(TableRef(name, schema[0] if schema else None))
            if there and self.resolver.relation_kinds[table] in "rpvm":
                locks.add(table, STATEMENT_LOCKS["ROW TYPE"], msg("kolon tipi", "column type"))

    def _event_triggers(self, stmt: ParsedStatement, work: Work, locks: _LockSet, report: LockReport) -> None:
        objects = self.resolver.objects
        if getattr(self.resolver.snapshot, "event_triggers", None) is None and not self._said_no_event_triggers:
            if event_triggers.command_tags(_parse_sql(stmt.sql)[0].stmt):
                self._said_no_event_triggers = True
                report.info("EVENT_TRIGGERS_NOT_CAPTURED",
                            msg("Snapshot eski bir sürümle alınmış ve event trigger'ları içermiyor; varsa DDL ifadelerinde onlar da çalışır ve "
                                "kendi tablolarını kilitler. Snapshot'ı yeniden alın.",
                                "The snapshot was taken by an older version and has no event triggers; if there are any, DDL statements run them "
                                "too, and they lock their own tables. Take the snapshot again."))
        for trigger in event_triggers.fired_by(stmt, work, self.resolver):
            where = f"event trigger {trigger.name}"
            effects = event_triggers.effects(trigger, self.resolver)
            if effects is None:
                owner = trigger.extension or trigger.function
                report.info("EVENT_TRIGGER_EXTENSION",
                            msg(f"Bu ifade {trigger.name} event trigger'ını ({owner}) da çalıştırır. Eklentilerin ve C fonksiyonlarının gövdesine "
                                "bakılmaz; tablo kilitlemediği varsayıldı.",
                                f"This statement also runs the event trigger {trigger.name} ({owner}). The bodies of extensions and C functions are "
                                "not looked into; it was assumed to lock no table."))
                continue
            if effects.may_raise:
                report.info("EVENT_TRIGGER_MAY_RAISE",
                            msg(f"{trigger.name} event trigger'ı ({trigger.function}) belirli koşullarda hata fırlatıp ifadeyi iptal edebilir.",
                                f"The event trigger {trigger.name} ({trigger.function}) can raise an error under certain conditions and abort the statement."))
            self._effects(effects, where, locks, report)

    def _ddl_calls(self, stmt: ParsedStatement, work: Work, table: Table | None, locks: _LockSet, report: LockReport) -> None:
        """The functions that a statement other than INSERT, UPDATE, DELETE and MERGE runs without naming them."""
        ddl, r, sources = stmt.ddl, self.resolver, []
        if ddl is None:
            return
        if ddl.operation == "CREATE TABLE" and stmt.functions_called:      # only looked at, but that can run an IMMUTABLE one
            planned = functions.follow(stmt.functions_called, r)
            self._effects(functions.Effects(reads=planned.reads), "CREATE TABLE", locks, report)
        if table is None and ddl.target_table is not None:
            table = r.table(ddl.target_table)
        if table is not None:
            only = None
            if ddl.operation.startswith("REINDEX") and ddl.object_type == "INDEX" and ddl.object_name:
                only = TableRef.parse(ddl.object_name).name
            below = [table, *r.descendants(table), *hidden_calls.children(r, table)]
            if work is Work.REWRITE or ddl.operation.startswith("REINDEX") or ddl.operation == "ANALYZE":
                sources += [s for t in below for s in hidden_calls.of_indexes(r, t, only)]
            if ddl.operation == "ANALYZE":
                sources += [s for t in below for s in hidden_calls.of_statistics(r, t)]
        for sub in ddl.subcommands:
            if sub.raw_type in {"AT_AddColumn", "AT_AlterColumnType"}:
                default = sub.raw_type == "AT_AddColumn" and not (sub.details.get("default") or sub.details.get("has_default"))
                sources += hidden_calls.of_domain(r, sub.details.get("type") or sub.details.get("new_type"), default=default)
            if sub.raw_type == "AT_AttachPartition" and table is not None:
                sources += hidden_calls.of_partition_key(table)
        for where, effects in hidden_calls.follow(r, sources):
            self._effects(effects, where, locks, report)

    def _copied_defaults(self, stmt: ParsedStatement, locks: "_LockSet") -> None:
        """INHERITS, PARTITION OF and LIKE ... INCLUDING DEFAULTS read the sequences that the copied defaults name."""
        node = _parse_sql(stmt.sql)[0].stmt
        if not isinstance(node, _ast.CreateStmt):
            return
        sources = [*(node.inhRelations or ()), *(e.relation for e in node.tableElts or () if isinstance(e, _ast.TableLikeClause)
                                                 and e.options & _enums.TableLikeOption.CREATE_TABLE_LIKE_DEFAULTS)]
        names = {self.resolver.relation(TableRef(s.relname, s.schemaname))[0] for s in sources}
        objects = self.resolver.objects
        for sequence in sorted({e.on for e in objects.edges if e.kind == "default" and e.relation in names and e.on_kind == "relation"
                                and objects.kind_of(e.on, self.resolver) == "S"}):
            locks.add(sequence, STATEMENT_LOCKS["CREATE TABLE LIKE"], msg("kopyalanan varsayılan değer onu kullanıyor", "a copied default uses it"))

    def _missing_tables(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport) -> None:
        """A table that neither the snapshot nor the script has: its foreign keys, partitions, children, triggers and
        size are not known, so neither is what else the statement locks, nor for how long."""
        ddl, r = stmt.ddl, self.resolver
        reads = [ref for ref in stmt.tables_read if ref.schema not in _SYSTEM_SCHEMAS and (ref.schema or not ref.name.startswith("pg_"))]
        if ddl is not None and ddl.object_type == "SEQUENCE":       # nothing hangs on a sequence
            reads = [ref for ref in reads if ref.qualified != ddl.object_name]
        refs = [*reads, *stmt.tables_written]
        if ddl is not None and ddl.object_type != "SEQUENCE":
            refs += [ddl.target_table] if ddl.target_table is not None else []
            named = ddl.options.get("on_table") or []
            if ddl.operation in {"DROP TABLE", "DROP VIEW", "DROP MATERIALIZED VIEW"}:
                named = [*named, *ddl.options["objects"]]
            refs += [TableRef.parse(name) for name in named]
        for ref in refs:
            name, exists = r.relation(ref)
            if self._own and self._made_inside(ref.qualified, self._own):
                continue
            if exists or r.is_created_in_script(ref) or name in r.indexes_in_script or name in self.views_in_script or name not in locks.locks \
                    or (name in r.objects.created and r.objects.kind_of(name, r) == "S"):
                continue
            why = r.why_unsure(ref)
            if why is not None:
                report.warn("TABLE_NOT_IN_SNAPSHOT",
                            msg(f"{why}; kilitlenecek tablo ve süre bilinmiyor. Tabloyu şema adıyla yazın.",
                                f"{why}; the table to be locked and the duration are unknown. Write the table with its schema."), incomplete=True)
            elif ddl is not None and ddl.options.get("if_exists") and cut(name)[0] in r.snapshot.schemas:
                report.info("TABLE_NOT_IN_SNAPSHOT",
                            msg(f"{name} snapshot'ta yok; canlıda da yoksa IF EXISTS sayesinde ifade bir şey yapmaz.",
                                f"{name} is not in the snapshot; if production does not have it either, IF EXISTS makes the statement do nothing."))
            else:
                report.warn("TABLE_NOT_IN_SNAPSHOT",
                            msg(f"{name} snapshot'ta yok; FK'leri, bölümleri ve boyutu bilinmiyor: başka tablolar da kilitlenebilir ve süre "
                                "daha uzun olabilir.",
                                f"{name} is not in the snapshot; its foreign keys, partitions and size are unknown: other tables may be "
                                "locked too, and it may take longer."), incomplete=True)

    def _opaque_calls(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport, resolver: Resolver | None = None) -> None:
        """The functions a statement runs may lock any table; see functions.py for which ones cannot."""
        self._opaque_functions(stmt.functions_called, stmt.statement_type, locks, report, resolver)

    def _opaque_functions(self, names: Iterable[str], where: str, locks: _LockSet, report: LockReport, resolver: Resolver | None = None,
                          quiet: bool = False) -> None:
        """``names`` that may write: what their bodies lock, and which of them cannot be read. ``quiet``: the impact report
        already says that."""
        lookup, opaque = resolver or self.resolver, []
        for name in dict.fromkeys(names):
            labels = functions.may_write([name], lookup, self.redefined)
            if not labels:
                continue
            effects = functions.follow([name], self.resolver, resolver)
            self._effects(replace(effects, unknown=()), where, locks, report)
            self._schema_changes(effects, f"{name}()", report)
            if not effects.functions or effects.unknown or effects.external or len(functions.search_paths(lookup)) > 1:
                opaque += [*labels, *(u for u in effects.unknown if u not in effects.functions)]
        if opaque:
            names = ", ".join(dict.fromkeys(opaque))
            if quiet:
                report.locks_unknown.append(msg(f"Çağrılan fonksiyonların ({names}) alacağı kilitler bilinmiyor.",
                                                f"The locks taken inside the called functions ({names}) are unknown."))
                return
            report.warn("FUNCTION_LOCKS_UNKNOWN",
                        msg(f"Çağrılan fonksiyonların ({names}) alacağı kilitler bilinmiyor.",
                            f"The locks taken inside the called functions ({names}) are unknown."), incomplete=True)

    # ----------------------------------------------------------------- dispatch

    def _dispatch(self, stmt, impact, ctx, locks: _LockSet, report: LockReport):
        ddl = stmt.ddl
        op = ddl.operation if ddl else stmt.statement_type
        q = self.resolver.qualified

        if stmt.category in (StatementCategory.QUERY, StatementCategory.DML) or stmt.node_type == "ExplainStmt":
            return self._dml(stmt, impact, locks, report)

        if op == "TRUNCATE":
            for m in stmt.modifications:
                locks.add(q(m.table), STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE")
                self._to_partitions(m.table, STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE", locks, report)
                children = self._to_children(m.table, STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE", locks, report)
                while m.cascade and children:       # CASCADE also empties the tables that reference a child
                    child = self.resolver.table(children.pop())
                    for fk in self.resolver.foreign_keys_referencing(child) if child is not None else []:
                        name = f"{fk.schema}.{fk.table}"
                        if name not in locks.locks:
                            children.append(name)
                        locks.add(name, STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE CASCADE")
            if impact:
                self._cascade_locks(impact.cascade, locks, report)
            if ddl.options.get("restart_identity"):
                for name in list(locks.locks):
                    for sequence in self.resolver.owned_sequences(name):
                        locks.add(sequence, STATEMENT_LOCKS["OWNED SEQUENCE"], "RESTART IDENTITY")
            report.info("TRUNCATE_FAST", msg("TRUNCATE dosyaları değiştirir; süre tablo boyutundan bağımsızdır ama kilit ACCESS EXCLUSIVE'dir.", "TRUNCATE swaps the files; its duration does not depend on the table size, but the lock is ACCESS EXCLUSIVE."))
            return Work.METADATA, None, []

        if op == "CREATE INDEX":
            key = "CREATE INDEX CONCURRENTLY" if ddl.options.get("concurrent") else "CREATE INDEX"
            locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], key)
            if ddl.object_name and ddl.options.get("if_not_exists") and self.resolver.objects.exists(
                    f"{q(ddl.target_table).rpartition('.')[0]}.{ddl.object_name}", self.resolver):
                report.info("ALREADY_EXISTS", msg(f"{ddl.object_name} zaten var; IF NOT EXISTS yüzünden ifade bir şey yapmaz.",
                                                  f"{ddl.object_name} already exists; because of IF NOT EXISTS the statement does nothing."))
                return Work.METADATA, None, []
            if ddl.object_name:
                self.resolver.indexes_in_script.add(f"{q(ddl.target_table).rpartition('.')[0]}.{ddl.object_name}")
            self._stable_functions(stmt.functions_called, locks, report)
            indexed = self.resolver.table(ddl.target_table)
            if indexed is not None and indexed.kind == "p" and not ddl.options.get("concurrent"):
                if ddl.target_table.only:
                    # ON ONLY: an invalid index on the parent alone, catalog only (pg_locks on 18.7:
                    # SHARE on the parent, nothing on the partitions)
                    return Work.METADATA, indexed, []
                # the index is built on every partition, each under SHARE (pg_locks on 18.7)
                self._to_partitions(ddl.target_table, STATEMENT_LOCKS[key], key, locks, report)
                return Work.INDEX_BUILD, self._without_attached(indexed, ddl.options, report), []
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "CREATE INDEX CONCURRENTLY")
                indexed = self.resolver.table(ddl.target_table)
                if indexed is not None and indexed.kind == "p":
                    # "Concurrent builds for indexes on partitioned tables are currently not supported."
                    # (https://www.postgresql.org/docs/18/sql-createindex.html)
                    report.error("CONCURRENT_INDEX_PARTITIONED",
                                 msg(f"{indexed.qualified} bölümlenmiş bir tablo; CREATE INDEX CONCURRENTLY bölümlenmiş "
                                     "tablolarda desteklenmez ve hata verir. İndeksi ON ONLY ile üst tabloda, "
                                     "CONCURRENTLY ile her bölümde oluşturup ALTER INDEX ... ATTACH PARTITION ile bağlayın.",
                                     f"{indexed.qualified} is a partitioned table; CREATE INDEX CONCURRENTLY is not supported "
                                     "on partitioned tables and fails. Create the index ON ONLY the parent, CONCURRENTLY on "
                                     "each partition, and connect them with ALTER INDEX ... ATTACH PARTITION."))
                report.info(
                    "CONCURRENT_WAITS",
                    msg("CONCURRENTLY: yazmaları bloklamaz ama tabloyu iki kez tarar ve başlamadan önce "
                    "o an açık olan tüm transaction'ların bitmesini bekler. Başarısız olursa geride "
                    "INVALID bir indeks kalır.", "CONCURRENTLY: does not block writes, but scans the table twice and, before starting, waits for "
"every transaction open at that moment to finish. If it fails, an INVALID index is left "
"behind."),
                )
            return Work.INDEX_BUILD, self.resolver.table(ddl.target_table), []

        if op == "DROP INDEX":
            key = "DROP INDEX CONCURRENTLY" if ddl.options.get("concurrent") else "DROP INDEX"
            for name in ddl.options.get("objects", []):
                found, full = self.resolver.index(name), self.resolver.relation(name)[0]
                table = self.resolver.objects.index_tables.get(full)        # the script made it, or gave it this name
                if table is not None or (found is None and full in self.resolver.indexes_in_script):
                    if ddl.options.get("cascade") and (was := self.resolver.renamed_index(full)) is not None and was[1].is_unique and not was[1].constraint:
                        self._foreign_keys_go(was[0], "DROP INDEX", *self._references(was[0], was[1].name, was[1].name), locks, report)
                    if table is not None:
                        locks.add(table, STATEMENT_LOCKS[key], f"{key} {name}")
                        self._to_partitions(TableRef.parse(table), STATEMENT_LOCKS[key], f"{key} {name}", locks, report)
                    continue
                if found is None:
                    report.warn("INDEX_NOT_IN_SNAPSHOT", msg(f"{name} indeksi snapshot'ta yok; kilitlenecek tablo bilinmiyor.", f"Index {name} is not in the snapshot; the table to be locked is unknown."),
                                # IF EXISTS on an index that a covered schema does not have: nothing is dropped
                                incomplete=True, locks_known=bool(ddl.options.get("if_exists"))
                                and cut(self.resolver.relation(name)[0])[0] in self.resolver.snapshot.schemas)
                    continue
                locks.add(found[0].qualified, STATEMENT_LOCKS[key], f"{key} {name}")
                if found[0].kind == "p":        # every partition is locked before the index goes, attached index or not
                    self._to_partitions(TableRef.parse(found[0].qualified), STATEMENT_LOCKS[key], f"{key} {name}", locks, report)
                if ddl.options.get("cascade") and found[1].is_unique and not found[1].constraint:       # without CASCADE: refused.py
                    self._foreign_keys_go(found[0], "DROP INDEX", *self._references(found[0], found[1].name, found[1].name), locks, report)
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "DROP INDEX CONCURRENTLY")
            return Work.METADATA, None, []

        if stmt.statement_type == "REINDEX":
            key = "REINDEX CONCURRENTLY" if ddl.options.get("concurrent") else "REINDEX"
            table = None
            if ddl.object_type == "TABLE" and ddl.target_table is not None:
                table = self.resolver.table(ddl.target_table)
                locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], key)
                self._to_partitions(ddl.target_table, STATEMENT_LOCKS[key], key, locks, report)
                if table is not None and key == "REINDEX":
                    # the partitions are rebuilt too, inheritance children are not
                    catalog_statements.index_locks([table, *(self.resolver.descendants(table) if table.kind == "p" else [])], locks)
            elif ddl.object_type == "INDEX" and ddl.object_name:
                found = self.resolver.index(ddl.object_name)
                if found:
                    table = found[0]
                    locks.add(table.qualified, STATEMENT_LOCKS[key], f"{key} INDEX")
                    if key == "REINDEX":
                        locks.add(f"{table.schema}.{found[1].name}", STATEMENT_LOCKS["REINDEX (index)"], "REINDEX INDEX")
            elif ddl.object_type in {"SCHEMA", "DATABASE"}:     # one table after the other, each in its own transaction
                every = [t for t in self.resolver.tables if t.kind in {"r", "m"}
                         and (ddl.object_type == "DATABASE" or t.schema == ddl.object_name)]
                for t in every:
                    locks.add(t.qualified, STATEMENT_LOCKS[key], f"{key} {ddl.object_type}")
                if key == "REINDEX":
                    catalog_statements.index_locks(every, locks)
                if ddl.object_type == "SCHEMA" and ddl.object_name in self.resolver.snapshot.schemas:
                    if ddl.options.get("concurrent"):
                        self._not_in_tx(ctx, report, "REINDEX CONCURRENTLY")
                    return Work.INDEX_BUILD, None, []
            if table is None:
                report.warn("LOCKS_UNKNOWN", msg(f"REINDEX {ddl.object_type}: etkilenen tablolar belirlenemedi.", f"REINDEX {ddl.object_type}: could not determine the affected tables."), incomplete=True)
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "REINDEX CONCURRENTLY")
            return Work.INDEX_BUILD, table, []

        if op in {"VACUUM", "ANALYZE"}:
            full = op == "VACUUM" and ddl.options.get("full")
            key = "VACUUM FULL" if full else op
            refs = stmt.tables_written or stmt.tables_read
            for ref in refs:
                locks.add(q(ref), STATEMENT_LOCKS[key], key)
                # partitions and inheritance children are processed too, unless ONLY (sql-vacuum.html, sql-analyze.html)
                self._to_partitions(ref, STATEMENT_LOCKS[key], key, locks, report)
                self._to_children(ref, STATEMENT_LOCKS[key], key, locks, report)
                if op == "ANALYZE" and ref.only:    # it still samples the children, for the statistics of the whole tree
                    self._to_children(TableRef(ref.name, ref.schema), STATEMENT_LOCKS["ANALYZE ONLY (children)"], "ANALYZE ONLY", locks, report)
            if not refs:
                report.warn("ALL_TABLES", msg(f"{key} tablo belirtilmeden tüm tablolara uygulanır.", f"{key} without a table applies to every table."), incomplete=True)
            if op == "VACUUM":
                self._not_in_tx(ctx, report, "VACUUM")
            table = self.resolver.table(refs[0]) if len(refs) == 1 else None
            if full:
                return Work.REWRITE, table, []
            return (Work.SCAN if op == "VACUUM" else Work.NONE), table, (
                [] if op == "VACUUM" else [msg("ANALYZE tablonun yalnızca bir örneğini okur; genellikle kısa sürer.", "ANALYZE reads only a sample of the table; it is usually short.")]
            )

        if op == "CLUSTER":
            if ddl.target_table is None:
                report.warn("ALL_TABLES", msg("Tablo belirtilmeyen CLUSTER, daha önce kümelenmiş tüm tablolara uygulanır.", "CLUSTER without a table applies to every previously clustered table."), incomplete=True)
                return Work.REWRITE, None, []
            locks.add(q(ddl.target_table), STATEMENT_LOCKS["CLUSTER"], "CLUSTER")
            return Work.REWRITE, self.resolver.table(ddl.target_table), []

        if op == "REFRESH MATERIALIZED VIEW":
            key = op + (" CONCURRENTLY" if ddl.options.get("concurrent") else "")
            name = q(ddl.target_table)
            locks.add(name, STATEMENT_LOCKS[key], key)
            if not ddl.options.get("no_data"):
                self._stored_query(name, key, locks, report)
            return Work.REWRITE, self.resolver.table(ddl.target_table), [
                msg("Materialized view sorgusu baştan çalıştırılır; süre sorgunun maliyetine bağlıdır.", "The materialized view query runs again from scratch; the duration depends on the query's cost.")
            ]

        if op == "CREATE TRIGGER":
            if ddl.options.get("from"):
                locks.add(self.resolver.relation(ddl.options["from"])[0], STATEMENT_LOCKS["SELECT"], "CREATE CONSTRAINT TRIGGER ... FROM")
            locks.add(q(ddl.target_table), STATEMENT_LOCKS["CREATE TRIGGER"], "CREATE TRIGGER")
            if ddl.options.get("row"):      # a row trigger is created on every partition too
                self._to_partitions(ddl.target_table, STATEMENT_LOCKS["CREATE TRIGGER"], "CREATE TRIGGER", locks, report)
            return Work.METADATA, None, []

        if op == "COMMENT":
            if ddl.target_table is not None:
                locks.add(self.resolver.relation(ddl.target_table)[0], STATEMENT_LOCKS["COMMENT"], f"COMMENT ON {ddl.object_type}")
            elif "relation" in ddl.options:
                locks.add(self.resolver.relation(ddl.options["relation"])[0], STATEMENT_LOCKS["COMMENT"], f"COMMENT ON {ddl.object_type}")
            for name in ddl.options.get("on_table", []):
                locks.add(self.resolver.relation(name)[0], STATEMENT_LOCKS["COMMENT ON (table)"], f"COMMENT ON {ddl.object_type}")
            return Work.METADATA, None, []

        if stmt.statement_type in {"GRANT", "REVOKE"}:
            for ref in stmt.tables_read:
                locks.add(q(ref), STATEMENT_LOCKS["GRANT"], stmt.statement_type)
            return Work.METADATA, None, []

        if op == "LOCK TABLE":
            mode = LockMode[ddl.options["mode"].replace(" ", "_")]
            for ref in stmt.tables_read:
                locks.add(q(ref), _rule(mode, "pg_locks"), "LOCK TABLE")
                self._to_partitions(ref, _rule(mode, "pg_locks"), "LOCK TABLE", locks, report)
                self._to_children(ref, _rule(mode, "pg_locks"), "LOCK TABLE", locks, report)
                self.through_view(ref, _rule(mode, "pg_locks"), "LOCK TABLE", locks, report, runs=False)
            if not ctx.in_transaction:
                report.error("LOCK_OUTSIDE_TRANSACTION", msg("LOCK TABLE yalnızca bir transaction bloğu içinde kullanılabilir; aksi halde hata verir.", "LOCK TABLE can only be used inside a transaction block; otherwise it fails."))
            return Work.NONE, None, []

        if op in {"DROP TABLE", "DROP FOREIGN TABLE"}:
            return self._drop_table(stmt, locks, report)

        if op in {"CREATE TABLE", "CREATE FOREIGN TABLE"}:
            partition_parents = set(ddl.options.get("partition_of") or [])
            inherited = set(ddl.options.get("inherits") or []) - set(ddl.options.get("references") or [])
            like = set(ddl.options.get("like") or []) - set(ddl.options.get("references") or [])
            self._copied_defaults(stmt, locks)
            for ref in stmt.tables_read + [r for r in stmt.tables_written if r.qualified in partition_parents]:
                if ref.qualified in partition_parents:
                    locks.add(q(ref), STATEMENT_LOCKS["CREATE TABLE PARTITION OF"], "CREATE TABLE ... PARTITION OF")
                    parent = self.resolver.table(ref)
                    self._default_scan_locks(parent, msg("DEFAULT bölüm taranır", "DEFAULT partition is scanned"), locks, report)
                    self._partition_foreign_key_locks(parent, None, "CREATE TABLE ... PARTITION OF", locks, report)
                elif ref.qualified in inherited:
                    locks.add(q(ref), STATEMENT_LOCKS["INHERIT (parent)"], msg("INHERITS: üst tablo", "INHERITS: parent table"))
                elif ref.qualified in like:
                    locks.add(self.resolver.relation(ref)[0], STATEMENT_LOCKS["CREATE TABLE LIKE"], "LIKE")
                else:
                    locks.add(q(ref), STATEMENT_LOCKS["CREATE TABLE REFERENCES"], "REFERENCES (FK)")
                    self._to_partitions(ref, STATEMENT_LOCKS["CREATE TABLE REFERENCES"], "REFERENCES (FK)", locks, report)
            created = self._creates(stmt, ddl.target_table)
            for i, (name, columns, parent, parent_columns) in enumerate(ddl.options.get("foreign_keys") or []):
                if created is not None:
                    name = name or f"{cut(created)[2]}_{'_'.join(columns)}_fkey"
                    self._script_constraints[(created, name)] = _FkCheck(
                        name, created, columns, q(TableRef.parse(parent)), parent_columns, validated=True)
                    self.resolver.dropped_constraints.discard((created, name))
                    self.resolver.dropped_constraints.discard((created, ""))
            return Work.METADATA, None, []

        if op in {"CREATE TABLE AS", "CREATE MATERIALIZED VIEW", "CREATE VIEW", "CREATE OR REPLACE VIEW"}:
            # neither a view's query nor one WITH NO DATA is run (pg_locks on PostgreSQL 18)
            runs = "no_data" in ddl.options and not ddl.options["no_data"]
            if runs:
                self._opaque_calls(stmt, locks, report)
                self._stable_functions(stmt.functions_called, locks, report)
            if ddl.options.get("execute"):
                report.warn("LOCKS_UNKNOWN", msg("CREATE TABLE AS EXECUTE: hazırlanmış sorgunun okuduğu tablolar belirlenmiyor.",
                                                 "CREATE TABLE AS EXECUTE: the tables the prepared query reads are not determined."), incomplete=True)
            for ref in stmt.tables_read:
                locks.add(q(ref), STATEMENT_LOCKS["SELECT FOR" if stmt.row_locking else "SELECT"], op)
                if runs:
                    self._to_rows(ref, STATEMENT_LOCKS["SELECT"], op, locks, report)
                    self.through_view(ref, STATEMENT_LOCKS["SELECT"], op, locks, report)
            if runs:
                self._named_in_calls(stmt.sql, locks, report)
            if stmt.modifications:          # WITH x AS (DELETE ... RETURNING ...)
                self._dml(stmt, impact, locks, report)
            for ref in dependents.new_relations(stmt):
                name, exists = self.resolver.relation(ref)
                if op in {"CREATE VIEW", "CREATE OR REPLACE VIEW"}:
                    self.views_in_script.add(name)
                if op == "CREATE OR REPLACE VIEW" and exists:
                    locks.add(name, STATEMENT_LOCKS["REPLACE VIEW"], op)
                    continue
                name = self._creates(stmt, ref)
                if op == "CREATE MATERIALIZED VIEW" and name is not None:
                    self.script_queries[name] = stmt
            return (Work.NONE if "VIEW" in op and "MATERIALIZED" not in op else Work.SCAN), None, []

        if ddl is not None and ddl.operation.startswith("ALTER") and ddl.subcommands and ddl.target_table:
            return self._alter_table(stmt, locks, report, ctx)

        if ddl is not None and (ddl.operation.endswith(" RENAME") or ddl.operation.endswith(" SET SCHEMA")):
            key = "RENAME" if ddl.operation.endswith("RENAME") else "SET SCHEMA"
            if ddl.target_table is not None:
                table = self.resolver.table(ddl.target_table)
                # ALTER INDEX also accepts a table's name, and then locks it as ALTER TABLE does
                light = ddl.operation == "ALTER INDEX RENAME" and table is None and self.resolver.objects.kind_of(
                    self.resolver.relation(ddl.target_table)[0], self.resolver) in {None, "i"}
                locks.add(self.resolver.relation(ddl.target_table)[0], STATEMENT_LOCKS["RENAME INDEX" if light else key], ddl.operation)
                if key == "SET SCHEMA":         # they go along (measured)
                    for sequence in self.resolver.owned_sequences(self.resolver.relation(ddl.target_table)[0]):
                        locks.add(sequence, STATEMENT_LOCKS["OWNED SEQUENCE"], ddl.operation)
                if key == "RENAME" and ddl.object_type == "TRIGGER":
                    self._to_partitions(ddl.target_table, STATEMENT_LOCKS[key], ddl.operation, locks, report)
                if key == "RENAME" and (ddl.object_type == "COLUMN" or (    # renamed in every partition and child too
                        ddl.object_type == "TABCONSTRAINT"
                        and inheritance.constraint_is_inherited(self.resolver, table, ddl.options.get("subname")))):
                    self._to_partitions(ddl.target_table, STATEMENT_LOCKS[key], ddl.operation, locks, report)
                    self._to_children(ddl.target_table, STATEMENT_LOCKS[key], ddl.operation, locks, report)
            elif not (key == "RENAME" and catalog_statements.rename_locks_nothing(ddl.object_type)):
                report.warn("LOCKS_APPROXIMATE", msg(f"{ddl.operation}: kilitlenecek tablo belirlenemedi.", f"{ddl.operation}: could not determine the table to be locked."), incomplete=True)
            return Work.METADATA, None, []

        if stmt.statement_type.startswith("COPY"):
            rule = STATEMENT_LOCKS["DML_TARGET"] if stmt.statement_type == "COPY FROM" else STATEMENT_LOCKS["SELECT"]
            for ref in stmt.tables_written + stmt.tables_read:
                locks.add(q(ref), rule, stmt.statement_type)
            if stmt.statement_type == "COPY FROM":
                for ref in stmt.tables_written:
                    self._to_partitions(ref, rule, stmt.statement_type, locks, report, may_be_pruned=True)
                    self._copied_into(stmt, ref, locks, report)
                if impact is not None:
                    self._trigger_locks(impact, locks, report)
            if stmt.statement_type == "COPY TO":
                if stmt.modifications:      # COPY (DELETE ... RETURNING ...) TO: the statement runs like any other
                    return self._dml(stmt, impact, locks, report)
                if _parse_sql(stmt.sql)[0].stmt.query is not None:
                    self._opaque_calls(stmt, locks, report)
                    self._stable_functions(stmt.functions_called, locks, report)
                    for ref in stmt.tables_read:
                        self._to_rows(ref, rule, stmt.statement_type, locks, report)
                        self.through_view(ref, rule, stmt.statement_type, locks, report)
                    return Work.ROWS, None, []
                for ref in stmt.tables_read:
                    table = self.resolver.table(ref)
                    if self._is_view(ref) or (table is not None and table.kind == "p"):
                        # "cannot copy from view", "cannot copy from partitioned table" (PostgreSQL 18)
                        report.error("COPY_NOT_A_TABLE",
                                     msg(f"{q(ref)} bir view ya da bölümlü tablo; COPY ... TO onu okuyamaz. COPY (SELECT * FROM {q(ref)}) TO yazın.",
                                         f"{q(ref)} is a view or a partitioned table; COPY ... TO cannot read it. Write COPY (SELECT * FROM {q(ref)}) TO."))
            return Work.ROWS, None, []

        known = catalog_statements.analyze(self, stmt, locks, report)
        if known is not None:
            return known, None, []

        if stmt.statement_type in {"DO", "CALL"}:
            self._code(stmt, locks, report)
            return Work.UNKNOWN, None, []

        report.warn(
            "LOCKS_UNKNOWN",
            msg(f"{stmt.statement_type} ifadesinin alacağı kilitler bu sürümde analiz edilmiyor.", f"The locks taken by {stmt.statement_type} are not analyzed in this version."),
            incomplete=True,
        )
        return Work.UNKNOWN, None, []

    def _code(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport) -> None:
        """What the body of a DO block or of a procedure locks. Its statements are worked out one by one; which of them run, and
        how often, depends on the data."""
        kind, problems = stmt.statement_type, []
        if kind == "DO":
            language, source = functions.block_body(_parse_sql(stmt.sql)[0].stmt)
            effects = functions.follow_body("", language, source, None, self.resolver)
            problems = analyze_function_body(language, source).problems
        else:
            effects = functions.follow(stmt.functions_called, self.resolver)
        self._effects(replace(effects, unknown=()), kind, locks, report)
        unknown = [name for name in (*effects.unknown, *effects.external) if name]
        if unknown:
            names = ", ".join(unknown)
            problems = [*problems, msg(f"{names} fonksiyonunun ne yaptığı bilinmiyor.", f"What {names} does is not known.")]
        if problems:
            report.warn("LOCKS_UNKNOWN", msg(f"{kind} başka tabloları da kilitleyebilir: ", f"{kind} may lock other tables too: ") + " ".join(problems),
                        incomplete=True)
        self._schema_changes(effects, kind, report)

    def _schema_changes(self, effects: functions.Effects, where: str, report: LockReport) -> None:
        inside = [s for inner in effects.statements for s in parse_sql_script(inner.sql).statements]
        own = {ref.name for s in inside for ref in dependents.new_relations(s) if dependents.is_temporary(s)}
        changed = sorted({s.statement_type for s in inside if _changes_schema(s) and not (
            s.ddl is not None and s.ddl.operation == "DROP TABLE" and all(ref.name in own for ref in s.tables_written))})
        if changed:
            report.warn("CHANGES_NOT_FOLLOWED",
                        msg(f"{where} içindeki şema değişiklikleri ({', '.join(changed)}) sonraki ifadelerde hesaba katılmaz; onların kilitleri "
                            "farklı olabilir.",
                            f"The schema changes made inside {where} ({', '.join(changed)}) are not taken into account in the statements after it; "
                            "their locks may differ."), incomplete=True)

    def _changes(self, changes: Iterable[InnerStatement], where: str, made: set[str], locks: _LockSet, report: LockReport) -> None:
        """INSERT, UPDATE, DELETE and MERGE in the body of a function, worked out like those of the script: their triggers and all
        the levels of their foreign keys. Only adds what is not listed yet."""
        found, unknown = _LockSet(), LockReport()
        self._own |= made
        self._inner_statements([c for c in changes if not any(self._made_inside(m.table.qualified, made) for m in parse_sql_script(c.sql).statements[0].modifications)],
                               where, found, unknown)
        self._own -= made
        for name, lock in found.locks.items():
            if name not in locks.locks or locks.locks[name].level < lock.level:
                for reason in lock.reasons:
                    locks.add(name, LockRule(LockMode(lock.level), lock.provenance), reason, conditional=True, may_be_pruned=lock.may_be_pruned)
        for why in unknown.locks_unknown:
            report.warn("FUNCTION_LOCKS_UNKNOWN", why, incomplete=True)

    # ----------------------------------------------------------------- DML

    def _dml(self, stmt: ParsedStatement, impact: ImpactReport | None, locks: _LockSet, report: LockReport):
        q = self.resolver.qualified
        targets = {q(m.table) for m in stmt.modifications}
        read_rule = STATEMENT_LOCKS["SELECT FOR"] if stmt.row_locking else STATEMENT_LOCKS["SELECT"]
        if stmt.statement_type != "EXPLAIN":
            self._stable_functions(stmt.functions_called, locks, report)
            self._named_in_calls(stmt.sql, locks, report)
            for where, effects in hidden_calls.follow(self.resolver, hidden_calls.of_casts(self.resolver, stmt)):
                self._effects(effects, where, locks, report)
        else:       # the planner runs some of them to estimate or to simplify the query
            planned = functions.follow(stmt.functions_called, self.resolver)
            self._effects(functions.Effects(reads=planned.reads), "EXPLAIN", locks, report)
        for ref in stmt.tables_read:
            name = q(ref)
            if name not in targets:
                reason = ", ".join(stmt.row_locking) if stmt.row_locking else msg("okuma", "read")
                locks.add(name, read_rule, reason)
                self._to_rows(ref, read_rule, reason, locks, report)
                self.through_view(ref, read_rule, reason, locks, report)
            elif all(m.operation == "INSERT" for m in stmt.modifications if q(m.table) == name):     # that does not lock its children, reading does
                self._to_children(ref, read_rule, msg("okuma", "read"), locks, report)
        for w in view_writes.through(stmt):
            self._view_locks(w, w.operation, locks, report)
        for m in stmt.modifications:
            if self._is_view(m.table):      # _view_locks: a trigger or a rule writes instead, or it is not known what does
                continue
            locks.add(q(m.table), STATEMENT_LOCKS["DML_TARGET"], m.operation)
            table = self.resolver.table(m.table)
            name = q(m.table)
            made = View(cut(name)[0], cut(name)[2], None) if name in self.resolver.objects.created else None
            self._rule_locks(table or made, m.events, locks, report, frozenset())
            if table is not None and {"INSERT", "UPDATE"} & set(m.events):
                self._above(table, m.operation, locks)
            if {"INSERT", "UPDATE"} & set(m.events):
                above, on = self.resolver.objects.partition_of, name        # a partition that the script added
                while (on := above.get(on)) is not None:
                    locks.add(on, STATEMENT_LOCKS["SELECT"], msg(f"{m.operation}: bölümün üst tablosu", f"{m.operation}: parent of the partition"))
            if "INSERT" in m.events:
                self._default_sequences(name, m.columns, locks)
            self._script_foreign_keys(name, m, locks, report)
            if table is not None:
                self._explicit_defaults(stmt, table, locks)
            # INSERT writes to the named table alone; its children are not even locked
            self._to_partitions(m.table, STATEMENT_LOCKS["DML_TARGET"], m.operation, locks, report, may_be_pruned=True)
            children = [] if m.operation == "INSERT" else self._to_children(m.table, STATEMENT_LOCKS["DML_TARGET"], m.operation, locks, report)
            if table is None:
                continue
            for fk in [fk for t in map(self.resolver.table, children) if t is not None for fk in self.resolver.foreign_keys_referencing(t)]:
                deleted = "DELETE" in m.events
                if fk.enforced and (deleted or m.columns is None or set(fk.ref_columns) & set(m.columns)):
                    acts = {fk.on_delete if deleted else "", fk.on_update if "UPDATE" in m.events else ""} - {"", "NO ACTION", "RESTRICT"}
                    self._foreign_key_lock(TableRef(fk.table, fk.schema), "FK_CHILD_ACTION" if acts else "FK_CHILD_CHECK", fk.name, locks, report)
            if "INSERT" in m.events or "UPDATE" in m.events:
                changed = [table, *(t for t in map(self.resolver.table, children) if t is not None and "UPDATE" in m.events)]
                for fk in [fk for t in changed for fk in partitions.own_foreign_keys(self.resolver, t)]:
                    if not fk.enforced:
                        continue
                    touched = "INSERT" in m.events or m.columns is None or set(fk.columns) & set(m.columns)
                    if touched:
                        self._foreign_key_lock(TableRef(fk.ref_table, fk.ref_schema), "FK_PARENT_CHECK", fk.name, locks, report)

        if impact is not None:
            self._cascade_locks(impact.cascade, locks, report)
            self._trigger_locks(impact, locks, report)
            report.row_locks = self._row_locks(stmt, impact)
        if stmt.statement_type == "SELECT INTO":
            self._opaque_calls(stmt, locks, report)
            self._stable_functions(stmt.functions_called, locks, report)
            for ref in dependents.new_relations(stmt):
                self._creates(stmt, ref)
        if stmt.statement_type not in {"EXPLAIN", "SELECT INTO"}:
            self._opaque_functions(stmt.functions_called, stmt.statement_type, locks, report, quiet=True)
        work = Work.ROWS if stmt.modifications else Work.NONE
        return work, None, []

    def _script_foreign_keys(self, name: str, m: Any, locks: _LockSet, report: LockReport) -> None:
        """The foreign keys that the script added, on both sides."""
        o = self.resolver.objects
        for e in o.edges:
            if e.kind != "constraint" or e.on_kind != "relation" or (e.relation, e.name) not in o.foreign_keys:
                continue
            known = o.table_constraints.get(e.relation, {}).get(e.name)
            if known is not None and not known.enforced:
                continue
            columns = set(o.foreign_keys[e.relation, e.name])
            if e.relation == name and ("INSERT" in m.events or ("UPDATE" in m.events and (m.columns is None or columns & set(m.columns)))):
                self._foreign_key_lock(TableRef.parse(e.on), "FK_PARENT_CHECK", e.name, locks, report)
            elif e.on == name and ("DELETE" in m.events or ("UPDATE" in m.events and (m.columns is None or e.on_part in m.columns))):
                self._foreign_key_lock(TableRef.parse(e.relation), "FK_CHILD_ACTION", e.name, locks, report)

    def _trigger_locks(self, impact: ImpactReport, locks: _LockSet, report: LockReport) -> None:
        for trig in impact.triggers:
            made = self._inner_statements(trig.body.statements, f"trigger {trig.trigger}", locks, report)
            for w in trig.body.writes:
                if w.operation not in ROW_OPERATIONS or self._made_inside(w.table, made):
                    continue
                self._indirect_write(TableRef.parse(w.table), w.operation, f"trigger {trig.trigger}", locks, report, conditional=True)
                if w.operation in {"INSERT", "MERGE"}:
                    self._default_sequences(self.resolver.qualified(TableRef.parse(w.table)), None, locks)
            for r in trig.body.reads:
                ref, reason = TableRef.parse(r), f"trigger {trig.trigger}"
                if self._made_inside(r, made):
                    continue
                locks.add(self.resolver.relation(ref)[0], STATEMENT_LOCKS["SELECT"], reason, conditional=True)
                self._to_rows(ref, STATEMENT_LOCKS["SELECT"], reason, locks, report, conditional=True)
                self.through_view(ref, STATEMENT_LOCKS["SELECT"], reason, locks, report, conditional=True)
            self._changes(trig.body.changes, f"trigger {trig.trigger}", made, locks, report)
        for call in impact.hidden_calls:
            self._effects(call.effects, call.where, locks, report)
        if any(not t.body.analyzable for t in impact.triggers):
            report.warn("TRIGGER_LOCKS_UNKNOWN",
                        msg("Statik analiz edilemeyen trigger'ların alacağı ek kilitler bilinmiyor.", "Additional locks taken by triggers that cannot be analyzed statically are unknown."),
                        incomplete=True)

    def _effects(self, effects: functions.Effects, where: str, locks: _LockSet, report: LockReport) -> None:
        """The tables that functions lock which the statement does not name; ``where`` they are called."""
        read = STATEMENT_LOCKS["SELECT"]
        made = self._inner_statements(effects.statements, where, locks, report)
        for table, operation, function in effects.writes:
            if operation not in ROW_OPERATIONS or self._made_inside(table, made):
                continue
            self._indirect_write(TableRef.parse(table), operation, f"{function}(): {where}" if function else where, locks, report, conditional=True)
            if operation in {"INSERT", "MERGE"}:
                self._default_sequences(table, None, locks)
        for table, function in effects.reads:
            if self._made_inside(table, made):
                continue
            ref, reason = TableRef.parse(table), f"{function}(): {where}" if function else where
            locks.add(table, read, reason, conditional=True)
            self._to_rows(ref, read, reason, locks, report, conditional=True)
            self.through_view(ref, read, reason, locks, report, conditional=True)
        self._changes(effects.changes, where, made, locks, report)
        if effects.unknown:
            names = ", ".join(effects.unknown)
            report.warn("FUNCTION_LOCKS_UNKNOWN",
                        msg(f"{where} {names} fonksiyonunu çalıştırır; onun alacağı kilitler bilinmiyor.",
                            f"The {where} runs {names}; the locks taken inside it are unknown."), incomplete=True)

    def _inner_statements(self, statements: Iterable[InnerStatement], where: str, locks: _LockSet, report: LockReport) -> set[str]:
        """The locks of the statements that a function runs besides reading and writing rows, worked out like those of the
        script's own statements. They are held until the end of the transaction. Returns the tables that they create."""
        made: set[str] = set()
        todo = [s for s in statements if (s.sql, s.path) not in self._inside]
        if not todo:
            return made
        analyzers: dict[tuple[str, ...] | None, LockAnalyzer] = {None: self}
        outer = self._inside
        with self.resolver.trial():
            for inner in todo:
                a = analyzers.get(inner.path)
                if a is None:
                    a = analyzers[inner.path] = LockAnalyzer(Resolver(self.resolver.snapshot, list(inner.path)), self.throughput)
                a._inside, a._own = outer | {(inner.sql, inner.path)}, self._own
                objects = a.resolver.objects
                before = set(objects.created)
                try:
                    for stmt in parse_sql_script(inner.sql).statements:
                        self._inner_statement(a, stmt, inner, where, made, locks, report)
                        a.resolver.note_reshape(stmt)
                        made |= set(objects.created) - before
                finally:
                    a._inside = outer
        return made

    def _made_inside(self, table: str, made: set[str]) -> bool:
        """Whether a table of a function's body is one that the body itself creates, such as a temporary one."""
        name, exists = self.resolver.relation(TableRef.parse(table))
        return name in made or (not exists and f"pg_temp.{cut(name)[2]}" in made)

    def _inner_statement(self, analyzer: LockAnalyzer, stmt: ParsedStatement, inner: InnerStatement, where: str, made: set[str],
                         locks: _LockSet, report: LockReport) -> None:
        found = analyzer.analyze(stmt, ImpactAnalyzer(analyzer.resolver).analyze(stmt), ScriptContext(in_transaction=True))
        if found is None:
            return
        runs = f"{inner.function}(): {where}" if inner.function else where
        taken = [t for t in found.tables if t.table not in made and not self._made_inside(t.table, self._own)]
        for t in taken:
            locks.add(t.table, LockRule(LockMode(t.level), t.provenance), f"{stmt.statement_type}, {runs}", conditional=True,
                      may_be_pruned=t.may_be_pruned)
        if stmt.category in {StatementCategory.QUERY, StatementCategory.DML} and not stmt.modifications:
            return      # SELECT ... FOR UPDATE: what else it does is in the reads, writes and calls of the function
        for why in found.locks_unknown:
            report.warn("FUNCTION_LOCKS_UNKNOWN", f"{stmt.statement_type}, {runs}: {why}", incomplete=True)
        strong = [t for t in taken if t.level >= int(LockMode.SHARE)]
        if strong:
            seconds = found.duration.seconds if found.duration is not None else None
            lasts = seconds is None or seconds >= 0.1
            names = ", ".join(f"{t.table} ({t.mode})" for t in strong[:5]) + (", ..." if len(strong) > 5 else "")
            report.warn("STRONG_LOCK_IN_FUNCTION",
                        msg(f"{runs}: {stmt.statement_type} de çalışır; transaction bitene kadar kilitlenir: {names}."
                            + (" Bu işin süresi tahmine dahil değil." if lasts else ""),
                            f"{runs}: {stmt.statement_type} runs too, which locks until the end of the transaction: {names}."
                            + (" The time this takes is not in the estimate." if lasts else "")),
                        incomplete=lasts, locks_known=True)

    def _copied_into(self, stmt: ParsedStatement, ref: TableRef, locks: _LockSet, report: LockReport) -> None:
        """COPY FROM fires triggers and checks foreign keys like an INSERT, but applies no rules, and it writes to a view only
        through an INSTEAD OF INSERT trigger (https://www.postgresql.org/docs/18/sql-copy.html)."""
        name, table = self.resolver.relation(ref)[0], self.resolver.table(ref)
        columns = [c.sval for c in _parse_sql(stmt.sql)[0].stmt.attlist or ()] or None
        if table is not None and table.kind != "m":
            self._above(table, stmt.statement_type, locks)
            if columns is not None:     # without a list the file has every column
                self._default_sequences(table.qualified, columns, locks)
            for fk in partitions.own_foreign_keys(self.resolver, table):
                if fk.enforced and (columns is None or set(fk.columns) & set(columns)):
                    self._foreign_key_lock(TableRef(fk.ref_table, fk.ref_schema), "FK_PARENT_CHECK", fk.name, locks, report)
            return
        view = next((v for v in self.resolver.current.views if v.qualified == name), None)
        objects = self.resolver.objects
        if name in objects.created_views or view is not None and view.triggers is None:
            report.warn("LOCKS_UNKNOWN", msg(f"{name} view'ının INSTEAD OF trigger'ları bilinmiyor (view betikte oluşturuldu ya da snapshot eski); "
                                             "yazdıkları tablolar da kilitlenir.",
                                             f"The INSTEAD OF triggers of the view {name} are not known (the script creates the view, or the snapshot is "
                                             "old); the tables they write to are locked too."), incomplete=True)
        elif (view is not None and not any(t.timing == "INSTEAD OF" and "INSERT" in t.events for t in objects.triggers_of(view))
              or view is None and self.resolver.kind(name) == "m" and (name not in objects.created or name in objects.names)):
            report.error("COPY_NOT_A_TABLE", msg(f"{name} bir view; COPY ... FROM ona yalnızca bir INSTEAD OF INSERT trigger'ı varsa yazabilir. İfade hata verir.",
                                                 f"{name} is a view; COPY ... FROM can only write to it if it has an INSTEAD OF INSERT trigger. The statement fails."))

    def _above(self, table: Table, reason: str, locks: _LockSet) -> None:
        """The tables above a partition: its own bound is read from them. Measured in pg_locks on PostgreSQL 18: when rows are
        written to a partition, and for every query on a partition that is partitioned itself."""
        for t in partitions.above(self.resolver, table):
            locks.add(t.qualified, STATEMENT_LOCKS["SELECT"], msg(f"{reason}: bölümün üst tablosu", f"{reason}: parent of the partition"))

    def _foreign_key_lock(self, ref: TableRef, key: str, name: str, locks: _LockSet, report: LockReport) -> None:
        reason = msg(f"FK kontrolü ({name})", f"FK check ({name})")
        locks.add(ref.qualified, STATEMENT_LOCKS[key], reason, conditional=True)
        self._to_partitions(ref, STATEMENT_LOCKS[key], reason, locks, report, conditional=True, may_be_pruned=True)

    def _view_locks(self, w: view_writes.ViewWrite, reason: str, locks: _LockSet, report: LockReport, conditional: bool = False,
                    seen: frozenset[str] = frozenset()) -> None:
        """The views that a write goes through and what their queries, rules and triggers lock; not the table under them."""
        rule, read = STATEMENT_LOCKS["DML_TARGET"], STATEMENT_LOCKS["SELECT"]
        for name in w.views:
            locks.add(name, rule, reason, conditional=conditional)
        if w.unknown is not None or w.refused is not None:
            if w.unknown is not None:
                report.warn("LOCKS_UNKNOWN", w.unknown + msg(" O tablolar da kilitlenir.", " Those tables are locked too."), incomplete=True)
            return
        inner = self.resolver.for_stored()      # as in through_view
        for name in dict.fromkeys(inner.relation(t)[0] for t in w.reads):
            ref, under = TableRef.parse(name), f"{reason} ({w.views[-1]})"
            locks.add(name, read, under, conditional=conditional)
            self._to_rows(ref, read, under, locks, report, conditional=conditional)
            self.through_view(ref, read, under, locks, report, conditional=conditional)
        self._opaque_functions(w.calls, reason, locks, report, inner)
        self._stable_functions(w.calls, locks, report, inner)
        last = w.triggered or w.instead
        if last is not None and w.events != ["INSERT"]:     # the rows to write are read from the view
            self.through_view(TableRef(last.name, last.schema), read, reason, locks, report, conditional=conditional)
        for view in w.ruled:
            self._rule_locks(view, w.events, locks, report, seen, conditional=conditional)
        for name in w.views:        # a view's column can have a default of its own
            if "INSERT" in w.events:
                self._default_sequences(name, [], locks)
        if w.table is not None and "INSERT" in w.events and w.inserted is not None:
            self._default_sequences(w.table.qualified, w.inserted, locks)

    def _indirect_write(self, ref: TableRef, operation: str, reason: str, locks: _LockSet, report: LockReport, conditional: bool = False,
                        resolver: Resolver | None = None, seen: frozenset[str] = frozenset(), events: list[str] | None = None) -> None:
        """A write by a rule or a trigger: the table, or the one under the view that is written to."""
        rule, events = STATEMENT_LOCKS["DML_TARGET"], events or [operation]
        name = (resolver or self.resolver).relation(ref)[0]
        if operation != "TRUNCATE" and (w := view_writes.resolve(self.resolver, name, operation, events)) is not None:
            self._view_locks(w, reason, locks, report, conditional, seen)
            if w.table is None:
                return
            ref, name = w.table, w.table.qualified
        schema, _, bare = cut(name)
        ref, table = TableRef(bare, schema or None, ref.only), self.resolver.table(name)
        locks.add(name, rule, reason, conditional=conditional)
        self._to_partitions(ref, rule, reason, locks, report, conditional=conditional, may_be_pruned=True)
        if operation != "INSERT":
            self._to_children(ref, rule, reason, locks, report, conditional=conditional)
        self._rule_locks(table, events, locks, report, seen, conditional=conditional)
        for fk in partitions.own_foreign_keys(self.resolver, table) if table is not None and {"INSERT", "UPDATE"} & set(events) else []:
            if fk.enforced:
                self._foreign_key_lock(TableRef(fk.ref_table, fk.ref_schema), "FK_PARENT_CHECK", fk.name, locks, report)
        for fk in partitions.referencing_foreign_keys(self.resolver, table) if table is not None and {"DELETE", "UPDATE"} & set(events) else []:
            if fk.enforced:
                self._foreign_key_lock(TableRef(fk.table, fk.schema), "FK_CHILD_ACTION", fk.name, locks, report)

    def _explicit_defaults(self, stmt: ParsedStatement, table: Table, locks: _LockSet) -> None:
        """Columns that are named and still take their default: VALUES (DEFAULT), SET c = DEFAULT, and an identity column
        with OVERRIDING USER VALUE."""
        node = _parse_sql(stmt.sql)[0].stmt
        if not isinstance(node, (_ast.InsertStmt, _ast.UpdateStmt)):
            return
        name = self.resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        if name != table.qualified:
            # through a view: its columns are not matched with the DEFAULTs, all of the table's sequences count
            if any(name in w.views for w in view_writes.through(stmt)) and "DEFAULT" in stmt.sql.upper():
                self._default_sequences(table.qualified, [], locks)
            return
        if isinstance(node, _ast.UpdateStmt):
            columns = {t.name for t in node.targetList if isinstance(t.val, _ast.SetToDefault)}
        else:
            names = [t.name for t in node.cols or ()] or [c.name for c in table.columns]
            columns = {n for row in getattr(node.selectStmt, "valuesLists", None) or () for n, v in zip(names, row) if isinstance(v, _ast.SetToDefault)}
            if node.override == _enums.OverridingKind.OVERRIDING_USER_VALUE:
                columns |= {c.name for c in table.columns if c.identity}
        if columns:
            self._default_sequences(table.qualified, [c.name for c in table.columns if c.name not in columns], locks)

    def _default_sequences(self, table: str, columns: list[str] | None, locks: _LockSet, only: str | None = None) -> None:
        """The sequences that an INSERT takes the values of the columns it does not name from. ``columns``: those it names, None when
        they are not known. ``only``: the column that pg_get_serial_sequence() is asked for."""
        reason = "nextval() / setval()" if only else None
        for u in self.resolver.current.sequence_usage or []:
            if f"{u.table_schema}.{u.table}" == table and (columns is None or u.column not in columns) and only in (None, u.column):
                locks.add(f"{u.schema}.{u.name}", STATEMENT_LOCKS["SEQUENCE"],
                          reason or msg(f"{u.column} kolonunun varsayılan değeri", f"default of the column {u.column}"), conditional=columns is None)
        for e in self.resolver.objects.edges:       # also the defaults that the script sets or copies with LIKE
            if (e.kind, e.relation) == ("default", table) and self.resolver.kind(e.on) == "S" and (e.on not in self.resolver.objects.created or e.on in self.resolver.objects.names) \
                    and (columns is None or e.name not in columns) and only in (None, e.name):
                locks.add(e.on, STATEMENT_LOCKS["SEQUENCE"], reason or msg(f"{e.name} kolonunun varsayılan değeri", f"default of the column {e.name}"),
                          conditional=columns is None)

    def _is_view(self, ref: TableRef) -> bool:
        name = self.resolver.relation(ref)[0]
        return name in self.views_in_script or any(f"{v.schema}.{v.name}" == name for v in self.resolver.current.views)

    def _creates(self, stmt: ParsedStatement, ref: TableRef) -> str | None:
        """Remember the relation the statement creates, unless IF NOT EXISTS finds it or only this session has it."""
        if dependents.is_temporary(stmt):
            return None
        name = self.resolver.new_name(ref)
        if stmt.ddl is not None and stmt.ddl.options.get("if_not_exists") and self.resolver.objects.exists(name, self.resolver):
            return None
        self.resolver.created_in_script.add(name)
        return name

    def _rule_locks(self, table: Table | View | None, events: list[str], locks: _LockSet, report: LockReport, seen: frozenset[str],
                    conditional: bool = False) -> None:
        """The tables that the actions of the table's rules (CREATE RULE) name: the rewritten statement locks them whether
        any row is affected or not. https://www.postgresql.org/docs/18/rules-update.html; measured in pg_locks on
        PostgreSQL 18 (tests/test_against_postgres.py)."""
        from preflight.parser import parse

        if table is None or table.qualified in seen:
            return
        objects = self.resolver.objects
        for rule in objects.rules_of(table):
            if rule.event not in events:
                continue
            # a rule of the script has the names as they are written, the snapshot's as in through_view
            inner = self.resolver if (table.qualified, rule.name) in objects.rules else self.resolver.for_stored()
            parsed = parse(rule.definition) if rule.definition else None
            if parsed is None or not parsed.ok:
                report.warn("LOCKS_UNKNOWN",
                            msg(f"{table.qualified} üzerindeki {rule.name} rule'unun tanımı bilinmiyor; yazdığı tablolar da kilitlenir.",
                                f"The definition of the rule {rule.name} on {table.qualified} is not known; the tables it writes to are locked too."),
                            incomplete=True)
                continue
            action, reason = parsed.statements[0], f"rule {rule.name}"
            self._opaque_functions(action.functions_called, reason, locks, report, inner)
            self._stable_functions(action.functions_called, locks, report, inner)
            for ref in action.tables_read:
                if ref.schema is not None or ref.name not in {"old", "new"}:
                    under = TableRef.parse(inner.relation(ref)[0])
                    locks.add(under.qualified, STATEMENT_LOCKS["SELECT"], reason, conditional=conditional)
                    self._to_rows(under, STATEMENT_LOCKS["SELECT"], reason, locks, report, conditional=conditional)
                    self.through_view(under, STATEMENT_LOCKS["SELECT"], reason, locks, report, conditional=conditional)
            for m in action.modifications:
                self._indirect_write(m.table, m.operation, reason, locks, report, conditional, inner, seen | {table.qualified}, m.events)

    def _named_in_calls(self, sql: str, locks: _LockSet, report: LockReport) -> None:
        """The sequences of nextval() and setval(), and the tables of a query that a built-in function gets as a text."""
        for sequence in functions.named_sequences(sql):
            locks.add(self.resolver.relation(sequence)[0], STATEMENT_LOCKS["SEQUENCE"], "nextval() / setval()")
        for table, column in functions.serial_columns(sql):
            self._default_sequences(self.resolver.relation(table)[0], [], locks, only=column)
        for name, query in functions.queries_in_texts(sql):
            if query is None:
                report.warn("FUNCTION_LOCKS_UNKNOWN", msg(f"{name}() fonksiyonunun hangi tabloları okuduğu belirlenemedi.",
                                                          f"Which tables {name}() reads could not be determined."), incomplete=True)
                continue
            for inner in parse_sql_script(query).statements:
                self._opaque_calls(inner, locks, report)
                self._stable_functions(inner.functions_called, locks, report)
                for ref in inner.tables_read:
                    rule = STATEMENT_LOCKS["SELECT FOR" if inner.row_locking else "SELECT"]
                    locks.add(self.resolver.qualified(ref), rule, f"{name}()")
                    self._to_rows(ref, rule, f"{name}()", locks, report)
                    self.through_view(ref, rule, f"{name}()", locks, report)

    def _stable_functions(self, names: list[str], locks: _LockSet, report: LockReport, lookup: Resolver | None = None) -> None:
        """The tables that STABLE and IMMUTABLE functions read: ACCESS SHARE, which only waits for ACCESS EXCLUSIVE.
        VOLATILE ones are reported as unknown by functions.may_write."""
        reads, unread = functions.reads(names, self.resolver, self.redefined, lookup)
        for table, function in reads:
            ref = TableRef.parse(table)
            locks.add(self.resolver.relation(ref)[0], STATEMENT_LOCKS["SELECT"], f"{function}()")
            self._to_rows(ref, STATEMENT_LOCKS["SELECT"], f"{function}()", locks, report)
            self.through_view(ref, STATEMENT_LOCKS["SELECT"], f"{function}()", locks, report)
        if unread:
            report.warn("FUNCTION_LOCKS_UNKNOWN",
                        msg(f"Çağrılan fonksiyonların ({', '.join(unread)}) hangi tabloları okuduğu belirlenemedi.",
                            f"Which tables the called functions ({', '.join(unread)}) read could not be determined."), incomplete=True)

    def _drop_dependents(self, reached: list[dependents.Reached], locks: _LockSet, report: LockReport) -> None:
        """What a CASCADE drops besides the object itself: ACCESS EXCLUSIVE on each view, and on the table of each rule,
        policy, trigger, default, column or constraint (measured in pg_locks on PostgreSQL 18,
        tests/test_against_postgres.py)."""
        if not reached:
            return
        for dep, sure in reached:
            if dep.relation is None:
                continue
            reason = msg(f"CASCADE: {dependents.describe(dep)} düşürülür", f"CASCADE: {dependents.describe(dep)} is dropped")
            locks.add(dep.relation, STATEMENT_LOCKS["DROP TABLE"], reason, conditional=not sure)
            if dep.kind == "index" and (found := self.resolver.index(dep.relation)) is not None:
                locks.add(found[0].qualified, STATEMENT_LOCKS["DROP TABLE"], reason, conditional=not sure)
            if dep.kind in {"column", "generated column", "trigger", "table"}:
                self._to_partitions(TableRef.parse(dep.relation), STATEMENT_LOCKS["DROP TABLE"], reason, locks, report)
            if dep.kind in {"column", "generated column"}:
                self._to_children(TableRef.parse(dep.relation), STATEMENT_LOCKS["DROP TABLE"], reason, locks, report)
            table = self.resolver.table(dep.relation) if dep.kind == "materialized view" else None
            for ix in table.indexes if table is not None else []:
                locks.add(f"{table.schema}.{ix.name}", STATEMENT_LOCKS["DROP RELATION"], reason, conditional=not sure)
        report.warn("CASCADE_DROPS_DEPENDENTS",
                    msg(f"CASCADE şunları da düşürür: {dependents.names(reached)}. İhtiyaç varsa sonra yeniden oluşturun.",
                        f"CASCADE also drops: {dependents.names(reached)}. Create them again afterwards if they are needed."))

    def _dependents_unknown(self, report: LockReport) -> bool:
        """Whether the snapshot is from a version that did not capture the dependencies; says so."""
        if self.resolver.objects.known:
            return False
        report.warn("DEPENDENTS_UNKNOWN",
                    msg("Snapshot eski bir sürümle alınmış ve nesneler arası bağımlılıkları içermiyor: CASCADE ile düşecek view, policy ve "
                        "diğer nesneler ve onların kilitleri bilinmiyor. Snapshot'ı yeniden alın.",
                        "The snapshot was taken by an older version and has no dependencies between objects: the views, policies and other "
                        "objects that CASCADE drops, and their locks, are unknown. Take the snapshot again."), incomplete=True)
        return True

    def through_view(self, ref: TableRef, rule: LockRule, reason: str, locks: _LockSet, report: LockReport, runs: bool = True,
                     conditional: bool = False) -> None:
        """A query on a view locks the tables under it in the same mode, views of views included. A materialized view
        is stored data and is not followed. Measured in pg_locks on PostgreSQL 18 (tests/test_unknown_locks.py).
        ``runs``: False for LOCK TABLE, which does the same but does not run the view's functions
        (https://www.postgresql.org/docs/18/sql-lock.html) and passes over materialized views."""
        from preflight.parser import parse

        views = {f"{v.schema}.{v.name}": v for v in self.resolver.current.views}
        # pg_get_viewdef leaves out a schema that the search_path of the snapshot's session finds
        # https://www.postgresql.org/docs/18/functions-info.html
        inner = self.resolver.for_stored()
        todo, seen = [self.resolver.relation(ref)[0]], set()
        while todo:
            name = todo.pop()
            if name in seen or not (name in views or name in self.views_in_script):
                continue
            seen.add(name)
            definition = None if name in self.views_in_script else views[name].definition
            parsed = parse(definition) if definition else None
            if parsed is None or not parsed.ok:
                report.warn("LOCKS_UNKNOWN",
                            msg(f"{name} view'ının altındaki tablolar bilinmiyor (tanımı snapshot'ta yok ya da betikte değişiyor); onlar da kilitlenir.",
                                f"The tables under the view {name} are unknown (its definition is not in the snapshot, or the script "
                                "changes it); they are locked too."), incomplete=True)
                continue
            if runs:
                self._opaque_calls(parsed.statements[0], locks, report, inner)
                self._stable_functions(parsed.statements[0].functions_called, locks, report, inner)
            for under in parsed.statements[0].tables_read:
                table = inner.relation(under)[0]
                if not runs and self.resolver.kind(table) in {"m", "f", "S"}:
                    continue
                locks.add(table, rule, f"{reason} ({name})", conditional=conditional)
                self._to_rows(TableRef(cut(table)[2], cut(table)[0], under.only), rule, reason, locks, report, conditional, pruned=runs)
                todo.append(table)

    def _stored_query(self, name: str, reason: str, locks: _LockSet, report: LockReport) -> None:
        """REFRESH MATERIALIZED VIEW runs the view's query and locks the tables it reads, those under views included."""
        from preflight.parser import parse

        rule, resolver, query = STATEMENT_LOCKS["SELECT"], self.resolver, self.script_queries.get(name)
        table = resolver.table(name)
        if query is None:
            resolver = self.resolver.for_stored()       # as in through_view
            parsed = parse(table.view_definition) if table is not None and table.view_definition else None
            query = parsed.statements[0] if parsed is not None and parsed.ok else None
        if query is None:
            if table is not None or name in self.resolver.created_in_script:
                report.warn("LOCKS_UNKNOWN",
                            msg(f"{name} materialized view'ının sorgusu bilinmiyor; okuduğu tablolar da kilitlenir.",
                                f"The query of the materialized view {name} is not known; the tables it reads are locked too."), incomplete=True)
            return
        self._opaque_calls(query, locks, report, resolver)
        self._stable_functions(query.functions_called, locks, report, resolver)
        for ref in query.tables_read:
            under = TableRef.parse(resolver.relation(ref)[0])
            locks.add(under.qualified, rule, f"{reason} ({name})")
            self._to_rows(TableRef(under.name, under.schema, ref.only), rule, reason, locks, report)
            self.through_view(under, rule, reason, locks, report)

    def _cascade_locks(self, nodes: list[CascadeNode], locks: _LockSet, report: LockReport) -> None:
        for n in nodes:
            if n.action in {"DELETE", "UPDATE"}:
                locks.add(n.table, STATEMENT_LOCKS["FK_CHILD_ACTION"], f"FK {n.rule} ({n.fk})", conditional=True)
                self._to_partitions(TableRef.parse(n.table), STATEMENT_LOCKS["FK_CHILD_ACTION"], f"FK {n.rule} ({n.fk})", locks, report,
                                    conditional=True, may_be_pruned=True)
                child = self.resolver.table(n.table)
                if n.action == "UPDATE" and child is not None and not n.rule.endswith("SET NULL"):      # the new values are checked in turn
                    for fk in partitions.own_foreign_keys(self.resolver, child):
                        if fk.enforced and set(fk.columns) & set(n.fk_columns):
                            self._foreign_key_lock(TableRef(fk.ref_table, fk.ref_schema), "FK_PARENT_CHECK", fk.name, locks, report)
            elif n.action == "CHECK" and n.rule.startswith("ON "):
                locks.add(n.table, STATEMENT_LOCKS["FK_CHILD_CHECK"], f"FK {n.rule} ({n.fk})", conditional=True)
                self._to_partitions(TableRef.parse(n.table), STATEMENT_LOCKS["FK_CHILD_CHECK"], f"FK {n.rule} ({n.fk})", locks, report,
                                    conditional=True, may_be_pruned=True)
            elif n.action == "TRUNCATE":
                locks.add(n.table, STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE CASCADE")
                self._to_partitions(TableRef.parse(n.table), STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE CASCADE", locks, report)
            self._cascade_locks(n.children, locks, report)

    def _row_locks(self, stmt: ParsedStatement, impact: ImpactReport) -> list[RowLockInfo]:
        out: list[RowLockInfo] = []
        for m, mi in zip(stmt.modifications, impact.modifications):
            if m.operation == "TRUNCATE":
                continue
            rows = mi.estimate.rows
            if "DELETE" in m.events and m.operation != "MERGE":
                kind = "FOR UPDATE"
            elif "UPDATE" in m.events:
                # UPDATE takes FOR UPDATE on rows when it changes columns of a unique index
                # (usable by a FK), otherwise FOR NO KEY UPDATE (docs 13.3.2 Row-Level Locks).
                table = self.resolver.table(m.table)
                # Only key columns of a unique index count, not its INCLUDE columns (relcache.c
                # leaves non-key columns out of the key-attribute set). When the split is unknown
                # all columns are taken, which errs towards the stronger FOR UPDATE.
                key_cols = {c for i in (table.indexes if table else []) if i.is_unique
                            for c in (i.key_columns if i.key_columns is not None else i.columns) if c}
                kind = "FOR UPDATE" if m.columns is None or set(m.columns) & key_cols else "FOR NO KEY UPDATE"
                if m.operation == "MERGE" and "DELETE" in m.events:
                    kind = "FOR UPDATE"
            else:
                continue
            out.append(RowLockInfo(mi.table, kind, rows))
        for n in impact.cascade:
            self._cascade_row_locks(n, out)
        if stmt.row_locking and impact.read_estimate is not None:
            for ref in stmt.tables_read:
                out.append(RowLockInfo(self.resolver.qualified(ref), stmt.row_locking[0], impact.read_estimate.rows))
        return out

    def _cascade_row_locks(self, node: CascadeNode, out: list[RowLockInfo]) -> None:
        if node.action == "DELETE":
            out.append(RowLockInfo(node.table, "FOR UPDATE", node.estimated_rows))
        elif node.action == "UPDATE":
            out.append(RowLockInfo(node.table, "FOR NO KEY UPDATE", node.estimated_rows))
        for c in node.children:
            self._cascade_row_locks(c, out)

    # ----------------------------------------------------------------- DDL

    def _drop_table(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport):
        cascade = bool(stmt.ddl.options.get("cascade"))
        refs = list(stmt.tables_written)
        if cascade:     # drops the inheritance children too; without CASCADE the statement fails while there are any
            for ref in stmt.tables_written:
                refs += [TableRef.parse(n) for n in self._to_children(
                    TableRef(ref.name, ref.schema), STATEMENT_LOCKS["DROP TABLE"], "DROP TABLE", locks, report)]
        dropped = {self.resolver.qualified(r) for r in refs}
        self.resolver.dropped_constraints |= {(name, "") for name in dropped}       # all of the table's
        for ref in refs:
            locks.add(self.resolver.qualified(ref), STATEMENT_LOCKS["DROP TABLE"], "DROP TABLE")
            self._to_partitions(TableRef(ref.name, ref.schema), STATEMENT_LOCKS["DROP TABLE"], "DROP TABLE", locks, report)
            objects = self.resolver.objects
            # its partitions go with it, and so do their own foreign keys
            going = {self.resolver.qualified(ref)} | constraint_names.partitions_below(objects, self.resolver.qualified(ref))
            for e in [e for e in objects.edges if e.kind == "constraint" and e.relation in going
                      and (e.relation, e.name) in objects.foreign_keys and e.on not in dropped]:        # the script's
                locks.add(e.on, STATEMENT_LOCKS["FK_DROP_REFERENCED"],
                          reason := msg(f"{e.name} FK'si kaldırılırken referans verilen tablo", f"referenced table while dropping FK {e.name}"))
                self._to_partitions(TableRef.parse(e.on), STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason, locks, report)
            table = self.resolver.table(ref)
            if table is None:
                continue
            for fk in [fk for t in map(self.resolver.table, sorted(going)) if t is not None for fk in self.resolver.foreign_keys_from(t)]:
                parent = f"{fk.ref_schema}.{fk.ref_table}"
                if parent not in dropped | going:
                    locks.add(parent, STATEMENT_LOCKS["FK_DROP_REFERENCED"],
                              reason := msg(f"{fk.name} FK'si kaldırılırken referans verilen tablo", f"referenced table while dropping FK {fk.name}"))
                    # a foreign key to a partitioned table has a part for each partition (pg_locks on PostgreSQL 18)
                    self._to_partitions(TableRef.parse(parent), STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason, locks, report)
            if table.is_partition and table.parent and table.parent not in dropped:
                parent_table = self.resolver.table(table.parent)
                # "requires taking an ACCESS EXCLUSIVE lock on the parent table"
                # https://www.postgresql.org/docs/18/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-MAINTENANCE
                locks.add(table.parent, STATEMENT_LOCKS["DROP PARTITION (parent)"],
                          msg(f"DROP TABLE: {table.qualified} bölümünün üst tablosu", f"DROP TABLE: parent of the partition {table.qualified}"))
                self._default_bound_lock(parent_table, table, "DROP TABLE", locks)
                if cascade and parent_table is not None:
                    # a foreign key that points at the parent is dropped as a whole, for all its partitions
                    for fk in partitions.referencing_foreign_keys(self.resolver, parent_table):
                        reason = msg(f"CASCADE: {fk.name} düşürülür", f"CASCADE: {fk.name} is dropped")
                        for ref_ in (TableRef(fk.table, fk.schema), TableRef(fk.ref_table, fk.ref_schema)):
                            locks.add(ref_.qualified, STATEMENT_LOCKS["DROP TABLE"], reason)
                            self._to_partitions(ref_, STATEMENT_LOCKS["DROP TABLE"], reason, locks, report)
            if cascade:
                for fk in self.resolver.foreign_keys_referencing(table):
                    child = f"{fk.schema}.{fk.table}"
                    if child not in dropped:
                        reason = msg(f"CASCADE: {fk.name} düşürülür", f"CASCADE: {fk.name} is dropped")
                        locks.add(child, STATEMENT_LOCKS["DROP TABLE"], reason)
                        self._to_partitions(TableRef(fk.table, fk.schema), STATEMENT_LOCKS["DROP TABLE"], reason, locks, report)
        for name in list(locks.locks):
            if name in dropped:
                for sequence in self.resolver.owned_sequences(name):
                    locks.add(sequence, STATEMENT_LOCKS["OWNED SEQUENCE"], msg("DROP TABLE: tablonun sequence'i", "DROP TABLE: sequence of the table"))
        if cascade and not self._dependents_unknown(report):
            tables = [t for name in dropped if (t := self.resolver.table(name)) is not None]
            going = dropped | {below.qualified for t in tables for below in self.resolver.descendants(t) if below.is_partition}
            going |= {s for name in going for s in self.resolver.owned_sequences(name)}
            self._drop_dependents(self.resolver.objects.reach([dependents.Root("relation", n) for n in sorted(going)], going), locks, report)
        return Work.METADATA, None, []

    def _alter_table(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport, ctx: ScriptContext):
        ddl = stmt.ddl
        target = self.resolver.qualified(ddl.target_table)
        table = self.resolver.table(ddl.target_table)
        name, exists = self.resolver.relation(ddl.target_table)
        if table is None and exists:            # a view, or an index or sequence altered with ALTER TABLE
            target = name
        if any(s.raw_type in _RUNS_EXPRESSIONS and not s.details.get("not_valid") for s in ddl.subcommands):
            self._opaque_calls(stmt, locks, report)
            self._stable_functions(stmt.functions_called, locks, report)
        work, unknown = Work.NONE, False
        notes: list[str] = []
        # one lock level for the whole statement, the strongest any subcommand needs, on every table it reaches
        strongest = max((alter_subcommand_lock(s.raw_type, s.details) for s in ddl.subcommands), key=lambda r: int(r.mode))
        only = ddl.target_table.only
        for sub in ddl.subcommands:
            rule = alter_subcommand_lock(sub.raw_type, sub.details)
            locks.add(target, rule, sub.action + (f" {sub.target}" if sub.target else ""))
            if sub.raw_type not in _NOT_RECURSING and ddl.operation == "ALTER TABLE":
                self._to_partitions(ddl.target_table, strongest, sub.action, locks, report)
            family = [table] if table is not None else []
            if ddl.operation == "ALTER TABLE" and inheritance.reaches_children(self.resolver, table, sub, only):
                children = self._to_children(ddl.target_table, strongest, sub.action, locks, report, direct=only)
                if not only:
                    family += [t for t in map(self.resolver.table, children) if t is not None]
            if rule.provenance == "default":
                report.info("LOCK_FROM_DEFAULT",
                            msg(f"{sub.action}: kilit seviyesi ölçülmedi; ALTER TABLE'ın belgelenmiş varsayılanı "
                            "(ACCESS EXCLUSIVE) kabul edildi.", f"{sub.action}: lock level not measured; ALTER TABLE's documented default "
"(ACCESS EXCLUSIVE) was assumed."))
            references = sub.details.get("references")
            if references:
                locks.add(self.resolver.qualified(TableRef.parse(references)),
                          STATEMENT_LOCKS["ADD FOREIGN KEY"], msg(f"{sub.action}: referans verilen tablo", f"{sub.action}: referenced table"))
                self._to_partitions(TableRef.parse(references), STATEMENT_LOCKS["ADD FOREIGN KEY"],
                                    msg(f"{sub.action}: referans verilen tablo", f"{sub.action}: referenced table"), locks, report)
            if sub.raw_type == "AT_AddConstraint" and sub.target:
                self._script_constraints[(target, sub.target)] = _FkCheck(
                    sub.target, target, tuple(sub.details.get("columns") or ()), self.resolver.qualified(TableRef.parse(references)),
                    tuple(sub.details.get("referenced_columns") or ()), validated=not sub.details.get("not_valid"),
                    enforced=sub.details.get("enforced", True)) if references else None
            if sub.raw_type == "AT_ValidateConstraint" and table is not None:
                fk = self._foreign_key(table, sub.target)
                if fk is not None:
                    locks.add(fk.parent, STATEMENT_LOCKS["FK_PARENT_CHECK"],
                              msg(f"{sub.action} {sub.target}: referans verilen tablo", f"{sub.action} {sub.target}: referenced table"))
                elif (target, sub.target) not in self._script_constraints and sub.target not in {
                        *(c.name for c in table.constraints), *(f.name for f in self.resolver.foreign_keys_from(table))}:
                    report.warn("CONSTRAINT_NOT_IN_SNAPSHOT",
                                msg(f"{sub.target} kısıtı snapshot'ta yok. Bir FK ise başvurduğu tablonun kilidi (ROW SHARE) ve onu "
                                    "okuma süresi bu raporda eksiktir.",
                                    f"Constraint {sub.target} is not in the snapshot. If it is a foreign key, the lock on the table it "
                                    "references (ROW SHARE) and the time to read that table are missing from this report."),
                                incomplete=True)
            if sub.raw_type == "AT_AddConstraint" and sub.target:
                self.resolver.dropped_constraints.discard((target, sub.target))
            if sub.raw_type == "AT_DropConstraint" and sub.target:
                if table is not None:
                    was = self.resolver.objects.renamed_constraints.get((target, sub.target), sub.target)
                    self._key_dropped(table, replace(sub, target=was), locks, report)
                self.resolver.dropped_constraints |= {(target, sub.target), (target, self.resolver.objects.renamed_constraints.get((target, sub.target), sub.target))}
            if sub.raw_type == "AT_DropConstraint" and table is not None:
                fk = self._known_foreign_key(table, self.resolver.objects.renamed_constraints.get((target, sub.target), sub.target))
                if fk is not None:
                    reason = msg(f"{fk.name} FK'si kaldırılırken referans verilen tablo", f"referenced table while dropping FK {fk.name}")
                    locks.add(fk.parent, STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason)
                    self._to_partitions(TableRef.parse(fk.parent), STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason, locks, report)
            if sub.raw_type == "AT_DropConstraint" and (target, sub.target) in self.resolver.objects.foreign_keys:       # the script's
                for parent in dict.fromkeys(e.on for e in self.resolver.objects.edges if (e.kind, e.relation, e.name) == ("constraint", target, sub.target)):
                    reason = msg(f"{sub.target} FK'si kaldırılırken referans verilen tablo", f"referenced table while dropping FK {sub.target}")
                    locks.add(parent, STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason)
                    self._to_partitions(TableRef.parse(parent), STATEMENT_LOCKS["FK_DROP_REFERENCED"], reason, locks, report)
            enforcing = sub.raw_type == "AT_AlterConstraint" and self._alter_enforced(sub, target, table, locks, report)
            if sub.raw_type == "AT_AddInherit" and sub.details.get("parent"):
                locks.add(self.resolver.qualified(TableRef.parse(sub.details["parent"])), STATEMENT_LOCKS["INHERIT (parent)"],
                          msg("INHERIT: üst tablo", "INHERIT: parent table"))
                self._to_children(ddl.target_table, STATEMENT_LOCKS["SELECT"], "INHERIT", locks, report)     # would it inherit from itself?
            if sub.raw_type == "AT_DropInherit" and sub.details.get("parent"):
                locks.add(self.resolver.qualified(TableRef.parse(sub.details["parent"])), STATEMENT_LOCKS["NO INHERIT (parent)"],
                          msg("NO INHERIT: üst tablo", "NO INHERIT: parent table"))
            if sub.raw_type in {"AT_AddInherit", "AT_DropInherit"} and sub.details.get("parent"):
                pair = (self.resolver.qualified(TableRef.parse(sub.details["parent"])), target)
                self._inherit_changes[pair] = sub.raw_type == "AT_AddInherit"
            # DROP COLUMN drops the column's foreign keys, those that point at it only with CASCADE
            if sub.raw_type in {"AT_AlterColumnType", "AT_DropColumn"}:
                others = [(fk.name, fk.ref_schema, fk.ref_table) for t in family for fk in self.resolver.foreign_keys_from(t)
                          if sub.target in fk.columns]
                if sub.raw_type == "AT_AlterColumnType" or sub.details.get("cascade"):
                    others += [(fk.name, fk.schema, fk.table) for t in family for fk in self.resolver.foreign_keys_referencing(t)
                               if sub.target in fk.ref_columns]
                if sub.raw_type == "AT_DropColumn":         # the script's own foreign keys
                    objects = self.resolver.objects
                    others += [(e.name, *e.on.split(".", 1)) for e in objects.edges if e.kind == "constraint" and e.relation == target
                               and sub.target in objects.foreign_keys.get((target, e.name), ())]
                    self.resolver.dropped_constraints |= {(f"{fk.schema}.{fk.table}", fk.name) for t in family for fk in (
                        *(k for k in self.resolver.foreign_keys_from(t) if sub.target in k.columns),
                        *(k for k in self.resolver.foreign_keys_referencing(t) if sub.target in k.ref_columns))}
                for name, schema, other in others:
                    if f"{schema}.{other}" == target:
                        continue
                    reason = msg(f"{sub.action} {sub.target}: {name} FK'sinin diğer tablosu", f"{sub.action} {sub.target}: other table of FK {name}")
                    locks.add(f"{schema}.{other}", STATEMENT_LOCKS["FK_COLUMN_TYPE"], reason)
                    self._to_partitions(TableRef(name=other, schema=schema), STATEMENT_LOCKS["FK_COLUMN_TYPE"], reason, locks, report)
            if sub.raw_type == "AT_DropColumn" and sub.details.get("cascade") and not self._dependents_unknown(report):
                every = {t.qualified for t in family} | {t.qualified for t in family for t in self.resolver.descendants(t)}
                roots = [r for name in sorted(every) for r in dependents.column_roots(self.resolver, name, sub.target)]
                self._drop_dependents(self.resolver.objects.reach(roots), locks, report)
            if sub.raw_type in _SEQUENCE_LOCKS:
                for sequence in self.resolver.owned_sequences(target, sub.target):
                    identity = any(u.identity and f"{u.schema}.{u.name}" == sequence for u in self.resolver.current.sequence_usage or [])
                    key = _SEQUENCE_LOCKS[sub.raw_type] if sub.raw_type != "AT_AlterColumnType" or identity else "SELECT"
                    locks.add(sequence, STATEMENT_LOCKS[key], f"{sub.action} {sub.target}")
            if sub.raw_type in {"AT_SetLogged", "AT_SetUnLogged"} and not self.resolver.work_details(ddl.target_table, sub).get("unchanged"):
                for sequence in self.resolver.owned_sequences(target):
                    locks.add(sequence, STATEMENT_LOCKS["OWNED SEQUENCE"], sub.action)
            if sub.raw_type == "AT_AttachPartition" and sub.target:
                self._attach_locks(ddl, sub, table, locks, report)
            if sub.raw_type in {"AT_DetachPartition", "AT_DetachPartitionFinalize"} and sub.target:
                self._detach_locks(sub, table, locks, report)
                if sub.details.get("concurrent"):
                    # checked on PostgreSQL 18.7: "ALTER TABLE ... DETACH CONCURRENTLY cannot run inside a
                    # transaction block", "cannot detach partitions concurrently when a default partition exists"
                    self._not_in_tx(ctx, report, "DETACH PARTITION CONCURRENTLY")
                    if self.resolver.default_partition(table) is not None:
                        report.error("DETACH_CONCURRENTLY_DEFAULT",
                                     msg(f"{target} tablosunun DEFAULT bölümü var; DETACH PARTITION CONCURRENTLY bu durumda "
                                         "hata verir (\"cannot detach partitions concurrently when a default partition exists\").",
                                         f"{target} has a DEFAULT partition; DETACH PARTITION CONCURRENTLY then fails "
                                         "(\"cannot detach partitions concurrently when a default partition exists\")."))
            old_type = self.resolver.column_type(ddl.target_table, sub.target) \
                if sub.raw_type == "AT_AlterColumnType" else None
            change = self.resolver.type_change(ddl.target_table, sub) if old_type else None
            w, caveat = alter_subcommand_work(sub.raw_type, self.resolver.work_details(ddl.target_table, sub), old_type,
                                              change.work if change else None)
            if enforcing:
                w = Work.SCAN
            if caveat:
                notes.append(f"{sub.action}" + (f" {sub.target}" if sub.target else "") + f": {caveat}")
            if w is Work.UNKNOWN:
                unknown = True
                report.warn("WORK_UNKNOWN", msg(f"{sub.action}: tabloyu yeniden yazıp yazmayacağı belirlenemedi.", f"{sub.action}: could not determine whether it rewrites the table."), incomplete=True, locks_known=True)
            elif _WORK_ORDER.index(w) > _WORK_ORDER.index(work):
                work = w
        # what is not known may be a rewrite, so it hides any smaller work
        return (Work.UNKNOWN if unknown and work is not Work.REWRITE else work), table, notes

    def _key_dropped(self, table: Table, sub: Any, locks: _LockSet, report: LockReport) -> None:
        """DROP CONSTRAINT of a PRIMARY KEY or UNIQUE constraint that foreign keys reference: it fails, or with CASCADE
        drops them and locks their tables ACCESS EXCLUSIVE, partitions too (measured on PostgreSQL 18,
        tests/test_script_search_path.py). https://www.postgresql.org/docs/18/sql-altertable.html"""
        index = next((ix.name for ix in table.indexes if ix.constraint == sub.target), None)
        if index is None and not any(c.name == sub.target and c.type in {"p", "u"} for c in table.constraints):
            return
        if sub.details.get("cascade") and not self._dependents_unknown(report):
            now = next((new for (on, new), was in self.resolver.objects.renamed_constraints.items() if (on, was) == (table.qualified, sub.target)), sub.target)
            self._drop_dependents(self.resolver.objects.reach([dependents.Root("constraint", table.qualified, now)]), locks, report)
        fks, sure = self._references(table, sub.target, index)
        if fks and not sub.details.get("cascade"):
            names = ", ".join(f"{name} ({child})" for child, name in fks)
            text = msg(f"{sub.target} kısıtına şu FK'ler dayanıyor: {names}. CASCADE olmadan DROP CONSTRAINT hata verir.",
                       f"These foreign keys depend on the constraint {sub.target}: {names}. Without CASCADE, DROP CONSTRAINT fails.")
            if sure:
                report.error("CONSTRAINT_REFERENCED", text)
            else:
                report.warn("CONSTRAINT_MAY_BE_REFERENCED",
                            text + msg(" Ancak FK'ler aynı tablodaki başka bir unique indekse de dayanıyor olabilir.",
                                       " They may depend on another unique index of the table instead, though."))
        elif fks:
            self._foreign_keys_go(table, "DROP CONSTRAINT", fks, sure, locks, report)

    def _references(self, table: Table, key: str, index: str | None) -> tuple[dict[tuple[str, str], None], bool]:
        """The foreign keys that depend on a key of the table, and whether that is certain. ``index``: its index; None: not known."""
        keys = {ix.constraint or ix.name: {c for c in (ix.key_columns if ix.key_columns is not None else ix.columns) if c}
                for ix in table.indexes if ix.is_unique and not ix.is_partial}
        columns = keys.pop(key, None)
        # of two keys on the same columns a foreign key depends on one, which an older snapshot does not say; the columns
        # are unknown when the table was locked while the snapshot was taken
        fks = [fk for fk in self.resolver.foreign_keys_referencing(table)
               if (columns in (None, set(fk.ref_columns)) if None in (fk.ref_index, index) else fk.ref_index == index)
               and not self._fk_gone(f"{fk.schema}.{fk.table}", fk.name)]
        known = index is not None and all(fk.ref_index is not None for fk in fks)
        fks = {(f"{fk.schema}.{fk.table}", fk.name): None for fk in fks}
        fks |= {key: None for key, fk in self._script_constraints.items() if fk is not None and fk.parent == table.qualified
                and key not in self.resolver.dropped_constraints and columns in (None, set(fk.parent_columns or columns or ()))}
        return fks, columns is not None and (columns not in keys.values() or (known and not any(k in self._script_constraints for k in fks)))

    def _foreign_keys_go(self, table: Table, what: str, fks: dict[tuple[str, str], None], sure: bool, locks: _LockSet, report: LockReport) -> None:
        """CASCADE drops the foreign keys that depend on a key and locks their tables."""
        if not fks:
            return
        names = ", ".join(f"{name} ({child})" for child, name in fks)
        report.warn("CASCADE_DROPS_FOREIGN_KEYS",
                    (msg(f"{what} ... CASCADE şu FK'leri de düşürür", f"{what} ... CASCADE also drops these foreign keys") if sure else
                     msg(f"{what} ... CASCADE şu FK'leri de düşürebilir", f"{what} ... CASCADE may also drop these foreign keys"))
                    + msg(f": {names}. Bundan sonra bu tablolara, {table.qualified} tablosunda karşılığı olmayan satırlar yazılabilir.",
                          f": {names}. After that, rows without a match in {table.qualified} can be written to these tables."))
        for child, name in fks:
            reason = msg(f"CASCADE: {name} düşürülür", f"CASCADE: {name} is dropped")
            locks.add(child, STATEMENT_LOCKS["DROP TABLE"], reason, conditional=not sure)
            self._to_partitions(TableRef.parse(child), STATEMENT_LOCKS["DROP TABLE"], reason, locks, report)
        self.resolver.objects.foreign_keys_gone(fks, self.resolver, sure)

    def _fk_gone(self, child: str, name: str) -> bool:
        """Whether the script dropped the foreign key earlier."""
        return (child, name) in self.resolver.dropped_constraints or (child, "") in self.resolver.dropped_constraints

    def _without_attached(self, indexed: Table, opts: dict, report: LockReport) -> Table:
        """CREATE INDEX on a partitioned table attaches an equivalent index a partition already
        has instead of building one ("Each partition is first checked to determine whether an
        equivalent index already exists, and if so, that index will become attached",
        https://www.postgresql.org/docs/18/sql-createindex.html). The build size then leaves those
        partitions out. Equivalence is only claimed for plain column indexes; anything less
        certain (expressions, opclasses, predicates, constraint-backed indexes) counts as built."""
        if not opts.get("plain_columns") or opts.get("partial_predicate") or opts.get("nulls_not_distinct") \
                or not opts.get("columns"):
            return indexed
        method = (opts.get("method") or "btree").lower()
        cols, unique = list(opts["columns"]), bool(opts.get("unique"))
        leaves = [t for t in self.resolver.descendants(indexed) if t.kind != "p"]
        matched = [t for t in leaves if any(_equivalent_index(ix, method, cols, unique) for ix in t.indexes)]
        if not matched:
            return indexed
        names = ", ".join(t.qualified for t in matched[:5]) + (" ..." if len(matched) > 5 else "")
        report.info("INDEX_ATTACHES_EXISTING",
                    msg(f"{len(matched)}/{len(leaves)} bölümde eşdeğer bir indeks zaten var ({names}); PostgreSQL "
                        "bunları yeniden oluşturmaz, yeni indekse bağlar. Süre ve kaynak tahmini kalan bölümler içindir.",
                        f"{len(matched)}/{len(leaves)} partitions already have an equivalent index ({names}); "
                        "PostgreSQL attaches those instead of building them. The duration and resource estimates "
                        "cover the remaining partitions."))
        full = sum(t.size_bytes or 0 for t in leaves)
        skip = sum(t.size_bytes or 0 for t in matched)
        if not full or indexed.size_bytes is None:
            return indexed
        frac = max(0.0, 1.0 - skip / full)
        return replace(
            indexed,
            size_bytes=int(indexed.size_bytes * frac),
            total_size_bytes=None if indexed.total_size_bytes is None else int(indexed.total_size_bytes * frac),
            relpages=int(max(indexed.relpages, 0) * frac),
            reltuples=indexed.reltuples * frac if indexed.reltuples > 0 else indexed.reltuples,
        )

    # ----------------------------------------------------------------- partitions

    def _default_scan_locks(self, parent: Table | None, reason: str, locks: _LockSet, report: LockReport) -> None:
        default = self.resolver.default_partition(parent)
        if default is not None:
            locks.add(default.qualified, STATEMENT_LOCKS["DEFAULT PARTITION SCAN"], reason)
            self._to_partitions(TableRef(default.name, default.schema), STATEMENT_LOCKS["DEFAULT PARTITION SCAN"], reason, locks, report)

    def _default_bound_lock(self, parent: Table | None, partition: Table | None, what: str, locks: _LockSet) -> None:
        """Without the partition, the parent's DEFAULT partition accepts its range again."""
        default = self.resolver.default_partition(parent)
        if default is not None and default is not partition:
            locks.add(default.qualified, STATEMENT_LOCKS["DEFAULT PARTITION BOUND"],
                      msg(f"{what}: DEFAULT bölümün sınırı değişir", f"{what}: the bound of the DEFAULT partition changes"))

    def _partition_foreign_key_locks(self, parent: Table | None, partition: Table | None, what: str,
                                     locks: _LockSet, report: LockReport, detach: bool = False) -> None:
        """The tables on the other side of the partitioned table's foreign keys. The partitions of a referencing
        table are not locked, those of a referenced one are (measured on PostgreSQL 18)."""
        if parent is None:
            return
        for fk in partitions.own_foreign_keys(self.resolver, parent):
            exists = partition is not None and not detach \
                and partitions.equivalent_foreign_key(self.resolver, fk, partition) is not None
            rule = STATEMENT_LOCKS["PARTITION FOREIGN KEY EXISTS" if exists else "PARTITION FOREIGN KEY"]
            reason = msg(f"{what}: {fk.name} FK'sinin başvurduğu tablo", f"{what}: table referenced by FK {fk.name}")
            other = TableRef(fk.ref_table, fk.ref_schema)
            locks.add(other.qualified, rule, reason)
            self._to_partitions(other, rule, reason, locks, report)
        rule = STATEMENT_LOCKS["DETACH REFERENCED PARTITION" if detach else "PARTITION FOREIGN KEY"]
        for fk in partitions.referencing_foreign_keys(self.resolver, parent):
            locks.add(f"{fk.schema}.{fk.table}", rule,
                      msg(f"{what}: {fk.name} FK'si ile başvuran tablo", f"{what}: table that references it with FK {fk.name}"))

    def _attach_locks(self, ddl: Any, sub: Any, table: Table | None, locks: _LockSet, report: LockReport) -> None:
        rule, ref = STATEMENT_LOCKS["ATTACH PARTITION (partition)"], TableRef.parse(sub.target)
        reason = msg("ATTACH PARTITION (eklenen bölüm)", "ATTACH PARTITION (attached partition)")
        if ddl.operation != "ALTER TABLE":      # ALTER INDEX ... ATTACH PARTITION
            found = self.resolver.index(ref)
            locks.add(f"{found[0].schema}.{found[1].name}" if found else self.resolver.qualified(ref), rule, reason)
            return
        locks.add(self.resolver.qualified(ref), rule, reason)
        self._to_partitions(ref, rule, reason, locks, report)
        self._default_scan_locks(table, msg("ATTACH PARTITION: DEFAULT bölüm taranır", "ATTACH PARTITION: DEFAULT partition is scanned"), locks, report)
        self._partition_foreign_key_locks(table, self.resolver.table(ref), "ATTACH PARTITION", locks, report)

    def _detach_locks(self, sub: Any, table: Table | None, locks: _LockSet, report: LockReport) -> None:
        concurrent = sub.details.get("concurrent")
        what = "DETACH PARTITION CONCURRENTLY" if concurrent else "DETACH PARTITION"
        rule, ref = STATEMENT_LOCKS[f"{what} (partition)" if concurrent else what], TableRef.parse(sub.target)
        reason = msg(f"{what} (ayrılan bölüm)", f"{what} (detached partition)")
        locks.add(self.resolver.qualified(ref), rule, reason)
        self._to_partitions(ref, rule, reason, locks, report)
        self._default_bound_lock(table, self.resolver.table(ref), what, locks)
        self._partition_foreign_key_locks(table, self.resolver.table(ref), what, locks, report, detach=True)

    def _alter_enforced(self, sub: Any, target: str, table: Table | None, locks: _LockSet, report: LockReport) -> bool:
        """ALTER CONSTRAINT ... [NOT] ENFORCED (PostgreSQL 18, foreign keys only). ENFORCED adds the triggers on the
        referenced table and verifies the existing rows, which the documentation does not say; NOT ENFORCED drops
        the triggers. Nothing happens when the foreign key already is what is asked for. Locks and scans measured
        (tests/test_partition_operations.py). Returns whether the rows are verified."""
        name, enforced = sub.details.get("constraint"), sub.details.get("enforced")
        if enforced is None:
            return False
        if table is None:           # the script made it
            if (own := self._script_constraints.get((target, name))) is not None and own.parent != target and (
                    getattr(self.resolver.objects.table_constraints.get(target, {}).get(name), "enforced", own.enforced) != enforced):
                locks.add(own.parent, STATEMENT_LOCKS["ADD FOREIGN KEY" if enforced else "FK_DROP_REFERENCED"],
                          msg(f"ALTER CONSTRAINT {name}: referans verilen tablo", f"ALTER CONSTRAINT {name}: referenced table"))
            return False
        fk = self._known_foreign_key(table, name)
        if fk is None:
            report.warn("CONSTRAINT_NOT_IN_SNAPSHOT",
                        msg(f"{name} kısıtı snapshot'ta yok. Başvurduğu tablonun kilidi ve FK doğrulamasının süresi bu raporda eksiktir.",
                            f"Constraint {name} is not in the snapshot. The lock on the table it references and the time to "
                            "verify the foreign key are missing from this report."), incomplete=True)
            return False
        if self.resolver.objects.enforced.get((target, name), fk.enforced) == enforced:
            return False
        rule = STATEMENT_LOCKS["ADD FOREIGN KEY" if enforced else "FK_DROP_REFERENCED"]
        reason = msg(f"ALTER CONSTRAINT {name}: referans verilen tablo", f"ALTER CONSTRAINT {name}: referenced table")
        locks.add(fk.parent, rule, reason)
        self._to_partitions(TableRef.parse(fk.parent), rule, reason, locks, report)
        return enforced

    def _partition_duration(self, stmt: ParsedStatement, effects: Any, report: LockReport) -> DurationEstimate | None:
        """ATTACH PARTITION, DETACH PARTITION and CREATE TABLE ... PARTITION OF work on other tables than the one they
        name first: the partition, the DEFAULT partition, the tables of the foreign keys. None for other statements.

        Scans counted on PostgreSQL 18 (tests/test_partition_operations.py). ATTACH reads the partition once for its
        bound, once per index it builds and once per foreign key it verifies. A CHECK constraint that proves the bound
        saves the first scan; only the shadow database (``effects``) can tell, without it the scan is counted."""
        ddl = stmt.ddl
        if ddl is None:
            return None
        cost = _Cost()
        built: list[tuple[Table, Index]] = []
        measured = set(effects.scanned) if effects is not None else None
        sub = next((s for s in ddl.subcommands if s.raw_type in {
            "AT_AttachPartition", "AT_DetachPartition", "AT_DetachPartitionFinalize"}), None)
        if ddl.operation in {"CREATE TABLE", "CREATE FOREIGN TABLE"} and ddl.options.get("partition_of"):
            for name in ddl.options["partition_of"]:
                self._scan_default(self.resolver.table(name), measured, cost)
        elif ddl.operation != "ALTER TABLE" or sub is None or not sub.target:
            return None
        else:
            parent, ref = self.resolver.table(ddl.target_table), TableRef.parse(sub.target)
            name, partition = self.resolver.qualified(ref), self.resolver.table(ref)
            if sub.raw_type != "AT_AttachPartition":
                if parent is not None:
                    checks = [self._check_of(fk, parent=name) for fk in partitions.referencing_foreign_keys(self.resolver, parent)]
                    self._add_cost(cost, checks)
            else:
                if parent is None and partition is not None:
                    report.warn("PARTITION_PARENT_NOT_IN_SNAPSHOT",
                                msg(f"{self.resolver.qualified(ddl.target_table)} snapshot'ta yok. ATTACH PARTITION, onun bölümde bulunmayan "
                                    "indekslerini kurar ve FK'lerini doğrular; bunların süresi ve FK'lerin kilitleri bu raporda eksiktir.",
                                    f"{self.resolver.qualified(ddl.target_table)} is not in the snapshot. ATTACH PARTITION builds those of its "
                                    "indexes that the partition lacks and verifies its foreign keys; their time and the locks of "
                                    "the foreign keys are missing from this report."), incomplete=True)
                if partition is None:
                    if name in self.resolver.created_in_script and name not in self.resolver.filled_in_script:
                        self._scan_default(parent, measured, cost)
                    else:
                        cost.unknown.add(name)
                else:
                    built = self._attach_cost(sub, parent, partition, measured, effects, cost)
        if cost.unknown:
            names = ", ".join(sorted(cost.unknown))
            report.warn("PARTITION_WORK_NOT_ESTIMATED",
                        msg(f"Boyutu bilinmeyen tablolar var ({names}); süre tahmini yapılamadı.",
                            f"The size of some tables is unknown ({names}); no duration estimate is possible."), incomplete=True,
                        locks_known=cost.unknown <= self.resolver.created_in_script)
        work = Work.INDEX_BUILD if built else Work.SCAN if cost.parts or cost.unknown else Work.METADATA
        if work is Work.METADATA:
            d = self._duration(work, None, None)
        elif cost.unknown:
            d = DurationEstimate(None, work.value, msg("Tablo boyutu bilinmiyor.", "Table size unknown."), "unknown")
        else:
            d = DurationEstimate(cost.seconds, work.value, " + ".join(cost.parts), "low", default_speed=cost.default_speed,
                                 expected_seconds=cost.expected or None)
        d.verifies_foreign_key = True
        return d

    def _attach_cost(self, sub: Any, parent: Table | None, partition: Table, measured: set[str] | None, effects: Any,
                     cost: _Cost) -> list[tuple[Table, Index]]:
        leaves = partitions.leaves(self.resolver, partition)
        read = measured is None or any(t.qualified in measured for t in leaves)
        # the first partition of a table, attached as DEFAULT, accepts every row: no scan (measured)
        first_default = sub.details.get("default") and parent is not None and not self.resolver.partitions(parent)
        if read and not first_default:
            self._scan_cost(leaves, msg(f"{partition.qualified} taraması", f"scan of {partition.qualified}"), cost)
        self._scan_default(parent, measured, cost)
        if parent is None:
            return []
        built = partitions.missing_indexes(self.resolver, parent, partition) \
            if effects is None or effects.new_indexes else []
        if built:
            builds = _Cost()
            for leaf, index in built:
                d = self._duration(Work.INDEX_BUILD, leaf, None, [self._existing_index_spec(index)])
                if d.seconds is None:
                    cost.unknown.add(leaf.qualified)
                else:
                    builds.add(d.seconds, d.expected_seconds if d.seconds else 0.0, d.default_speed)
            names = ", ".join(sorted({i.name for _, i in built}))
            cost.add(builds.seconds, builds.expected, builds.default_speed)
            cost.parts.append(msg(f"bölümde olmayan indekslerin kurulması ({names}) ~{fmt_seconds(builds.seconds)}",
                                  f"building the indexes the partition lacks ({names}) ~{fmt_seconds(builds.seconds)}"))
        if read:
            checks = []
            for fk in partitions.own_foreign_keys(self.resolver, parent):
                own = partitions.equivalent_foreign_key(self.resolver, fk, partition)
                if fk.enforced and (own is None or not own.validated):
                    checks.append(self._check_of(fk, child=partition.qualified))
            self._add_cost(cost, checks)
        return built

    def _add_cost(self, cost: _Cost, checks: list[_FkCheck]) -> None:
        checks = [c for c in checks if c.enforced]
        if checks:
            fks = self._foreign_key_cost(checks)
            cost.add(fks.seconds, fks.expected, fks.default_speed)
            cost.parts += fks.parts
            cost.unknown |= fks.unknown

    def _scan_default(self, parent: Table | None, measured: set[str] | None, cost: _Cost) -> None:
        default = self.resolver.default_partition(parent)
        if default is None:
            return
        leaves = [t for t in partitions.leaves(self.resolver, default) if measured is None or t.qualified in measured]
        if leaves:
            self._scan_cost(leaves, msg(f"DEFAULT bölüm {default.qualified} taraması", f"scan of the DEFAULT partition {default.qualified}"), cost)

    def _scan_cost(self, tables: list[Table], what: str, cost: _Cost) -> None:
        cost.unknown |= {t.qualified for t in tables if t.size_bytes is None}
        mb, t = sum(x.size_bytes or 0 for x in tables) / 1024 / 1024, self.throughput
        typical = t.usual_for("scan_mb_per_s")
        cost.add(mb / t.scan_mb_per_s, mb / typical if typical else None, t.is_default("scan_mb_per_s"))
        cost.parts.append(what + msg(f": {mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/sn", f": {mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/s")
                          + f" ({t.label_for('scan_mb_per_s')})")

    def _to_rows(self, ref: TableRef, rule: LockRule, reason: str, locks: _LockSet, report: LockReport, conditional: bool = False,
                 pruned: bool = True) -> None:
        """The tables that hold the rows a query reads: the partitions that pruning may leave (all of them are listed, see
        TableLock.may_be_pruned) and the inheritance children. ``pruned``: False when every partition is locked.
        https://www.postgresql.org/docs/18/ddl-partitioning.html#DDL-PARTITION-PRUNING"""
        self._to_partitions(ref, rule, reason, locks, report, conditional=conditional, may_be_pruned=pruned)
        self._to_children(ref, rule, reason, locks, report, conditional=conditional)

    def _to_partitions(self, ref: TableRef, rule: LockRule, reason: str, locks: _LockSet, report: LockReport, *,
                       conditional: bool = False, may_be_pruned: bool = False) -> None:
        """Without ONLY, ALTER TABLE / TRUNCATE / DROP on a partitioned table act on every partition
        too, and lock each of them in the same mode (ATTACH/DETACH PARTITION are the exception).
        https://www.postgresql.org/docs/18/sql-altertable.html ("If ONLY is not specified, the table
        and all its descendant tables (if any) are altered"), sql-truncate.html, ddl-partitioning.html.
        """
        table = self.resolver.table(ref)
        if table is None or table.kind != "p" or ref.only:
            return
        if may_be_pruned and not conditional:
            self._above(table, reason, locks)
        parts = self.resolver.descendants(table)
        for part in parts:
            locks.add(part.qualified, rule, msg(f"{reason}: {table.qualified} bölümü", f"{reason}: partition of {table.qualified}"),
                      conditional=conditional, may_be_pruned=may_be_pruned)
        if not parts and not any(t.parent == table.qualified for t in self.resolver.tables):    # else: the script detached or dropped them
            report.warn("PARTITIONS_NOT_IN_SNAPSHOT",
                        msg(f"{table.qualified} bölümlü bir tablo ama bölümleri snapshot'ta yok; bölümlerin alacağı "
                            "kilitler listelenemedi (snapshot'ı bölümlerin şemalarıyla birlikte alın).",
                            f"{table.qualified} is partitioned but none of its partitions are in the snapshot; the locks "
                            "taken on the partitions are not listed (take the snapshot with the partitions' schemas)."),
                        incomplete=True)

    def _to_children(self, ref: TableRef, rule: LockRule, reason: str, locks: _LockSet, report: LockReport,
                     direct: bool = False, conditional: bool = False) -> list[str]:
        """The inheritance children (CREATE TABLE ... INHERITS) the statement also acts on, unless it says ONLY; added
        to ``locks`` and returned. ``direct``: only those right below the table, whatever ``ref`` says.
        https://www.postgresql.org/docs/18/ddl-inherit.html"""
        table = self.resolver.table(ref)
        if table is None or table.kind == "p" or (ref.only and not direct):
            return []
        find = self.resolver.inheritance_children if direct else self.resolver.all_inheritance_children
        children = find(table, self._inherit_changes)
        for name in children:
            locks.add(name, rule, msg(f"{reason}: {table.qualified} tablosunun kalıtım alt tablosu", f"{reason}: inheritance child of {table.qualified}"),
                      conditional=conditional)
        unknown = [n for n in children if self.resolver.table(n) is None]
        if unknown and not any(n.code == "INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT" for n in report.notes):
            names = ", ".join(unknown[:5]) + (" ..." if len(unknown) > 5 else "")
            report.warn("INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT",
                        msg(f"{table.qualified} tablosundan kalıtım alan {names} snapshot'ta yok. Kilidi listelendi, ama kendi alt "
                            "tablolarının ve FK'lerinin kilitleri ile onda geçecek süre bu raporda eksiktir.",
                            f"{names} inherits from {table.qualified} and is not in the snapshot. Its lock is listed, but the locks of "
                            "its own children and foreign keys and the time spent on it are missing from this report."),
                        incomplete=True)
        return children

    # ----------------------------------------------------------------- duration & advice

    def _children_work(self, stmt: ParsedStatement, work: Work, table: Table | None, measured: bool) -> list[tuple[Table, Work]]:
        """The inheritance children whose rows the statement reads or writes as well. ``measured``: ``work`` is what the
        shadow database did to the parent; the children, which have the same columns, are not expected to need more."""
        ddl = stmt.ddl
        if ddl is None or table is None or table.kind == "p" or work in (Work.NONE, Work.METADATA, Work.ROWS, Work.UNKNOWN):
            return []
        subs = []
        if ddl.operation == "ALTER TABLE":
            subs = [s for s in ddl.subcommands if inheritance.reaches_children(self.resolver, table, s, ddl.target_table.only)]
            if not subs or ddl.target_table.only:
                return []
        elif ddl.operation != "VACUUM" or any(r.only for r in stmt.tables_written):
            return []
        out = []
        for child in map(self.resolver.table, self.resolver.all_inheritance_children(table, self._inherit_changes)):
            if child is None or child.kind != "r":      # a foreign table's rows are elsewhere
                continue
            works = [inheritance.child_work(self.resolver, child, s) for s in subs] or [work]
            most = max((w for w in works if w is not Work.UNKNOWN), key=_WORK_ORDER.index, default=Work.METADATA)
            if measured:
                most = min(most, work, key=_WORK_ORDER.index)
            if most not in (Work.NONE, Work.METADATA):
                out.append((child, most))
        return out

    def _add_child(self, stmt: ParsedStatement, child: Table, work: Work, d: DurationEstimate) -> None:
        """Adds a child that needs other work than its parent (a scan where the parent builds an index, its own
        indexes to rebuild)."""
        specs, changes = None, []
        if work is Work.INDEX_BUILD:
            ref = TableRef(child.name, child.schema)
            changes = [self.resolver.type_change(ref, s) if s.raw_type == "AT_AlterColumnType" else None for s in stmt.ddl.subcommands]
            rebuilt: list[Index] = []
            for change in changes:
                rebuilt += [i for i in (change.rebuilt if change else []) if i not in rebuilt]
            specs = [self._existing_index_spec(i) for i in rebuilt] or None
            child = self._with_new_collations(changes, child)
        own = self._duration(work, child, None, specs)
        if any(c is not None and c.rechecked for c in changes):
            self._add_check_scan(own, child)
        d.seconds = d.seconds + own.seconds if d.seconds is not None and own.seconds is not None else None
        d.expected_seconds = d.expected_seconds + own.expected_seconds \
            if d.expected_seconds is not None and own.expected_seconds is not None else None
        d.default_speed = d.default_speed or own.default_speed
        d.basis += f" + {child.qualified}: {own.basis}"
        if d.seconds is None:
            d.confidence = "unknown"

    def _duration(self, work: Work, table: Table | None, impact: ImpactReport | None,
                  specs: list[IndexSpec] | None = None) -> DurationEstimate:
        if work in (Work.NONE, Work.METADATA):
            return DurationEstimate(0.0, work.value, msg("Yalnızca katalog değişikliği: kilit alındıktan sonra anlık.", "Catalog change only: instant once the lock is acquired."), "medium")
        if work is Work.ROWS:
            if impact is None:
                return DurationEstimate(None, work.value, msg("Etkilenen satır sayısı bilinmiyor.", "The number of affected rows is unknown."), "unknown")
            rows = [m.estimate.rows for m in impact.modifications if m.operation != "TRUNCATE"]
            cascade = impact.total_cascade_rows()
            if any(r is None for r in rows) or cascade is None:
                return DurationEstimate(None, work.value, msg("Etkilenen satır sayısı bilinmiyor.", "The number of affected rows is unknown."), "unknown")
            total = sum(rows) + cascade
            row_triggers = sum(1 for t in impact.triggers if t.level == "ROW")
            rate = self.throughput.dml_rows_per_s
            seconds = total / rate * (1 + 0.5 * row_triggers)
            rows_seconds = seconds
            typical = self.throughput.usual_for("dml_rows_per_s")
            expected = total / typical * (1 + 0.5 * row_triggers) if typical else None
            basis = (msg(f"~{total:,.0f} satır / {rate:,.0f} satır/sn ({self.throughput.label_for('dml_rows_per_s')})", f"~{total:,.0f} rows / {rate:,.0f} rows/s ({self.throughput.label_for('dml_rows_per_s')})")
                     + (msg(f", {row_triggers} satır seviyesi trigger", f", {row_triggers} row-level triggers") if row_triggers else ""))
            default_speed = self.throughput.is_default("dml_rows_per_s")
            # finding the rows: each table the plan reads sequentially is read in full. Without this a
            # statement that changes few rows found by scanning a large table was estimated far too low
            # (benchmark D10: 0.19 s estimated, 0.90 s real with calibrated speeds).
            scanned_mb = 0.0
            for relation in impact.seq_scanned:
                schema, _, name = cut(relation)
                t = self.resolver.table(TableRef(name=name, schema=schema or None))
                if t is not None and t.size_bytes:
                    scanned_mb += t.size_bytes / 1024 / 1024
            if scanned_mb:
                scan_rate = self.throughput.scan_mb_per_s
                seconds += scanned_mb / scan_rate
                typical_scan = self.throughput.usual_for("scan_mb_per_s")
                expected = expected + scanned_mb / typical_scan if expected is not None and typical_scan else None
                basis += msg(f" + tam tarama {scanned_mb:,.1f} MB / {scan_rate:,.0f} MB/sn "
                             f"({self.throughput.label_for('scan_mb_per_s')})",
                             f" + full scan {scanned_mb:,.1f} MB / {scan_rate:,.0f} MB/s "
                             f"({self.throughput.label_for('scan_mb_per_s')})")
                default_speed = default_speed or self.throughput.is_default("scan_mb_per_s")
            estimate = DurationEstimate(seconds, work.value, basis, "low", default_speed=default_speed,
                                        expected_seconds=expected, rows_seconds=rows_seconds)
            self._cold(estimate, impact)
            return estimate
        if work is Work.UNKNOWN or table is None:
            return DurationEstimate(None, work.value, msg("Tablo boyutu veya yapılacak iş bilinmiyor.", "The table size or the work to be done is unknown."), "unknown")
        if work is Work.INDEX_BUILD and specs:
            estimate = self._index_duration(specs, table)
            if estimate is not None:
                return estimate
        size = table.total_size_bytes if work is Work.REWRITE and table.total_size_bytes else table.size_bytes
        if size is None:
            return DurationEstimate(None, work.value, msg("Tablo boyutu bilinmiyor.", "Table size unknown."), "unknown")
        mbps = self.throughput.mb_per_s(work)
        source = self.throughput.label_for(_SPEED_KEYS[work])
        seconds = size / 1024 / 1024 / mbps
        typical = self.throughput.usual_for(_SPEED_KEYS[work])
        label = {Work.SCAN: msg("tam tarama", "full scan"), Work.INDEX_BUILD: msg("indeks oluşturma", "index build"), Work.REWRITE: msg("tablo yeniden yazımı", "table rewrite")}[work]
        return DurationEstimate(
            seconds, work.value,
            msg(f"{label}: {size / 1024 / 1024:,.1f} MB / {mbps:,.0f} MB/sn ({source})", f"{label}: {size / 1024 / 1024:,.1f} MB / {mbps:,.0f} MB/s ({source})"),
            "low",
            default_speed=self.throughput.is_default(_SPEED_KEYS[work]),
            expected_seconds=size / 1024 / 1024 / typical if typical else None,
        )

    def _add_check_scan(self, d: DurationEstimate, table: Table | None) -> None:
        """Each index build reads the table by itself; verifying the CHECK constraints reads it once more, all of
        them in one scan (scans counted on PostgreSQL 18, tests/test_type_change_rebuilds.py)."""
        if d.seconds is None or table is None or not table.size_bytes:
            return
        mb, rate = table.size_bytes / 1024 / 1024, self.throughput.scan_mb_per_s
        label, typical = self.throughput.label_for("scan_mb_per_s"), self.throughput.usual_for("scan_mb_per_s")
        d.seconds += mb / rate
        d.expected_seconds = d.expected_seconds + mb / typical if d.expected_seconds is not None and typical else None
        d.default_speed = d.default_speed or self.throughput.is_default("scan_mb_per_s")
        d.basis += msg(f" + CHECK doğrulaması {mb:,.1f} MB / {rate:,.0f} MB/sn ({label})",
                       f" + CHECK verification {mb:,.1f} MB / {rate:,.0f} MB/s ({label})")

    def _foreign_keys_verified(self, ddl: Any, table: Table) -> tuple[list[_FkCheck], bool]:
        """The foreign keys the statement verifies, and whether they are its only work besides the catalog.

        - ADD FOREIGN KEY, unless NOT VALID or NOT ENFORCED; ADD COLUMN ... REFERENCES with a DEFAULT (a column of
          NULLs has nothing to verify)
        - VALIDATE CONSTRAINT of one not validated yet; ALTER CONSTRAINT ... ENFORCED of one that is NOT ENFORCED
        - a rewrite, for a column whose type changes, on either side; not without a rewrite
        Scans counted on PostgreSQL 18 (tests/test_fk_duration.py, tests/test_type_change_rebuilds.py)."""
        checks: dict[tuple, _FkCheck] = {}
        alone = True
        altered = {s.target for s in ddl.subcommands if s.raw_type == "AT_AlterColumnType"}
        for sub in ddl.subcommands:
            references = sub.details.get("references")
            work = alter_subcommand_work(sub.raw_type, self.resolver.work_details(ddl.target_table, sub))[0]
            if references and work not in (Work.METADATA, Work.NONE):
                columns = sub.details.get("columns") or [sub.target]
                name = sub.target if sub.raw_type == "AT_AddConstraint" and sub.target else f"({', '.join(columns)})"
                check = _FkCheck(name, table.qualified, tuple(columns), self.resolver.qualified(TableRef.parse(references)),
                                 tuple(sub.details.get("referenced_columns") or ()))
                checks[(table.qualified, name, len(checks))] = check
                alone = alone and work is Work.SCAN and "CHECK" not in (sub.details.get("constraints") or [])
            elif sub.raw_type == "AT_ValidateConstraint" and (fk := self._foreign_key(table, sub.target)) is not None:
                checks[(table.qualified, fk.name)] = fk
            elif sub.details.get("enforced") and sub.raw_type == "AT_AlterConstraint" \
                    and (fk := self._known_foreign_key(table, sub.details["constraint"])) is not None and not fk.enforced:
                checks[(table.qualified, fk.name)] = fk
            elif work not in (Work.METADATA, Work.NONE):
                alone = False
        family = {table.qualified: table}
        if altered and table.kind != "p":
            family |= {n: self.resolver.table(n) for n in self.resolver.all_inheritance_children(table, self._inherit_changes)}
        for fk in [fk for t in family.values() if t is not None
                   for fk in (*self.resolver.foreign_keys_from(t), *self.resolver.foreign_keys_referencing(t))]:
            child, parent = f"{fk.schema}.{fk.table}", f"{fk.ref_schema}.{fk.ref_table}"
            if fk.validated and fk.enforced and ((child in family and altered & set(fk.columns))
                                                 or (parent in family and altered & set(fk.ref_columns))):
                checks[(child, fk.name)] = _FkCheck(fk.name, child, tuple(fk.columns), parent, tuple(fk.ref_columns), again=True)
        return list(checks.values()), alone

    def _foreign_key(self, table: Table, name: str | None) -> _FkCheck | None:
        """The foreign key ``name`` that VALIDATE CONSTRAINT still has to verify."""
        fk = self._known_foreign_key(table, name)
        return None if fk is None or fk.validated else fk

    def _known_foreign_key(self, table: Table, name: str | None) -> _FkCheck | None:
        """The foreign key ``name`` as the script left it. A constraint the script added comes before the snapshot's:
        DROP CONSTRAINT, then ADD CONSTRAINT with the same name, is the usual way to change ON DELETE."""
        if (table.qualified, name) in self._script_constraints:
            return self._script_constraints[(table.qualified, name)]
        return next((self._check_of(fk) for fk in self.resolver.foreign_keys_from(table) if fk.name == name), None)

    @staticmethod
    def _check_of(fk: ForeignKey, child: str | None = None, parent: str | None = None) -> _FkCheck:
        return _FkCheck(fk.name, child or f"{fk.schema}.{fk.table}", tuple(fk.columns),
                        parent or f"{fk.ref_schema}.{fk.ref_table}", tuple(fk.ref_columns),
                        validated=fk.validated, enforced=fk.enforced)

    def _add_foreign_keys(self, ddl: Any, table: Table, work: Work, report: LockReport) -> None:
        """Verifying a foreign key joins the two tables, which takes longer than reading them (5 million rows on
        each side: 2.1 s, against 0.14 s for a scan of one). Timed on PostgreSQL 18 for seven pairs of tables
        (int, text and uuid keys, 3-5 million rows against 1 thousand to 3 million): per row of either table, as
        much as 17-30 bytes of B-tree entries of the same key. So the rows are charged as index entries (key
        width + INDEX_TUPLE_OVERHEAD); a small referenced table (3 bytes per row) comes out too slow, the safe side.

        A small referencing table is looked up in the referenced table's index instead (against 5 million rows:
        up to 100 thousand rows, 1-5 us each from the cache). A lookup is charged as two random reads, the index
        page and the table page; whichever of the two is faster counts, as the planner would choose. With these
        charges lookups win only far below the size where PostgreSQL 18 switched to a hash join.

        A partitioned referencing table is verified partition by partition, each against the whole referenced
        table."""
        d = report.duration
        checks, alone = self._foreign_keys_verified(ddl, table)
        if d is None or not checks or work in (Work.METADATA, Work.NONE):
            return
        again = sorted({c.name for c in checks if c.again})
        if again:
            names = ", ".join(again)
            report.info("FK_VERIFIED_AGAIN",
                        msg(f"Tablo yeniden yazıldığı için tipi değişen kolondaki FK'ler yeniden doğrulanır: {names}. İki tablo da "
                            "kilit altında okunur ve satırları eşleştirilir.",
                            f"Because the table is rewritten, the foreign keys on the changed column are verified again: {names}. "
                            "Both tables are read and their rows matched under the lock."))
        if d.seconds is None:
            return
        cost = self._foreign_key_cost(checks)
        unknown = cost.unknown
        if unknown:
            report.warn("FK_VERIFICATION_NOT_ESTIMATED",
                        msg(f"FK doğrulamasının süresi eksik: {', '.join(sorted(unknown))} tablosunun boyutu bilinmiyor.",
                            f"The foreign key verification is missing from the duration: the size of {', '.join(sorted(unknown))} is unknown."),
                        incomplete=True, locks_known=True)
        if any(self.resolver.table(n) is None for c in checks for n in (c.child, c.parent)) or unknown:
            alone = False       # the scan of the referencing table stays: the least that is known
        basis = cost.parts[0]
        if alone and work is Work.SCAN:
            d.seconds, d.expected_seconds, d.basis, d.default_speed = cost.seconds, cost.expected, basis, cost.default_speed
        elif cost.seconds:
            d.seconds += cost.seconds
            d.expected_seconds = d.expected_seconds + cost.expected if d.expected_seconds is not None and cost.expected is not None else None
            d.basis += " + " + basis
            d.default_speed = d.default_speed or cost.default_speed

    def _foreign_key_cost(self, checks: list[_FkCheck]) -> _Cost:
        """The time to verify the foreign keys; see _add_foreign_keys."""
        t = self.throughput
        scan_typical, key_typical = t.usual_for("scan_mb_per_s"), t.usual_for("index_key_mb_per_s")
        scan_mb = entry_mb = lookups = seconds = 0.0
        expected: float | None = 0.0
        unknown: set[str] = set()
        for check in checks:
            parent = self._fk_side(check.parent, check.parent_columns, unknown)
            child = self.resolver.table(check.child)
            leaves = [p for p in self.resolver.descendants(child) if p.kind != "p"] if child is not None and child.kind == "p" else []
            for name in [leaf.qualified for leaf in leaves] or [check.child]:
                side = self._fk_side(name, check.columns, unknown)
                if side is None or parent is None:
                    continue
                read, entries = side.mb + parent.mb, side.entry_mb + parent.entry_mb
                joined = read / t.scan_mb_per_s + entries / t.index_key_mb_per_s
                reads = 2 * side.rows * t.random_read_ms / 1000
                looked_up = side.mb / t.scan_mb_per_s + reads
                if looked_up < joined:
                    scan_mb, lookups = scan_mb + side.mb, lookups + side.rows
                else:
                    scan_mb, entry_mb = scan_mb + read, entry_mb + entries
                seconds += min(joined, looked_up)
                if expected is not None and scan_typical and key_typical:
                    expected += min(read / scan_typical + entries / key_typical, side.mb / scan_typical + reads)
                else:
                    expected = None
        parts = [msg(f"tarama {scan_mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/sn", f"scan {scan_mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/s")
                 + f" ({t.label_for('scan_mb_per_s')})"]
        if entry_mb:
            parts.append(msg(f"eşleştirme {entry_mb:,.1f} MB / {t.index_key_mb_per_s:,.0f} MB/sn",
                             f"matching {entry_mb:,.1f} MB / {t.index_key_mb_per_s:,.0f} MB/s") + f" ({t.label_for('index_key_mb_per_s')})")
        if lookups:
            parts.append(msg(f"{lookups:,.0f} indeks araması x 2 okuma x {t.random_read_ms:g} ms", f"{lookups:,.0f} index lookups x 2 reads x {t.random_read_ms:g} ms"))
        basis = msg("FK doğrulaması: ", "foreign key verification: ") + " + ".join(parts)
        default = t.is_default("scan_mb_per_s") or bool(entry_mb and t.is_default("index_key_mb_per_s"))
        return _Cost(seconds, expected, [basis], default, unknown)

    def _fk_side(self, name: str, columns: tuple[str, ...], unknown: set[str]) -> _FkSide | None:
        """The size of one table of a foreign key; its name goes to ``unknown`` when that is not known."""
        table = self.resolver.table(name)
        if table is None and name in self.resolver.created_in_script and name not in self.resolver.filled_in_script:
            return None         # created by the script and still empty
        rows = table.reltuples if table is not None else None
        if table is not None and table.size_bytes == 0:
            rows = 0            # never analyzed (reltuples -1), but empty
        if table is None or table.size_bytes is None or rows is None or rows < 0:
            unknown.add(name)
            return None
        if not columns:         # REFERENCES without a column list: the primary key
            columns = next((tuple(c for c in i.columns if c) for i in table.indexes if i.is_primary), ()) or ("",)
        width = sum(self._key_width(table, c, None) for c in columns) + INDEX_TUPLE_OVERHEAD
        return _FkSide(table.size_bytes / 1024 / 1024, rows, rows * width / 1024 / 1024)

    def _index_specs(self, stmt: ParsedStatement, table: Table | None,
                     changes: list[TypeChange | None]) -> list[IndexSpec] | None:
        """The indexes the statement builds; None when not known (the table-size formula is used)."""
        ddl = stmt.ddl
        if ddl is None:
            return None
        if ddl.operation == "CREATE INDEX":
            return [IndexSpec((ddl.options.get("method") or "btree").lower(), tuple(ddl.options.get("columns") or ()),
                              byte_order=tuple(ddl.options.get("byte_order") or ()))]
        if stmt.statement_type == "REINDEX":
            if ddl.object_type == "INDEX" and ddl.object_name:
                found = self.resolver.index(ddl.object_name)
                indexes = [found[1]] if found else []
            else:
                indexes = list(table.indexes) if table is not None else []
            # REINDEX TABLE rebuilds each index with its own scan of the table
            return [self._existing_index_spec(i) for i in indexes] or None
        specs = []
        rebuilt: list[Index] = []
        for sc, change in zip(ddl.subcommands, changes):
            d = sc.details
            if sc.raw_type == "AT_AddConstraint" and not d.get("using_index"):
                if d.get("constraint_type") in {"PRIMARY", "UNIQUE"}:
                    specs.append(IndexSpec("btree", tuple(d.get("columns") or ())))
                elif d.get("constraint_type") == "EXCLUSION":
                    specs.append(IndexSpec("gist", tuple(d.get("columns") or ())))
            elif sc.raw_type == "AT_AddColumn" and {"PRIMARY", "UNIQUE"} & set(d.get("constraints") or []):
                specs.append(IndexSpec("btree", (sc.target,)))
            elif sc.raw_type == "AT_AlterColumnType":
                # an index on two changed columns is rebuilt once
                rebuilt += [i for i in (change.rebuilt if change else []) if i not in rebuilt]
        return specs + [self._existing_index_spec(i) for i in rebuilt] or None

    @staticmethod
    def _existing_index_spec(i: Index) -> IndexSpec:
        byte_order = re.search(r'COLLATE (pg_catalog\.)?"(C|POSIX)"|_pattern_ops\b', i.definition or "") is not None
        return IndexSpec(i.method.lower(), tuple(i.columns), i.definition, (byte_order,) * len(i.columns),
                         i.n_key_columns)

    @staticmethod
    def _with_new_collations(changes: list[TypeChange | None], table: Table | None) -> Table | None:
        """The table with the collations ALTER COLUMN TYPE gives its columns: an index leaving "C" is sorted in
        the new, slower order."""
        new = {c.column.name: c.new_collation for c in changes if c is not None and c.collation_changes}
        if not new or table is None:
            return table
        return replace(table, columns=[replace(c, collation=new[c.name]) if c.name in new else c
                                       for c in table.columns])

    def _key_width(self, table: Table, column: str | None, definition: str | None) -> float:
        """Average stored width of one key column (pg_stats.avg_width). An expression counts the columns it
        reads: md5(body) is charged body's width, on the safe side."""
        stats = {s.attname: s.avg_width for s in table.stats if s.avg_width is not None and not s.inherited}
        for s in table.stats:   # a partitioned table has only the inherited statistics
            if s.avg_width is not None:
                stats.setdefault(s.attname, s.avg_width)
        names = [c.name for c in table.columns]
        if column in names:
            return float(stats.get(column, DEFAULT_KEY_WIDTH))
        text = column or definition or ""
        read = [n for n in names if re.search(rf'(?<![\w"]){re.escape(n)}(?![\w"])', text)]
        return float(sum(stats.get(n, DEFAULT_KEY_WIDTH) for n in read)) or float(DEFAULT_KEY_WIDTH)

    def _compare_extra(self, table: Table, spec: IndexSpec) -> float:
        """Extra key bytes for the columns that are slow to compare (NUMERIC_KEY_EXTRA, TEXT_KEY_EXTRA). An
        expression counts as the slowest type it reads: its own type is not known."""
        total = 0.0
        for n, column in enumerate(spec.columns):
            if spec.n_key_columns is not None and n >= spec.n_key_columns:
                break
            text = column or spec.definition or ""
            read = [c for c in table.columns if c.name == column] or [
                c for c in table.columns if re.search(rf'(?<![\w"]){re.escape(c.name)}(?![\w"])', text)]
            byte_order = n < len(spec.byte_order) and spec.byte_order[n]
            total += max((self._type_extra(c, byte_order) for c in read), default=0.0)
        return total

    def _type_extra(self, column: Column, byte_order: bool) -> float:
        if column.type.endswith("[]"):
            return 0.0
        if column.type.startswith("numeric"):
            return NUMERIC_KEY_EXTRA
        if re.match(r"(text|character|citext)\b", column.type):
            if column.collation:
                byte_order = byte_order or column.collation.rsplit(".", 1)[-1] in {'"C"', '"POSIX"'}
            else:       # the database's collation; not captured (older snapshot): the slow one, the safe side
                byte_order = byte_order or bool(self.resolver.snapshot.byte_order_collation)
            return 0.0 if byte_order else TEXT_KEY_EXTRA
        return 0.0

    @staticmethod
    def _hash_duplicate_seconds(table: Table, spec: IndexSpec) -> float:
        """The extra time of a hash index on one column whose values repeat: HASH_DUPLICATE_SECONDS per (rows
        of one value)^2, from pg_stats - the most common values' frequencies, the rest spread evenly over the
        remaining distinct values. NULLs are not indexed. 0 without statistics."""
        if len(spec.columns) != 1 or not table.reltuples or table.reltuples <= 0:
            return 0.0
        col = spec.columns[0]
        s = next((s for s in table.stats if s.attname == col and not s.inherited), None) \
            or next((s for s in table.stats if s.attname == col), None)
        if s is None or s.n_distinct is None:
            return 0.0
        rows = float(table.reltuples)
        distinct = s.n_distinct if s.n_distinct > 0 else -s.n_distinct * rows
        freqs = s.most_common_freqs or []
        squares = sum((f * rows) ** 2 for f in freqs)
        rest_rows = rows * max(0.0, 1.0 - sum(freqs) - (s.null_frac or 0.0))
        rest_distinct = distinct - len(freqs)
        if rest_rows > 0 and rest_distinct >= 1:
            squares += rest_rows ** 2 / rest_distinct
        return HASH_DUPLICATE_SECONDS * squares

    def _index_duration(self, specs: list[IndexSpec], table: Table) -> DurationEstimate | None:
        """Building an index scans the table, then turns each row's key into index entries.

        Measured on PostgreSQL 18 with StackSample (benchmarks/RESULTS.md, index builds): on one 1.2 GB table a
        B-tree on two integers took 0.44 s, one on the title 1.6 s, a GIN full-text index on the title 4.1 s and
        one on the body 72.6 s (47 s of it to_tsvector alone). The table's size alone, the earlier formula,
        gave all of them the same 25 s. So: B-tree = table MB / scan speed + entry MB / index_key_mb_per_s; GIN =
        table MB / scan speed + value MB / gin_mb_per_s. Other methods keep the table-size formula and say they
        are not modelled (a hash index on a column with few values took 69 s there)."""
        if not table.size_bytes or table.reltuples is None or table.reltuples < 0:
            return None
        t = self.throughput
        rows, table_mb = float(table.reltuples), table.size_bytes / 1024 / 1024
        seconds, expected, parts, work_mb, unmodelled = 0.0, 0.0, [], [], []
        default = False
        for spec in specs:
            widths = [self._key_width(table, c, spec.definition) for c in spec.columns] or [float(DEFAULT_KEY_WIDTH)]
            if spec.method == "brin":
                # a BRIN build reads the table once and writes one small summary per block range
                # (https://www.postgresql.org/docs/18/brin.html#BRIN-OPERATION): a table scan. On the flight delays
                # (benchmarks/RESULTS.md) 902 MB took 0.27 s; sharing a speed with hash, whose build took 9.3 s on
                # the same table, made the calibrated hash figure 9x too low.
                rate = t.scan_mb_per_s
                seconds += table_mb / rate
                typical_scan = t.usual_for("scan_mb_per_s")
                expected = expected + table_mb / typical_scan if expected is not None and typical_scan else None
                default = default or t.is_default("scan_mb_per_s")
                work_mb.append(("scan_mb_per_s", table_mb))
                parts.append(msg(f"brin: tarama {table_mb:,.1f} MB / {rate:,.0f} MB/sn ({t.label_for('scan_mb_per_s')})",
                                 f"brin: scan {table_mb:,.1f} MB / {rate:,.0f} MB/s ({t.label_for('scan_mb_per_s')})"))
            elif spec.method in ("btree", "gin"):
                if spec.method == "btree":
                    key = "index_key_mb_per_s"
                    mb = rows * (sum(widths) + INDEX_TUPLE_OVERHEAD + self._compare_extra(table, spec)) / 1024 / 1024
                    what = msg("girdiler", "entries")
                else:
                    key, mb = "gin_mb_per_s", rows * sum(widths) * GIN_VALUE_FACTOR / 1024 / 1024
                    what = msg("GIN değerleri", "GIN values")
                rate = getattr(t, key)
                seconds += table_mb / t.scan_mb_per_s + mb / rate
                typical_scan, typical = t.usual_for("scan_mb_per_s"), t.usual_for(key)
                expected = expected + table_mb / typical_scan + mb / typical \
                    if expected is not None and typical_scan and typical else None
                default = default or t.is_default(key) or t.is_default("scan_mb_per_s")
                work_mb.append((key, mb))
                parts.append(msg(f"{spec.method}: tarama {table_mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/sn + {what} "
                                 f"{mb:,.1f} MB / {rate:,.0f} MB/sn ({t.label_for(key)})",
                                 f"{spec.method}: scan {table_mb:,.1f} MB / {t.scan_mb_per_s:,.0f} MB/s + {what} "
                                 f"{mb:,.1f} MB / {rate:,.0f} MB/s ({t.label_for(key)})"))
            else:
                rate = t.index_build_mb_per_s
                if spec.method == "hash":
                    dup = self._hash_duplicate_seconds(table, spec)
                    if dup:
                        seconds += dup
                        expected = expected + dup if expected is not None else None
                        parts.append(msg(f"hash: eşit anahtarlar en az ~{dup:,.0f} sn (bir değerin satır sayısının "
                                         "karesiyle büyür, kova zinciri belleğe sığmazsa daha da yavaş; az farklı "
                                         "değerli kolonda B-tree ya da sık değeri dışlayan kısmi indeks kullanın)",
                                         f"hash: equal keys at least ~{dup:,.0f} s (grows with the square of one "
                                         "value's rows, slower still once a bucket's chain outgrows memory; on a "
                                         "column with few distinct values use a B-tree, or a partial index that "
                                         "leaves out the common value)"))
                seconds += table_mb / rate
                typical = t.usual_for("index_build_mb_per_s")
                expected = expected + table_mb / typical if expected is not None and typical else None
                default = default or t.is_default("index_build_mb_per_s")
                work_mb.append(("index_build_mb_per_s", table_mb))
                unmodelled.append(spec.method)
                parts.append(msg(f"{spec.method}: {table_mb:,.1f} MB / {rate:,.0f} MB/sn ({t.label_for('index_build_mb_per_s')})",
                                 f"{spec.method}: {table_mb:,.1f} MB / {rate:,.0f} MB/s ({t.label_for('index_build_mb_per_s')})"))
        basis = msg("indeks oluşturma: ", "index build: ") + "; ".join(parts)
        if any(k == "index_key_mb_per_s" for k, _ in work_mb) and t.is_default("index_key_mb_per_s") \
                and not t.is_default("index_build_mb_per_s"):
            # index_build_mb_per_s was table MB/s for every index before 0.4.36; it now applies to other methods
            basis += msg(". index_build_mb_per_s artık yalnızca B-tree ve GIN dışındaki indeksler için; B-tree hızı "
                         "index_key_mb_per_s ('preflight calibrate' yeniden çalıştırın)",
                         ". index_build_mb_per_s now applies only to indexes other than B-tree and GIN; the B-tree speed is "
                         "index_key_mb_per_s (run 'preflight calibrate' again)")
        if unmodelled:
            methods = ", ".join(sorted(set(unmodelled)))
            basis += msg(f". Süre modeli yalnızca B-tree, GIN ve BRIN için ölçüldü; {methods} için tablo boyutuyla kaba bir değer",
                         f". The duration model is measured for B-tree, GIN and BRIN only; for {methods} a rough figure from the "
                         "table size")
        return DurationEstimate(seconds, Work.INDEX_BUILD.value, basis, "low", default_speed=default,
                                expected_seconds=expected or None, work_mb=tuple(work_mb))

    def _cold(self, d: DurationEstimate, impact: ImpactReport) -> None:
        """Index searches read pages one at a time. With a warm cache they are in memory; with a cold one
        each is a random disk read. Sequential scans are not counted: read-ahead makes them nearly as fast
        cold (measured on PostgreSQL 18: a 196 MB sequential scan waited 4 ms for reads, 5,474 index
        searches 5,954 ms; benchmarks/RESULTS.md, cold cache).

        Pages per search: one index leaf page (the upper levels are few and soon cached), plus the heap
        pages of the rows it finds - one page for rows stored in index order (pg_stats.correlation of the
        index's first column near +-1), one page per row otherwise. Capped at the pages the table and the
        index have: a page read once stays cached.

        Read time: random_read_ms, or production's mean read time (CacheStats.read_ms) when that is slower
        and random_read_ms was not set. The mean is lower than a random disk read (0.14 ms against 0.53 ms
        on the benchmark machine), so, like the scan speed measured from pg_stat_io, it can only make the
        figures more cautious.

        Two figures. Up to: every page from disk. With the past cache hit ratios, when production's are
        known: only the share of each table's and index's pages that its history read rather than found in
        shared buffers (a relation without a ratio counts as all from disk)."""
        cache = self.throughput.cache
        reads = likely = 0.0
        ratios: list[str] = []
        for node_type, relation, index_name, searches, rows in impact.index_searches:
            schema, _, name = cut(relation)
            table = self.resolver.table(TableRef(name=name, schema=schema or None))
            if table is None or searches <= 0:
                continue
            index = next((i for i in table.indexes if i.name == index_name), None)
            first = index.columns[0] if index is not None and index.columns else None
            stats = next((s for s in table.stats if s.attname == first and not s.inherited), None) if first else None
            ordered = stats is not None and stats.correlation is not None and abs(stats.correlation) >= 0.9
            per_row = max(table.size_bytes or 0, 1) / max(table.reltuples, 1.0)
            # an Index Only Scan reads no heap pages (the visibility map permitting)
            heap = 0.0 if node_type == "Index Only Scan" else (
                max(1.0, rows * per_row / 8192) if ordered else max(rows, 1.0))
            index_pages, heap_pages = searches, searches * heap
            cap = (table.relpages or 0) + (index.relpages if index is not None else 0)
            if cap and index_pages + heap_pages > cap:
                scale = cap / (index_pages + heap_pages)
                index_pages, heap_pages = index_pages * scale, heap_pages * scale
            reads += index_pages + heap_pages
            if cache is not None:
                qualified = f"{table.schema}.{table.name}"
                idx_hit = cache.hit_for(f"{table.schema}.{index_name}")
                heap_hit = cache.hit_for(qualified) if heap_pages else None
                # an unknown ratio counts as all from disk
                likely += index_pages * (1 - (idx_hit or 0.0)) + heap_pages * (1 - (heap_hit or 0.0))
                ratios += [f"{label} {hit:.0%}" for label, hit in ((qualified, heap_hit), (index_name, idx_hit))
                           if hit is not None]
        if not reads:
            return
        ms = self.throughput.random_read_ms
        measured_ms = cache.read_ms if cache is not None else None
        slower = measured_ms is not None and measured_ms > ms and self.throughput.is_default("random_read_ms")
        if slower:
            ms = measured_ms
        extra = reads * ms / 1000
        if extra < COLD_MIN_SECONDS:
            return
        d.random_reads = reads
        d.cold_seconds = d.seconds + extra
        where = msg(" (canlıda ölçülen ortalama)", " (production's measured mean)") if slower else ""
        d.basis += msg(f"; soğuk önbellekte ~{reads:,.0f} rastgele okuma × {ms:.2g} ms{where}: ~{fmt_seconds(d.cold_seconds)}'ye kadar",
                       f"; with a cold cache ~{reads:,.0f} random reads × {ms:.2g} ms{where}: up to ~{fmt_seconds(d.cold_seconds)}")
        if ratios:
            likely_ms = ms
            d.likely_reads = likely
            d.likely_cold_seconds = d.seconds + likely * likely_ms / 1000
            hits = ", ".join(ratios)
            d.basis += msg(f"; geçmiş önbellek oranlarıyla ({hits} bellekten) ~{likely:,.0f} okuma × {likely_ms:.2g} ms: "
                           f"~{fmt_seconds(d.likely_cold_seconds)}",
                           f"; with the past cache hit ratios ({hits} from memory) ~{likely:,.0f} reads × "
                           f"{likely_ms:.2g} ms: ~{fmt_seconds(d.likely_cold_seconds)}")

    def _resources(self, stmt: ParsedStatement, work: Work, table: Table | None, impact: ImpactReport | None,
                   report: LockReport) -> ResourceEstimate | None:
        rows = operation = None
        if work is Work.ROWS and impact is not None:
            top = [m for m in impact.modifications if not m.nested]
            if len(top) != 1:
                return None
            rows, operation = top[0].estimate.rows, top[0].operation
            table = self.resolver.table(top[0].table)
        est = estimate_resources(self.resolver.snapshot, table, work, stmt.sql, rows, operation)
        if est is None or not (est.disk_bytes or est.wal_bytes):
            return est
        parts = []
        if est.disk_bytes:
            parts.append(msg(f"ek disk ~{fmt_bytes(est.disk_bytes)}", f"extra disk ~{fmt_bytes(est.disk_bytes)}"))
        if est.wal_bytes:
            parts.append(f"WAL ~{fmt_bytes(est.wal_bytes)}")
        report.info("RESOURCES", msg(f"{', '.join(parts)} ({est.basis}; kaba tahmin).", f"{', '.join(parts)} ({est.basis}; rough estimate)."))
        if est.wal_bytes and est.max_wal_size_bytes and est.wal_bytes > est.max_wal_size_bytes:
            report.warn("WAL_EXCEEDS_MAX_WAL_SIZE",
                        msg(f"Üretilecek WAL (~{fmt_bytes(est.wal_bytes)}) max_wal_size değerini "
                        f"({fmt_bytes(est.max_wal_size_bytes)}) aşıyor: ek checkpoint'ler G/Ç yükünü artırır, "
                        "replikalar bu WAL'ı yeniden oynatana kadar geride kalır.", f"The WAL to be generated (~{fmt_bytes(est.wal_bytes)}) exceeds max_wal_size "
f"({fmt_bytes(est.max_wal_size_bytes)}): extra checkpoints add I/O load, and replicas fall behind "
"until they have replayed this WAL."))
        return est

    def _blocked_workload(self, report: LockReport) -> list[BlockedWorkload]:
        """How many production queries wait while the lock is held.

        Rates are averages over pg_stat_statements' observation window; peaks are higher.
        Waiting *for* the lock (lock queue behind a long transaction) comes on top and
        cannot be predicted from statistics."""
        seconds = report.duration.seconds if report.duration else None
        out: list[BlockedWorkload] = []
        for lock in report.tables:
            mode = LockMode(lock.level)
            blocks_reads = conflicts(mode, LockMode.ACCESS_SHARE)
            blocks_writes = conflicts(mode, LockMode.ROW_EXCLUSIVE)
            if not blocks_writes:
                continue
            table = self.resolver.table(lock.table)
            w = table.workload if table is not None else None
            if w is None:
                continue
            qps = w.writes_per_s + (w.reads_per_s if blocks_reads else 0.0)
            what = msg("okuma ve yazma", "read and write") if blocks_reads else msg("yazma", "write")
            window = fmt_seconds(w.observed_seconds) if w.observed_seconds >= 1 else msg("kısa bir süre", "a short while")
            source = msg(f"pg_stat_statements ortalaması, son {window}; yoğun saatlerde daha fazla", f"pg_stat_statements average, last {window}; more at peak hours")
            if seconds is None:
                blocked = None
                message = (msg(f"{lock.table}: tabloya saniyede ortalama {qps:,.1f} {what} sorgusu geliyor; kilit süresi "
                           f"bilinmediği için kaç sorgunun bekleyeceği hesaplanamadı ({source}).", f"{lock.table}: the table receives {qps:,.1f} {what} queries per second on average; the lock "
f"duration is unknown, so how many queries would wait could not be computed ({source})."))
            else:
                blocked = qps * seconds
                message = (msg(f"{lock.table}: {lock.mode} kilidi ~{fmt_seconds(seconds)} boyunca saniyede ortalama "
                           f"{qps:,.1f} {what} sorgusunu bekletir: yaklaşık {blocked:,.0f} sorgu ({source}).", f"{lock.table}: the {lock.mode} lock holds up {qps:,.1f} {what} queries per second on average for "
f"~{fmt_seconds(seconds)}: about {blocked:,.0f} queries ({source})."))
            if qps <= 0:
                continue
            out.append(BlockedWorkload(lock.table, "all" if blocks_reads else "writes", qps, seconds, blocked,
                                       w.observed_seconds, lock.conditional, message))
            report.info("BLOCKED_QUERIES", message)
        return out

    def _advice(self, report: LockReport, ctx: ScriptContext) -> None:
        strong = [t for t in report.tables if t.level >= int(LockMode.SHARE)]
        seconds = report.duration.seconds if report.duration else None
        for t in strong:
            if t.level == int(LockMode.ACCESS_EXCLUSIVE):
                report.warn("BLOCKS_ALL", msg(f"{t.table}: kilit tutulduğu sürece SELECT dahil tüm sorgular bekler.", f"{t.table}: while the lock is held, every query waits, SELECT included."))
            else:
                report.warn("BLOCKS_WRITES",
                            msg(f"{t.table}: {t.mode} kilidi tutulduğu sürece INSERT/UPDATE/DELETE bekler (okumalar devam eder).", f"{t.table}: while the {t.mode} lock is held, INSERT/UPDATE/DELETE wait (reads continue)."))
        # The missing-lock_timeout / lock-queue risk is reported by the migration analyzer
        # (LOCK_TIMEOUT_MISSING), together with the safe alternative.
        if strong and seconds is not None and seconds >= LONG_LOCK_SECONDS:
            report.warn(
                "LONG_LOCK",
                msg(f"Güçlü kilit tahminen ~{fmt_seconds(seconds)} tutulacak ({report.duration.basis}).", f"The strong lock will be held for ~{fmt_seconds(seconds)} (estimated; {report.duration.basis})."),
            )
        if report.held_until == "transaction":
            report.info("HELD_UNTIL_COMMIT", msg("Kilitler transaction COMMIT/ROLLBACK edilene kadar tutulur.", "Locks are held until the transaction COMMITs/ROLLs BACK."))
        if any(t.conditional for t in report.tables):
            report.info("CONDITIONAL_LOCKS", msg("Koşullu kilitler (cascade, trigger, fonksiyon) yalnızca ilgili satırlar etkilenir ya da fonksiyon o tabloya ulaşırsa alınır.", "Conditional locks (cascade, trigger, function) are only taken if the related rows are affected or the function reaches that table."))

    @staticmethod
    def _not_in_tx(ctx: ScriptContext, report: LockReport, what: str) -> None:
        if ctx.in_transaction:
            report.error("NOT_ALLOWED_IN_TRANSACTION", msg(f"{what} bir transaction bloğu içinde çalıştırılamaz; hata verir.", f"{what} cannot run inside a transaction block; it fails."))


def fmt_upper_bound(seconds: float, fast: float | None) -> str:
    """A duration computed with built-in speeds; ``fast``: DurationEstimate.fast_seconds, left out when it reads the same."""
    most = msg(f"en çok ~{fmt_seconds(seconds)} (varsayılan hızlarla üst sınır)", f"at most ~{fmt_seconds(seconds)} (upper bound, default speeds)")
    if fast is None or fmt_seconds(fast) == fmt_seconds(seconds):
        return most
    return msg(f"hızlı bir sunucuda ~{fmt_seconds(fast)}, ", f"~{fmt_seconds(fast)} on a fast server, ") + most


def fmt_seconds(seconds: float) -> str:
    if seconds < 1:
        return msg("1 sn'den az", "under 1 s")
    if seconds < 120:
        return msg(f"{seconds:.0f} sn", f"{seconds:.0f} s")
    if seconds < 7200:
        return msg(f"{seconds / 60:.0f} dk", f"{seconds / 60:.0f} min")
    return msg(f"{seconds / 3600:.1f} saat", f"{seconds / 3600:.1f} h")
