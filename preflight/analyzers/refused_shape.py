"""Queries that PostgreSQL refuses because of how they are put together: a column that is neither grouped nor inside an
aggregate, aggregates and window functions where none may be, FOR UPDATE on a grouped query or on the optional side of an
outer join, a window that is not there, ORDER BY next to DISTINCT.

Part of refused_queries.py, with the same limits. Only the aggregates of PostgreSQL are known by name; when the database has
a function of its own with that name, nothing is said. A column is reported as not grouped only if no item of GROUP BY
mentions a column of that name. Measured on PostgreSQL 18 (tests/test_refused_queries.py).
https://www.postgresql.org/docs/18/queries-table-expressions.html#QUERIES-GROUP
https://www.postgresql.org/docs/18/sql-select.html#SQL-FOR-UPDATE-SHARE
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Iterator

from pglast import ast, enums

from preflight.analyzers import refused_calls, refused_clauses
from preflight.i18n import msg

if TYPE_CHECKING:
    from preflight.analyzers.refused_queries import Queries, _Item, _Level

# pg_aggregate of PostgreSQL 18, without the ones that need WITHIN GROUP
_AGGREGATES = set("""
    any_value array_agg avg bit_and bit_or bit_xor bool_and bool_or corr count covar_pop covar_samp every json_agg json_agg_strict
    json_object_agg json_object_agg_strict json_object_agg_unique json_object_agg_unique_strict jsonb_agg jsonb_agg_strict
    jsonb_object_agg jsonb_object_agg_strict jsonb_object_agg_unique jsonb_object_agg_unique_strict max min range_agg
    range_intersect_agg regr_avgx regr_avgy regr_count regr_intercept regr_r2 regr_slope regr_sxx regr_sxy regr_syy stddev
    stddev_pop stddev_samp string_agg sum var_pop var_samp variance xmlagg""".split())
# FRAMEOPTION_* in src/include/nodes/parsenodes.h: NONDEFAULT, RANGE, GROUPS, and the four with an offset
_FRAME_GIVEN, _FRAME_RANGE, _FRAME_GROUPS, _FRAME_OFFSET = 0x1, 0x2, 0x8, 0x7800
_LEFT, _RIGHT, _FULL = enums.JoinType.JOIN_LEFT, enums.JoinType.JOIN_RIGHT, enums.JoinType.JOIN_FULL


def nodes(node: Any, into: tuple[type, ...] = ()) -> Iterator[Any]:
    """The nodes of an expression, without those of subqueries. Below a node of the kinds ``into`` it does not go on."""
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from nodes(n, into)
    elif isinstance(node, ast.Node) and not isinstance(node, (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)):
        yield node
        if not isinstance(node, into):
            for attr in node:
                yield from nodes(getattr(node, attr), into)


def _column(node: Any) -> str | None:
    """The name of a column, without the table in front of it."""
    return node.fields[-1].sval if isinstance(node, ast.ColumnRef) and isinstance(node.fields[-1], ast.String) else None


def _columns(node: Any) -> set[str]:
    return {c for n in nodes(node) if (c := _column(n)) is not None}


class _Top:
    """No query around the expression."""

    items: list[Any] = []

    def chain(self) -> list[Any]:
        return [self]


_TOP: Any = _Top()


class _Shape:
    def __init__(self, q: "Queries", level: "_Level") -> None:
        self.q, self.level = q, level
        self.inner = any(not i.out_of_reach for at in level.chain() if at is not level for i in at.items)

    def aggregate(self, node: Any) -> bool:
        """Whether a call is certainly an aggregate of this query: with only columns of an outer query as its arguments it
        would belong to that one (sql-expressions.html#SYNTAX-AGGREGATES)."""
        if not isinstance(node, ast.FuncCall) or node.over is not None:
            return False
        *schema, name = [p.sval for p in node.funcname]
        if not (name in _AGGREGATES and schema in ([], ["pg_catalog"]) and not self.q.own_function(name)):
            return False
        return not self.inner or bool(node.agg_star) or any(self.own(n) is not None for n in nodes(node.args))

    def own(self, node: Any) -> "_Item | None":
        """The table of this query that a column certainly belongs to."""
        name = _column(node)
        if name is None or len(node.fields) > 2:
            return None
        items = [i for i in self.level.items if not i.out_of_reach and not i.qualified_only]
        if len(node.fields) == 2:
            items = [i for i in items if i.name == node.fields[0].sval]
        elif not all(i.certain for i in items):
            return None
        found = [i for i in items if name in i.names() and (len(node.fields) == 2 or name not in i.hidden)]
        return found[0] if len(found) == 1 else None

    def fails(self, code: str, tr: str, en: str) -> None:
        self.q.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))

    def none_in(self, node: Any, clause: str) -> None:
        for n in nodes(node):
            if isinstance(n, ast.FuncCall) and n.over is not None:
                self.fails("NOT_ALLOWED_HERE", f"{clause} içinde pencere fonksiyonu ({n.funcname[-1].sval}) kullanılamaz",
                           f"{clause} cannot have a window function ({n.funcname[-1].sval})")
                return
            if isinstance(n, ast.FuncCall) and clause != "GROUP BY" and refused_calls.returns_set(self.q, n):
                self.fails("NOT_ALLOWED_HERE", f"{clause} içinde küme döndüren bir fonksiyon ({n.funcname[-1].sval}) kullanılamaz",
                           f"{clause} cannot have a function that returns a set ({n.funcname[-1].sval})")
                return
            if clause != "HAVING" and self.aggregate(n):
                hint = clause in {"WHERE", "JOIN ... ON"}
                self.fails("NOT_ALLOWED_HERE", f"{clause} içinde {n.funcname[-1].sval}() kullanılamaz" + (" (bunun yeri HAVING)" if hint else ""),
                           f"{clause} cannot have the aggregate {n.funcname[-1].sval}()" + (" (it belongs in HAVING)" if hint else ""))
                return

    def nested(self, node: Any) -> None:
        for n in nodes(node):
            if self.aggregate(n) and (inside := next((x for x in nodes([n.args, n.agg_filter, n.agg_order]) if self.aggregate(x)), None)) is not None:
                self.fails("NOT_ALLOWED_HERE", f"{n.funcname[-1].sval}() içinde {inside.funcname[-1].sval}() kullanılamaz",
                           f"The aggregate {n.funcname[-1].sval}() cannot contain {inside.funcname[-1].sval}()")
                return


