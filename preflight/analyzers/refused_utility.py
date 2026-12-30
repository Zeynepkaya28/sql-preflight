"""The options of COPY, EXPLAIN, VACUUM, ANALYZE, CLUSTER and REINDEX, and the columns COPY and ANALYZE name.

Part of refused.py, with the same limits. Measured on PostgreSQL 18 (tests/test_against_postgres.py); the options of COPY are
checked as ProcessCopyOptions in src/backend/commands/copy.c does.
https://www.postgresql.org/docs/18/sql-copy.html, sql-explain.html, sql-vacuum.html, sql-analyze.html, sql-cluster.html,
sql-reindex.html

Not checked: whether the server has the encoding that COPY names, and what is in the data.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Any

from pglast import ast, enums

from preflight.analyzers import functions, refused_queries
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_COPY = {"format", "freeze", "delimiter", "null", "default", "header", "quote", "escape", "force_quote", "force_not_null", "force_null",
         "convert_selectively", "encoding", "on_error", "reject_limit", "log_verbosity"}
_EXPLAIN = {"analyze", "verbose", "costs", "buffers", "wal", "settings", "generic_plan", "timing", "summary", "memory", "serialize", "format"}
_ANALYZE = {"verbose", "skip_locked", "buffer_usage_limit"}
_VACUUM = _ANALYZE | {"analyze", "freeze", "full", "disable_page_skipping", "index_cleanup", "process_main", "process_toast", "truncate", "parallel",
                      "skip_database_stats", "only_database_stats"}
_UNITS = {"B": 1 / 1024, "": 1, "kB": 1, "MB": 1024, "GB": 1024**2, "TB": 1024**3}


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.CopyStmt):
        _copy(c, node)
    elif isinstance(node, ast.ExplainStmt):
        _explain(c, node)
    elif isinstance(node, ast.VacuumStmt):
        _vacuum(c, node)
    elif isinstance(node, ast.ClusterStmt):
        _known(c, node.params, {"verbose"}, "CLUSTER")
    elif isinstance(node, ast.ReindexStmt):
        _reindex(c, node)
    elif isinstance(node, ast.DoStmt):
        language = next((o.arg.sval for o in node.args or () if o.defname == "language"), "plpgsql")
        if language in {"sql", "c", "internal"}:
            _fails(c, "NOT_ALLOWED_HERE", f"{language} dili DO ile kullanılamaz", f"DO cannot be used with the language {language}")


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _known(c: "_Check", options: Any, names: set[str], what: str) -> None:
    for o in options or ():
        if o.defname not in names:
            _fails(c, "INVALID_VALUE", f"{what} ifadesinin {o.defname} seçeneği yok", f"{what} has no option {o.defname}")


def _text(o: Any) -> str | None:
    """The value as PostgreSQL reads it; None: not a single value."""
    value = o.arg
    if isinstance(value, ast.Integer):
        return str(value.ival or 0)
    if isinstance(value, ast.Boolean):
        return "true" if value.boolval else "false"
    return value.fval if isinstance(value, ast.Float) else value.sval if isinstance(value, ast.String) else None


def on(o: Any) -> bool | None:
    """defGetBoolean: an option without a value is on; None: not a boolean."""
    if o.arg is None:
        return True
    text = (_text(o) or "").lower()
    return True if text in {"true", "on", "1"} else False if text in {"false", "off", "0"} else None


def _flags(c: "_Check", options: Any, names: set[str], what: str) -> dict[str, bool]:
    """The options that are on or off; of one given twice, the last counts."""
    found = {}
    for o in options or ():
        if o.defname in names:
            value = on(o)
            if value is None:
                _fails(c, "INVALID_VALUE", f"{what}: {o.defname} yalnızca açık ya da kapalı olabilir, '{_text(o)}' değil", f"{what}: {o.defname} is on or off, not '{_text(o)}'")
            found[o.defname] = bool(value)
    return found


# --------------------------------------------------------------------------- COPY


def _copy(c: "_Check", node: Any) -> None:
    _copy_options(c, node)
    if node.relation is None:
        query = node.query
        if isinstance(query, (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)) and not (
                getattr(query, "returningList", None) or getattr(query, "returningClause", None)):
            _fails(c, "NOT_ALLOWED_HERE", "COPY içindeki yazan bir ifadenin RETURNING'i olmalı", "A statement that writes needs RETURNING inside COPY")
        return
    name = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    if (kind := c.kind(name)) in {"S", "i"}:
        tr, en = ("bir sequence", "a sequence") if kind == "S" else ("bir indeks", "an index")
        _fails(c, "WRONG_OBJECT_KIND", f"{name} {tr}; COPY onunla çalışmaz", f"{name} is {en}; COPY does not work with it")
        return
    if kind == "p" and not node.is_from and name in c.o.created:       # one of the snapshot: locks.py
        _fails(c, "COPY_NOT_A_TABLE", f"{name} bölümlenmiş bir tablo; COPY ... TO onu okuyamaz, COPY (SELECT ...) TO yazın", f"{name} is a partitioned table; COPY ... TO cannot read it, write COPY (SELECT ...) TO")
    listed = [x.sval for x in node.attlist or ()]
    if c.columns(name) is None or not c._columns_exist(name, listed):
        return
    _twice(c, name, listed)
    for column in listed:
        if (c.o.state_of(c.r, name, column) or (None, None))[0]:
            _fails(c, "COLUMN_STATE", f"{name}.{column} üretilen (generated) bir kolon; COPY'nin kolon listesinde olamaz",
                   f"{name}.{column} is a generated column; it cannot be in the column list of COPY")
    for o in node.options or ():
        if o.defname in {"force_quote", "force_not_null", "force_null"} and isinstance(o.arg, (list, tuple)):
            forced = [x.sval for x in o.arg]
            if c._columns_exist(name, forced) and listed and (lost := [x for x in forced if x not in listed]):
                _fails(c, "DOES_NOT_EXIST", f"{o.defname.upper()} kolonu {lost[0]}, COPY'nin kolon listesinde yok", f"The {o.defname.upper()} column {lost[0]} is not in the column list of COPY")
    if node.is_from:
        frozen = next((on(o) for o in node.options or () if o.defname == "freeze"), False)
        if frozen and name not in c.o.created and name not in c.o.truncated and c.taken(name):
            _fails(c, "NOT_ALLOWED_HERE", f"COPY FREEZE yalnızca aynı transaction'da oluşturulan ya da boşaltılan (TRUNCATE) bir tabloda çalışır; {name} öyle değil",
                   f"COPY FREEZE only works on a table that the same transaction created or truncated; {name} is not one")
        if node.whereClause is not None:
            used = sorted(functions.column_refs(node.whereClause))
            c._columns_exist(name, used)
            if generated := [x for x in used if (c.o.state_of(c.r, name, x) or (None, None))[0]]:
                _fails(c, "COLUMN_STATE", f"{name}.{generated[0]} üretilen (generated) bir kolon; COPY FROM'un WHERE koşulunda kullanılamaz",
                       f"{name}.{generated[0]} is a generated column; the WHERE of COPY FROM cannot use it")
            types = c.o.types_of(c.table(name), name)
            refused_queries.table_expressions(c, name, [(x, types.get(x)) for x in c.columns(name) or ()], [node.whereClause], "COPY FROM WHERE", condition=True)


def _twice(c: "_Check", name: str, columns: list[str]) -> None:
    twice = [x for x, n in Counter(columns).items() if n > 1]
    if twice:
        _fails(c, "NAMED_TWICE", f"{name}: {', '.join(twice)} kolonu birden fazla kez yazılmış", f"{name}: the column {', '.join(twice)} is named more than once")


def _copy_options(c: "_Check", node: Any) -> None:
    options = node.options or ()
    _known(c, options, _COPY, "COPY")
    twice = [n for n, k in Counter(o.defname for o in options).items() if k > 1]
    if twice:
        _fails(c, "NAMED_TWICE", f"COPY'nin {twice[0]} seçeneği birden fazla kez verilmiş", f"The option {twice[0]} of COPY is given more than once")
        return
    given = {o.defname: o for o in options}
    text = {n: _text(o) for n, o in given.items()}

    def wrong(tr: str, en: str) -> None:
        _fails(c, "INVALID_VALUE", f"COPY: {tr}", f"COPY: {en}")

    how = (text.get("format") or "text") if "format" in given else "text"
    if how not in {"text", "csv", "binary"}:
        wrong(f"{how} diye bir FORMAT yok (text, csv, binary)", f"there is no FORMAT {how} (text, csv, binary)")
        return
    header = False
    if "header" in given:
        value = on(given["header"])
        header = value is not False
        if value is None and (text["header"] or "").lower() != "match":
            wrong(f"HEADER açık, kapalı ya da match olabilir, '{text['header']}' değil", f"HEADER is on, off or match, not '{text['header']}'")
        elif value is None and not node.is_from:
            wrong("HEADER match yalnızca COPY FROM ile kullanılır", "HEADER match is only for COPY FROM")
    if how == "binary":
        for n in ("delimiter", "null", "default", *(["header"] if header else [])):
            if n in given:
                wrong(f"FORMAT binary ile {n.upper()} verilemez", f"{n.upper()} cannot be used with FORMAT binary")
    only_from = {"force_not_null", "force_null", "freeze", "default", "on_error"}
    for n in [n for n in given if n in only_from and not node.is_from]:
        if n != "freeze" or on(given[n]):
            wrong(f"{n.upper()} yalnızca COPY FROM ile kullanılır", f"{n.upper()} is only for COPY FROM")
    if "force_quote" in given and node.is_from:
        wrong("FORCE_QUOTE yalnızca COPY TO ile kullanılır", "FORCE_QUOTE is only for COPY TO")
    for n in ("quote", "escape", "force_quote", "force_not_null", "force_null"):
        if n in given and how != "csv":
            wrong(f"{n.upper()} yalnızca FORMAT csv ile kullanılır", f"{n.upper()} is only for FORMAT csv")
    delimiter = text.get("delimiter") or ("," if how == "csv" else "\t")
    null = text["null"] if text.get("null") is not None else "" if how == "csv" else "\\N"
    quote, default = text.get("quote") or '"', text.get("default")
    for n in ("delimiter", "quote", "escape"):
        if text.get(n) is not None and len(text[n].encode()) != 1:
            wrong(f"{n.upper()} tek bir baytlık bir karakter olmalı", f"{n.upper()} has to be a single one-byte character")
            return
    if how != "binary":
        if delimiter in "\r\n":
            wrong("DELIMITER satır sonu olamaz", "DELIMITER cannot be a newline or carriage return")
        elif how == "text" and delimiter in "\\.abcdefghijklmnopqrstuvwxyz0123456789":
            wrong(f"FORMAT text ile DELIMITER '{delimiter}' olamaz", f"DELIMITER cannot be '{delimiter}' with FORMAT text")
        elif how == "csv" and delimiter == quote:
            wrong("DELIMITER ile QUOTE aynı olamaz", "DELIMITER and QUOTE have to be different")
        for n, value in (("NULL", null), ("DEFAULT", default)):
            if value is None:
                continue
            if "\r" in value or "\n" in value:
                wrong(f"{n} satır sonu içeremez", f"{n} cannot have a newline or carriage return")
            elif delimiter in value:
                wrong(f"{n} metni DELIMITER karakterini içeremez", f"{n} cannot contain the DELIMITER character")
            elif how == "csv" and quote in value:
                wrong(f"{n} metni QUOTE karakterini içeremez", f"{n} cannot contain the QUOTE character")
        if default is not None and default == null:
            wrong("NULL ile DEFAULT aynı olamaz", "NULL and DEFAULT cannot be the same")
    error = (text.get("on_error") or "stop").lower()
    if error not in {"stop", "ignore"}:
        wrong(f"{error} diye bir ON_ERROR yok (stop, ignore)", f"there is no ON_ERROR {error} (stop, ignore)")
    elif error == "ignore" and how == "binary":
        wrong("FORMAT binary ile ON_ERROR ignore kullanılamaz", "ON_ERROR ignore cannot be used with FORMAT binary")
    if "reject_limit" in given:
        limit = text["reject_limit"] or ""
        if error != "ignore":
            wrong("REJECT_LIMIT için ON_ERROR ignore gerekir", "REJECT_LIMIT needs ON_ERROR ignore")
        elif re.fullmatch(r"-?\d+", limit) and int(limit) <= 0:
            wrong("REJECT_LIMIT sıfırdan büyük olmalı", "REJECT_LIMIT has to be greater than zero")
    if "log_verbosity" in given and (text["log_verbosity"] or "default").lower() not in {"silent", "default", "verbose"}:
        wrong(f"{text['log_verbosity']} diye bir LOG_VERBOSITY yok (silent, default, verbose)", f"there is no LOG_VERBOSITY {text['log_verbosity']} (silent, default, verbose)")


# --------------------------------------------------------------------------- EXPLAIN, VACUUM, REINDEX


def _explain(c: "_Check", node: Any) -> None:
    for o in node.options or ():
        if o.defname not in _EXPLAIN:       # since PostgreSQL 18 a loaded module can add some
            c.report.warn("INVALID_VALUE", msg(f"EXPLAIN'in {o.defname} seçeneği yok; bir eklenti eklemiyorsa ifade hata verir.",
                                               f"EXPLAIN has no option {o.defname}; unless an extension adds it, the statement fails."))
    flags = _flags(c, node.options, _EXPLAIN - {"serialize", "format"}, "EXPLAIN")
    values = {o.defname: _text(o) for o in node.options or ()}
    for n, allowed in (("format", ("text", "xml", "json", "yaml")), ("serialize", ("none", "off", "text", "binary"))):
        if values.get(n) is not None and values[n] not in allowed:
            _fails(c, "INVALID_VALUE", f"EXPLAIN: {n} için '{values[n]}' geçerli değil ({', '.join(allowed)})", f"EXPLAIN: '{values[n]}' is not a value for {n} ({', '.join(allowed)})")
    if not flags.get("analyze"):
        for n in ("wal", "timing", "serialize"):
            if flags.get(n) or (n == "serialize" and n in values and values[n] not in {"none", "off"}):
                _fails(c, "NOT_ALLOWED_HERE", f"EXPLAIN'in {n.upper()} seçeneği için ANALYZE gerekir", f"The EXPLAIN option {n.upper()} needs ANALYZE")
    elif flags.get("generic_plan"):
        _fails(c, "NOT_ALLOWED_HERE", "EXPLAIN'in ANALYZE ve GENERIC_PLAN seçenekleri birlikte kullanılamaz", "The EXPLAIN options ANALYZE and GENERIC_PLAN cannot be used together")


def _vacuum(c: "_Check", node: Any) -> None:
    what = "VACUUM" if node.is_vacuumcmd else "ANALYZE"
    allowed = _VACUUM if node.is_vacuumcmd else _ANALYZE
    _known(c, node.options, allowed, what)
    flags = _flags(c, node.options, allowed - {"index_cleanup", "parallel", "buffer_usage_limit"}, what)
    values = {o.defname: _text(o) for o in node.options or ()}
    for o in node.options or () if node.is_vacuumcmd else ():
        workers = values.get("parallel") or ""
        if o.defname == "parallel" and not (workers.isdigit() and int(workers) <= 1024):
            _fails(c, "INVALID_VALUE", "VACUUM: PARALLEL 0 ile 1024 arasında bir sayı olmalı", "VACUUM: PARALLEL has to be a number from 0 to 1024")
        if o.defname == "index_cleanup" and on(o) is None and (values["index_cleanup"] or "").lower() != "auto":
            _fails(c, "INVALID_VALUE", "VACUUM: INDEX_CLEANUP on, off ya da auto olmalı", "VACUUM: INDEX_CLEANUP has to be on, off or auto")
    limit = re.fullmatch(r"\s*(\d+)\s*([A-Za-z]*)\s*", values.get("buffer_usage_limit") or "0")
    size = int(limit[1]) * _UNITS[limit[2]] if limit is not None and limit[2] in _UNITS else None
    if size is None or (size != 0 and not 128 <= size <= 16777216):
        _fails(c, "INVALID_VALUE", f"{what}: BUFFER_USAGE_LIMIT 0 ya da 128 kB ile 16 GB arasında olmalı", f"{what}: BUFFER_USAGE_LIMIT has to be 0 or from 128 kB to 16 GB")
    if flags.get("full"):
        parallel = values.get("parallel") or ""
        if (parallel.isdigit() and int(parallel) > 0) or flags.get("disable_page_skipping") or (size and not flags.get("analyze")):
            _fails(c, "NOT_ALLOWED_HERE", "VACUUM FULL; PARALLEL, DISABLE_PAGE_SKIPPING ve (ANALYZE olmadan) BUFFER_USAGE_LIMIT ile kullanılamaz",
                   "VACUUM FULL cannot be used with PARALLEL, DISABLE_PAGE_SKIPPING and (without ANALYZE) BUFFER_USAGE_LIMIT")
    for rel in node.rels or ():
        columns = [x.sval for x in rel.va_cols or ()]
        if rel.relation is None or not columns:
            continue
        name = c.r.relation(TableRef(rel.relation.relname, rel.relation.schemaname))[0]
        if node.is_vacuumcmd and not flags.get("analyze"):
            _fails(c, "NOT_ALLOWED_HERE", "VACUUM'da kolon listesi için ANALYZE seçeneği gerekir", "VACUUM needs the option ANALYZE for a list of columns")
        elif c.kind(name) in {"r", "p", "m"} and c._columns_exist(name, columns):
            _twice(c, name, columns)


def _reindex(c: "_Check", node: Any) -> None:
    _known(c, node.params, {"verbose", "concurrently", "tablespace"}, "REINDEX")
    kinds = enums.ReindexObjectType
    if node.kind not in {kinds.REINDEX_OBJECT_INDEX, kinds.REINDEX_OBJECT_TABLE}:
        return
    name = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    index = node.kind == kinds.REINDEX_OBJECT_INDEX
    if (kind := c.kind(name)) is not None and kind not in ("i" if index else "rpm"):
        _fails(c, "WRONG_OBJECT_KIND", f"{name} {'bir indeks' if index else 'bir tablo ya da materialized view'} değil; REINDEX onunla çalışmaz",
               f"{name} is not {'an index' if index else 'a table or materialized view'}; REINDEX does not work with it")


__all__ = ["check", "on"]
