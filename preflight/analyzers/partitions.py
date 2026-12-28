"""What attaching or detaching a partition does besides the partition itself, from the snapshot's catalog.

ATTACH PARTITION builds each index of the parent that the partition lacks and verifies each of the parent's foreign
keys that the partition does not have yet. Indexes: https://www.postgresql.org/docs/18/sql-altertable.html ("For each
index in the target table, if a valid equivalent index already exists in the partition, it will be attached ...;
otherwise, a new corresponding index will be created"). Foreign keys and locks: measured on PostgreSQL 18
(tests/test_partition_operations.py).
"""

from __future__ import annotations

from preflight.analyzers.resolver import Resolver
from preflight.metadata.models import ForeignKey, Index, Table


def lineage(resolver: Resolver, table: Table) -> list[Table]:
    """The partitioned table and the partitioned tables above it: a foreign key of any of them reaches it."""
    out = [table]
    while out[-1].is_partition and out[-1].parent and (above := resolver.table(out[-1].parent)) is not None and above not in out:
        out.append(above)
    return out


def above(resolver: Resolver, table: Table) -> list[Table]:
    """The partitioned tables above a partition, without those the script has detached it from."""
    out: list[Table] = []
    for below, t in zip(up := lineage(resolver, table), up[1:]):
        if below.qualified in resolver.objects.detached:
            break
        out.append(t)
    return out


def leaves(resolver: Resolver, table: Table) -> list[Table]:
    """The tables that hold the rows: the table itself, or its partitions at the lowest level."""
    if table.kind != "p":
        return [table]
    return [t for t in resolver.descendants(table) if t.kind != "p"]


def own_foreign_keys(resolver: Resolver, table: Table) -> list[ForeignKey]:
    """Foreign keys of a partitioned table, those declared on the tables above it included."""
    return [fk for t in lineage(resolver, table) for fk in resolver.foreign_keys_from(t)]


def referencing_foreign_keys(resolver: Resolver, table: Table) -> list[ForeignKey]:
    """Foreign keys that point at a partitioned table or at one above it."""
    return [fk for t in [table, *above(resolver, table)] for fk in resolver.foreign_keys_referencing(t)]


def equivalent_foreign_key(resolver: Resolver, fk: ForeignKey, partition: Table) -> ForeignKey | None:
    """The partition's own foreign key that ATTACH PARTITION uses for the parent's ``fk`` instead of adding one: same
    columns, referenced table, actions, timing and enforcement. A different ON DELETE is not equivalent (measured)."""
    def key(f: ForeignKey) -> tuple:
        return (list(f.columns), f.ref_schema, f.ref_table, list(f.ref_columns), f.on_delete, f.on_update,
                f.deferrable, f.initially_deferred, f.enforced, f.delete_set_columns or None)
    return next((own for own in resolver.foreign_keys_from(partition) if key(own) == key(fk)), None)


def _body(index: Index) -> str | None:
    """The index definition without its name and table: method, columns, options and predicate."""
    return (index.definition or "").partition(" USING ")[2] or None


def _equivalent(own: Index, wanted: Index) -> bool:
    """Whether ATTACH would use ``own``. Compared by definition: anything that differs counts as built, the cautious
    side. The index of a constraint needs an index of the same kind of constraint."""
    return own.is_valid and not own.is_inherited and own.is_unique == wanted.is_unique \
        and own.is_primary == wanted.is_primary and (wanted.constraint is None or own.constraint is not None) \
        and _body(own) is not None and _body(own) == _body(wanted)


def missing_indexes(resolver: Resolver, parent: Table, partition: Table) -> list[tuple[Table, Index]]:
    """The indexes ATTACH PARTITION builds: (table that holds rows, index of the parent)."""
    return [(leaf, wanted) for leaf in leaves(resolver, partition) for wanted in parent.indexes
            if not any(_equivalent(own, wanted) for own in (*partition.indexes, *leaf.indexes))]