def conditions(q: "Queries", level: "_Level", node: Any, clause: str) -> None:
    """A condition or value that is worked out row by row."""
    _Shape(q, level).none_in(node, clause)


def simple(q: "Queries", node: Any, what: str) -> None:
    """An expression of a table's definition: no subqueries, aggregates and window functions."""
    if any(isinstance(n, ast.SubLink) for n in nodes(node)):
        q.fails("NOT_ALLOWED_HERE", msg(f"{what} içinde alt sorgu kullanılamaz; ifade hata verir.", f"{what} cannot have a subquery; the statement fails."))
        return
    conditions(q, _TOP, node, what)


def joins(q: "Queries", level: "_Level", node: Any) -> None:
    if isinstance(node, ast.JoinExpr):
        _Shape(q, level).none_in(node.quals, "JOIN ... ON")
        joins(q, level, node.larg)
        joins(q, level, node.rarg)


def check(q: "Queries", node: Any, level: "_Level") -> None:
    """A SELECT without UNION and the like."""
    s = _Shape(q, level)
    targets = [t.val for t in node.targetList or ()]
    s.none_in(node.whereClause, "WHERE")
    for item in node.fromClause or ():
        joins(q, level, item)
    s.none_in(node.groupClause, "GROUP BY")
    s.none_in(node.havingClause, "HAVING")
    order = [x.node for x in node.sortClause or ()]
    s.nested([targets, node.havingClause, order])
    refused_clauses.grouping(s, node, [targets, node.havingClause, order])
    _windows(s, node, [targets, order])
    _limit(s, node)
    aggregates = any(s.aggregate(n) for n in nodes([targets, node.havingClause, order]))
    if aggregates or node.groupClause or node.havingClause is not None:
        _grouped(s, node)
    _distinct(s, node)
    _locks(s, node, aggregates)


