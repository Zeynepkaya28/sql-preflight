"""Which function a call resolves to, and whether calling it may write to tables.

A function can change data only if it is VOLATILE: STABLE and IMMUTABLE functions must not
modify the database (https://www.postgresql.org/docs/18/xfunc-volatility.html). The snapshot
has pg_proc.provolatile of every function (``Snapshot.function_volatility``), so a call is
resolved as PostgreSQL resolves it: an unqualified name along search_path, pg_catalog first
unless search_path names it elsewhere
(https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-SEARCH-PATH).

PostgreSQL picks among same-named functions by argument types first: abs(uuid) goes to a
user-defined public.abs(uuid) although pg_catalog comes first in search_path, because pg_catalog
has no abs(uuid) (measured on PostgreSQL 18; https://www.postgresql.org/docs/18/typeconv-func.html).
The argument types are not known here, so an unqualified call takes the most volatile function
of that name in any schema of search_path, a user schema over pg_catalog on a tie.

Built-in (pg_catalog) functions are taken not to write to user tables, VOLATILE ones included
(nextval(), random(), set_config() ...). Everything else that is VOLATILE, or whose volatility
is unknown (not in the snapshot, created or replaced earlier in the script), may write
anywhere.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable

from pglast import ast, parse_sql
from pglast.parser import ParseError

from preflight.i18n import msg
from preflight.parser.models import cut

# pg_proc.prokind = 'a' in pg_catalog, measured on PostgreSQL 18. function_volatility keeps
# prokind 'f' / 'w' only, so these names are not in it; aggregates never write.
BUILTIN_AGGREGATES = frozenset("""
    any_value array_agg avg bit_and bit_or bit_xor bool_and bool_or corr count covar_pop covar_samp
    cume_dist dense_rank every json_agg json_agg_strict json_object_agg json_object_agg_strict
    json_object_agg_unique json_object_agg_unique_strict jsonb_agg jsonb_agg_strict jsonb_object_agg
    jsonb_object_agg_strict jsonb_object_agg_unique jsonb_object_agg_unique_strict max min mode
    percent_rank percentile_cont percentile_disc range_agg range_intersect_agg rank regr_avgx regr_avgy
    regr_count regr_intercept regr_r2 regr_slope regr_sxx regr_sxy regr_syy stddev stddev_pop
    stddev_samp string_agg sum var_pop var_samp variance xmlagg
""".split())

_BODY_START = re.compile(r"^(AS |BEGIN ATOMIC)", re.M)
_RANK = {"i": 0, "s": 1, "v": 2}


def declared_volatility(definition: str) -> str:
    """"i" / "s" / "v" from a pg_get_functiondef header: IMMUTABLE and STABLE are printed,
    VOLATILE is the default and is not. https://www.postgresql.org/docs/18/sql-createfunction.html"""
    m = _BODY_START.search(definition)
    header = definition[:m.start()] if m else definition
    if re.search(r"^\s*IMMUTABLE\b", header, re.M):
        return "i"
    return "s" if re.search(r"^\s*STABLE\b", header, re.M) else "v"


def volatility_index(snapshot) -> dict[str, dict[int | None, str]] | None:
    """snapshot.function_volatility as "schema.name" -> {argument count: volatility}.
    Keys of snapshots from 0.4.11 have no "/N" suffix: their count is None (any)."""
    vol = getattr(snapshot, "function_volatility", None)
    if vol is None:
        return None
    index: dict[str, dict[int | None, str]] = {}
    for key, v in vol.items():
        base, slash, n = key.partition("/")
        # exact names: a schema such as "App" keeps its case in pg_namespace and in search_path
        index.setdefault(base, {})[int(n) if slash and n.isdigit() else None] = v
    return index


def search_path(resolver) -> list[str]:
    path = getattr(resolver, "search_path", None)
    return _with_catalog(["public"] if path is None else list(path))


def _with_catalog(path: list[str]) -> list[str]:
    return path if "pg_catalog" in path else ["pg_catalog", *path]


