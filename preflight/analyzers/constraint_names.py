"""The names of the CHECK, NOT NULL and foreign key constraints of each table while a script runs, also those PostgreSQL
chooses itself. The constraints with an index are followed in own_names.py: their names are those of the indexes.

PostgreSQL 18, measured (tests/test_against_postgres.py), and ChooseConstraintName in src/backend/catalog/pg_constraint.c:
"table_column_check" when the condition reads one column and "table_check" otherwise, "table_columns_fkey",
"table_column_not_null", with a number when a constraint in the schema already has the name.
https://www.postgresql.org/docs/18/ddl-constraints.html

Not followed, so that nothing is said to be missing there (``ScriptObjects.unnamed_constraints``): what a table gets from
LIKE, INHERITS, PARTITION OF and OF, what a parent passes on to its children, and foreign keys to partitioned tables,
which have one more constraint for each partition.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums

from preflight.analyzers import functions, own_names
from preflight.metadata.models import Snapshot
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.resolver import Resolver

_C, _AT = enums.ConstrType, enums.AlterTableType


@dataclass(frozen=True)
class Named:
    kind: str                       # pg_constraint.contype: c, f, n (NOT NULL), t (CREATE CONSTRAINT TRIGGER)
    columns: frozenset[str]
    deferrable: bool = False


def of_snapshot(snapshot: Snapshot) -> dict[str, dict[str, Named]]:
    found = {t.qualified: {c.name: Named(c.type, _column_of(c.definition) if c.type == "n" else frozenset())
                           for c in t.constraints if c.type not in "puxf"} for t in snapshot.tables if not t.definitions_incomplete}
    for fk in snapshot.foreign_keys:
        if (of := found.get(f"{fk.schema}.{fk.table}")) is not None:
            of[fk.name] = Named("f", frozenset(fk.columns), fk.deferrable)
    return found


def _column_of(definition: str | None) -> frozenset[str]:
    name = (definition or "").removeprefix("NOT NULL ").split(" NO INHERIT")[0].split(" NOT VALID")[0].strip()
    return frozenset({name[1:-1].replace('""', '"') if name.startswith('"') else name})


def names(o: "ScriptObjects", table: str) -> set[str]:
    """Those that are certainly there at this point of the script."""
    return set(o.table_constraints.get(table, ())) | {own.constraint for name, own in o.owned.items()
                                                      if own.table == table and own.constraint and name not in o.unsure}


def known(o: "ScriptObjects", table: str) -> bool:
    """Whether ``names`` are all of them."""
    return table in o.table_constraints and table not in o.unnamed_constraints and not any(
        own.table == table and own.constraint for name, own in o.owned.items() if name in o.unsure)


def free(o: "ScriptObjects", resolver: "Resolver", schema: str, first: str, second: str | None, label: str, also: Iterable[str] = ()) -> str:
    """ChooseConstraintName: unlike the name of an index, it may be that of a table. ``also``: more names that are taken."""
    taken, n = {*own_names.constraints_in(o, resolver, schema), *also}, 0
    while (name := own_names.object_name(first, second, f"{label}{n or ''}")) in taken:
        n += 1
    return name


# ----------------------------------------------------------------- following the script


def note(o: "ScriptObjects", node: Any, resolver: "Resolver", before: list[str] | None) -> None:
    """Called when the rest of the statement has been noted, also what it drops. ``before``: as in own_names.note."""
    if isinstance(node, ast.CreateStmt):
        name = resolver.new_name(TableRef(node.relation.relname, node.relation.schemaname))
        if node.relation.relpersistence == "t" or name.startswith("pg_temp."):
            return
        o.table_constraints[name] = {}
        elements = node.tableElts or ()
        o.unnamed_constraints.discard(name)
        if node.partbound is not None or node.inhRelations or node.ofTypename is not None:
            o.unnamed_constraints.add(name)
        for e in elements:
            if isinstance(e, ast.TableLikeClause):
                _like(o, resolver, name, e)
        columns = [e for e in elements if isinstance(e, ast.ColumnDef)]
        found = [(k, e.colname) for e in columns for k in e.constraints or ()] + [(e, None) for e in elements if isinstance(e, ast.Constraint)]
        _add(o, resolver, name, found, [e.colname for e in columns if _serial(e)])
    elif isinstance(node, ast.CreateTableAsStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        _empty(o, resolver, node.into.rel)
    elif isinstance(node, ast.SelectStmt) and node.intoClause is not None:
        _empty(o, resolver, node.intoClause.rel)
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        _alter(o, node, resolver, before)
    elif isinstance(node, ast.CreateTrigStmt) and node.isconstraint:
        o.unnamed_constraints.add(resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0])


def _like(o: "ScriptObjects", resolver: "Resolver", table: str, clause: Any) -> None:
    """LIKE copies the NOT NULL constraints with their names, CHECK constraints when asked to, and no foreign keys."""
    source = resolver.relation(TableRef(clause.relation.relname, clause.relation.schemaname))[0]
    if not known(o, source) or resolver.snapshot.server.version_num < 180000 or (
            clause.options & enums.TableLikeOption.CREATE_TABLE_LIKE_INDEXES and any(own.table == source and own.constraint for own in o.owned.values())):
        o.unnamed_constraints.add(table)
    kinds = "nc" if clause.options & enums.TableLikeOption.CREATE_TABLE_LIKE_CONSTRAINTS else "n"
    o.table_constraints[table] = {**o.table_constraints[table], **{n: c for n, c in o.table_constraints.get(source, {}).items() if c.kind in kinds}}


def _empty(o: "ScriptObjects", resolver: "Resolver", relation: Any) -> None:
    name = resolver.new_name(TableRef(relation.relname, relation.schemaname))
    if relation.relpersistence != "t" and not name.startswith("pg_temp."):
        o.table_constraints[name] = {}
        o.unnamed_constraints.discard(name)


def _serial(e: Any) -> bool:
    return e.typeName is not None and e.typeName.names[-1].sval in {"serial", "bigserial", "smallserial", "serial2", "serial4", "serial8"}


def _alter(o: "ScriptObjects", node: Any, resolver: "Resolver", before: list[str] | None) -> None:
    from preflight.analyzers.dependents import family

    table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    if table not in o.table_constraints:
        return
    dropped = {k.name for k in node.cmds if k.subtype == _AT.AT_DropColumn}
    below = set(family(resolver, table)[1:])
    for k in node.cmds:
        found: list[tuple[Any, str | None]] = []
        serial: list[str] = []
        if k.subtype == _AT.AT_AddColumn:
            if k.missing_ok and before is None:
                o.unnamed_constraints.add(table)
                continue
            if k.missing_ok and k.def_.colname in before and k.def_.colname not in dropped:
                continue
            found = [(x, k.def_.colname) for x in k.def_.constraints or ()]
            serial = [k.def_.colname] if _serial(k.def_) else []
        elif k.subtype == _AT.AT_AddConstraint:
            found = [(k.def_, None)]
        elif k.subtype == _AT.AT_SetNotNull:
            serial = [k.name]
        elif k.subtype == _AT.AT_DropNotNull:
            _without(o, table, lambda c, column=k.name: c.kind == "n" and column in c.columns)
        elif k.subtype == _AT.AT_AlterConstraint and k.def_.alterDeferrability and (was := o.table_constraints[table].get(k.def_.conname)) is not None:
            o.table_constraints[table] = {**o.table_constraints[table], k.def_.conname: replace(was, deferrable=k.def_.deferrable)}
        elif k.subtype in {_AT.AT_AttachPartition, _AT.AT_DetachPartition, _AT.AT_DetachPartitionFinalize}:
            o.unnamed_constraints.add(resolver.relation(TableRef(k.def_.name.relname, k.def_.name.schemaname))[0])
        elif k.subtype in {_AT.AT_AddInherit, _AT.AT_DropInherit, _AT.AT_AddOf, _AT.AT_DropOf}:
            o.unnamed_constraints.add(table)
        if found or serial:
            _add(o, resolver, table, found, serial)
        if found or serial or k.subtype in {_AT.AT_DropNotNull, _AT.AT_DropConstraint, _AT.AT_DropColumn}:
            o.unnamed_constraints |= below


def _without(o: "ScriptObjects", table: str, going: Any) -> None:
    o.table_constraints[table] = {n: c for n, c in o.table_constraints[table].items() if not going(c)}


def column_dropped(o: "ScriptObjects", table: str, column: str) -> None:
    """Every constraint that reads a column goes with it."""
    if any(c.kind == "c" and not c.columns for c in o.table_constraints.get(table, {}).values()):
        _without(o, table, lambda c: c.kind == "c" and not c.columns)       # a CHECK of the snapshot: what it reads is not known here
        o.unnamed_constraints.add(table)
    if table in o.table_constraints:
        _without(o, table, lambda c: column in c.columns)


def column_renamed(o: "ScriptObjects", table: str, column: str, to: str) -> None:
    if table in o.table_constraints:
        o.table_constraints[table] = {n: replace(c, columns=c.columns - {column} | {to}) if column in c.columns else c
                                      for n, c in o.table_constraints[table].items()}


def moved(o: "ScriptObjects", old: str, new: str) -> None:
    if old in o.table_constraints:
        o.table_constraints[new] = o.table_constraints.pop(old)
    if old in o.unnamed_constraints:
        o.unnamed_constraints = o.unnamed_constraints - {old} | {new}
    if old in o.constraints:
        o.constraints[new] = o.constraints.pop(old)
    for of in (o.checks, o.foreign_keys):
        for key in [k for k in of if k[0] == old]:
            of[new, key[1]] = of.pop(key)


def _add(o: "ScriptObjects", resolver: "Resolver", table: str, constraints: Iterable[tuple[Any, str | None]], not_null: Iterable[str]) -> None:
    schema, _, bare = table.rpartition(".")
    constraints = list(constraints)
    later = own_names.deferrable(k for k, _ in constraints)
    have = o.columns_of(resolver.table(table), table)

    def put(name: str | None, second: str | None, label: str, made: Named) -> None:
        name = name or free(o, resolver, schema, bare, second, label)
        o.table_constraints[table] = {**o.table_constraints[table], name: made}

    for k, column in constraints:
        if k.contype == _C.CONSTR_CHECK:
            columns = functions.column_refs(k.raw_expr)
            if not columns <= set(have or ()):      # the whole row, for example
                o.unnamed_constraints.add(table)
            put(k.conname, next(iter(columns)) if len(columns) == 1 else None, "check", Named("c", frozenset(columns)))
    required = set(not_null)
    for k, column in constraints:
        of = [column] if column else [x.sval for x in k.keys or ()]
        if k.contype == _C.CONSTR_NOTNULL:
            for c in of:
                if not _has_not_null(o, table, c):
                    put(k.conname, c, "not_null", Named("n", frozenset({c})))
        elif k.contype in {_C.CONSTR_PRIMARY, _C.CONSTR_IDENTITY}:
            required |= set(of)
            if k.contype == _C.CONSTR_PRIMARY and k.indexname:
                o.unnamed_constraints.add(table)        # NOT NULL for the columns of an index
    if required and resolver.snapshot.server.version_num < 180000:         # NOT NULL has a name since PostgreSQL 18
        o.unnamed_constraints.add(table)
        required = set()
    for c in sorted(required):
        if not _has_not_null(o, table, c):
            put(None, c, "not_null", Named("n", frozenset({c})))
    for k, column in constraints:
        if k.contype == _C.CONSTR_FOREIGN:
            of = [column] if column else [x.sval for x in k.fk_attrs or ()]
            put(k.conname, own_names.joined(of), "fkey", Named("f", frozenset(of), id(k) in later))
            parent = resolver.relation(TableRef(k.pktable.relname, k.pktable.schemaname))[0]
            if parent in o.partition_keys or resolver.relation_kinds.get(parent) == "p":
                o.unnamed_constraints.add(table)


def _has_not_null(o: "ScriptObjects", table: str, column: str) -> bool:
    return any(c.kind == "n" and column in c.columns for c in o.table_constraints[table].values())


__all__ = ["Named", "column_dropped", "column_renamed", "free", "known", "moved", "names", "note", "of_snapshot"]