def _windows(s: _Shape, node: Any, where: Any) -> None:
    there = {w.name for w in node.windowClause or ()}
    used = [n.over for n in nodes(where) if isinstance(n, ast.FuncCall) and n.over is not None]
    for over in [*used, *(node.windowClause or ())]:
        name = over.refname or (over.name if over in used else None)
        if name and name not in there:
            s.fails("DOES_NOT_EXIST", f"Sorguda {name} adlı bir pencere (WINDOW) yok", f"The query has no window {name} (WINDOW)")
    refused_clauses.windows_twice(s, node.windowClause)
    defined = {w.name: w for w in node.windowClause or ()}
    for over in [*(o for o in used if o.name is None), *(node.windowClause or ())]:
        base, order = defined.get(over.refname) if over.refname else None, over.orderClause
        if base is not None:
            if over.partitionClause or (order and base.orderClause):
                what = "PARTITION BY" if over.partitionClause else "ORDER BY"
                s.fails("NOT_ALLOWED_HERE", f"{over.refname} penceresinin {what}'ı değiştirilemez", f"The {what} of the window {over.refname} cannot be overridden")
                continue
            if base.frameOptions & _FRAME_GIVEN:
                s.fails("NOT_ALLOWED_HERE", f"{over.refname} penceresinin bir çerçevesi (ROWS, RANGE, GROUPS) var; başka bir pencere ondan türetilemez",
                        f"The window {over.refname} has a frame (ROWS, RANGE, GROUPS); no other window can be built on it")
                continue
            if base.refname:
                continue
            order = order or base.orderClause
        refused_clauses.frame(s, over, order)
        if over.frameOptions & _FRAME_RANGE and over.frameOptions & _FRAME_OFFSET and len(order or ()) != 1:
            s.fails("NOT_ALLOWED_HERE", "RANGE ... PRECEDING/FOLLOWING bir değerle kullanılınca ORDER BY'da tam bir kolon olmalı",
                    "RANGE with a distance before PRECEDING or FOLLOWING needs exactly one ORDER BY column")
        elif over.frameOptions & _FRAME_GROUPS and not order:
            s.fails("NOT_ALLOWED_HERE", "GROUPS çerçevesi ORDER BY ister", "A GROUPS frame needs an ORDER BY")


def _limit(s: _Shape, node: Any) -> None:
    for clause, value in (("LIMIT", node.limitCount), ("OFFSET", node.limitOffset)):
        if any(s.own(n) is not None for n in nodes(value)):
            s.fails("NOT_ALLOWED_HERE", f"{clause} içinde sorgunun bir kolonu kullanılamaz", f"{clause} cannot have a column of the query")
        elif isinstance(value, ast.A_Const) and isinstance(value.val, ast.String) and re.fullmatch(r"\s*[+-]?\d[\d_]*\s*|\s*0[xXoObB]\w+\s*", value.val.sval) is None:
            s.fails("INVALID_VALUE", f"{clause} bir sayı ister; '{value.val.sval}' sayı değil", f"{clause} takes a number; '{value.val.sval}' is not one")
    if node.limitOption == enums.LimitOption.LIMIT_OPTION_WITH_TIES and not node.sortClause:
        s.fails("NOT_ALLOWED_HERE", "WITH TIES ORDER BY ister", "WITH TIES needs an ORDER BY")


