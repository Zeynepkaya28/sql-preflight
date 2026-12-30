"""Opt-in data checks on production (``--verify-data``): does the data allow the constraint?

The statistics-based checks in migration.py only say that a SET NOT NULL or a UNIQUE index
*probably* fails (pg_stats is a sample). With ``--verify-data`` the answer is counted on
production instead, before the statement would run:

* ``SET NOT NULL`` / ``ADD PRIMARY KEY``: rows where the column is NULL;
* ``ADD PRIMARY KEY`` / ``ADD UNIQUE`` / ``CREATE UNIQUE INDEX``: duplicated key values. NULLs
  are distinct by default; with ``NULLS NOT DISTINCT`` they are equal, so rows with NULL keys are
  grouped too (https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARMS-UNIQUE);
* ``ADD FOREIGN KEY`` (validated): rows that violate it. ``MATCH SIMPLE`` (default): rows whose key
  columns are all non-NULL and have no parent; a row with any NULL key column is not checked.
  ``MATCH FULL``: additionally rows where some but not all key columns are NULL
  (https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARMS-REFERENCES);
* ``VALIDATE CONSTRAINT`` of a NOT VALID foreign key: the same, with the key from the snapshot;
* ``ADD CONSTRAINT name NOT NULL col`` (PostgreSQL 18): rows where the column is NULL.

``CREATE UNIQUE INDEX ... ON ONLY`` a partitioned table checks no data (``DATA_NO_CHECK``). EXCLUDE
constraints, constraint types not listed here and ALTER DOMAIN constraints are reported as
``DATA_NOT_VERIFIED``.

Traditional inheritance: a FOREIGN KEY, UNIQUE and PRIMARY KEY on a regular table cover its own rows
only, so they are counted with ONLY (see ``_only``); NOT NULL reaches the children.

This is the second, explicit exception to "no row data is read from production": the queries
return **numbers only** (``count(*)``), never row values. They are built only from table and
column names that exist in the snapshot (production's own catalog), quoted as identifiers;
nothing of the analyzed SQL text is sent. They run on the read-only connection, each in its
own transaction with a short lock wait (``SET LOCAL lock_timeout``) and the given
``statement_timeout``; a check that cannot finish in time is reported as not verified.

Counting reads the whole table (or index): on large tables it costs I/O on production, which is
why it is off by default. The same check is counted once per run, and the tables a run may read
are capped (``budget_mb``, the snapshot's table sizes); checks beyond the cap are reported as
not verified instead of run.

Never silent: a constraint this module cannot count (CHECK, expression or partial unique
indexes, columns it cannot find, MATCH PARTIAL) gets a ``DATA_NOT_VERIFIED`` note instead of
an answer. Running CHECK expressions would mean running expressions from the analyzed script on
production. Unique indexes with a per-column COLLATE or operator class are not counted either:
their equality may differ from the column's own, which GROUP BY uses.

The count describes the data at the moment of counting, nothing later. If the script changes
the counted data first (DML or TRUNCATE on the table or, for a foreign key, on the parent, FK
cascades and TRUNCATE ... CASCADE included; data-changing ALTER TABLE; ATTACH / DETACH PARTITION
and INHERIT / NO INHERIT, which add rows to the parent or take them away; a write to a table with a trigger or rule, triggers created or
enabled by the script included; a call of a VOLATILE user function, or one whose volatility is
unknown, in any statement, SELECT included; SET session_replication_role, which changes the
triggers that fire; DO / CALL ...), a violation found now is only a warning and a clean count is
"not verified": today's data is not the data the statement will see. A column whose type the
same ALTER TABLE changes is not counted either: the type change runs before the constraint.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace

import psycopg
from pglast import ast, parse_sql
from psycopg import sql

from preflight.analyzers import functions as fn
from preflight.analyzers.changes import tables_changed
from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.metadata.models import Table
from preflight.parser.models import ParsedStatement, StatementCategory, TableRef

_DATA_CHANGING = {"AT_AlterColumnType", "AT_AddColumn", "AT_DropColumn"}
# ALTER TABLE subcommands that change the rows a parent table holds (target = the parent, or the
# parent named in the subcommand)
_PARTITION_CMDS = {"AT_AttachPartition", "AT_DetachPartition", "AT_DetachPartitionFinalize"}
_INHERIT_CMDS = {"AT_AddInherit", "AT_DropInherit"}
# ALTER TABLE subcommands that make a trigger fire (snapshot shows it disabled, or it is new)
_ENABLE_TRIGGER = {"AT_EnableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig", "AT_EnableTrigAll",
                   "AT_EnableTrigUser"}
_HARMLESS = {"SET", "RESET", "ANALYZE", "VACUUM", "LOCK", "EXPLAIN", "COMMENT", "SHOW"}


def _writes_elsewhere(table: Table) -> bool:
    """A trigger that fires in a normal session (enabled O / A; D is disabled, R fires only with
    session_replication_role = replica) or a non-SELECT rule: either can write to any table.
    https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-DESC-DISABLE-ENABLE-TRIGGER"""
    return any(t.enabled in {"O", "A"} for t in table.triggers) or \
        any((r.event or "").upper() != "SELECT" for r in table.rules)


@dataclass
class _Check:
    kind: str                     # "nulls" | "duplicates" | "orphans"
    table: Table
    columns: list[str]
    what: str                     # e.g. "SET NOT NULL"
    parent: Table | None = None
    parent_columns: list[str] | None = None
    match_full: bool = False          # FOREIGN KEY ... MATCH FULL
    nulls_not_distinct: bool = False  # UNIQUE NULLS NOT DISTINCT
    unsupported: str | None = None    # why it cannot be counted (reported, not run)
    no_check: str | None = None       # why the statement checks no data (reported as INFO, not run)
    # count the table's own rows only (FROM ONLY), not those of its inheritance children: see _only
    only: bool = False

    @property
    def key(self) -> tuple:
        return (self.kind, self.table.qualified, tuple(self.columns),
                self.parent.qualified if self.parent else None, tuple(self.parent_columns or ()),
                self.match_full, self.nulls_not_distinct, self.only)


def _only(table: Table) -> bool:
    """Whether a constraint on ``table`` covers only the table's own rows. On a regular table
    (traditional inheritance) a UNIQUE / PRIMARY KEY index and a FOREIGN KEY belong to the table
    alone: PostgreSQL's FK check reads the referenced table with ONLY and validates only the
    referencing table's own rows (ri_triggers.c), and a key value repeated in a child table is no
    duplicate. A partitioned table's constraint covers its partitions. Measured on PostgreSQL 18;
    https://www.postgresql.org/docs/18/ddl-inherit.html#DDL-INHERIT-CAVEATS"""
    return table.kind != "p"


