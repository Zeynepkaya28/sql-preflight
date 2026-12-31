"""The order in which the rollback of an UPDATE writes the old values back into columns with a UNIQUE index.

PostgreSQL checks a unique index for every row as it is written, not when the statement ends: "If a unique or primary key
constraint is not deferrable, PostgreSQL checks for uniqueness immediately whenever a row is inserted or modified"
(https://www.postgresql.org/docs/18/sql-createtable.html, Non-Deferred Uniqueness Constraints). After ``SET pos = pos - 1``
the old value of one row is the new value of another one, so that other row has to be written back first.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from pglast import ast, parse_sql
from pglast.parser import ParseError

from preflight.analyzers.functions import column_refs
from preflight.metadata.models import Table


@dataclass
class UniqueKey:
    name: str
    columns: list[str]
    nulls_equal: bool = False       # NULLS NOT DISTINCT


@dataclass
class UniqueKeys:
    """What an UPDATE of some columns can violate while its rows are written back."""

    keys: list[UniqueKey] = field(default_factory=list)
    deferrable: list[str] = field(default_factory=list)     # checked at the end of the transaction with SET CONSTRAINTS ALL DEFERRED
    unknown: list[str] = field(default_factory=list)        # on an expression, an exclusion constraint, or not in the snapshot


def unique_keys(table: Table, changed: set[str]) -> UniqueKeys:
    out = UniqueKeys()
    deferrable = {c.name for c in table.constraints if " DEFERRABLE" in (c.definition or "")}
    overlaps = {c.name for c in table.constraints if "WITHOUT OVERLAPS" in (c.definition or "")}
    for con in table.constraints:
        if con.type != "x":
            continue
        try:
            named = column_refs(parse_sql(f"ALTER TABLE x ADD CONSTRAINT y {con.definition}")[0].stmt) if con.definition else changed
        except ParseError:
            named = changed
        indexed = {c for i in table.indexes if i.constraint == con.name for c in i.columns if c}
        if (named | indexed) & changed:
            (out.deferrable if con.name in deferrable else out.unknown).append(con.name)
    for idx in table.indexes:
        if not idx.is_unique or not idx.is_ready:
            continue
        try:
            node = parse_sql(idx.definition)[0].stmt if idx.definition else None
        except ParseError:
            node = None
        columns = idx.key_columns
        if not isinstance(node, ast.IndexStmt) or columns is None:
            out.unknown.append(idx.name)
            continue
        mentioned = {c for c in columns if c} | column_refs(node.indexParams) | column_refs(node.whereClause)
        if not mentioned & changed:
            continue
        if idx.constraint in deferrable:
            out.deferrable.append(idx.name)
        elif None in columns or idx.constraint in overlaps:
            out.unknown.append(idx.name)
        else:
            out.keys.append(UniqueKey(idx.name, [c for c in columns if c], bool(node.nulls_not_distinct)))
    return out


def _normal(value: str | None, typ: str) -> Any:
    """Values that a unique index may take for equal have the same normal form."""
    if value is not None and typ.startswith("numeric"):
        try:
            return Decimal(value).normalize()       # 1.0 = 1.00
        except InvalidOperation:
            return value
    return value.casefold() if value is not None and typ.rpartition(".")[2] == "citext" else value


def order(keys: list[UniqueKey], old: list[dict[str, str | None]], new: list[dict[str, str | None]], types: dict[str, str]) -> list[list[int]] | None:
    """The rows that one UPDATE after the other can write back; None: no row has to wait for another one. ``old`` and
    ``new``: the values of the keys' columns in each row. The statement itself has written the rows in some order, so the
    reverse of it always works; ValueError when none is found all the same, because a partial index is taken for a full one."""
    waits: list[set[int]] = [set() for _ in old]        # row -> the rows that have to be written back before it
    for key in keys:
        def value(row: dict[str, str | None], key: UniqueKey = key) -> tuple | None:
            v = tuple(_normal(row[c], types[c]) for c in key.columns)
            return None if None in v and not key.nulls_equal else v

        holder: dict[tuple, list[int]] = {}
        for i, row in enumerate(new):
            if (v := value(row)) is not None:
                holder.setdefault(v, []).append(i)
        for i, row in enumerate(old):
            if (v := value(row)) is not None:
                waits[i] |= {j for j in holder.get(v, ()) if j != i}
    if not any(waits):
        return None
    freed: list[list[int]] = [[] for _ in old]
    for i, w in enumerate(waits):
        for j in w:
            freed[j].append(i)
    left = [len(w) for w in waits]
    steps, done = [], 0
    step = [i for i, n in enumerate(left) if not n]
    while step:
        steps.append(step)
        done += len(step)
        following = []
        for i in step:
            for k in freed[i]:
                left[k] -= 1
                if not left[k]:
                    following.append(k)
        step = sorted(following)
    if done < len(old):
        raise ValueError("the rows wait for each other")
    return steps


__all__ = ["UniqueKey", "UniqueKeys", "order", "unique_keys"]