# ----------------------------------------------------------------- GROUP BY


def _grouped(s: _Shape, node: Any) -> None:
    outputs = {t.name or _column(t.val): t.val for t in node.targetList or ()}
    grouped: set[str] = set()
    for item in node.groupClause or ():
        for n in nodes(item):
            name = _column(n)
            if name is not None:
                # "In case of ambiguity, a GROUP BY name will be interpreted as an input-column name" (sql-select.html)
                grouped |= {name} | (_columns(outputs[name]) if name in outputs and n is item and s.own(n) is None else set())
            elif isinstance(n, ast.ColumnRef):
                return                      # t.*
            elif isinstance(n, ast.A_Const) and isinstance(n.val, ast.Integer) and 0 < n.val.ival <= len(node.targetList or ()):
                grouped |= _columns(node.targetList[n.val.ival - 1].val)
    if any(i.name in grouped for i in s.level.items):
        return                              # GROUP BY t: the whole row
    order = [x.node for x in node.sortClause or () if not (isinstance(x.node, ast.ColumnRef) and len(x.node.fields) == 1 and _column(x.node) in outputs)]
    lost: dict[str, None] = {}
    for part in [*(t.val for t in node.targetList or ()), node.havingClause, *order]:
        for n in _outside(s, part):
            name, item = _column(n), s.own(n)
            if item is not None and name not in grouped and not _follows(s, item, grouped):
                lost[f"{item.name}.{name}" if item.name else str(name)] = None
    if lost:
        listed = ", ".join(lost)
        s.fails("NOT_GROUPED", f"{listed} kolonu GROUP BY'da yok ve bir toplama fonksiyonunun (count, max ...) içinde de değil",
                f"The column {listed} is not in GROUP BY and not inside an aggregate (count, max ...)")


def _outside(s: _Shape, node: Any) -> Iterator[Any]:
    """The columns of an expression that are not inside an aggregate."""
    if isinstance(node, ast.ColumnRef):
        yield node
        return
    if isinstance(node, (ast.GroupingFunc, ast.SelectStmt, ast.JsonObjectAgg, ast.JsonArrayAgg)) or (
            isinstance(node, ast.FuncCall) and node.over is None and (node.agg_within_group or node.funcname[-1].sval in _AGGREGATES or _own_aggregate(s, node))):
        return
    children = node if isinstance(node, (list, tuple)) else [getattr(node, attr) for attr in node] if isinstance(node, ast.Node) else ()
    for child in children:
        yield from _outside(s, child)


def _own_aggregate(s: _Shape, node: Any) -> bool:
    """A function that is not one of PostgreSQL's may be an aggregate that was added to the database."""
    name = node.funcname[-1].sval
    return name not in (s.q.r.volatility_by_name or {}) or s.q.own_function(name)


def _follows(s: _Shape, item: "_Item", grouped: set[str]) -> bool:
    """"… when any grouping expression … the ungrouped column is functionally dependent on the grouped columns": they contain
    the primary key of its table (sql-select.html#SQL-GROUPBY). True also when the key is not known."""
    if item.source is None:
        return False
    table = s.q.r.table(item.source)
    if item.source in s.q.o.created | s.q.o.keys_added or table is None or table.definitions_incomplete:
        return item.source not in s.q.o.views or item.source in s.q.o.created
    return any(ix.is_primary and set(ix.key_columns or ix.columns) <= grouped for ix in table.indexes)


# ----------------------------------------------------------------- DISTINCT and FOR UPDATE