def search_paths(resolver) -> list[list[str]]:
    """search_path and, when the script leaves it open which one is in force, the other possible ones."""
    return [search_path(resolver), *(_with_catalog(list(p)) for p in getattr(resolver, "other_paths", ()))]


def lookup(index: dict[str, dict[int | None, str]], path: list[str], schema: str | None, name: str,
           nargs: int | None = None) -> tuple[str, str] | None:
    """(schema, provolatile) of the function a call may resolve to, or None when no schema has it.

    In each schema the overload with ``nargs`` arguments is used, or the most volatile one when
    none matches exactly (default / VARIADIC arguments) or the count is not known. A qualified
    call looks in its schema only. An unqualified one may reach any schema of search_path
    (argument types decide, not the order alone): the most volatile candidate wins, a user
    schema over pg_catalog on a tie."""
    found: list[tuple[str, str]] = []
    for sch in ([schema] if schema else path):
        overloads = index.get(f"{sch}.{name}")
        if overloads:
            v = (overloads.get(nargs) if nargs is not None else None) or overloads.get(None) \
                or max(overloads.values(), key=lambda x: _RANK.get(x, 2))
            found.append((sch, v))
    if not found:
        return None
    return max(found, key=lambda c: (_RANK.get(c[1], 2), c[0] != "pg_catalog"))


def split_name(qualified: str) -> tuple[str | None, str]:
    schema, dot, name = cut(qualified)
    return (schema or None) if dot else None, name


def created_function(sql: str) -> str | None:
    """Name of the function or procedure a CREATE [OR REPLACE] FUNCTION / PROCEDURE creates."""
    try:
        node = parse_sql(sql)[0].stmt
    except Exception:  # noqa: BLE001 - the statement parsed once already; be safe anyway
        return None
    if not isinstance(node, ast.CreateFunctionStmt):
        return None
    return ".".join(n.sval for n in node.funcname if isinstance(n, ast.String))


def calls(expression: str) -> list[tuple[str, int]]:
    """(name as written, number of arguments) of every function call in an SQL expression."""
    found: list[tuple[str, int]] = []

    def walk(n: Any) -> None:
        if isinstance(n, ast.FuncCall):
            found.append((".".join(p.sval for p in n.funcname), len(n.args or ())))
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    walk(parse_sql(f"SELECT {expression}")[0].stmt)
    return found


