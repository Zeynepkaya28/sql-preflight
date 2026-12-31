"""Whether a table has rows at this point of the script, and whether a column of it can still have NULLs.

``ADD COLUMN ... NOT NULL`` without a default fails when there is a row, ``SET NOT NULL`` when there is a NULL
(https://www.postgresql.org/docs/18/sql-altertable.html). The snapshot knows the size of every table: an ordinary table
of 0 bytes has no rows. ``reltuples`` does not tell: it is -1 before the first VACUUM or ANALYZE, and 0 until the next one
after a table was filled (https://www.postgresql.org/docs/18/catalog-pg-class.html). A partitioned table has no storage of
its own; its partitions tell.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pglast import ast

from preflight.analyzers.changes import tables_changed
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.resolver import Resolver
    from preflight.metadata.models import Table

NONE, SOME, UNKNOWN = "none", "some", "unknown"
# built-in functions that a backfill typically uses and that never return NULL when they are called without one
_NEVER_NULL = {"now", "clock_timestamp", "statement_timestamp", "transaction_timestamp", "gen_random_uuid", "uuidv4", "uuidv7", "random"}


def _below(resolver: "Resolver", table: "Table") -> list[str]:
    return [*(t.qualified for t in resolver.descendants(table)), *resolver.all_inheritance_children(table)]


def _own_way(o: "ScriptObjects", resolver: "Resolver", table: "Table", event: str) -> bool:
    """Whether a trigger or a rule can make the statement do something else to the rows."""
    return any(event in t.events and t.timing == "BEFORE" for t in o.triggers_of(table)) or any(r.event == event for r in o.rules_of(table))


def note(o: "ScriptObjects", stmt: Any, node: Any, resolver: "Resolver") -> None:
    if stmt.statement_type == "COPY FROM":
        for name in (resolver.qualified(t) for t in stmt.tables_written):
            table = resolver.table(name)
            for n in [name, *(_below(resolver, table) if table is not None else ())]:
                o.rows_now[n] = "added" if o.rows_now.get(n) is None else SOME if o.rows_now[n] == SOME else UNKNOWN
            o.not_null_now -= {(t, c) for t, c in o.not_null_now if t == name}
        return
    ddl = stmt.ddl
    if ddl is not None and ddl.target_table is not None and (
            ddl.object_type == "COLUMN" and ddl.operation.endswith(" RENAME") or any(s.raw_type == "AT_AlterColumnType" for s in ddl.subcommands)):
        name = resolver.qualified(ddl.target_table)     # USING may replace a NULL; another column may have the name now
        table = resolver.table(name)
        o.values_changed |= {name, *(_below(resolver, table) if table is not None else ())}
        o.not_null_now -= {(t, c) for t, c in o.not_null_now if t in o.values_changed}
    if not stmt.modifications:
        return
    target = {resolver.qualified(m.table) for m in stmt.modifications}
    left = {n for m in stmt.modifications if m.table.only and (t := resolver.table(resolver.qualified(m.table))) is not None
            for n in _below(resolver, t)} - target          # ONLY: the children keep their rows
    for name, events in tables_changed(stmt, resolver).items():
        if name in left:
            if any(m.cascade for m in stmt.modifications):
                o.rows_now[name] = UNKNOWN
            continue
        table = resolver.table(name)
        only = any(m.table.only and resolver.qualified(m.table) == name for m in stmt.modifications)
        names = [name, *(_below(resolver, table) if table is not None and not only else ())]
        plain = table is not None and name in target and len(stmt.modifications) == 1
        if any(e.startswith("TRUNCATE") for e in events):
            _set(o, names, NONE)
        elif isinstance(node, ast.DeleteStmt) and plain and node.whereClause is None and not node.usingClause \
                and not any(_own_way(o, resolver, t, "DELETE") for t in map(resolver.table, names) if t is not None):
            _set(o, names, NONE)
        elif events & {"DELETE", "MERGE"}:
            _set(o, names, UNKNOWN)
        elif "INSERT" in events:
            sure = isinstance(node, ast.InsertStmt) and plain and table.kind == "r" and not node.onConflictClause \
                and getattr(node.selectStmt, "valuesLists", None) and not _own_way(o, resolver, table, "INSERT")
            for n in names:
                if sure or o.rows_now.get(n) != SOME:
                    o.rows_now[n] = SOME if sure else UNKNOWN if o.rows_now.get(n) == NONE else "added"
            o.not_null_now -= {(t, c) for t, c in o.not_null_now if t in names}
        if "UPDATE" in events or events & {"DELETE", "MERGE"}:
            o.values_changed |= set(names)
        if "UPDATE" in events:
            columns = {t.name for t in node.targetList or ()} if isinstance(node, ast.UpdateStmt) and plain else None
            o.not_null_now -= {(t, c) for t, c in o.not_null_now if t in names and (columns is None or c in columns)}
        if plain and not _own_way(o, resolver, table, "UPDATE") and (filled := _filled(node)):
            o.not_null_now |= {(n, c) for n in names for c in filled}


def _set(o: "ScriptObjects", names: list[str], state: str) -> None:
    for n in names:
        o.rows_now[n] = state


def _filled(node: Any) -> set[str]:
    """The columns without a NULL after ``UPDATE t SET c = 0 [WHERE c IS NULL]`` or ``DELETE FROM t WHERE c IS NULL``."""
    if not isinstance(node, (ast.UpdateStmt, ast.DeleteStmt)):
        return set()
    where = node.whereClause
    looked_for = None
    if isinstance(where, ast.NullTest) and where.nulltesttype.name == "IS_NULL" and isinstance(where.arg, ast.ColumnRef):
        looked_for = where.arg.fields[-1].sval if isinstance(where.arg.fields[-1], ast.String) else None
    if isinstance(node, ast.DeleteStmt):
        return {looked_for} if looked_for and not node.usingClause else set()
    if node.fromClause or (where is not None and looked_for is None):
        return set()
    return {t.name for t in node.targetList or () if isinstance(t, ast.ResTarget) and not t.indirection and _not_null(t.val)
            and looked_for in (None, t.name)}


def _not_null(value: Any) -> bool:
    while isinstance(value, ast.TypeCast):
        value = value.arg
    if isinstance(value, ast.CoalesceExpr):
        return any(_not_null(a) for a in value.args)
    if isinstance(value, ast.FuncCall):
        return value.funcname[-1].sval in _NEVER_NULL and not value.args
    if isinstance(value, ast.SQLValueFunction):
        return value.op.name.startswith(("SVFOP_CURRENT_DATE", "SVFOP_CURRENT_TIME", "SVFOP_LOCALTIME"))
    return isinstance(value, ast.A_Const) and not value.isnull


def rows(resolver: "Resolver", table: "Table") -> str:
    """NONE, SOME or UNKNOWN: of the table with its partitions and inheritance children."""
    o = resolver.objects
    states = set()
    for name in dict.fromkeys([table.qualified, *_below(resolver, table)]):
        t = table if name == table.qualified else resolver.table(name)
        if t is not None and t.kind == "p":
            continue
        now = o.rows_now.get(name)
        if t is None:
            state = now if now in {NONE, SOME} else UNKNOWN
        elif now in {NONE, SOME, UNKNOWN}:
            state = now
        elif t.size_bytes == 0 and not t.size_is_estimate:
            state = UNKNOWN if now == "added" else NONE
        else:
            state = SOME if t.reltuples > 0 else UNKNOWN
        states.add(state)
    if o.opaque:        # code that is not analyzed has run
        return UNKNOWN
    return SOME if SOME in states else UNKNOWN if UNKNOWN in states else NONE


def may_have_nulls(resolver: "Resolver", table: "Table", column: str) -> str:
    """What the statistics' NULLs are worth: NONE when the script has replaced them, SOME when they are still there."""
    from preflight.analyzers.partitions import above

    o = resolver.objects
    around = {table.qualified, *(t.qualified for t in above(resolver, table)), *_below(resolver, table)}
    if (table.qualified, column) in o.not_null_now:
        return NONE
    return UNKNOWN if o.opaque or around & o.values_changed or any(o.rows_now.get(n) in {NONE, UNKNOWN} for n in around) else SOME


__all__ = ["NONE", "SOME", "UNKNOWN", "may_have_nulls", "note", "rows"]