def _distinct(s: _Shape, node: Any) -> None:
    order = [x.node for x in node.sortClause or ()]
    if not node.distinctClause or not all(isinstance(o, ast.ColumnRef) and _column(o) for o in order):
        return
    targets = node.targetList or ()
    outputs = {t.name or _column(t.val): t.val for t in targets}
    if any(isinstance(n, ast.A_Star) for t in targets for n in nodes(t.val)) or None in outputs:
        return
    if node.distinctClause[0] is None:                      # DISTINCT
        for o in order:
            name = _column(o)
            if name not in outputs and name not in {_column(t.val) for t in targets} and s.own(o) is not None:
                s.fails("ORDER_BY_DISTINCT", f"SELECT DISTINCT ile ORDER BY yalnızca listedeki kolonları kullanabilir; {name} listede yok",
                        f"With SELECT DISTINCT, ORDER BY can only use what is in the select list; {name} is not in it")
                return
        return
    keys = [_column(k) for k in node.distinctClause]        # DISTINCT ON
    renamed = {n for n, v in outputs.items() if n != _column(v)}
    names = [_column(o) for o in order]
    if None in keys or renamed & {*keys, *names}:
        return
    left = set(keys)
    for name in names:
        if not left:
            return
        if name not in keys:
            s.fails("ORDER_BY_DISTINCT", f"DISTINCT ON kolonları ({', '.join(sorted(set(keys)))}) ORDER BY'ın başında olmalı; {name} onlardan biri değil",
                    f"The columns of DISTINCT ON ({', '.join(sorted(set(keys)))}) have to come first in ORDER BY; {name} is not one of them")
            return
        left.discard(name)


def set_operation(q: "Queries", node: Any, level: "_Level") -> None:
    if node.lockingClause:
        _not_lockable(_Shape(q, level), node.lockingClause[0], node.op.name.removeprefix("SETOP_"))


def _not_lockable(s: _Shape, lock: Any, what: str) -> None:
    clause = {"LCS_FORUPDATE": "FOR UPDATE", "LCS_FORNOKEYUPDATE": "FOR NO KEY UPDATE", "LCS_FORSHARE": "FOR SHARE",
              "LCS_FORKEYSHARE": "FOR KEY SHARE"}.get(lock.strength.name, "FOR UPDATE")
    s.fails("NOT_LOCKABLE", f"{clause}, {what} ile birlikte kullanılamaz", f"{clause} is not allowed with {what}")


def _locks(s: _Shape, node: Any, aggregates: bool) -> None:
    if not node.lockingClause:
        return
    windows = any(isinstance(n, ast.FuncCall) and n.over is not None for n in nodes([t.val for t in node.targetList or ()]))
    for there, what in ((node.distinctClause, "DISTINCT"), (node.groupClause, "GROUP BY"), (node.havingClause, "HAVING"),
                        (aggregates, msg("bir toplama fonksiyonu", "an aggregate")), (windows, msg("bir pencere fonksiyonu", "a window function"))):
        if there:
            _not_lockable(s, node.lockingClause[0], what)
            return
    # a WHERE that no row of NULLs passes turns the outer join into an inner one, and then the lock is allowed
    if node.whereClause is not None or len(node.fromClause or ()) != 1:
        return
    optional = _optional(node.fromClause[0])
    for lock in node.lockingClause:
        wanted = [r.relname for r in lock.lockedRels or ()]
        hit = next((n for n in optional if n in wanted or not wanted), None)
        if hit is not None:
            _not_lockable(s, lock, msg(f"dış join'in boş kalabilen tarafı ({hit})", f"the optional side of an outer join ({hit})"))
            return


def _optional(node: Any) -> list[str]:
    """The tables whose columns can be NULL because of an outer join, for a chain of joins on the left side."""
    if not isinstance(node, ast.JoinExpr) or node.alias is not None:
        return []
    left, right = ([(x.alias.aliasname if x.alias is not None else x.relname)] if isinstance(x, ast.RangeVar) else [] for x in (node.larg, node.rarg))
    if node.jointype == _LEFT:
        return [*_optional(node.larg), *right]
    return right + left if node.jointype == _FULL else left if node.jointype == _RIGHT else []


__all__ = ["check", "conditions", "nodes", "set_operation", "simple"]
