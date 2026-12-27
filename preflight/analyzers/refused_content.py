"""Statements that PostgreSQL refuses because of what they say about columns and values: a column that is not there or is
named twice, more values than columns, ON CONFLICT without a unique index, a CREATE TABLE that contradicts itself.

Part of refused.py, with the same limits: only what the snapshot and the script settle. Each rule was measured on
PostgreSQL 18 (tests/test_against_postgres.py). The columns of a query are checked for a query on one table without
subqueries; in a join the shadow database has to find them.
https://www.postgresql.org/docs/18/sql-insert.html, sql-createtable.html
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums, parse_sql
from pglast.stream import RawStream

from preflight.analyzers import functions
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_KEYS = {enums.ConstrType.CONSTR_PRIMARY: "PRIMARY KEY", enums.ConstrType.CONSTR_UNIQUE: "UNIQUE"}
# single names that are rows, not columns: RETURNING old, new and ON CONFLICT's excluded
_ROWS = {"old", "new", "excluded"}


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.InsertStmt):
        _insert(c, node)
    elif isinstance(node, ast.UpdateStmt):
        _update(c, node)
    elif isinstance(node, ast.DeleteStmt) and not node.usingClause:
        _query_columns(c, node.relation, [node.whereClause, _returning(node)], node.withClause)
    elif isinstance(node, ast.SelectStmt):
        _select(c, node)
    elif isinstance(node, ast.CopyStmt) and node.relation is not None:
        _named(c, node.relation, [x.sval for x in node.attlist or ()])
    elif isinstance(node, ast.CreateStmt):
        _create_table(c, node)
    elif isinstance(node, (ast.ViewStmt, ast.CreateTableAsStmt)):
        _create_from_query(c, node)
    elif isinstance(node, ast.CreateStatsStmt) and len(node.relations) == 1 and isinstance(node.relations[0], ast.RangeVar):
        _named(c, node.relations[0], [*(e.name for e in node.exprs if e.name), *functions.column_refs([e.expr for e in node.exprs])])
    elif isinstance(node, ast.CommentStmt) and node.objtype == enums.ObjectType.OBJECT_COLUMN and len(node.object) in {2, 3}:
        *schema, table, column = [p.sval for p in node.object]
        _named(c, ast.RangeVar(relname=table, schemaname=schema[0] if schema else None), [column])
    elif isinstance(node, ast.GrantStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        for on in node.objects or ():
            if isinstance(on, ast.RangeVar):
                _named(c, on, [x.sval for p in node.privileges or () for x in p.cols or ()])


# ----------------------------------------------------------------- DML


def _insert(c: "_Check", node: Any) -> None:
    name, columns = _name(c, node.relation), [t.name for t in node.cols or ()]
    if c.kind(name) not in {"r", "p", None}:
        return
    _twice(c, columns, name)
    source = node.selectStmt
    rows = _rows(source)
    have = c.columns(name)
    targets = columns or have
    if rows and targets is not None:
        widths = {len(row) for row in rows}
        if max(widths) > len(targets):
            c.fails("TOO_MANY_VALUES", msg(f"INSERT {max(widths)} değer veriyor, hedefte {len(targets)} kolon var; ifade hata verir.",
                                           f"The INSERT gives {max(widths)} values for {len(targets)} columns; the statement fails."))
        elif columns and min(widths) < len(columns):
            c.fails("TOO_FEW_VALUES", msg(f"INSERT {len(columns)} kolon sayıyor ama {min(widths)} değer veriyor; ifade hata verir.",
                                          f"The INSERT names {len(columns)} columns and gives {min(widths)} values; the statement fails."))
        else:
            given = [t for row in rows for t, value in zip(targets, row) if not isinstance(value, ast.SetToDefault)]
            _only_default(c, name, given, "INSERT", overriding=node.override != enums.OverridingKind.OVERRIDING_NOT_SET)
    if node.onConflictClause is not None:
        _on_conflict(c, name, node.onConflictClause)


def _rows(source: Any) -> list[tuple] | None:
    """The values of an INSERT, a SELECT as one row; None when their number is not certain (a *)."""
    if source is None:
        return None
    if source.valuesLists:
        rows = [tuple(row) for row in source.valuesLists]
    else:
        while source.larg is not None:
            source = source.larg
        rows = [tuple(source.valuesLists[0])] if source.valuesLists else [tuple(t.val for t in source.targetList or ())]
    return None if any(_expands(v) for row in rows for v in row) or not rows[0] else rows


def _expands(value: Any) -> bool:
    """a, t.*, (row).*: more than one column."""
    parts = value.fields if isinstance(value, ast.ColumnRef) else value.indirection if isinstance(value, ast.A_Indirection) else ()
    return any(isinstance(p, ast.A_Star) for p in parts or ())


def _update(c: "_Check", node: Any) -> None:
    name = _name(c, node.relation)
    if c.kind(name) not in {"r", "p", None}:
        return
    whole = [t for t in node.targetList if not t.indirection]       # not a[1] = ..., row.field = ...
    _twice(c, [t.name for t in whole], name)
    _only_default(c, name, [t.name for t in whole if not isinstance(t.val, ast.SetToDefault)], "UPDATE")
    if not node.fromClause:
        _query_columns(c, node.relation, [[t.val for t in node.targetList], node.whereClause, _returning(node)], node.withClause)


def _only_default(c: "_Check", name: str, given: list[str], operation: str, overriding: bool = False) -> None:
    """https://www.postgresql.org/docs/18/ddl-generated-columns.html, ddl-identity-columns.html"""
    table = c.table(name)
    if table is None or name in c.o.columns or table.rules or c.o.opaque:
        return
    for column in table.columns:
        always = column.generated or (column.identity == "a" and not overriding)
        if always and column.name in given and (name, column.name) not in c.o.altered:
            what = msg("üretilen bir kolon", "is a generated column") if column.generated else msg(
                "GENERATED ALWAYS bir identity kolonu", "is an identity column defined as GENERATED ALWAYS")
            c.fails("COLUMN_STATE", msg(f"{name}.{column.name} {what}; {operation} ona yalnızca DEFAULT verebilir, ifade hata verir.",
                                        f"{name}.{column.name} {what}; {operation} can only give it DEFAULT, the statement fails."))


