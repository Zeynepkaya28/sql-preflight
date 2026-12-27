"""Which ALTER TABLE subcommands reach the inheritance children (CREATE TABLE ... INHERITS), and what they do there.

"If ONLY is not specified, the table and all its descendant tables (if any) are altered"
(https://www.postgresql.org/docs/18/sql-altertable.html) is not true of every subcommand. The lists below were
measured in pg_locks on PostgreSQL 18 (tests/test_inheritance_locks.py). A subcommand that is not listed is assumed to
reach the children: a lock too many is a cautious answer, a missing one is a wrong "go".
"""

from __future__ import annotations

from typing import Any

from preflight.analyzers.lock_catalog import Work, alter_subcommand_work
from preflight.analyzers.resolver import Resolver
from preflight.metadata.models import Table
from preflight.parser.models import TableRef

PARENT_ONLY = {
    "AT_SetCompression", "AT_SetOptions", "AT_ResetOptions", "AT_ChangeOwner", "AT_SetRelOptions", "AT_ResetRelOptions",
    "AT_SetLogged", "AT_SetUnLogged", "AT_SetAccessMethod", "AT_SetTableSpace", "AT_ClusterOn", "AT_DropCluster",
    "AT_ReplicaIdentity", "AT_AlterConstraint", "AT_AddIdentity", "AT_SetIdentity", "AT_DropIdentity",
    "AT_EnableRowSecurity", "AT_DisableRowSecurity", "AT_ForceRowSecurity", "AT_NoForceRowSecurity",
    "AT_EnableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig", "AT_DisableTrig", "AT_EnableTrigAll",
    "AT_DisableTrigAll", "AT_EnableTrigUser", "AT_DisableTrigUser", "AT_EnableRule", "AT_EnableAlwaysRule",
    "AT_EnableReplicaRule", "AT_DisableRule", "AT_AddInherit", "AT_DropInherit", "AT_AddOf", "AT_DropOf",
    "AT_AttachPartition", "AT_DetachPartition", "AT_DetachPartitionFinalize",
}
# with ONLY: the direct children are locked all the same, their inherited column or constraint becomes their own
DIRECT_WITH_ONLY = {"AT_DropColumn", "AT_DropConstraint", "AT_DropNotNull"}
_CONSTRAINT_BY_NAME = {"AT_DropConstraint", "AT_ValidateConstraint"}


def constraint_is_inherited(resolver: Resolver, table: Table | None, name: str | None) -> bool:
    """Children inherit CHECK (unless NO INHERIT) and NOT NULL constraints, and no other kind
    (https://www.postgresql.org/docs/18/ddl-inherit.html). An unknown constraint counts as inherited."""
    if table is None:
        return True
    con = next((c for c in table.constraints if c.name == name), None)
    if con is None:
        return all(fk.name != name for fk in resolver.foreign_keys_from(table))
    return con.type in {"c", "n"} and not (con.definition or "").rstrip().upper().endswith("NO INHERIT")


def reaches_children(resolver: Resolver, table: Table | None, sub: Any, only: bool) -> bool:
    if sub.raw_type in PARENT_ONLY or (only and sub.raw_type not in DIRECT_WITH_ONLY):
        return False
    return sub.raw_type not in _CONSTRAINT_BY_NAME or constraint_is_inherited(resolver, table, sub.target)


def child_work(resolver: Resolver, child: Table, sub: Any) -> Work:
    """What a subcommand that reaches ``child`` does to its rows. Indexes, UNIQUE, EXCLUDE and FOREIGN KEY constraints
    stay on the parent; a PRIMARY KEY makes its columns NOT NULL in the children too, which reads them."""
    details = resolver.work_details(TableRef(child.name, child.schema), sub)
    if sub.raw_type == "AT_AddConstraint" and details.get("constraint_type") not in {"CHECK", "NOTNULL"}:
        if details.get("constraint_type") != "PRIMARY":
            return Work.METADATA
        key = set(details.get("columns") or ())
        return Work.SCAN if any(c.name in key and not c.not_null for c in child.columns) else Work.METADATA
    if details.get("no_inherit"):
        return Work.METADATA
    if sub.raw_type == "AT_AddColumn":
        details = {**details, "constraints": [c for c in details.get("constraints") or [] if c == "CHECK"]}
    ref = TableRef(child.name, child.schema)
    old_type = resolver.column_type(ref, sub.target) if sub.raw_type == "AT_AlterColumnType" else None
    change = resolver.type_change(ref, sub) if old_type else None
    return alter_subcommand_work(sub.raw_type, details, old_type, change.work if change else None)[0]
