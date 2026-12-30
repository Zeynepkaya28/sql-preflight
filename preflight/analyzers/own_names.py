"""The indexes and sequences that belong to a table: they are dropped, moved and renamed with it, and PostgreSQL gives them
a name when the script does not.

Without this, "drop the materialized view, create it again, create its index again" looks like a second index with the
same name, and the sequence of a new serial column looks like one that is not there.

- An index goes with its table and with each column it uses, a sequence with the column that owns it
  (https://www.postgresql.org/docs/18/sql-altertable.html, DROP COLUMN; sql-createsequence.html, OWNED BY).
- The names are chosen as in ChooseIndexName, ChooseRelationName and makeObjectName (src/backend/commands/indexcmds.c),
  and in generateSerialExtraStmts (src/backend/parser/parse_utilcmd.c): "table_column_idx", "_key", "_pkey", "_excl",
  "_seq", with a number when the name is taken. Measured on PostgreSQL 18 (tests/test_against_postgres.py).

Not worked out: the names of the indexes that LIKE ... INCLUDING INDEXES and partitions get. The schema is then listed in
``ScriptObjects.unnamed_in``, and an index that seems to be missing there is reported as possible, not certain.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums, parse_sql

from preflight.analyzers import functions
from preflight.metadata.models import Dependency, Snapshot
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.resolver import Resolver

_CONSTR, _AT, _LIKE = enums.ConstrType, enums.AlterTableType, enums.TableLikeOption
_KEYS = {_CONSTR.CONSTR_PRIMARY: "pkey", _CONSTR.CONSTR_UNIQUE: "key", _CONSTR.CONSTR_EXCLUSION: "excl"}
_SERIAL = {"serial", "bigserial", "smallserial", "serial2", "serial4", "serial8"}
_NAMEDATALEN = 64


@dataclass(frozen=True)
class Own:
    table: str
    kind: str                                   # "i": index, "S": sequence
    columns: frozenset[str] | None              # that it goes with; None: read them from the definition
    constraint: str | None = None
    definition: str | None = None
    identity: bool = False                      # the sequence of an identity column
    inherited: bool = False                     # the index of a partition that belongs to one of the parent
    first: str | None = None                    # the name of the index in the snapshot
    deferrable: bool | None = None              # the constraint; None: not known
    primary: frozenset[str] = frozenset()       # the key columns, when it is the index of the primary key


def of_snapshot(snapshot: Snapshot) -> dict[str, Own]:
    found = {f"{t.schema}.{i.name}": Own(t.qualified, "i", None if None in i.columns or i.is_partial else frozenset(i.columns), i.constraint, i.definition, inherited=i.is_inherited,
                                           first=f"{t.schema}.{i.name}", primary=frozenset(i.key_columns or i.columns) - {None} if i.is_primary else frozenset())
             for t in snapshot.tables for i in t.indexes}
    return found | {f"{u.schema}.{u.name}": Own(f"{u.table_schema}.{u.table}", "S", frozenset({u.column}), identity=u.identity)
                    for u in snapshot.sequence_usage or () if (u.identity if u.owned is None else u.owned)}


def with_column(o: "ScriptObjects", table: str, column: str) -> set[str]:
    """What goes with a column. An index whose expressions could not be read is noted in ``unsure``."""
    out = set()
    for name, own in o.owned.items():
        if own.table != table:
            continue
        columns = own.columns if own.columns is not None else _columns(own.definition)
        if columns is None:
            o.unsure.add(name)
        elif column in columns:
            out.add(name)
    return out


def column_renamed(o: "ScriptObjects", table: str, column: str, to: str) -> None:
    for name, own in list(o.owned.items()):
        columns = own.columns if own.columns is not None else _columns(own.definition) if own.table == table else None
        if own.table == table and columns is not None and column in columns:
            o.owned[name] = replace(own, columns=columns - {column} | {to}, primary=own.primary - {column} | {to} if column in own.primary else own.primary)


def with_constraint(o: "ScriptObjects", table: str, constraint: str) -> set[str]:
    return {name for name, own in o.owned.items() if own.table == table and own.constraint == constraint}


def primary_key(o: "ScriptObjects", table: str) -> Own | None:
    return next((own for name, own in o.owned.items() if own.table == table and own.primary and name not in o.unsure), None)


def deferrable(constraints: Iterable[Any]) -> set[int]:
    """The id of each constraint that is DEFERRABLE. Next to a column, the word is an element of its own that follows it."""
    found, last = set(), None
    for k in constraints:
        if k.contype == _CONSTR.CONSTR_ATTR_DEFERRABLE and last is not None or k.contype == _CONSTR.CONSTR_ATTR_DEFERRED and last is not None:
            found.add(id(last))
        elif k.contype not in {_CONSTR.CONSTR_ATTR_NOT_DEFERRABLE, _CONSTR.CONSTR_ATTR_IMMEDIATE}:
            last = k
            if k.deferrable:
                found.add(id(k))
    return found


def not_enforced(constraints: Iterable[Any]) -> set[int]:
    """The id of each constraint that is NOT ENFORCED, written the same way."""
    found, last = set(), None
    for k in constraints:
        if k.contype == _CONSTR.CONSTR_ATTR_NOT_ENFORCED and last is not None:
            found.add(id(last))
        elif not k.contype.name.startswith("CONSTR_ATTR"):
            last = k
            if k.contype in {_CONSTR.CONSTR_CHECK, _CONSTR.CONSTR_FOREIGN} and not k.is_enforced:
                found.add(id(k))
    return found


def below_unsure(o: "ScriptObjects", tables: Iterable[str]) -> None:
    """An index of a partitioned table goes: which index of each partition goes with it is not in the snapshot."""
    tables = set(tables)
    o.unsure |= {name for name, own in o.owned.items() if own.table in tables and own.inherited}


def _columns(definition: str | None) -> frozenset[str] | None:
    if definition is None:
        return None
    try:
        node = parse_sql(definition)[0].stmt
    except Exception:  # noqa: BLE001 - a definition the parser does not know
        return None
    return _used(node)


def _used(node: ast.IndexStmt) -> frozenset[str]:
    params = (*(node.indexParams or ()), *(node.indexIncludingParams or ()))
    return frozenset({e.name for e in params if e.name} | functions.column_refs([node.whereClause, *(e.expr for e in params)]))


# ----------------------------------------------------------------- names


def _clip(text: str, length: int) -> str:
    return text.encode()[:length].decode(errors="ignore")


def object_name(first: str, second: str | None, label: str) -> str:
    """makeObjectName: the longer of the two names is cut until everything fits into 63 bytes."""
    room = _NAMEDATALEN - 1 - len(label.encode()) - 1 - (1 if second else 0)
    one, two = len(first.encode()), len((second or "").encode())
    while one + two > room:
        one, two = (one - 1, two) if one > two else (one, two - 1)
    return "_".join([_clip(first, one), *([_clip(second, two)] if second else []), label])


def _free(o: "ScriptObjects", resolver: "Resolver", schema: str, first: str, second: str | None, label: str, constraint: bool) -> str:
    """ChooseRelationName: a number is added while the name is taken; one of a constraint must not be that of another."""
    composite = {f"{t.schema}.{t.name}" for t in resolver.snapshot.types if t.kind == "composite"} - o.dropped_types
    others = constraints_in(o, resolver, schema) if constraint else set()
    if f"{schema}.{object_name(first, second, label)}" in o.created_types:
        o.unnamed_in.add(schema)            # a composite type takes the name, an enum or a domain does not
    n = 0
    while True:
        name = object_name(first, second, f"{label}{n or ''}")
        if not o.exists(f"{schema}.{name}", resolver) and f"{schema}.{name}" not in composite and name not in others:
            return f"{schema}.{name}"
        n += 1


def constraints_in(o: "ScriptObjects", resolver: "Resolver", schema: str) -> set[str]:
    """The names of the constraints in a schema."""
    start, gone = f"{schema}.", resolver.dropped_constraints
    found = {c for t, names in o.table_constraints.items() if t.startswith(start) for c in names}
    found |= {c for t, names in o.constraints.items() if t.startswith(start) and t not in o.dropped and t not in o.table_constraints
              for c in names if (t, c) not in gone}
    return found | {own.constraint for own in o.owned.values() if own.constraint and own.table.startswith(start)}


def _index_columns(params: Iterable[Any]) -> list[str]:
    """ChooseIndexColumnNames: an expression has the name it would have in a SELECT, or "expr"."""
    from preflight.analyzers.refused_queries import _name_of

    out: list[str] = []
    for e in params:
        name = e.name
        if name is None:
            found, _ = _name_of(e.expr)
            name = "expr" if found in {None, "?column?"} else found
        plain, n = name, 0
        while name in out:
            n += 1
            name = _clip(plain, _NAMEDATALEN - 1 - len(str(n))) + str(n)
        out.append(name)
    return out


def joined(columns: list[str]) -> str:
    """ChooseIndexNameAddition."""
    text = ""
    for c in columns:
        text += ("_" if text else "") + c
        if len(text.encode()) >= _NAMEDATALEN:
            break
    return text


# ----------------------------------------------------------------- following the script


def note(o: "ScriptObjects", node: Any, resolver: "Resolver", before: list[str] | None) -> None:
    """Called when the rest of the statement has been noted. ``before``: the columns the table of ALTER TABLE had."""
    from preflight.analyzers.refused_queries import _name_of

    if isinstance(node, ast.CreateStmt) and node.relation.relpersistence != "t":
        name = resolver.new_name(TableRef(node.relation.relname, node.relation.schemaname))
        schema = name.rpartition(".")[0]
        if schema == "pg_temp":
            return
        elements = node.tableElts or ()
        if node.partbound is not None or any(isinstance(e, ast.TableLikeClause) and e.options & (
                _LIKE.CREATE_TABLE_LIKE_INDEXES | _LIKE.CREATE_TABLE_LIKE_IDENTITY) for e in elements):
            o.unnamed_in.add(schema)
        for e in elements:
            if isinstance(e, ast.ColumnDef):
                _sequence(o, resolver, name, e)
        _keys(o, resolver, name, [(k, e.colname if isinstance(e, ast.ColumnDef) else None) for e in elements for k in (
            (e.constraints or ()) if isinstance(e, ast.ColumnDef) else [e] if isinstance(e, ast.Constraint) else ())])
    elif isinstance(node, ast.IndexStmt):
        table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        schema, _, bare = table.rpartition(".")
        if schema == "pg_temp":
            return
        if _partitioned(o, resolver, table) and node.relation.inh:
            o.unnamed_in.add(schema)
        params = (*(node.indexParams or ()), *(node.indexIncludingParams or ()))
        if node.idxname and f"{schema}.{node.idxname}" in o.owned:
            return          # IF NOT EXISTS, or an error
        if any(e.expr is not None and _name_of(e.expr)[0] is None for e in params):
            o.unnamed_in.add(schema)
        name = f"{schema}.{node.idxname}" if node.idxname else _free(o, resolver, schema, bare, joined(_index_columns(params)), "idx", False)
        _add(o, resolver, name, Own(table, "i", _used(node)))
        o.new_indexes[name] = node
    elif isinstance(node, ast.AlterTableStmt):
        _alter(o, node, resolver, before)
    elif isinstance(node, (ast.CreateSeqStmt, ast.AlterSeqStmt)):
        name = resolver.relation(TableRef(node.sequence.relname, node.sequence.schemaname))[0]
        owner = next(([p.sval for p in x.arg] for x in node.options or () if x.defname == "owned_by"), None)
        if owner is not None:
            o.owned.pop(name, None)
            if len(owner) > 1:
                table = resolver.relation(TableRef(owner[-2], owner[-3] if len(owner) > 2 else None))[0]
                o.owned[name] = Own(table, "S", frozenset({owner[-1]}))


def _partitioned(o: "ScriptObjects", resolver: "Resolver", table: str) -> bool:
    found = resolver.table(table) if table not in o.created else None
    return table in o.partition_keys or (found is not None and found.kind == "p")


def _add(o: "ScriptObjects", resolver: "Resolver", name: str, own: Own) -> None:
    o.owned[name] = own
    o.created.add(name)
    o.dropped.discard(name)
    o.unsure.discard(name)
    if own.kind == "i":
        o.index_tables[name] = own.table
        resolver.indexes_in_script.add(name)


def _sequence(o: "ScriptObjects", resolver: "Resolver", table: str, column: Any) -> None:
    """The sequence of a serial or identity column."""
    identity = next((k for k in column.constraints or () if k.contype == _CONSTR.CONSTR_IDENTITY), None)
    if identity is not None or (column.typeName is not None and column.typeName.names[-1].sval in _SERIAL):
        _new_sequence(o, resolver, table, column.colname, identity.options if identity is not None else (), identity is not None)


def _new_sequence(o: "ScriptObjects", resolver: "Resolver", table: str, column: str, options: Any, identity: bool) -> None:
    schema, _, bare = table.rpartition(".")
    given = next(([p.sval for p in x.arg] for x in options or () if x.defname == "sequence_name"), None)
    name = f"{given[-2] if len(given) > 1 else schema}.{given[-1]}" if given else _free(o, resolver, schema, bare, column, "seq", False)
    _add(o, resolver, name, Own(table, "S", frozenset({column}), identity=identity))
    if not identity:
        o.edges.append(Dependency("default", column, table, "relation", name))


def _keys(o: "ScriptObjects", resolver: "Resolver", table: str, constraints: Iterable[tuple[Any, str | None]], later: set[int] | None = None) -> None:
    """The indexes of primary keys, unique and exclusion constraints; that of the primary key is made first."""
    schema, _, bare = table.rpartition(".")
    constraints = list(constraints)
    later = later if later is not None else deferrable(k for k, _ in constraints)
    seen: set[tuple] = set()
    for k, column in sorted((x for x in constraints if x[0].contype in _KEYS), key=lambda x: x[0].contype != _CONSTR.CONSTR_PRIMARY):
        if k.indexname:
            old = f"{schema}.{k.indexname}"
            if (own := o.owned.get(old)) is not None:
                o.owned[old] = replace(own, constraint=k.conname or k.indexname, deferrable=id(k) in later,
                                       primary=own.columns or frozenset() if k.contype == _CONSTR.CONSTR_PRIMARY else frozenset())
                if k.conname and k.conname != k.indexname:
                    _moved(o, resolver, old, f"{schema}.{k.conname}")
            continue
        including = [x.sval for x in k.including or ()]
        if k.contype == _CONSTR.CONSTR_EXCLUSION:
            params = [e for e, _ in k.exclusions]
            named, used = _index_columns(params), {e.name for e in params if e.name} | functions.column_refs([k.where_clause, *(e.expr for e in params)])
        else:
            named = [column] if column else [x.sval for x in k.keys or ()]
            used = set(named)
            if (key := (tuple(named), tuple(including))) in seen:       # one index does for both
                continue
            seen.add(key)
        first = None if k.contype == _CONSTR.CONSTR_PRIMARY else joined([*named, *including])
        name = f"{schema}.{k.conname}" if k.conname else _free(o, resolver, schema, bare, first, _KEYS[k.contype], True)
        _add(o, resolver, name, Own(table, "i", frozenset({*used, *including}), name.rpartition(".")[2], deferrable=id(k) in later,
                                    primary=frozenset(named) if k.contype == _CONSTR.CONSTR_PRIMARY else frozenset()))


def _alter(o: "ScriptObjects", node: Any, resolver: "Resolver", before: list[str] | None) -> None:
    if node.objtype != enums.ObjectType.OBJECT_TABLE:
        return
    table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    schema = table.rpartition(".")[0]
    if schema == "pg_temp":
        return
    keys: list[tuple[Any, str | None]] = []
    dropped = {k.name for k in node.cmds if k.subtype == _AT.AT_DropColumn}
    for k in node.cmds:
        if k.subtype == _AT.AT_AddColumn:
            if k.missing_ok and k.def_.colname in (before or ()) and k.def_.colname not in dropped:
                continue
            if k.missing_ok and before is None:
                o.unnamed_in.add(schema)
                continue
            _sequence(o, resolver, table, k.def_)
            keys += [(c, k.def_.colname) for c in k.def_.constraints or ()]
        elif k.subtype == _AT.AT_AddConstraint:
            keys.append((k.def_, None))
        elif k.subtype == _AT.AT_AddIdentity:
            _new_sequence(o, resolver, table, k.name, k.def_.options, True)
        elif k.subtype == _AT.AT_AttachPartition:
            o.unnamed_in.add(resolver.relation(TableRef(k.def_.name.relname, k.def_.name.schemaname))[0].rpartition(".")[0])
    if any(c.contype in _KEYS for c, _ in keys) and _partitioned(o, resolver, table):
        o.unnamed_in.add(schema)
    later = deferrable(k for k, _ in keys)
    for one in keys:            # each is a command of its own: two equal ones make two indexes
        _keys(o, resolver, table, [one], later)


def moved(o: "ScriptObjects", resolver: "Resolver", old: str, new: str) -> None:
    """A table, index or sequence has another name or schema."""
    if old in o.owned:
        _moved(o, resolver, old, new)
    schema = new.rpartition(".")[0]
    for name, own in [(n, x) for n, x in o.owned.items() if x.table == old]:
        o.owned[name] = replace(own, table=new)
        if name in o.index_tables:
            o.index_tables[name] = new
        if (to := f"{schema}.{name.rpartition('.')[2]}") != name:
            _moved(o, resolver, name, to)


def _moved(o: "ScriptObjects", resolver: "Resolver", old: str, new: str) -> None:
    """An index of a constraint has the constraint's name, and both change together."""
    own = o.owned.pop(old)
    was, now = own.constraint, new.rpartition(".")[2]
    if was is not None and was != now:
        o.constraint_renamed(own.table, was, now)
        own = replace(own, constraint=now)
    o.created.discard(old)
    o.dropped.add(old)
    o.index_tables.pop(old, None)
    if old in o.new_indexes:
        o.new_indexes[new] = o.new_indexes.pop(old)
    _add(o, resolver, new, own)


__all__ = ["Own", "below_unsure", "column_renamed", "constraints_in", "deferrable", "joined", "moved", "note", "object_name", "of_snapshot", "primary_key", "with_column", "with_constraint"]
