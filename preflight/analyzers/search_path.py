"""Follow the search_path that a script itself sets, statement by statement.

An unqualified name means the first table of that name along search_path, so after
``SET search_path = other`` the script works on other tables than it does before. ScriptSearchPath
keeps ``Resolver.search_path`` at what PostgreSQL 18 would use for the next statement
(https://www.postgresql.org/docs/18/sql-set.html, sql-reset.html, sql-discard.html,
https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADMIN-SET). All of this was measured on
PostgreSQL 18 (tests/test_script_search_path.py):

- SET, SET SCHEMA and set_config(..., false) last for the session, SET LOCAL and set_config(..., true) until the
  end of the transaction. A SET after a SET LOCAL ends the latter.
- ROLLBACK and ROLLBACK TO SAVEPOINT bring back the value of before.
- RESET, RESET ALL, SET ... TO DEFAULT and DISCARD ALL go back to the value the session started with.
- "$user" is the role of SET ROLE / SET SESSION AUTHORIZATION.

What cannot be known is not guessed; a name it matters for is then not resolved (Resolver.why_unsure):

- a value that is not a constant, or that a DO block sets
- a schema that the snapshot does not describe, when the name is not found in a schema before it
- SET LOCAL outside a transaction block. It does nothing in psql, but many migration tools run the whole file in
  a transaction of their own, and there it works. A name that means the same table either way is resolved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

from pglast import ast, parse_sql

from preflight.i18n import msg
from preflight.parser.models import StatementCategory, TableRef

_SETTINGS = ("search_path", "role", "session_authorization")
_SYSTEM_SCHEMAS = {"pg_catalog", "information_schema", "pg_temp"}
_BOOLEANS = {"t": True, "true": True, "f": False, "false": False}
_IN_DO_BLOCK = re.compile(r"search_path|set_config|\bset\s+(?:local\s+|session\s+)?(?:schema|role)\b", re.I)


class _Unknown(NamedTuple):
    """A value that cannot be read from the script."""

    index: int               # the statement that set it


@dataclass(frozen=True)
class _Setting:
    """The value of a setting; None: the one the session started with, () inside ``local``: not set."""

    session: Any = None
    local: tuple[Any, ...] = ()
    # SET LOCAL outside a transaction block: it counts only if whoever runs the file wraps it in a transaction
    maybe: tuple[Any, ...] = ()

    def values(self) -> list[Any]:
        current = self.local[0] if self.local else self.session
        return [self.maybe[0], current] if self.maybe else [current]


def split_names(text: str) -> tuple[str, ...]:
    """The schemas of a search_path given as one string, as set_config takes it: separated by commas, folded to
    lower case unless quoted (SplitIdentifierString, src/backend/utils/adt/varlena.c)."""
    found = re.findall(r'\s*(?:"((?:[^"]|"")*)"|([^",\s][^",]*))\s*(?:,|$)', text)
    return tuple(quoted.replace('""', '"') if not bare else bare.strip().lower() for quoted, bare in found)


def quoted(path: list[str]) -> str:
    """The path as SQL text for SET search_path; an empty one finds nothing but pg_catalog."""
    return ", ".join('"' + name.replace('"', '""') + '"' for name in path) or "''"


class ScriptSearchPath:
    """``follow`` every statement of one session, in order and after it was analyzed."""

    def __init__(self, resolver: Any) -> None:
        self.resolver = resolver
        self._start = (list(resolver.search_path), resolver.path_names, resolver.start_user)
        self._state: dict[str, _Setting] = {name: _Setting() for name in _SETTINGS}
        self._begin: dict[str, _Setting] | None = None       # the state at BEGIN; None outside a transaction block
        self._savepoints: list[tuple[str, dict[str, _Setting]]] = []

    def follow(self, stmt: Any) -> None:
        kind = stmt.statement_type
        if stmt.category is StatementCategory.TRANSACTION:
            self._transaction(parse_sql(stmt.sql)[0].stmt)
        elif kind in {"SET", "RESET"}:
            self._set(parse_sql(stmt.sql)[0].stmt)
        elif kind == "DISCARD":
            if parse_sql(stmt.sql)[0].stmt.target.name != "DISCARD_ALL":
                return
            self._state = {name: _Setting() for name in _SETTINGS}
        elif kind == "CREATE SCHEMA":
            node = parse_sql(stmt.sql)[0].stmt
            # with IF NOT EXISTS it may be there already, with tables the snapshot was not told to describe
            if node.schemaname and not node.if_not_exists:
                self.resolver.schemas_in_script.add(node.schemaname)
        elif kind == "DO":
            if not _IN_DO_BLOCK.search(stmt.sql):
                return
            self._change("search_path", _Unknown(stmt.index), local=False)
        elif any(f.lower().rpartition(".")[2] == "set_config" for f in stmt.functions_called):
            self._set_config(stmt)
        else:
            return
        self._apply()

    def reset(self) -> None:
        """Back to the path the session starts with."""
        self.__init__(self._restored())

    def _restored(self) -> Any:
        r = self.resolver
        r.search_path, r.other_paths, r.unknown_path, r.uncovered = list(self._start[0]), [], None, frozenset()
        return r

    # ----------------------------------------------------------------- statements

    def _transaction(self, node: ast.TransactionStmt) -> None:
        kind = node.kind.name.removeprefix("TRANS_STMT_")
        if kind in {"BEGIN", "START"}:
            if self._begin is None:
                self._begin = dict(self._state)
        elif kind in {"COMMIT", "PREPARE", "ROLLBACK"}:
            if kind == "ROLLBACK" and self._begin is not None:
                self._state = self._begin
            self._state = {name: replace(s, local=(), maybe=()) for name, s in self._state.items()}
            self._savepoints = []
            self._begin = dict(self._state) if node.chain and self._begin is not None else None
        elif kind == "SAVEPOINT":
            self._savepoints.append((node.savepoint_name, dict(self._state)))
        elif kind in {"RELEASE", "ROLLBACK_TO"}:
            at = next((i for i in range(len(self._savepoints) - 1, -1, -1)
                       if self._savepoints[i][0] == node.savepoint_name), None)
            if at is None:
                return
            if kind == "ROLLBACK_TO":
                self._state = dict(self._savepoints[at][1])
                at += 1
            del self._savepoints[at:]

    def _set(self, node: ast.VariableSetStmt) -> None:
        kind = node.kind.name.removeprefix("VAR_")
        if kind == "RESET_ALL":             # role and session_authorization are left as they are
            self._change("search_path", None, local=False)
            return
        if (node.name or "").lower() not in _SETTINGS:
            return
        value: Any = None
        if kind == "SET_VALUE":
            names = tuple(getattr(getattr(a, "val", None), "sval", None) for a in node.args or ())
            value = names if node.name.lower() == "search_path" else names[0] if names else None
            if value == "none" and node.name.lower() == "role":
                value = None
        self._change(node.name.lower(), value, local=bool(node.is_local))

    def _set_config(self, stmt: Any) -> None:
        calls: list[ast.FuncCall] = []

        def walk(node: Any) -> None:
            if isinstance(node, (list, tuple)):
                for n in node:
                    walk(n)
            elif isinstance(node, ast.Node):
                if isinstance(node, ast.FuncCall) and node.funcname[-1].sval.lower() == "set_config":
                    calls.append(node)
                for attr in node:
                    walk(getattr(node, attr))

        walk(parse_sql(stmt.sql)[0].stmt)
        for call in calls:
            name, value, local = ([_constant(a) for a in call.args or ()] + [None] * 3)[:3]
            if isinstance(name, str) and name.lower() not in _SETTINGS:
                continue
            if isinstance(local, str):          # 'f' without a cast is a boolean here
                local = _BOOLEANS.get(local.lower())
            setting = name.lower() if isinstance(name, str) else "search_path"
            known = isinstance(name, str) and isinstance(value, str) and isinstance(local, bool)
            if known and setting == "search_path":
                value = split_names(value)
            self._change(setting, value if known else _Unknown(stmt.index), local=known and local)

    # ----------------------------------------------------------------- state

    def _change(self, name: str, value: Any, *, local: bool) -> None:
        s = self._state[name]
        if not local:
            self._state[name] = _Setting(session=value)
        elif self._begin is not None:
            self._state[name] = replace(s, local=(value,), maybe=())
        else:
            self._state[name] = replace(s, maybe=(value,))
        if name == "session_authorization":
            self._change("role", None, local=local)

    def _apply(self) -> None:
        r = self.resolver
        _, start_names, start_user = self._start
        users = {role if role is not None else auth if auth is not None else start_user
                 for role in self._state["role"].values() for auth in self._state["session_authorization"].values()}
        paths: list[list[str]] = []
        uncovered: set[str] = set()
        r.unknown_path = None
        for value in self._state["search_path"].values():
            names = start_names if value is None else value
            if isinstance(names, _Unknown):
                r.unknown_path = names.index
                continue
            for user in users if "$user" in names else [None]:
                if isinstance(user, _Unknown):
                    r.unknown_path = user.index
                    continue
                path = [n for n in dict.fromkeys(user if n == "$user" else n for n in names) if n]
                if path not in paths:
                    paths.append(path)
            if value is not None:           # the start value is the user's own, given or taken from production
                uncovered |= {n for n in names if n and n != "$user" and n not in _SYSTEM_SCHEMAS and not r.covers(n)}
        if r.unknown_path is not None:
            paths = [[]]
        r.search_path, r.other_paths, r.uncovered = paths[0], paths[1:], frozenset(uncovered)


def unsure_names(stmt: Any, resolver: Any) -> str | None:
    """Why a table the statement names cannot be told; None when all of them can."""
    refs = [*stmt.tables_read, *stmt.tables_written]
    if stmt.ddl is not None:
        refs += [stmt.ddl.target_table] if stmt.ddl.target_table is not None else []
        if stmt.ddl.operation.startswith("DROP "):
            refs += [TableRef.parse(name) for name in (stmt.ddl.options.get("on_table") or stmt.ddl.options.get("objects") or [])]
    return next((why for why in map(resolver.why_unsure, refs) if why is not None), None)


def point_source(source: Any, resolver: Any, stmt: Any, given: bool = False) -> str | None:
    """Make the estimate source look names up as ``resolver`` does; its own connection does not run the script's SET.
    With names that cannot be told it gives no estimate: that would be one for another table. Returns why.
    ``given``: the starting path was given by the user, so the connection's may differ from it."""
    why = unsure_names(stmt, resolver) if stmt is not None else None
    if source is not None:
        moved = given or tuple(resolver.search_path) != resolver.start_path
        source.search_path = quoted(resolver.search_path) if moved else None
        source.names_unsure = why
        source.resolver = resolver
    return why


def _constant(node: Any) -> str | bool | None:
    if isinstance(node, ast.TypeCast):              # 'other'::text, 't'::bool, and true itself in older parsers
        value = _constant(node.arg)
        return _BOOLEANS.get(value.lower()) if isinstance(value, str) and node.typeName.names[-1].sval == "bool" else value
    if not isinstance(node, ast.A_Const) or node.val is None:
        return None
    return node.val.sval if isinstance(node.val, ast.String) else node.val.boolval if isinstance(node.val, ast.Boolean) else None


__all__ = ["ScriptSearchPath", "point_source", "quoted", "split_names", "unsure_names"]
