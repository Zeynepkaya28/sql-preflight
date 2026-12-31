"""Migration analysis: table rewrites, long locks, data-dependent failures, safe alternatives.

How much work a DDL statement does (metadata change / full scan / index build / table
rewrite) is *measured* when a shadow database is available: the statement runs there
inside a transaction and we look at new relfilenodes and scan counters
(shadow/database.py, DdlEffects). That is PostgreSQL's real behaviour for this exact
schema - binary-coercible type changes, inlined SQL defaults, CHECK constraints that let
SET NOT NULL skip its scan, etc. Without a shadow, lock_catalog.alter_subcommand_work()
rules are used and the report says so.

Shadow tables are empty, so failures that depend on the data (NULLs, duplicates) are
predicted from pg_stats instead (null_frac, n_distinct).

Safe alternatives are produced by transforming the statement's parse tree and deparsing
it, so the suggested SQL is syntactically valid PostgreSQL.
"""

from __future__ import annotations

from preflight.i18n import msg

import copy
import re
from dataclasses import dataclass, field
from typing import Any

from pglast import ast, parse_sql
from pglast.stream import RawStream

from preflight.analyzers.lock_catalog import LockMode, Work
from preflight.analyzers.locks import LockReport
from preflight.analyzers import partitions, rows_now
from preflight.analyzers.dependents import serial
from preflight.analyzers.resolver import Resolver, TypeChange
from preflight.common import Severity
from preflight.metadata.models import Index, Table
from preflight.parser.models import DdlSubcommand, ParsedStatement, StatementCategory, TableRef, cut

_SIMPLE_IDENT = re.compile(r"^[a-z_][a-z0-9_$]*$")


def ident(name: str) -> str:
    return name if _SIMPLE_IDENT.match(name) else '"' + name.replace('"', '""') + '"'


@dataclass
class SafeAlternative:
    title: str
    steps: list[str]
    explanation: str


@dataclass
class MigrationFinding:
    code: str
    severity: Severity
    message: str
    alternative: SafeAlternative | None = None


@dataclass
class MigrationReport:
    work: str                    # metadata | scan | index_build | rewrite | rows | none | unknown
    work_source: str             # shadow | rules
    rewritten: list[str] = field(default_factory=list)
    scanned: list[str] = field(default_factory=list)
    new_indexes: list[str] = field(default_factory=list)
    findings: list[MigrationFinding] = field(default_factory=list)

    def add(self, code: str, severity: Severity, message: str, alternative: SafeAlternative | None = None) -> None:
        self.findings.append(MigrationFinding(code, severity, message, alternative))


def measured_work(stmt: ParsedStatement, effects: Any) -> Work | None:
    """Translate shadow DdlEffects into a Work class (None when nothing was measured)."""
    if effects is None or not effects.measured or effects.error:
        return None
    if stmt.ddl is not None and stmt.ddl.operation == "TRUNCATE":
        return Work.METADATA  # new empty files, no copy
    # any table: ALTER TABLE on a partitioned table rewrites its partitions, not the (empty) parent
    if set(effects.rewritten) - set(effects.rebuilt_indexes):
        return Work.REWRITE
    if effects.new_indexes or effects.rebuilt_indexes:
        return Work.INDEX_BUILD
    if effects.scanned:
        return Work.SCAN
    return Work.METADATA


def _deparse(node: Any) -> str:
    return RawStream()(node) + ";"


def _reparse(sql: str) -> Any | None:
    try:
        return parse_sql(sql)[0].stmt
    except Exception:  # noqa: BLE001
        return None


