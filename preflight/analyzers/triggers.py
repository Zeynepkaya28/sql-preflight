"""Static analysis of trigger definitions and trigger function bodies.

* The trigger definition (``pg_get_triggerdef`` output) is parsed with the PostgreSQL
  parser to find ``UPDATE OF <columns>`` and ``WHEN (...)`` conditions.
* PL/pgSQL bodies are parsed with PostgreSQL's PL/pgSQL parser (pglast.parse_plpgsql);
  every embedded SQL statement is then analyzed with our own SQL parser, giving the
  tables a trigger reads and writes. ``LANGUAGE sql`` bodies are parsed directly.
* Dynamic SQL (EXECUTE), other languages (C, plpython, ...) and parse failures are
  reported as "not statically analyzable" - never as harmless.
"""

from __future__ import annotations

from preflight.i18n import msg

import functools
import re
from dataclasses import dataclass, field
from typing import Any

from pglast import ast, parse_plpgsql, parse_sql
from pglast.parser import ParseError, scan

from preflight.parser import parse as parse_sql_script
from preflight.parser.models import ParsedStatement, StatementCategory
from preflight.parser.parse import PURE_BUILTINS

# elog.h: ERROR = 21; RAISE EXCEPTION uses ERROR
_ELOG_ERROR = 21
_DYNAMIC_NODES = {"PLpgSQL_stmt_dynexecute", "PLpgSQL_stmt_dynfors"}


@dataclass(frozen=True)
class TableWrite:
    table: str
    operation: str


@dataclass(frozen=True)
class InnerStatement:
    """A statement of a function's body whose locks do not follow from the tables it reads and writes rows of: TRUNCATE,
    LOCK TABLE, REFRESH, ALTER TABLE, SELECT ... FOR UPDATE, nextval('s') and so on."""

    sql: str
    path: tuple[str, ...] | None = None     # the search_path it runs with; None: the session's
    function: str | None = None             # a function that the body calls


# what a write to the rows of a table is called; another operation in ``writes`` is that of an InnerStatement
ROW_OPERATIONS = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE"})
_SEQUENCE_CALLS = {"nextval", "setval"}
# settings that change what the names after them mean
_PATH_SETTINGS = {"search_path", "role", "session_authorization"}
_HEADER = re.compile(r"/\*preflight: (.*?)\*/\n", re.S)


@dataclass
class FunctionBodyAnalysis:
    language: str
    analyzable: bool
    reads: list[str] = field(default_factory=list)
    writes: list[TableWrite] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    statements: list[InnerStatement] = field(default_factory=list)
    changes: list[InnerStatement] = field(default_factory=list)     # INSERT, UPDATE, DELETE and MERGE, in full
    dynamic_sql: bool = False
    changes_path: bool = False
    may_raise: bool = False
    problems: list[str] = field(default_factory=list)

    def user_calls(self) -> list[str]:
        return [c for c in self.calls if not c.startswith("pg_catalog.") and c.lower() not in PURE_BUILTINS]


@dataclass(frozen=True)
class TriggerSpec:
    update_of: tuple[str, ...] | None   # UPDATE OF col, ... (None = any column)
    when: str | None                    # WHEN (...) condition


@functools.lru_cache(maxsize=1024)
def trigger_spec(definition: str) -> TriggerSpec:
    try:
        stmt = parse_sql(definition)[0].stmt
    except ParseError:
        return TriggerSpec(None, None)
    if not isinstance(stmt, ast.CreateTrigStmt):
        return TriggerSpec(None, None)
    columns = tuple(c.sval for c in stmt.columns or () if isinstance(c, ast.String)) or None
    when = None
    if stmt.whenClause is not None:
        from pglast.stream import RawStream

        when = RawStream()(stmt.whenClause)
    return TriggerSpec(columns, when)


