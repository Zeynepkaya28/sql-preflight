"""The names and types in queries and DML: a column or table alias that is not there, a name that two tables have, operators
and assignments between types that do not go together, a quoted constant that is not a value of its type, and NOT NULL
columns that an INSERT leaves empty.

Part of refused.py, with the same limits. Names are resolved as PostgreSQL does it: the tables of the FROM clause first,
then those of the query around it; ON sees only its own join; a subquery in FROM sees its neighbours only with LATERAL. When
the columns of one of the tables are not known (a function in FROM, a table that is not in the snapshot), nothing is said
about the names that could be its columns. Each rule was measured on PostgreSQL 18 (tests/test_refused_queries.py).
https://www.postgresql.org/docs/18/sql-select.html, queries-table-expressions.html, sql-expressions.html

Calls and operators that do not fit their values are in refused_calls.py. Not covered: attributes of composite types, and the bodies of functions and rules.
The shadow database finds those. How the parts of a query go together (GROUP BY, FOR UPDATE ...) is in refused_shape.py.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Iterable

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import catalog, literals, refused_calls, refused_clauses, refused_shape
from preflight.analyzers.literals import Constant
from preflight.i18n import msg
from preflight.parser.models import TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

SYSTEM_COLUMNS = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
# "t.f" is also a call of the function f with the row t. These functions of pg_catalog take any row (measured: every
# function of pg_catalog written like that); user-defined ones are all taken to.
# https://www.postgresql.org/docs/18/xfunc-sql.html#XFUNC-SQL-COMPOSITE-FUNCTIONS
_ROW_FUNCTIONS = set("""
    any_out any_value anycompatible_out anycompatiblenonarray_out anyelement_out anynonarray_out array_agg concat count hash_record
    json_agg json_agg_strict json_build_array json_build_object jsonb_agg jsonb_agg_strict jsonb_build_array jsonb_build_object max min
    num_nonnulls num_nulls pg_collation_for pg_column_compression pg_column_size pg_column_toast_chunk_id pg_restore_attribute_stats
    pg_restore_relation_stats pg_typeof quote_literal quote_nullable record_out record_send row_to_json to_json to_jsonb
