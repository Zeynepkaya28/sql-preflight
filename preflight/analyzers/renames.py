"""Tables that the script renames or moves to another schema.

A renamed table keeps its rows, indexes, constraints, triggers and partitions, and foreign keys and views go on pointing at
it: "There is no effect on the stored data" (RENAME in https://www.postgresql.org/docs/18/sql-altertable.html). The snapshot has it
under the name it has on production, so ``Now`` gives the snapshot's tables, foreign keys and sequences the names they have at
one point of the script. A planner estimate from production goes the other way: ``for_production`` writes the names back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping, MutableSet
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any

from pglast import ast, parse_sql
from pglast.stream import RawStream
from pglast.visitors import Visitor

from preflight.analyzers.type_names import in_path, renamed
from preflight.metadata.models import ForeignKey, SequenceUsage, Snapshot, Table, UserType, View
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver


def _split(name: str) -> tuple[str, str]:
    schema, _, bare = name.partition(".")
    return schema, bare


class Now:
    """The snapshot with the names of one point of the script. ``names``: name now -> name in the snapshot; ``type_names``: the
    same for types; ``path``: the search_path that the snapshot was taken with."""

    def __init__(self, snapshot: Snapshot, names: Mapping[str, str], type_names: Mapping[str, str] | None = None, path: Iterable[str] = ()) -> None:
        self.snapshot, self.names, self.type_names = snapshot, dict(names), dict(type_names or {})
        self._new_types = {was: now for now, was in self.type_names.items()}
        self._in_path = in_path(tuple(path), {f"{t.schema}.{t.name}" for t in snapshot.types}) if self.type_names else None
        self.of = {was: now for now, was in self.names.items()}
        self.replaced = {name for name in self.names if name not in self.of}        # what had the name before is gone

    def now(self, name: str) -> str:
        return self.of.get(name, name)

    @cached_property
    def tables(self) -> list[Table]:
        return [self._table(t) for t in self.snapshot.tables if t.qualified not in self.replaced] \
            if self.names or self.type_names else self.snapshot.tables

    def type_text(self, text: str | None) -> str | None:
        return renamed(text, self._new_types.get, self._in_path) if self._in_path is not None else text

    @cached_property
    def types(self) -> list[UserType]:
        if not self.type_names:
            return self.snapshot.types
        replaced = {n for n in self.type_names if n not in self._new_types}
        return [replace(t, schema=_split(now)[0], name=_split(now)[1], base_type=self.type_text(t.base_type), attributes=[[a, self.type_text(x)] for a, x in t.attributes])
                for t in self.snapshot.types if (was := f"{t.schema}.{t.name}") not in replaced and (now := self._new_types.get(was, was))]

    @cached_property
    def by_name(self) -> dict[str, Table]:
        """Also under a name that a table does not have any more, as long as no other one of the snapshot has it."""
        return {t.qualified: t for t in self.snapshot.tables} | {t.qualified: t for t in self.tables}

    @cached_property
    def views(self) -> list[View]:
        if not self.names:
            return self.snapshot.views
        return [v if (name := self.now(v.qualified)) == v.qualified else replace(v, schema=_split(name)[0], name=_split(name)[1])
                for v in self.snapshot.views if v.qualified not in self.replaced]

    @cached_property
    def foreign_keys(self) -> list[ForeignKey]:
        if not self.names:
            return self.snapshot.foreign_keys
        return [self._key(fk) for fk in self.snapshot.foreign_keys
                if not {f"{fk.schema}.{fk.table}", f"{fk.ref_schema}.{fk.ref_table}"} & self.replaced]

    @cached_property
    def sequence_usage(self) -> list[SequenceUsage] | None:
        found = self.snapshot.sequence_usage
        if not self.names or found is None:
            return found
        out = []
        for u in found:
            if {f"{u.schema}.{u.name}", f"{u.table_schema}.{u.table}"} & self.replaced:
                continue
            (schema, name), (table_schema, table) = _split(self.now(f"{u.schema}.{u.name}")), _split(self.now(f"{u.table_schema}.{u.table}"))
            out.append(replace(u, schema=schema, name=name, table_schema=table_schema, table=table))
        return out

    def _table(self, t: Table) -> Table:
        parent = self.now(t.parent) if t.parent else t.parent
        children = [self.now(c) for c in t.inheritance_children] if t.inheritance_children else t.inheritance_children
        if self.type_names and (columns := [c if (now := self.type_text(c.type)) == c.type else replace(c, type=now) for c in t.columns]) != t.columns:
            t = replace(t, columns=columns)
        if (name := self.now(t.qualified)) == t.qualified and parent == t.parent and children == t.inheritance_children:
            return t
        schema, bare = _split(name)
        return replace(t, schema=schema, name=bare, parent=parent, inheritance_children=children)

    def _key(self, fk: ForeignKey) -> ForeignKey:
        child, parent = f"{fk.schema}.{fk.table}", f"{fk.ref_schema}.{fk.ref_table}"
        if child not in self.of and parent not in self.of:
            return fk
        (schema, table), (ref_schema, ref_table) = _split(self.now(child)), _split(self.now(parent))
        return replace(fk, schema=schema, table=table, ref_schema=ref_schema, ref_table=ref_table)


# ----------------------------------------------------------------- what is kept by name


def _name(key: Any, old: str, new: str) -> Any:
    if isinstance(key, tuple):
        return type(key)(*(_name(k, old, new) for k in key)) if hasattr(key, "_fields") else tuple(_name(k, old, new) for k in key)
    return new if isinstance(key, str) and key == old else key


def _names(key: Any) -> tuple:
    return key if isinstance(key, tuple) else (key,)


def moved(kept: Iterable[Any], old: str, new: str) -> None:
    """What sets and dictionaries keep for ``old`` is there for ``new`` now, in place. What they had for ``new`` was about
    a relation that is gone."""
    for of in kept:
        if isinstance(of, MutableSet):
            stale = {k for k in of if new in _names(k)}
            changed = {_name(k, old, new) for k in of if old in _names(k)}
            if stale or changed:
                rest = {k for k in of if old not in _names(k)} - stale
                of.clear()
                of.update(rest | changed)       # type: ignore[attr-defined]
        elif isinstance(of, MutableMapping):
            entries = {_name(k, old, new): _name(v, old, new) for k, v in of.items() if new not in _names(k)}
            of.clear()
            of.update(entries)


# ----------------------------------------------------------------- estimates from production


class _Unknown(Exception):
    pass


class _Common(Visitor):
    """The names of the WITH queries."""

    def __init__(self) -> None:
        super().__init__()
        self.names: set[str] = set()

    def visit_CommonTableExpr(self, ancestors: Any, node: ast.CommonTableExpr) -> None:
        self.names.add(node.ctename)


class _ToProduction(Visitor):
    def __init__(self, resolver: "Resolver") -> None:
        super().__init__()
        self.resolver = resolver
        self.common: set[str] = set()
        self.changed = False

    def visit_RangeVar(self, ancestors: Any, node: ast.RangeVar) -> None:
        if node.schemaname is None and node.relname in self.common:
            return
        name = self.resolver.relation(TableRef(node.relname, node.schemaname))[0]
        was = self.resolver.on_production(name)
        if was is None or (was == name and name in self.resolver.current.of):       # also one that has got another name
            raise _Unknown(name)
        if was != name:
            if node.alias is None:
                node.alias = ast.Alias(aliasname=node.relname)
            node.schemaname, node.relname = _split(was)
            self.changed = True


def for_production(sql: str, resolver: "Resolver") -> tuple[str, str | None]:
    """(the statement with the names that production has, None), or (the statement, the relation that production does not
    have, or has another one of the name of)."""
    if not resolver.objects.names and not resolver.objects.fresh:
        return sql, None
    root = parse_sql(sql)
    visitor, common = _ToProduction(resolver), _Common()
    common(root)            # first: a table can come before the WITH clause in the tree
    visitor.common = common.names
    try:
        visitor(root)
    except _Unknown as exc:
        return sql, str(exc)
    return RawStream()(root) if visitor.changed else sql, None


def from_production(plan: dict[str, Any], resolver: "Resolver") -> None:
    """The tables of an EXPLAIN (FORMAT JSON, VERBOSE) node and of those below it, with the names they have now; in place."""
    if (name := plan.get("Relation Name")) and plan.get("Schema"):
        plan["Schema"], plan["Relation Name"] = _split(resolver.current.now(f"{plan['Schema']}.{name}"))
    for below in plan.get("Plans") or ():
        from_production(below, resolver)


__all__ = ["Now", "for_production", "from_production", "moved"]
