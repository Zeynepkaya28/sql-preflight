"""Opt-in data checks on production (``--verify-data``): does the data allow the constraint?

The statistics-based checks in migration.py only say that a SET NOT NULL or a UNIQUE index
*probably* fails (pg_stats is a sample). With ``--verify-data`` the answer is counted on
production instead, before the statement would run:

* ``SET NOT NULL`` / ``ADD PRIMARY KEY``: rows where the column is NULL;
* ``ADD PRIMARY KEY`` / ``ADD UNIQUE`` / ``CREATE UNIQUE INDEX``: duplicated key values;
* ``ADD FOREIGN KEY`` (validated): child rows without a parent (MATCH SIMPLE: rows with a
  NULL key column are not checked, https://www.postgresql.org/docs/18/sql-createtable.html).

This is the second, explicit exception to "no row data is read from production": the queries
return **numbers only** (``count(*)``), never row values. They are built only from table and
column names that exist in the snapshot (production's own catalog), quoted as identifiers;
nothing of the analyzed SQL text is sent. They run on the read-only connection, each in its
own transaction with a short lock wait (``SET LOCAL lock_timeout``) and the given
``statement_timeout``; a check that cannot finish in time is reported as not verified.

Counting reads the whole table (or index): on large tables it costs I/O on production, which is
why it is off by default.

What it cannot verify: CHECK constraints and expression / partial unique indexes (that would
mean running expressions from the analyzed script on production), UNIQUE ... NULLS NOT
DISTINCT, and tables created or changed earlier in the same script (the count shows the data
as it is now; such results are reported as warnings, not errors).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import psycopg
from psycopg import sql

from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.metadata.models import Table
from preflight.parser.models import ParsedStatement, StatementCategory

_DATA_CHANGING = {"AT_AlterColumnType", "AT_AddColumn", "AT_DropColumn"}
_HARMLESS = {"SET", "RESET", "ANALYZE", "VACUUM", "LOCK", "EXPLAIN", "COMMENT", "SHOW"}


@dataclass
class _Check:
    kind: str                     # "nulls" | "duplicates" | "orphans"
    table: Table
    columns: list[str]
    what: str                     # e.g. "SET NOT NULL"
    parent: Table | None = None
    parent_columns: list[str] | None = None


class DataVerifier:
    """Called by the pipeline for every statement, in script order."""

    def __init__(self, conn: psycopg.Connection, statement_timeout_s: float = 30.0,
                 lock_timeout_ms: int = 200) -> None:
        self.conn = conn
        self.statement_timeout_s = statement_timeout_s
        self.lock_timeout_ms = lock_timeout_ms
        self._changed: dict[str, int] = {}     # table -> first statement of the script that changes it
        self.queries_run = 0
        self._opaque: int | None = None      # first DO / CALL / ... statement

    # ----------------------------------------------------------------- planning

    def __call__(self, stmt: ParsedStatement, resolver) -> list[Note]:
        notes: list[Note] = []
        for check in self._checks(stmt, resolver):
            notes.append(self._run(stmt, check))
        self._remember_changes(stmt, resolver)
        return notes

    def _remember_changes(self, stmt: ParsedStatement, resolver) -> None:
        """Statements that may change the data later checks count (so a violation found now may
        be fixed by the script itself): DML, data-changing ALTER TABLE, TRUNCATE, and opaque
        statements (DO, CALL, COPY ...) that could change any table."""
        cat = stmt.category
        ddl = stmt.ddl
        if cat is StatementCategory.DML:
            refs = list(stmt.tables_written)
        elif cat is StatementCategory.DDL and ddl is not None and ddl.target_table is not None and (
                ddl.operation.startswith("TRUNCATE")
                or any(s.raw_type in _DATA_CHANGING for s in ddl.subcommands)):
            refs = [ddl.target_table]
        elif cat in (StatementCategory.UTILITY, StatementCategory.OTHER) and stmt.statement_type not in _HARMLESS:
            self._opaque = self._opaque or stmt.index
            return
        else:
            return
        for ref in refs:
            self._changed.setdefault(resolver.qualified(ref), stmt.index)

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

        out: list[_Check] = []
        if ddl.operation == "CREATE INDEX" and ddl.options.get("unique") and not ddl.options.get("partial_predicate"):
            cols = known(ddl.options.get("columns"))
            if cols:
                out.append(_Check("duplicates", table, cols, "CREATE UNIQUE INDEX"))
        for sub in ddl.subcommands if ddl.operation.startswith("ALTER TABLE") else []:
            if sub.raw_type == "AT_SetNotNull" and known([sub.target]):
                out.append(_Check("nulls", table, [sub.target], "SET NOT NULL"))
            if sub.raw_type != "AT_AddConstraint" or sub.details.get("using_index"):
                continue
            ctype = sub.details.get("constraint_type")
            cols = known(sub.details.get("columns"))
            if ctype in {"PRIMARY", "UNIQUE"} and cols:
                if ctype == "PRIMARY":
                    out.append(_Check("nulls", table, cols, "PRIMARY KEY"))
                out.append(_Check("duplicates", table, cols, "PRIMARY KEY" if ctype == "PRIMARY" else "UNIQUE"))
            elif ctype == "FOREIGN" and cols and not sub.details.get("not_valid"):
                parent = resolver.table(sub.details.get("references") or "")
                if parent is None:
                    continue
                pcols = sub.details.get("referenced_columns") or next(
                    (list(i.columns) for i in parent.indexes if i.is_primary), None)
                if pcols and len(pcols) == len(cols) and all(c in {pc.name for pc in parent.columns} for c in pcols):
                    out.append(_Check("orphans", table, cols, "FOREIGN KEY", parent, list(pcols)))
        return out

    # ----------------------------------------------------------------- counting

    @staticmethod
    def _rel(t: Table) -> sql.Composable:
        return sql.SQL("{}.{}").format(sql.Identifier(t.schema), sql.Identifier(t.name))

    def _query(self, c: _Check) -> sql.Composable:
        cols = [sql.Identifier(x) for x in c.columns]
        not_null = sql.SQL(" AND ").join(sql.SQL("{} IS NOT NULL").format(x) for x in cols)
        if c.kind == "nulls":
            any_null = sql.SQL(" OR ").join(sql.SQL("{} IS NULL").format(x) for x in cols)
            return sql.SQL("SELECT count(*) FROM {} WHERE {}").format(self._rel(c.table), any_null)
        if c.kind == "duplicates":
            # number of key values that occur more than once (NULLs are distinct by default)
            return sql.SQL("SELECT count(*) FROM (SELECT 1 FROM {} WHERE {} GROUP BY {} HAVING count(*) > 1) d").format(
                self._rel(c.table), not_null, sql.SQL(", ").join(cols))
        match = sql.SQL(" AND ").join(
            sql.SQL("p.{} = c.{}").format(sql.Identifier(p), x) for p, x in zip(c.parent_columns, cols))
        child_not_null = sql.SQL(" AND ").join(sql.SQL("c.{} IS NOT NULL").format(x) for x in cols)
        return sql.SQL("SELECT count(*) FROM {} c WHERE {} AND NOT EXISTS (SELECT 1 FROM {} p WHERE {})").format(
            self._rel(c.table), child_not_null, self._rel(c.parent), match)

    def _run(self, stmt: ParsedStatement, c: _Check) -> Note:
        where = f"{c.table.qualified}({', '.join(c.columns)})"
        started = time.monotonic()
        try:
            with self.conn.transaction():
                self.conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(f"{self.lock_timeout_ms}ms")))
                self.conn.execute(sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(f"{int(self.statement_timeout_s * 1000)}ms")))
                count = int(self.conn.execute(self._query(c)).fetchone()[0])
            self.queries_run += 1
        except psycopg.Error as exc:
            reason = msg("zaman aşımı", "timed out") if isinstance(exc, psycopg.errors.QueryCanceled) else (
                msg("tablo meşgul (kilit beklenmedi)", "table busy (did not wait for the lock)")
                if isinstance(exc, psycopg.errors.LockNotAvailable) else str(exc).splitlines()[0])
            return Note("DATA_NOT_VERIFIED", msg(
                f"{c.what} için {where} canlıda sayılamadı: {reason}.",
                f"{where} could not be counted on production for {c.what}: {reason}."), Severity.WARNING)
        took = time.monotonic() - started
        if count == 0:
            what_tr = {"nulls": "NULL değer yok", "duplicates": "tekrar eden değer yok", "orphans": "ebeveyni olmayan satır yok"}[c.kind]
            what_en = {"nulls": "no NULLs", "duplicates": "no duplicate values", "orphans": "no rows without a parent"}[c.kind]
            return Note("DATA_VERIFIED", msg(
                f"Canlıda sayıldı: {where} için {what_tr}; {c.what} veri yüzünden hata vermez ({took:.1f} sn).",
                f"Counted on production: {where} has {what_en}; {c.what} will not fail because of the data ({took:.1f} s)."),
                Severity.INFO)
        found_tr = {"nulls": f"{count:,} satırda NULL", "duplicates": f"{count:,} değer birden çok kez",
                    "orphans": f"{count:,} satırın {c.parent.qualified if c.parent else ''} içinde karşılığı yok"}[c.kind]
        found_en = {"nulls": f"{count:,} row(s) are NULL", "duplicates": f"{count:,} value(s) occur more than once",
                    "orphans": f"{count:,} row(s) have no match in {c.parent.qualified if c.parent else ''}"}[c.kind]
        earlier = self._changed.get(c.table.qualified) or self._opaque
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