""".split())
_KINDS = enums.A_Expr_Kind
_NOW = {"now", "transaction_timestamp", "statement_timestamp", "clock_timestamp"}
_SESSION_VALUES = {"CURRENT_DATE": "date", "CURRENT_TIMESTAMP": "timestamp with time zone", "LOCALTIMESTAMP": "timestamp without time zone"}
Columns = list[tuple[str | None, str | None]]       # (name, type); None: not known


@dataclass
class _Item:
    """What a FROM clause names. columns None: not known."""

    name: str | None
    columns: Columns | None
    relation: str | None = None             # schema.name of a table written without an alias
    system: bool = False                    # has ctid and the like
    hidden: set[str] = field(default_factory=set)       # names that only work with the table's name in front
    qualified_only: bool = False            # old and new in RETURNING
    joined: bool = False                    # part of a JOIN: its system columns need the table's name in front
    out_of_reach: bool = False              # there, but not visible from here: another item of the same FROM clause
    source: str | None = None               # schema.name of the table, also when it has an alias

    def names(self) -> set[str | None]:
        return {n for n, _ in self.columns or ()}

    @property
    def certain(self) -> bool:
        return self.columns is not None and all(n is not None for n, _ in self.columns)

    def type_of(self, name: str) -> str | None:
        return next((t for n, t in self.columns or () if n == name), None)


@dataclass
class _Level:
    items: list[_Item]
    parent: "_Level | None" = None

    def chain(self) -> Iterable["_Level"]:
        level: _Level | None = self
        while level is not None:
            yield level
            level = level.parent


class Queries:
    """``fails(code, text)`` for a certain error, ``possible(code, text)`` when it depends on the rows."""

    def __init__(self, resolver: "Resolver", fails: Callable[[str, str], None] | None = None,
                 possible: Callable[[str, str], None] | None = None, names: bool = True) -> None:
        self.r, self.o = resolver, resolver.objects
        self._fails, self._possible, self.report_names = fails, possible, names
        self.said: set[str] = set()
        self.top: Any = None                        # the WITH of the statement itself: only that one may write
        self.merging = False                        # in the RETURNING of a MERGE
        self.silent: set[str] = set()               # WITH names of statements without RETURNING
        self.not_immutable: list[str] = []          # functions and casts
        self.lost: dict[str, list[str]] = {}        # table -> columns it does not have
        snapshot = resolver.snapshot
        # a snapshot from before 0.4.56 (no own_operator_classes) did not look at casts and operators of enums
        self.own_operators = getattr(snapshot, "own_operators", None) is not False or "extension" in self.o.operators_created \
            or getattr(snapshot, "own_operator_classes", None) is None
        self.own_arithmetic = getattr(snapshot, "own_arithmetic", None) is not False or self.own_operators

    # ----------------------------------------------------------------- reporting

    def fails(self, code: str, text: str) -> None:
        if self._fails is not None and text not in self.said:
            self.said.add(text)
            self._fails(code, text)

    def possible(self, code: str, text: str) -> None:
        if self._possible is not None and text not in self.said:
            self.said.add(text)
            self._possible(code, text)

    def mismatch(self, text: str, extra: str, arithmetic: bool = False) -> None:
        """A missing operator or cast, unless the database has more of them than PostgreSQL."""
        if not (self.own_arithmetic if arithmetic else self.own_operators):
            self.fails("TYPE_MISMATCH", f"{text}; {extra}")
        else:
            self.possible("TYPE_MISMATCH", text + msg(
                "; veritabanına sonradan eklenmiş bir operatör ya da cast yoksa ifade hata verir.",
                "; the statement fails unless the database has an operator or cast that was added to it."))

    def missing(self, column: str, where: str) -> None:
        if self.report_names and column not in self.lost.setdefault(where, []):
            self.lost[where].append(column)

    def finish(self) -> None:
        for where, columns in self.lost.items():
            listed = ", ".join(sorted(columns))
            if where:
                self.fails("DOES_NOT_EXIST", msg(f"{where} üzerinde {listed} kolonu yok; ifade hata verir.", f"{where} has no column {listed}; the statement fails."))
            else:
                self.fails("DOES_NOT_EXIST", msg(f"{listed} kolonu sorgudaki tabloların hiçbirinde yok; ifade hata verir.",
                                                 f"None of the tables in the query has the column {listed}; the statement fails."))

    # ----------------------------------------------------------------- names

    def column(self, level: _Level, ref: Any) -> str | None:
        parts = [f.sval for f in ref.fields if isinstance(f, ast.String)]
        star = any(isinstance(f, ast.A_Star) for f in ref.fields)
        if star or len(parts) > 3:
            if len(parts) == 1:
                self._item(level, parts[0], None)
            return None
        if len(parts) == 1:
            return self._bare(level, parts[0])
        if len(parts) == 2:
            item = self._item(level, parts[0], None)
        else:
            item = self._item(level, parts[1], f"{parts[0]}.{parts[1]}")
        return self._of(item, parts[-1]) if item is not None else None

    def _of(self, item: _Item, column: str) -> str | None:
        if column in item.names():
            return item.type_of(column)
        if item.certain and not (item.system and column in SYSTEM_COLUMNS) and not self._row_function(column):
            self.missing(column, item.relation or item.name or "")
        return None

    def _row_function(self, name: str) -> bool:
        return name in _ROW_FUNCTIONS or self.own_function(name)

    def own_function(self, name: str) -> bool:
        """Whether the database or the script has a function with that name that is not one of PostgreSQL's."""
        if name in self.o.functions_created or name in self.r.functions_in_script:
            return True
        found = (self.r.volatility_by_name or {}).get(name, {})
        return any(schema != "pg_catalog" for schema in found) or any(
            cut(f)[2] == name and not f.startswith("pg_catalog.") for f in getattr(self.r.snapshot, "other_functions", None) or ())

    def _bare(self, level: _Level, name: str) -> str | None:
        unsure = False
        for at in level.chain():
            seen = [i for i in at.items if not i.out_of_reach]
            found = [i for i in seen if not i.qualified_only and name not in i.hidden and name in i.names()]
            open_ = any(not i.certain and not i.qualified_only for i in seen)
            if len(found) > 1 and not open_ and self.report_names:
                listed = ", ".join(i.name or i.relation or "?" for i in found)
                self.fails("AMBIGUOUS_COLUMN", msg(f"{name} kolonu birden fazla tabloda var ({listed}); önüne tablo adı yazılmadığı için ifade hata verir.",
                                                   f"More than one table has the column {name} ({listed}); without the table's name in front the statement fails."))
                return None
            if found:
                return found[0].type_of(name) if len(found) == 1 and not open_ else None
            if name in SYSTEM_COLUMNS and any(i.system and not i.joined for i in seen):
                return None
            unsure = unsure or open_
        if unsure or any(i.name == name for at in level.chain() for i in at.items):       # a whole row
            return None
        only = level.items if len(level.items) == 1 and level.parent is None else []
        self.missing(name, (only[0].relation or only[0].name or "") if only else "")
        return None

    def _item(self, level: _Level, name: str, relation: str | None) -> _Item | None:
        blocked = False
        for at in level.chain():
            for item in at.items:
                if item.name == name and (relation is None or item.relation == relation):
                    if not item.out_of_reach:
                        return item
                    blocked = True
                blocked = blocked or (item.name is None and item.columns is None)
        if self.report_names and not (blocked and not any(i.name == name for at in level.chain() for i in at.items)):
            here = [i.relation or i.name for at in level.chain() for i in at.items if not i.out_of_reach and (i.relation or i.name)]
            self.fails("DOES_NOT_EXIST", msg(
                f"{relation or name}, sorgunun bu yerinde kullanılabilecek bir tablo ya da takma ad değil (olanlar: {', '.join(here) or 'yok'}); ifade hata verir.",
                f"{relation or name} is not a table or alias that can be used at this place of the query (there are: {', '.join(here) or 'none'}); the statement fails."))
        return None

    # ----------------------------------------------------------------- the FROM clause

    def table(self, relation: Any, ctes: dict[str, Columns | None], alias: bool = True) -> _Item:
        given = relation.alias if alias else None
        if relation.schemaname is None and relation.relname in ctes:
            columns, name, system = ctes[relation.relname], None, False
            if relation.relname in self.silent:
                self.fails("NOT_ALLOWED_HERE", msg(f"WITH {relation.relname} içindeki ifadenin RETURNING'i yok; sonucu okunamaz, ifade hata verir.",
                                                   f"The statement in WITH {relation.relname} has no RETURNING; its result cannot be read, the statement fails."))
        else:
            columns, name, system = self.describe(TableRef(relation.relname, relation.schemaname))
            if name is not None and self.o.kind_of(name, self.r) == "i":
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir indeks; tablo gibi okunamaz ve yazılamaz, ifade hata verir.",
                                                    f"{name} is an index; it cannot be read or written like a table, the statement fails."))
        item = _Item(given.aliasname if given is not None else relation.relname, columns, None if given is not None else name, system, source=name)
        return self._renamed(item, given)

    def describe(self, ref: TableRef) -> tuple[Columns | None, str | None, bool]:
        if self.r.why_unsure(ref) is not None:
            return None, None, True
        name = self.r.relation(ref)[0]
        table = self.r.table(name)
        if not self.o.columns_changed(name) and table is not None and (table.definitions_incomplete or not table.columns):
            return None, name, True
        have = self.o.columns_of(table, name)
        types = self.o.types_of(table, name)
        view = name in self.o.created_views or (name in self.o.views and name not in self.o.created)
        return [(c, types.get(c)) for c in have] if have is not None else None, name, not view

    def _renamed(self, item: _Item, alias: Any) -> _Item:
        names = [n.sval for n in alias.colnames or ()] if alias is not None else []
        if not names or item.columns is None:
            return item if not names else replace(item, columns=None)
        if len(names) > len(item.columns):
            self.fails("COLUMN_COUNT", msg(f"{item.name} için {len(names)} kolon adı verildi ama {len(item.columns)} kolonu var; ifade hata verir.",
                                           f"{item.name} is given {len(names)} column names and has {len(item.columns)} columns; the statement fails."))
            return replace(item, columns=None)
        return replace(item, columns=[(n, t) for n, (_, t) in zip(names, item.columns)] + item.columns[len(names):])

    def from_clause(self, items: Any, parent: _Level | None, ctes: dict) -> tuple[_Level, Columns | None]:
        level = _Level([], parent)
        star: Columns | None = []
        for node in items or ():
            new, columns = self.from_item(node, level, ctes)
            self._twice(level.items, new)
            level.items += new
            star = None if star is None or columns is None else star + columns
        return level, star

    def _twice(self, have: list[_Item], new: list[_Item]) -> None:
        for item in new:
            same = next((i for i in have if i.name == item.name and i.name is not None and not (
                i.relation and item.relation and i.relation != item.relation)), None)
            if same is not None and self.report_names:
                self.fails("NAMED_TWICE", msg(f"{item.name} adı FROM'da birden fazla kez geçiyor; ifade hata verir.",
                                              f"The name {item.name} is in the FROM clause more than once; the statement fails."))

    def from_item(self, node: Any, before: _Level, ctes: dict) -> tuple[list[_Item], Columns | None]:
        if isinstance(node, ast.RangeTableSample):
            items, columns = self.from_item(node.relation, before, ctes)
            refused_clauses.sample(self, node, items[0])
            return items, columns
        if isinstance(node, ast.RangeVar):
            item = self.table(node, ctes)
        elif isinstance(node, ast.RangeSubselect):
            # without LATERAL the neighbours are not visible, but PostgreSQL knows them: a name that only they have is an error
            around = before if node.lateral else _Level([replace(i, out_of_reach=True) for i in before.items], before.parent)
            columns = self.query(node.subquery, around, ctes)
            item = self._renamed(_Item(node.alias.aliasname if node.alias is not None else None, columns), node.alias)
        elif isinstance(node, ast.RangeFunction):
            item = self._function(node, before, ctes)
        elif isinstance(node, ast.JoinExpr):
            return self._join(node, before, ctes)
        else:                                   # XMLTABLE, JSON_TABLE
            alias = getattr(node, "alias", None)
            if isinstance(node, ast.JsonTable):
                refused_clauses.json_input(self, self.expression(getattr(node.context_item, "raw_expr", None), before, ctes), "JSON_TABLE")
                twice = [n for n, k in Counter(n for n, _ in _json_columns(node.columns)).items() if k > 1]
                if twice:
                    self.fails("NAMED_TWICE", msg(f"JSON_TABLE: {twice[0]} kolonu birden fazla kez yazılmış; ifade hata verir.",
                                                  f"JSON_TABLE: the column {twice[0]} is named more than once; the statement fails."))
            named = _json_columns(node.columns) if isinstance(node, ast.JsonTable) else [
                (c.colname, "integer" if c.for_ordinality else RawStream()(c.typeName)) for c in node.columns or ()] if isinstance(node, ast.RangeTableFunc) else None
            item = self._renamed(_Item(alias.aliasname if alias is not None else None, named), alias)
        return [item], item.columns

    def _function(self, node: Any, before: _Level, ctes: dict) -> _Item:
        call = node.functions[0][0] if node.functions else None
        refused_clauses.function(self, node)
        name = call.funcname[-1].sval if isinstance(call, ast.FuncCall) else None
        for function, *rest in node.functions or ():
            # "unnest ( anyarray, anyarray [, ... ] )" is only allowed here (functions-array.html)
            several = isinstance(function, ast.FuncCall) and function.funcname[-1].sval == "unnest" and len(function.args or ()) > 1
            self.walk([function.args if several else function, *rest], before, ctes)
        alias = node.alias.aliasname if node.alias is not None else name
        if node.coldeflist:
            return _Item(alias, [(c.colname, RawStream()(c.typeName)) for c in node.coldeflist])
        columns: Columns | None = None
        if name == "generate_series" and not node.is_rowsfrom and len(call.funcname) == 1:
            columns = [(alias, None)] + ([("ordinality", "bigint")] if node.ordinality else [])
        return self._renamed(_Item(alias, columns), node.alias)

    def _join(self, node: Any, before: _Level, ctes: dict) -> tuple[list[_Item], Columns | None]:
        left, left_star = self.from_item(node.larg, before, ctes)
        # "it is an error for LATERAL to refer to" the side that a RIGHT or FULL JOIN fills with NULLs (sql-select.html)
        seen = [replace(i, out_of_reach=True) for i in left] if node.jointype in {enums.JoinType.JOIN_RIGHT, enums.JoinType.JOIN_FULL} else left
        right, right_star = self.from_item(node.rarg, _Level([*before.items, *seen], before.parent), ctes)
        self._twice(left, right)
        using = [n.sval for n in node.usingClause or ()]
        if node.isNatural:
            known = left_star is not None and right_star is not None and all(n is not None for n, _ in left_star + right_star)
            using = [n for n, _ in left_star if n in {m for m, _ in right_star}] if known else []
            if not known:
                right = [replace(i, columns=None) for i in right]
        merged: Columns = []
        for name in using:
            sides = [self._side(items, name, where) for items, where in ((left, msg("solundaki", "left")), (right, msg("sağındaki", "right")))]
            self.compare("=", sides[0], sides[1])
            merged.append((name, sides[0]))
        left, right = ([replace(i, joined=True) for i in side] for side in (left, right))
        if using:
            right = [replace(i, hidden=i.hidden | set(using)) for i in right]
        if node.quals is not None:
            here = _Level([*left, *right], before.parent)
            hidden = [replace(i, out_of_reach=True) for i in before.items]
            self.condition(node.quals, replace(here, items=[*here.items, *hidden]), ctes, "JOIN ... ON")
        star = None if left_star is None or right_star is None else merged + [c for c in left_star + right_star if c[0] not in using]
        if node.alias is not None:
            item = self._renamed(_Item(node.alias.aliasname, star), node.alias)
            return [item], item.columns
        extra = [_Item(node.join_using_alias.aliasname, merged, qualified_only=True)] if node.join_using_alias is not None else []
        return [*left, *right, *extra], star

    def _side(self, items: list[_Item], name: str, where: str) -> str | None:
        found = next((i for i in items if not i.qualified_only and name in i.names()), None)
        if found is not None:
            return found.type_of(name)
        if self.report_names and all(i.certain for i in items if not i.qualified_only):
            self.fails("DOES_NOT_EXIST", msg(f"USING'deki {name} kolonu join'in {where} tabloda yok; ifade hata verir.",
                                             f"The column {name} in USING is not in the table on the {where} of the join; the statement fails."))
        return None

    # ----------------------------------------------------------------- queries

    def query(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        """Checks a query or DML statement; its output columns."""
        if isinstance(node, ast.SelectStmt):
            return self._select(node, parent, ctes)
        if isinstance(node, ast.InsertStmt):
            return self._insert(node, parent, ctes)
        if isinstance(node, ast.UpdateStmt):
            return self._update(node, parent, ctes)
        if isinstance(node, ast.DeleteStmt):
            return self._delete(node, parent, ctes)
        return self._merge(node, parent, ctes) if isinstance(node, ast.MergeStmt) else None

    def _with(self, clause: Any, parent: _Level | None, ctes: dict) -> dict:
        if clause is None:
            return ctes
        ctes = dict(ctes)
        twice = [n for n, times in Counter(c.ctename for c in clause.ctes).items() if times > 1]
        if twice:
            self.fails("NAMED_TWICE", msg(f"WITH içinde {', '.join(twice)} adı birden fazla kez verilmiş; ifade hata verir.",
                                          f"WITH gives the name {', '.join(twice)} more than once; the statement fails."))
        if clause.recursive:
            ctes |= {c.ctename: None for c in clause.ctes}          # WITH RECURSIVE may also look ahead
        for cte in clause.ctes:
            names = [n.sval for n in cte.aliascolnames or ()]

            def named(columns: Columns | None, cte: Any = cte, names: list[str] = names) -> Columns | None:
                if columns is not None and len(names) > len(columns):
                    self.fails("COLUMN_COUNT", msg(f"WITH {cte.ctename} için {len(names)} kolon adı verildi ama sorgu {len(columns)} kolon döndürüyor; ifade hata verir.",
                                                   f"WITH {cte.ctename} is given {len(names)} column names and its query returns {len(columns)} columns; the statement fails."))
                    return None
                return columns if columns is None or not names else [(n, t) for n, (_, t) in zip(names, columns)] + columns[len(names):]

            q = cte.ctequery
            refused_clauses.with_item(self, clause, cte, ctes, clause is not self.top)
            if clause.recursive and isinstance(q, ast.SelectStmt) and q.larg is not None:
                columns = self._set_operation(q, parent, ctes, lambda left, name=cte.ctename, f=named: {name: f(left)}, cte.ctename)
            else:
                columns = self.query(q, parent, ctes)
            columns = named(columns)
            refused_clauses.search_and_cycle(self, cte, columns)
            if columns is not None and cte.search_clause is not None:
                columns = [*columns, (cte.search_clause.search_seq_column, None)]
            if columns is not None and cte.cycle_clause is not None:
                columns = [*columns, (cte.cycle_clause.cycle_mark_column, None), (cte.cycle_clause.cycle_path_column, None)]
            ctes[cte.ctename] = columns
            self.silent.discard(cte.ctename)
            if isinstance(q, (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)) and not (q.returningClause if hasattr(q, "returningClause") else q.returningList):
                self.silent.add(cte.ctename)
        return ctes

    def _set_operation(self, node: Any, parent: _Level | None, ctes: dict, bind: Callable | None = None, recursive: str | None = None) -> Columns | None:
        ctes = self._with(node.withClause, parent, ctes)
        left = self.query(node.larg, parent, ctes)
        right = self.query(node.rarg, parent, {**ctes, **bind(left)} if bind is not None else ctes)
        if recursive is not None:
            refused_clauses.recursive_types(self, recursive, left, right)
            if node.rarg.larg is None:
                refused_clauses.aggregate_in_recursion(refused_shape._Shape(self, _Level([], parent)), node.rarg, recursive)
        what = node.op.name.removeprefix("SETOP_")
        if left is not None and right is not None and len(left) != len(right):
            self.fails("COLUMN_COUNT", msg(f"{what} iki tarafında farklı sayıda kolon var ({len(left)} ve {len(right)}); ifade hata verir.",
                                           f"The two sides of {what} have {len(left)} and {len(right)} columns; the statement fails."))
            return left
        out = left
        if left is not None and right is not None:
            out = [(n, t if t == u else None) for (n, t), (_, u) in zip(left, right)]
            for (n, t), (_, u) in zip(left, right):
                a, b = literals.describe(t, self.r), literals.describe(u, self.r)
                if a and b and a.group != b.group and "array" not in (a.group, b.group):
                    self.mismatch(msg(f"{what}: {n or '?'} kolonu bir tarafta {t}, öbür tarafta {u}", f"{what}: the column {n or '?'} is {t} on one side and {u} on the other"),
                                  msg("ifade hata verir.", "the statement fails."))
        refused_shape.set_operation(self, node, parent or _Level([]))
        outputs = {n for n, _ in out or ()}
        for sort in node.sortClause or ():
            bare = _bare_name(sort.node)
            if out is not None and None not in outputs and bare is not None and bare not in outputs:
                self.missing(bare, msg(f"{what} sonucu", f"The result of {what}"))
            self._position(sort.node, out, "ORDER BY")
            if bare is None and not isinstance(sort.node, ast.A_Const):
                self.fails("NOT_ALLOWED_HERE", msg(f"{what} sonucunun ORDER BY'ında yalnızca bir çıktı kolonunun adı ya da sırası olabilir, bir ifade olamaz; ifade hata verir.",
                                                   f"ORDER BY on the result of {what} takes only the name or number of an output column, not an expression; the statement fails."))
        return out

    def _select(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        if node.larg is not None:
            return self._set_operation(node, parent, ctes)
        ctes = self._with(node.withClause, parent, ctes)
        if node.valuesLists:
            widths = {len(row) for row in node.valuesLists}
            if len(widths) > 1:
                self.fails("COLUMN_COUNT", msg("VALUES satırlarının uzunlukları farklı; ifade hata verir.", "The rows of VALUES differ in length; the statement fails."))
                return None
            rows = [[self.expression(x, parent or _Level([]), ctes) for x in row] for row in node.valuesLists]
            if any(isinstance(x, ast.SetToDefault) for row in node.valuesLists for x in row):
                self._default_here()
            return [(f"column{i + 1}", self._values([row[i] for row in rows])) for i in range(widths.pop())]
        level, star = self.from_clause(node.fromClause, parent, ctes)
        if not node.fromClause and any(isinstance(t.val, ast.ColumnRef) and len(t.val.fields) == 1 and isinstance(t.val.fields[0], ast.A_Star) for t in node.targetList or ()):
            self.fails("NOT_ALLOWED_HERE", msg("FROM olmadan SELECT * yazılamaz; ifade hata verir.", "SELECT * needs a FROM; the statement fails."))
        out = self._targets(node.targetList, level, star, ctes)
        names = {n for n, _ in out or [(None, None)]}
        self.condition(node.whereClause, level, ctes, "WHERE")
        self.condition(node.havingClause, level, ctes, "HAVING")
        for item in node.groupClause or ():
            self._output_or_input(item, names, level, ctes, out, "GROUP BY")
        for item in [*(s.node for s in node.sortClause or ()), *(d for d in node.distinctClause or () if d is not None)]:
            self._output_or_input(item, names, level, ctes, out, "ORDER BY")
        self.walk([node.windowClause, node.limitCount, node.limitOffset], level, ctes)
        for lock in node.lockingClause or ():
            for relation in lock.lockedRels or ():
                self._item(_Level(level.items), relation.relname, None)
        refused_shape.check(self, node, level)
        return out

    def _default_here(self) -> None:
        self.fails("NOT_ALLOWED_HERE", msg("DEFAULT yalnızca INSERT'in VALUES listesinde ve UPDATE'in SET'inde yazılabilir; ifade hata verir.",
                                           "DEFAULT is only allowed in the VALUES of an INSERT and the SET of an UPDATE; the statement fails."))

    def _values(self, found: list[str | Constant | None]) -> str | None:
        """The type of a column of VALUES; quoted constants alone make a text."""
        quoted = [isinstance(f, Constant) and f.kind in {"string", "null"} for f in found]
        return "text" if all(quoted) and any(f.kind == "string" for f in found) else self.common("VALUES", found)

    def _output_or_input(self, item: Any, names: set[str | None], level: _Level, ctes: dict, out: Columns | None, clause: str) -> None:
        """"… an output column name … or … an input-column name" (sql-select.html), but only as a name of its own."""
        bare = _bare_name(item)
        if isinstance(item, ast.GroupingSet):
            for part in item.content or ():
                self._output_or_input(part, names, level, ctes, out, clause)
        elif bare is None:
            self._position(item, out, clause)
            self.expression(item, level, ctes)
        elif bare not in names and None not in names:
            self._bare(level, bare)

    def _position(self, item: Any, out: Columns | None, clause: str) -> None:
        if isinstance(item, ast.A_Const) and isinstance(item.val, ast.Integer) and out is not None and not 1 <= item.val.ival <= len(out):
            self.fails("COLUMN_COUNT", msg(f"{clause} {item.val.ival}: sorguda {len(out)} kolon var; ifade hata verir.",
                                           f"{clause} {item.val.ival}: the query has {len(out)} columns; the statement fails."))

    def _targets(self, targets: Any, level: _Level, star: Columns | None, ctes: dict) -> Columns | None:
        out: Columns | None = []
        for target in targets or ():
            value = target.val
            if isinstance(value, ast.ColumnRef) and isinstance(value.fields[-1], ast.A_Star):
                columns = star
                if len(value.fields) > 1:
                    parts = [f.sval for f in value.fields[:-1]]
                    item = self._item(level, parts[-1], ".".join(parts) if len(parts) == 2 else None)
                    columns = item.columns if item is not None else None
                out = None if out is None or columns is None else out + columns
                continue
            if isinstance(value, ast.A_Indirection) and isinstance(value.indirection[-1], ast.A_Star):
                self.walk(value.arg, level, ctes)
                out = None
                continue
            if isinstance(value, ast.SetToDefault):
                self._default_here()
            found = self.expression(value, level, ctes)
            if out is not None:
                kept = found if isinstance(found, str) else {"integer": "integer", "boolean": "boolean"}.get(found.kind) if found is not None else None
                out.append((target.name or _name_of(value)[0], kept))
        return out

    # ----------------------------------------------------------------- DML

    def _returning(self, node: Any, items: list[_Item], target: _Item, ctes: dict) -> Columns | None:
        clause = node.returningClause
        if clause is None:
            return None
        rows = {"OLD": "old", "NEW": "new"}
        for option in clause.options or ():
            rows[option.option.name.removeprefix("RETURNING_OPTION_")] = option.value
        taken = {i.name for i in items}
        level = _Level([*items, *(_Item(n, target.columns, system=True, qualified_only=True) for n in rows.values() if n not in taken)])
        star = None if any(i.columns is None for i in items) else [c for i in items for c in i.columns]
        self.merging = isinstance(node, ast.MergeStmt)
        out = self._targets(clause.exprs, level, star, ctes)
        self.merging = False
        return out

    def _insert(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        ctes = self._with(node.withClause, parent, ctes)
        target = self.table(node.relation, {})
        given = [t.name for t in node.cols or () if not t.indirection]
        columns = target.columns
        for t in node.cols or ():
            if t.indirection and target.certain and t.name not in target.names():
                self.missing(t.name, target.source or target.name)
            elif t.indirection:
                refused_clauses.assigned_field(self, target, t)
        plain = len(given) == len(node.cols or ())
        into = given if node.cols else [n for n, _ in columns] if columns is not None else None
        source = node.selectStmt
        name = self.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        sure, nulls, defaults = source is None, set(), set()
        if source is None:
            into = []
        elif source.valuesLists and source.larg is None:
            inner = self._with(source.withClause, parent, ctes)
            sure = True
            for row in source.valuesLists:
                for i, value in enumerate(row):
                    column = into[i] if into is not None and plain and i < len(into) else None
                    found = self.expression(value, parent or _Level([]), inner)
                    if column is not None:
                        self.assign(found, target, column)
                        nulls |= {column} if found == Constant("null", None) else set()
                        defaults |= {column} if isinstance(value, ast.SetToDefault) else set()
            into = into[:min(len(r) for r in source.valuesLists)] if into is not None else None
        else:
            out = self._insert_select(source, parent, ctes, target, into if plain else None, bool(node.cols))
            sure = source.larg is None and not any((source.fromClause, source.whereClause, source.limitCount, source.limitOffset, source.havingClause)) \
                and not _has(source.targetList, ast.FuncCall)
            into = into[:len(out)] if into is not None and out is not None else None
            nulls |= {c for c, t in zip(into or (), source.targetList or ()) if isinstance(t.val, ast.A_Const) and t.val.isnull} \
                if source.larg is None and not _has([t.val for t in source.targetList or ()], ast.A_Star) else set()
        if into is not None and plain:
            self._required(name, set(into) - defaults, nulls, sure, "INSERT")
        clause = node.onConflictClause
        if clause is not None:
            excluded = _Item("excluded", target.columns)
            if clause.infer is not None:
                self.walk([clause.infer.indexElems, clause.infer.whereClause], _Level([target]), ctes)
            self._set(clause.targetList, target, _Level([target, excluded]), ctes)
            self.condition(clause.whereClause, _Level([target, excluded]), ctes, "WHERE")
        return self._returning(node, [target], target, ctes)

    def _insert_select(self, source: Any, parent: _Level | None, ctes: dict, target: _Item, into: list[str] | None, named: bool) -> Columns | None:
        out = self.query(source, parent, ctes)
        if out is None or into is None:
            return out
        first = source
        while first.larg is not None:
            first = first.larg
        if len(out) > len(into) and target.certain and _has([t.val for t in first.targetList or ()], ast.A_Star):      # the others: refused_content.py
            self.fails("COLUMN_COUNT", msg(f"INSERT {len(out)} kolon veriyor, hedefte {len(into)} kolon var; ifade hata verir.",
                                           f"The INSERT gives {len(out)} columns for {len(into)}; the statement fails."))
        elif named and len(out) < len(into) and _has([t.val for t in first.targetList or ()], ast.A_Star):
            self.fails("TOO_FEW_VALUES", msg(f"INSERT {len(into)} kolon sayıyor ama sorgu {len(out)} kolon döndürüyor; ifade hata verir.",
                                             f"The INSERT names {len(into)} columns and its query returns {len(out)}; the statement fails."))
        simple = source.larg is None and not _has([t.val for t in source.targetList or ()], ast.A_Star)
        for i, (column, (_, type_name)) in enumerate(zip(into, out)):
            constant = _constant(source.targetList[i].val) if simple else None
            self.assign(constant if constant is not None else type_name, target, column)
        return out

    def _required(self, name: str, given: set[str], nulls: set[str], sure: bool, operation: str) -> None:
        """"If no default value is declared explicitly, the default value is the null value" (ddl-default.html). A BEFORE
        trigger or a rule can still give the column a value."""
        table = self.r.table(name)
        old = table if name not in self.o.created and name not in self.o.dropped else None
        if old is not None and (old.kind not in "rp" or any(r.event == "INSERT" for r in self.o.rules_of(old))):
            return
        from preflight.analyzers.dependents import family

        for n in family(self.r, name) if old is not None else [name]:
            t = self.r.table(n)
            triggers = self.o.triggers_of(t) if t is not None and n not in self.o.created else [g for (on, _), g in self.o.triggers.items() if on == n]
            if any(g.timing == "BEFORE" and "INSERT" in g.events and g.level == "ROW" for g in triggers):
                return
        columns = self.o.columns_of(table, name) or [c for t, c in self.o.empties if t == name]
        empty = []
        for column in columns if name not in self.o.not_null_unknown else ():
            not_null, default = self.o.emptiness_of(self.r, name, column) or (False, False)
            if not_null and (column in nulls or (column not in given and not default)):
                empty.append(column)
        if not empty:
            return
        listed = ", ".join(sorted(empty))
        if sure:
            self.fails("NOT_NULL_MISSING", msg(f"{name} tablosunun {listed} kolonu NOT NULL ve varsayılan değeri yok; {operation} ona değer vermiyor, ifade hata verir.",
                                               f"{name}: the column {listed} is NOT NULL without a default, and the {operation} gives it no value; the statement fails."))
        else:
            self.possible("NOT_NULL_MISSING", msg(f"{name} tablosunun {listed} kolonu NOT NULL ve varsayılan değeri yok; {operation} ona değer vermiyor. Eklenecek tek bir satır bile varsa ifade hata verir.",
                                                  f"{name}: the column {listed} is NOT NULL without a default, and the {operation} gives it no value. The statement fails if there is any row to insert."))

    def _set(self, targets: Any, target: _Item, level: _Level, ctes: dict) -> None:
        for t in targets or ():
            value = t.val
            if isinstance(value, ast.MultiAssignRef):
                if value.colno != 1:
                    continue
                source = value.source
                if isinstance(source, ast.SubLink):
                    out = self.query(source.subselect, level, ctes)
                    if out is not None and len(out) != value.ncolumns:
                        self.fails("COLUMN_COUNT", msg(f"SET {value.ncolumns} kolona {len(out)} değer veriyor; ifade hata verir.",
                                                       f"SET gives {len(out)} values to {value.ncolumns} columns; the statement fails."))
                else:
                    self.expression(source, level, ctes)
                continue
            found = self.expression(value, level, ctes)
            if not t.indirection:
                self.assign(found, target, t.name)
            elif target.certain and target.columns is not None and t.name not in target.names():
                self.missing(t.name, target.source or target.name)      # SET table.column: the table must not be named here
            else:
                refused_clauses.assigned_field(self, target, t, found)

    def _update(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        ctes = self._with(node.withClause, parent, ctes)
        target = self.table(node.relation, {})
        level = self._beside(target, node.fromClause, ctes)
        self._set(node.targetList, target, level, ctes)
        refused_shape.conditions(self, level, [t.val for t in node.targetList or ()], "UPDATE ... SET")
        self._which_rows(node.whereClause, level, ctes)
        return self._returning(node, level.items, target, ctes)

    def _beside(self, target: _Item, others: Any, ctes: dict) -> _Level:
        """UPDATE ... FROM and DELETE ... USING: the target is not visible inside the others."""
        level, _ = self.from_clause(others, _Level([replace(target, out_of_reach=True)]), ctes)
        self._twice([target], level.items)
        return _Level([target, *level.items])

    def _delete(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        ctes = self._with(node.withClause, parent, ctes)
        target = self.table(node.relation, {})
        level = self._beside(target, node.usingClause, ctes)
        self._which_rows(node.whereClause, level, ctes)
        return self._returning(node, level.items, target, ctes)

    def _which_rows(self, where: Any, level: _Level, ctes: dict) -> None:
        if not isinstance(where, ast.CurrentOfExpr):
            self.condition(where, level, ctes, "WHERE")
            refused_shape.conditions(self, level, where, "WHERE")

    def _merge(self, node: Any, parent: _Level | None, ctes: dict) -> Columns | None:
        ctes = self._with(node.withClause, parent, ctes)
        target = self.table(node.relation, {})
        source = self._beside(target, [node.sourceRelation], ctes).items[1:]
        both = _Level([target, *source])
        refused_clauses.merge_order(self, node)
        self.expression(node.joinCondition, both, ctes)        # PostgreSQL 18 does not insist on a boolean here
        for when in node.mergeWhenClauses or ():
            seen = when.matchKind.name
            level = both
            if seen.endswith("NOT_MATCHED_BY_TARGET"):
                level = _Level([replace(target, out_of_reach=True), *source])
            elif seen.endswith("NOT_MATCHED_BY_SOURCE"):
                level = _Level([target, *(replace(i, out_of_reach=True) for i in source)])
            self.condition(when.condition, level, ctes, "WHEN")
            if when.commandType != enums.CmdType.CMD_INSERT:
                self._set(when.targetList, target, level, ctes)
                continue
            if when.targetList and when.values and len(when.targetList) > len(when.values):
                self.fails("COLUMN_COUNT", msg(f"MERGE ... INSERT {len(when.targetList)} kolon sayıyor ama {len(when.values)} değer veriyor; ifade hata verir.",
                                               f"MERGE ... INSERT names {len(when.targetList)} columns and gives {len(when.values)} values; the statement fails."))
            into = [t.name for t in when.targetList or ()] or [n for n, _ in target.columns or ()]
            if (when.targetList or target.certain) and len(when.values or ()) > len(into):
                self.fails("COLUMN_COUNT", msg(f"MERGE ... INSERT {len(when.values)} değer veriyor ama {len(into)} kolon var; ifade hata verir.",
                                               f"MERGE ... INSERT gives {len(when.values)} values for {len(into)} columns; the statement fails."))
            nulls, defaults = set(), set()
            for column, value in zip(into, when.values or ()):
                found = self.expression(value, level, ctes)
                if column is not None:
                    self.assign(found, target, column)
                    nulls |= {column} if found == Constant("null", None) else set()
                    defaults |= {column} if isinstance(value, ast.SetToDefault) else set()
            if target.certain and not any(t.indirection for t in when.targetList or ()):
                name = self.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
                self._required(name, set(into[:len(when.values or ())]) - defaults, nulls, False, "MERGE")
        return self._returning(node, [*source, target], target, ctes)

    # ----------------------------------------------------------------- expressions and their types

    def walk(self, node: Any, level: _Level, ctes: dict) -> None:
        if isinstance(node, (list, tuple)):
            for n in node:
                self.walk(n, level, ctes)
        elif isinstance(node, ast.Node):
            self.expression(node, level, ctes)

    def expression(self, node: Any, level: _Level, ctes: dict | None = None) -> str | Constant | None:
        """Checks an expression; its type, or the constant that it is, when that is certain."""
        ctes = ctes or {}
        if node is None:
            return None
        if isinstance(node, ast.ColumnRef):
            return self.column(level, node)
        if isinstance(node, ast.A_Const):
            return _constant(node)
        if isinstance(node, ast.SelectStmt):
            self.query(node, level, ctes)
            return None
        if isinstance(node, ast.SubLink):
            return self._sublink(node, level, ctes, 1)
        if isinstance(node, ast.TypeCast):
            return self._cast(node, level, ctes)
        if isinstance(node, ast.A_Expr):
            return self._operator(node, level, ctes)
        if isinstance(node, ast.CollateClause):
            found = self.expression(node.arg, level, ctes)
            self.collate(found if isinstance(found, str) else None)
            return found if isinstance(found, str) else None
        if isinstance(node, ast.BoolExpr):
            for part in node.args:
                self.condition(part, level, ctes, node.boolop.name.removesuffix("_EXPR"))
            return "boolean"
        if isinstance(node, ast.CaseExpr):
            subject = self.expression(node.arg, level, ctes)
            results = []
            for when in node.args:
                if node.arg is not None:
                    self.compare("=", subject, self.expression(when.expr, level, ctes))
                else:
                    self.condition(when.expr, level, ctes, "CASE WHEN")
                results.append(self.expression(when.result, level, ctes))
            return self.common("CASE", [*results, self.expression(node.defresult, level, ctes)])
        if isinstance(node, (ast.CoalesceExpr, ast.MinMaxExpr)):
            what = "COALESCE" if isinstance(node, ast.CoalesceExpr) else node.op.name.removeprefix("IS_")
            return self.common(what, [self.expression(x, level, ctes) for x in node.args])
        if isinstance(node, ast.SQLValueFunction):
            return _SESSION_VALUES.get(node.op.name.removeprefix("SVFOP_").removesuffix("_N"))
        if isinstance(node, ast.FuncCall):
            return self._call(node, level, ctes)
        if isinstance(node, ast.A_Indirection):
            whole = isinstance(node.arg, ast.ColumnRef) and len(node.arg.fields) == 1 and any(
                i.name == getattr(node.arg.fields[0], "sval", None) for at in level.chain() for i in at.items)
            found = self.expression(node.arg, level, ctes)
            self.walk([x for x in node.indirection if not isinstance(x, ast.String)], level, ctes)
            return refused_clauses.indirection(self, node, level, None if whole and found is None else found)
        if isinstance(node, ast.MergeSupportFunc):
            if not self.merging:
                self.fails("NOT_ALLOWED_HERE", msg("merge_action() yalnızca bir MERGE'ün RETURNING'inde kullanılabilir; ifade hata verir.",
                                                   "merge_action() can only be used in the RETURNING of a MERGE; the statement fails."))
            return "text"
        if isinstance(node, ast.JsonIsPredicate):
            refused_clauses.json_input(self, self.expression(node.expr, level, ctes), "IS JSON")
            return "boolean"
        if isinstance(node, ast.JsonFuncExpr):
            refused_clauses.json_input(self, self.expression(getattr(node.context_item, "raw_expr", None), level, ctes), node.op.name.removesuffix("_OP"))
            self.walk([node.passing, node.on_empty, node.on_error], level, ctes)
            return None
        if isinstance(node, ast.A_ArrayExpr):
            return self._array([self.expression(x, level, ctes) for x in node.elements or ()])
        for attr in node:
            self.walk(getattr(node, attr), level, ctes)
        return "boolean" if isinstance(node, (ast.NullTest, ast.BooleanTest)) else None

    def _call(self, node: Any, level: _Level, ctes: dict) -> str | None:
        name = node.funcname[-1].sval
        values = [self.expression(x.arg if isinstance(x, ast.NamedArgExpr) else x, level, ctes) for x in node.args or ()]
        given = [None if isinstance(x, ast.NamedArgExpr) else v for x, v in zip(node.args or (), values)]      # by position
        self.walk([node.agg_order, node.over], level, ctes)
        self.condition(node.agg_filter, level, ctes, "FILTER")
        if node.agg_within_group:
            ordered = [self.expression(s.node, level, ctes) for s in node.agg_order or ()]
            given, values = given + ordered, values + ordered
        refused_clauses.call(self, node, given)
        if name in _NOW and not given and not self.own_function(name):
            return "timestamp with time zone"
        return refused_calls.check(self, node, values)

    def _array(self, elements: list[str | Constant | None]) -> str | None:
        """The type of ARRAY[...], when all elements have the same; quoted constants alone make a text[]."""
        names = {self.typed(e) for e in elements}
        if len(names) != 1 or (name := names.pop()) is None:
            return None
        if name == catalog.QUOTED:
            return "text[]" if any(e.kind == "string" for e in elements) else None
        return catalog.shown(name) if catalog.element_of(name) is not None else f"{catalog.shown(name)}[]"

    def typed(self, found: str | Constant | None) -> str | None:
        """The type of a value under PostgreSQL's own name for it (catalog.py)."""
        if isinstance(found, Constant):
            t = literals.of_constant(found)
            return catalog.QUOTED if t is None else catalog.type_of(t.name, self.r)
        return catalog.type_of(found, self.r)

    def condition(self, node: Any, level: _Level, ctes: dict | None, where: str) -> None:
        """An expression that has to be true or false."""
        found = self.expression(node, level, ctes)
        if found is None or (isinstance(found, Constant) and found.kind == "null"):
            return
        if isinstance(found, Constant) and found.kind == "string":
            self.readable(found.value, "boolean")
            return
        t = literals.of_constant(found) if isinstance(found, Constant) else literals.describe(found, self.r)
        if t is not None and t.group != "boolean":
            shown = found if isinstance(found, str) else t.name
            self.mismatch(msg(f"{where} için boolean bir değer gerekir, verilen {shown}", f"{where} needs a boolean value and is given {shown}"),
                          msg("ifade hata verir.", "the statement fails."))

    def common(self, what: str, found: list[str | Constant | None]) -> str | None:
        """The type that the values of CASE, COALESCE, GREATEST and LEAST have together
        (https://www.postgresql.org/docs/18/typeconv-union-case.html); None: not certain."""
        given = [f for f in found if not (isinstance(f, Constant) and f.kind == "null")]
        quoted = [f for f in given if isinstance(f, Constant) and f.kind == "string"]
        rest = [f for f in given if f not in quoted]
        types = [(f, literals.of_constant(f) if isinstance(f, Constant) else literals.describe(f, self.r)) for f in rest if f is not None]
        known = [(f if isinstance(f, str) else t.name, t) for f, t in types if t is not None]
        for name, t in known[1:]:
            if literals.category(t) != literals.category(known[0][1]):
                self.fails("TYPE_MISMATCH", msg(f"{what} değerlerinin tipleri bir araya gelmiyor ({known[0][0]} ve {name}); ifade hata verir. Birini açıkça dönüştürün (::tip).",
                                                f"The values of {what} have types that do not go together ({known[0][0]} and {name}); the statement fails. Convert one explicitly (::type)."))
                return None
        if not known or len(known) != len(rest):
            return None
        same = len({t.name for _, t in known}) == 1
        # of several number types the widest one reads the constants
        read_as = known[0][0] if same else "numeric" if known[0][1].group == "number" else None
        for constant in quoted if read_as else ():
            if not self.readable(constant.value, read_as):
                return None
        return re.sub(r"\s*\(.*?\)", "", known[0][0]) if same else None

    def collate(self, type_name: str | None) -> None:
        """https://www.postgresql.org/docs/18/collation.html: only text types have a collation."""
        t = literals.describe(type_name, self.r)
        if t is not None and t.group != "string" and t.group != "array":
            self.fails("TYPE_MISMATCH", msg(f"{type_name} tipi COLLATE almaz; ifade hata verir.", f"The type {type_name} does not take COLLATE; the statement fails."))

    def _sublink(self, node: Any, level: _Level, ctes: dict, wanted: int) -> str | None:
        """``wanted``: how many columns the subquery has to have when nothing in it says so (a row on the left of =)."""
        kinds = enums.SubLinkType
        out = self.query(node.subselect, level, ctes)
        test = self.expression(node.testexpr, level, ctes)
        if node.subLinkType == kinds.EXISTS_SUBLINK:
            return "boolean"
        wanted = len(node.testexpr.args) if isinstance(node.testexpr, ast.RowExpr) else wanted
        if out is not None and len(out) != wanted:
            self.fails("COLUMN_COUNT", msg(f"Alt sorgu {len(out)} kolon döndürüyor, {wanted} bekleniyor; ifade hata verir.",
                                           f"The subquery returns {len(out)} columns where {wanted} are expected; the statement fails."))
            return None
        if out is None or wanted != 1:
            return None
        if node.subLinkType == kinds.EXPR_SUBLINK:
            return out[0][1]
        if node.subLinkType in {kinds.ANY_SUBLINK, kinds.ALL_SUBLINK} and node.testexpr is not None:
            op = node.operName[-1].sval if node.operName else "="
            self.compare(op, test, out[0][1])
        return None

    def _cast(self, node: Any, level: _Level, ctes: dict) -> str | None:
        found = self.expression(node.arg, level, ctes)
        name = RawStream()(node.typeName)
        refused_clauses.row_cast(self, node, name)
        if isinstance(found, Constant) and found.kind == "string":
            self.readable(found.value, name)
        source, target = self.typed(found), catalog.type_of(name, self.r)
        if source is not None and target is not None and not catalog.castable(source, target):
            if "cast" not in self.o.operators_created:
                self.mismatch(msg(f"{catalog.shown(source)} tipinden {catalog.shown(target)} tipine dönüşüm yok", f"There is no cast from {catalog.shown(source)} to {catalog.shown(target)}"),
                              msg("ifade hata verir.", "the statement fails."))
        elif source is not None and target is not None and source != catalog.QUOTED and catalog.cast_volatility(source, target) != "i":
            self.not_immutable.append(f"{catalog.shown(source)}::{catalog.shown(target)}")
        return name

    def table_expression(self, name: str, columns: Columns | None, expression: Any) -> str | Constant | None:
        """The type of an expression over the columns of one table."""
        return self.expression(expression, _Level([_Item(cut(name)[2], columns, name, True)]))

    def readable(self, value: str, type_name: str | None, whole_range: bool = True) -> bool:
        t = literals.describe(type_name, self.r)
        if t is None or not literals.unreadable(value, t) or (not whole_range and literals.out_of_range(value, t)):
            if t is not None and (t.name, value) in self.o.new_labels:
                self._new_label(t.name, value)
            return True
        shown = value if len(value) <= 40 else value[:37] + "..."
        extra = msg(f" (olanlar: {', '.join(t.labels[:10])})", f" (there are: {', '.join(t.labels[:10])})") if t.labels else ""
        self.fails("INVALID_VALUE", msg(f"'{shown}', {type_name} tipinde bir değer değil{extra}; ifade hata verir.",
                                        f"'{shown}' is not a value of the type {type_name}{extra}; the statement fails."))
        return False

    def _new_label(self, enum: str, label: str) -> None:
        text = msg(f"'{label}' etiketi {enum} tipine bu betikte eklendi", f"The label '{label}' was added to {enum} in this script")
        if self.o.new_labels[enum, label]:
            self.fails("NEW_ENUM_VALUE", text + msg("; eklendiği transaction commit edilmeden kullanılamaz, ifade hata verir.",
                                                    "; it cannot be used before that transaction is committed, the statement fails."))
        else:
            self.possible("NEW_ENUM_VALUE", text + msg("; migration aracınız betiği tek transaction içinde çalıştırıyorsa ifade hata verir. ADD VALUE'yu ayrı bir migration'a alın.",
                                                       "; if your migration tool runs the script in one transaction, the statement fails. Put ADD VALUE into a migration of its own."))

    def _operator(self, node: Any, level: _Level, ctes: dict) -> str | Constant | None:
        op = node.name[-1].sval if node.name and len(node.name) == 1 else ""
        kind = node.kind
        left = self.expression(node.lexpr, level, ctes)
        if isinstance(node.rexpr, (list, tuple)):               # IN (...), BETWEEN
            right = [self.expression(x, level, ctes) for x in node.rexpr]
            for x in node.rexpr if isinstance(node.lexpr, ast.RowExpr) else ():
                self._rows("=", node.lexpr, x, level, ctes)
            between = kind not in {_KINDS.AEXPR_IN}
            strings = all(isinstance(x, Constant) and x.kind == "string" for x in right)
            for x in right:
                self.compare("=" if not between else ">=", left, x, whole_range=between or strings)
            return "boolean"
        if kind in {_KINDS.AEXPR_OP_ANY, _KINDS.AEXPR_OP_ALL}:
            if isinstance(node.rexpr, ast.A_ArrayExpr):
                elements = [self.expression(x, level, ctes) for x in node.rexpr.elements or ()]
                if elements and all(isinstance(x, Constant) and x.kind == "string" for x in elements):
                    self.compare(op, left, "text")
                elif all(isinstance(x, Constant) and x.kind in {"integer", "number", "null"} for x in elements):
                    self.compare(op, left, next((x for x in elements if x.kind != "null"), None))
            else:
                right = self.expression(node.rexpr, level, ctes)
                if isinstance(right, str) and right.endswith("[]"):
                    self.compare(op, left, right[:-2])
                elif isinstance(right, str) or (isinstance(right, Constant) and right.kind not in {"string", "null"}):
                    t = literals.of_constant(right) if isinstance(right, Constant) else literals.describe(right, self.r)
                    if t is not None and t.group != "array":
                        self.fails("TYPE_MISMATCH", msg(f"ANY / ALL'ın sağında bir dizi olmalı, verilen {t.name}; ifade hata verir.",
                                                        f"ANY / ALL needs an array on the right and is given {t.name}; the statement fails."))
            return "boolean"
        if isinstance(node.lexpr, ast.RowExpr) and isinstance(node.rexpr, ast.SubLink):
            self._sublink(node.rexpr, level, ctes, len(node.lexpr.args))
            return "boolean"
        right = self.expression(node.rexpr, level, ctes)
        if op in literals.COMPARISONS:
            self._rows(op, node.lexpr, node.rexpr, level, ctes)
        if kind == _KINDS.AEXPR_NULLIF:
            self.compare("=", left, right)
            return left if isinstance(left, str) else None
        if kind in {_KINDS.AEXPR_DISTINCT, _KINDS.AEXPR_NOT_DISTINCT}:
            self.compare("=", left, right)
            return "boolean"
        if kind == _KINDS.AEXPR_OP and op in literals.ARITHMETIC:
            return self._arithmetic(op, node.lexpr is None, left, right)
        if node.lexpr is None:
            return None
        if op in literals.COMPARISONS | literals.PATTERNS:
            if kind != _KINDS.AEXPR_SIMILAR:
                self.compare(op, left, right)
            return "boolean"
        if isinstance(left, str) and (t := literals.describe(left, self.r)) is not None and t.group in {"json", "jsonb"}:
            return {"->": left, "#>": left, "->>": "text", "#>>": "text"}.get(op)
        return None

    def _arithmetic(self, op: str, alone: bool, left: str | Constant | None, right: str | Constant | None) -> str | None:
        """+ - * / % and ||; ``alone``: a sign in front of a value."""
        sides = [right] if alone else [left, right]
        if any(s is None or (isinstance(s, Constant) and s.kind == "null") for s in sides):
            return None
        quoted = [isinstance(s, Constant) and s.kind == "string" for s in sides]
        types = [None if q else literals.of_constant(s) if isinstance(s, Constant) else literals.describe(s, self.r) for s, q in zip(sides, quoted)]
        if all(quoted):
            return None
        names = [self.typed(s) for s in sides]
        if any(t is None and not q for t, q in zip(types, quoted)):
            self._no_operator(op, sides, names, arithmetic=True)
            return refused_calls.operator_result(op, names)
        shown = [s if isinstance(s, str) else t.name if t is not None else "" for s, t in zip(sides, types)]
        if any(quoted):
            at = quoted.index(False)
            if literals.taken_as(op, types[at], first=at == 0) and not self.readable(sides[1 - at].value, shown[at], whole_range=False) \
                    and types[at].group == "date" and literals.like_interval(sides[1 - at].value):
                self.fails("INVALID_VALUE", msg(f"Tarihten çıkarılan tırnaklı sabit bir tarih sayılır; '{sides[1 - at].value}' için interval '{sides[1 - at].value}' yazın.",
                                                f"A quoted constant subtracted from a date is read as a date; write interval '{sides[1 - at].value}'."))
                return None
            self._no_operator(op, sides, names, arithmetic=True)
            return refused_calls.operator_result(op, names)
        if op not in self.o.operators_created and "cast" not in self.o.operators_created and not literals.computable(op, types):
            text = f"{op} {shown[0]}" if alone else f"{shown[0]} {op} {shown[1]}"
            self.mismatch(msg(f"{text} diye bir operatör yok", f"There is no operator {text}"),
                          msg("ifade hata verir. Taraflardan birini açıkça dönüştürün (::tip).", "the statement fails. Convert one side explicitly (::type)."), arithmetic=True)
            return None
        if any(t.group not in {"string", "number", "boolean", "date", "uuid"} for t in types):
            self._no_operator(op, sides, names, arithmetic=True)
        same = {t.name for t in types}
        return next(iter(same)) if len(same) == 1 and same <= set(literals.INTEGERS) else refused_calls.operator_result(op, names)

    def _no_operator(self, op: str, sides: list[Any], names: list[str | None], arithmetic: bool = False) -> None:
        """For types that literals.py does not judge."""
        if op in self.o.operators_created or "cast" in self.o.operators_created or refused_calls.operator_exists(op, names):
            return
        shown = [msg("tırnaklı bir sabit", "a quoted constant") if n == catalog.QUOTED else s if isinstance(s, str) else catalog.shown(n) for s, n in zip(sides, names)]
        text = f"{op} {shown[0]}" if len(shown) == 1 else f"{shown[0]} {op} {shown[1]}"
        self.mismatch(msg(f"{text} diye bir operatör yok", f"There is no operator {text}"),
                      msg("ifade hata verir. Taraflardan birini açıkça dönüştürün (::tip).", "the statement fails. Convert one side explicitly (::type)."), arithmetic)

    def _rows(self, op: str, left: Any, right: Any, level: _Level, ctes: dict) -> None:
        """(a, b) = (1, 2) compares the columns one by one."""
        if isinstance(left, ast.RowExpr) and isinstance(right, ast.RowExpr) and len(left.args or ()) != len(right.args or ()):
            if not any(isinstance(x, ast.ColumnRef) and isinstance(x.fields[-1], ast.A_Star) for x in (*(left.args or ()), *(right.args or ()))):
                self.fails("COLUMN_COUNT", msg(f"{len(left.args or ())} değerlik bir satır {len(right.args or ())} değerlik bir satırla karşılaştırılıyor; ifade hata verir.",
                                               f"A row of {len(left.args or ())} values is compared with a row of {len(right.args or ())}; the statement fails."))
        elif isinstance(left, ast.RowExpr) and isinstance(right, ast.RowExpr):
            quiet = Queries(self.r)         # what is wrong inside them has been reported
            for a, b in zip(left.args, right.args):
                self.compare(op, quiet.expression(a, level, ctes), quiet.expression(b, level, ctes))

    def compare(self, op: str, left: str | Constant | None, right: str | Constant | None, whole_range: bool = True) -> None:
        sides = []
        for side in (left, right):
            if side is None or (isinstance(side, Constant) and side.kind == "null"):
                return
            sides.append(side)
        quoted = [isinstance(s, Constant) and s.kind == "string" for s in sides]
        if all(quoted):
            return
        types = [None if q else literals.of_constant(s) if isinstance(s, Constant) else literals.describe(s, self.r) for s, q in zip(sides, quoted)]
        if any(t is None and not q for t, q in zip(types, quoted)):
            if op in literals.COMPARISONS | literals.PATTERNS:
                self._no_operator(op, sides, [self.typed(s) for s in sides])
            return
        shown = [msg("tırnaklı bir sabit", "a quoted constant") if q else s if isinstance(s, str) else t.name for s, t, q in zip(sides, types, quoted)]
        no_operator = msg(f"{shown[0]} {op} {shown[1]} diye bir operatör yok", f"There is no operator {shown[0]} {op} {shown[1]}")
        cast = msg("ifade hata verir. Taraflardan birini açıkça dönüştürün (::tip).", "the statement fails. Convert one side explicitly (::type).")
        if op in literals.PATTERNS:
            if any(t is not None and not literals.matches_patterns(t) for t in types):
                self.mismatch(no_operator, cast)
            else:
                self._no_operator(op, sides, [self.typed(s) for s in sides])
        elif op in literals.COMPARISONS:
            known = next((t for t in types if t is not None))
            if any(quoted):
                if known.group == "json":
                    self.mismatch(no_operator, cast)
                else:
                    constant = sides[quoted.index(True)]
                    other = sides[quoted.index(False)]
                    self.readable(constant.value, other if isinstance(other, str) else known.name, whole_range)
            elif not literals.comparable(*types):
                self.mismatch(no_operator, cast)
            else:
                self._no_operator(op, sides, [self.typed(s) for s in sides])

    def assign(self, found: str | Constant | None, target: _Item, column: str, stored_now: bool = True) -> None:
        self.assign_type(found, target.type_of(column), f"{target.relation or target.name}.{column}", stored_now)

    def assign_type(self, found: str | Constant | None, type_name: str | None, where: str, stored_now: bool = True) -> None:
        """A value for a column. ``stored_now`` False: a default, which is converted to the column's length and range only
        when a row uses it."""
        t = literals.describe(type_name, self.r)
        if found is None:
            return
        if isinstance(found, Constant):
            if found.kind == "null" or (t is None and found.kind == "string"):
                return
            if found.kind == "string":
                if self.readable(found.value, type_name) and stored_now and literals.too_long(found.value, t):
                    self.fails("INVALID_VALUE", msg(f"{where} kolonuna {len(found.value)} karakterlik bir sabit veriliyor, tipi {type_name}; ifade hata verir.",
                                                    f"{where} is given a constant of {len(found.value)} characters and has the type {type_name}; the statement fails."))
                return
            if t is not None and found.kind == "integer" and stored_now and literals.out_of_range(str(found.value), t):
                self.fails("INVALID_VALUE", msg(f"{found.value}, {where} kolonunun {type_name} tipine sığmıyor; ifade hata verir.",
                                                f"{found.value} does not fit into the type {type_name} of {where}; the statement fails."))
                return
        source = literals.of_constant(found) if isinstance(found, Constant) else literals.describe(found, self.r)
        one, other = self.typed(found), catalog.type_of(type_name, self.r)
        judged = source is not None and t is not None and not literals.assignable(source, t)
        if judged or (one is not None and other is not None and "cast" not in self.o.operators_created and not catalog.assignable(one, other)):
            shown = found if isinstance(found, str) else source.name
            self.mismatch(msg(f"{where} kolonunun tipi {type_name}, verilen değerinki {shown}; kendiliğinden dönüşmez",
                              f"{where} has the type {type_name} and is given a value of the type {shown}, which is not converted automatically"),
                          msg("ifade hata verir.", "the statement fails."))


# --------------------------------------------------------------------------- the statements


def _query_of(node: Any) -> Any:
    if isinstance(node, (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)):
        return node
    if isinstance(node, (ast.ViewStmt, ast.CreateTableAsStmt, ast.PrepareStmt, ast.DeclareCursorStmt, ast.ExplainStmt, ast.CopyStmt)):
        return _query_of(node.query)
    return None


def output(node: Any, resolver: "Resolver") -> Columns | None:
    """The columns of a new view, CREATE TABLE AS or SELECT INTO."""
    queries = Queries(resolver)
    found = queries.query(_query_of(node), None, {})
    names = node.aliases if isinstance(node, ast.ViewStmt) else node.into.colNames if isinstance(node, ast.CreateTableAsStmt) else ()
    given = [n.sval for n in names or ()]
    return None if found is None or len(given) > len(found) else [(n, t) for n, (_, t) in zip(given, found)] + found[len(given):]


def check(c: "_Check", node: Any) -> None:
    queries = Queries(c.r, c.fails, c.report.warn)
    query = _query_of(node)
    if query is not None:
        stored = isinstance(node, (ast.ViewStmt, ast.DeclareCursorStmt)) or getattr(node, "objtype", None) == enums.ObjectType.OBJECT_MATVIEW
        queries.top = query.withClause if not stored else None
        found = queries.query(query, None, {})
        if node is query and isinstance(node, ast.SelectStmt):
            refused_clauses.run(queries, node)
        queries.finish()
        if isinstance(node, (ast.ViewStmt, ast.CreateTableAsStmt)) or getattr(query, "intoClause", None) is not None:
            _names_of_new_relation(c, node, found)
    elif isinstance(node, ast.CallStmt):
        given = [queries.expression(x.arg if isinstance(x, ast.NamedArgExpr) else x, _Level([])) for x in node.funccall.args or ()]
        refused_calls.check(queries, node.funccall, given, procedure=True)
        if any(isinstance(n, ast.SubLink) for n in refused_shape.nodes(node.funccall.args)):
            c.fails("NOT_ALLOWED_HERE", msg("CALL'ın argümanında alt sorgu olamaz; ifade hata verir. Değeri önce bir değişkene alın.",
                                            "An argument of CALL cannot have a subquery; the statement fails. Put the value into a variable first."))
        queries.finish()
    elif isinstance(node, (ast.CreatePolicyStmt, ast.AlterPolicyStmt)):
        level = _Level([queries.table(node.table, {})])
        for expression, what in ((node.qual, "USING"), (node.with_check, "WITH CHECK")):
            queries.condition(expression, level, {}, what)
            refused_shape.conditions(queries, level, expression, what)
        queries.finish()


def _names_of_new_relation(c: "_Check", node: Any, found: Columns | None) -> None:
    names = node.aliases if isinstance(node, ast.ViewStmt) else node.into.colNames if isinstance(node, ast.CreateTableAsStmt) else ()
    given = [n.sval for n in names or ()]
    if found is None:
        return
    if len(given) > len(found):
        c.fails("TOO_FEW_VALUES", msg(f"{len(given)} kolon adı verildi ama sorgu {len(found)} kolon döndürüyor; ifade hata verir.",
                                      f"{len(given)} column names are given and the query returns {len(found)} columns; the statement fails."))
        return
    twice = [n for n, k in Counter([*given, *(n for n, _ in found[len(given):])]).items() if n is not None and k > 1]
    if twice:
        where = c.stmt.ddl.object_name if c.stmt.ddl is not None else msg("Yeni tablo", "The new table")
        c.fails("NAMED_TWICE", msg(f"{where}: {', '.join(twice)} kolonu birden fazla kez yazılmış; ifade hata verir.",
                                   f"{where}: the column {', '.join(twice)} is named more than once; the statement fails."))


def collate(c: "_Check", type_name: str) -> None:
    Queries(c.r, c.fails, c.report.warn).collate(type_name)


def calls(expression: Any) -> list[Any]:
    return [n for n in refused_shape.nodes(expression) if isinstance(n, ast.FuncCall)]


def generated(c: "_Check", where: str, table: str, type_name: str | None, expression: Any, columns: Columns | None) -> list[str]:
    """GENERATED ALWAYS AS (...). What in it is not IMMUTABLE."""
    queries = Queries(c.r, c.fails, c.report.warn, names=False)
    found = queries.table_expression(table, columns, expression)
    refused_shape.simple(queries, expression, msg("Üretilen bir kolon", "A generated column"))
    queries.assign_type(found, type_name, where, False)
    return queries.not_immutable


def table_expressions(c: "_Check", name: str, columns: Columns | None, expressions: Iterable[Any], what: str, condition: bool = False) -> list[str]:
    """The types in a CHECK constraint (``condition``), an index expression or predicate. Missing columns are found elsewhere.
    What in them is not IMMUTABLE."""
    queries = Queries(c.r, c.fails, c.report.warn, names=False)
    level = _Level([_Item(cut(name)[2], columns, name, True)])
    for expression in expressions:
        if condition:
            queries.condition(expression, level, {}, what)
        else:
            queries.expression(expression, level)
        refused_shape.simple(queries, expression, what[:1].upper() + what[1:])
    return queries.not_immutable


def trigger_condition(c: "_Check", name: str, expression: Any) -> None:
    """The WHEN of a trigger. Missing columns are found elsewhere."""
    queries = Queries(c.r, c.fails, c.report.warn, names=False)
    columns = queries.describe(TableRef.parse(name))[0]
    queries.condition(expression, _Level([_Item(row, columns, system=True) for row in ("old", "new")]), {}, "WHEN")
    refused_shape.simple(queries, expression, "WHEN")


def default(c: "_Check", where: str, type_name: str | None, expression: Any, stored_now: bool) -> None:
    """The DEFAULT of a column."""
    queries = Queries(c.r, c.fails, c.report.warn, names=False)
    refused_shape.simple(queries, expression, "DEFAULT")
    used = next((n for n in refused_shape.nodes(expression) if isinstance(n, ast.ColumnRef)), None)
    if used is not None:
        queries.fails("NOT_ALLOWED_HERE", msg(f"DEFAULT bir kolon ({RawStream()(used)}) kullanamaz; ifade hata verir.",
                                              f"DEFAULT cannot use a column ({RawStream()(used)}); the statement fails."))
        return
    queries.assign_type(queries.expression(expression, _Level([])), type_name, where, stored_now)


# --------------------------------------------------------------------------- helpers


def _constant(node: Any) -> Constant | None:
    if not isinstance(node, ast.A_Const):
        return None
    if node.isnull:
        return Constant("null", None)
    value = node.val
    if isinstance(value, ast.Integer):
        return Constant("integer", value.ival)
    if isinstance(value, ast.Float):
        text = value.fval
        return Constant("integer", int(text)) if text.lstrip("-").isdigit() else Constant("number", text)
    if isinstance(value, ast.Boolean):
        return Constant("boolean", value.boolval)
    return Constant("string", value.sval) if isinstance(value, ast.String) else None


def _json_columns(columns: Any) -> Columns:
    out: Columns = []
    for c in columns or ():
        if c.coltype.name == "JTC_NESTED":
            out += _json_columns(c.columns)
        else:
            out.append((c.name, "integer" if c.typeName is None else RawStream()(c.typeName)))
    return out


def _bare_name(node: Any) -> str | None:
    if isinstance(node, ast.ColumnRef) and len(node.fields) == 1 and isinstance(node.fields[0], ast.String):
        return node.fields[0].sval
    return None


def _name_of(node: Any) -> tuple[str | None, int]:
    """The name PostgreSQL gives an output column, and how good it is (FigureColnameInternal, src/backend/parser/parse_target.c).
    None: not worked out here."""
    if isinstance(node, ast.ColumnRef):
        return (node.fields[-1].sval, 2) if isinstance(node.fields[-1], ast.String) else (None, 0)
    if isinstance(node, ast.A_Indirection):
        last = next((i.sval for i in reversed(node.indirection) if isinstance(i, ast.String)), None)
        return (last, 2) if last is not None else _name_of(node.arg)
    if isinstance(node, ast.FuncCall):
        return node.funcname[-1].sval, 2
    if isinstance(node, ast.CollateClause):
        return _name_of(node.arg)
    if isinstance(node, ast.CoalesceExpr):
        return "coalesce", 2
    if isinstance(node, ast.MinMaxExpr):
        return ("greatest" if node.op == enums.MinMaxOp.IS_GREATEST else "least"), 2
    if isinstance(node, (ast.A_ArrayExpr, ast.RowExpr)):
        return ("array" if isinstance(node, ast.A_ArrayExpr) else "row"), 2
    if isinstance(node, ast.TypeCast):
        name, good = _name_of(node.arg)
        return (name, good) if good > 1 or name is None else (node.typeName.names[-1].sval, 1)
    if isinstance(node, ast.CaseExpr):
        name, good = _name_of(node.defresult) if node.defresult is not None else ("?column?", 0)
        return (name, good) if good > 1 or name is None else ("case", 1)
    if isinstance(node, ast.A_Expr) and node.kind == _KINDS.AEXPR_NULLIF:
        return "nullif", 2
    if isinstance(node, (ast.A_Const, ast.A_Expr, ast.BoolExpr, ast.NullTest)):
        return "?column?", 0
    return None, 0


def _has(node: Any, kind: type) -> bool:
    if isinstance(node, (list, tuple)):
        return any(_has(n, kind) for n in node)
    return isinstance(node, ast.Node) and (isinstance(node, kind) or any(_has(getattr(node, attr), kind) for attr in node))


__all__ = ["check", "default", "output", "table_expressions"]