class MigrationAnalyzer:
    def __init__(self, resolver: Resolver) -> None:
        self.resolver = resolver
        self._shadow_error = False
        self._rebuilt: set[str] = set()   # existing indexes the statement rebuilt in the shadow

    def analyze(
        self,
        stmt: ParsedStatement,
        locks: LockReport | None,
        effects: Any,
        *,
        lock_timeout_set: bool,
    ) -> MigrationReport | None:
        if stmt.category is not StatementCategory.DDL and stmt.statement_type not in {"VACUUM"}:
            return None
        self._shadow_error = effects is not None and bool(effects.error)
        self._rebuilt = set(effects.rebuilt_indexes) if effects is not None else set()
        work = measured_work(stmt, effects)
        report = MigrationReport(
            work=(work.value if work else (locks.duration.work if locks and locks.duration else "unknown")),
            work_source="shadow" if work else "rules",
        )
        if effects is not None and effects.measured:
            report.rewritten, report.scanned, report.new_indexes = effects.rewritten, effects.scanned, effects.new_indexes
        ddl = stmt.ddl
        if ddl is None:
            return report
        target = ddl.target_table
        table = self.resolver.table(target) if target is not None else None
        new_table = target is not None and self.resolver.is_created_in_script(target)
        node = _reparse(stmt.sql)

        if ddl.operation == "CREATE INDEX" and not ddl.options.get("concurrent") and not new_table:
            if not (target is not None and target.only and table is not None and table.kind == "p"):
                self._create_index(report, node, table)   # ON ONLY a partitioned table: catalog-only, instant
        elif ddl.operation in {"CREATE TABLE", "CREATE FOREIGN TABLE"} and ddl.options.get("partition_of"):
            for parent in ddl.options["partition_of"]:
                self._default_partition_scan(report, self.resolver.table(parent), f"CREATE TABLE ... PARTITION OF {parent}")
        elif ddl.operation == "DROP INDEX" and not ddl.options.get("concurrent"):
            self._drop_index(report, node, ddl.options)
        elif ddl.operation == "REFRESH MATERIALIZED VIEW" and not ddl.options.get("concurrent"):
            self._refresh(report, node, table)
        elif ddl.operation.startswith("ALTER TABLE") and ddl.subcommands and not new_table:
            self._alter_table(report, stmt, node, table)
        elif ddl.operation in {"VACUUM", "CLUSTER"} and (ddl.operation == "CLUSTER" or ddl.options.get("full")):
            report.add("TABLE_REWRITE", Severity.WARNING,
                       msg(f"{ddl.operation}{' FULL' if ddl.operation == 'VACUUM' else ''} tabloyu ACCESS EXCLUSIVE "
                       "kilit altında baştan yazar.", f"{ddl.operation}{' FULL' if ddl.operation == 'VACUUM' else ''} rewrites the table under an ACCESS EXCLUSIVE "
"lock."), _online_rewrite_alternative())
        # queries never name an index, trigger, rule or policy
        if ddl.operation.endswith("RENAME") and ddl.object_type not in {"INDEX", "TRIGGER", "RULE", "POLICY"}:
            report.add("BREAKING_CHANGE", Severity.WARNING,
                       msg("Yeniden adlandırma, eski adı kullanan uygulama kodunu ve sorguları anında bozar.", "Renaming breaks application code and queries that use the old name immediately."),
                       SafeAlternative(
                           "Expand / contract",
                           [],
                           msg("Önce uygulamayı iki adı da destekleyecek şekilde yayınlayın (ör. geçici bir view veya "
                           "yeni kolon + çift yazma), sonra yeniden adlandırın, en son eski adı kaldırın.", "First deploy the application so it supports both names (e.g. a temporary view, or a "
"new column + dual writes), then rename, and remove the old name last.")))
        if ddl.operation == "DROP SCHEMA" and ddl.options["cascade"]:
            tables = [t.qualified for t in self.resolver.snapshot.tables if t.schema in ddl.options["objects"]]
            if tables:
                names = ", ".join(tables[:5]) + (" ..." if len(tables) > 5 else "")
                report.add("DATA_LOSS", Severity.WARNING,
                           msg(f"Şemadaki {len(tables)} tablo ve içlerindeki veri kalıcı olarak silinir ({names}); geri almak için "
                               "yedekten dönmek gerekir.",
                               f"The {len(tables)} tables in the schema and their data are deleted permanently ({names}); undoing it "
                               "means restoring from a backup."))
        if ddl.operation in {"DROP TYPE", "DROP DOMAIN"} and ddl.options["cascade"]:
            report.add("DATA_LOSS", Severity.WARNING,
                       msg("CASCADE, bu tipteki kolonları da içlerindeki veriyle birlikte kalıcı olarak siler.",
                           "CASCADE also deletes the columns of this type permanently, with their data."))
        if ddl.operation == "DROP TABLE" or any(s.raw_type == "AT_DropColumn" for s in ddl.subcommands):
            what = msg("Tablo", "Table") if ddl.operation == "DROP TABLE" else msg("Kolon", "Column")
            report.add("DATA_LOSS", Severity.WARNING,
                       msg(f"{what} ve içindeki veri kalıcı olarak silinir; geri almak için yedekten dönmek gerekir. "
                       "Uygulama kodu hâlâ kullanıyorsa deploy sırasında hata alır.", f"{what} and its data are deleted permanently; undoing it means restoring from a backup. "
"If application code still uses it, it fails during the deploy."))

        strongest = locks.tables[0] if locks and locks.tables else None
        if (strongest is not None and strongest.level == int(LockMode.ACCESS_EXCLUSIVE)
                and not lock_timeout_set and not new_table):
            report.add("LOCK_TIMEOUT_MISSING", Severity.WARNING,
                       msg("ACCESS EXCLUSIVE kilit öncesinde lock_timeout ayarlanmamış: kilit beklenirken tablodaki "
                           "tüm sorgular kuyrukta bekler. Deploy'dan hemen önce `preflight gate` çakışan kilit tutan "
                           "açık işlem olup olmadığına bakar.",
                           "No lock_timeout before an ACCESS EXCLUSIVE lock: while the lock is awaited, every query on "
                           "the table queues up behind it. Right before the deploy, `preflight gate` checks for open "
                           "transactions holding a conflicting lock."),
                       SafeAlternative(
                           msg("Kısa lock_timeout ile dene, başarısız olursa tekrar dene", "Try with a short lock_timeout, retry on failure"),
                           ["SET lock_timeout = '5s';", stmt.sql.rstrip(";") + ";"],
                           msg("Kilit 5 sn içinde alınamazsa ifade iptal olur ve diğer sorgular etkilenmez; "
                           "migration aracınızda yeniden deneme (retry) kullanın.", "If the lock cannot be taken within 5 s the statement is cancelled and other queries are unaffected; "
"use retries in your migration tool.")))
        return report

    # ----------------------------------------------------------------- statement kinds

    def _create_index(self, report: MigrationReport, node: Any, table: Table | None) -> None:
        if table is not None and table.kind == "p":
            self._create_partitioned_index(report, node, table)
            return
        steps = []
        if isinstance(node, ast.IndexStmt):
            node.concurrent = True
            steps = [_deparse(node)]
        size = f" (~{table.size_bytes / 1024 / 1024:,.0f} MB)" if table and table.size_bytes else ""
        report.add("INDEX_NOT_CONCURRENT", Severity.WARNING,
                   msg(f"CREATE INDEX, tablo{size} indekslenirken SHARE kilidiyle tüm INSERT/UPDATE/DELETE'leri bloklar.", f"CREATE INDEX blocks every INSERT/UPDATE/DELETE with a SHARE lock while the table{size} is indexed."),
                   SafeAlternative(
                       "CREATE INDEX CONCURRENTLY", steps,
                       msg("Yazmaları bloklamaz (SHARE UPDATE EXCLUSIVE). Transaction dışında çalıştırılmalıdır; "
                       "başarısız olursa geride INVALID bir indeks kalır ve DROP INDEX CONCURRENTLY ile silinmelidir.", "Does not block writes (SHARE UPDATE EXCLUSIVE). Must run outside a transaction; "
"if it fails, an INVALID index is left behind and must be removed with DROP INDEX CONCURRENTLY.")))

    def _create_partitioned_index(self, report: MigrationReport, node: Any, table: Table) -> None:
        """ "Concurrent builds for indexes on partitioned tables are currently not supported"; build it
        ON ONLY the parent, CONCURRENTLY on each partition, then ATTACH each
        (https://www.postgresql.org/docs/18/sql-createindex.html, ddl-partitioning.html 5.12.2.2)."""
        partitions = self.resolver.partitions(table)
        steps: list[str] = []
        nested = [p.qualified for p in partitions if p.kind == "p"]
        if isinstance(node, ast.IndexStmt) and node.idxname and partitions and not nested:
            parent = copy.deepcopy(node)
            parent.concurrent, parent.relation.inh = False, False
            steps.append(_deparse(parent))
            for p in partitions:
                child = copy.deepcopy(node)
                child.concurrent = True
                child.relation = ast.RangeVar(schemaname=p.schema, relname=p.name, inh=True, relpersistence="p")
                child.idxname = f"{node.idxname}_{p.name}"[:63]
                steps.append(_deparse(child))
                steps.append(f"ALTER INDEX {ident(table.schema)}.{ident(node.idxname)} "
                             f"ATTACH PARTITION {ident(p.schema)}.{ident(child.idxname)};")
        why = ""
        if nested:
            why = msg(f" Alt bölümlenmiş bölümler ({', '.join(nested)}) için aynı adımları onların bölümlerinde de uygulayın.",
                      f" For sub-partitioned partitions ({', '.join(nested)}) repeat the steps on their partitions.")
        elif not (isinstance(node, ast.IndexStmt) and node.idxname):
            why = msg(" Adımları üretmek için indekse bir ad verin.", " Give the index a name to get the steps.")
        report.add("INDEX_NOT_CONCURRENT", Severity.WARNING,
                   msg(f"CREATE INDEX bölümlenmiş {table.qualified} tablosunun {len(partitions)} bölümünü indekslerken "
                       "hepsinde SHARE kilidiyle INSERT/UPDATE/DELETE'leri bloklar.",
                       f"CREATE INDEX blocks INSERT/UPDATE/DELETE with a SHARE lock on all {len(partitions)} partitions "
                       f"of the partitioned table {table.qualified} while it indexes them."),
                   SafeAlternative(
                       "ON ONLY + CONCURRENTLY + ATTACH PARTITION", steps,
                       msg("Bölümlenmiş tablolarda CREATE INDEX CONCURRENTLY desteklenmez. İndeksi ON ONLY ile üst tabloda "
                           "oluşturun (geçersiz, anında), her bölümde CONCURRENTLY ile oluşturun ve bağlayın; tüm bölümler "
                           "bağlanınca üst indeks geçerli olur. CONCURRENTLY adımları transaction dışında çalışır.",
                           "CREATE INDEX CONCURRENTLY is not supported on partitioned tables. Create the index ON ONLY "
                           "the parent (invalid, instant), build it CONCURRENTLY on each partition and attach it; the "
                           "parent index becomes valid once every partition is attached. The CONCURRENTLY steps run "
                           "outside a transaction.") + why))

    def _default_partition_scan(self, report: MigrationReport, parent: Table | None, what: str) -> None:
        default = self.resolver.default_partition(parent)
        if default is None or (report.work_source == "shadow" and not any(
                t.qualified in report.scanned for t in partitions.leaves(self.resolver, default))):
            return      # no DEFAULT partition, or a CHECK constraint saved the scan in the shadow
        size = f" (~{default.size_bytes / 1024 / 1024:,.0f} MB)" if default.size_bytes else ""
        report.add("DEFAULT_PARTITION_SCAN", Severity.WARNING,
                   msg(f"{what}: DEFAULT bölüm {default.qualified}{size}, yeni bölüme ait satır içermediğini doğrulamak "
                       "için ACCESS EXCLUSIVE kilit altında taranır.",
                       f"{what}: the DEFAULT partition {default.qualified}{size} is scanned under an ACCESS EXCLUSIVE lock "
                       "to verify it holds no rows that belong in the new partition."),
                   SafeAlternative(
                       msg("DEFAULT bölümde dışlayan CHECK kısıtı", "An excluding CHECK constraint on the DEFAULT partition"), [],
                       msg("DEFAULT bölüme, yeni bölümün aralığını dışlayan bir CHECK kısıtını NOT VALID ekleyip VALIDATE "
                           "edin; PostgreSQL kısıtı görünce taramayı atlar.",
                           "Add a CHECK constraint that excludes the new partition's range to the DEFAULT partition as "
                           "NOT VALID and VALIDATE it; PostgreSQL skips the scan when it sees the constraint.")))

    def _attach(self, report: MigrationReport, sub: Any, parent: Table | None) -> None:
        """What ATTACH PARTITION does to the partition, all of it under ACCESS EXCLUSIVE, and how to do it before."""
        ref = TableRef.parse(sub.target)
        name, partition = self.resolver.qualified(ref), self.resolver.table(ref)
        measured = report.work_source == "shadow"
        read = {t.qualified for t in partitions.leaves(self.resolver, partition)} if partition is not None else {name}
        if measured and not read & set(report.scanned):
            return
        report.add("ATTACH_SCAN", Severity.WARNING,
                   msg(f"ATTACH PARTITION {sub.target}: eklenen bölüm, bölüm sınırını sağlıyor mu diye taranır "
                       "(bölümde ACCESS EXCLUSIVE).", f"ATTACH PARTITION {sub.target}: the attached partition is scanned to check that it satisfies the "
                       "partition bound (ACCESS EXCLUSIVE on the partition)."),
                   SafeAlternative(msg("Önce eşleşen CHECK kısıtı", "A matching CHECK constraint first"), [],
                                   msg("Bölüme, bölüm sınırıyla aynı koşulda bir CHECK kısıtını NOT VALID ekleyip "
                                       "VALIDATE edin; ATTACH bu kısıtı görünce taramayı atlar, sonra kısıt silinebilir.", "Add a CHECK constraint with the same condition as the partition bound to the partition as NOT VALID "
                                       "and VALIDATE it; ATTACH skips the scan when it sees this constraint, which can be dropped afterwards.")))
        if partition is None or parent is None:
            return
        missing = partitions.missing_indexes(self.resolver, parent, partition) if not measured or report.new_indexes else []
        indexes = list({i.name: i for _, i in missing}.values())
        if indexes:
            names = ", ".join(i.name for i in indexes)
            steps = [] if partition.kind == "p" else [
                f"CREATE {'UNIQUE ' if i.is_unique else ''}INDEX CONCURRENTLY ON {ident(partition.schema)}.{ident(partition.name)} USING {body};"
                for i in indexes if (body := (i.definition or "").partition(" USING ")[2])]
            report.add("ATTACH_BUILDS_INDEX", Severity.WARNING,
                       msg(f"ATTACH PARTITION {sub.target}: üst tablonun şu indekslerinin bölümde geçerli bir dengi yok, "
                           f"ACCESS EXCLUSIVE kilit altında kurulur: {names}.",
                           f"ATTACH PARTITION {sub.target}: the partition has no valid equivalent of these indexes of the parent, so "
                           f"they are built under the ACCESS EXCLUSIVE lock: {names}."),
                       SafeAlternative(msg("Önce indeksleri bölümde kurun", "Build the indexes on the partition first"), steps,
                                       msg("ATTACH, bölümdeki eşdeğer indeksleri kullanır ve yenisini kurmaz. PRIMARY KEY ya da UNIQUE "
                                           "kısıtının indeksi için kurduktan sonra ALTER TABLE ... ADD PRIMARY KEY / UNIQUE USING INDEX de gerekir.",
                                           "ATTACH uses equivalent indexes the partition already has and builds none. For the index of a "
                                           "PRIMARY KEY or UNIQUE constraint, ALTER TABLE ... ADD PRIMARY KEY / UNIQUE USING INDEX is needed after that.")))
        verified = []
        for fk in partitions.own_foreign_keys(self.resolver, parent):
            own = partitions.equivalent_foreign_key(self.resolver, fk, partition)
            if fk.enforced and (own is None or not own.validated):
                verified.append(fk.name)
        if verified:
            names = ", ".join(verified)
            report.add("ATTACH_VERIFIES_FK", Severity.WARNING,
                       msg(f"ATTACH PARTITION {sub.target}: üst tablonun FK'leri bölümün satırlarında doğrulanır ({names}); bölüm ACCESS "
                           "EXCLUSIVE, başvurulan tablo SHARE ROW EXCLUSIVE kilitliyken.",
                           f"ATTACH PARTITION {sub.target}: the parent's foreign keys are verified for the partition's rows ({names}), with "
                           "ACCESS EXCLUSIVE on the partition and SHARE ROW EXCLUSIVE on the referenced table."),
                       SafeAlternative(msg("Önce aynı FK'yi bölümde doğrulayın", "Verify the same foreign key on the partition first"), [],
                                       msg("Aynı FK'yi (aynı kolonlar ve ON DELETE / ON UPDATE) bölüme NOT VALID ekleyip VALIDATE edin; ATTACH onu "
                                           "yeniden doğrulamaz. Bu durumda ATTACH, başvurulan tabloda kısa süre ACCESS EXCLUSIVE alır.",
                                           "Add the same foreign key (same columns and ON DELETE / ON UPDATE) to the partition as NOT VALID and VALIDATE "
                                           "it; ATTACH does not verify it again. ATTACH then takes ACCESS EXCLUSIVE on the referenced table, briefly.")))

    def _drop_index(self, report: MigrationReport, node: Any, options: dict[str, Any]) -> None:
        steps = []
        if isinstance(node, ast.DropStmt) and len(options.get("objects", [])) == 1 and not options.get("cascade"):
            node.concurrent = True
            steps = [_deparse(node)]
        report.add("DROP_INDEX_NOT_CONCURRENT", Severity.WARNING,
                   msg("DROP INDEX, indeksin tablosunda ACCESS EXCLUSIVE alır; kısa sürer ama kilit kuyruğu oluşturabilir.", "DROP INDEX takes ACCESS EXCLUSIVE on the index's table; it is short but can build a lock queue."),
                   SafeAlternative("DROP INDEX CONCURRENTLY", steps,
                                   msg("Yalnızca SHARE UPDATE EXCLUSIVE alır. Transaction dışında, tek indeks için ve "
                                   "CASCADE olmadan kullanılabilir.", "Takes only SHARE UPDATE EXCLUSIVE. Usable outside a transaction, for a single index and "
"without CASCADE.")))

    def _refresh(self, report: MigrationReport, node: Any, table: Table | None) -> None:
        has_unique = bool(table and any(i.is_unique and not i.is_partial for i in table.indexes))
        steps = []
        if has_unique and isinstance(node, ast.RefreshMatViewStmt):
            node.concurrent = True
            steps = [_deparse(node)]
        report.add("REFRESH_BLOCKS_READS", Severity.WARNING,
                   msg("REFRESH MATERIALIZED VIEW, yenileme bitene kadar view'dan okumayı da bloklar (ACCESS EXCLUSIVE).", "REFRESH MATERIALIZED VIEW also blocks reads of the view until the refresh ends (ACCESS EXCLUSIVE)."),
                   SafeAlternative("REFRESH ... CONCURRENTLY", steps,
                                   msg("Okumaları bloklamaz (EXCLUSIVE).", "Does not block reads (EXCLUSIVE).") + ("" if has_unique else
                                   msg(" Bunun için materialized view üzerinde koşulsuz bir UNIQUE indeks gerekir.", " It needs an unconditional UNIQUE index on the materialized view."))))

    def _alter_table(self, report: MigrationReport, stmt: ParsedStatement, node: Any, table: Table | None) -> None:
        ddl = stmt.ddl
        tname = self.resolver.qualified(ddl.target_table)
        cmds = list(node.cmds) if isinstance(node, ast.AlterTableStmt) else []
        measured = report.work_source == "shadow"
        rewrite = report.work == Work.REWRITE.value
        changes = self.resolver.type_changes(ddl, self._rebuilt if measured else None)
        for i, sub in enumerate(ddl.subcommands):
            cmd = cmds[i] if i < len(cmds) else None
            self._data_checks(report, sub, table, tname, {s.target for s in ddl.subcommands if s.raw_type == "AT_AlterColumnType"})
            raw = sub.raw_type
            if raw == "AT_AttachPartition" and ddl.operation == "ALTER TABLE":
                self._default_partition_scan(report, table, f"ATTACH PARTITION {sub.target}")
            if raw == "AT_AddConstraint" and sub.details.get("constraint_type") in {"FOREIGN", "CHECK"} \
                    and not sub.details.get("not_valid"):
                self._not_valid(report, node, cmd, sub, tname)
            elif raw == "AT_AddConstraint" and sub.details.get("constraint_type") in {"PRIMARY", "UNIQUE"} \
                    and not sub.details.get("using_index"):
                self._unique_using_index(report, sub, tname)
            elif raw == "AT_SetNotNull" and (not measured or tname in report.scanned):
                self._set_not_null(report, sub, tname)
            elif raw == "AT_AlterColumnType" and (rewrite if measured else self._static_type_rewrite(sub, ddl)):
                self._type_change(report, sub, table, tname, measured)
            elif raw == "AT_AlterColumnType":
                self._kept_type_change(report, sub, changes[i], table, tname, measured)
            elif raw == "AT_AddColumn" and (rewrite or (not measured and self._static_rewrite(sub, ddl))):
                self._add_column_rewrite(report, sub, table, tname)
            elif raw in {"AT_SetLogged", "AT_SetUnLogged", "AT_SetTableSpace", "AT_SetAccessMethod"} or (
                    raw == "AT_SetExpression" and (rewrite if measured else self._static_rewrite(sub, ddl))):
                report.add("TABLE_REWRITE", Severity.WARNING,
                           msg(f"{sub.action} tabloyu ACCESS EXCLUSIVE kilit altında baştan yazar.", f"{sub.action} rewrites the table under an ACCESS EXCLUSIVE lock."),
                           _online_rewrite_alternative())
            elif raw == "AT_AttachPartition" and ddl.operation == "ALTER TABLE":
                self._attach(report, sub, table)
            elif raw == "AT_DetachPartition" and not sub.details.get("concurrent") \
                    and self.resolver.default_partition(table) is not None:
                report.add("DETACH_BLOCKS", Severity.WARNING,
                           msg("DETACH PARTITION üst tabloda ACCESS EXCLUSIVE alır. Tablonun DEFAULT bölümü olduğu için "
                               "CONCURRENTLY kullanılamaz; kısa lock_timeout ile, yoğun olmayan bir saatte çalıştırın.",
                               "DETACH PARTITION takes ACCESS EXCLUSIVE on the parent table. The table has a DEFAULT "
                               "partition, so CONCURRENTLY cannot be used; run it with a short lock_timeout at a quiet time."))
            elif raw == "AT_DetachPartition" and not sub.details.get("concurrent"):
                steps = []
                if cmd is not None and isinstance(cmd.def_, ast.PartitionCmd):
                    cmd.def_.concurrent = True
                    steps = [_deparse(ast.AlterTableStmt(relation=node.relation, cmds=(cmd,), objtype=node.objtype))]
                report.add("DETACH_BLOCKS", Severity.WARNING,
                           msg("DETACH PARTITION üst tabloda ACCESS EXCLUSIVE alır.", "DETACH PARTITION takes ACCESS EXCLUSIVE on the parent table."),
                           SafeAlternative("DETACH PARTITION ... CONCURRENTLY", steps,
                                           msg("Üst tabloda SHARE UPDATE EXCLUSIVE alır; transaction dışında çalışır ve "
                                           "varsayılan (DEFAULT) bölüm varsa kullanılamaz.", "Takes SHARE UPDATE EXCLUSIVE on the parent table; runs outside a transaction and "
"cannot be used when a DEFAULT partition exists.")))
        if measured and rewrite and not any(f.code in {"TABLE_REWRITE"} for f in report.findings):
            report.add("TABLE_REWRITE", Severity.WARNING,
                       msg(f"{tname} tablosu ve tüm indeksleri ACCESS EXCLUSIVE kilit altında yeniden yazılıyor "
                       "(gölge veritabanında ölçüldü).", f"Table {tname} and all its indexes are being rewritten under an ACCESS EXCLUSIVE lock "
"(measured in the shadow database)."))
        if len(ddl.subcommands) > 1 and any(f.alternative and f.alternative.steps for f in report.findings):
            report.add("SPLIT_STATEMENT", Severity.INFO,
                       msg("Bu ALTER TABLE birden fazla alt komut içeriyor; önerilen alternatifler yalnızca ilgili alt "
                       "komutu kapsar, diğerlerini ayrı ifadeler olarak çalıştırın.", "This ALTER TABLE has several subcommands; the suggested alternatives cover only the relevant "
"subcommand, run the others as separate statements."))

    # ----------------------------------------------------------------- ALTER TABLE parts

    def _not_valid(self, report: MigrationReport, node: Any, cmd: Any, sub: DdlSubcommand, tname: str) -> None:
        kind = "FOREIGN KEY" if sub.details["constraint_type"] == "FOREIGN" else "CHECK"
        steps = []
        if cmd is not None and isinstance(cmd.def_, ast.Constraint):
            con = cmd.def_
            if not con.conname:
                cols = "_".join(sub.details.get("columns") or ["col"])
                con.conname = f"{tname.rsplit('.', 1)[-1]}_{cols}_{'fkey' if kind == 'FOREIGN KEY' else 'check'}"
            con.skip_validation = True
            con.initially_valid = False
            steps = [
                _deparse(ast.AlterTableStmt(relation=node.relation, cmds=(cmd,), objtype=node.objtype)),
                f"ALTER TABLE {RawStream()(node.relation)} VALIDATE CONSTRAINT {ident(con.conname)};",
            ]
        scope = msg("her iki tabloda SHARE ROW EXCLUSIVE", "SHARE ROW EXCLUSIVE on both tables") if kind == "FOREIGN KEY" else "ACCESS EXCLUSIVE"
        report.add(f"{'FK' if kind == 'FOREIGN KEY' else 'CHECK'}_VALIDATION_SCAN", Severity.WARNING,
                   msg(f"{kind} eklenirken tüm satırlar doğrulanır; tarama boyunca {scope} kilidi tutulur.", f"Adding a {kind} validates every row; the {scope} lock is held during the scan."),
                   SafeAlternative("NOT VALID + VALIDATE CONSTRAINT", steps,
                                   msg("İlk adım taramasızdır ve yeni satırlar için kuralı hemen uygular; VALIDATE ise "
                                   "mevcut satırları SHARE UPDATE EXCLUSIVE ile doğrular (yazmalar devam eder).", "The first step needs no scan and enforces the rule for new rows at once; VALIDATE then checks "
"the existing rows with SHARE UPDATE EXCLUSIVE (writes continue).")))

    def _unique_using_index(self, report: MigrationReport, sub: DdlSubcommand, tname: str) -> None:
        kind = "PRIMARY KEY" if sub.details["constraint_type"] == "PRIMARY" else "UNIQUE"
        cols = sub.details.get("columns") or []
        name = sub.target or f"{tname.rsplit('.', 1)[-1]}_{'_'.join(cols)}_{'pkey' if kind == 'PRIMARY KEY' else 'key'}"
        schema, _, table = cut(tname)
        steps = []
        if cols:
            steps = [
                f"CREATE UNIQUE INDEX CONCURRENTLY {ident(name)} ON {ident(schema)}.{ident(table)} "
                f"({', '.join(ident(c) for c in cols)});",
                f"ALTER TABLE {ident(schema)}.{ident(table)} ADD CONSTRAINT {ident(name)} {kind} USING INDEX {ident(name)};",
            ]
        extra = (msg(" PRIMARY KEY için kolonlar önceden NOT NULL olmalıdır; değilse ikinci adım tarama yapar.", " For a PRIMARY KEY the columns must already be NOT NULL; otherwise the second step scans.")
                 if kind == "PRIMARY KEY" else "")
        report.add("UNIQUE_INDEX_BUILD", Severity.WARNING,
                   msg(f"{kind} eklemek indeksi ACCESS EXCLUSIVE kilit altında oluşturur.", f"Adding a {kind} builds the index under an ACCESS EXCLUSIVE lock."),
                   SafeAlternative(f"CREATE UNIQUE INDEX CONCURRENTLY + {kind} USING INDEX", steps,
                                   msg("İndeks yazmaları bloklamadan oluşturulur; kısıt ekleme anlık bir katalog işlemidir.", "The index is built without blocking writes; adding the constraint is an instant catalog operation.") + extra))

    def _set_not_null(self, report: MigrationReport, sub: DdlSubcommand, tname: str) -> None:
        col = sub.target or "col"
        schema, _, table = cut(tname)
        name = f"{table}_{col}_not_null"
        qt = f"{ident(schema)}.{ident(table)}"
        report.add("NOT_NULL_SCAN", Severity.WARNING,
                   msg(f"SET NOT NULL ({col}) tüm tabloyu ACCESS EXCLUSIVE kilit altında tarar.", f"SET NOT NULL ({col}) scans the whole table under an ACCESS EXCLUSIVE lock."),
                   SafeAlternative(
                       "PostgreSQL 18: NOT NULL ... NOT VALID + VALIDATE CONSTRAINT",
                       [f"ALTER TABLE {qt} ADD CONSTRAINT {ident(name)} NOT NULL {ident(col)} NOT VALID;",
                        f"ALTER TABLE {qt} VALIDATE CONSTRAINT {ident(name)};"],
                       msg("İlk adım taramasızdır ve yeni satırlarda NULL'ı hemen engeller; VALIDATE mevcut satırları "
                       "SHARE UPDATE EXCLUSIVE ile doğrular. (PostgreSQL 18'de ölçüldü: VALIDATE sonrası kolon NOT NULL olur.)", "The first step needs no scan and blocks NULLs in new rows at once; VALIDATE checks the existing rows "
"with SHARE UPDATE EXCLUSIVE. (Measured on PostgreSQL 18: after VALIDATE the column is NOT NULL.)")))

    @staticmethod
    def _expand_contract(sub: DdlSubcommand, table: Table | None, tname: str) -> SafeAlternative:
        """A new column of the new type, filled in batches, then swapped in by renaming."""
        col = sub.target or "col"
        new_type = sub.details.get("type") or "yeni_tip"
        if sub.details.get("collate"):
            new_type += f" COLLATE {sub.details['collate']}"
        schema, _, tbl = cut(tname)
        qt = f"{ident(schema)}.{ident(tbl)}"
        pk = _primary_key(table) or "id"
        using = sub.details.get("using") or f"{ident(col)}::{new_type}"
        tmp = f"{col}_new"
        steps = [
            f"ALTER TABLE {qt} ADD COLUMN {ident(tmp)} {new_type};",
            msg(f"-- uygulama (veya bir trigger) {ident(col)} yazarken {ident(tmp)} kolonuna da yazmalı", f"-- the application (or a trigger) must also write {ident(tmp)} whenever it writes {ident(col)}"),
            msg(f"UPDATE {qt} SET {ident(tmp)} = {using} WHERE {ident(pk)} BETWEEN :baslangic AND :bitis;  -- küçük partiler halinde", f"UPDATE {qt} SET {ident(tmp)} = {using} WHERE {ident(pk)} BETWEEN :start AND :end;  -- in small batches"),
            f"BEGIN; ALTER TABLE {qt} RENAME COLUMN {ident(col)} TO {ident(col + '_old')}; "
            f"ALTER TABLE {qt} RENAME COLUMN {ident(tmp)} TO {ident(col)}; COMMIT;",
            msg(f"ALTER TABLE {qt} DROP COLUMN {ident(col + '_old')};  -- uygulama eski kolonu kullanmayı bıraktıktan sonra", f"ALTER TABLE {qt} DROP COLUMN {ident(col + '_old')};  -- once the application no longer uses the old column"),
        ]
        return SafeAlternative(msg("Expand / contract (yeni kolon + parça parça doldurma)", "Expand / contract (new column + backfill in batches)"), steps,
                               msg("Uzun ACCESS EXCLUSIVE kilit yerine yalnızca kısa yeniden adlandırma kilitleri alınır. "
                               "Kolonu kullanan indeks, kısıt ve view'ları yeni kolon için yeniden oluşturmayı unutmayın.", "Only short rename locks are taken instead of a long ACCESS EXCLUSIVE lock. "
"Remember to recreate indexes, constraints and views that use the column for the new column."))

    def _type_change(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str,
                     measured: bool) -> None:
        col = sub.target or "col"
        new_type = sub.details.get("type") or "yeni_tip"
        if sub.details.get("collate"):
            new_type += f" COLLATE {sub.details['collate']}"
        if measured:
            note_text = msg(f"{col} kolonunun tipini {new_type} yapmak tabloyu ve indekslerini yeniden yazıyor (gölgede ölçüldü).", f"Changing the type of column {col} to {new_type} rewrites the table and its indexes (measured in the shadow).")
        else:
            why = (msg("ifade gölgede hata verdiği için ölçülemedi", "could not be measured because the statement failed in the shadow") if self._shadow_error
                   else msg("kesin sonuç için --shadow kullanın", "use --shadow for a definite answer"))
            note_text = (msg(f"{col} kolonunun tipini {new_type} yapmak büyük olasılıkla tabloyu ve indekslerini yeniden yazar "
                   f"(bazı genişletmeler, ör. varchar(n) büyütme, yazmaz; {why}).", f"Changing the type of column {col} to {new_type} very likely rewrites the table and its indexes "
f"(some widenings, e.g. growing varchar(n), do not; {why})."))
        report.add("TYPE_CHANGE_REWRITE", Severity.WARNING, note_text, self._expand_contract(sub, table, tname))

    def _not_droppable(self, table: Table, indexes: list[Index]) -> list[str]:
        """The indexes that DROP / CREATE INDEX CONCURRENTLY cannot replace: DROP INDEX refuses the index of a
        constraint ("cannot drop index ... because constraint ... requires it") and a unique index a foreign key
        points at, and without the replica identity a published table refuses UPDATE and DELETE."""
        fk_targets = [set(fk.ref_columns) for fk in self.resolver.foreign_keys_referencing(table)]
        return [ix.name for ix in indexes if ix.constraint or ix.is_primary or ix.is_replica_identity
                or (ix.is_unique and not ix.is_partial and set(ix.key_columns or ix.columns) in fk_targets)]

    def _kept_type_change(self, report: MigrationReport, sub: DdlSubcommand, change: TypeChange | None, table: Table | None,
                          tname: str, measured: bool) -> None:
        """The table is not rewritten, but indexes may be rebuilt and CHECK constraints verified again."""
        if change is None or table is None:
            return
        schema, _, tbl = cut(tname)
        qt, col, new_type = f"{ident(schema)}.{ident(tbl)}", ident(sub.target or ""), sub.details.get("type")
        source = msg("gölgede ölçüldü", "measured in the shadow") if measured else msg("kurallarla tahmin", "estimated by rules")
        if change.rebuilt:
            names = ", ".join(i.name for i in change.rebuilt)
            old = change.column.collation
            partitioned = table.kind == "p"
            fixed = self._not_droppable(table, change.rebuilt)
            if change.collation_changes and old and not sub.details.get("collate") and not partitioned:
                why = msg(f"COLLATE yazılmadığı için kolonun collation'ı {old} yerine varsayılana dönüyor ve indekslerin "
                          "sıralaması değişiyor", f"without COLLATE the column's collation goes from {old} back to the "
                          "default, which changes the order of its indexes")
                alternative = SafeAlternative(
                    msg("Kolonun collation'ını koru", "Keep the column's collation"),
                    [f"ALTER TABLE {qt} ALTER COLUMN {col} TYPE {new_type} COLLATE {old};"],
                    msg("Collation değişmezse kolonun düz indeksleri yeniden kurulmaz. Kolonu kullanan ifade indeksleri ve "
                        "kısmi indeksler yine kurulur.", "If the collation does not change, plain indexes on the column are "
                        "not rebuilt. Expression and partial indexes that use the column still are."))
            else:
                why = msg("bölümlenmiş bir tablonun indeksleri tip değişikliğinde her zaman yeniden kurulur",
                          "the indexes of a partitioned table are always rebuilt when a column's type changes") if partitioned else \
                    msg("collation değişince indekslerin sıralaması değişir", "a new collation changes the order of the indexes") \
                    if change.collation_changes else \
                    msg("PostgreSQL, kolonu kullanan ifade indekslerini ve kısmi indeksleri tip değişince yeniden kurar",
                        "PostgreSQL rebuilds expression and partial indexes that use a column whose type changes")
                alternative = self._expand_contract(sub, table, tname) if partitioned or fixed else SafeAlternative(
                    msg("İndeksleri kilit dışında kur", "Build the indexes outside the lock"), [],
                    msg("İndeks o sırada gerekli değilse: DROP INDEX CONCURRENTLY, tip değişikliği, ardından CREATE INDEX "
                        "CONCURRENTLY. Gerekliyse yeni kolon ekleyip parça parça doldurun (expand / contract).",
                        "If the index can be missing for a while: DROP INDEX CONCURRENTLY, the type change, then CREATE INDEX "
                        "CONCURRENTLY. If not, add a new column and backfill it in batches (expand / contract)."))
                if partitioned:
                    alternative.explanation += msg(" Bölümlenmiş tablonun indeksleri CONCURRENTLY ile silinip kurulamaz.",
                                                   " The indexes of a partitioned table cannot be dropped and built CONCURRENTLY.")
                elif fixed:
                    alternative.explanation += msg(
                        f" Şu indeksler tip değişikliğinden önce silinemez; bir kısıt, FK ya da replica identity onları kullanıyor: {', '.join(fixed)}.",
                        f" These indexes cannot be dropped before the type change; a constraint, foreign key or the replica identity uses them: {', '.join(fixed)}.")
            report.add("TYPE_CHANGE_INDEX_REBUILD", Severity.WARNING,
                       msg(f"{sub.target} kolonunun tipini {new_type} yapmak tabloyu yeniden yazmaz, ama şu indeksleri ACCESS "
                           f"EXCLUSIVE kilit altında yeniden kurar: {names} ({why}; {source}).",
                           f"Changing the type of column {sub.target} to {new_type} does not rewrite the table but rebuilds "
                           f"these indexes under an ACCESS EXCLUSIVE lock: {names} ({why}; {source})."), alternative)
        if change.rechecked and (not measured or report.scanned):
            if change.rebuilt:      # the index builds scan the table too: the shadow does not tell the scans apart
                source = msg("kurallarla tahmin", "estimated by rules")
            names = ", ".join(c.name for c in change.rechecked)
            steps = []
            if all(c.definition for c in change.rechecked):
                drop = ", ".join(f"DROP CONSTRAINT {ident(c.name)}" for c in change.rechecked)
                add = ", ".join(f"ADD CONSTRAINT {ident(c.name)} {c.definition} NOT VALID" for c in change.rechecked)
                collate = f" COLLATE {sub.details['collate']}" if sub.details.get("collate") else ""
                steps = [f"ALTER TABLE {qt} {drop}, ALTER COLUMN {col} TYPE {new_type}{collate}, {add};",
                         *(f"ALTER TABLE {qt} VALIDATE CONSTRAINT {ident(c.name)};" for c in change.rechecked)]
            report.add("TYPE_CHANGE_CHECK_SCAN", Severity.WARNING,
                       msg(f"{sub.target} kolonunun tipini {new_type} yapmak CHECK kısıtını yeniden doğrular: {names}. Tablo "
                           f"ACCESS EXCLUSIVE kilit altında taranır ({source}).",
                           f"Changing the type of column {sub.target} to {new_type} verifies its CHECK constraints again: "
                           f"{names}. The table is scanned under an ACCESS EXCLUSIVE lock ({source})."),
                       SafeAlternative(
                           msg("Kısıtı NOT VALID olarak yeniden ekle + VALIDATE", "Add the constraint again as NOT VALID + VALIDATE"), steps,
                           msg("Kısıt yeni satırlarda hep geçerli kalır; mevcut satırları VALIDATE, yazmaları bloklamadan doğrular "
                               "(SHARE UPDATE EXCLUSIVE).", "The constraint holds for new rows throughout; VALIDATE checks the "
                               "existing rows without blocking writes (SHARE UPDATE EXCLUSIVE).")))

    def _static_type_rewrite(self, sub: DdlSubcommand, ddl: Any) -> bool:
        from preflight.analyzers.lock_catalog import alter_subcommand_work

        old_type = self.resolver.column_type(ddl.target_table, sub.target)
        change = self.resolver.type_change(ddl.target_table, sub)
        return alter_subcommand_work(sub.raw_type, sub.details, old_type, change.work if change else None)[0] is Work.REWRITE

    def _static_rewrite(self, sub: DdlSubcommand, ddl: Any) -> bool:
        from preflight.analyzers.lock_catalog import alter_subcommand_work

        return alter_subcommand_work(sub.raw_type, self.resolver.work_details(ddl.target_table, sub))[0] is Work.REWRITE

    def _add_column_rewrite(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str) -> None:
        col = sub.target or "col"
        schema, _, tbl = cut(tname)
        qt = f"{ident(schema)}.{ident(tbl)}"
        pk = _primary_key(table) or "id"
        default = sub.details.get("default")
        ctype = sub.details.get("type") or "tip"
        domain = self.resolver.domain(sub.details.get("type") or "") \
            if self.resolver.domain_rewrites(sub.details.get("type"), bool(default)) else None
        if domain is not None:
            report.add("ADD_COLUMN_REWRITE", Severity.WARNING,
                       msg(f"{ctype}, kısıtı ya da volatile DEFAULT'u olan bir domain; {col} kolonu eklenirken tablo ve indeksleri "
                           "yeniden yazılıyor.", f"{ctype} is a domain with a constraint or a volatile DEFAULT; adding column {col} "
                           "rewrites the table and its indexes."),
                       SafeAlternative(
                           msg("Kolonu domain'in temel tipiyle ekle, kuralı tabloda CHECK olarak tut",
                               "Add the column with the domain's base type and keep the rule as a CHECK on the table"),
                           [f"ALTER TABLE {qt} ADD COLUMN {ident(col)} {domain.base_type};"],
                           msg("Kolon ekleme anlık bir katalog işlemidir. Domain'in kuralını ADD CONSTRAINT ... CHECK (...) NOT VALID, "
                               "sonra VALIDATE CONSTRAINT ile ekleyin; VALIDATE yazmaları bloklamaz.",
                               "Adding the column is an instant catalog operation. Add the domain's rule with ADD CONSTRAINT ... CHECK (...) "
                               "NOT VALID, then VALIDATE CONSTRAINT; VALIDATE does not block writes.")))
            return
        if sub.details.get("generated_kind") == "STORED":
            alt = SafeAlternative(
                msg("PostgreSQL 18: VIRTUAL generated kolon", "PostgreSQL 18: VIRTUAL generated column"),
                [f"ALTER TABLE {qt} ADD COLUMN {ident(col)} {ctype} GENERATED ALWAYS AS ({sub.details.get('generated')}) VIRTUAL;"],
                msg("VIRTUAL kolon değeri okuma sırasında hesaplanır; tablo yeniden yazılmaz (gölgede ölçüldü). "
                "İndekslenmesi gerekiyorsa STORED + parça parça doldurma gerekir.", "The value of a VIRTUAL column is computed when read; the table is not rewritten (measured in the shadow). "
"If it must be indexed, STORED + a backfill in batches is needed."))
        else:
            steps = [f"ALTER TABLE {qt} ADD COLUMN {ident(col)} {ctype};"]
            if default:
                steps += [f"ALTER TABLE {qt} ALTER COLUMN {ident(col)} SET DEFAULT {default};",
                          msg(f"UPDATE {qt} SET {ident(col)} = {default} WHERE {ident(col)} IS NULL "
                          f"AND {ident(pk)} BETWEEN :baslangic AND :bitis;  -- küçük partiler halinde", f"UPDATE {qt} SET {ident(col)} = {default} WHERE {ident(col)} IS NULL "
f"AND {ident(pk)} BETWEEN :start AND :end;  -- in small batches")]
            alt = SafeAlternative(msg("Kolonu varsayılansız ekle, sonra parça parça doldur", "Add the column without a default, then backfill in batches"), steps,
                                  msg("Kolon ekleme ve SET DEFAULT anlık katalog işlemleridir; doldurma kısa transaction'larla "
                                  "yapılır, tablo kilitlenmez.", "Adding the column and SET DEFAULT are instant catalog operations; the backfill runs in short "
"transactions, the table is not locked."))
        report.add("ADD_COLUMN_REWRITE", Severity.WARNING,
                   msg(f"{col} kolonu eklenirken her satıra değer yazılması gerektiği için tablo yeniden yazılıyor.", f"Adding column {col} rewrites the table because a value must be written to every row."), alt)

    # ----------------------------------------------------------------- data-dependent failures

    def _not_null(self, sub: DdlSubcommand) -> bool:
        domain = self.resolver.domain(sub.details.get("type") or "")
        return bool(sub.details.get("not_null")) or "PRIMARY" in (sub.details.get("constraints") or ()) or (domain is not None and domain.domain_not_null)

    def _has_default(self, sub: DdlSubcommand) -> bool:
        """Whether ADD COLUMN gives the rows that are there a value: its own, that of serial, or that of the domain."""
        given = sub.details.get("default")
        if sub.details.get("identity") or sub.details.get("generated") or serial(sub.details.get("type")):
            return True
        if given is not None:
            return given.strip().upper() != "NULL"
        domain, seen = self.resolver.domain(sub.details.get("type") or ""), set()
        while domain is not None and domain.domain_default is None and domain.name not in seen:       # a domain over a domain has its default
            seen.add(domain.name)
            domain = self.resolver.domain(domain.base_type or "")
        return domain is not None and domain.domain_default is not None

    def _data_checks(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str, retyped: set[str | None]) -> None:
        """``retyped``: the columns that the same statement writes anew (ALTER COLUMN ... TYPE ... USING)."""
        there = rows_now.rows(self.resolver, table) if table is not None else rows_now.NONE
        if table is None or there == rows_now.NONE:
            return

        def nulls(columns: list[str], what_tr: str, what_en: str) -> None:
            still = {c: rows_now.UNKNOWN if c in retyped else rows_now.may_have_nulls(self.resolver, table, c)
                     for c in columns if (stats[c].null_frac or 0) > 0}
            for state in (rows_now.SOME, rows_now.UNKNOWN):
                if not (named := [c for c, s in still.items() if s == state]):
                    continue
                share = ", ".join(f"{c} ~{stats[c].null_frac * 100:.2g}%" for c in named)
                if state == rows_now.SOME:
                    report.add("WILL_FAIL_NULLS", Severity.ERROR,
                               msg(f"İstatistiklere göre {tname} tablosunda NULL değerler var ({share}); {what_tr} büyük olasılıkla hata verir. "
                                   "Önce NULL'ları doldurun.",
                                   f"According to the statistics {tname} has NULLs ({share}); {what_en} will very likely fail. Fill in the NULLs first."))
                else:
                    report.add("MAY_FAIL_NULLS", Severity.WARNING,
                               msg(f"İstatistiklere göre {tname} tablosunda NULL değerler vardı ({share}) ve betik bu satırları daha önce değiştiriyor; "
                                   f"NULL kalırsa {what_tr} hata verir.",
                                   f"According to the statistics {tname} had NULLs ({share}), and the script changes the rows before; if any NULL is "
                                   f"left, {what_en} fails."))

        stats = {s.attname: s for s in table.stats if not s.inherited}
        rows = f"~{table.reltuples:,.0f}" if table.reltuples > 0 else msg("bilinmeyen sayıda", "an unknown number of")
        if sub.raw_type == "AT_SetNotNull" and sub.target in stats:
            nulls([sub.target], "SET NOT NULL", "SET NOT NULL")
        if sub.raw_type == "AT_AddColumn" and self._not_null(sub) and not self._has_default(sub):
            if there == rows_now.SOME:
                report.add("WILL_FAIL_NOT_NULL", Severity.ERROR,
                           msg(f"{tname} tablosunda {rows} satır var; varsayılan değeri olmayan NOT NULL kolon eklemek hata verir.",
                               f"{tname} has {rows} rows; adding a NOT NULL column without a default value fails."))
            else:
                report.add("MAY_FAIL_NOT_NULL", Severity.WARNING,
                           msg(f"{tname} tablosunda satır olup olmadığı bilinmiyor; tek satır bile varsa varsayılan değeri olmayan NOT NULL kolon "
                               "eklemek hata verir.",
                               f"Whether {tname} has rows is not known; adding a NOT NULL column without a default value fails if there is even one."))
        if sub.raw_type == "AT_AddConstraint" and sub.details.get("constraint_type") in {"PRIMARY", "UNIQUE"}:
            cols = sub.details.get("columns") or []
            if sub.details["constraint_type"] == "PRIMARY":
                nulls([c for c in cols if c in stats], "PRIMARY KEY", "the PRIMARY KEY")
            if len(cols) == 1 and cols[0] in stats and table.reltuples > 0:
                nd = stats[cols[0]].n_distinct
                distinct = nd if nd is not None and nd > 0 else (-nd * table.reltuples if nd else None)
                if distinct is not None and distinct < table.reltuples * 0.99:
                    report.add("MAY_FAIL_DUPLICATES", Severity.WARNING,
                               msg(f"İstatistiklere göre {tname}.{cols[0]} kolonunda ~{distinct:,.0f} farklı değer var "
                               f"({rows} satır); tekrar eden değerler varsa {sub.details['constraint_type']} hata verir. "
                               "(İstatistikler örneklemeye dayanır.)", f"According to the statistics {tname}.{cols[0]} has ~{distinct:,.0f} distinct values "
f"({rows} rows); if there are duplicates, the {sub.details['constraint_type']} fails. "
"(Statistics are based on sampling.)"))


def _primary_key(table: Table | None) -> str | None:
    if table is None:
        return None
    for idx in table.indexes:
        keys = idx.key_columns   # INCLUDE columns are not part of the key; None: unknown
        if idx.is_primary and keys is not None and len(keys) == 1 and keys[0]:
            return keys[0]
    return None


def _online_rewrite_alternative() -> SafeAlternative:
    return SafeAlternative(
        msg("Çevrimiçi yeniden düzenleme aracı veya bakım penceresi", "Online reorganization tool or a maintenance window"),
        [],
        msg("pg_repack / pg_squeeze gibi eklentiler tabloyu kısa kilitlerle yeniden yazabilir; bunlar yoksa işlemi "
        "trafiğin en düşük olduğu bir bakım penceresinde çalıştırın.", "Extensions such as pg_repack / pg_squeeze can rewrite the table with short locks; without them, run "
"the operation in a maintenance window when traffic is lowest."))


__all__ = ["MigrationAnalyzer", "MigrationFinding", "MigrationReport", "SafeAlternative", "measured_work"]
