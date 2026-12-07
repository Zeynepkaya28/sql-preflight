"""Resolve table references from SQL text against a metadata snapshot."""

from __future__ import annotations

from preflight.metadata.models import ForeignKey, Index, Snapshot, Table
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
