"""Lock analysis: which table locks a statement takes, what they block, for how long.

Lock levels come from lock_catalog.py (each rule carries its provenance). Locks set
off indirectly - FK checks, FK cascades, trigger writes - are included and marked
``conditional`` when they only happen if rows are actually affected.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from preflight.analyzers.impact import CascadeNode, ImpactReport
from preflight.analyzers.lock_catalog import (
    DEFAULT_THROUGHPUT,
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
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.resources import ResourceEstimate, estimate_resources, fmt_bytes
from preflight.common import Note, Severity
from preflight.metadata.models import Table
from preflight.parser.models import ParsedStatement, StatementCategory, TableRef

LONG_LOCK_SECONDS = 1.0
_WORK_TR = {
    Work.NONE: "tabloda iş yok", Work.METADATA: "yalnızca katalog değişikliği", Work.ROWS: "satır işleme",
    Work.SCAN: "tam tablo taraması", Work.INDEX_BUILD: "indeks oluşturma", Work.REWRITE: "tablo yeniden yazımı",
    Work.UNKNOWN: "bilinmiyor",
}
_WORK_ORDER = [Work.NONE, Work.METADATA, Work.ROWS, Work.SCAN, Work.INDEX_BUILD, Work.REWRITE]


@dataclass
class TableLock:
    table: str
    mode: str
    level: int
    provenance: str
    reasons: list[str] = field(default_factory=list)
    conditional: bool = False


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

    def warn(self, code: str, message: str, *, incomplete: bool = False) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.WARNING))
        if incomplete:
            self.complete = False

    def error(self, code: str, message: str) -> None:
        self.notes.append(Note(code, message, Severity.ERROR))

    def info(self, code: str, message: str) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.INFO))


@dataclass
class ScriptContext:
    in_transaction: bool = False
    lock_timeout_set: bool = False


class _LockSet:
    def __init__(self) -> None:
        self.locks: dict[str, TableLock] = {}

    def add(self, table: str, rule: LockRule, reason: str, *, conditional: bool = False) -> None:
        current = self.locks.get(table)
        if current is None:
            self.locks[table] = TableLock(table, rule.mode.label, int(rule.mode), rule.provenance, [reason], conditional)
            return
        if reason not in current.reasons:
            current.reasons.append(reason)
        current.conditional = current.conditional and conditional
        if int(rule.mode) > current.level:
            current.mode, current.level, current.provenance = rule.mode.label, int(rule.mode), rule.provenance


def _rule(mode: LockMode, provenance: str) -> LockRule:
    return LockRule(mode, provenance)


class LockAnalyzer:
    def __init__(self, resolver: Resolver, throughput: Throughput | None = None) -> None:
        self.resolver = resolver
        self.throughput = throughput or DEFAULT_THROUGHPUT

    def analyze(
        self, stmt: ParsedStatement, impact: ImpactReport | None, ctx: ScriptContext,
        measured: Work | None = None,
    ) -> LockReport | None:
        """``measured``: the work the statement really did in the shadow database (if known);
        it replaces the rule-based estimate used for the lock duration."""
        if stmt.category is StatementCategory.TRANSACTION or stmt.statement_type in {"SET", "RESET", "SHOW"}:
            return None
        report = LockReport(held_until="transaction" if ctx.in_transaction else "statement")
        locks = _LockSet()
        work, work_table, work_notes = self._dispatch(stmt, impact, ctx, locks, report)

        report.tables = sorted(locks.locks.values(), key=lambda l: (-l.level, l.table))
        if report.tables:
            strongest = LockMode(report.tables[0].level)
            report.strongest = strongest.label
            report.blocked_operations = blocked_operations(strongest)
        if measured is not None and work not in (Work.ROWS, Work.NONE):
            if work_table is None and stmt.ddl is not None and stmt.ddl.target_table is not None:
                work_table = self.resolver.table(stmt.ddl.target_table)
            work, work_notes = measured, []
            report.info("WORK_MEASURED", f"Yapılacak iş gölge veritabanında ölçüldü: {_WORK_TR[measured]}.")
        for note in work_notes:
            report.info("WORK_CAVEAT", note)
        report.duration = self._duration(work, work_table, impact)
        report.workload = self._blocked_workload(report)
        report.resources = self._resources(stmt, work, work_table, impact, report)
        self._advice(report, ctx)
        return report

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
            if impact:
                self._cascade_locks(impact.cascade, locks)
            report.info("TRUNCATE_FAST", "TRUNCATE dosyaları değiştirir; süre tablo boyutundan bağımsızdır ama kilit ACCESS EXCLUSIVE'dir.")
            return Work.METADATA, None, []

        if op == "CREATE INDEX":
            key = "CREATE INDEX CONCURRENTLY" if ddl.options.get("concurrent") else "CREATE INDEX"
            locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], key)
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "CREATE INDEX CONCURRENTLY")
                report.info(
                    "CONCURRENT_WAITS",
                    "CONCURRENTLY: yazmaları bloklamaz ama tabloyu iki kez tarar ve başlamadan önce "
                    "o an açık olan tüm transaction'ların bitmesini bekler. Başarısız olursa geride "
                    "INVALID bir indeks kalır.",
                )
            return Work.INDEX_BUILD, self.resolver.table(ddl.target_table), []

        if op == "DROP INDEX":
            key = "DROP INDEX CONCURRENTLY" if ddl.options.get("concurrent") else "DROP INDEX"
            for name in ddl.options.get("objects", []):
                found = self.resolver.index(name)
                if found is None:
                    report.warn("INDEX_NOT_IN_SNAPSHOT", f"{name} indeksi snapshot'ta yok; kilitlenecek tablo bilinmiyor.",
                                incomplete=True)
                    continue
                locks.add(found[0].qualified, STATEMENT_LOCKS[key], f"{key} {name}")
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "DROP INDEX CONCURRENTLY")
            return Work.METADATA, None, []

        if stmt.statement_type == "REINDEX":
            key = "REINDEX CONCURRENTLY" if ddl.options.get("concurrent") else "REINDEX"
            table = None
            if ddl.object_type == "TABLE" and ddl.target_table is not None:
                table = self.resolver.table(ddl.target_table)
                locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], key)
            elif ddl.object_type == "INDEX" and ddl.object_name:
                found = self.resolver.index(ddl.object_name)
                if found:
                    table = found[0]
                    locks.add(table.qualified, STATEMENT_LOCKS[key], f"{key} INDEX")
            if table is None:
                report.warn("LOCKS_UNKNOWN", f"REINDEX {ddl.object_type}: etkilenen tablolar belirlenemedi.", incomplete=True)
            if ddl.options.get("concurrent"):
                self._not_in_tx(ctx, report, "REINDEX CONCURRENTLY")
            return Work.INDEX_BUILD, table, []

        if op in {"VACUUM", "ANALYZE"}:
            full = op == "VACUUM" and ddl.options.get("full")
            key = "VACUUM FULL" if full else op
            refs = stmt.tables_written or stmt.tables_read
            for ref in refs:
                locks.add(q(ref), STATEMENT_LOCKS[key], key)
            if not refs:
                report.warn("ALL_TABLES", f"{key} tablo belirtilmeden tüm tablolara uygulanır.", incomplete=True)
            if op == "VACUUM":
                self._not_in_tx(ctx, report, "VACUUM")
            table = self.resolver.table(refs[0]) if len(refs) == 1 else None
            if full:
                return Work.REWRITE, table, []
            return (Work.SCAN if op == "VACUUM" else Work.NONE), table, (
                [] if op == "VACUUM" else ["ANALYZE tablonun yalnızca bir örneğini okur; genellikle kısa sürer."]
            )

        if op == "CLUSTER":
            if ddl.target_table is None:
                report.warn("ALL_TABLES", "Tablo belirtilmeyen CLUSTER, daha önce kümelenmiş tüm tablolara uygulanır.", incomplete=True)
                return Work.REWRITE, None, []
            locks.add(q(ddl.target_table), STATEMENT_LOCKS["CLUSTER"], "CLUSTER")
            return Work.REWRITE, self.resolver.table(ddl.target_table), []

        if op == "REFRESH MATERIALIZED VIEW":
            key = op + (" CONCURRENTLY" if ddl.options.get("concurrent") else "")
            locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], key)
            return Work.REWRITE, self.resolver.table(ddl.target_table), [
                "Materialized view sorgusu baştan çalıştırılır; süre sorgunun maliyetine bağlıdır."
            ]

        if op == "CREATE TRIGGER":
            locks.add(q(ddl.target_table), STATEMENT_LOCKS["CREATE TRIGGER"], "CREATE TRIGGER")
            return Work.METADATA, None, []

        if op == "COMMENT":
            if ddl.target_table is not None:
                locks.add(q(ddl.target_table), STATEMENT_LOCKS["COMMENT"], f"COMMENT ON {ddl.object_type}")
            return Work.METADATA, None, []

        if stmt.statement_type in {"GRANT", "REVOKE"}:
            for ref in stmt.tables_read:
                locks.add(q(ref), STATEMENT_LOCKS["GRANT"], stmt.statement_type)
            return Work.METADATA, None, []

        if op == "LOCK TABLE":
            mode = LockMode[ddl.options["mode"].replace(" ", "_")]
            for ref in stmt.tables_read:
                locks.add(q(ref), _rule(mode, "pg_locks"), "LOCK TABLE")
            if not ctx.in_transaction:
                report.error("LOCK_OUTSIDE_TRANSACTION", "LOCK TABLE yalnızca bir transaction bloğu içinde kullanılabilir; aksi halde hata verir.")
            return Work.NONE, None, []

        if op == "DROP TABLE":
            return self._drop_table(stmt, locks, report)

        if op == "CREATE TABLE":
            partition_parents = set(ddl.options.get("partition_of") or [])
            for ref in stmt.tables_read + [r for r in stmt.tables_written if r.qualified in partition_parents]:
                if ref.qualified in partition_parents:
                    locks.add(q(ref), STATEMENT_LOCKS["CREATE TABLE PARTITION OF"], "CREATE TABLE ... PARTITION OF")
                else:
                    locks.add(q(ref), STATEMENT_LOCKS["CREATE TABLE REFERENCES"], "REFERENCES (FK)")
            self.resolver.created_in_script.add(q(ddl.target_table))
            return Work.METADATA, None, []

        if op in {"CREATE TABLE AS", "CREATE MATERIALIZED VIEW", "CREATE VIEW", "CREATE OR REPLACE VIEW"} or \
                stmt.statement_type == "SELECT INTO":
            for ref in stmt.tables_read:
                locks.add(q(ref), STATEMENT_LOCKS["SELECT"], op)
            for ref in stmt.tables_written:
                self.resolver.created_in_script.add(q(ref))
            return (Work.NONE if "VIEW" in op and "MATERIALIZED" not in op else Work.SCAN), None, []

        if ddl is not None and ddl.operation.startswith("ALTER") and ddl.subcommands and ddl.target_table:
            return self._alter_table(stmt, locks, report)

        if ddl is not None and (ddl.operation.endswith(" RENAME") or ddl.operation.endswith(" SET SCHEMA")):
            key = "RENAME" if ddl.operation.endswith("RENAME") else "SET SCHEMA"
            if ddl.target_table is not None:
                locks.add(q(ddl.target_table), STATEMENT_LOCKS[key], ddl.operation)
            else:
                report.warn("LOCKS_APPROXIMATE", f"{ddl.operation}: kilitlenecek tablo belirlenemedi.", incomplete=True)
            return Work.METADATA, None, []

        if stmt.statement_type.startswith("COPY"):
            rule = STATEMENT_LOCKS["DML_TARGET"] if stmt.statement_type == "COPY FROM" else STATEMENT_LOCKS["SELECT"]
            for ref in stmt.tables_written + stmt.tables_read:
                locks.add(q(ref), rule, stmt.statement_type)
            return Work.ROWS, None, []

        report.warn(
            "LOCKS_UNKNOWN",
            f"{stmt.statement_type} ifadesinin alacağı kilitler bu sürümde analiz edilmiyor.",
            incomplete=True,
        )
        return Work.UNKNOWN, None, []

    # ----------------------------------------------------------------- DML

    def _dml(self, stmt: ParsedStatement, impact: ImpactReport | None, locks: _LockSet, report: LockReport):
        q = self.resolver.qualified
        targets = {q(m.table) for m in stmt.modifications}
        read_rule = STATEMENT_LOCKS["SELECT FOR"] if stmt.row_locking else STATEMENT_LOCKS["SELECT"]
        for ref in stmt.tables_read:
            name = q(ref)
            if name not in targets:
                locks.add(name, read_rule, ", ".join(stmt.row_locking) if stmt.row_locking else "okuma")
        for m in stmt.modifications:
            locks.add(q(m.table), STATEMENT_LOCKS["DML_TARGET"], m.operation)
            table = self.resolver.table(m.table)
            if table is None:
                continue
            if "INSERT" in m.events or "UPDATE" in m.events:
                for fk in self.resolver.foreign_keys_from(table):
                    if not fk.enforced:
                        continue
                    touched = "INSERT" in m.events or m.columns is None or set(fk.columns) & set(m.columns)
                    if touched:
                        locks.add(f"{fk.ref_schema}.{fk.ref_table}", STATEMENT_LOCKS["FK_PARENT_CHECK"],
                                  f"FK kontrolü ({fk.name})", conditional=True)

        if impact is not None:
            self._cascade_locks(impact.cascade, locks)
            for trig in impact.triggers:
                for w in trig.body.writes:
                    locks.add(self.resolver.qualified(TableRef.parse(w.table)),
                              STATEMENT_LOCKS["DML_TARGET"], f"trigger {trig.trigger}", conditional=True)
                for r in trig.body.reads:
                    locks.add(self.resolver.qualified(TableRef.parse(r)),
                              STATEMENT_LOCKS["SELECT"], f"trigger {trig.trigger}", conditional=True)
            report.row_locks = self._row_locks(stmt, impact)
            if any(not t.body.analyzable for t in impact.triggers):
                report.warn("TRIGGER_LOCKS_UNKNOWN",
                            "Statik analiz edilemeyen trigger'ların alacağı ek kilitler bilinmiyor.",
                            incomplete=True)
        work = Work.ROWS if stmt.modifications else Work.NONE
        return work, None, []

    def _cascade_locks(self, nodes: list[CascadeNode], locks: _LockSet) -> None:
        for n in nodes:
            if n.action in {"DELETE", "UPDATE"}:
                locks.add(n.table, STATEMENT_LOCKS["FK_CHILD_ACTION"], f"FK {n.rule} ({n.fk})", conditional=True)
            elif n.action == "CHECK" and n.rule.startswith("ON "):
                locks.add(n.table, STATEMENT_LOCKS["FK_CHILD_CHECK"], f"FK {n.rule} ({n.fk})", conditional=True)
            elif n.action == "TRUNCATE":
                locks.add(n.table, STATEMENT_LOCKS["TRUNCATE"], "TRUNCATE CASCADE")
            self._cascade_locks(n.children, locks)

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
                key_cols = {c for i in (table.indexes if table else []) if i.is_unique for c in i.columns if c}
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
        dropped = {self.resolver.qualified(r) for r in stmt.tables_written}
        for ref in stmt.tables_written:
            locks.add(self.resolver.qualified(ref), STATEMENT_LOCKS["DROP TABLE"], "DROP TABLE")
            table = self.resolver.table(ref)
            if table is None:
                continue
            for fk in self.resolver.foreign_keys_from(table):
                parent = f"{fk.ref_schema}.{fk.ref_table}"
                if parent not in dropped:
                    locks.add(parent, STATEMENT_LOCKS["FK_DROP_REFERENCED"],
                              f"{fk.name} FK'si kaldırılırken referans verilen tablo")
            if cascade:
                for fk in self.resolver.foreign_keys_referencing(table):
                    child = f"{fk.schema}.{fk.table}"
                    if child not in dropped:
                        locks.add(child, STATEMENT_LOCKS["DROP TABLE"], f"CASCADE: {fk.name} düşürülür")
        return Work.METADATA, None, []

    def _alter_table(self, stmt: ParsedStatement, locks: _LockSet, report: LockReport):
        ddl = stmt.ddl
        target = self.resolver.qualified(ddl.target_table)
        table = self.resolver.table(ddl.target_table)
        if table is None and not self.resolver.is_created_in_script(ddl.target_table):
            report.warn("TABLE_NOT_IN_SNAPSHOT", f"{target} snapshot'ta yok; süre tahmini yapılamaz.", incomplete=True)
        work = Work.NONE
        notes: list[str] = []
        for sub in ddl.subcommands:
            rule = alter_subcommand_lock(sub.raw_type, sub.details)
            locks.add(target, rule, sub.action + (f" {sub.target}" if sub.target else ""))
            if rule.provenance == "default":
                report.info("LOCK_FROM_DEFAULT",
                            f"{sub.action}: kilit seviyesi ölçülmedi; ALTER TABLE'ın belgelenmiş varsayılanı "
                            "(ACCESS EXCLUSIVE) kabul edildi.")
            references = sub.details.get("references")
            if references:
                locks.add(self.resolver.qualified(TableRef.parse(references)),
                          STATEMENT_LOCKS["ADD FOREIGN KEY"], f"{sub.action}: referans verilen tablo")
            if sub.raw_type == "AT_DropConstraint" and table is not None:
                for fk in self.resolver.foreign_keys_from(table):
                    if fk.name == sub.target:
                        locks.add(f"{fk.ref_schema}.{fk.ref_table}", STATEMENT_LOCKS["FK_DROP_REFERENCED"],
                                  f"{fk.name} FK'si kaldırılırken referans verilen tablo")
            if sub.raw_type == "AT_AttachPartition" and sub.target:
                locks.add(sub.target, STATEMENT_LOCKS["ATTACH PARTITION (partition)"], "ATTACH PARTITION (eklenen bölüm)")
            if sub.raw_type == "AT_DetachPartition" and sub.target:
                if sub.details.get("concurrent"):
                    locks.add(sub.target, STATEMENT_LOCKS["DETACH PARTITION CONCURRENTLY"], "DETACH PARTITION CONCURRENTLY")
                else:
                    locks.add(sub.target, STATEMENT_LOCKS["DETACH PARTITION"], "DETACH PARTITION (ayrılan bölüm)")
            w, caveat = alter_subcommand_work(sub.raw_type, sub.details)
            if caveat:
                notes.append(f"{sub.action}" + (f" {sub.target}" if sub.target else "") + f": {caveat}")
            if w is Work.UNKNOWN:
                report.warn("WORK_UNKNOWN", f"{sub.action}: tabloyu yeniden yazıp yazmayacağı belirlenemedi.", incomplete=True)
            elif _WORK_ORDER.index(w) > _WORK_ORDER.index(work):
                work = w
        return work, table, notes

    # ----------------------------------------------------------------- duration & advice

    def _duration(self, work: Work, table: Table | None, impact: ImpactReport | None) -> DurationEstimate:
        if work in (Work.NONE, Work.METADATA):
            return DurationEstimate(0.0, work.value, "Yalnızca katalog değişikliği: kilit alındıktan sonra anlık.", "medium")
        if work is Work.ROWS:
            if impact is None:
                return DurationEstimate(None, work.value, "Etkilenen satır sayısı bilinmiyor.", "unknown")
            rows = [m.estimate.rows for m in impact.modifications if m.operation != "TRUNCATE"]
            cascade = impact.total_cascade_rows()
            if any(r is None for r in rows) or cascade is None:
                return DurationEstimate(None, work.value, "Etkilenen satır sayısı bilinmiyor.", "unknown")
            total = sum(rows) + cascade
            row_triggers = sum(1 for t in impact.triggers if t.level == "ROW")
            rate = self.throughput.dml_rows_per_s
            seconds = total / rate * (1 + 0.5 * row_triggers)
            basis = (f"~{total:,.0f} satır / {rate:,.0f} satır/sn ({self.throughput.source})"
                     + (f", {row_triggers} satır seviyesi trigger" if row_triggers else ""))
            return DurationEstimate(seconds, work.value, basis, "low")
        if work is Work.UNKNOWN or table is None:
            return DurationEstimate(None, work.value, "Tablo boyutu veya yapılacak iş bilinmiyor.", "unknown")
        size = table.total_size_bytes if work is Work.REWRITE and table.total_size_bytes else table.size_bytes
        if size is None:
            return DurationEstimate(None, work.value, "Tablo boyutu bilinmiyor.", "unknown")
        mbps = self.throughput.mb_per_s(work)
        seconds = size / 1024 / 1024 / mbps
        label = {Work.SCAN: "tam tarama", Work.INDEX_BUILD: "indeks oluşturma", Work.REWRITE: "tablo yeniden yazımı"}[work]
        return DurationEstimate(
            seconds, work.value,
            f"{label}: {size / 1024 / 1024:,.1f} MB / {mbps:,.0f} MB/sn ({self.throughput.source})",
            "low",
        )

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
            parts.append(f"ek disk ~{fmt_bytes(est.disk_bytes)}")
        if est.wal_bytes:
            parts.append(f"WAL ~{fmt_bytes(est.wal_bytes)}")
        report.info("RESOURCES", f"{', '.join(parts)} ({est.basis}; kaba tahmin).")
        if est.wal_bytes and est.max_wal_size_bytes and est.wal_bytes > est.max_wal_size_bytes:
            report.warn("WAL_EXCEEDS_MAX_WAL_SIZE",
                        f"Üretilecek WAL (~{fmt_bytes(est.wal_bytes)}) max_wal_size değerini "
                        f"({fmt_bytes(est.max_wal_size_bytes)}) aşıyor: ek checkpoint'ler G/Ç yükünü artırır, "
                        "replikalar bu WAL'ı yeniden oynatana kadar geride kalır.")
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
            what = "okuma ve yazma" if blocks_reads else "yazma"
            window = fmt_seconds(w.observed_seconds) if w.observed_seconds >= 1 else "kısa bir süre"
            source = f"pg_stat_statements ortalaması, son {window}; yoğun saatlerde daha fazla"
            if seconds is None:
                blocked = None
                message = (f"{lock.table}: tabloya saniyede ortalama {qps:,.1f} {what} sorgusu geliyor; kilit süresi "
                           f"bilinmediği için kaç sorgunun bekleyeceği hesaplanamadı ({source}).")
            else:
                blocked = qps * seconds
                message = (f"{lock.table}: {lock.mode} kilidi ~{fmt_seconds(seconds)} boyunca saniyede ortalama "
                           f"{qps:,.1f} {what} sorgusunu bekletir: yaklaşık {blocked:,.0f} sorgu ({source}).")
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
                report.warn("BLOCKS_ALL", f"{t.table}: kilit tutulduğu sürece SELECT dahil tüm sorgular bekler.")
            else:
                report.warn("BLOCKS_WRITES",
                            f"{t.table}: {t.mode} kilidi tutulduğu sürece INSERT/UPDATE/DELETE bekler (okumalar devam eder).")
        # The missing-lock_timeout / lock-queue risk is reported by the migration analyzer
        # (LOCK_TIMEOUT_MISSING), together with the safe alternative.
        if strong and seconds is not None and seconds >= LONG_LOCK_SECONDS:
            report.warn(
                "LONG_LOCK",
                f"Güçlü kilit tahminen ~{fmt_seconds(seconds)} tutulacak ({report.duration.basis}).",
            )
        if report.held_until == "transaction":
            report.info("HELD_UNTIL_COMMIT", "Kilitler transaction COMMIT/ROLLBACK edilene kadar tutulur.")
        if any(t.conditional for t in report.tables):
            report.info("CONDITIONAL_LOCKS", "Koşullu kilitler (cascade/trigger) yalnızca ilgili satırlar etkilenirse alınır.")

    @staticmethod
    def _not_in_tx(ctx: ScriptContext, report: LockReport, what: str) -> None:
        if ctx.in_transaction:
            report.error("NOT_ALLOWED_IN_TRANSACTION", f"{what} bir transaction bloğu içinde çalıştırılamaz; hata verir.")


def fmt_seconds(seconds: float) -> str:
    if seconds < 1:
        return "1 sn'den az"
    if seconds < 120:
        return f"{seconds:.0f} sn"
    if seconds < 7200:
        return f"{seconds / 60:.0f} dk"
    return f"{seconds / 3600:.1f} saat"
