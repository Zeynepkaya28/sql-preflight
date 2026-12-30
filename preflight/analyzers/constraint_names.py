"""The names of the CHECK, NOT NULL and foreign key constraints of each table while a script runs, also those PostgreSQL
chooses itself. The constraints with an index are followed in own_names.py: their names are those of the indexes.

PostgreSQL 18, measured (tests/test_against_postgres.py), and ChooseConstraintName in src/backend/catalog/pg_constraint.c:
"table_column_check" when the condition reads one column and "table_check" otherwise, "table_columns_fkey",
"table_column_not_null", with a number when a constraint in the schema already has the name.
https://www.postgresql.org/docs/18/ddl-constraints.html

A child has the CHECK and NOT NULL constraints of its parents, under their names unless it has its own NOT NULL on the
column; it keeps them when it leaves the parent (https://www.postgresql.org/docs/18/ddl-inherit.html).

A partition also has the foreign keys of its parent, and what it shares with the parent is never its own: it goes when the
parent drops it.

Not followed, so that nothing is said to be missing there (``ScriptObjects.unnamed_constraints``): what a table gets from OF, a
foreign key of a partition that ATTACH PARTITION or ADD FOREIGN KEY takes over, and foreign keys to partitioned tables, which
have one more constraint for each partition.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import functions, own_names
from preflight.metadata.models import ForeignKey, Snapshot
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
    inherited: bool = False         # a parent has it too
    local: bool = True              # it would stay without the parent
    no_inherit: bool = False
    enforced: bool = True
    valid: bool = True
    text: str | None = None         # the condition of a CHECK that the script makes


def parents_of(o: "ScriptObjects", child: str) -> list[str]:
    """INHERITS, or the table it is a partition of."""
    if child in o.partition_of:
        return [o.partition_of[child]]
    return [e.on for e in o.edges if e.kind == "table" and e.on_kind == "relation" and e.relation == child]


def children_of(o: "ScriptObjects", parent: str) -> list[str]:
    return [e.relation for e in o.edges if e.kind == "table" and e.on_kind == "relation" and e.on == parent and e.relation] + [
        t for t, p in o.partition_of.items() if p == parent]


def partitions_below(o: "ScriptObjects", table: str) -> set[str]:
    """They are dropped with the table."""
    found = [table]
    for n in found:         # it grows
        found += [t for t, p in o.partition_of.items() if p == n and t not in found]
    return set(found[1:])


def below(o: "ScriptObjects", table: str) -> list[str]:
    """The table and everything that inherits from it."""
    found = [table]
    for n in found:         # it grows
        found += [c for c in children_of(o, n) if c not in found]
    return found


def of_snapshot(snapshot: Snapshot) -> dict[str, dict[str, Named]]:
    found = {t.qualified: {c.name: Named(c.type, _column_of(c.definition) if c.type == "n" else frozenset(), no_inherit="NO INHERIT" in (c.definition or ""),
                                         inherited=not c.is_local, local=c.is_local, enforced=c.enforced, valid=c.validated or "NOT VALID" not in (c.definition or ""))
                           for c in t.constraints if c.type not in "puxf"} for t in snapshot.tables if not t.definitions_incomplete}
    for fk in snapshot.foreign_keys:
        if (of := found.get(f"{fk.schema}.{fk.table}")) is not None:
            of[fk.name] = Named("f", frozenset(fk.columns), fk.deferrable, enforced=fk.enforced, valid=fk.validated)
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
        if node.ofTypename is not None:
            o.unnamed_constraints.add(name)
        for e in elements:
            if isinstance(e, ast.TableLikeClause):
                _like(o, resolver, name, e)
        columns = [e for e in elements if isinstance(e, ast.ColumnDef)]
        found = [(k, e.colname) for e in columns for k in e.constraints or ()] + [(e, None) for e in elements if isinstance(e, ast.Constraint)]
        _add(o, resolver, name, found, [e.colname for e in columns if _serial(e)])
        for parent in parents_of(o, name):
            _join(o, name, parent)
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


def _join(o: "ScriptObjects", child: str, parent: str, attached: bool = False) -> None:
    if not known(o, parent):
        o.unnamed_constraints.add(child)
    _inherit(o, child, o.table_constraints.get(parent, {}), attached)


def _inherit(o: "ScriptObjects", child: str, given: dict[str, Named], attached: bool = False) -> None:
    """The constraints ``given`` of a parent reach a child, and its own children."""
    if child not in o.table_constraints:
        return
    partition = child in o.partition_of
    for name, c in given.items():
        if c.kind not in ("cnf" if partition else "cn") or c.no_inherit:
            continue
        have = o.table_constraints[child]
        if c.kind == "f" and (name in have or any(x.kind == "f" and x.columns == c.columns for x in have.values())):
            o.unnamed_constraints.add(child)        # its own one may do for both
            continue
        own = name if c.kind != "n" else next((n for n, x in have.items() if x.kind == "n" and x.columns == c.columns), name)
        now = replace(have[own], inherited=True, local=have[own].local and not (partition and (attached or c.kind == "c"))) if own in have \
            else replace(c, inherited=True, local=False)
        o.table_constraints[child] = {**have, own: now}
        for further in children_of(o, child):
            _inherit(o, further, {own: now})


def leave(o: "ScriptObjects", table: str, gone: dict[str, Named], only: bool) -> None:
    """``table`` loses the constraints ``gone``: its children too, unless they have them of their own or from another parent."""
    for child in children_of(o, table):
        for name, c in gone.items():
            have = o.table_constraints.get(child, {})
            own = name if c.kind != "n" else next((n for n, x in have.items() if x.kind == "n" and x.columns == c.columns), None)
            if c.kind not in ("cnf" if child in o.partition_of else "cn") or own not in have or any(_has(o, p, name, c) for p in parents_of(o, child) if p != table):
                continue
            if only or have[own].local:
                o.table_constraints[child] = {**have, own: replace(have[own], inherited=False, local=True)}
            else:
                o.table_constraints[child] = {n: x for n, x in have.items() if n != own}
                leave(o, child, {own: have[own]}, False)


def _has(o: "ScriptObjects", table: str, name: str, c: Named) -> bool:
    have = o.table_constraints.get(table, {})
    return name in have if c.kind != "n" else any(x.kind == "n" and x.columns == c.columns for x in have.values())


def renamed(o: "ScriptObjects", table: str, was: str, now: str) -> None:
    """The constraint that ``table`` had as ``was`` also has the new name in its children."""
    for child in children_of(o, table):
        have = o.table_constraints.get(child, {})
        if was in have and have[was].inherited:
            o.table_constraints[child] = {now if n == was else n: c for n, c in have.items()}
            renamed(o, child, was, now)
        elif have:
            o.unnamed_constraints.add(child)


def _alter(o: "ScriptObjects", node: Any, resolver: "Resolver", before: list[str] | None) -> None:
    table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    if table not in o.table_constraints:
        return
    dropped = {k.name for k in node.cmds if k.subtype == _AT.AT_DropColumn}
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
            gone = {n: c for n, c in o.table_constraints[table].items() if c.kind == "n" and k.name in c.columns}
            _without(o, table, lambda c, column=k.name: c.kind == "n" and column in c.columns)
            leave(o, table, gone, not node.relation.inh)
        elif k.subtype == _AT.AT_ValidateConstraint and k.name in o.table_constraints[table]:
            o.table_constraints[table] = {**o.table_constraints[table], k.name: replace(o.table_constraints[table][k.name], valid=True)}
        elif k.subtype == _AT.AT_AlterConstraint and k.def_.alterDeferrability and (was := o.table_constraints[table].get(k.def_.conname)) is not None:
            o.table_constraints[table] = {**o.table_constraints[table], k.def_.conname: replace(was, deferrable=k.def_.deferrable)}
        elif k.subtype in {_AT.AT_AttachPartition, _AT.AT_DetachPartition, _AT.AT_DetachPartitionFinalize}:
            child = resolver.relation(TableRef(k.def_.name.relname, k.def_.name.schemaname))[0]
            if k.subtype == _AT.AT_AttachPartition:
                _join(o, child, table, attached=True)
            elif child in o.table_constraints:
                o.table_constraints[child] = {n: replace(c, inherited=False, local=True) for n, c in o.table_constraints[child].items()}
        elif k.subtype in {_AT.AT_AddOf, _AT.AT_DropOf}:
            o.unnamed_constraints.add(table)
        elif k.subtype in {_AT.AT_AddInherit, _AT.AT_DropInherit}:
            parent = resolver.relation(TableRef(k.def_.relname, k.def_.schemaname))[0]
            if k.subtype == _AT.AT_AddInherit:
                _join(o, table, parent)
            else:
                others = parents_of(o, table)
                o.table_constraints[table] = {n: replace(c, inherited=False, local=True) if c.inherited and not any(_has(o, p, n, c) for p in others) else c
                                              for n, c in o.table_constraints[table].items()}
        if k.subtype == _AT.AT_AlterConstraint and k.def_.alterEnforceability and (was := o.table_constraints[table].get(k.def_.conname)) is not None:
            o.table_constraints[table] = {**o.table_constraints[table], k.def_.conname: replace(was, enforced=k.def_.is_enforced, valid=k.def_.is_enforced)}
            if (fk := o.script_keys.get((table, k.def_.conname))) is not None:
                o.script_keys[table, k.def_.conname] = replace(fk, enforced=bool(k.def_.is_enforced), validated=bool(k.def_.is_enforced))
        if found or serial:
            there = o.table_constraints[table]
            _add(o, resolver, table, found, serial)
            new = {n: c for n, c in o.table_constraints[table].items() if n not in there}
            for child in children_of(o, table) if node.relation.inh else ():
                _inherit(o, child, new)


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
    def now(columns: list[str], on: str) -> list[str]:
        return [to if c == column and on == table else c for c in columns]

    o.script_keys = {k: replace(fk, columns=now(fk.columns, k[0]), ref_columns=now(fk.ref_columns, f"{fk.ref_schema}.{fk.ref_table}")) for k, fk in o.script_keys.items()}
    if table in o.table_constraints:
        o.table_constraints[table] = {n: replace(c, columns=c.columns - {column} | {to}) if column in c.columns else c
                                      for n, c in o.table_constraints[table].items()}


def moved(o: "ScriptObjects", old: str, new: str) -> None:
    schema, _, bare = new.rpartition(".")
    keys = {}
    for (table, name), fk in o.script_keys.items():
        if table == old:
            fk = replace(fk, schema=schema, table=bare)
        if f"{fk.ref_schema}.{fk.ref_table}" == old:
            fk = replace(fk, ref_schema=schema, ref_table=bare)
        keys[new if table == old else table, name] = fk
    o.script_keys = keys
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
    later, off = own_names.deferrable(k for k, _ in constraints), own_names.not_enforced(k for k, _ in constraints)
    at_commit = {id(a) for (a, _), (b, _) in zip(constraints, constraints[1:]) if b.contype == _C.CONSTR_ATTR_DEFERRED}
    have = o.columns_of(resolver.table(table), table)

    def put(name: str | None, second: str | None, label: str, made: Named) -> str:
        name = name or free(o, resolver, schema, bare, second, label)
        if (there := o.table_constraints[table].get(name)) is not None and there.inherited:
            made = replace(made, inherited=True)
        o.table_constraints[table] = {**o.table_constraints[table], name: made}
        return name

    for k, column in constraints:
        if k.contype == _C.CONSTR_CHECK:
            columns = functions.column_refs(k.raw_expr)
            if not columns <= set(have or ()):      # the whole row, for example
                o.unnamed_constraints.add(table)
            put(k.conname, next(iter(columns)) if len(columns) == 1 else None, "check",
                Named("c", frozenset(columns), no_inherit=bool(k.is_no_inherit), enforced=id(k) not in off, valid=not k.skip_validation, text=RawStream()(k.raw_expr)))
    required = set(not_null)
    for k, column in constraints:
        of = [column] if column else [x.sval for x in k.keys or ()]
        if k.contype == _C.CONSTR_NOTNULL:
            for c in of:
                if not _has_not_null(o, table, c):
                    put(k.conname, c, "not_null", Named("n", frozenset({c}), no_inherit=bool(k.is_no_inherit), valid=not k.skip_validation))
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
            name = put(k.conname, own_names.joined(of), "fkey", Named("f", frozenset(of), id(k) in later, enforced=id(k) not in off, valid=not k.skip_validation))
            parent = resolver.relation(TableRef(k.pktable.relname, k.pktable.schemaname))[0]
            key = own_names.primary_key(o, parent)
            actions = {"r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
            o.script_keys[table, name] = ForeignKey(
                name, schema, bare, of, *parent.split(".", 1), [x.sval for x in k.pk_attrs or ()] or sorted(key.primary if key is not None else ()),
                actions.get(str(k.fk_del_action), "NO ACTION"), actions.get(str(k.fk_upd_action), "NO ACTION"), id(k) in later,
                bool(k.initdeferred) or id(k) in at_commit, not k.skip_validation, id(k) not in off, False, RawStream()(k), [x.sval for x in k.fk_del_set_cols or ()] or None, True)
            if parent in o.partition_keys or resolver.relation_kinds.get(parent) == "p":
                o.unnamed_constraints.add(table)


def _has_not_null(o: "ScriptObjects", table: str, column: str) -> bool:
    return any(c.kind == "n" and column in c.columns for c in o.table_constraints[table].values())


__all__ = ["Named", "below", "children_of", "column_dropped", "column_renamed", "free", "known", "leave", "moved", "names", "note", "of_snapshot", "parents_of", "partitions_below", "renamed"]