def _absorb_sql(result: FunctionBodyAnalysis, sql: str) -> None:
    parsed = parse_sql_script(sql)
    if not parsed.ok:
        result.problems.append(msg(f"SQL ayrıştırılamadı: {sql[:80]}", f"Could not parse SQL: {sql[:80]}"))
        result.analyzable = False
        return
    for stmt in parsed.statements:
        for ref in stmt.tables_read:
            if ref.qualified not in result.reads:
                result.reads.append(ref.qualified)
        for mod in stmt.modifications:
            w = TableWrite(mod.table.qualified, mod.operation)
            if w not in result.writes:
                result.writes.append(w)
        for ref in stmt.tables_written:
            if not any(w.table == ref.qualified for w in result.writes):
                result.writes.append(TableWrite(ref.qualified, stmt.statement_type))
        for fn in stmt.functions_called:
            if fn not in result.calls:
                result.calls.append(fn)
        if _changes_path(stmt):
            result.changes_path = True
        if any(w.operation in ROW_OPERATIONS for w in stmt.modifications):
            result.changes.append(InnerStatement(stmt.sql))
        if any(n.code == "DYNAMIC_CODE" for n in stmt.notes):
            result.dynamic_sql = True
        elif stmt.row_locking or _SEQUENCE_CALLS & {f.rpartition(".")[2] for f in stmt.functions_called} or stmt.category not in {StatementCategory.QUERY, StatementCategory.DML, StatementCategory.TRANSACTION}:
            result.statements.append(InnerStatement(stmt.sql))


def _changes_path(stmt: ParsedStatement) -> bool:
    """SET search_path, SET ROLE or set_config() in a body: which table a later name means is not followed there."""
    if stmt.statement_type in {"SET", "RESET"}:
        return stmt.ddl is None or stmt.ddl.object_name in _PATH_SETTINGS | {None}
    return any(f.lower().rpartition(".")[2] == "set_config" for f in stmt.functions_called) and any(s in stmt.sql.lower() for s in _PATH_SETTINGS)


def _walk_plpgsql(node: Any, result: FunctionBodyAnalysis) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_plpgsql(item, result)
        return
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if key in _DYNAMIC_NODES:
            result.dynamic_sql = True
        elif key == "PLpgSQL_stmt_open" and isinstance(value, dict) and "dynquery" in value:
            result.dynamic_sql = True
        elif key == "PLpgSQL_stmt_raise" and isinstance(value, dict):
            if value.get("elog_level", _ELOG_ERROR) >= _ELOG_ERROR:
                result.may_raise = True
        elif key == "PLpgSQL_expr" and isinstance(value, dict):
            query = value.get("query", "")
            _absorb_sql(result, _as_statement(query, value.get("parseMode", 0)))
            continue
        _walk_plpgsql(value, result)


def _as_statement(query: str, mode: int) -> str:
    """An expression of PL/pgSQL as a SELECT. ``mode`` is RawParseMode (src/include/parser/parser.h): 0 a statement, 2 an
    expression, 3 to 5 an assignment, whose target may name a column (NEW.total) or have subscripts."""
    if mode == 0:
        return query
    return f"SELECT {query if mode < 3 else _assignment(query)[1]}"


def _assignment(query: str) -> tuple[str, str]:
    """(target, value)"""
    depth = 0
    for token in scan(query):
        depth += {"ASCII_91": 1, "ASCII_40": 1, "ASCII_93": -1, "ASCII_41": -1}.get(token.name, 0)
        if depth == 0 and token.name in {"COLON_EQUALS", "ASCII_61"}:
            return query[:token.start], query[token.end + 1:]
    return "NULL", query