def _on_conflict(c: "_Check", name: str, clause: Any) -> None:
    """"All table_name unique indexes that, without regard to order, contain exactly the conflict_target-specified
    columns/expressions are inferred (chosen) as arbiter indexes" (sql-insert.html)."""
    infer, table = clause.infer, c.table(name)
    if infer is None:
        return
    if infer.conname:
        c._constraint_exists(name, infer.conname)
        return
    columns = [e.name for e in infer.indexElems or ()]
    if None in columns:
        return
    if not c._columns_exist(name, columns) or infer.whereClause is not None or table is None or table.definitions_incomplete \
            or name in c.o.keys_added or name in c.o.columns:
        return
    if not any(ix.is_unique and not ix.is_partial and set(ix.key_columns or ix.columns) == set(columns)
               and c.taken(f"{table.schema}.{ix.name}") and not c._constraint_gone(name, ix.constraint or ix.name) for ix in table.indexes):
        c.fails("NO_UNIQUE_KEY", msg(f"{name} ({', '.join(columns)}) üzerinde unique kısıt ya da indeks yok; ON CONFLICT hata verir.",
                                     f"{name} ({', '.join(columns)}) has no unique constraint or index; ON CONFLICT fails."))


# ----------------------------------------------------------------- queries


def _select(c: "_Check", node: Any) -> None:
    if node.larg is not None or node.valuesLists or len(node.fromClause or ()) != 1 or not isinstance(node.fromClause[0], ast.RangeVar):
        return
    # GROUP BY, ORDER BY and HAVING may name an output column
    outputs = {t.name for t in node.targetList or () if t.name}
    _query_columns(c, node.fromClause[0], [node.targetList, node.whereClause, node.groupClause, node.havingClause, node.sortClause],
                   node.withClause, outputs)


def _query_columns(c: "_Check", relation: Any, parts: list[Any], ctes: Any, outputs: Iterable[str] = ()) -> None:
    alias = relation.alias
    if ctes is not None or (alias is not None and alias.colnames) or _has(parts, ast.SubLink):
        return
    used = {n.fields[0].sval for n in _all(parts, ast.ColumnRef) if len(n.fields) == 1 and isinstance(n.fields[0], ast.String)}
    c._columns_exist(_name(c, relation), used - set(outputs) - _ROWS - ({alias.aliasname} if alias is not None else set()))


def _create_from_query(c: "_Check", node: Any) -> None:
    query, names = node.query, node.aliases if isinstance(node, ast.ViewStmt) else node.into.colNames
    if not isinstance(query, ast.SelectStmt):
        return
    _select(c, query)
    rows = _rows(query)
    if rows and names and len(names) > len(rows[0]):
        c.fails("TOO_FEW_VALUES", msg(f"{len(names)} kolon adı verildi ama sorgu {len(rows[0])} kolon döndürüyor; ifade hata verir.",
                                      f"{len(names)} column names are given and the query returns {len(rows[0])} columns; the statement fails."))
    if rows and not query.valuesLists and isinstance(node, ast.ViewStmt):
        while query.larg is not None:
            query = query.larg
        outputs = [t.name or (t.val.fields[-1].sval if isinstance(t.val, ast.ColumnRef) else None) for t in query.targetList or ()]
        given = [a.sval for a in names or ()]
        _twice(c, [n for n in [*given, *outputs[len(given):]] if n], c.stmt.ddl.object_name)


