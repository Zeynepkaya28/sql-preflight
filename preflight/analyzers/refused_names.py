"""Names in a statement that nothing in the database has: roles, types, functions, tablespaces and policies.

Part of refused.py. The snapshot has these names for every schema, also for the ones it does not describe
(Snapshot.roles, type_names, function_volatility, other_functions, tablespaces, policies); a snapshot from an older version
does not, and then nothing is reported. Only the name counts: a function with other argument types, or one in a schema that is
not in search_path, is not reported. Measured on PostgreSQL 18 (tests/test_refused_names.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Iterable

from pglast import ast, enums

from preflight.analyzers import own_functions
from preflight.analyzers.dependents import serial
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_KINDS = enums.ObjectType
_FUNCTIONS = {_KINDS.OBJECT_FUNCTION, _KINDS.OBJECT_PROCEDURE, _KINDS.OBJECT_ROUTINE, _KINDS.OBJECT_AGGREGATE}


def check(c: "_Check", node: Any) -> None:
    nodes = list(_all(node))
    _roles(c, node, nodes)
    _tablespaces(c, node, nodes)
    _types(c, node, nodes)
    _functions(c, node, nodes)
    _policies(c, node)


def _not_there(c: "_Check", tr: str, en: str) -> None:
    c.fails("DOES_NOT_EXIST", msg(f"{tr} snapshot'ta ve betikte yok; ifade hata verir.", f"{en} is neither in the snapshot nor in the script; the statement fails."))


# ----------------------------------------------------------------- roles and tablespaces


def _roles(c: "_Check", node: Any, nodes: list[Any]) -> None:
    known = getattr(c.r.snapshot, "roles", None)
    if known is None:
        return
    there = {*known, *(n for n, made in c.o.roles_changed.items() if made)} - {n for n, made in c.o.roles_changed.items() if not made}
    made = node.role if isinstance(node, ast.CreateRoleStmt) else node.newname if isinstance(node, ast.RenameStmt) and node.renameType == _KINDS.OBJECT_ROLE else None
    if made in there:
        c.exists(msg(f"{made} rolü", f"The role {made}"))
    elif made is not None and made.startswith("pg_"):
        c.fails("RESERVED_NAME", msg(f"pg_ ile başlayan rol adları PostgreSQL'e ayrılmış ({made}); ifade hata verir.",
                                     f"Role names that start with pg_ are reserved for PostgreSQL ({made}); the statement fails."))
    wanted = []
    if not (isinstance(node, ast.DropRoleStmt) and node.missing_ok) and not getattr(node, "if_not_exists", False):
        wanted = [n.rolename for n in nodes if isinstance(n, ast.RoleSpec) and n.roletype == enums.RoleSpecType.ROLESPEC_CSTRING]
    if isinstance(node, ast.GrantRoleStmt):
        wanted += [p.priv_name for p in node.granted_roles if p.priv_name]
    elif isinstance(node, ast.CommentStmt) and node.objtype == _KINDS.OBJECT_ROLE:
        wanted.append(node.object.sval)
    elif isinstance(node, ast.RenameStmt) and node.renameType == _KINDS.OBJECT_ROLE:
        wanted.append(node.subname)
    elif isinstance(node, ast.VariableSetStmt) and node.name in {"role", "session_authorization"} and node.args:
        value = getattr(getattr(node.args[0], "val", None), "sval", None)
        wanted += [value] if value and not (node.name == "role" and value.lower() == "none") else []
    for name in dict.fromkeys(wanted):
        if name not in there:
            _not_there(c, f"{name} rolü", f"The role {name}")


def _tablespaces(c: "_Check", node: Any, nodes: list[Any]) -> None:
    known = getattr(c.r.snapshot, "tablespaces", None)
    if known is None:
        return
    changed = c.o.tablespaces_changed
    there = {*known, *(n for n, made in changed.items() if made)} - {n for n, made in changed.items() if not made}
    if isinstance(node, ast.CreateTableSpaceStmt):
        if node.tablespacename in there:
            c.exists(msg(f"{node.tablespacename} tablespace'i", f"The tablespace {node.tablespacename}"))
        return
    wanted = []
    for n in nodes:
        if isinstance(n, ast.CreateStmt):
            wanted.append(n.tablespacename)
        elif isinstance(n, ast.IndexStmt):
            wanted.append(n.tableSpace)
        elif isinstance(n, ast.IntoClause):
            wanted.append(n.tableSpaceName)
        elif isinstance(n, ast.Constraint):
            wanted.append(n.indexspace)
        elif isinstance(n, ast.AlterTableCmd) and n.subtype == enums.AlterTableType.AT_SetTableSpace:
            wanted.append(n.name)
        elif isinstance(n, ast.AlterTableMoveAllStmt):
            wanted += [n.orig_tablespacename, n.new_tablespacename]
        elif isinstance(n, ast.DefElem) and n.defname == "tablespace" and isinstance(node, ast.ReindexStmt):
            wanted.append(getattr(n.arg, "sval", None))
        elif isinstance(n, ast.DropTableSpaceStmt) and not n.missing_ok:
            wanted.append(n.tablespacename)
        elif isinstance(n, ast.VariableSetStmt) and n.name == "default_tablespace" and n.args:
            wanted.append(getattr(getattr(n.args[0], "val", None), "sval", None))
    for name in dict.fromkeys(w for w in wanted if w):
        if name not in there:
            _not_there(c, f"{name} tablespace'i", f"The tablespace {name}")


# ----------------------------------------------------------------- types


def _types(c: "_Check", node: Any, nodes: list[Any]) -> None:
    known = getattr(c.r.snapshot, "type_names", None)
    if known is None:
        return
    wanted: list[tuple[str, ...]] = []
    if isinstance(node, ast.DefineStmt):
        # the arguments of the other kinds are functions and options written like types
        nodes = [d.arg for d in node.definition or () if node.kind == _KINDS.OBJECT_TYPE and d.defname == "subtype"]
    elif isinstance(node, (ast.AlterTSDictionaryStmt, ast.AlterOperatorStmt, ast.AlterTypeStmt)):     # their options are written like types
        nodes = _all(getattr(node, "opername", None))
    elif isinstance(node, ast.CreateRangeStmt):         # its other parameters are written like types too
        nodes = [d.arg for d in node.params or () if d.defname == "subtype"]
    elif isinstance(node, ast.CreateFunctionStmt):
        language = next((o.arg.sval for o in node.options or () if o.defname == "language"), "sql")
        if language.lower() in {"c", "internal"}:
            return          # a type that is not there is created as a shell type
    elif isinstance(node, (ast.DropStmt, ast.RenameStmt)) and node.missing_ok:
        return
    columns = {id(n.typeName) for n in nodes if isinstance(n, ast.ColumnDef)} if isinstance(node, (ast.CreateStmt, ast.AlterTableStmt)) else set()
    if isinstance(node, ast.AlterTableStmt):
        columns -= {id(s.def_.typeName) for s in node.cmds if s.subtype == enums.AlterTableType.AT_AlterColumnType}
    for n in nodes:
        if isinstance(n, ast.TypeName) and n.names and not n.pct_type:
            name = tuple(p.sval for p in n.names)
            if not (id(n) in columns and len(name) == 1 and serial(name[0])):
                wanted.append(name)
    if isinstance(node, ast.AlterEnumStmt):
        wanted.append(tuple(p.sval for p in node.typeName))
    elif isinstance(node, ast.RenameStmt) and node.renameType in {_KINDS.OBJECT_TYPE, _KINDS.OBJECT_DOMAIN} and isinstance(node.object, (list, tuple)):
        wanted.append(tuple(p.sval for p in node.object))
    elif (isinstance(node, ast.AlterTableStmt) and node.objtype == _KINDS.OBJECT_TYPE) or (
            isinstance(node, ast.RenameStmt) and node.renameType == _KINDS.OBJECT_ATTRIBUTE and node.relationType == _KINDS.OBJECT_TYPE):
        wanted.append(tuple(p for p in (node.relation.schemaname, node.relation.relname) if p))
    elif isinstance(node, ast.AlterDomainStmt) and not node.missing_ok:
        wanted.append(tuple(p.sval for p in node.typeName))
    if not wanted:
        return
    there, bare = _bare_too(c, "types", lambda: set(known))
    new = {*c.o.created_types, *c.o.created, *(f"pg_temp.{t}" for t in c.o.temporary)}
    if dropped := c.o.dropped_types - c.o.created_types:
        there = there - dropped
        bare = {n.partition(".")[2] for n in there}
    there, bare = there | new, bare | {n.partition(".")[2] for n in new}
    if c.r.unknown_path is None and not c.r.other_paths and not c.r.uncovered:         # those that moved out of the search_path
        moved = {t.partition(".")[2] for t in c.o.dropped_types} & bare
        bare = bare - {n for n in moved if not any(f"{s}.{n}" in there for s in ("pg_temp", "pg_catalog", *c.r.search_path))}
    for name in dict.fromkeys(wanted):
        if name[-1].startswith("_") or "multirange" in name[-1]:
            continue            # the names PostgreSQL makes up for array and multirange types
        if len(name) > 2 or (".".join(name) in there if len(name) == 2 else name[0] in bare):
            continue
        if len(name) == 1 and name[0] in {t.partition(".")[2] for t in c.o.dropped_types} and isinstance(node, ast.DropStmt):
            continue            # reported by refused.py
        if isinstance(node, ast.DropStmt) and ".".join(name) in c.o.dropped_types:
            continue
        _not_there(c, f"{'.'.join(name)} tipi", f"The type {'.'.join(name)}")


# ----------------------------------------------------------------- functions


def _functions(c: "_Check", node: Any, nodes: list[Any]) -> None:
    volatility, others = c.r.volatility_by_name, getattr(c.r.snapshot, "other_functions", None)
    if volatility is None or others is None:
        return
    wanted: list[tuple[tuple[str, ...], bool]] = []         # (name, whether "f(x)" may also be a column or a type)
    for n in nodes:
        if isinstance(n, ast.FuncCall):
            wanted.append((tuple(p.sval for p in n.funcname), len(n.args or ()) == 1))
        elif isinstance(n, (ast.CreateTrigStmt, ast.CreateEventTrigStmt)):
            wanted.append((tuple(p.sval for p in n.funcname), False))
    objects: Iterable[Any] = ()
    if isinstance(node, ast.GrantStmt) and node.objtype in _FUNCTIONS and node.targtype == enums.GrantTargetType.ACL_TARGET_OBJECT:
        objects = node.objects or ()
    elif isinstance(node, ast.CommentStmt) and node.objtype in _FUNCTIONS:
        objects = [node.object]
    wanted += [(tuple(p.sval for p in o.objname), False) for o in objects if isinstance(o, ast.ObjectWithArgs)]
    if not wanted:
        return
    gone = c.o.functions_gone - c.o.functions_moved
    full, bare = _bare_too(c, "functions", lambda: {f"{schema}.{name}" for name, schemas in volatility.items() for schema in schemas} | set(others))
    if gone:
        full = full - gone
        bare = {f.partition(".")[2] for f in full}
    for name, short in dict.fromkeys(wanted):
        if own_functions.only_procedures(c.o, name[-1]) and name[-1] not in bare and not isinstance(node, (ast.CallStmt, ast.CommentStmt, ast.GrantStmt)):
            c.fails("WRONG_OBJECT_KIND", msg(f"{'.'.join(name)} bir prosedür; CALL ile çağrılır, ifade hata verir.", f"{'.'.join(name)} is a procedure and needs CALL; the statement fails."))
            continue
        if name[-1] in c.o.functions_absent and not (short and (name[-1] in _type_names(c) or name[-1] in _column_names(c))):
            _not_there(c, f"{'.'.join(name)} fonksiyonu", f"The function {'.'.join(name)}")
            continue
        if len(name) > 2 or name[-1] in c.o.functions_created | c.r.functions_in_script or "multirange" in name[-1]:
            continue
        if ".".join(name) in full if len(name) == 2 else name[0] in bare:
            continue
        if name[0] == "information_schema" and len(name) == 2:
            continue            # the snapshot does not have them
        if len(name) == 2 and c.o.functions_changed and name[1] in bare:
            continue            # moved to another schema, perhaps
        if short and len(name) == 1 and (name[0] in _type_names(c) or name[0] in _column_names(c)):
            continue
        _not_there(c, f"{'.'.join(name)} fonksiyonu", f"The function {'.'.join(name)}")


def _bare_too(c: "_Check", kind: str, full: Callable[[], set[str]]) -> tuple[set[str], set[str]]:
    """The names of the snapshot with and without their schema; there are thousands, so they are put together once per script."""
    if kind not in c.r.name_sets:
        names = full()
        c.r.name_sets[kind] = names, {n.partition(".")[2] for n in names}
    return c.r.name_sets[kind]


def _type_names(c: "_Check") -> set[str]:
    return {t.partition(".")[2] for t in (*(getattr(c.r.snapshot, "type_names", None) or ()), *c.o.created_types)}


def _column_names(c: "_Check") -> set[str]:
    """"f(row)" also reads the column f of the row (https://www.postgresql.org/docs/18/rowtypes.html#ROWTYPES-USAGE)."""
    out = {x.name for t in c.r.snapshot.tables for x in t.columns} | {x for v in c.r.snapshot.views for x, _ in v.columns or ()}
    return out | {x for columns in c.o.columns.values() for x in columns or ()} | {a for t in c.r.snapshot.types for a, _ in t.attributes}


# ----------------------------------------------------------------- policies


def _policies(c: "_Check", node: Any) -> None:
    known = getattr(c.r.snapshot, "policies", None)
    if known is None:
        return
    name = new = None
    if isinstance(node, ast.CreatePolicyStmt):
        relation, new = node.table, node.policy_name
    elif isinstance(node, ast.AlterPolicyStmt):
        relation, name = node.table, node.policy_name
    elif isinstance(node, ast.RenameStmt) and node.renameType == _KINDS.OBJECT_POLICY and not node.missing_ok:
        relation, name, new = node.relation, node.subname, node.newname
    elif isinstance(node, ast.DropStmt) and node.removeType == _KINDS.OBJECT_POLICY and not node.missing_ok:
        *table, name = [p.sval for p in node.objects[0]]
        relation = ast.RangeVar(relname=table[-1], schemaname=table[0] if len(table) > 1 else None)
    elif isinstance(node, ast.CommentStmt) and node.objtype == _KINDS.OBJECT_POLICY:
        *table, name = [p.sval for p in node.object]
        relation = ast.RangeVar(relname=table[-1], schemaname=table[0] if len(table) > 1 else None)
    else:
        return
    on = c.r.relation(TableRef(relation.relname, relation.schemaname))[0]
    here = set(known.get(on, ())) if c.table(on) is not None else set()
    if c.table(on) is None and on not in c.o.created:
        return
    if name is not None and not c.o.has_named("POLICY", on, name, here):
        c.missing(f"{name} policy", on)
    elif new is not None and c.o.has_named("POLICY", on, new, here):
        c.exists(msg(f"{on} üzerinde {new} policy'si", f"The policy {new} on {on}"))


def _all(node: Any) -> Iterable[Any]:
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from _all(n)
    elif isinstance(node, ast.Node):
        yield node
        for attr in node:
            yield from _all(getattr(node, attr))


__all__ = ["check"]
