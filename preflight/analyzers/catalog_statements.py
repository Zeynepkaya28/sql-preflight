"""Locks of the statements that change catalogs: triggers, rules, policies, statistics, publications, indexes,
sequences, views, functions, types and schemas.

Every rule was measured in ``pg_locks`` on PostgreSQL 18 (tests/test_unknown_locks.py): the documentation gives a lock
for few of them (https://www.postgresql.org/docs/18/explicit-locking.html). What a CASCADE reaches comes from the
snapshot's dependencies (dependents.py); what the snapshot does not describe is reported as unknown, with the locks that
are known.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from preflight.analyzers import dependents, refused_other_names
from preflight.analyzers.lock_catalog import STATEMENT_LOCKS, Work, alter_subcommand_lock
from preflight.i18n import msg
from preflight.metadata.models import Table
from preflight.parser.models import ParsedStatement, TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.locks import LockAnalyzer, LockReport

# libpg_query node names of statements that lock no table, index, view or sequence at all
_NO_LOCKS = {
    "CreateEnumStmt", "CompositeTypeStmt", "CreateRangeStmt", "CreateDomainStmt", "AlterEnumStmt", "DefineStmt",
    "CreateRoleStmt", "AlterRoleStmt", "AlterRoleSetStmt", "DropRoleStmt", "GrantRoleStmt", "AlterDefaultPrivilegesStmt",
    "AlterDatabaseSetStmt", "CreateCastStmt", "AlterStatsStmt", "AlterFunctionStmt", "CreateEventTrigStmt",
    "NotifyStmt", "ListenStmt", "UnlistenStmt", "ConstraintsSetStmt", "DeallocateStmt", "FetchStmt", "ClosePortalStmt",
    "DiscardStmt", "CheckPointStmt", "AlterCollationStmt", "AlterTSConfigurationStmt", "AlterTSDictionaryStmt", "CreatePLangStmt",
    "CreateAmStmt", "CreateFdwStmt", "AlterFdwStmt", "CreateForeignServerStmt", "AlterForeignServerStmt", "CreateUserMappingStmt",
    "AlterUserMappingStmt", "DropUserMappingStmt",
}
# objects that are not relations: renaming them, or dropping them without CASCADE (it fails when something depends on
# them), locks no table
_DROP_NO_LOCKS = {"FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE", "TYPE", "DOMAIN", "SCHEMA", "COLLATION", "PUBLICATION"}
# the same for these, under the names of the ObjectType
_OTHERS = {"LANGUAGE", "FOREIGN SERVER", "FDW", "TSCONFIGURATION", "TSDICTIONARY", "ACCESS METHOD"}
# those whose dependents the snapshot has
_FOLLOWED = {"VIEW", "MATERIALIZED VIEW", "SEQUENCE", "FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE", "TYPE", "DOMAIN", "SCHEMA"}
_RENAME_NO_LOCKS = {"FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE", "TYPE", "DOMAIN", "DOMCONSTRAINT", "SCHEMA", "ROLE",
                    "COLLATION", "PUBLICATION"}
_OWNER_NO_LOCKS = {"FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE", "TYPE", "DOMAIN", "SCHEMA", "COLLATION", "PUBLICATION"}
_SET_SCHEMA_NO_LOCKS = {"FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE", "TYPE", "DOMAIN", "COLLATION"}


def rename_locks_nothing(object_type: str | None) -> bool:
    return object_type in _RENAME_NO_LOCKS | _OTHERS | {"STATISTIC EXT"}


def index_locks(tables: list[Table], locks: Any) -> None:
    """REINDEX: ACCESS EXCLUSIVE on each index it rebuilds, which even readers of the table collide with."""
    for table in tables:
        for ix in table.indexes:
            locks.add(f"{table.schema}.{ix.name}", STATEMENT_LOCKS["REINDEX (index)"],
                      msg(f"REINDEX: {table.qualified} tablosunun indeksi", f"REINDEX: index of {table.qualified}"))


def analyze(a: "LockAnalyzer", stmt: ParsedStatement, locks: Any, report: "LockReport") -> Work | None:
    """Adds the locks of ``stmt``; None when this module does not know the statement."""
    resolver, ddl, node = a.resolver, stmt.ddl, stmt.node_type
    options = ddl.options if ddl is not None else {}

    def add(name: str, key: str, reason: str) -> None:
        locks.add(resolver.relation(name)[0], STATEMENT_LOCKS[key], reason)

    if node in _NO_LOCKS or (node == "CreateSchemaStmt" and not stmt.tables_read and not stmt.tables_written):
        return Work.METADATA

    if node in {"CreatePolicyStmt", "AlterPolicyStmt", "RuleStmt"}:
        kind = {"CreatePolicyStmt": "CREATE POLICY", "AlterPolicyStmt": "ALTER POLICY"}.get(node, "CREATE RULE")
        for name in options["on_table"]:
            add(name, "TRIGGER RULE POLICY", kind)
        # the tables its expressions and actions name; the target is among them, with the weaker lock
        for ref in stmt.tables_read:
            add(ref.qualified, "SELECT", kind)
        for ref in stmt.tables_written:
            add(ref.qualified, "DML_TARGET", kind)
        return Work.METADATA

    if node == "CreateStatsStmt":
        for name in options["on_table"]:
            add(name, "STATISTICS", "CREATE STATISTICS")
        return Work.METADATA

    if node == "AlterObjectDependsStmt" and ddl.object_type in {"TRIGGER", "INDEX", "FUNCTION", "PROCEDURE", "ROUTINE"}:
        for name in options["on_table"]:
            key = "DEPENDS ON EXTENSION (index)" if ddl.object_type == "INDEX" else "DEPENDS ON EXTENSION"
            add(name, key, "DEPENDS ON EXTENSION")
        return Work.METADATA

    if (node == "AlterOwnerStmt" and ddl.object_type in _OWNER_NO_LOCKS | _OTHERS | {"STATISTIC EXT"}) or (
            node == "AlterObjectSchemaStmt" and ddl.object_type in _SET_SCHEMA_NO_LOCKS | _OTHERS | {"STATISTIC EXT"}):
        return Work.METADATA

    if node == "AlterDomainStmt":
        # SET / DROP DEFAULT, DROP NOT NULL, DROP CONSTRAINT and ADD ... NOT VALID do not look at the tables
        if options["action"] in {"T", "N", "X"} or (options["action"] == "C" and options["not_valid"]):
            return Work.METADATA
        if a._dependents_unknown(report):
            return Work.UNKNOWN
        users = [t for t in resolver.objects.type_users(resolver.type_name(options["name"])) if resolver.relation_kinds.get(t) != "p"]
        for table in users:
            locks.add(table, STATEMENT_LOCKS["ALTER DOMAIN"], "ALTER DOMAIN")
        if not users:
            return Work.METADATA
        a._opaque_calls(stmt, locks, report)
        a._stable_functions(stmt.functions_called, locks, report)
        report.warn("DOMAIN_SCAN",
                    msg(f"ALTER DOMAIN, domain'i kullanan her tabloyu ({', '.join(users)}) SHARE kilidiyle, yani yazmaları bloklayarak baştan sona "
                        "okur; süresi tahmin edilmedi. ADD CONSTRAINT ... NOT VALID tabloları okumaz.",
                        f"ALTER DOMAIN reads every table that uses the domain ({', '.join(users)}) in full under a SHARE lock, which blocks writes; "
                        "how long that takes was not estimated. ADD CONSTRAINT ... NOT VALID does not read them."), incomplete=True, locks_known=True)
        return Work.UNKNOWN

    if node in {"CreatePublicationStmt", "AlterPublicationStmt"}:
        reason = "CREATE PUBLICATION" if node == "CreatePublicationStmt" else "ALTER PUBLICATION"
        for ref in stmt.tables_read:
            add(ref.qualified, "PUBLICATION", reason)
            a._to_children(ref, STATEMENT_LOCKS["PUBLICATION"], reason, locks, report)
        if options.get("replaces"):         # SET TABLE: the tables it publishes now are locked too
            current = next((p for p in resolver.snapshot.publications or [] if p.name == options["name"]), None)
            for name in current.tables if current is not None else []:
                add(name, "PUBLICATION", reason)
            if current is None:
                report.warn("LOCKS_UNKNOWN",
                            msg(f"{options['name']} publication'ı snapshot'ta yok; şu an yayımladığı tablolar da kilitlenir.",
                                f"Publication {options['name']} is not in the snapshot; the tables it publishes now are locked too."),
                            incomplete=True)
        return Work.METADATA

    if node == "DeclareCursorStmt":
        rule = STATEMENT_LOCKS["SELECT FOR" if stmt.row_locking else "SELECT"]
        a._opaque_calls(stmt, locks, report)       # the FETCH that runs them is not analyzed
        a._stable_functions(stmt.functions_called, locks, report)
        for ref in stmt.tables_read:
            locks.add(resolver.relation(ref)[0], rule, "DECLARE CURSOR")
            a._to_rows(ref, rule, "DECLARE CURSOR", locks, report)
            a.through_view(ref, rule, "DECLARE CURSOR", locks, report)
        return Work.NONE

    if node in {"CreateSeqStmt", "AlterSeqStmt"}:
        if node == "AlterSeqStmt":
            add(ddl.object_name, "ALTER SEQUENCE", "ALTER SEQUENCE")
        if options.get("owned_by"):
            add(options["owned_by"], "CREATE SEQUENCE", "OWNED BY")
        return Work.METADATA

    if node == "CreateFunctionStmt":
        a.redefined.add(cut(ddl.object_name)[2])
        for name in options["body_reads"]:
            add(name, "SELECT", msg("fonksiyon gövdesinin denetimi", "check of the function body"))
        for name in options["body_writes"]:
            add(name, "DML_TARGET", msg("fonksiyon gövdesinin denetimi", "check of the function body"))
        return Work.METADATA

    if node == "DropStmt":
        return _drop(a, stmt, locks, report)

    if node == "AlterTableStmt" and ddl.object_type in {"INDEX", "SEQUENCE"} and ddl.object_name:
        return _alter_index(a, stmt, locks, report)
    return None


def _drop(a: "LockAnalyzer", stmt: ParsedStatement, locks: Any, report: "LockReport") -> Work | None:
    resolver, ddl = a.resolver, stmt.ddl
    kind, cascade, objects = ddl.object_type, ddl.options["cascade"], ddl.options["objects"]
    rule = STATEMENT_LOCKS["DROP RELATION"]
    if kind in {"TRIGGER", "RULE", "POLICY"}:
        for name in ddl.options["on_table"]:
            locks.add(resolver.relation(name)[0], STATEMENT_LOCKS["TRIGGER RULE POLICY"], ddl.operation)
            if kind == "TRIGGER":           # a row trigger of a partitioned table is dropped from its partitions too
                a._to_partitions(TableRef.parse(name), STATEMENT_LOCKS["TRIGGER RULE POLICY"], ddl.operation, locks, report)
        return Work.METADATA                # nothing depends on them that CASCADE could reach
    if kind == "STATISTIC EXT":
        for name in objects:
            known, table = refused_other_names.statistics_table(resolver, name)
            if not known:
                report.warn("LOCKS_UNKNOWN", msg(f"{name} istatistiği snapshot'ta yok; kilitlenecek tablo bilinmiyor.",
                                                 f"Statistics object {name} is not in the snapshot; the table to be locked is unknown."),
                            incomplete=True)
            elif table is not None:
                locks.add(table, STATEMENT_LOCKS["STATISTICS"], ddl.operation)
        return Work.METADATA
    if kind in {"VIEW", "MATERIALIZED VIEW", "SEQUENCE"}:
        for name in objects:
            locks.add(resolver.relation(name)[0], rule, ddl.operation)
            table = resolver.table(TableRef.parse(name)) if kind == "MATERIALIZED VIEW" else None
            for ix in table.indexes if table is not None else []:
                locks.add(f"{table.schema}.{ix.name}", rule, ddl.operation)
    elif kind == "SCHEMA" and cascade:
        for table in resolver.snapshot.tables:
            if table.schema in objects:
                locks.add(table.qualified, rule, ddl.operation)
                for fk in resolver.foreign_keys_referencing(table):
                    locks.add(f"{fk.schema}.{fk.table}", rule, msg(f"CASCADE: {fk.name} düşürülür", f"CASCADE: {fk.name} is dropped"))
        for r in (*resolver.snapshot.views, *resolver.snapshot.sequences):
            if r.schema in objects:
                locks.add(f"{r.schema}.{r.name}", rule, ddl.operation)
    elif kind not in _DROP_NO_LOCKS | _OTHERS:
        return None
    if cascade and kind in _FOLLOWED:
        if not a._dependents_unknown(report):
            roots, going = dependents.drop_roots(stmt, resolver)
            for name in going - resolver.objects.dropped:
                locks.add(name, rule, ddl.operation)
            a._drop_dependents(resolver.objects.reach(roots, going), locks, report)
    elif cascade and kind != "PUBLICATION":
        report.warn("LOCKS_UNKNOWN",
                    msg(f"{ddl.operation} CASCADE: birlikte düşürülecek bağımlı nesneler ve onların tablolarının kilitleri belirlenemedi.",
                        f"{ddl.operation} CASCADE: the dependent objects dropped along with it, and the locks on their tables, "
                        "could not be determined."), incomplete=True)
    return Work.METADATA


def _alter_index(a: "LockAnalyzer", stmt: ParsedStatement, locks: Any, report: "LockReport") -> Work:
    resolver, ddl = a.resolver, stmt.ddl
    name, known = resolver.relation(ddl.object_name)
    if not known and name not in resolver.indexes_in_script:
        report.warn("INDEX_NOT_IN_SNAPSHOT" if ddl.object_type == "INDEX" else "LOCKS_APPROXIMATE",
                    msg(f"{ddl.object_name} snapshot'ta yok; kilidi ada göre listelendi.",
                        f"{ddl.object_name} is not in the snapshot; its lock is listed by name."), incomplete=True)
    work = Work.METADATA
    for sub in ddl.subcommands:
        if sub.raw_type == "AT_AttachPartition" and sub.target:
            locks.add(name, STATEMENT_LOCKS["ATTACH INDEX (parent)"], sub.action)
            locks.add(resolver.relation(sub.target)[0], STATEMENT_LOCKS["ATTACH INDEX (partition)"], sub.action)
            for index in (ddl.object_name, sub.target):
                found = resolver.index(index)
                table = found[0].qualified if found is not None else resolver.objects.index_tables.get(resolver.relation(index)[0])
                if table is not None:
                    locks.add(table, STATEMENT_LOCKS["SELECT"], sub.action)
            continue
        locks.add(name, alter_subcommand_lock(sub.raw_type, sub.details), sub.action)
        if sub.raw_type == "AT_SetTableSpace":
            work = Work.REWRITE             # the index's files are copied; the table's are not
    return work