# ----------------------------------------------------------------- CREATE TABLE


def _create_table(c: "_Check", node: Any) -> None:
    name = c.r.new_name(TableRef(node.relation.relname, node.relation.schemaname))
    if node.if_not_exists and c.taken(name):
        return
    elements = list(node.tableElts or ())
    columns = {e.colname: e for e in elements if isinstance(e, ast.ColumnDef)}
    _twice(c, [e.colname for e in elements if isinstance(e, ast.ColumnDef)], name)
    if node.partbound is not None:
        parent = _name(c, node.inhRelations[0])
        if c.kind(parent) not in {"p", None}:
            c.fails("WRONG_OBJECT_KIND", msg(f"{parent} bölümlenmiş bir tablo değil; bölümü olamaz, ifade hata verir.",
                                             f"{parent} is not a partitioned table; it cannot have partitions, the statement fails."))
    constraints = [(e, None) for e in elements if isinstance(e, ast.Constraint)] + [
        (k, column) for column, e in columns.items() for k in e.constraints or ()]
    if sum(k.contype == enums.ConstrType.CONSTR_PRIMARY for k, _ in constraints) > 1:
        c.fails("ALREADY_EXISTS", msg(f"{name} için birden fazla primary key verildi; ifade hata verir.",
                                      f"{name} is given more than one primary key; the statement fails."))
    # LIKE, INHERITS, OF and PARTITION OF bring columns that are not listed here
    closed = not node.inhRelations and node.ofTypename is None and not any(isinstance(e, ast.TableLikeClause) for e in elements)
    keys = node.partspec.partParams if node.partspec is not None else ()
    wanted = {p.name for p in keys if p.name} | functions.column_refs([p.expr for p in keys if p.expr is not None])
    for k, column in constraints:
        own = [column] if column else [x.sval for x in (*(k.keys or ()), *(k.fk_attrs or ()))]
        wanted |= {*own, *(x.sval for x in k.including or ()), *functions.column_refs(k.raw_expr)}
        if k.contype in _KEYS:
            _twice(c, own, name)
            _covers_key(c, name, own, keys, _KEYS[k.contype])
        if k.contype == enums.ConstrType.CONSTR_FOREIGN and set(own) <= set(columns):
            types = [RawStream()(columns[x].typeName) for x in own]
            c.foreign_key(".".join(filter(None, (k.pktable.schemaname, k.pktable.relname))), [x.sval for x in k.pk_attrs or ()], types, name)
    lost = sorted(wanted - set(columns) - {"tableoid", node.relation.relname})
    if closed and lost:
        c.missing(msg(f"{', '.join(lost)} kolonu", f"column {', '.join(lost)}"), name)


def _covers_key(c: "_Check", name: str, own: list[str], keys: Any, what: str) -> None:
    lost = sorted({p.name for p in keys if p.name} - set(own))
    if keys and (lost or any(p.expr is not None for p in keys)):
        why = msg(f"bölümleme kolonları eksik: {', '.join(lost)}", f"it lacks the partition columns {', '.join(lost)}") if lost else msg(
            "bölümleme anahtarı bir ifade içeriyor", "the partition key has an expression")
        c.fails("PARTITION_KEY_NOT_COVERED", msg(f"{name} üzerindeki {what} tüm bölümleme kolonlarını içermek zorunda; {why}. İfade hata verir.",
                                                 f"The {what} on {name} must include every partition column; {why}. The statement fails."))


# ----------------------------------------------------------------- helpers


def _name(c: "_Check", relation: Any) -> str:
    return c.r.relation(TableRef(relation.relname, relation.schemaname))[0]


def _named(c: "_Check", relation: Any, columns: Iterable[str]) -> None:
    c._columns_exist(_name(c, relation), columns)


def _twice(c: "_Check", columns: list[str], where: str) -> None:
    twice = [x for x, n in Counter(columns).items() if n > 1]
    if twice:
        c.fails("NAMED_TWICE", msg(f"{where}: {', '.join(twice)} kolonu birden fazla kez yazılmış; ifade hata verir.",
                                   f"{where}: the column {', '.join(twice)} is named more than once; the statement fails."))


def _returning(node: Any) -> Any:
    clause = getattr(node, "returningClause", None)     # PostgreSQL 18's parser
    return clause.exprs if clause is not None else getattr(node, "returningList", None)


def _all(node: Any, kind: type) -> list[Any]:
    if isinstance(node, (list, tuple)):
        return [x for n in node for x in _all(n, kind)]
    if not isinstance(node, ast.Node):
        return []
    return [*([node] if isinstance(node, kind) else []), *(x for attr in node for x in _all(getattr(node, attr), kind))]


def _has(node: Any, kind: type) -> bool:
    return bool(_all(node, kind))


__all__ = ["check"]
