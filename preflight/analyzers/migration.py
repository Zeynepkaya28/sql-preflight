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

import re
from dataclasses import dataclass, field
from typing import Any

from pglast import ast, parse_sql
from pglast.stream import RawStream

from preflight.analyzers.lock_catalog import LockMode, Work
from preflight.analyzers.locks import LockReport
from preflight.analyzers.resolver import Resolver
from preflight.common import Severity
from preflight.metadata.models import Table
from preflight.parser.models import DdlSubcommand, ParsedStatement, StatementCategory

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


def measured_work(stmt: ParsedStatement, effects: Any, resolver: Resolver) -> Work | None:
    """Translate shadow DdlEffects into a Work class (None when nothing was measured)."""
    if effects is None or not effects.measured or effects.error:
        return None
    if stmt.ddl is not None and stmt.ddl.operation == "TRUNCATE":
        return Work.METADATA  # new empty files, no copy
    targets = {resolver.qualified(r) for r in stmt.tables_written}
    if stmt.ddl is not None and stmt.ddl.target_table is not None:
        targets.add(resolver.qualified(stmt.ddl.target_table))
    if targets & set(effects.rewritten):
        return Work.REWRITE
    if effects.new_indexes:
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
        work = measured_work(stmt, effects, self.resolver)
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
            self._create_index(report, node, table)
        elif ddl.operation == "DROP INDEX" and not ddl.options.get("concurrent"):
            self._drop_index(report, node, ddl.options)
        elif ddl.operation == "REFRESH MATERIALIZED VIEW" and not ddl.options.get("concurrent"):
            self._refresh(report, node, table)
        elif ddl.operation.startswith("ALTER TABLE") and ddl.subcommands and not new_table:
            self._alter_table(report, stmt, node, table)
        elif ddl.operation in {"VACUUM", "CLUSTER"} and (ddl.operation == "CLUSTER" or ddl.options.get("full")):
            report.add("TABLE_REWRITE", Severity.WARNING,
                       f"{ddl.operation}{' FULL' if ddl.operation == 'VACUUM' else ''} tabloyu ACCESS EXCLUSIVE "
                       "kilit altında baştan yazar.", _online_rewrite_alternative())
        if ddl.operation.endswith("RENAME"):
            report.add("BREAKING_CHANGE", Severity.WARNING,
                       "Yeniden adlandırma, eski adı kullanan uygulama kodunu ve sorguları anında bozar.",
                       SafeAlternative(
                           "Expand / contract",
                           [],
                           "Önce uygulamayı iki adı da destekleyecek şekilde yayınlayın (ör. geçici bir view veya "
                           "yeni kolon + çift yazma), sonra yeniden adlandırın, en son eski adı kaldırın."))
        if ddl.operation == "DROP TABLE" or any(s.raw_type == "AT_DropColumn" for s in ddl.subcommands):
            what = "Tablo" if ddl.operation == "DROP TABLE" else "Kolon"
            report.add("DATA_LOSS", Severity.WARNING,
                       f"{what} ve içindeki veri kalıcı olarak silinir; geri almak için yedekten dönmek gerekir. "
                       "Uygulama kodu hâlâ kullanıyorsa deploy sırasında hata alır.")

        strongest = locks.tables[0] if locks and locks.tables else None
        if (strongest is not None and strongest.level == int(LockMode.ACCESS_EXCLUSIVE)
                and not lock_timeout_set and not new_table):
            report.add("LOCK_TIMEOUT_MISSING", Severity.WARNING,
                       "ACCESS EXCLUSIVE kilit öncesinde lock_timeout ayarlanmamış: kilit beklenirken tablodaki "
                       "tüm sorgular kuyrukta bekler.",
                       SafeAlternative(
                           "Kısa lock_timeout ile dene, başarısız olursa tekrar dene",
                           ["SET lock_timeout = '5s';", stmt.sql.rstrip(";") + ";"],
                           "Kilit 5 sn içinde alınamazsa ifade iptal olur ve diğer sorgular etkilenmez; "
                           "migration aracınızda yeniden deneme (retry) kullanın."))
        return report

    # ----------------------------------------------------------------- statement kinds

    def _create_index(self, report: MigrationReport, node: Any, table: Table | None) -> None:
        steps = []
        if isinstance(node, ast.IndexStmt):
            node.concurrent = True
            steps = [_deparse(node)]
        size = f" (~{table.size_bytes / 1024 / 1024:,.0f} MB)" if table and table.size_bytes else ""
        report.add("INDEX_NOT_CONCURRENT", Severity.WARNING,
                   f"CREATE INDEX, tablo{size} indekslenirken SHARE kilidiyle tüm INSERT/UPDATE/DELETE'leri bloklar.",
                   SafeAlternative(
                       "CREATE INDEX CONCURRENTLY", steps,
                       "Yazmaları bloklamaz (SHARE UPDATE EXCLUSIVE). Transaction dışında çalıştırılmalıdır; "
                       "başarısız olursa geride INVALID bir indeks kalır ve DROP INDEX CONCURRENTLY ile silinmelidir."))

    def _drop_index(self, report: MigrationReport, node: Any, options: dict[str, Any]) -> None:
        steps = []
        if isinstance(node, ast.DropStmt) and len(options.get("objects", [])) == 1 and not options.get("cascade"):
            node.concurrent = True
            steps = [_deparse(node)]
        report.add("DROP_INDEX_NOT_CONCURRENT", Severity.WARNING,
                   "DROP INDEX, indeksin tablosunda ACCESS EXCLUSIVE alır; kısa sürer ama kilit kuyruğu oluşturabilir.",
                   SafeAlternative("DROP INDEX CONCURRENTLY", steps,
                                   "Yalnızca SHARE UPDATE EXCLUSIVE alır. Transaction dışında, tek indeks için ve "
                                   "CASCADE olmadan kullanılabilir."))

    def _refresh(self, report: MigrationReport, node: Any, table: Table | None) -> None:
        has_unique = bool(table and any(i.is_unique and not i.is_partial for i in table.indexes))
        steps = []
        if has_unique and isinstance(node, ast.RefreshMatViewStmt):
            node.concurrent = True
            steps = [_deparse(node)]
        report.add("REFRESH_BLOCKS_READS", Severity.WARNING,
                   "REFRESH MATERIALIZED VIEW, yenileme bitene kadar view'dan okumayı da bloklar (ACCESS EXCLUSIVE).",
                   SafeAlternative("REFRESH ... CONCURRENTLY", steps,
                                   "Okumaları bloklamaz (EXCLUSIVE)." + ("" if has_unique else
                                   " Bunun için materialized view üzerinde koşulsuz bir UNIQUE indeks gerekir.")))

    def _alter_table(self, report: MigrationReport, stmt: ParsedStatement, node: Any, table: Table | None) -> None:
        ddl = stmt.ddl
        tname = self.resolver.qualified(ddl.target_table)
        cmds = list(node.cmds) if isinstance(node, ast.AlterTableStmt) else []
        measured = report.work_source == "shadow"
        rewrite = report.work == Work.REWRITE.value
        for i, sub in enumerate(ddl.subcommands):
            cmd = cmds[i] if i < len(cmds) else None
            self._data_checks(report, sub, table, tname)
            raw = sub.raw_type
            if raw == "AT_AddConstraint" and sub.details.get("constraint_type") in {"FOREIGN", "CHECK"} \
                    and not sub.details.get("not_valid"):
                self._not_valid(report, node, cmd, sub, tname)
            elif raw == "AT_AddConstraint" and sub.details.get("constraint_type") in {"PRIMARY", "UNIQUE"} \
                    and not sub.details.get("using_index"):
                self._unique_using_index(report, sub, tname)
            elif raw == "AT_SetNotNull" and (not measured or tname in report.scanned):
                self._set_not_null(report, sub, tname)
            elif raw == "AT_AlterColumnType" and (rewrite or not measured):
                self._type_change(report, sub, table, tname, measured)
            elif raw == "AT_AddColumn" and (rewrite or (not measured and self._static_add_column_rewrite(sub))):
                self._add_column_rewrite(report, sub, table, tname)
            elif raw in {"AT_SetLogged", "AT_SetUnLogged", "AT_SetTableSpace", "AT_SetAccessMethod"}:
                report.add("TABLE_REWRITE", Severity.WARNING,
                           f"{sub.action} tabloyu ACCESS EXCLUSIVE kilit altında baştan yazar.",
                           _online_rewrite_alternative())
            elif raw == "AT_AttachPartition" and (not measured or report.scanned):
                report.add("ATTACH_SCAN", Severity.WARNING,
                           f"ATTACH PARTITION {sub.target}: eklenen bölüm, bölüm sınırını sağlıyor mu diye taranır "
                           "(bölümde ACCESS EXCLUSIVE).",
                           SafeAlternative("Önce eşleşen CHECK kısıtı", [],
                                           "Bölüme, bölüm sınırıyla aynı koşulda bir CHECK kısıtını NOT VALID ekleyip "
                                           "VALIDATE edin; ATTACH bu kısıtı görünce taramayı atlar, sonra kısıt silinebilir."))
            elif raw == "AT_DetachPartition" and not sub.details.get("concurrent"):
                steps = []
                if cmd is not None and isinstance(cmd.def_, ast.PartitionCmd):
                    cmd.def_.concurrent = True
                    steps = [_deparse(ast.AlterTableStmt(relation=node.relation, cmds=(cmd,), objtype=node.objtype))]
                report.add("DETACH_BLOCKS", Severity.WARNING,
                           "DETACH PARTITION üst tabloda ACCESS EXCLUSIVE alır.",
                           SafeAlternative("DETACH PARTITION ... CONCURRENTLY", steps,
                                           "Üst tabloda SHARE UPDATE EXCLUSIVE alır; transaction dışında çalışır ve "
                                           "varsayılan (DEFAULT) bölüm varsa kullanılamaz."))
        if measured and rewrite and not any(f.code in {"TABLE_REWRITE"} for f in report.findings):
            report.add("TABLE_REWRITE", Severity.WARNING,
                       f"{tname} tablosu ve tüm indeksleri ACCESS EXCLUSIVE kilit altında yeniden yazılıyor "
                       "(gölge veritabanında ölçüldü).")
        if len(ddl.subcommands) > 1 and any(f.alternative and f.alternative.steps for f in report.findings):
            report.add("SPLIT_STATEMENT", Severity.INFO,
                       "Bu ALTER TABLE birden fazla alt komut içeriyor; önerilen alternatifler yalnızca ilgili alt "
                       "komutu kapsar, diğerlerini ayrı ifadeler olarak çalıştırın.")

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
        scope = "her iki tabloda SHARE ROW EXCLUSIVE" if kind == "FOREIGN KEY" else "ACCESS EXCLUSIVE"
        report.add(f"{'FK' if kind == 'FOREIGN KEY' else 'CHECK'}_VALIDATION_SCAN", Severity.WARNING,
                   f"{kind} eklenirken tüm satırlar doğrulanır; tarama boyunca {scope} kilidi tutulur.",
                   SafeAlternative("NOT VALID + VALIDATE CONSTRAINT", steps,
                                   "İlk adım taramasızdır ve yeni satırlar için kuralı hemen uygular; VALIDATE ise "
                                   "mevcut satırları SHARE UPDATE EXCLUSIVE ile doğrular (yazmalar devam eder)."))

    def _unique_using_index(self, report: MigrationReport, sub: DdlSubcommand, tname: str) -> None:
        kind = "PRIMARY KEY" if sub.details["constraint_type"] == "PRIMARY" else "UNIQUE"
        cols = sub.details.get("columns") or []
        name = sub.target or f"{tname.rsplit('.', 1)[-1]}_{'_'.join(cols)}_{'pkey' if kind == 'PRIMARY KEY' else 'key'}"
        schema, _, table = tname.rpartition(".")
        steps = []
        if cols:
            steps = [
                f"CREATE UNIQUE INDEX CONCURRENTLY {ident(name)} ON {ident(schema)}.{ident(table)} "
                f"({', '.join(ident(c) for c in cols)});",
                f"ALTER TABLE {ident(schema)}.{ident(table)} ADD CONSTRAINT {ident(name)} {kind} USING INDEX {ident(name)};",
            ]
        extra = (" PRIMARY KEY için kolonlar önceden NOT NULL olmalıdır; değilse ikinci adım tarama yapar."
                 if kind == "PRIMARY KEY" else "")
        report.add("UNIQUE_INDEX_BUILD", Severity.WARNING,
                   f"{kind} eklemek indeksi ACCESS EXCLUSIVE kilit altında oluşturur.",
                   SafeAlternative(f"CREATE UNIQUE INDEX CONCURRENTLY + {kind} USING INDEX", steps,
                                   "İndeks yazmaları bloklamadan oluşturulur; kısıt ekleme anlık bir katalog işlemidir." + extra))

    def _set_not_null(self, report: MigrationReport, sub: DdlSubcommand, tname: str) -> None:
        col = sub.target or "col"
        schema, _, table = tname.rpartition(".")
        name = f"{table}_{col}_not_null"
        qt = f"{ident(schema)}.{ident(table)}"
        report.add("NOT_NULL_SCAN", Severity.WARNING,
                   f"SET NOT NULL ({col}) tüm tabloyu ACCESS EXCLUSIVE kilit altında tarar.",
                   SafeAlternative(
                       "PostgreSQL 18: NOT NULL ... NOT VALID + VALIDATE CONSTRAINT",
                       [f"ALTER TABLE {qt} ADD CONSTRAINT {ident(name)} NOT NULL {ident(col)} NOT VALID;",
                        f"ALTER TABLE {qt} VALIDATE CONSTRAINT {ident(name)};"],
                       "İlk adım taramasızdır ve yeni satırlarda NULL'ı hemen engeller; VALIDATE mevcut satırları "
                       "SHARE UPDATE EXCLUSIVE ile doğrular. (PostgreSQL 18'de ölçüldü: VALIDATE sonrası kolon NOT NULL olur.)"))

    def _type_change(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str,
                     measured: bool) -> None:
        col = sub.target or "col"
        new_type = sub.details.get("type") or "yeni_tip"
        schema, _, tbl = tname.rpartition(".")
        qt = f"{ident(schema)}.{ident(tbl)}"
        pk = _primary_key(table) or "id"
        using = sub.details.get("using") or f"{ident(col)}::{new_type}"
        tmp = f"{col}_new"
        steps = [
            f"ALTER TABLE {qt} ADD COLUMN {ident(tmp)} {new_type};",
            f"-- uygulama (veya bir trigger) {ident(col)} yazarken {ident(tmp)} kolonuna da yazmalı",
            f"UPDATE {qt} SET {ident(tmp)} = {using} WHERE {ident(pk)} BETWEEN :baslangic AND :bitis;  -- küçük partiler halinde",
            f"BEGIN; ALTER TABLE {qt} RENAME COLUMN {ident(col)} TO {ident(col + '_old')}; "
            f"ALTER TABLE {qt} RENAME COLUMN {ident(tmp)} TO {ident(col)}; COMMIT;",
            f"ALTER TABLE {qt} DROP COLUMN {ident(col + '_old')};  -- uygulama eski kolonu kullanmayı bıraktıktan sonra",
        ]
        if measured:
            msg = f"{col} kolonunun tipini {new_type} yapmak tabloyu ve indekslerini yeniden yazıyor (gölgede ölçüldü)."
        else:
            why = ("ifade gölgede hata verdiği için ölçülemedi" if self._shadow_error
                   else "kesin sonuç için --shadow kullanın")
            msg = (f"{col} kolonunun tipini {new_type} yapmak büyük olasılıkla tabloyu ve indekslerini yeniden yazar "
                   f"(bazı genişletmeler, ör. varchar(n) büyütme, yazmaz; {why}).")
        report.add("TYPE_CHANGE_REWRITE", Severity.WARNING, msg,
                   SafeAlternative("Expand / contract (yeni kolon + parça parça doldurma)", steps,
                                   "Uzun ACCESS EXCLUSIVE kilit yerine yalnızca kısa yeniden adlandırma kilitleri alınır. "
                                   "Kolonu kullanan indeks, kısıt ve view'ları yeni kolon için yeniden oluşturmayı unutmayın."))

    @staticmethod
    def _static_add_column_rewrite(sub: DdlSubcommand) -> bool:
        from preflight.analyzers.lock_catalog import alter_subcommand_work

        return alter_subcommand_work(sub.raw_type, sub.details)[0] is Work.REWRITE

    def _add_column_rewrite(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str) -> None:
        col = sub.target or "col"
        schema, _, tbl = tname.rpartition(".")
        qt = f"{ident(schema)}.{ident(tbl)}"
        pk = _primary_key(table) or "id"
        default = sub.details.get("default")
        ctype = sub.details.get("type") or "tip"
        if sub.details.get("generated_kind") == "STORED":
            alt = SafeAlternative(
                "PostgreSQL 18: VIRTUAL generated kolon",
                [f"ALTER TABLE {qt} ADD COLUMN {ident(col)} {ctype} GENERATED ALWAYS AS ({sub.details.get('generated')}) VIRTUAL;"],
                "VIRTUAL kolon değeri okuma sırasında hesaplanır; tablo yeniden yazılmaz (gölgede ölçüldü). "
                "İndekslenmesi gerekiyorsa STORED + parça parça doldurma gerekir.")
        else:
            steps = [f"ALTER TABLE {qt} ADD COLUMN {ident(col)} {ctype};"]
            if default:
                steps += [f"ALTER TABLE {qt} ALTER COLUMN {ident(col)} SET DEFAULT {default};",
                          f"UPDATE {qt} SET {ident(col)} = {default} WHERE {ident(col)} IS NULL "
                          f"AND {ident(pk)} BETWEEN :baslangic AND :bitis;  -- küçük partiler halinde"]
            alt = SafeAlternative("Kolonu varsayılansız ekle, sonra parça parça doldur", steps,
                                  "Kolon ekleme ve SET DEFAULT anlık katalog işlemleridir; doldurma kısa transaction'larla "
                                  "yapılır, tablo kilitlenmez.")
        report.add("ADD_COLUMN_REWRITE", Severity.WARNING,
                   f"{col} kolonu eklenirken her satıra değer yazılması gerektiği için tablo yeniden yazılıyor.", alt)

    # ----------------------------------------------------------------- data-dependent failures

    def _data_checks(self, report: MigrationReport, sub: DdlSubcommand, table: Table | None, tname: str) -> None:
        if table is None or table.reltuples == 0:
            return
        stats = {s.attname: s for s in table.stats if not s.inherited}
        rows = f"~{table.reltuples:,.0f}" if table.reltuples > 0 else "bilinmeyen sayıda"
        if sub.raw_type == "AT_SetNotNull" and sub.target in stats and (stats[sub.target].null_frac or 0) > 0:
            pct = stats[sub.target].null_frac * 100
            report.add("WILL_FAIL_NULLS", Severity.ERROR,
                       f"İstatistiklere göre {tname}.{sub.target} değerlerinin ~%{pct:.2g}'i NULL; SET NOT NULL "
                       "büyük olasılıkla hata verir. Önce NULL'ları doldurun.")
        if sub.raw_type == "AT_AddColumn" and sub.details.get("not_null") and not sub.details.get("default") \
                and not sub.details.get("identity") and not sub.details.get("generated"):
            report.add("WILL_FAIL_NOT_NULL", Severity.ERROR,
                       f"{tname} tablosunda {rows} satır var; varsayılan değeri olmayan NOT NULL kolon eklemek hata verir.")
        if sub.raw_type == "AT_AddConstraint" and sub.details.get("constraint_type") in {"PRIMARY", "UNIQUE"}:
            cols = sub.details.get("columns") or []
            if sub.details["constraint_type"] == "PRIMARY":
                nullable = [c for c in cols if c in stats and (stats[c].null_frac or 0) > 0]
                if nullable:
                    report.add("WILL_FAIL_NULLS", Severity.ERROR,
                               f"İstatistiklere göre {', '.join(nullable)} kolonunda NULL değer var; PRIMARY KEY hata verir.")
            if len(cols) == 1 and cols[0] in stats and table.reltuples > 0:
                nd = stats[cols[0]].n_distinct
                distinct = nd if nd is not None and nd > 0 else (-nd * table.reltuples if nd else None)
                if distinct is not None and distinct < table.reltuples * 0.99:
                    report.add("MAY_FAIL_DUPLICATES", Severity.WARNING,
                               f"İstatistiklere göre {tname}.{cols[0]} kolonunda ~{distinct:,.0f} farklı değer var "
                               f"({rows} satır); tekrar eden değerler varsa {sub.details['constraint_type']} hata verir. "
                               "(İstatistikler örneklemeye dayanır.)")


def _primary_key(table: Table | None) -> str | None:
    if table is None:
        return None
    for idx in table.indexes:
        if idx.is_primary and len(idx.columns) == 1 and idx.columns[0]:
            return idx.columns[0]
    return None


def _online_rewrite_alternative() -> SafeAlternative:
    return SafeAlternative(
        "Çevrimiçi yeniden düzenleme aracı veya bakım penceresi",
        [],
        "pg_repack / pg_squeeze gibi eklentiler tabloyu kısa kilitlerle yeniden yazabilir; bunlar yoksa işlemi "
        "trafiğin en düşük olduğu bir bakım penceresinde çalıştırın.")


__all__ = ["MigrationAnalyzer", "MigrationFinding", "MigrationReport", "SafeAlternative", "measured_work"]