class DataVerifier:
    """Called by the pipeline for every statement, in script order."""

    def __init__(self, conn: psycopg.Connection, statement_timeout_s: float = 30.0,
                 lock_timeout_ms: int = 200, budget_mb: float | None = 10_240) -> None:
        self.conn = conn
        self.budget_mb = budget_mb             # None: no cap
        self.read_mb = 0.0
        self._done: dict[tuple, tuple[int, float]] = {}   # check -> (count, seconds), counted once per run
        self.statement_timeout_s = statement_timeout_s
        self.lock_timeout_ms = lock_timeout_ms
        self._changed: dict[str, int] = {}     # table -> first statement of the script that changes it
        self.queries_run = 0
        self._opaque: int | None = None      # first DO / CALL / ... statement
        self._script_triggers: set[str] = set()   # tables that get a trigger created / enabled by the script
        self._redefined: set[str] = set()         # functions created or replaced by the script

    # ----------------------------------------------------------------- planning

    def __call__(self, stmt: ParsedStatement, resolver) -> list[Note]:
        notes: list[Note] = self._domain_notes(stmt)
        for check in self._checks(stmt, resolver):
            renamed = [t.qualified for t in (check.table, check.parent) if t is not None and resolver.on_production(t.qualified) != t.qualified]
            if renamed and not check.no_check and not check.unsupported:       # production has it under another name, or another one under this
                check = replace(check, unsupported=msg(f"{renamed[0]} betikte ad değiştirdi", f"the script renamed {renamed[0]}"))
            notes.append(self._run(stmt, check))
        self._remember_changes(stmt, resolver)
        return notes

    def _remember_changes(self, stmt: ParsedStatement, resolver) -> None:
        """Statements that may change the data later checks count (so a violation found now may
        be fixed by the script itself): DML and TRUNCATE with the tables their FK cascades and
        TRUNCATE ... CASCADE reach (changes.tables_changed), data-changing ALTER TABLE, and opaque
        statements (DO, CALL, COPY ...) that could change any table. A trigger or rule on a
        changed table may write anywhere: it counts as opaque too, as do triggers the script creates
        or enables, calls of VOLATILE user functions and SET session_replication_role."""
        cat = stmt.category
        ddl = stmt.ddl

        def opaque() -> None:
            self._opaque = self._opaque or stmt.index

        if cat in (StatementCategory.UTILITY, StatementCategory.OTHER) and stmt.statement_type not in _HARMLESS:
            opaque()
            return
        # replica: ORIGIN triggers stop, REPLICA ones fire; the snapshot's trigger states no longer
        # say what fires. https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-SESSION-REPLICATION-ROLE
        if stmt.statement_type == "SET" and ddl is not None and (ddl.object_name or "").lower() == "session_replication_role":
            opaque()
        # a VOLATILE user function can write anywhere, whatever statement calls it (SELECT fn())
        if fn.may_write(stmt.functions_called, resolver, self._redefined):
            opaque()
        if stmt.statement_type in {"CREATE FUNCTION", "CREATE PROCEDURE"}:
            name = fn.created_function(stmt.sql)
            if name:
                self._redefined.add(fn.split_name(name)[1])
        changed = set(tables_changed(stmt, resolver))
        if cat is StatementCategory.DML:
            changed |= {resolver.qualified(ref) for ref in stmt.tables_written}
        if cat is StatementCategory.DDL and ddl is not None and ddl.target_table is not None:
            target = resolver.qualified(ddl.target_table)
            subs = ddl.subcommands if ddl.operation.startswith("ALTER TABLE") else []
            if any(s.raw_type in _DATA_CHANGING for s in subs):
                changed.add(target)
            # ATTACH PARTITION / INHERIT add the child's rows to the parent and its ancestors;
            # DETACH PARTITION (CONCURRENTLY, FINALIZE) / NO INHERIT take them away: counted now,
            # the parent still has them, so a violation found there may be gone (measured on PG18)
            for s in subs:
                parent = target if s.raw_type in _PARTITION_CMDS else (
                    s.details.get("definition") if s.raw_type in _INHERIT_CMDS else None)
                seen: set[str] = set()
                while parent and parent not in seen:
                    seen.add(parent)
                    p = resolver.table(parent)
                    parent_name = p.qualified if p is not None else resolver.qualified(TableRef.parse(parent))
                    changed.add(parent_name)
                    parent = p.parent if p is not None else None
            if ddl.operation == "CREATE TRIGGER" or any(s.raw_type in _ENABLE_TRIGGER for s in subs):
                self._script_triggers.add(target)
        for name in changed:
            self._changed.setdefault(name, stmt.index)
            table = resolver.table(name)
            if (table is not None and _writes_elsewhere(table)) or name in self._script_triggers:
                opaque()

    def _checks(self, stmt: ParsedStatement, resolver) -> list[_Check]:
        ddl = stmt.ddl
        if ddl is None or ddl.target_table is None or resolver.is_created_in_script(ddl.target_table):
            return []
        table = resolver.table(ddl.target_table)
        if table is None:
            return []
        columns = {c.name for c in table.columns}

        def known(cols) -> list[str] | None:
            cols = list(cols or [])
            return cols if cols and all(c in columns for c in cols) else None

        def unsupported(what: str, tr: str, en: str) -> _Check:
            return _Check("unsupported", table, [], what, unsupported=msg(tr, en))

        out: list[_Check] = []
        if ddl.operation == "CREATE INDEX" and ddl.options.get("unique"):
            cols = known(ddl.options.get("columns"))
            if table.kind == "p" and ddl.target_table.only:
                # ON ONLY: the index is created in the catalog only, invalid, and reads no rows; each
                # partition's index (CREATE UNIQUE INDEX CONCURRENTLY, then ALTER INDEX ... ATTACH
                # PARTITION) checks the data. Measured on PostgreSQL 18 with a value repeated across
                # partitions: the statement succeeds. https://www.postgresql.org/docs/18/sql-createindex.html
                out.append(_Check("info", table, [], "CREATE UNIQUE INDEX ON ONLY", no_check=msg(
                    "ON ONLY indeks veri kontrol etmez (geçersiz olarak oluşur); kontrol her bölümün indeksi "
                    "oluşturulurken yapılır",
                    "an ON ONLY index checks no data (it is created invalid); each partition's index checks it "
                    "when it is built")))
            elif ddl.options.get("partial_predicate"):
                out.append(unsupported("CREATE UNIQUE INDEX", "kısmi (WHERE) unique indeks sayılmaz",
                                       "a partial (WHERE) unique index is not counted"))
            elif not cols:
                out.append(unsupported("CREATE UNIQUE INDEX", "ifade içeren ya da bilinmeyen kolonlu unique indeks sayılmaz",
                                       "a unique index on expressions or unknown columns is not counted"))
            elif ddl.options.get("custom_equality"):
                # the index compares with its own collation / operator class, GROUP BY would use
                # the column's; the counts could differ
                out.append(unsupported("CREATE UNIQUE INDEX", "indeks kolonlarında COLLATE ya da operatör sınıfı var; "
                                       "eşitlik kolonun kendisinden farklı olabilir",
                                       "the index columns have a COLLATE or operator class; equality may differ "
                                       "from the column's own"))
            else:
                out.append(_Check("duplicates", table, cols, "CREATE UNIQUE INDEX",
                                  nulls_not_distinct=bool(ddl.options.get("nulls_not_distinct")), only=_only(table)))
        for sub in ddl.subcommands if ddl.operation.startswith("ALTER TABLE") else []:
            if sub.raw_type == "AT_SetNotNull":
                # SET NOT NULL recurses to inheritance children; ALTER TABLE ONLY sets it on the
                # parent alone and does not look at the children's rows (measured on PostgreSQL 18)
                out.append(_Check("nulls", table, [sub.target], "SET NOT NULL",
                                  only=bool(ddl.target_table.only) and table.kind != "p") if known([sub.target]) else
                           unsupported("SET NOT NULL", f"{sub.target} kolonu snapshot'ta yok", f"column {sub.target} is not in the snapshot"))
            if sub.raw_type == "AT_ValidateConstraint":
                out.extend(self._validate(table, sub.target, resolver, unsupported))
                continue
            if sub.raw_type != "AT_AddConstraint":
                continue
            if sub.details.get("using_index"):
                # PRIMARY KEY USING INDEX sets NOT NULL on the index's key columns (not on INCLUDE
                # columns) and fails on a NULL; the index already rules out duplicates. UNIQUE USING
                # INDEX needs no check. Measured on PostgreSQL 18;
                # https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-DESC-ADD-TABLE-CONSTRAINT-USING-INDEX
                if sub.details.get("constraint_type") == "PRIMARY":
                    out.extend(self._pk_using_index(table, sub.details["using_index"], unsupported))
                continue
            ctype = sub.details.get("constraint_type")
            cols = known(sub.details.get("columns"))
            if ctype == "NOTNULL":
                # PostgreSQL 18: ADD CONSTRAINT name NOT NULL col checks the data like SET NOT NULL
                # (NOT VALID: no check). It reaches the inheritance children; unlike SET NOT NULL,
                # ALTER TABLE ONLY fails whatever the data while a child lacks the constraint, so the
                # children are always counted (measured on PostgreSQL 18).
                # https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-DESC-ADD-TABLE-CONSTRAINT
                if sub.details.get("not_valid"):
                    continue
                out.append(_Check("nulls", table, cols, "ADD CONSTRAINT NOT NULL") if cols else
                           unsupported("ADD CONSTRAINT NOT NULL", "kolon snapshot'ta yok", "the column is not in the snapshot"))
                continue
            if ctype == "EXCLUSION":
                out.append(unsupported("EXCLUDE", "EXCLUDE kısıtları canlıda sayılmaz (operatörleri analiz edilen "
                                       "SQL'den gelir); PostgreSQL mevcut satırları kontrol eder, çakışma varsa hata verir",
                                       "EXCLUDE constraints are not counted on production (their operators come "
                                       "from the analyzed SQL); PostgreSQL checks the existing rows and fails on a "
                                       "conflict"))
                continue
            if ctype not in {"PRIMARY", "UNIQUE", "FOREIGN", "CHECK"}:
                if not sub.details.get("not_valid"):
                    out.append(unsupported(f"ADD CONSTRAINT ({ctype})", f"{ctype} türü kısıtlar sayılmaz",
                                           f"constraints of type {ctype} are not counted"))
                continue
            if ctype in {"PRIMARY", "UNIQUE"}:
                what = "PRIMARY KEY" if ctype == "PRIMARY" else "UNIQUE"
                if not cols:
                    out.append(unsupported(what, "kolonlar snapshot'ta bulunamadı", "the columns are not in the snapshot"))
                    continue
                if ctype == "PRIMARY":
                    out.append(_Check("nulls", table, cols, what))
                # the PRIMARY KEY's NOT NULL reaches the inheritance children (counted on all rows),
                # its uniqueness does not (counted on the table's own rows)
                out.append(_Check("duplicates", table, cols, what,
                                  nulls_not_distinct=ctype == "UNIQUE" and bool(sub.details.get("nulls_not_distinct")),
                                  only=_only(table)))
            elif ctype == "FOREIGN" and not sub.details.get("not_valid"):
                match = sub.details.get("match") or "SIMPLE"
                parent = resolver.table(sub.details.get("references") or "")
                pcols = None
                if parent is not None:
                    pcols = sub.details.get("referenced_columns") or next(
                        (i.key_columns for i in parent.indexes if i.is_primary), None)
                ok = (cols and parent is not None and pcols and len(pcols) == len(cols)
                      and all(c in {pc.name for pc in parent.columns} for c in pcols))
                if match not in {"SIMPLE", "FULL"}:
                    out.append(unsupported("FOREIGN KEY", f"MATCH {match} sayılmaz", f"MATCH {match} is not counted"))
                elif not ok:
                    out.append(unsupported("FOREIGN KEY", "kolonlar ya da ebeveyn tablo snapshot'ta bulunamadı",
                                           "the columns or the parent table are not in the snapshot"))
                else:
                    out.append(_Check("orphans", table, cols, "FOREIGN KEY", parent, list(pcols),
                                      match_full=match == "FULL", only=_only(table)))
            elif ctype == "CHECK" and not sub.details.get("not_valid"):
                out.append(unsupported("CHECK", "CHECK ifadeleri canlıda çalıştırılmaz (analiz edilen SQL'den gelir)",
                                       "CHECK expressions are not run on production (they come from the analyzed SQL)"))
        # ALTER TABLE runs its subcommands in passes, not in written order: a column type change
        # is applied before any constraint is added, so ADD UNIQUE (x), ALTER x TYPE int checks
        # the converted values (numeric 1.2 and 1.4 both become 1: measured on PostgreSQL 18).
        # Today's values of a retyped column say nothing; USING or not, the cast may merge them.
        retyped = {s.target for s in ddl.subcommands if s.raw_type == "AT_AlterColumnType"} \
            if ddl.operation.startswith("ALTER TABLE") else set()
        if retyped:
            def touches(c: _Check) -> list[str]:
                cols = set(c.columns) | (set(c.parent_columns or ()) if c.parent is table else set())
                return sorted(cols & retyped)
            out = [unsupported(c.what, f"aynı ALTER TABLE {', '.join(touches(c))} kolonunun tipini değiştiriyor; "
                               "tip değişikliği kısıttan önce uygulanır ve değerleri değiştirebilir (ör. numeric → "
                               "integer yuvarlar)",
                               f"the same ALTER TABLE changes the type of {', '.join(touches(c))}; the type change "
                               "is applied before the constraint and can change the values (e.g. numeric -> integer "
                               "rounds)")
                   if not c.unsupported and not c.no_check and touches(c) else c for c in out]
        return out

    @staticmethod
    def _domain_notes(stmt: ParsedStatement) -> list[Note]:
        """ALTER DOMAIN ... ADD CONSTRAINT (not NOT VALID), VALIDATE CONSTRAINT and SET NOT NULL check
        every row of every column of the domain and fail on a violation (measured on PostgreSQL 18).
        Not counted: the CHECK expression comes from the analyzed SQL, and the snapshot does not say
        which columns use the domain. https://www.postgresql.org/docs/18/sql-alterdomain.html"""
        if stmt.statement_type != "ALTER DOMAIN":
            return []
        try:
            node = parse_sql(stmt.sql)[0].stmt
        except Exception:      # the statement was parsed before; a failure here is not expected
            node = None
        if not isinstance(node, ast.AlterDomainStmt):
            return []
        name = ".".join(getattr(n, "sval", "?") for n in node.typeName or ())
        if node.subtype == "C" and node.def_ is not None and not node.def_.skip_validation:
            what = "ADD CONSTRAINT"
        elif node.subtype == "V":
            what = f"VALIDATE CONSTRAINT {node.name}"
        elif node.subtype == "O":
            what = "SET NOT NULL"
        else:
            return []
        return [Note("DATA_NOT_VERIFIED", msg(
            f"ALTER DOMAIN {name} {what} canlıda doğrulanmadı: domain kısıtları sayılmaz. İfade domain'i kullanan "
            "bütün kolonların bütün satırlarını kontrol eder, ihlal varsa hata verir.",
            f"ALTER DOMAIN {name} {what} was not verified on production: domain constraints are not counted. The "
            "statement checks every row of every column that uses the domain and fails on a violation."),
            Severity.WARNING)]

    @staticmethod
    def _validate(table: Table, name: str | None, resolver, unsupported) -> list[_Check]:
        """VALIDATE CONSTRAINT: a NOT VALID foreign key from the snapshot is counted like ADD FOREIGN
        KEY, with its columns, referenced table and MATCH type from production's catalog. Other
        constraints (CHECK, NOT NULL NOT VALID) and constraints the snapshot does not have (added
        earlier in the script) get a note. VALIDATE itself takes only a SHARE UPDATE EXCLUSIVE lock
        and fails safely; the count says in advance whether it will.
        https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-DESC-VALIDATE-CONSTRAINT"""
        what = "VALIDATE CONSTRAINT"
        fk = next((f for f in resolver.foreign_keys_from(table) if f.name == name), None)
        if fk is not None:
            if fk.validated:
                return []      # already valid: VALIDATE does nothing
            parent = resolver.table(f"{fk.ref_schema}.{fk.ref_table}")
            columns = {c.name for c in table.columns}
            if parent is None or not fk.columns or not all(c in columns for c in fk.columns) \
                    or not all(c in {pc.name for pc in parent.columns} for c in fk.ref_columns):
                return [unsupported(what, f"{name} kısıtının kolonları ya da ebeveyn tablosu snapshot'ta bulunamadı",
                                    f"the columns or the parent table of {name} are not in the snapshot")]
            match = re.search(r"\bMATCH (FULL|PARTIAL)\b", fk.definition or "")
            if match and match.group(1) == "PARTIAL":
                return [unsupported(what, "MATCH PARTIAL sayılmaz", "MATCH PARTIAL is not counted")]
            return [_Check("orphans", table, list(fk.columns), f"{what} {name}", parent, list(fk.ref_columns),
                           match_full=bool(match), only=_only(table))]
        con = next((c for c in table.constraints if c.name == name), None)
        if con is None:
            return [unsupported(what, f"{name} kısıtı snapshot'ta yok (script'te daha önce mi ekleniyor?)",
                                f"constraint {name} is not in the snapshot (is it added earlier in the script?)")]
        if con.validated:
            return []
        if con.type == "n":
            # PostgreSQL 18: ADD CONSTRAINT nn NOT NULL col NOT VALID, then VALIDATE CONSTRAINT nn.
            # The column is in the definition ('NOT NULL "Odd col" NOT VALID'). VALIDATE checks the
            # inheritance children too; with ONLY it fails while a child's copy is not valid, so
            # the children are always counted (measured on PostgreSQL 18).
            column = _not_null_column(con.definition)
            if column is None or column not in {c.name for c in table.columns}:
                return [unsupported(f"{what} {name}", "NOT NULL kısıtının kolonu snapshot'ta bulunamadı",
                                    "the column of the NOT NULL constraint is not in the snapshot")]
            return [_Check("nulls", table, [column], f"{what} {name}")]
        kind = {"c": "CHECK"}.get(con.type, con.type)
        return [unsupported(f"{what} {name}", f"{kind} kısıtı için VALIDATE sayılmaz",
                            f"VALIDATE of a {kind} constraint is not counted")]

    @staticmethod
    def _pk_using_index(table: Table, index_name: str, unsupported) -> list[_Check]:
        what = "PRIMARY KEY USING INDEX"
        idx = next((i for i in table.indexes if i.name == index_name), None)
        if idx is None:
            return [unsupported(what, f"{index_name} indeksi snapshot'ta yok", f"index {index_name} is not in the snapshot")]
        keys = idx.key_columns
        if keys is None or None in keys:
            return [unsupported(what, f"{index_name} indeksinin anahtar kolonları bilinmiyor",
                                f"the key columns of index {index_name} are unknown")]
        cols = {c.name: c for c in table.columns}
        nullable = [k for k in keys if k in cols and not cols[k].not_null]
        return [_Check("nulls", table, nullable, what)] if nullable else []

    # ----------------------------------------------------------------- counting

    @staticmethod
    def _rel(t: Table, only: bool = False) -> sql.Composable:
        return sql.SQL("{}{}.{}").format(sql.SQL("ONLY " if only else ""), sql.Identifier(t.schema),
                                         sql.Identifier(t.name))

    def _query(self, c: _Check) -> sql.Composable:
        cols = [sql.Identifier(x) for x in c.columns]
        not_null = sql.SQL(" AND ").join(sql.SQL("{} IS NOT NULL").format(x) for x in cols)
        if c.kind == "nulls":
            any_null = sql.SQL(" OR ").join(sql.SQL("{} IS NULL").format(x) for x in cols)
            return sql.SQL("SELECT count(*) FROM {} WHERE {}").format(self._rel(c.table, c.only), any_null)
        if c.kind == "duplicates":
            # number of key values that occur more than once. NULLs are distinct by default, so rows
            # with a NULL key column cannot conflict; with NULLS NOT DISTINCT they are equal, and
            # GROUP BY also treats NULLs as equal, so every row is grouped.
            where = sql.SQL("") if c.nulls_not_distinct else sql.SQL(" WHERE {}").format(not_null)
            return sql.SQL("SELECT count(*) FROM (SELECT 1 FROM {}{} GROUP BY {} HAVING count(*) > 1) d").format(
                self._rel(c.table, c.only), where, sql.SQL(", ").join(cols))
        match = sql.SQL(" AND ").join(
            sql.SQL("p.{} = c.{}").format(sql.Identifier(p), x) for p, x in zip(c.parent_columns, cols))
        child_not_null = sql.SQL(" AND ").join(sql.SQL("c.{} IS NOT NULL").format(x) for x in cols)
        orphans = sql.SQL("({} AND NOT EXISTS (SELECT 1 FROM {} p WHERE {}))").format(
            child_not_null, self._rel(c.parent, _only(c.parent)), match)
        if c.match_full and len(cols) > 1:
            # MATCH FULL: some but not all key columns NULL is a violation too
            child_any_null = sql.SQL(" OR ").join(sql.SQL("c.{} IS NULL").format(x) for x in cols)
            orphans = sql.SQL("({} OR (({}) AND NOT ({})))").format(
                orphans, child_any_null,
                sql.SQL(" AND ").join(sql.SQL("c.{} IS NULL").format(x) for x in cols))
        return sql.SQL("SELECT count(*) FROM {} c WHERE {}").format(self._rel(c.table, c.only), orphans)

    def _size_mb(self, c: _Check) -> float | None:
        """MB the count reads, or None when a table's size is unknown (a partitioned table whose
        partition was locked during the snapshot has no size; its relpages is 0, not its size)."""
        def mb(t: Table | None) -> float | None:
            if t is None:
                return 0.0
            size = t.total_size_bytes or t.size_bytes
            if size is None:
                if t.kind == "p":
                    return None
                size = max(t.relpages, 0) * 8192
            return size / (1 << 20)
        sizes = [mb(c.table), mb(c.parent)]
        return None if None in sizes else sum(sizes)

    def _run(self, stmt: ParsedStatement, c: _Check) -> Note:
        where = f"{c.table.qualified}({', '.join(c.columns)})"
        if c.no_check:
            return Note("DATA_NO_CHECK", msg(f"{c.what} ({c.table.qualified}): {c.no_check}.",
                                             f"{c.what} ({c.table.qualified}): {c.no_check}."), Severity.INFO)
        if c.unsupported:
            return Note("DATA_NOT_VERIFIED", msg(
                f"{c.what} ({c.table.qualified}) canlıda doğrulanmadı: {c.unsupported}.",
                f"{c.what} ({c.table.qualified}) was not verified on production: {c.unsupported}."), Severity.WARNING)
        if c.key in self._done:
            count, took = self._done[c.key]
            return self._result(c, where, count, took)
        size = self._size_mb(c)
        if size is None and self.budget_mb is not None:
            return Note("DATA_NOT_VERIFIED", msg(
                f"{c.what} için {where} sayılmadı: tablonun boyutu bilinmiyor (snapshot sırasında bir bölüm "
                "kilitliydi), okunacak boyut sınırı (--verify-max-mb) uygulanamaz.",
                f"{where} was not counted for {c.what}: the table's size is unknown (a partition was locked "
                "during the snapshot), so the read limit (--verify-max-mb) cannot be applied."), Severity.WARNING)
        size = size or 0.0
        if self.budget_mb is not None and self.read_mb + size > self.budget_mb:
            return Note("DATA_NOT_VERIFIED", msg(
                f"{c.what} için {where} sayılmadı: bu çalıştırmada okunacak toplam boyut sınırı "
                f"({self.budget_mb:,.0f} MB, --verify-max-mb) aşılırdı ({size:,.0f} MB).",
                f"{where} was not counted for {c.what}: it would exceed the total size this run may read "
                f"({self.budget_mb:,.0f} MB, --verify-max-mb; this check: {size:,.0f} MB)."), Severity.WARNING)
        # charged before the query: a count that times out has still read up to this much
        self.read_mb += size
        started = time.monotonic()
        try:
            with self.conn.transaction():
                self.conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(f"{self.lock_timeout_ms}ms")))
                self.conn.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(f"{int(self.statement_timeout_s * 1000)}ms")))
                # a row-level security policy would hide rows from the count without an error;
                # with row_security off the query fails instead (unless the role bypasses RLS)
                # https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-ROW-SECURITY
                self.conn.execute("SET LOCAL row_security = off")
                count = int(self.conn.execute(self._query(c)).fetchone()[0])
            self.queries_run += 1
        except psycopg.Error as exc:
            reason = msg("zaman aşımı", "timed out") if isinstance(exc, psycopg.errors.QueryCanceled) else (
                msg("tablo meşgul (kilit beklenmedi)", "table busy (did not wait for the lock)")
                if isinstance(exc, psycopg.errors.LockNotAvailable) else (
                    msg("tabloda row-level security politikası var ve okuyan rol onu aşamıyor (sahibi değil, "
                        "BYPASSRLS yok); satırların bir kısmı görünmezdi",
                        "the table has a row-level security policy the reading role does not bypass (not the "
                        "owner, no BYPASSRLS); some rows would be hidden")
                    if _rls_error(exc) else str(exc).splitlines()[0]))
            return Note("DATA_NOT_VERIFIED", msg(
                f"{c.what} için {where} canlıda sayılamadı: {reason}.",
                f"{where} could not be counted on production for {c.what}: {reason}."), Severity.WARNING)
        took = time.monotonic() - started
        self._done[c.key] = (count, took)
        return self._result(c, where, count, took)

    def _earlier_change(self, c: _Check) -> int | None:
        """First earlier statement of the script that may change the counted data (the table, the
        parent table of a foreign key, or an opaque DO / CALL ...)."""
        found = [i for i in (self._changed.get(c.table.qualified),
                             self._changed.get(c.parent.qualified) if c.parent else None, self._opaque) if i]
        return min(found) if found else None

    def _result(self, c: _Check, where: str, count: int, took: float) -> Note:
        earlier = self._earlier_change(c)
        at = time.strftime("%H:%M:%S UTC", time.gmtime())
        if count == 0:
            what_tr = {"nulls": "NULL değer yok", "duplicates": "tekrar eden değer yok", "orphans": "ebeveyni olmayan satır yok"}[c.kind]
            what_en = {"nulls": "no NULLs", "duplicates": "no duplicate values", "orphans": "no rows without a parent"}[c.kind]
            if earlier is not None:
                # today's data is clean, but the script changes it before this statement:
                # the count says nothing about the data the statement will see
                return Note("DATA_NOT_VERIFIED", msg(
                    f"Canlıda şu an {where} için {what_tr}, ama script bu veriyi daha önce (#{earlier}) değiştiriyor; "
                    f"{c.what} anındaki veri doğrulanamaz.",
                    f"On production {where} has {what_en} now, but the script changes this data earlier (#{earlier}); "
                    f"the data {c.what} will see cannot be verified."), Severity.WARNING)
            return Note("DATA_VERIFIED", msg(
                f"Canlıda sayıldı ({at}): {where} için {what_tr}; bu veriyle {c.what} veri yüzünden hata vermez "
                f"({took:.1f} sn). Sayımdan sonra veri değişebilir; migration'ı çalıştırmadan hemen önce yeniden "
                "kontrol edin.",
                f"Counted on production ({at}): {where} has {what_en}; with this data {c.what} will not fail because "
                f"of the data ({took:.1f} s). The data can change after the count; check again right before running "
                "the migration."),
                Severity.INFO)
        found_tr = {"nulls": f"{count:,} satırda NULL", "duplicates": f"{count:,} değer birden çok kez",
                    "orphans": f"{count:,} satır kısıtı ihlal ediyor ({c.parent.qualified if c.parent else ''} içinde karşılığı yok"
                    + (" ya da anahtarı kısmen NULL, MATCH FULL" if c.match_full else "") + ")"}[c.kind]
        found_en = {"nulls": f"{count:,} row(s) are NULL", "duplicates": f"{count:,} value(s) occur more than once",
                    "orphans": f"{count:,} row(s) violate it (no match in {c.parent.qualified if c.parent else ''}"
                    + (" or a partly NULL key, MATCH FULL" if c.match_full else "") + ")"}[c.kind]
        if earlier is not None:
            return Note("DATA_VIOLATES_NOW", msg(
                f"Canlıda sayıldı: {where} için {found_tr}. Script'te daha önce (#{earlier}) bu tablo değişiyor; "
                f"o değişiklik bunu düzeltmiyorsa {c.what} hata verir.",
                f"Counted on production: {where}: {found_en}. The script changes this table earlier (#{earlier}); "
                f"unless that change fixes it, {c.what} fails."), Severity.WARNING)
        return Note("DATA_VIOLATES", msg(
            f"Canlıda sayıldı: {where} için {found_tr}; {c.what} hata verir.",
            f"Counted on production: {where}: {found_en}; {c.what} fails."), Severity.ERROR)


__all__ = ["DataVerifier"]


_NOT_NULL_DEF = re.compile(r'^NOT NULL ("(?:[^"]|"")+"|[^\s"]+)')


def _not_null_column(definition: str | None) -> str | None:
    """The column of a NOT NULL constraint from pg_get_constraintdef ('NOT NULL col [NOT VALID]',
    a quoted identifier when needed); None when the definition is unknown or not of that form."""
    m = _NOT_NULL_DEF.match(definition or "")
    if m is None:
        return None
    ident = m.group(1)
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


def _rls_error(exc: Exception) -> bool:
    """'query would be affected by row-level security policy' (42501, row_security = off)."""
    return getattr(exc, "sqlstate", None) == "42501" and "row-level security" in str(exc)