def with_header(node: ast.CreateFunctionStmt, source: str) -> str:
    """The PL/pgSQL body with the parameters and the result of its function in a comment before it: without them the parser
    refuses an assignment to a parameter and RETURN QUERY."""
    parameters, returns = [], "trigger"
    for i, p in enumerate(node.parameters or ()):
        mode = {"FUNC_PARAM_OUT": "OUT ", "FUNC_PARAM_INOUT": "INOUT "}.get(p.mode.name, "")
        # the parser knows no other schema than public, and only the names matter here
        name = p.argType.names[-1].sval.lower()
        kind = name if name in _POLYMORPHIC or name in {"record", "refcursor"} else _quoted(p.argType.names[-1].sval)
        parameters.append(f"{mode}{_quoted(p.name) if p.name else ''} {kind if not p.argType.pct_type else 'text'}")
    if node.returnType is not None:
        returns = node.returnType.names[-1].sval if node.returnType.names[-1].sval in {"trigger", "event_trigger", "void"} else "record"
        returns = ("SETOF " if node.returnType.setof else "") + returns
    elif node.parameters:
        returns = "" if any(p.mode.name in {"FUNC_PARAM_OUT", "FUNC_PARAM_INOUT"} for p in node.parameters) else "void"
    else:
        returns = "void"
    text = f"({', '.join(parameters)}) {'RETURNS ' + returns if returns else ''}"
    if "*/" in text or text == "() RETURNS trigger":
        return source
    return f"/*preflight: {text}*/\n{source}"


_POLYMORPHIC = {"anyelement", "anyarray", "anycompatible", "anycompatiblearray", "anynonarray", "anyenum", "anyrange", "anymultirange"}


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _parse_plpgsql(source: str) -> Any:
    given = _HEADER.match(source)
    header = given.group(1) if given else "() RETURNS trigger"
    return parse_plpgsql(f"CREATE FUNCTION preflight_tmp{header} LANGUAGE plpgsql AS $preflight_body${source}$preflight_body$")


def embedded_sql(language: str, source: str | None) -> tuple[list[str], list[str], bool]:
    """(the SQL statements of a function's body, the %TYPE and %ROWTYPE it declares, whether that is all of it)."""
    if language == "sql" and source is not None:
        return [source], [], True
    if language != "plpgsql" or source is None:
        return [], [], False
    try:
        tree = _parse_plpgsql(source)
    except ParseError:
        return [], [], False
    queries: list[str] = []
    types: list[str] = []
    dynamic = False

    def walk(node: Any) -> None:
        nonlocal dynamic
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key in _DYNAMIC_NODES or (key == "PLpgSQL_stmt_open" and "dynquery" in value):
                    dynamic = True
                if key == "PLpgSQL_type" and "%" in value.get("typname", ""):
                    types.append(value["typname"])
                if key == "PLpgSQL_expr":
                    query, mode = value.get("query", ""), value.get("parseMode", 0)
                    queries.append(_as_statement(query, mode))
                    if mode >= 3:
                        queries.append(f"SELECT {_assignment(query)[0]}")
                    continue
                walk(value)

    walk(tree)
    return queries, types, not dynamic


@functools.lru_cache(maxsize=512)
def analyze_function_body(language: str, source: str | None) -> FunctionBodyAnalysis:
    result = FunctionBodyAnalysis(language=language, analyzable=True)
    if source is None:
        result.analyzable = False
        result.problems.append(msg("Fonksiyon kaynağı yok.", "No function source."))
        return result
    if language == "plpgsql":
        try:
            tree = _parse_plpgsql(source)
        except ParseError as exc:
            result.analyzable = False
            result.problems.append(msg(f"PL/pgSQL gövdesi ayrıştırılamadı: {exc.args[0] if exc.args else exc}", f"Could not parse the PL/pgSQL body: {exc.args[0] if exc.args else exc}"))
            return result
        _walk_plpgsql(tree, result)
    elif language == "sql":
        _absorb_sql(result, source)
    else:
        result.analyzable = False
        result.problems.append(msg(f"'{language}' dilindeki fonksiyonlar statik olarak analiz edilemez.", f"Functions in the '{language}' language cannot be analyzed statically."))
        return result
    if result.changes_path:
        result.analyzable = False
        result.problems.append(msg("search_path'i ya da rolü değiştiriyor; ondan sonraki adların hangi tabloyu gösterdiği izlenmedi.",
                                   "Changes the search_path or the role; which tables the names after that mean was not followed."))
    if result.dynamic_sql:
        result.analyzable = False
        result.problems.append(msg("Dinamik SQL (EXECUTE) içeriyor; çalıştırılacak sorgular bilinmiyor.", "Contains dynamic SQL (EXECUTE); the queries it runs are unknown."))
    return result
