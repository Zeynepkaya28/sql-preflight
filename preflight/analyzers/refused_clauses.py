"""Clauses of a query that PostgreSQL refuses: the frame of a window, GROUPING, DISTINCT and FILTER in a call, WITH RECURSIVE,
TABLESAMPLE, a column list after a function in FROM, and the fields of a composite value.

Part of refused_queries.py, with the same limits. Measured on PostgreSQL 18 (tests/test_against_postgres.py).
https://www.postgresql.org/docs/18/sql-expressions.html, https://www.postgresql.org/docs/18/queries-with.html,
https://www.postgresql.org/docs/18/sql-select.html, https://www.postgresql.org/docs/18/rowtypes.html#ROWTYPES-ACCESSING

Not covered: what is in a jsonpath, and which types a recursive query gives to columns that are not numbers.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any, Iterator

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import catalog, refused_calls
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused_queries import Columns, Constant, Queries, _Item, _Level
    from preflight.analyzers.refused_shape import _Shape

_FRAME_RANGE, _FRAME_ROWS, _FRAME_GROUPS = 0x2, 0x4, 0x8            # FRAMEOPTION_* in src/include/nodes/parsenodes.h
# the types with an in_range support function (pg_amproc, amprocnum 3 of btree), and those whose distance is an interval
_NUMBERS = {"int2", "int4", "int8", "numeric", "float4", "float8"}
_TIMES = {"date", "timestamp", "timestamptz", "time", "timetz", "interval"}
_WIDTH = ["int2", "int4", "int8", "numeric", "float4", "float8"]
# functions that return "record" and say nothing about its columns
_RECORDS = {"json_to_record", "jsonb_to_record", "json_to_recordset", "jsonb_to_recordset"}
_DML = (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)


def _fails(q: "Queries", code: str, tr: str, en: str) -> None:
    q.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _all(node: Any) -> Iterator[Any]:
    """Every node, also those of subqueries."""
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from _all(n)
    elif isinstance(node, ast.Node):
        yield node
        for attr in node:
            yield from _all(getattr(node, attr))


# --------------------------------------------------------------------------- windows and aggregates


def frame(s: "_Shape", over: Any, order: Any) -> None:
    """The distances of a frame. ``order``: the ORDER BY that counts, also that of the window it is built on."""
    from preflight.analyzers.refused_shape import nodes

    mode = "ROWS" if over.frameOptions & _FRAME_ROWS else "GROUPS" if over.frameOptions & _FRAME_GROUPS else "RANGE"
    given = [x for x in (over.startOffset, over.endOffset) if x is not None]
    if any(s.own(n) is not None for n in nodes(given)):
        s.fails("NOT_ALLOWED_HERE", f"{mode} çerçevesinin uzaklığında sorgunun bir kolonu kullanılamaz", f"The distance of a {mode} frame cannot have a column of the query")
        return
    if mode != "RANGE":
        for x in given:
            if isinstance(x, ast.A_Const) and isinstance(x.val, ast.String):
                s.q.readable(x.val.sval, "bigint")
        return
    item = s.own(order[0].node) if given and len(order or ()) == 1 else None
    if item is None:
        return
    column = order[0].node.fields[-1].sval
    shown = item.type_of(column)
    name = catalog.type_of(shown, s.q.r)
    if name not in catalog.types():
        return
    number = any(isinstance(x, ast.A_Const) and isinstance(x.val, (ast.Integer, ast.Float)) for x in given)
    if name not in _NUMBERS | _TIMES or (name in _TIMES and number):
        extra = msg(" (bir interval gerekir)", " (it takes an interval)") if name in _TIMES else ""
        s.q.mismatch(msg(f"RANGE ... PRECEDING/FOLLOWING, {column} kolonunun tipinde ({shown}) bu uzaklıkla kullanılamaz{extra}",
                         f"RANGE with this distance before PRECEDING or FOLLOWING does not work for {column}, whose type is {shown}{extra}"),
                     msg("ifade hata verir.", "the statement fails."))


def windows_twice(s: "_Shape", clause: Any) -> None:
    twice = [n for n, times in Counter(w.name for w in clause or ()).items() if times > 1]
    if twice:
        s.fails("NAMED_TWICE", f"{twice[0]} penceresi WINDOW içinde birden fazla kez tanımlanmış", f"The window {twice[0]} is defined more than once")


def grouping(s: "_Shape", node: Any, parts: Any) -> None:
    """"The arguments of GROUPING … must match exactly the expressions given in the GROUP BY clause" (functions-aggregate.html)."""
    from preflight.analyzers.refused_shape import _column, nodes

    keys = list(nodes(node.groupClause))
    names = {_column(k) for k in keys} - {None}
    plain = all(_column(k) is not None or isinstance(k, (ast.GroupingSet, ast.String)) for k in keys)
    outputs = {t.name for t in node.targetList or ()}
    if not plain or names & outputs:
        return
    for n in nodes(parts):
        if isinstance(n, ast.GroupingFunc):
            lost = next((c for a in n.args if (c := _column(a)) is not None and s.own(a) is not None and c not in names), None)
            if lost is not None:
                s.fails("NOT_GROUPED", f"GROUPING({lost}): {lost} GROUP BY'da yok", f"GROUPING({lost}): {lost} is not in GROUP BY")
                return


def call(q: "Queries", node: Any, given: "list[str | Constant | None]") -> None:
    """DISTINCT, ORDER BY and FILTER inside the parentheses of a call or after it."""
    from preflight.analyzers.refused_shape import _AGGREGATES, _column, nodes

    *schema, name = [p.sval for p in node.funcname]
    if node.over is not None and node.agg_distinct:
        _fails(q, "NOT_ALLOWED_HERE", f"{name}(DISTINCT ...) OVER ile kullanılamaz", f"{name}(DISTINCT ...) cannot be used with OVER")
    if node.over is not None and node.agg_order and not node.agg_within_group:
        _fails(q, "NOT_ALLOWED_HERE", f"{name}(... ORDER BY ...) OVER ile kullanılamaz", f"{name}(... ORDER BY ...) cannot be used with OVER")
    extra = "FILTER" if node.agg_filter is not None else "DISTINCT" if node.agg_distinct else "ORDER BY" if node.agg_order and not node.agg_within_group else None
    if extra is not None and name not in _AGGREGATES and len(schema) < 2:
        known = refused_calls.signatures(q, schema[0] if schema else None, name)
        if known and node.over is not None and extra == "FILTER" and all(f.kind == "w" for f in known):
            _fails(q, "NOT_SUPPORTED", f"{name}() bir pencere fonksiyonu, FILTER alamaz", f"{name}() is a window function and does not take FILTER")
        elif known and all(f.kind in {"f", "s"} for f in known):
            _fails(q, "NOT_ALLOWED_HERE", f"{name}() bir aggregate değil, {extra} alamaz", f"{name}() is not an aggregate and does not take {extra}")
    if node.agg_distinct and node.agg_order and not node.agg_within_group and node.over is None:
        columns = {_column(a) for a in node.args or ()}
        lost = next((c for o in node.agg_order if (c := _column(o.node)) is not None and c not in columns), None)
        if lost is not None:
            _fails(q, "ORDER_BY_DISTINCT", f"{name}(DISTINCT ... ORDER BY {lost}): DISTINCT ile ORDER BY yalnızca argümanları kullanabilir",
                   f"{name}(DISTINCT ... ORDER BY {lost}): with DISTINCT, ORDER BY can only use the arguments")
    if node.agg_within_group and name in {"rank", "dense_rank", "percent_rank", "cume_dist"} and not q.own_function(name):
        direct, order = len(node.args or ()), len(node.agg_order or ())
        if direct != order:
            _fails(q, "WRONG_NUMBER_OF_VALUES", f"{name}() {direct} değer alıyor ama WITHIN GROUP {order} kolon sıralıyor", f"{name}() is given {direct} values and WITHIN GROUP orders {order} columns")
        else:
            for value, wanted in zip(given, given[direct:]):
                if getattr(value, "kind", None) == "string" and isinstance(wanted, str):
                    q.readable(value.value, wanted)
    if name in _AGGREGATES and node.over is None and len(schema) == 0 and not q.own_function(name):
        inside = next((n for n in nodes([node.args, node.agg_filter]) if isinstance(n, ast.FuncCall) and n.over is not None), None)
        if inside is not None:
            _fails(q, "NOT_ALLOWED_HERE", f"{name}() içinde pencere fonksiyonu ({inside.funcname[-1].sval}) kullanılamaz", f"The aggregate {name}() cannot contain a window function ({inside.funcname[-1].sval})")


# --------------------------------------------------------------------------- WITH


def with_item(q: "Queries", clause: Any, cte: Any, ctes: dict, nested: bool) -> None:
    query, name = cte.ctequery, cte.ctename
    if nested and isinstance(query, _DML):
        _fails(q, "NOT_ALLOWED_HERE", f"WITH {name} yazan bir ifade; bu yalnızca en dıştaki WITH'te olabilir", f"WITH {name} is a statement that writes; that is only allowed in the outermost WITH")
    if any(isinstance(n, ast.WithClause) for n in _all(query)):
        return              # it may hide the name
    own = [n for n in _all(query) if isinstance(n, ast.RangeVar) and n.schemaname is None and n.relname == name]
    if not own:
        return
    if not clause.recursive:
        path = [s for s in q.r.search_path if s != "pg_catalog"]
        if name not in ctes and all(s in q.r.snapshot.schemas and not q.o.exists(f"{s}.{name}", q.r) for s in path) and name not in q.o.temporary:
            _fails(q, "DOES_NOT_EXIST", f"WITH {name} kendisini kullanıyor; bunun için WITH RECURSIVE gerekir", f"WITH {name} uses itself; that needs WITH RECURSIVE")
        return
    if not isinstance(query, ast.SelectStmt):
        return
    left = [n for n in _all(query.larg) if isinstance(n, ast.RangeVar) and n.schemaname is None and n.relname == name]
    if query.larg is None or query.op != enums.SetOperation.SETOP_UNION or left:
        _fails(q, "NOT_ALLOWED_HERE", f"WITH RECURSIVE {name}, 'başlangıç sorgusu UNION [ALL] özyinelemeli sorgu' biçiminde olmalı; başlangıç sorgusu {name} adını kullanamaz",
               f"WITH RECURSIVE {name} has to be 'first query UNION [ALL] recursive query', and the first one cannot use {name}")
        return
    right = query.rarg
    extra = "ORDER BY" if query.sortClause else "LIMIT / OFFSET" if query.limitCount is not None or query.limitOffset is not None else "FOR UPDATE / SHARE" if query.lockingClause else None
    if extra is not None:
        _fails(q, "NOT_SUPPORTED", f"WITH RECURSIVE {name} içinde {extra} desteklenmiyor; onu dıştaki sorguya yazın", f"{extra} is not supported inside WITH RECURSIVE {name}; write it in the query that reads it")
        return
    if len(own) > 1:
        _fails(q, "NOT_ALLOWED_HERE", f"WITH RECURSIVE {name} kendisini yalnızca bir kez kullanabilir", f"WITH RECURSIVE {name} can use itself only once")
        return
    if right.larg is not None:
        return
    if any(n is own[0] for x in _all(right) if isinstance(x, ast.SubLink) for n in _all(x.subselect)):
        _fails(q, "NOT_ALLOWED_HERE", f"WITH RECURSIVE {name} kendisini bir alt sorgu ifadesinde (EXISTS, IN, = (SELECT ...)) kullanamaz",
               f"WITH RECURSIVE {name} cannot use itself in a subquery expression (EXISTS, IN, = (SELECT ...))")
    elif any(_optional(item, own[0]) for item in right.fromClause or ()):
        _fails(q, "NOT_ALLOWED_HERE", f"WITH RECURSIVE {name}, dış join'in boş kalabilen tarafında olamaz", f"WITH RECURSIVE {name} cannot be on the optional side of an outer join")


def _optional(node: Any, wanted: Any) -> bool:
    kinds = enums.JoinType
    if not isinstance(node, ast.JoinExpr):
        return False
    sides = [node.rarg] if node.jointype == kinds.JOIN_LEFT else [node.larg] if node.jointype == kinds.JOIN_RIGHT else [node.larg, node.rarg] if node.jointype == kinds.JOIN_FULL else []
    return any(n is wanted for n in _all(sides)) or _optional(node.larg, wanted) or _optional(node.rarg, wanted)


def aggregate_in_recursion(s: "_Shape", node: Any, name: str) -> None:
    """``node``: the recursive part."""
    from preflight.analyzers.refused_shape import nodes

    if any(isinstance(n, ast.RangeVar) and n.relname == name and n.schemaname is None for n in nodes(node.fromClause)):
        found = next((n for n in nodes([[t.val for t in node.targetList or ()], node.havingClause]) if s.aggregate(n)), None)
        if found is not None:
            s.fails("NOT_ALLOWED_HERE", f"WITH RECURSIVE {name}: özyinelemeli kısımda {found.funcname[-1].sval}() kullanılamaz", f"WITH RECURSIVE {name}: the recursive part cannot have the aggregate {found.funcname[-1].sval}()")


def recursive_types(q: "Queries", name: str, first: "Columns | None", second: "Columns | None") -> None:
    """The first query decides the types; a wider number in the second one does not fit."""
    for (column, one), (_, other) in zip(first or (), second or ()):
        a, b = catalog.type_of(one, q.r), catalog.type_of(other, q.r)
        if a in _WIDTH and b in _WIDTH and _WIDTH.index(b) > _WIDTH.index(a):
            _fails(q, "TYPE_MISMATCH", f"WITH RECURSIVE {name}: {column or '?'} kolonu ilk sorguda {one}, özyinelemeli kısımda {other}; ilkini dönüştürün (::{other})",
                   f"WITH RECURSIVE {name}: the column {column or '?'} is {one} in the first query and {other} in the recursive part; convert the first one (::{other})")
            return


def search_and_cycle(q: "Queries", cte: Any, columns: "Columns | None") -> None:
    names = {n for n, _ in columns or ()}
    if columns is None or None in names:
        return
    for clause, listed in (("SEARCH", getattr(cte.search_clause, "search_col_list", ())), ("CYCLE", getattr(cte.cycle_clause, "cycle_col_list", ()))):
        lost = next((x.sval for x in listed or () if x.sval not in names), None)
        if lost is not None:
            _fails(q, "DOES_NOT_EXIST", f"WITH {cte.ctename}: {clause} içindeki {lost} kolonu sorguda yok", f"WITH {cte.ctename}: the column {lost} of {clause} is not in the query")


# --------------------------------------------------------------------------- FROM


def sample(q: "Queries", node: Any, item: "_Item") -> None:
    method = node.method[-1].sval
    if item.source is not None and q.o.kind_of(item.source, q.r) == "v":
        _fails(q, "WRONG_OBJECT_KIND", f"{item.source} bir view; TABLESAMPLE yalnızca tablolarda ve materialized view'larda olur", f"{item.source} is a view; TABLESAMPLE is only for tables and materialized views")
    if method not in {"bernoulli", "system"}:
        if "extension" not in q.o.operators_created and not any(e.name.startswith("tsm_") for e in q.r.snapshot.extensions):
            q.possible("DOES_NOT_EXIST", msg(f"{method} PostgreSQL'in örnekleme yöntemlerinden (bernoulli, system) biri değil; bir eklenti eklemediyse ifade hata verir.",
                                             f"{method} is not one of PostgreSQL's sampling methods (bernoulli, system); unless an extension has added it, the statement fails."))
        return
    if len(node.args or ()) != 1:
        _fails(q, "WRONG_NUMBER_OF_VALUES", f"TABLESAMPLE {method} tek değer alır, {len(node.args or ())} verilmiş", f"TABLESAMPLE {method} takes one value and is given {len(node.args or ())}")
    elif isinstance(node.args[0], ast.A_Const) and isinstance(node.args[0].val, ast.String):
        q.readable(node.args[0].val.sval, "real")


def function(q: "Queries", node: Any) -> None:
    """"If the function has been defined as returning the record data type, then … a column definition list" is needed
    (sql-select.html), and only then."""
    if node.is_rowsfrom or len(node.functions or ()) != 1 or not isinstance(called := node.functions[0][0], ast.FuncCall):
        return
    *schema, name = [p.sval for p in called.funcname]
    if schema not in ([], ["pg_catalog"]) or q.own_function(name):
        return
    if name in _RECORDS and not node.coldeflist:
        _fails(q, "DOES_NOT_EXIST", f"{name}() record döndürür; kolonları ve tipleri yazılmalı: AS x(a integer, ...)", f"{name}() returns a record; its columns and their types have to be given: AS x(a integer, ...)")
    results = {f.result for f in catalog.functions(name)}
    if node.coldeflist and results and not any(r in {"record", "any"} or r.startswith("any") or r not in catalog.types() or catalog.types()[r].kind == "p" for r in results):
        _fails(q, "NOT_ALLOWED_HERE", f"{name}() record döndürmüyor; takma adından sonra kolon tipleri verilemez", f"{name}() does not return a record; its alias cannot have column types")


# --------------------------------------------------------------------------- composite values


def attributes(q: "Queries", type_name: str | None) -> dict[str, str | None] | None:
    """The fields of a composite type at this point of the script; None: it is not one, or they are not known."""
    if not type_name or type_name.rstrip().endswith("]"):
        return None
    found = q.r._user_type(type_name)
    name = f"{found.schema}.{found.name}" if found is not None and found.schema else q.r.type_name(type_name)
    if name in q.o.composites:
        return q.o.composites[name]
    if found is None and name not in q.o.dropped_types | q.o.created_types:         # the row of a table
        relation = q.r.relation(TableRef.parse(type_name.replace('"', "")))[0]
        table = q.r.table(relation)
        columns = q.o.columns_of(table, relation) if q.o.exists(relation, q.r) and not (table is not None and table.definitions_incomplete) else None
        types = q.o.types_of(table, relation)
        return {x: types.get(x) for x in columns} if columns is not None and catalog.type_of(type_name, q.r) is None else None
    if found is None or found.kind != "composite" or name in q.o.dropped_types | q.o.created_types:
        return None
    return {n: t for n, t in found.attributes}


def _a_function(q: "Queries", name: str) -> bool:
    """"c.f" is also written for f(c)."""
    return q.own_function(name) or name in (q.r.volatility_by_name or {}) or name in q.o.functions_created


def field(q: "Queries", type_name: str | None, name: str) -> str | None:
    """The type of (value).name."""
    fields = attributes(q, type_name)
    if fields is not None and name in fields:
        return fields[name]
    if type_name is None or _a_function(q, name) or name == "*":
        return None
    if fields is not None:
        _fails(q, "DOES_NOT_EXIST", f"{type_name} tipinin {name} alanı yok (olanlar: {', '.join(fields)})", f"The type {type_name} has no field {name} (there are: {', '.join(fields)})")
    elif ((t := catalog.type_of(type_name, q.r)) in catalog.types() and catalog.types()[t].kind != "p") or str(t).startswith("enum:"):
        _fails(q, "TYPE_MISMATCH", f".{name}: {type_name} bileşik bir tip değil, alanı olamaz", f".{name}: {type_name} is not a composite type and has no fields")
    return None


def indirection(q: "Queries", node: Any, level: "_Level", found: "str | Constant | None") -> str | None:
    first = node.indirection[0]
    if not isinstance(first, ast.String):
        return None
    if isinstance(node.arg, ast.RowExpr):
        if all(isinstance(a, ast.Node) and not isinstance(a, ast.ColumnRef) for a in node.arg.args or ()) and first.sval not in {f"f{i + 1}" for i in range(len(node.arg.args or ()))}:
            _fails(q, "DOES_NOT_EXIST", f"ROW(...) değerinin {first.sval} alanı yok (olanlar: f1 ... f{len(node.arg.args or ())})", f"The ROW(...) has no field {first.sval} (there are: f1 ... f{len(node.arg.args or ())})")
        return None
    if isinstance(node.arg, ast.ColumnRef) and len(node.arg.fields) == 1 and not isinstance(found, str):
        name = getattr(node.arg.fields[0], "sval", None)            # (t).column: the whole row of a table in FROM
        for at in level.chain():
            if any(not i.certain or name in i.names() for i in at.items):
                return None
            if (item := next((i for i in at.items if i.name == name and not i.out_of_reach), None)) is not None:
                if first.sval in item.names():
                    return item.type_of(first.sval) if len(node.indirection) == 1 else None
                if not _a_function(q, first.sval):
                    q.missing(first.sval, item.relation or item.name or "")
                return None
        return None
    type_name = found if isinstance(found, str) else None
    for part in node.indirection:
        if not isinstance(part, ast.String) or type_name is None:
            return None
        type_name = field(q, type_name, part.sval)
    return type_name


def assigned_field(q: "Queries", target: "_Item", t: Any, found: "str | Constant | None" = None) -> None:
    """SET column.field = ... and INSERT INTO t (column.field). ``found``: the value."""
    type_name = target.type_of(t.name)
    for i, part in enumerate(t.indirection):
        if not isinstance(part, ast.String) or type_name is None:
            return
        _assigned(q, ".".join([t.name, *(x.sval for x in t.indirection[:i])]), part, type_name)
        type_name = (attributes(q, type_name) or {}).get(part.sval)
    if found is not None and type_name is not None:
        q.assign_type(found, type_name, ".".join([t.name, *(x.sval for x in t.indirection)]))


def _assigned(q: "Queries", column: str, first: Any, type_name: str) -> None:
    fields = attributes(q, type_name)
    if fields is not None and first.sval not in fields:
        _fails(q, "DOES_NOT_EXIST", f"{column} kolonunun tipi {type_name}, {first.sval} alanı yok (olanlar: {', '.join(fields)})",
               f"The type of the column {column} is {type_name}, which has no field {first.sval} (there are: {', '.join(fields)})")
    elif fields is None and (name := catalog.type_of(type_name, q.r)) in catalog.types() and catalog.types()[name].kind != "p":
        _fails(q, "TYPE_MISMATCH", f"{column} kolonunun tipi {type_name}, bileşik bir tip değil; {first.sval} alanına değer verilemez",
               f"The type of the column {column} is {type_name}, not a composite type; its field {first.sval} cannot be given a value")


def row_cast(q: "Queries", node: Any, type_name: str) -> None:
    """ROW(...)::composite."""
    fields = attributes(q, type_name)
    if fields is not None and isinstance(node.arg, ast.RowExpr) and len(node.arg.args or ()) != len(fields) and not any(
            isinstance(a, ast.ColumnRef) and isinstance(a.fields[-1], ast.A_Star) for a in node.arg.args or ()):
        _fails(q, "TYPE_MISMATCH", f"ROW {len(node.arg.args or ())} değer veriyor, {type_name} tipinin {len(fields)} alanı var", f"ROW gives {len(node.arg.args or ())} values and the type {type_name} has {len(fields)} fields")
    elif fields is None and isinstance(node.arg, ast.RowExpr) and (name := catalog.type_of(type_name, q.r)) in catalog.types() \
            and catalog.types()[name].kind != "p" and catalog.category(name) != "S":
        _fails(q, "TYPE_MISMATCH", f"ROW(...), {type_name} tipine dönüşmez", f"ROW(...) cannot be converted to the type {type_name}")


def json_input(q: "Queries", found: "str | Constant | None", what: str) -> None:
    """IS JSON takes text, json, jsonb and bytea; JSON_VALUE and the like take what can be cast to jsonb."""
    from preflight.analyzers import literals

    t = literals.of_constant(found) if getattr(found, "kind", "null") not in {"null", "string"} else literals.describe(found, q.r) if isinstance(found, str) else None
    if t is not None and (t.group in {"number", "boolean", "uuid", "date"} or (t.group == "array" and what == "IS JSON")):
        _fails(q, "TYPE_MISMATCH", f"{what} {found if isinstance(found, str) else t.name} tipinde bir değer almaz", f"{what} does not take a value of the type {found if isinstance(found, str) else t.name}")


# --------------------------------------------------------------------------- the whole statement


def run(q: "Queries", node: Any) -> None:
    """What fails only when the query runs, not in a view: only for a SELECT of its own."""
    for clause, value in (("LIMIT", node.limitCount), ("OFFSET", node.limitOffset)):
        if isinstance(value, ast.A_Const) and isinstance(value.val, ast.Integer) and value.val.ival < 0:
            _fails(q, "INVALID_VALUE", f"{clause} negatif olamaz", f"{clause} cannot be negative")
    if node.larg is None and node.whereClause is None and len(node.fromClause or ()) == 1 and isinstance(join := node.fromClause[0], ast.JoinExpr) \
            and join.jointype == enums.JoinType.JOIN_FULL and isinstance(on := join.quals, ast.A_Expr) and on.kind == enums.A_Expr_Kind.AEXPR_OP \
            and on.name[-1].sval in {"<", ">", "<=", ">=", "<>"} and _two_tables(on):
        _fails(q, "NOT_SUPPORTED", f"FULL JOIN'in koşulu eşitlik (=) içermeli, {RawStream()(on)} yetmez", f"The condition of a FULL JOIN needs an equality (=); {RawStream()(on)} is not enough")


def _two_tables(on: Any) -> bool:
    sides = [x.fields[0].sval if isinstance(x, ast.ColumnRef) and len(x.fields) == 2 and isinstance(x.fields[0], ast.String) else None for x in (on.lexpr, on.rexpr)]
    return None not in sides and sides[0] != sides[1]


def merge_order(q: "Queries", node: Any) -> None:
    """A WHEN without a condition takes every row of its kind."""
    done: set[Any] = set()
    for when in node.mergeWhenClauses or ():
        if when.matchKind in done:
            _fails(q, "NOT_ALLOWED_HERE", "MERGE: aynı türden koşulsuz bir WHEN'den sonra gelen WHEN'e hiç sıra gelmez", "MERGE: a WHEN after one of the same kind without a condition is never reached")
            return
        if when.condition is None:
            done.add(when.matchKind)


__all__ = ["aggregate_in_recursion", "assigned_field", "attributes", "call", "field", "frame", "function", "grouping", "indirection", "json_input",
           "merge_order", "recursive_types", "row_cast", "run", "sample", "search_and_cycle", "windows_twice", "with_item"]
