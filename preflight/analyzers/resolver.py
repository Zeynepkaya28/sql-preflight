"""Resolve table references from SQL text against a metadata snapshot."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from preflight.analyzers.lock_catalog import Work
from preflight.metadata.models import Column, Constraint, ForeignKey, Index, Snapshot, Table
from preflight.parser.models import TableRef


def parse_search_path(value: str | None, current_user: str | None) -> list[str]:
    schemas: list[str] = []
    for part in (value or "").split(","):
        name = part.strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        if name == "$user":
            name = current_user or ""
        if name and name not in schemas:
            schemas.append(name)
    return schemas


def _mentions(text: str, column: str) -> bool:
    """Whether SQL text written by PostgreSQL (pg_get_indexdef, pg_get_constraintdef) names the column. A word
    in a string constant matches too: the cautious side."""
    quoted = '"' + column.replace('"', '""') + '"'
    return quoted in text or re.search(rf'(?<![\w"]){re.escape(column)}(?![\w"])', text) is not None


def _collation_parts(name: str | None) -> list[str]:
    if not name:
        return ["pg_catalog", "default"]
    return [q.replace('""', '"') if q else bare for q, bare in re.findall(r'"((?:[^"]|"")*)"|([^".]+)', name)]


def _same_collation(old: str | None, new: str | None) -> bool:
    """``old``: Column.collation; ``new``: the statement's COLLATE. Without COLLATE the column gets the new type's
    default collation, whatever it had ("if omitted, the collation is the default for the new column type",
    https://www.postgresql.org/docs/18/sql-altertable.html). An unqualified name is only taken for one in
    pg_catalog, which search_path looks at first."""
    a, b = _collation_parts(old), _collation_parts(new)
    return a == (b if len(b) > 1 else ["pg_catalog", *b])


@dataclass
class TypeChange:
    """What ALTER COLUMN TYPE does besides the table's rows, when it keeps those."""

    column: Column
    new_collation: str | None
    collation_changes: bool
    rebuilt: list[Index] = field(default_factory=list)
    rechecked: list[Constraint] = field(default_factory=list)

    @property
    def work(self) -> Work:
        return Work.INDEX_BUILD if self.rebuilt else Work.SCAN if self.rechecked else Work.METADATA


class Resolver:
    """Maps unqualified names to snapshot tables following ``search_path``.

    Tables created earlier in the analyzed script are remembered so that later
    references to them are recognised instead of being reported as missing.
    """

    def __init__(self, snapshot: Snapshot, search_path: list[str] | None = None) -> None:
        self.snapshot = snapshot
        if search_path is None:
            setting = snapshot.settings.get("search_path", {}).get("setting")
            search_path = parse_search_path(setting or '"$user", public', snapshot.server.current_user)
        self.search_path = search_path
        self._by_qualified = {t.qualified: t for t in snapshot.tables}
        self._by_name: dict[str, list[Table]] = {}
        for t in snapshot.tables:
            self._by_name.setdefault(t.name, []).append(t)
        self.created_in_script: set[str] = set()
        # tables whose columns an earlier statement changed (type, add, drop, rename) or that it
        # dropped: the snapshot's column types no longer describe them
        self.reshaped_in_script: set[str] = set()
        # tables the script writes rows into; for one it also created, the size is not known
        self.filled_in_script: set[str] = set()

    def table(self, ref: TableRef | str) -> Table | None:
        if isinstance(ref, str):
            ref = TableRef.parse(ref)
        if ref.schema:
            return self._by_qualified.get(f"{ref.schema}.{ref.name}")
        for schema in self.search_path:
            t = self._by_qualified.get(f"{schema}.{ref.name}")
            if t is not None:
                return t
        return None

    def qualified(self, ref: TableRef) -> str:
        t = self.table(ref)
        if t is not None:
            return t.qualified
        if ref.schema:
            return ref.qualified
        return f"{self.search_path[0]}.{ref.name}" if self.search_path else ref.name

    def is_created_in_script(self, ref: TableRef) -> bool:
        return self.qualified(ref) in self.created_in_script or ref.qualified in self.created_in_script

    def column_type(self, ref: TableRef | None, column: str | None) -> str | None:
        """The column's type in the snapshot (format_type), or None when the snapshot may no longer
        describe it: the table is created, dropped or has its columns changed earlier in the script."""
        if ref is None or not column or self.is_created_in_script(ref):
            return None
        if self.qualified(ref) in self.reshaped_in_script or ref.qualified in self.reshaped_in_script:
            return None
        table = self.table(ref)
        col = next((c for c in table.columns if c.name == column), None) if table is not None else None
        return col.type if col is not None else None

    def type_change(self, ref: TableRef | None, sub: Any) -> TypeChange | None:
        """The indexes a row-keeping ALTER COLUMN TYPE rebuilds and the CHECK constraints it verifies again, all
        under its ACCESS EXCLUSIVE lock; None when the column is unknown (see column_type).

        "indexes will still be rebuilt unless the system can verify that the new index would be logically
        equivalent to the existing one. For example, if the collation for a column has been changed, an index
        rebuild is required" (https://www.postgresql.org/docs/18/sql-altertable.html, Notes). Measured on
        PostgreSQL 18 (tests/test_type_change_rules.py):

        - collation changed: every index with the column in its key, of any method, but not one that only
          INCLUDEs it. An index with a COLLATE of its own is not rebuilt; it is counted here, the cautious side.
        - collation kept: still every index with an expression or a predicate that uses the column, even only as
          a key, because PostgreSQL does not compare those (CheckIndexCompatible, src/backend/commands/indexcmds.c).
        - an index of a partitioned table that has the column anywhere, INCLUDE too: always, the parent's index has
          no storage to reuse and the partitions' are built again with it.
        - the column's CHECK constraints are added again: one more scan of the table for all of them.
        - a foreign key on the column, on either side, is not verified again.
        """
        if self.column_type(ref, sub.target) is None:
            return None
        table = self.table(ref)
        column = next(c for c in table.columns if c.name == sub.target)
        new = sub.details.get("collate")
        change = TypeChange(column, new, not _same_collation(column.collation, new))
        for t in [table, *(self.descendants(table) if table.kind == "p" else [])]:
            own = t is table
            for ix in t.indexes:
                if (own or not ix.is_inherited) and self._rebuilt(ix, column.name, change.collation_changes, t.kind == "p"):
                    change.rebuilt.append(ix)
            for con in t.constraints:
                if con.type == "c" and (own or con.is_local) and con.validated and con.enforced \
                        and (con.definition is None or _mentions(con.definition, column.name)):
                    change.rechecked.append(con)
        return change

    def type_changes(self, ddl: Any, rebuilt: set[str] | None = None) -> list[TypeChange | None]:
        """type_change for each subcommand of ``ddl``. ``rebuilt``: the indexes ("schema.name") the statement really
        rebuilt in the shadow; they replace the rules' list. Not on a partitioned table: there the shadow names the
        partitions' indexes, and the rules name the parent's, which PostgreSQL always rebuilds."""
        changes = [self.type_change(ddl.target_table, s) if s.raw_type == "AT_AlterColumnType" else None
                   for s in ddl.subcommands]
        table = self.table(ddl.target_table) if ddl.target_table is not None else None
        if rebuilt is None or table is None or table.kind == "p":
            return changes
        predicted = {ix.name for c in changes if c is not None for ix in c.rebuilt}
        for c in changes:
            if c is not None:
                c.rebuilt = [ix for ix in table.indexes if f"{table.schema}.{ix.name}" in rebuilt
                             and (ix in c.rebuilt or (ix.name not in predicted and self._reads(ix, c.column.name)))]
        return changes

    @staticmethod
    def _reads(ix: Index, column: str) -> bool:
        return column in ix.columns or ix.definition is None or _mentions(ix.definition.partition(" USING ")[2], column)

    @staticmethod
    def _rebuilt(ix: Index, column: str, collation_changes: bool, partitioned: bool) -> bool:
        compared = None not in ix.columns and not ix.is_partial and ix.is_valid
        if not compared and ix.definition is None:
            return True         # what the expression or predicate reads is not known
        body = (ix.definition or "").partition(" USING ")[2]
        if column not in ix.columns and (compared or not _mentions(body, column)):
            return False
        if not compared or partitioned:
            return True
        return collation_changes and (ix.key_columns is None or column in ix.key_columns)

    def note_reshape(self, stmt: Any) -> None:
        """Called after every statement is analyzed: remember tables whose columns it changes or that it fills."""
        if stmt.statement_type in {"INSERT", "COPY FROM", "MERGE", "SELECT INTO", "CREATE TABLE AS"}:
            self.filled_in_script |= {self.qualified(ref) for ref in stmt.tables_written}
        ddl = getattr(stmt, "ddl", None)
        if ddl is None:
            return
        refs = []
        if ddl.operation.startswith("ALTER") and ddl.target_table is not None and (
                ddl.operation.endswith(" RENAME") or ddl.operation.endswith(" SET SCHEMA")
                or any(s.raw_type in {"AT_AlterColumnType", "AT_AddColumn", "AT_DropColumn"} for s in ddl.subcommands)):
            refs.append(ddl.target_table)
        if ddl.operation == "DROP TABLE":
            refs.extend(stmt.tables_written)
        for ref in refs:
            self.reshaped_in_script.add(self.qualified(ref))

    def index(self, ref: TableRef | str) -> tuple[Table, Index] | None:
        """Find an index by (optionally qualified) name; returns (owner table, index)."""
        if isinstance(ref, str):
            ref = TableRef.parse(ref)
        schemas = [ref.schema] if ref.schema else self.search_path
        for schema in schemas:
            for t in self.snapshot.tables:
                if t.schema != schema:
                    continue
                for idx in t.indexes:
                    if idx.name == ref.name:
                        return t, idx
        return None

    def partitions(self, table: Table) -> list[Table]:
        """Direct partitions of a partitioned table."""
        return [t for t in self.snapshot.tables if t.parent == table.qualified]

    def descendants(self, table: Table) -> list[Table]:
        """All partitions below a partitioned table, at every level (only those in the snapshot)."""
        out: list[Table] = []
        for child in self.partitions(table):
            out.append(child)
            if child.kind == "p":
                out.extend(self.descendants(child))
        return out

    def inheritance_children(self, table: Table, changes: dict[tuple[str, str], bool] | None = None) -> list[str]:
        """The tables that inherit from ``table`` directly, by name: one may be missing from the snapshot.
        ``changes``: (parent, child) -> True after INHERIT, False after NO INHERIT earlier in the script."""
        names = table.inheritance_children
        if names is None:
            names = [t.qualified for t in self.partitions(table) if not t.is_partition]
        own = {child: there for (parent, child), there in (changes or {}).items() if parent == table.qualified}
        return [n for n in dict.fromkeys([*names, *own]) if own.get(n, True)]

    def all_inheritance_children(self, table: Table, changes: dict[tuple[str, str], bool] | None = None) -> list[str]:
        """The same at every level. A table can be reached by several ways; it is listed once."""
        out: list[str] = []
        todo = self.inheritance_children(table, changes)
        while todo:
            name = todo.pop(0)
            if name in out or name == table.qualified:
                continue
            out.append(name)
            if (child := self.table(name)) is not None:
                todo += self.inheritance_children(child, changes)
        return out

    def default_partition(self, table: Table | None) -> Table | None:
        if table is None:
            return None
        return next((t for t in self.partitions(table) if (t.partition_bound or "").strip().upper() == "DEFAULT"), None)

    def foreign_keys_referencing(self, table: Table) -> list[ForeignKey]:
        """FKs in other (or the same) tables that point at ``table``."""
        return [
            fk for fk in self.snapshot.foreign_keys
            if fk.ref_schema == table.schema and fk.ref_table == table.name and not fk.is_inherited
        ]

    def foreign_keys_from(self, table: Table) -> list[ForeignKey]:
        """FKs declared on ``table``."""
        return [
            fk for fk in self.snapshot.foreign_keys
            if fk.schema == table.schema and fk.table == table.name and not fk.is_inherited
        ]
