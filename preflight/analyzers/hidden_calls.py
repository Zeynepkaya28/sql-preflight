"""Functions that a statement runs without naming them: in column defaults, CHECK constraints, domains, generated columns,
index expressions, partition keys and the WHEN conditions of triggers.

Which of them a statement evaluates was measured on PostgreSQL 18 with functions that raise a NOTICE
(tests/test_hidden_calls.py):

- INSERT: the defaults of the columns it leaves out, and every CHECK, domain, stored generated column, index and partition key;
- UPDATE: every CHECK and stored generated column, whether its columns change or not, and the domains of the columns it sets;
  the indexes too unless the update is HOT (https://www.postgresql.org/docs/18/storage-hot.html);
- DELETE and TRUNCATE: none of them;
- a table rewrite, REINDEX and ANALYZE: the index expressions, ANALYZE those of extended statistics too.

They only run when a row is written, so the locks they take are conditional. A policy's functions are not listed: whether a
policy applies depends on the role (https://www.postgresql.org/docs/18/ddl-rowsecurity.html).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple

from pglast import ast, enums, parse_sql

from preflight.analyzers import functions
from preflight.i18n import msg
from preflight.metadata.models import Table

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver
    from preflight.parser.models import ParsedStatement


class Source(NamedTuple):
    where: str                  # "default of the column b"
    calls: tuple[str, ...]
    scripted: bool = False      # written in the script: its names are found with the script's search_path


def _expression(text: str | None) -> tuple[str, ...]:
    return functions.calls_in(f"SELECT {text}") if text and "(" in text else ()


def _check(definition: str | None) -> tuple[str, ...]:
    return functions.calls_in(f"ALTER TABLE t ADD {definition}") if definition and definition.startswith("CHECK") else ()


def of_domain(resolver: "Resolver", type_name: str | None, default: bool = False) -> list[Source]:
    """What a value of the type is checked with, when it is a domain, one based on a domain, or an array of one."""
    out: list[Source] = []
    name = (type_name or "").removesuffix("[]")
    while name:
        domain = resolver.stored.domain(name) or resolver.domain(name)
        if domain is None:
            break
        full = f"{domain.schema}.{domain.name}" if domain.schema else domain.name
        label = msg(f"{full} domain'i", f"domain {full}")
        for definition in domain.domain_constraints:
            out.append(Source(label, _check(definition)))
        if default and domain.domain_default:
            out.append(Source(label, _expression(domain.domain_default)))
            default = False
        if (added := resolver.objects.calls.get(f"domain {domain.name}")) is not None:
            out.append(Source(label, added, True))
        name = (domain.base_type or "").removesuffix("[]")
    return [s for s in out if s.calls]


def of_indexes(resolver: "Resolver", table: Table, only: str | None = None) -> list[Source]:
    return [Source(msg(f"{ix.name} indeksi", f"index {ix.name}"), calls) for ix in table.indexes
            if (only is None or ix.name == only) and f"{table.schema}.{ix.name}" not in resolver.objects.gone
            and (ix.definition is None or None in ix.columns or ix.is_partial) and (calls := functions.calls_in(ix.definition or ""))]


def of_statistics(resolver: "Resolver", table: Table) -> list[Source]:
    name = resolver.on_production(table.qualified) or ""
    return [Source(msg(f"{s.name} istatistiği", f"statistics {s.name}"), calls) for s in resolver.snapshot.extended_statistics
            if s.table in (name, name.rpartition(".")[2]) and (calls := functions.calls_in(s.definition))]


def of_partition_key(table: Table) -> list[Source]:
    key = re.sub(r"^\s*\w+", "", table.partition_key or "")        # RANGE (a, f(b)): the rest reads as a row of expressions
    calls = _expression(f"ROW{key}") if "(" in key[key.find("(") + 1:] else ()
    return [Source(msg(f"{table.qualified} bölümleme anahtarı", f"partition key of {table.qualified}"), calls)] if calls else []


def of_rows(resolver: "Resolver", table: Any, events: Iterable[str], columns: list[str] | None, defaults: set[str] | None) -> list[Source]:
    """What writing rows evaluates. ``columns``: those the statement sets, None when that is not known; ``defaults``: those
    that take their default, None when it follows from ``columns``."""
    from preflight.analyzers import partitions

    inserted, updated = "INSERT" in events or "MERGE" in events, "UPDATE" in events or "MERGE" in events
    if not inserted and not updated:
        return []
    out: list[Source] = []
    if table.qualified in resolver.objects.calls:
        out.append(Source(msg("betiğin tabloya eklediği ifade", "expression that the script put on the table"),
                          resolver.objects.calls[table.qualified], True))
    if not isinstance(table, Table):        # the script creates it
        return out
    for c in table.columns:
        takes_default = c.name in defaults if defaults is not None else inserted and (columns is None or c.name not in columns)
        if c.generated is None and takes_default and c.default:
            out.append(Source(msg(f"{c.name} kolonunun varsayılan değeri", f"default of the column {c.name}"), _expression(c.default)))
        if c.generated == "s":
            out.append(Source(msg(f"üretilmiş {c.name} kolonu", f"generated column {c.name}"), _expression(c.default)))
        if inserted or columns is None or c.name in columns:
            out += of_domain(resolver, c.type, default=takes_default and not c.default)
    below = [*(t for t in resolver.descendants(table) if t.is_partition), *(children(resolver, table) if updated else ())]
    for t in (table, *below):
        for con in t.constraints:
            if con.type == "c" and con.enforced and (t.qualified, con.name) not in resolver.dropped_constraints \
                    and (t is table or con.is_local):
                out.append(Source(msg(f"{con.name} kısıtı", f"constraint {con.name}"), _check(con.definition)))
        out += of_indexes(resolver, t)
        out += of_partition_key(t)
    for t in partitions.above(resolver, table):
        out += of_partition_key(t)
    return [s for s in dict.fromkeys(out) if s.calls]


def children(resolver: "Resolver", table: Table) -> list[Table]:
    """Those that inherit from the table, at every level."""
    return [t for t in map(resolver.table, resolver.all_inheritance_children(table)) if t is not None]


def defaulted(stmt: "ParsedStatement", table: Table) -> set[str] | None:
    """The columns of ``table`` that take their default in an INSERT or UPDATE on it; None when that cannot be told."""
    node = parse_sql(stmt.sql)[0].stmt
    if isinstance(node, ast.UpdateStmt) and node.relation.relname == table.name:
        return {t.name for t in node.targetList if isinstance(t.val, ast.SetToDefault)}
    if not isinstance(node, ast.InsertStmt) or node.relation.relname != table.name:
        return None
    every = [c.name for c in table.columns]
    if node.selectStmt is None:         # DEFAULT VALUES
        return set(every)
    named = [t.name for t in node.cols or ()]
    rows = getattr(node.selectStmt, "valuesLists", None) or ()
    out: set[str] = set()
    if not named:
        targets = node.selectStmt.targetList or ()
        width = max(map(len, rows)) if rows else len(targets)
        if not rows and (not targets or any(isinstance(t.val, ast.ColumnRef) and isinstance(t.val.fields[-1], ast.A_Star) for t in targets)):
            return None                 # SELECT *: how many columns that gives is not counted
        named = every[:width]
    for row in rows:
        out |= {n for n, v in zip(named, row) if isinstance(v, ast.SetToDefault)}
    if node.override == enums.OverridingKind.OVERRIDING_USER_VALUE:
        out |= {c.name for c in table.columns if c.identity}
    if node.onConflictClause is not None:
        out |= {t.name for t in node.onConflictClause.targetList or () if isinstance(t.val, ast.SetToDefault)}
    return out | {c for c in every if c not in named}


def of_casts(resolver: "Resolver", stmt: "ParsedStatement") -> list[Source]:
    """The domains that the statement casts a value to: 5::positive."""
    if not any(t.kind == "domain" for t in (*resolver.snapshot.types, *resolver.types_in_script.values())):
        return []
    found: dict[str, None] = {}

    def walk(n: Any) -> None:
        if isinstance(n, ast.TypeCast):
            found[".".join(p.sval for p in n.typeName.names)] = None
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    walk(parse_sql(stmt.sql)[0].stmt)
    return [s for name in found if not name.startswith("pg_catalog.") and (domain := resolver.domain(name)) is not None
            for s in of_domain(resolver, name)]


def follow(resolver: "Resolver", sources: Iterable[Source]) -> list[tuple[str, functions.Effects]]:
    """(where, what the functions there do) for the sources whose functions do anything."""
    out = []
    for s in sources:
        effects = functions.follow(s.calls, resolver, resolver if s.scripted else resolver.stored)
        if effects:
            out.append((s.where, effects))
    return out


__all__ = ["Source", "children", "defaulted", "follow", "of_casts", "of_domain", "of_indexes", "of_partition_key", "of_rows", "of_statistics"]
