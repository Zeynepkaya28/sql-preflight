"""What a script leaves in its session: cursors, prepared statements and the mode of the transaction.

PostgreSQL 18, measured (tests/test_against_postgres.py):

* a cursor ends with its transaction, or stays when it is WITH HOLD and the transaction is committed. ROLLBACK TO ends those
  declared since the savepoint and does not bring back one that was closed since.
* prepared statements do not take part in transactions: ROLLBACK leaves them, and DEALLOCATE is not undone.
https://www.postgresql.org/docs/18/sql-declare.html, sql-prepare.html, sql-rollback-to.html, sql-set-transaction.html
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from pglast import ast, enums
from pglast.stream import RawStream

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver

SCROLL, NO_SCROLL, INSENSITIVE, HOLD = 2, 4, 8, 32         # src/include/nodes/parsenodes.h, CURSOR_OPT_*
_ON = {"on", "true", "1", "yes"}
# they do not take the snapshot of the transaction (PlannedStmtRequiresSnapshot in src/backend/tcop/pquery.c)
_NO_SNAPSHOT = (ast.TransactionStmt, ast.LockStmt, ast.VariableSetStmt, ast.VariableShowStmt, ast.ConstraintsSetStmt, ast.FetchStmt,
                ast.ListenStmt, ast.NotifyStmt, ast.UnlistenStmt, ast.CheckPointStmt, ast.ClosePortalStmt, ast.DeallocateStmt, ast.DiscardStmt)


@dataclass(frozen=True)
class Cursor:
    number: int                             # of the statement that declares it
    options: int
    tables: frozenset[str] | None           # that it reads, also through views; None: not all known
    used: bool = False                      # by FETCH or MOVE
    reads: str | None = None                # the table that its plan certainly has: the only one, without a WHERE that could rule it out
    held: bool = False                      # its transaction has been committed: the rows are stored, the tables are free


@dataclass(frozen=True)
class Prepared:
    parameters: int
    types: tuple[str, ...]                  # that PREPARE lists: those of the first parameters
    tables: frozenset[str]


@dataclass(frozen=True)
class Session:
    cursors: Mapping[str, Cursor] = field(default_factory=dict)
    prepared: Mapping[str, Prepared] = field(default_factory=dict)
    ended: frozenset[tuple[str, str]] = frozenset()        # ("cursor" or "statement", name) that the script had and has no more
    savepoints: frozenset[str] = frozenset()                # every name the script used
    queried: bool = False                   # since BEGIN, something took the snapshot
    isolation: str | None = None            # that BEGIN or SET TRANSACTION gives
    read_only: str | None = None            # "sure"; "maybe": it depends on whether each statement is a transaction of its own
    next_read_only: bool = False            # default_transaction_read_only

    def after(self, node: Any, stmt: Any, resolver: "Resolver") -> "Session":
        """Called when a statement that is not BEGIN, COMMIT or the like has been analyzed."""
        from preflight.analyzers.refused_types import under_views

        out = self
        if isinstance(node, ast.DeclareCursorStmt):
            names = {resolver.relation(t)[0] for t in stmt.tables_read}
            direct = set(names)
            for n in direct:            # a view is replaced by what it reads
                if resolver.objects.kind_of(n, resolver) == "v" and (below := under_views(resolver.objects, n)):
                    names = names - {n} | {b for b in below if resolver.objects.kind_of(b, resolver) != "v"}
            plain = names and all(resolver.objects.kind_of(n, resolver) in {"r", "p", "m"} for n in names)
            query = node.query
            only = plain and len(names) == 1 and names == direct and isinstance(query, ast.SelectStmt) and len(query.fromClause or ()) == 1 \
                and isinstance(query.fromClause[0], ast.RangeVar) and not query.whereClause and not query.havingClause and not query.withClause
            out = replace(out, cursors={**out.cursors, node.portalname: Cursor(stmt.index, node.options, frozenset(names) if plain else None,
                                                                              reads=min(names) if only else None)})
        elif isinstance(node, ast.FetchStmt) and node.portalname in out.cursors:
            out = replace(out, cursors={**out.cursors, node.portalname: replace(out.cursors[node.portalname], used=True)})
        elif isinstance(node, ast.ClosePortalStmt):
            out = out._without_cursors([node.portalname] if node.portalname else out.cursors)
        elif isinstance(node, ast.PrepareStmt):
            numbers = parameters(node.query)
            types = tuple(RawStream()(t) for t in node.argtypes or ())
            tables = frozenset(resolver.relation(t)[0] for t in (*stmt.tables_read, *stmt.tables_written))
            out = replace(out, prepared={**out.prepared, node.name: Prepared(max([len(types), *numbers]), types, tables)})
        elif isinstance(node, ast.DeallocateStmt) or (isinstance(node, ast.DiscardStmt) and node.target == enums.DiscardMode.DISCARD_ALL):
            going = set(out.prepared) if getattr(node, "name", None) is None else {node.name} & set(out.prepared)
            out = replace(out, prepared={n: p for n, p in out.prepared.items() if n not in going}, ended=out.ended | {("statement", n) for n in going})
        elif isinstance(node, ast.VariableSetStmt):
            out = out._set(node, resolver.in_block)
        return out if isinstance(node, _NO_SNAPSHOT) else replace(out, queried=True)

    def renamed(self, old: str, new: str) -> "Session":
        """An open cursor goes on reading the table under its new name."""
        if not any(old in (c.tables or ()) for c in self.cursors.values()):
            return self
        return replace(self, cursors={n: replace(c, tables=frozenset(new if t == old else t for t in c.tables)) if c.tables else c for n, c in self.cursors.items()})

    def _without_cursors(self, names: Iterable[str]) -> "Session":
        going = set(names) & set(self.cursors)
        return replace(self, cursors={n: c for n, c in self.cursors.items() if n not in going}, ended=self.ended | {("cursor", n) for n in going})

    def _set(self, node: Any, in_block: bool) -> "Session":
        values = settings(node)
        if node.name in {"SESSION CHARACTERISTICS", "default_transaction_read_only"}:
            value = values.get("transaction_read_only", values.get("default_transaction_read_only"))
            if value is None:
                return replace(self, next_read_only=False) if node.kind != enums.VariableSetKind.VAR_SET_MULTI else self
            on = value in _ON
            return replace(self, next_read_only=on, read_only=self.read_only if in_block else "maybe" if on else None)
        if (value := values.get("transaction_read_only")) is not None:
            return replace(self, read_only=("sure" if in_block else "maybe") if value in _ON else None, **self._isolation(values))
        return replace(self, **self._isolation(values))

    @staticmethod
    def _isolation(values: dict[str, str]) -> dict[str, str]:
        return {"isolation": values["transaction_isolation"]} if "transaction_isolation" in values else {}

    def begun(self, node: Any) -> "Session":
        values = _values(node.options)
        value = values.get("transaction_read_only")
        read_only = self.next_read_only if value is None else value in _ON
        return replace(self, queried=False, isolation=values.get("transaction_isolation"), read_only="sure" if read_only else None)

    def committed(self) -> "Session":
        """Also called for BEGIN: what came before was not in a block."""
        out = self._without_cursors([n for n, c in self.cursors.items() if not c.options & HOLD])
        return replace(out, cursors={n: replace(c, held=True) for n, c in out.cursors.items()}, queried=False, isolation=None, read_only="maybe" if self.next_read_only else None)

    def rolled_back(self, now: "Session") -> "Session":
        """``self``: as it was at BEGIN or at the savepoint."""
        cursors = {n: now.cursors[n] for n, c in self.cursors.items() if n in now.cursors and now.cursors[n].number == c.number}
        gone = (set(now.cursors) | set(self.cursors)) - set(cursors)
        return replace(self, cursors=cursors, prepared=now.prepared, savepoints=now.savepoints, queried=now.queried,
                       ended=now.ended | {("cursor", n) for n in gone})


def settings(node: Any) -> dict[str, str]:
    """What SET gives to which setting; those of SET TRANSACTION have names of their own."""
    if node.kind == enums.VariableSetKind.VAR_SET_MULTI:
        return _values(node.args)
    if node.kind != enums.VariableSetKind.VAR_SET_VALUE or len(node.args or ()) != 1:
        return {}
    return _values([ast.DefElem(defname=node.name, arg=node.args[0])])


def _values(options: Any) -> dict[str, str]:
    out = {}
    for o in options or ():
        value = getattr(o.arg, "val", None)
        text = getattr(value, "sval", None) or getattr(value, "ival", None)
        out[o.defname] = str(text or 0).lower()
    return out


def parameters(node: Any) -> set[int]:
    """The numbers of $1, $2 ... in a query."""
    if isinstance(node, ast.ParamRef):
        return {node.number}
    if isinstance(node, (list, tuple)):
        return {n for x in node for n in parameters(x)}
    return {n for attribute in node for n in parameters(getattr(node, attribute, None))} if isinstance(node, ast.Node) else set()


__all__ = ["HOLD", "INSENSITIVE", "NO_SCROLL", "SCROLL", "Cursor", "Prepared", "Session", "parameters", "settings"]
