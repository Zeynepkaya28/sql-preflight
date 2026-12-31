"""The functions a script makes, and what uses them: DROP FUNCTION is refused while a view, a default, a CHECK, a generated column,
an index, a trigger, a policy or a rule calls the function, and a call of one that is gone fails.

PostgreSQL records what an expression calls and which types the arguments and the result have, but not what a body written as a
string uses (https://www.postgresql.org/docs/18/ddl-depend.html). Measured on PostgreSQL 18 (tests/test_against_postgres.py).

Not followed: which of several functions with the same name and number of arguments a call means, and aggregates that the script
makes more than once under one name.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.analyzers import catalog, refused_types, type_names
from preflight.analyzers.refused_clauses import _all
from preflight.i18n import msg
from preflight.metadata.models import Dependency
from preflight.parser.models import ObjectName, TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

_OBJ, _C, _AT, _MODE = enums.ObjectType, enums.ConstrType, enums.AlterTableType, enums.FunctionParameterMode
_KINDS = {_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE, _OBJ.OBJECT_ROUTINE}
_OUTPUTS = {_MODE.FUNC_PARAM_OUT, _MODE.FUNC_PARAM_TABLE}


def _bare(identity: str) -> str:
    return identity.partition("(")[0].rpartition(".")[2]


def _type(text: str, resolver: "Resolver") -> str:
    """As format_type writes it."""
    known = catalog.type_of(text, resolver)
    return catalog.shown(known) if known in catalog.types() and resolver.domain(text) is None else resolver.type_name(text)


def signature(node: Any, resolver: "Resolver", full: str | None = None) -> str:
    full = full or resolver.new_name(TableRef.parse(ObjectName(p.sval for p in node.funcname)))
    return f"{full}({', '.join(_type(RawStream()(p.argType), resolver) for p in node.parameters or () if p.mode not in _OUTPUTS)})"


def arguments(function: Any, resolver: "Resolver") -> str | None:
    """The argument types of a function of the snapshot, as ``signature`` ends; None when its definition cannot be read."""
    try:
        node = type_names.definition(parse_sql(function.definition)[0].stmt, resolver)
    except (ParseError, IndexError):
        return None
    return signature(node, resolver, f"{function.schema}.{function.name}").partition("(")[2]


# --------------------------------------------------------------------------- following the script


def note(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """Called when the rest of the statement has been noted."""
    if isinstance(node, ast.CreateFunctionStmt):
        _create(o, node, resolver)
    elif isinstance(node, ast.DefineStmt) and node.kind == _OBJ.OBJECT_AGGREGATE:
        name = node.defnames[-1].sval
        o.aggregates_made[name] = o.aggregates_made.get(name, 0) + 1
        o.functions_absent.discard(name)
    elif isinstance(node, ast.DropStmt) and node.removeType in _KINDS:
        for given in node.objects:
            for identity in _meant(o, given, resolver):
                gone(o, identity)
            _look(o, given.objname[-1].sval, resolver)
    elif isinstance(node, ast.DropStmt) and node.removeType == _OBJ.OBJECT_AGGREGATE:
        for name in (x.objname[-1].sval for x in node.objects):
            if o.aggregates_made.pop(name, 0) == 1:
                o.functions_created.discard(name)
                o.other_functions_created.discard(name)
                _look(o, name, resolver)
    elif isinstance(node, (ast.RenameStmt, ast.AlterObjectSchemaStmt)) and (node.renameType if isinstance(node, ast.RenameStmt) else node.objectType) in _KINDS:
        for identity in _meant(o, node.object, resolver):
            full, _, args = identity.partition("(")
            schema, _, bare = full.rpartition(".")
            now = f"{schema}.{node.newname}({args}" if isinstance(node, ast.RenameStmt) else f"{node.newschema}.{bare}({args}"
            made = o.made_functions[now] = o.made_functions.pop(identity)
            o.new_functions = [(name, x) for name, x in o.new_functions if x is not made] + [(now.partition("(")[0], made)]
            if _bare(now) not in o.aggregates_made and not any(k.rpartition("/")[0].rpartition(".")[2] == _bare(now) for k in resolver.snapshot.function_volatility or ()):
                o.other_functions_created.discard(_bare(now))
            o.edges = [replace(e, on=now) if (e.on_kind, e.on) == ("function", identity) else replace(e, name=now) if (e.kind, e.name) == ("function", identity) else e
                       for e in o.edges]
            o.functions_absent.discard(_bare(now))
        if isinstance(node, ast.RenameStmt):
            o.functions_absent.discard(node.newname)
            _look(o, node.object.objname[-1].sval, resolver, renamed=True)
    else:
        for (kind, name, relation), expression in _uses(o, node, resolver):
            for on in dict.fromkeys(_called(o, expression, resolver)):
                o.edges.append(Dependency(kind, name, relation, "function", on))


def follows(o: "ScriptObjects", node: Any, resolver: "Resolver") -> bool:
    """Whether DROP or ALTER only names functions that the script made: what is left is known then."""
    given = node.objects if isinstance(node, ast.DropStmt) else [node.object]
    return all(isinstance(x, ast.ObjectWithArgs) and _meant(o, x, resolver) and not resolver.functions_by_name.get(x.objname[-1].sval) for x in given or ())


def another(o: "ScriptObjects", given: Any, resolver: "Resolver") -> bool:
    """Whether name(arguments) does not mean the function that the snapshot has under the name: it is one of the script, or the
    arguments are others."""
    if _meant(o, given, resolver):
        return True
    if given.args_unspecified:
        return False
    *schema, name = [p.sval for p in given.objname]
    wanted = ", ".join(_type(RawStream()(t), resolver) for t in given.objargs or ())
    for f in resolver.functions_by_name.get(name, ()):
        if schema and f.schema != schema[0]:
            continue
        if arguments(f, resolver) in {None, f"{wanted})"}:
            return False
    return True


def runs(node: Any, stmt: Any) -> bool:
    """Whether the statement runs the functions it names, or only keeps the expression."""
    if isinstance(node, ast.CreateTableAsStmt):
        return not node.into.skipData
    return stmt.statement_type != "EXPLAIN" and not isinstance(node, (
        ast.CreateStmt, ast.ViewStmt, ast.CreatePolicyStmt, ast.AlterPolicyStmt, ast.RuleStmt, ast.CreateTrigStmt, ast.CreateFunctionStmt,
        ast.PrepareStmt, ast.CreateDomainStmt))


def not_quiet(o: "ScriptObjects", names: Iterable[str]) -> list[str]:
    """Without the functions that the script declares IMMUTABLE or STABLE: PostgreSQL does not let those write
    (https://www.postgresql.org/docs/18/xfunc-volatility.html)."""
    def quiet(name: str) -> bool:
        made = [node for x, node in o.made_functions.items() if _bare(x) == name.rpartition(".")[2]]
        return bool(made) and name.rpartition(".")[2] not in o.other_functions_created and all(
            any(x.defname == "volatility" and x.arg.sval in {"immutable", "stable"} for x in node.options or ()) for node in made)
    return [n for n in names if not quiet(n)]


def gone(o: "ScriptObjects", identity: str) -> None:
    if o.made_functions.pop(identity, None) is None:
        return
    full = identity.partition("(")[0]
    o.edges = [e for e in o.edges if (e.kind, e.name) != ("function", identity) and (e.on_kind, e.on) != ("function", identity)]
    o.new_functions = [(name, node) for name, node in o.new_functions if name != full or not _same(node, identity)]
    if not any(_bare(x) == _bare(identity) for x in o.made_functions):
        o.functions_created.discard(_bare(identity))


def _same(node: Any, identity: str) -> bool:
    return len([p for p in node.parameters or () if p.mode not in _OUTPUTS]) == _count(identity)


def _count(identity: str) -> int:
    args = identity.partition("(")[2].removesuffix(")")
    return args.count(",") + 1 if args.strip() else 0


def _look(o: "ScriptObjects", name: str, resolver: "Resolver", renamed: bool = False) -> None:
    """Whether a function with that name is left anywhere."""
    if name in o.aggregates_made or any(_bare(x) == name for x in o.made_functions) or resolver.snapshot.function_volatility is None \
            or getattr(resolver.snapshot, "other_functions", None) is None:
        return
    there = {k.rpartition("/")[0] for k in resolver.snapshot.function_volatility if k.rpartition("/")[0].rpartition(".")[2] == name}
    there |= {f for f in resolver.snapshot.other_functions if f.rpartition(".")[2] == name}
    if not there - o.functions_gone - (o.functions_moved if renamed else set()):
        o.functions_absent.add(name)


def _create(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    identity = signature(node, resolver)
    o.edges = [e for e in o.edges if (e.kind, e.name) != ("function", identity)]
    o.made_functions[identity] = node
    o.functions_absent.discard(_bare(identity))
    types = [p.argType for p in node.parameters or ()] + ([node.returnType] if node.returnType is not None else [])
    types += [n for n in _all(node.sql_body) if isinstance(n, ast.TypeName)]
    for wanted in dict.fromkeys(filter(None, (refused_types.used_type(o, resolver, _written(t)) for t in types))):
        o.edges.append(Dependency("function", identity, None, *wanted))
    for on in dict.fromkeys(_called(o, [node.sql_body, *(p.defexpr for p in node.parameters or ())], resolver)):
        if on != identity:
            o.edges.append(Dependency("function", identity, None, "function", on))


def _written(type_name: Any) -> str:
    return RawStream()(type_name).removeprefix("SETOF ").removeprefix("setof ")


def _meant(o: "ScriptObjects", given: Any, resolver: "Resolver") -> list[str]:
    """The script's functions that name(arguments) means."""
    *schema, name = [p.sval for p in given.objname]
    found = [x for x in o.made_functions if _bare(x) == name and (not schema or x.startswith(f"{schema[0]}."))]
    if given.args_unspecified:
        return found
    wanted = ", ".join(_type(RawStream()(t), resolver) for t in given.objargs or ())
    return [x for x in found if x.partition("(")[2] == f"{wanted})"]


def _uses(o: "ScriptObjects", node: Any, resolver: "Resolver") -> Iterable[tuple[tuple[str, str, str | None], Any]]:
    """(what the statement makes, the expression it keeps)."""
    def of(relation: Any) -> str:
        return resolver.relation(TableRef(relation.relname, relation.schemaname))[0]

    if isinstance(node, ast.ViewStmt) and node.view.relpersistence != "t":
        yield ("view", node.view.relname, resolver.new_name(TableRef(node.view.relname, node.view.schemaname))), node.query
    elif isinstance(node, ast.CreateTableAsStmt) and node.objtype == _OBJ.OBJECT_MATVIEW:
        yield ("materialized view", node.into.rel.relname, resolver.new_name(TableRef(node.into.rel.relname, node.into.rel.schemaname))), node.query
    elif isinstance(node, ast.CreateStmt) and node.relation.relpersistence != "t":
        table = resolver.new_name(TableRef(node.relation.relname, node.relation.schemaname))
        for e in node.tableElts or ():
            yield from _of_table(o, table, e)
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == _OBJ.OBJECT_TABLE:
        table = of(node.relation)
        for k in node.cmds:
            if k.subtype in {_AT.AT_AddColumn, _AT.AT_AddConstraint}:
                yield from _of_table(o, table, k.def_)
            elif k.subtype == _AT.AT_ColumnDefault and k.def_ is not None:
                yield ("default", k.name, table), k.def_
            elif k.subtype == _AT.AT_SetExpression:
                yield ("generated column", k.name, table), k.def_
    elif isinstance(node, ast.IndexStmt):
        name = next((n for n, x in o.new_indexes.items() if x is node), None)
        if name is not None:
            yield ("index", name.rpartition(".")[2], name), [node.whereClause, *(e.expr for e in node.indexParams or ())]
    elif isinstance(node, ast.CreateTrigStmt):
        yield ("trigger", node.trigname, of(node.relation)), [ast.FuncCall(funcname=node.funcname), node.whenClause]
    elif isinstance(node, ast.CreatePolicyStmt):
        yield ("policy", node.policy_name, of(node.table)), [node.qual, node.with_check]
    elif isinstance(node, ast.RuleStmt):
        yield ("rule", node.rulename, of(node.relation)), [node.whereClause, node.actions]


def _of_table(o: "ScriptObjects", table: str, e: Any) -> Iterable[tuple[tuple[str, str, str | None], Any]]:
    column = e.colname if isinstance(e, ast.ColumnDef) else None
    for k in (e.constraints or ()) if column is not None else [e] if isinstance(e, ast.Constraint) else ():
        if k.contype == _C.CONSTR_DEFAULT and column is not None:
            yield ("default", column, table), k.raw_expr
        elif k.contype == _C.CONSTR_GENERATED and column is not None:
            yield ("generated column", column, table), k.raw_expr
        elif k.contype == _C.CONSTR_CHECK:
            text = RawStream()(k.raw_expr)
            name = k.conname or next((n for n, x in o.table_constraints.get(table, {}).items() if x.text == text), "CHECK")
            yield ("constraint", name, table), k.raw_expr


def _called(o: "ScriptObjects", expression: Any, resolver: "Resolver") -> Iterable[str]:
    """The functions of the database and the script that an expression calls, when there is only one candidate."""
    for n in _all(expression):
        if not isinstance(n, ast.FuncCall):
            continue
        *schema, name = [p.sval for p in n.funcname]
        if catalog.functions(name) and not schema:
            continue
        found = {x: node for x, node in o.made_functions.items() if _bare(x) == name and (not schema or x.startswith(f"{schema[0]}."))}
        for f in resolver.functions_by_name.get(name, ()):
            if (schema and f.schema != schema[0]) or f"{f.schema}.{name}" in o.functions_gone | o.functions_moved:
                continue
            try:
                node = parse_sql(f.definition)[0].stmt
            except (ParseError, IndexError):
                found = {}
                break
            found.setdefault(signature(node, resolver, f"{f.schema}.{name}"), node)
        if len(found) > 1:
            found = {x: node for x, node in found.items() if _count(x) == len(n.args or ())}
        if len(found) == 1:
            yield next(iter(found))


# --------------------------------------------------------------------------- what PostgreSQL refuses


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.DropStmt) and not node.missing_ok and node.removeType in {_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE}:
        given, wanted = node.objects, node.removeType == _OBJ.OBJECT_PROCEDURE
    elif isinstance(node, ast.RenameStmt) and not node.missing_ok and node.renameType in {_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE}:
        given, wanted = [node.object], node.renameType == _OBJ.OBJECT_PROCEDURE
    elif isinstance(node, ast.AlterFunctionStmt) and node.objtype in {_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE}:
        given, wanted = [node.func], node.objtype == _OBJ.OBJECT_PROCEDURE
    else:
        return
    for x in given:
        name = x.objname[-1].sval
        if name in c.o.functions_absent:
            c.fails("DOES_NOT_EXIST", msg(f"{name} fonksiyonu betiğin bu noktasında yok (düşürüldü ya da adı değişti); ifade hata verir.",
                                          f"The function {name} is not there at this point of the script (dropped or renamed); the statement fails."))
            continue
        found = _meant(c.o, x, c.r)
        if found and not c.r.functions_by_name.get(name) and all(bool(c.o.made_functions[i].is_procedure) != wanted for i in found):
            tr, en = ("bir fonksiyon", "a function") if wanted else ("bir prosedür", "a procedure")
            c.fails("WRONG_OBJECT_KIND", msg(f"{found[0]} {tr}; ifade hata verir.", f"{found[0]} is {en}; the statement fails."))


def only_procedures(o: "ScriptObjects", name: str) -> bool:
    """Whether every function of the script with that name is a procedure."""
    found = [node for x, node in o.made_functions.items() if _bare(x) == name]
    return bool(found) and all(node.is_procedure for node in found)


__all__ = ["check", "gone", "note", "only_procedures"]
