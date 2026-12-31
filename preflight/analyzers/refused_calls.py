"""Calls of functions and operators that do not exist for the types they are given: upper(5), length(id), now() - x > 5.

Part of refused_queries.py, with the same limits. PostgreSQL's own functions come from catalog.py, the database's own ones
from their definitions in the snapshot. A call is reported only when no function of that name takes the values, whatever the
schema; a value whose type is not known fits everywhere. CALL is checked the same way; a procedure's OUT parameters need a value
there too (https://www.postgresql.org/docs/18/sql-call.html). Not covered: VARIADIC arrays, functions of extensions and in C,
functions that the script alters, and a call that several functions fit equally well ("is not unique").
https://www.postgresql.org/docs/18/typeconv-func.html, https://www.postgresql.org/docs/18/typeconv-oper.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.analyzers import catalog, literals, type_names
from preflight.analyzers.catalog import QUOTED, Signature
from preflight.i18n import msg

if TYPE_CHECKING:
    from preflight.analyzers.refused_queries import Constant, Queries

_MODE = enums.FunctionParameterMode
_OUTPUTS = {_MODE.FUNC_PARAM_OUT, _MODE.FUNC_PARAM_TABLE}
_WIDTH = ["int2", "int4", "int8", "numeric", "float8"]


def check(q: "Queries", node: Any, given: "list[str | Constant | None]", procedure: bool = False) -> str | None:
    """Reports a call that no function fits; the type it returns. ``procedure``: it is that of a CALL."""
    *schema, name = [p.sval for p in node.funcname]
    if node.agg_star or node.func_variadic or len(schema) > 1:
        return None
    known = (procedures if procedure else signatures)(q, schema[0] if schema else None, name)
    if known is None:
        return None
    types = [q.typed(g) for g in given]
    names = tuple(a.name for a in node.args or () if isinstance(a, ast.NamedArgExpr))
    found = catalog.matching(tuple(known), types, names)
    written = [""] * (len(types) - len(names)) + [f"{n} => " for n in names]
    label = f"{name}({', '.join(n + catalog.shown(t) for n, t in zip(written, types))})"
    if not found:
        # f(x) is also written for x.f and for x::f
        if len(given) == 1 and not names and not procedure and (types[0] is None or _type_name(q, name)):
            return None
        hint = msg("Argümanların sayısını ve tiplerini kontrol edin; gerekiyorsa açıkça dönüştürün (::tip).",
                   "Check the number and the types of the arguments; convert them explicitly if that is what is meant (::type).")
        if names:
            hint = msg("Argümanların adlarını, sayısını ve tiplerini kontrol edin.", "Check the names, the number and the types of the arguments.")
        what = msg("prosedür", "procedure") if procedure else msg("fonksiyon", "function")
        q.mismatch(msg(f"{label} diye bir {what} yok", f"There is no {what} {label}"), msg("ifade hata verir. ", "the statement fails. ") + hint)
        return None
    kinds = {s.kind for s in found}
    if node.over is None and kinds == {"w"}:
        q.fails("NOT_ALLOWED_HERE", msg(f"{name}() bir pencere fonksiyonu, OVER olmadan kullanılamaz; ifade hata verir.",
                                        f"{name}() is a window function and needs OVER; the statement fails."))
    elif node.over is not None and kinds <= {"f", "s"}:
        q.fails("NOT_ALLOWED_HERE", msg(f"{name}() ne aggregate ne de pencere fonksiyonu, OVER ile kullanılamaz; ifade hata verir.",
                                        f"{name}() is neither an aggregate nor a window function and cannot have OVER; the statement fails."))
    found = catalog.best(found, types, names)
    if all(s.volatility in {"s", "v"} for s in found):
        q.not_immutable.append(name)
    if len(found) == 1:
        for value, wanted in zip(given, catalog.arguments(found[0], len(given), names) or ()):
            fixed = wanted.startswith("enum:") or (wanted in catalog.types() and catalog.types()[wanted].kind != "p")
            if fixed and getattr(value, "kind", None) == "string":
                q.readable(value.value, catalog.shown(wanted))
    result = catalog.result_of(found, types, names)
    return catalog.shown(result) if result is not None else None


def procedures(q: "Queries", schema: str | None, name: str, outputs: bool = True) -> list[Signature] | None:
    """Every procedure of that name, with or without its OUT parameters; None when they are not all known."""
    known = (getattr(q.r.snapshot, "other_names", None) or {}).get("procedure")
    new = [(full.rpartition(".")[0], node) for full, node in q.o.new_functions if full.rpartition(".")[2] == name]
    if known is None or q.o.opaque or name in q.o.other_functions_created or (name in q.o.functions_created and not new):
        return None
    old = [f"{f.schema}.{f.name}" for f in q.r.functions_by_name.get(name, ()) if schema in (None, f.schema)]
    own = [s for f in q.r.functions_by_name.get(name, ()) if schema in (None, f.schema) and (s := _own(q, f.definition, True, outputs)) is not None]
    there = [n for n in known if n.rpartition(".")[2] == name and schema in (None, n.rpartition(".")[0])]
    if (there and q.o.functions_changed) or len(own) != len(there) or not set(there) <= set(old):
        return None
    made = [s for at, node in new if schema in (None, at) and (s := _signature(q, node, True, outputs)) is not None]
    return [*own, *made] or None


def signatures(q: "Queries", schema: str | None, name: str) -> list[Signature] | None:
    """Every function of that name; None when they are not all known."""
    if name in q.o.other_functions_created or q.r.function_overloads is None:
        return None
    new = [(full.rpartition(".")[0], node) for full, node in q.o.new_functions if full.rpartition(".")[2] == name]
    if (name in q.o.functions_created or name in q.r.functions_in_script) and (not new or q.o.functions_changed):
        return None
    made = [_signature(q, node) for at, node in new if schema in (None, at)]
    if None in made:
        return None
    cache = q.r.name_sets.setdefault("signatures", {})
    key = schema, name, *sorted(q.o.type_names.items())
    if key not in cache:
        cache[key] = _signatures(q, schema, name)
    found = cache[key]
    if found is None or (q.o.functions_changed and any(s.volatility == "" for s in found)):
        return None
    return [*found, *made] or None


def returns_set(q: "Queries", node: Any) -> bool:
    *schema, name = [p.sval for p in node.funcname]
    known = signatures(q, schema[0] if schema else None, name) if len(schema) < 2 else None
    return known is not None and all(s.kind == "s" for s in known)


def _signatures(q: "Queries", schema: str | None, name: str) -> list[Signature] | None:
    others = getattr(q.r.snapshot, "other_functions", None)
    if others is None:
        return None
    out: list[Signature] = []
    for full, overloads in q.r.function_overloads.items():
        at, _, bare = full.rpartition(".")
        if bare != name or schema not in (None, at):
            continue
        if at == "pg_catalog":
            continue
        own = [_own(q, f.definition) for f in q.r.functions_by_name.get(name, ()) if f.schema == at]
        if None in own or {len(s.arguments) for s in own} != set(overloads):
            return None
        out += own
    if any(f.rpartition(".")[2] == name and not f.startswith("pg_catalog.") for f in others):
        return None
    if schema in (None, "pg_catalog") and (catalog.functions(name) or f"pg_catalog.{name}" in {*q.r.function_overloads, *others}):
        builtin = catalog.functions(name)
        there = q.r.function_overloads.get(f"pg_catalog.{name}", {})
        # an older PostgreSQL has other overloads of some functions
        if {len(s.arguments) for s in builtin if s.kind != "a"} != set(there) or any(s.kind == "a" for s in builtin) != (f"pg_catalog.{name}" in others):
            return None
        out += builtin
    return out


def _own(q: "Queries", definition: str, procedure: bool = False, outputs: bool = False) -> Signature | None:
    try:
        node = type_names.definition(parse_sql(definition)[0].stmt, q.r)
    except (ParseError, IndexError):
        return None
    return _signature(q, node, procedure, outputs)


def _signature(q: "Queries", node: Any, procedure: bool = False, outputs: bool = False) -> Signature | None:
    if not isinstance(node, ast.CreateFunctionStmt) or bool(node.is_procedure) != procedure:
        return None
    parameters = [p for p in node.parameters or () if outputs or p.mode not in _OUTPUTS]
    arguments = tuple(catalog.type_of(RawStream()(p.argType), q.r) or "any" for p in parameters)
    variadic = bool(parameters) and parameters[-1].mode == _MODE.FUNC_PARAM_VARIADIC
    result = node.returnType
    returned = catalog.type_of(RawStream()(result), q.r) if result is not None and not result.setof else None
    setof = result is not None and (result.setof or any(p.mode == _MODE.FUNC_PARAM_TABLE for p in node.parameters or ()))
    window = any(o.defname == "window" for o in node.options or ())
    return Signature(arguments, returned or "any", "w" if window else "s" if setof else "f", variadic, sum(p.defexpr is not None for p in parameters), "",
                     tuple(p.name or "" for p in parameters))


def _type_name(q: "Queries", name: str) -> bool:
    return name in catalog.types() or any(t.rpartition(".")[2] == name for t in getattr(q.r.snapshot, "type_names", None) or ()) or bool(q.o.created_types)


def operator_exists(op: str, types: list[str | None]) -> bool:
    """True also when a type is not known. pg_trgm has text % text."""
    if None in types or set(types) == {QUOTED} or (op == "%" and any(catalog.category(t) == "S" for t in types)):
        return True
    return bool(catalog.matching(catalog.operators(op), types))


def operator_result(op: str, types: list[str | None]) -> str | None:
    if None in types or set(types) == {QUOTED}:
        return None
    if len(types) == 2 and QUOTED in types:         # "assume it is the same type as the other argument for this check"
        types = [t for t in types if t != QUOTED] * 2
        found = [s for s in catalog.operators(op) if list(s.arguments) == types]
    else:
        found = catalog.matching(catalog.operators(op), types)
    result = catalog.result_of(found, types)
    if result is None and found and op in literals.ARITHMETIC and set(types) <= set(_WIDTH):
        result = max(types, key=_WIDTH.index)
    return catalog.shown(result) if result is not None else None


def named(q: "Queries", node: Any, procedure: bool = False) -> str | None:
    """How f(integer) in COMMENT, GRANT, ALTER or DROP FUNCTION and PROCEDURE is wrong: "missing", "several" or None."""
    *schema, name = [p.sval for p in node.objname]
    known = (procedures if procedure else signatures)(q, schema[0] if schema else None, name) if len(schema) < 2 else None
    if known is None or any(p.mode in _OUTPUTS for p in node.objfuncargs or ()):
        return None
    if node.args_unspecified:
        # without a schema the ones of the search_path count, and which of the schemas is on it is not looked at here
        return "several" if len(known) > 1 and schema else None
    types = [catalog.type_of(RawStream()(t), q.r) for t in node.objargs or ()]
    if None in types or any("any" in s.arguments for s in known if len(s.arguments) == len(types)):
        return None
    # a procedure with OUT parameters can be named with and without them: https://www.postgresql.org/docs/18/sql-dropprocedure.html
    if procedure:
        known = [*known, *(procedures(q, schema[0] if schema else None, name, outputs=False) or ())]
    return None if any(list(s.arguments) == types for s in known) else "missing"