def may_write(names: Iterable[str], resolver, redefined: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """writing_calls along every search_path that may be in force."""
    names = list(names)
    found = (label for path in search_paths(resolver) for label in writing_calls(names, resolver.snapshot, path, redefined))
    return list(dict.fromkeys(found))


def writing_calls(names: Iterable[str], snapshot, path: list[str],
                  redefined: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Labels of the calls in ``names`` (ParsedStatement.functions_called) that may write to
    tables: VOLATILE functions outside pg_catalog and functions whose volatility is unknown.
    ``redefined``: bare names of functions created or replaced earlier in the script, whose
    snapshot entry (if any) no longer applies."""
    from preflight.parser.parse import PURE_BUILTINS

    index = volatility_index(snapshot)
    catalog_known = index is not None and any(k.startswith("pg_catalog.") for k in index)
    out: list[str] = []
    for qualified in dict.fromkeys(names):
        schema, name = split_name(qualified)
        builtin_name = schema in (None, "pg_catalog") and (
            name.lower() in PURE_BUILTINS or name in BUILTIN_AGGREGATES)
        if name in redefined:
            out.append(msg(f"{qualified}() (betikte yeniden tanımlanıyor)", f"{qualified}() (redefined in the script)"))
            continue
        if schema == "pg_catalog":
            continue
        if index is not None:
            hit = lookup(index, path, schema, name)
            if hit is not None:
                if hit[0] != "pg_catalog" and hit[1] == "v":
                    out.append(f"{hit[0]}.{name}() (VOLATILE)")
                continue
            # 0.4.11 snapshots have no pg_catalog entries: an unqualified name found in no user
            # schema is a built-in
            if builtin_name or (not catalog_known and schema is None):
                continue
            out.append(msg(f"{qualified}() (snapshot'ta yok, volatility bilinmiyor)",
                           f"{qualified}() (not in the snapshot, volatility unknown)"))
            continue
        defs = [f for f in getattr(snapshot, "functions", ()) if f.name == name and (schema is None or f.schema == schema)]
        if defs:
            if any(declared_volatility(f.definition) == "v" for f in defs):
                out.append(f"{defs[0].schema}.{name}() (VOLATILE)")
            continue
        if not builtin_name:
            out.append(msg(f"{qualified}() (volatility bilinmiyor)", f"{qualified}() (volatility unknown)"))
    return out


def named_sequences(sql: str, depended: bool = False) -> list[str]:
    """The sequences of nextval('name') and setval('name', ...); one that is not a constant is not found. ``depended``: only
    those that a stored expression depends on, which one written as nextval('name'::text) does not
    (https://www.postgresql.org/docs/18/functions-sequence.html)."""
    if "nextval" not in sql.lower() and "setval" not in sql.lower():
        return []
    found: list[str] = []

    def walk(n: Any) -> None:
        if isinstance(n, ast.FuncCall) and n.funcname[-1].sval in {"nextval", "setval"} and n.args:
            arg = n.args[0].arg if isinstance(n.args[0], ast.TypeCast) else n.args[0]
            late = isinstance(n.args[0], ast.TypeCast) and n.args[0].typeName.names[-1].sval != "regclass"
            if isinstance(arg, ast.A_Const) and isinstance(arg.val, ast.String) and not (depended and late):
                found.append(arg.val.sval.replace('"', ""))
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    walk(parse_sql(sql)[0].stmt)
    return found


def serial_columns(sql: str) -> list[tuple[Any, str]]:
    """(table, column) of nextval() and setval() of pg_get_serial_sequence('table', 'column'). The table is written like an
    identifier, the column is not: https://www.postgresql.org/docs/18/functions-info.html#FUNCTIONS-INFO-CATALOG"""
    from preflight.parser import parse

    if "pg_get_serial_sequence" not in sql.lower():
        return []
    found = []
    for call in _calls_of(sql, {"nextval", "setval"}):
        inner = _uncast(call.args[0]) if call.args else None
        if isinstance(inner, ast.FuncCall) and inner.funcname[-1].sval == "pg_get_serial_sequence" and len(inner.args or ()) == 2:
            table, column = (_constant(a) for a in inner.args)
            try:
                refs = parse(f"SELECT FROM {table}").statements[0].tables_read if table and column else []
            except (ParseError, IndexError):
                refs = []
            found += [(ref, column) for ref in refs[:1]]
    return found


# "map the contents of relational tables to XML values", and ts_stat(), which "executes the query": what they read is in a text
# https://www.postgresql.org/docs/18/functions-xml.html#FUNCTIONS-XML-MAPPING, textsearch-features.html#TEXTSEARCH-STATISTICS
_RUN_A_QUERY = {"query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "ts_stat"}
_READ_A_TABLE = {"table_to_xml", "table_to_xmlschema", "table_to_xml_and_xmlschema"}
_READ_MANY = {f"{what}_to_{form}" for what in ("schema", "database") for form in ("xml", "xmlschema", "xml_and_xmlschema")}


def queries_in_texts(sql: str) -> list[tuple[str, str | None]]:
    """(function, query) of the built-in functions that run a query given as a text; None when it is not a constant."""
    names = _RUN_A_QUERY | _READ_A_TABLE | _READ_MANY
    if not any(n in sql.lower() for n in ("_to_xml", "ts_stat")):
        return []
    found: list[tuple[str, str | None]] = []
    for call in _calls_of(sql, names):
        name = call.funcname[-1].sval
        named = [a for a in call.args or () if isinstance(a, ast.NamedArgExpr) and a.name in {"query", "tbl"}]
        text = _constant((named or call.args)[0]) if call.args else None
        if [p.sval for p in call.funcname[:-1]] not in ([], ["pg_catalog"]):
            continue
        query = None if text is None or name in _READ_MANY else f"SELECT * FROM {text}" if name in _READ_A_TABLE else text
        try:
            parse_sql(query or "")
        except ParseError:
            query = None
        found.append((name, query))
    return found


def _calls_of(sql: str, names: set[str]) -> list[Any]:
    found: list[Any] = []

    def walk(n: Any) -> None:
        if isinstance(n, ast.FuncCall) and n.funcname[-1].sval in names:
            found.append(n)
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    walk([s.stmt for s in parse_sql(sql)])
    return found


def _uncast(node: Any) -> Any:
    return _uncast(node.arg) if isinstance(node, (ast.TypeCast, ast.NamedArgExpr)) else node


def _constant(node: Any) -> str | None:
    value = getattr(_uncast(node), "val", None)
    return value.sval if isinstance(value, ast.String) else None


def body_of(function: Any) -> tuple[str, str | None]:
    """(language, source) of a function of the snapshot; the source is None when it is not a string (BEGIN ATOMIC)."""
    try:
        node = parse_sql(function.definition)[0].stmt
    except ParseError:
        return "?", None
    return written_body(node) if node.sql_body is None else (written_body(node)[0], None)


def written_body(node: ast.CreateFunctionStmt) -> tuple[str, str]:
    """(language, source) of a CREATE FUNCTION; a BEGIN ATOMIC or RETURN body as the statements it consists of."""
    from preflight.analyzers.triggers import with_header

    options = {o.defname: o.arg for o in node.options or ()}
    language = options["language"].sval.lower() if "language" in options else "sql"
    if node.sql_body is not None:
        return language, _atomic(node.sql_body)
    source = "".join(s.sval for s in options.get("as") or () if isinstance(s, ast.String))
    return language, with_header(node, source) if language == "plpgsql" else source


@functools.lru_cache(maxsize=2048)
def own_search_path(definition: str) -> tuple[str, ...] | None:
    """The search_path of the function's SET clause."""
    try:
        return path_of(parse_sql(definition)[0].stmt)
    except ParseError:
        return None


def path_of(node: ast.CreateFunctionStmt) -> tuple[str, ...] | None:
    for o in node.options or ():
        if o.defname == "set" and getattr(o.arg, "name", None) == "search_path":
            return tuple(a.val.sval for a in o.arg.args or () if isinstance(getattr(a, "val", None), ast.String))
    return None


def reads(names: Iterable[str], resolver, redefined: set[str] | frozenset[str] = frozenset(), lookup=None) -> tuple[list[tuple[str, str]], list[str]]:
    """The tables that the called user functions read, as (table, function), those of the functions they call included,
    and the functions whose body cannot be read. Only STABLE and IMMUTABLE functions of the snapshot: they cannot write
    (https://www.postgresql.org/docs/18/xfunc-volatility.html). Functions of extensions are not in the snapshot and not
    looked into."""
    from preflight.analyzers.triggers import analyze_function_body

    by_name: dict[str, list[Any]] = {}
    for f in getattr(resolver.snapshot, "functions", None) or ():
        by_name.setdefault(f.name, []).append(f)
    tables: dict[tuple[str, str], None] = {}
    unread: list[str] = []
    seen: set[str] = set()
    todo = [(name, lookup or resolver) for name in names]
    while todo:
        written, finder = todo.pop(0)
        schema, name = split_name(written)
        if name in redefined or name not in by_name:
            continue
        found = {f.schema for f in by_name[name]}
        chosen = schema or finder.schema_of(name, lambda q: cut(q)[0] in found)
        for f in by_name[name]:
            label = f"{f.schema}.{f.name}"
            if f.schema != chosen or f.signature in seen or declared_volatility(f.definition) == "v":
                continue
            seen.add(f.signature)
            try:
                node = parse_sql(f.definition)[0].stmt
            except ParseError:
                unread.append(label)
                continue
            inner = resolver
            for o in node.options or ():
                if o.defname == "set" and getattr(o.arg, "name", None) == "search_path":      # the function's own path
                    path = [a.val.sval for a in o.arg.args or () if isinstance(getattr(a, "val", None), ast.String)]
                    inner = type(resolver)(resolver.snapshot, path)
            if node.sql_body is not None:
                from preflight.parser.parse import _sql_body_tables

                for t in _sql_body_tables(node)[0]:
                    tables[(inner.relation(t)[0], label)] = None
                continue
            body = analyze_function_body(*written_body(node))
            if not body.analyzable:
                unread.append(label)
            for t in body.reads:
                tables[(inner.relation(t)[0], label)] = None
            todo += [(call, resolver) for call in body.calls]
    return list(tables), list(dict.fromkeys(unread))


@dataclass(frozen=True)
class Effects:
    """What running some functions does to tables, those of the functions they call included."""

    reads: tuple[tuple[str, str], ...] = ()             # (table, function)
    writes: tuple[tuple[str, str, str], ...] = ()       # (table, operation, function)
    unknown: tuple[str, ...] = ()                       # functions whose body is not known or not all of it can be read
    external: tuple[str, ...] = ()                      # VOLATILE functions of extensions, which the snapshot leaves out
    may_raise: bool = False
    statements: tuple[Any, ...] = ()                    # triggers.InnerStatement
    changes: tuple[Any, ...] = ()                       # the same, for what ``writes`` says in short
    functions: tuple[str, ...] = ()                     # those whose body was found

    def __bool__(self) -> bool:
        return bool(self.reads or self.writes or self.unknown or self.external or self.statements)


@functools.lru_cache(maxsize=4096)
def calls_in(sql: str) -> tuple[str, ...]:
    """The functions that a statement calls, as written; none when it cannot be parsed."""
    found: dict[str, None] = {}

    def walk(n: Any) -> None:
        if isinstance(n, ast.FuncCall):
            found[".".join(p.sval for p in n.funcname)] = None
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    try:
        walk(tuple(s.stmt for s in parse_sql(sql)))
    except ParseError:
        return ()
    return tuple(found)


def follow(names: Iterable[str], resolver, lookup=None, session=None) -> Effects:
    """The tables that the called functions read and write. ``lookup``: the resolver that finds the names, when they are
    not written in the script. A function body runs with the search_path of its caller (``session``), or its own SET
    search_path (https://www.postgresql.org/docs/18/sql-createfunction.html)."""
    walk = _Follower(resolver)
    for name in names:
        walk.call(name, lookup or resolver, session or resolver)
    return walk.effects()


def follow_body(label: str, language: str, source: str | None, path: tuple[str, ...] | None, resolver) -> Effects:
    """The same for a function whose body is at hand; ``path``: its SET search_path."""
    walk = _Follower(resolver)
    walk.body(label, language, source, path, resolver)
    return walk.effects()


class _Follower:
    def __init__(self, resolver) -> None:
        self.resolver = resolver
        self.reads: dict[tuple[str, str], None] = {}
        self.writes: dict[tuple[str, str, str], None] = {}
        self.unknown: dict[str, None] = {}
        self.external: dict[str, None] = {}
        self.may_raise = False
        self.statements: list[Any] = []
        self.changes: list[Any] = []
        self.seen: dict[str, None] = {}

    def effects(self) -> Effects:
        return Effects(tuple(self.reads), tuple(self.writes), tuple(self.unknown), tuple(self.external), self.may_raise,
                       tuple(self.statements), tuple(self.changes), tuple(self.seen))

    def call(self, qualified: str, lookup, session) -> None:
        schema, name = split_name(qualified)
        if schema == "pg_catalog":
            return
        from preflight.analyzers.own_functions import arguments

        scripted = self.resolver.objects.functions_made(name, self.resolver)
        known = {f"{f.schema}.{f.name}" for f in self.resolver.functions_by_name.get(name, ())} | set(scripted)
        if not known:
            self._elsewhere(qualified, schema, name)
            return
        chosen = schema or lookup.schema_of(name, known.__contains__)
        # a name that the path does not find (it is another role's, or set in a way that is not known): any of them
        for full in sorted({f"{chosen}.{name}"} & known if chosen else known):
            if full in self.seen:
                continue
            self.seen[full] = None
            for node in scripted.get(full, {}).values():
                self.body(full, *written_body(node), path_of(node), session)
            for f in self.resolver.functions_by_name.get(name, ()):
                if f"{f.schema}.{f.name}" == full and (full not in scripted or arguments(f, self.resolver) not in scripted[full]):
                    self.body(full, *source_of(f.definition), own_search_path(f.definition), session)

    def _elsewhere(self, qualified: str, schema: str | None, name: str) -> None:
        """A function that the snapshot has no body of: a built-in one, an extension's, or one in a schema left out."""
        from preflight.parser.parse import PURE_BUILTINS

        if schema is None and (name.lower() in PURE_BUILTINS or name in BUILTIN_AGGREGATES):
            return
        index = self.resolver.volatility_by_name
        if name in self.resolver.functions_in_script or index is None:
            self.unknown[qualified] = None
            return
        found = index.get(name, {})
        if schema is None and "pg_catalog" in found:
            return
        home = schema or next(iter(found), None)
        if home not in found:
            self.unknown[qualified] = None
        elif home in {e.schema for e in self.resolver.snapshot.extensions} or self.resolver.covers(home):
            if "v" in found[home]:       # one that is not VOLATILE cannot write
                self.external[f"{home}.{name}"] = None
        else:
            self.unknown[f"{home}.{name}"] = None

    def body(self, label: str, language: str, source: str | None, path: tuple[str, ...] | None, session) -> None:
        from preflight.analyzers.triggers import analyze_function_body

        inner = type(self.resolver)(self.resolver.snapshot, list(path)) if path is not None else session
        body = analyze_function_body(language, source)
        if not body.analyzable:
            self.unknown[label] = None
        self.may_raise = self.may_raise or body.may_raise
        for table in body.reads:
            if not table.startswith(("pg_catalog.", "information_schema.")) and not (table.startswith("pg_") and "." not in table):
                self.reads[inner.relation(table)[0], label] = None
        for w in body.writes:
            self.writes[inner.relation(w.table)[0], w.operation, label] = None
        own = tuple(inner.search_path) if inner is not self.resolver else None
        self.statements += [replace(s, path=own, function=label) for s in body.statements]
        self.changes += [replace(s, path=own, function=label) for s in body.changes]
        for name in body.user_calls():
            self.call(name, inner, inner)


@functools.lru_cache(maxsize=2048)
def source_of(definition: str) -> tuple[str, str | None]:
    """(language, source) of a function; a BEGIN ATOMIC or RETURN body as the statements it consists of."""
    try:
        return written_body(parse_sql(definition)[0].stmt)
    except ParseError:
        return "?", None


def block_body(node: ast.DoStmt) -> tuple[str, str]:
    """(language, source) of a DO block; without LANGUAGE it is PL/pgSQL (https://www.postgresql.org/docs/18/sql-do.html)."""
    options = {o.defname: o.arg for o in node.args or ()}
    return options["language"].sval.lower() if "language" in options else "plpgsql", options["as"].sval


def _atomic(body: Any) -> str:
    from pglast.stream import RawStream

    statements: list[str] = []

    def walk(n: Any) -> None:
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.ReturnStmt):
            statements.append(f"SELECT {RawStream()(n.returnval)}")
        elif n is not None:
            statements.append(RawStream()(n))

    walk(body)
    return "; ".join(statements)


def column_refs(node: Any) -> set[str]:
    """Column names referenced anywhere below ``node`` (last part of each ColumnRef)."""
    found: set[str] = set()

    def walk(n: Any) -> None:
        if isinstance(n, ast.ColumnRef):
            last = n.fields[-1] if n.fields else None
            if isinstance(last, ast.String):
                found.add(last.sval)
            return
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
        elif isinstance(n, ast.Node):
            for attr in n:
                walk(getattr(n, attr))

    walk(node)
    return found


__all__ = ["BUILTIN_AGGREGATES", "Effects", "block_body", "body_of", "calls", "calls_in", "column_refs", "created_function", "declared_volatility",
           "follow", "follow_body", "lookup", "may_write", "named_sequences", "own_search_path", "path_of", "queries_in_texts", "reads",
           "search_path", "search_paths", "serial_columns", "source_of", "split_name", "volatility_index", "writing_calls", "written_body"]
