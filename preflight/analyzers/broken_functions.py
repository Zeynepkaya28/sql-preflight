"""Functions that a script breaks without an error: their body, a string, names a table, column or function that is gone.

PostgreSQL does not track what a string body uses (https://www.postgresql.org/docs/18/ddl-depend.html, "Dependency
Tracking"): DROP and RENAME succeed, and the function fails the next time it is called. Bodies written as BEGIN ATOMIC are
tracked, so the DROP itself is refused (refused.py) and a rename is followed. Judged at the end of the script: a table that
is dropped and replaced by another one of the same name breaks nothing if the columns are still there.

Not seen: ``SELECT *`` into a variable whose fields no longer fit, and names built at run time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable

from pglast import ast, parse_sql
from pglast.parser import ParseError

from preflight.analyzers import functions
from preflight.analyzers.refused_content import _rows as values_of
from preflight.analyzers.triggers import embedded_sql
from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver

_SHOWN = 6


@dataclass
class Uses:
    relations: set[str] = field(default_factory=set)
    columns: set[tuple[str, str]] = field(default_factory=set)
    of_trigger: set[tuple[str, str]] = field(default_factory=set)       # NEW.column, OLD.column
    inserts: set[tuple[str, int]] = field(default_factory=set)          # INSERT without a column list: number of values
    calls: set[str] = field(default_factory=set)


class _Scope:
    def __init__(self) -> None:
        self.tables: dict[str, tuple[str, ...]] = {}
        self.opaque = False             # a subquery, CTE or function: its columns are not known here


class _Walk:
    """What one SQL statement uses. An unqualified column belongs to the innermost query with a table that has it."""

    def __init__(self, uses: Uses, name_of: Callable[[TableRef], str], columns: Callable[[str], list[str]], trigger_tables: Iterable[str]) -> None:
        self.uses, self.name_of, self.columns = uses, name_of, columns
        self.trigger_tables = tuple(trigger_tables)

    def walk(self, n: Any, scopes: tuple[_Scope, ...] = (), ctes: frozenset[str] = frozenset()) -> None:
        if isinstance(n, (list, tuple)):
            for x in n:
                self.walk(x, scopes, ctes)
        elif isinstance(n, ast.ColumnRef):
            self._column(n, scopes)
        elif isinstance(n, (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)):
            self._statement(n, scopes, ctes)
        elif isinstance(n, ast.RangeVar):
            if n.schemaname or n.relname not in ctes:
                self.uses.relations.add(self.name_of(TableRef(n.relname, n.schemaname)))
        elif isinstance(n, ast.Node):
            if isinstance(n, ast.FuncCall):
                self.uses.calls.add(".".join(p.sval for p in n.funcname))
            if isinstance(n, ast.JoinExpr):
                for column in n.usingClause or ():
                    self._use(scopes[0].tables.values() if scopes else (), column.sval)
            for attr in n:
                self.walk(getattr(n, attr), scopes, ctes)

    def _statement(self, n: Any, scopes: tuple[_Scope, ...], ctes: frozenset[str]) -> None:
        if n.withClause is not None:
            ctes = ctes | {c.ctename for c in n.withClause.ctes}
            self.walk(n.withClause, scopes, ctes)
        scope = _Scope()
        inside = (scope, *scopes)
        skip = {"withClause", "relation"}
        target = None
        if isinstance(n, ast.SelectStmt):
            self._from(n.fromClause, scope, ctes)
            named = {t.name for t in n.targetList or () if t.name}      # ORDER BY prefers the name of an output column
            skip.add("sortClause")
            for s in n.sortClause or ():
                if not (isinstance(s.node, ast.ColumnRef) and len(s.node.fields) == 1 and getattr(s.node.fields[0], "sval", None) in named):
                    self.walk(s, inside, ctes)
        else:
            self._from([n.relation], scope, ctes)
            target = self.name_of(TableRef(n.relation.relname, n.relation.schemaname))
            self._from(getattr(n, "fromClause", None) or getattr(n, "usingClause", None), scope, ctes)
        if isinstance(n, ast.InsertStmt):
            self._targets(target, n.cols)
            rows = values_of(n.selectStmt) if not n.cols else None
            if rows:
                self.uses.inserts.add((target, max(map(len, rows))))
            self.walk(n.selectStmt, scopes, ctes)
            skip |= {"cols", "selectStmt"}
            scope.tables["excluded"] = (target,)
            conflict = n.onConflictClause
            if conflict is not None:
                self._targets(target, conflict.targetList)
                self._targets(target, conflict.infer.indexElems if conflict.infer is not None else ())
        elif isinstance(n, ast.UpdateStmt):
            self._targets(target, n.targetList)
        elif isinstance(n, ast.MergeStmt):
            self._from([n.sourceRelation], scope, ctes)
            for when in n.mergeWhenClauses or ():
                self._targets(target, when.targetList)
        for attr in n:
            if attr not in skip:
                self.walk(getattr(n, attr), inside, ctes)

    def _from(self, items: Any, scope: _Scope, ctes: frozenset[str]) -> None:
        for item in items or ():
            if isinstance(item, ast.JoinExpr):
                self._from([item.larg, item.rarg], scope, ctes)
            elif isinstance(item, ast.RangeVar) and (item.schemaname or item.relname not in ctes):
                name = self.name_of(TableRef(item.relname, item.schemaname))
                self.uses.relations.add(name)
                scope.tables[item.alias.aliasname if item.alias is not None else item.relname] = (name,)
                scope.opaque = scope.opaque or not self.columns(name)
            else:
                scope.opaque = True

    def _targets(self, table: str, targets: Any) -> None:
        for t in targets or ():
            if getattr(t, "name", None):
                self._use([(table,)], t.name)

    def _use(self, tables: Iterable[tuple[str, ...]], column: str) -> bool:
        hit = [(t, column) for group in tables for t in group if column in self.columns(t)]
        self.uses.columns |= set(hit)
        return bool(hit)

    def _column(self, n: ast.ColumnRef, scopes: tuple[_Scope, ...]) -> None:
        parts = [f.sval for f in n.fields if isinstance(f, ast.String)]
        if len(parts) != len(n.fields):         # t.*
            return
        if len(parts) == 1:
            for scope in scopes:
                if self._use(scope.tables.values(), parts[0]) or scope.opaque:
                    return
            return
        if len(parts) >= 3:
            self._use([(self.name_of(TableRef(parts[-2], parts[-3])),)], parts[-1])
            return
        alias, column = parts
        for scope in scopes:
            if alias in scope.tables:
                self._use([scope.tables[alias]], column)
                return
        if alias in {"new", "old"}:
            self.uses.of_trigger |= {(t, column) for t in self.trigger_tables if column in self.columns(t)}


@dataclass(frozen=True)
class _Function:
    name: str
    definition: str
    language: str
    source: str | None
    path: tuple[str, ...] | None        # its own SET search_path


class BrokenFunctions:
    """Follows a script and says at its end which functions no longer find what they use."""

    def __init__(self, resolver: "Resolver") -> None:
        self.r, self.o = resolver, resolver.objects
        self.start = list(resolver.search_path) if resolver.search_path is not None else None
        self.relations: dict[str, Any] = {}             # gone -> the statement after which it was
        self.columns: dict[tuple[str, str], Any] = {}
        self.functions: dict[str, Any] = {}
        self._had: dict[str, list[str] | None] = {}

    def follow(self, sa: Any) -> None:
        for name in self.o.dropped - self.relations.keys():
            self.relations[name] = sa
        for name in [n for n in self.relations if n not in self.o.dropped]:
            del self.relations[name]
        for name, now in self.o.columns.items():
            table = self.r.table(name)
            before = self._had.get(name) or ([c.name for c in table.columns] if table is not None else [])
            for column in set(before) - set(now if now is not None else before):
                self.columns[name, column] = sa
            self._had[name] = list(now) if now is not None else None
        for name in (self.o.functions_gone | self.o.functions_moved) - self.functions.keys():
            self.functions[name] = sa

    def report(self) -> list[Any]:
        """Adds the notes; the statements that got one."""
        gone = {n: sa for n, sa in self.relations.items() if n in self.r.relation_kinds and not self.o.exists(n, self.r)}
        lost_columns = {(t, c): sa for (t, c), sa in self.columns.items() if self._has_lost(t, c)}
        replaced = {n for n in self.o.created if n in self.r.relation_kinds and self.r.relation_kinds[n] in {"r", "p"}}
        there = {f"{f.schema}.{f.name}" for f in self.r.snapshot.functions or ()}
        lost_functions = {n: sa for n, sa in self.functions.items() if n in there and n in self.o.functions_gone | self.o.functions_moved and n not in self.o.bodies}
        words = {n.rpartition(".")[2] for n in (*gone, *lost_functions, *replaced)} | {t.rpartition(".")[2] for t, _ in lost_columns}
        if not words and not lost_columns:
            return []
        triggers: dict[str, set[str]] = {}
        for t in self.r.snapshot.tables:
            for trigger in t.triggers:
                triggers.setdefault(trigger.function, set()).add(t.qualified)
        broken: dict[int, tuple[Any, dict[str, set[str]]]] = {}
        maybe: dict[int, tuple[Any, dict[str, set[str]]]] = {}

        def add(into: dict, sa: Any, function: str, what: str) -> None:
            into.setdefault(id(sa), (sa, {}))[1].setdefault(function, set()).add(what)

        mentioned = words | {c for _, c in lost_columns}
        for f in self._functions():
            text = (f.source or "").lower()
            if f.source is None or f.name in self.o.functions_gone or not any(w.lower() in text for w in mentioned):
                continue
            uses, readable = self._uses(f, triggers.get(f.name, ()))
            for name in uses.relations & gone.keys():
                add(broken, gone[name], f.name, name)
            for key in (uses.columns | uses.of_trigger) & lost_columns.keys():
                if key[0] not in gone:
                    add(broken, lost_columns[key], f.name, ".".join(key))
            for name, width in uses.inserts:
                have, was = self._now(name), self.r.table(name)
                at = next((sa for (t, _), sa in lost_columns.items() if t == name), None)
                if have is not None and was is not None and at is not None and len(have) < width <= len(was.columns):
                    add(broken, at, f.name, name)
            for name in {self._function_name(c, f) for c in uses.calls} & lost_functions.keys():
                add(broken, lost_functions[name], f.name, f"{name}()")
            if readable:
                continue
            for name, sa in (*gone.items(), *lost_functions.items()):
                if _mentions(text, name.rpartition(".")[2]):
                    add(maybe, sa, f.name, name)
            for (table, column), sa in lost_columns.items():
                if table not in gone and _mentions(text, column) and _mentions(text, table.rpartition(".")[2]):
                    add(maybe, sa, f.name, f"{table}.{column}")
        fires = {f: sorted(on) for f, on in triggers.items()}
        for sa, found in broken.values():
            what = ", ".join(sorted(set().union(*found.values())))
            sa.notes.append(Note("FUNCTION_BREAKS", msg(
                f"{_shown(found, fires)}: gövdesi betiğin kaldırdığı ya da adını değiştirdiği {what} nesnesini kullanıyor. Gövde bir metin olduğu için "
                "PostgreSQL bunu izlemez: bu ifade hata vermez, fonksiyon bir sonraki çağrısında hata verir. Fonksiyonu aynı betikte güncelleyin.",
                f"{_shown(found, fires)}: the body uses {what}, which the script removes or renames. PostgreSQL does not track what a body written as a "
                "string uses: this statement succeeds, and the function fails the next time it is called. Update the function in the same script."),
                Severity.WARNING))
        for key, (sa, found) in maybe.items():
            found = {f: what for f, what in found.items() if key not in broken or f not in broken[key][1]}
            if found:
                what = ", ".join(sorted(set().union(*found.values())))
                sa.notes.append(Note("FUNCTION_MAY_BREAK", msg(
                    f"{_shown(found, fires)}: gövdesi tam okunamadı (dinamik SQL ya da başka bir dil), ama {what} adını içeriyor. Bu ad artık yok; fonksiyon "
                    "onu kullanıyorsa bir sonraki çağrısında hata verir.",
                    f"{_shown(found, fires)}: the body could not be read in full (dynamic SQL or another language), but it contains the name {what}, which is "
                    "gone. If the function uses it, it fails the next time it is called."), Severity.WARNING))
        return [sa for sa, _ in {**broken, **maybe}.values()]

    # ----------------------------------------------------------------- the state at the end

    def _now(self, name: str) -> list[str] | None:
        return self.o.columns_of(self.r.table(name), name)

    def _has_lost(self, table: str, column: str) -> bool:
        now = self._now(table)
        was = self.r.table(table)
        return self.o.exists(table, self.r) and now is not None and column not in now and was is not None and any(c.name == column for c in was.columns)

    # ----------------------------------------------------------------- the functions

    def _functions(self) -> Iterable[_Function]:
        for f in self.r.snapshot.functions or ():
            name = f"{f.schema}.{f.name}"
            if name not in self.o.bodies:
                yield _Function(name, f.definition, *functions.body_of(f), functions.own_search_path(f.definition))
        for name, (language, source) in self.o.bodies.items():
            yield _Function(name, "", language, source, None)

    def _resolver(self, f: _Function) -> "Resolver":
        return type(self.r)(self.r.snapshot, list(f.path) if f.path is not None else self.start)

    def _function_name(self, called: str, f: _Function) -> str:
        if "." in called:
            return called
        known = {f"{x.schema}.{x.name}" for x in self.r.snapshot.functions or ()}
        schema = self._resolver(f).schema_of(called, known.__contains__)
        return f"{schema}.{called}" if schema else called

    def _uses(self, f: _Function, trigger_tables: Iterable[str]) -> tuple[Uses, bool]:
        uses, inner = Uses(), self._resolver(f)
        queries, types, readable = embedded_sql(f.language, f.source)

        def columns(name: str) -> list[str]:
            table = self.r.table(name)
            return [c.name for c in table.columns] if table is not None else []

        walk = _Walk(uses, lambda ref: inner.relation(ref)[0], columns, trigger_tables)
        for query in queries:
            try:
                parsed = parse_sql(query)
            except ParseError:
                readable = False
                continue
            for raw in parsed:
                walk.walk(raw.stmt)
            uses.relations |= {inner.relation(s)[0] for s in functions.named_sequences(query)} if len(parsed) == 1 else set()
        for written in types:               # orders%ROWTYPE, orders.total%TYPE
            parts, _, kind = written.partition("%")
            names = [p.strip('"') for p in parts.split(".")]
            if kind.lower() == "type":
                column = names.pop()
                if names:
                    walk._use([(inner.relation(TableRef.parse(".".join(names)))[0],)], column)
            if names:
                uses.relations.add(inner.relation(TableRef.parse(".".join(names)))[0])
        return uses, readable


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w$]){re.escape(name.lower())}(?![\w$])", text) is not None


def _shown(found: dict[str, set[str]], fires: dict[str, list[str]]) -> str:
    """A trigger function with its tables: writes to them are what fails."""
    names = [f"{f}()" + (f" (trigger: {', '.join(fires[f])})" if f in fires else "") for f in sorted(found)]
    more = len(names) - _SHOWN
    return ", ".join(names[:_SHOWN]) + (msg(f" ve {more} fonksiyon daha", f" and {more} more") if more > 0 else "")


__all__ = ["BrokenFunctions"]
