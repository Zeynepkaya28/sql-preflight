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
from dataclasses import dataclass, field
from typing import Any

from pglast import ast, parse_plpgsql, parse_sql
from pglast.parser import ParseError

from preflight.parser import parse as parse_sql_script
from preflight.parser.parse import PURE_BUILTINS

# elog.h: ERROR = 21; RAISE EXCEPTION uses ERROR
_ELOG_ERROR = 21
_DYNAMIC_NODES = {"PLpgSQL_stmt_dynexecute", "PLpgSQL_stmt_dynfors"}


@dataclass(frozen=True)
class TableWrite:
    table: str
    operation: str


@dataclass
class FunctionBodyAnalysis:
    language: str
    analyzable: bool
    reads: list[str] = field(default_factory=list)
    writes: list[TableWrite] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    dynamic_sql: bool = False
    may_raise: bool = False
    problems: list[str] = field(default_factory=list)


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
        if any(n.code == "DYNAMIC_CODE" for n in stmt.notes):
            result.dynamic_sql = True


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
            # parseMode 0 = complete SQL statement, otherwise an expression
            _absorb_sql(result, query if value.get("parseMode", 0) == 0 else f"SELECT {query}")
            continue
        _walk_plpgsql(value, result)


@functools.lru_cache(maxsize=512)
def analyze_function_body(language: str, source: str | None) -> FunctionBodyAnalysis:
    result = FunctionBodyAnalysis(language=language, analyzable=True)
    if source is None:
        result.analyzable = False
        result.problems.append(msg("Fonksiyon kaynağı yok.", "No function source."))
        return result
    if language == "plpgsql":
        wrapped = (
            "CREATE FUNCTION preflight_tmp() RETURNS trigger LANGUAGE plpgsql AS "
            f"$preflight_body${source}$preflight_body$"
        )
        try:
            tree = parse_plpgsql(wrapped)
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
    if result.dynamic_sql:
        result.analyzable = False
        result.problems.append(msg("Dinamik SQL (EXECUTE) içeriyor; çalıştırılacak sorgular bilinmiyor.", "Contains dynamic SQL (EXECUTE); the queries it runs are unknown."))
    opaque = [
        c for c in result.calls
        if not c.startswith("pg_catalog.") and c.lower() not in PURE_BUILTINS
    ]
    if opaque:
        result.problems.append(
            msg("Çağrılan fonksiyonların (", "The bodies of the called functions (") + ", ".join(opaque) + msg(") içeriği analiz edilmedi.", ") were not analyzed.")
        )
    return result
