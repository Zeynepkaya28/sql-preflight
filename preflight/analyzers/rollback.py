"""IDE mode: back up the rows a statement will change and generate an inverse script.

This is the ONLY component that reads row data from production (allowed by the project
rules for IDE mode). Safeguards:
* read-only connection; all backup queries run in one REPEATABLE READ READ ONLY
  transaction, so parent and cascaded child rows come from the same snapshot;
* a row limit (``max_rows``) per backup query - beyond it the plan is refused;
* the generated script is never executed by the tool; the user reviews and runs it.

Values are read as text (``col::text``) and written back as ``'value'::type`` - the same
text round-trip COPY uses, so it works for every type (arrays, json, enums, bytea, ...).

Supported: UPDATE and DELETE (with FROM / USING, read-only CTEs, FK ON DELETE CASCADE /
SET NULL / SET DEFAULT chains). Not supported, and reported as such: INSERT, MERGE,
TRUNCATE, DDL, data-modifying CTEs, parameters ($1), updates of key columns.
"""

from __future__ import annotations

from preflight.i18n import msg

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any

import psycopg
from pglast import ast, parse_sql
from pglast.stream import RawStream

from preflight.analyzers.changes import tables_changed
from preflight.analyzers.resolver import Resolver
from preflight.common import Note, Severity
from preflight.metadata.models import Snapshot, Table
from preflight.parser.models import ParsedStatement, StatementCategory, TableRef
from preflight.shadow.ddl import qi, qn

MAX_ROWS_DEFAULT = 10_000
MAX_CASCADE_DEPTH = 5
_CHUNK = 500
# Raw parse-tree nodes whose value can differ between the backup and the real execution:
# function calls (now(), random(), nextval()), sub-selects, parameters, CURRENT_TIMESTAMP & co.
_NONDETERMINISTIC = tuple(
    getattr(ast, name) for name in ("FuncCall", "SubLink", "ParamRef", "SQLValueFunction") if hasattr(ast, name)
)


class RollbackError(RuntimeError):
    pass


@dataclass
class BackupSet:
    table: str
    kind: str                         # deleted | updated | set_null
    key_columns: list[str]
    columns: list[str]
    types: dict[str, str]
    rows: list[list[str | None]] = field(default_factory=list)
    guard_columns: list[str] = field(default_factory=list)   # updated: columns protected by the guard
    via: str | None = None            # FK that causes this set (cascade)
    query: str = ""
    identity_always: bool = False


@dataclass
class RollbackPlan:
    statement_index: int
    statement_type: str
    line: int
    sql: str
    supported: bool
    sets: list[BackupSet] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return sum(len(s.rows) for s in self.sets)


@dataclass
class RollbackPackage:
    created_at: str
    database: str
    plans: list[RollbackPlan] = field(default_factory=list)
    script: str = ""
    notes: list[Note] = field(default_factory=list)


def _deparse(node: Any) -> str:
    return RawStream()(node)


def _deterministic(node: Any) -> bool:
    if isinstance(node, _NONDETERMINISTIC):
        return False
    if isinstance(node, (list, tuple)):
        return all(_deterministic(n) for n in node)
    if isinstance(node, ast.Node):
        return all(_deterministic(getattr(node, s, None)) for s in type(node).__slots__)
    return True


def _column_equality(idx) -> bool:
    """The index compares with the columns' own equality: no per-column COLLATE or operator
    class in its definition. Otherwise its uniqueness may be finer than the column's "="
    (an index COLLATE "C" on a case-insensitive nondeterministic collation allows 'A' and 'a'),
    and the rollback's t.col = v.col would touch both rows. A definition that is unknown (the
    table was locked during the snapshot) does not qualify either."""
    if not idx.definition:
        return False
    try:
        stmt = parse_sql(idx.definition)[0].stmt
    except Exception:   # noqa: BLE001 - an unparsable definition does not qualify
        return False
    return isinstance(stmt, ast.IndexStmt) and not any(
        getattr(e, "collation", None) or getattr(e, "opclass", None) for e in stmt.indexParams or ())


def _key_columns(table: Table) -> list[str] | None:
    """Columns that identify a row: the primary key, else a valid, non-partial unique index on
    NOT NULL columns. Only the index's key columns count; INCLUDE columns are stored in the
    index but take no part in uniqueness (a non-key column "is disregarded for purposes of any
    uniqueness or exclusion constraint enforced by the index",
    https://www.postgresql.org/docs/18/sql-createindex.html).
    An index whose key / INCLUDE split is unknown is not a candidate."""
    for idx in table.indexes:
        keys = idx.key_columns
        if idx.is_primary and keys and None not in keys and _column_equality(idx):
            return list(keys)
    not_null = {c.name for c in table.columns if c.not_null}
    for idx in table.indexes:
        keys = idx.key_columns
        if idx.is_unique and idx.is_valid and not idx.is_partial and keys and None not in keys \
                and set(keys) <= not_null and _column_equality(idx):
            return list(keys)
    return None


def _writable_columns(table: Table) -> list[str]:
    return [c.name for c in table.columns if not c.generated]


# Built-in functions whose result differs between the backup transaction and the statement's own
# (time, randomness, sequences, session/transaction identity). now() is STABLE, not VOLATILE: stable
# within one transaction, but the backup and the statement run in different transactions.
# https://www.postgresql.org/docs/18/functions-datetime.html#FUNCTIONS-DATETIME-CURRENT
# https://www.postgresql.org/docs/18/xfunc-volatility.html
_CHANGING_BUILTINS = frozenset({
    "now", "clock_timestamp", "statement_timestamp", "transaction_timestamp", "timeofday",
    "random", "random_normal", "setseed", "gen_random_uuid", "uuidv4", "uuidv7",
    "nextval", "currval", "lastval", "setval",
    "pg_backend_pid", "txid_current", "txid_current_if_assigned", "pg_current_xact_id",
    "pg_current_xact_id_if_assigned", "pg_current_snapshot", "txid_current_snapshot",
    "pg_postmaster_start_time", "pg_conf_load_time", "inet_client_port", "pg_sleep",
})
# STABLE built-ins whose result depends only on session settings (TimeZone, DateStyle,
# IntervalStyle, lc_*, extra_float_digits, default_text_search_config, search_path ...): with the
# same settings the backup and the statement get the same result. Every other STABLE built-in is
# taken to change between the two (now(), one-argument age() / mxid_age(), txid_current(),
# pg_stat_get_*(), current_user, pg_backend_pid() ...): a function missing here gives a warning,
# never a silent pass. provolatile of every name measured on PostgreSQL 18.
_SESSION_STABLE = frozenset({
    # text formatting and conversion
    "concat", "concat_ws", "format", "array_to_string", "anytextcat", "textanycat", "quote_literal",
    "quote_nullable", "length", "convert", "convert_from", "convert_to", "to_char", "to_number", "to_date",
    "to_timestamp", "numeric", "money", "format_type", "pg_typeof", "pg_basetype", "pg_collation_for",
    # date and time in the session time zone / date style
    "date", "time", "timetz", "timestamp", "timestamptz", "timezone", "date_part", "extract", "date_trunc",
    "date_add", "date_subtract", "make_timestamptz", "generate_series", "overlaps", "in_range",
    "interval_pl_timestamptz", "timestamptz_pl_interval", "timestamptz_mi_interval",
    # JSON / XML conversion
    "to_json", "to_jsonb", "row_to_json", "array_to_json", "json_build_array", "json_build_object",
    "jsonb_build_array", "jsonb_build_object", "json_populate_record", "json_populate_recordset",
    "json_to_record", "json_to_recordset", "jsonb_populate_record", "jsonb_populate_recordset",
    "jsonb_populate_record_valid", "jsonb_to_record", "jsonb_to_recordset", "xml", "xml_is_well_formed",
    # text search with default_text_search_config
    "to_tsvector", "to_tsquery", "plainto_tsquery", "phraseto_tsquery", "websearch_to_tsquery",
    "json_to_tsvector", "jsonb_to_tsvector", "ts_headline", "ts_match_tq", "ts_match_tt", "get_current_ts_config",
    # settings and names resolved with search_path
    "current_setting", "current_schema", "current_schemas", "regclass", "to_regclass", "to_regcollation",
    "to_regnamespace", "to_regoper", "to_regoperator", "to_regproc", "to_regprocedure", "to_regrole",
    "to_regtype", "to_regtypemod", "pg_input_is_valid", "pg_input_error_info",
})
# comparisons across date / timestamp / timestamptz (session time zone) and the *_tz jsonpath functions
_SESSION_STABLE_RE = re.compile(
    r"^(?:(?:date|timestamp|timestamptz)_(?:eq|ne|lt|le|gt|ge|cmp)_(?:date|timestamp|timestamptz)"
    r"|jsonb_path_\w+_tz)$")


def _session_stable(name: str) -> bool:
    return name in _SESSION_STABLE or _SESSION_STABLE_RE.match(name) is not None
# 'now'::timestamptz & co: special input strings resolved when the statement runs.
# https://www.postgresql.org/docs/18/datatype-datetime.html#DATATYPE-DATETIME-SPECIAL-VALUES
_CHANGING_LITERALS = frozenset({"now", "today", "tomorrow", "yesterday"})
_BODY_START = re.compile(r"^(AS |BEGIN ATOMIC)", re.M)


def _walk(node: Any):
    """Every parse-tree node below ``node`` (inclusive)."""
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from _walk(n)
    elif isinstance(node, ast.Node):
        yield node
        for slot in type(node).__slots__:
            yield from _walk(getattr(node, slot, None))


def _func_name(fc: Any) -> tuple[str | None, str]:
    parts = [getattr(p, "sval", None) or getattr(p, "val", None) for p in fc.funcname or ()]
    # the parser already folds unquoted names to lower case; a quoted "Name" keeps its case
    parts = [str(p) for p in parts if p is not None]
    return (parts[-2] if len(parts) > 1 else None), (parts[-1] if parts else "")


def _is_immutable(definition: str) -> bool:
    """pg_get_functiondef prints IMMUTABLE / STABLE in the header; VOLATILE is the default and
    is not printed. https://www.postgresql.org/docs/18/sql-createfunction.html"""
    m = _BODY_START.search(definition)
    header = definition[:m.start()] if m else definition
    return re.search(r"^\s*IMMUTABLE\b", header, re.M) is not None


class RollbackBuilder:
    def __init__(self, conn: psycopg.Connection, snapshot: Snapshot, resolver: Resolver,
                 max_rows: int = MAX_ROWS_DEFAULT) -> None:
        self.conn = conn
        self.snapshot = snapshot
        self.resolver = resolver
        self.max_rows = max_rows

    # ----------------------------------------------------------------- entry point

    def build(self, statements: list[ParsedStatement]) -> RollbackPackage:
        package = RollbackPackage(created_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                                  database=self.snapshot.server.database)
        self.conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        written: dict[str, int] = {}   # table -> first earlier statement of the script that changes it
        try:
            for stmt in statements:
                if stmt.category is StatementCategory.TRANSACTION or stmt.statement_type in {"SET", "RESET"}:
                    continue
                # each statement in its own savepoint: a failed backup query must not abort the
                # transaction for the statements after it (all of them still read one snapshot)
                self.conn.execute("SAVEPOINT pf_stmt")
                try:
                    plan = self._plan(stmt)
                finally:
                    self.conn.execute("ROLLBACK TO SAVEPOINT pf_stmt")
                    self.conn.execute("RELEASE SAVEPOINT pf_stmt")
                self._earlier_writes(plan, self._tables_read(stmt, plan), written)
                package.plans.append(plan)
                for table in self._tables_changed(stmt) | {s.table for s in plan.sets}:
                    written.setdefault(table, stmt.index)
        finally:
            self.conn.execute("ROLLBACK")
        package.notes.append(Note(
            "BACKUP_POINT_IN_TIME",
            msg("Yedek, betiğin oluşturulduğu andaki veriyi içerir. Yedek ile asıl ifadenin çalıştırılması arasında "
            "değişen satırlar yedekte yoktur; ifadeyi yedekten hemen sonra çalıştırın.", "The backup holds the data as of the moment the script was generated. Rows that change between the "
"backup and running the statement are not in it; run the statement right after the backup."), Severity.WARNING))
        package.script = render_script(package)
        return package

    def _tables_changed(self, stmt: ParsedStatement) -> set[str]:
        """Tables the statement writes (changes.tables_changed) and the target of a DDL statement."""
        out = set(tables_changed(stmt, self.resolver))
        if stmt.ddl is not None and stmt.ddl.target_table is not None:
            out.add(self.resolver.qualified(stmt.ddl.target_table))
        return out

    def _tables_read(self, stmt: ParsedStatement, plan: RollbackPlan) -> set[str]:
        """Every table the backup queries read: the target, FROM / USING, sub-selects in WHERE and
        WITH, the cascaded child tables backed up with it, and the tables under every view read
        (views of views included; a materialized view is stored data and is not expanded)."""
        out = {s.table for s in plan.sets}
        views = {f"{v.schema}.{v.name}": v for v in self.snapshot.views}
        unknown: list[str] = []
        todo: list[tuple[str, bool]] = [(stmt.sql, False)]     # (SQL, is a view definition)
        seen_views: set[str] = set()
        while todo:
            sql, in_view = todo.pop()
            try:
                tree = parse_sql(sql)
            except Exception:   # noqa: BLE001 - an unparsable view body is reported below
                continue
            # pg_get_viewdef leaves a name unqualified when the search_path of the session that took
            # the snapshot finds it: resolve view bodies with that path, not with --search-path.
            # (measured on PostgreSQL 18) https://www.postgresql.org/docs/18/functions-info.html
            resolver = self._snapshot_resolver() if in_view else self.resolver
            ctes = {n.ctename for n in _walk(tree) if isinstance(n, ast.CommonTableExpr)}
            for n in _walk(tree):
                if not isinstance(n, ast.RangeVar) or (n.schemaname is None and n.relname in ctes):
                    continue
                name = self._relation_name(n, views, resolver)
                out.add(name)
                view = views.get(name)
                if view is None or name in seen_views:
                    continue
                seen_views.add(name)
                if view.definition is None:
                    unknown.append(name)
                else:
                    todo.append((view.definition, True))
        if unknown and plan.supported:
            plan.notes.append(Note(
                "ROLLBACK_VIEW_UNKNOWN",
                msg(f"{', '.join(sorted(unknown))} view tanımı snapshot'ta yok (o anda kilitliydi); altındaki tabloları "
                    "betikteki önceki ifadelerin değiştirip değiştirmediği kontrol edilemedi.",
                    f"The definition of {', '.join(sorted(unknown))} is not in the snapshot (it was locked); whether "
                    "earlier statements of the script change the tables under it could not be checked."),
                Severity.WARNING))
        return out

    def _snapshot_resolver(self) -> Resolver:
        """A resolver with the search_path of the session that took the snapshot."""
        if not hasattr(self, "_snap_resolver"):
            self._snap_resolver = Resolver(self.snapshot, None)
        return self._snap_resolver

    @staticmethod
    def _relation_name(rv: Any, views: dict[str, Any], resolver: Resolver) -> str:
        """schema.name of a table or view, following search_path for an unqualified name."""
        if rv.schemaname:
            return f"{rv.schemaname}.{rv.relname}"
        for schema in resolver.search_path:
            if resolver.table(TableRef(rv.relname, schema)) is not None or f"{schema}.{rv.relname}" in views:
                return f"{schema}.{rv.relname}"
        return resolver.qualified(TableRef(rv.relname, None))

    @staticmethod
    def _earlier_writes(plan: RollbackPlan, read: set[str], written: dict[str, int]) -> None:
        """The backup reads the data as it is before the whole script. When an earlier statement
        changes a table this one reads (its target, a table in FROM / USING / a sub-select, or a
        child table a cascade reaches), the backup misses the rows that change makes match."""
        hit = sorted({(written[t], t) for t in read if t in written})
        if not plan.supported or not hit:
            return
        where = ", ".join(f"{t} (#{i})" for i, t in hit)
        plan.notes.append(Note(
            "ROLLBACK_EARLIER_CHANGE",
            msg(f"Betikteki önceki bir ifade, bu ifadenin okuduğu ya da yedeklediği tabloları değiştiriyor "
                f"(FK cascade ile değişenler dahil): {where}. Yedek, betik çalışmadan önceki veriyi okur; önceki "
                "ifadenin bu ifadeye uygun hale getirdiği satırlar yedekte YOKTUR ve geri alınamaz. İfadeleri ayrı "
                "ayrı yedekleyip çalıştırın.",
                f"An earlier statement of the script changes tables this statement reads or backs up (including "
                f"changes through FK cascades): {where}. The backup reads the data as it is before the script "
                "runs; rows the earlier statement makes match this one are NOT in the backup and cannot be "
                "restored. Back up and run the statements one at a time."),
            Severity.WARNING))

    def _volatility_index(self) -> dict[str, dict[int | None, str]] | None:
        """snapshot.function_volatility as "schema.name" -> {argument count: volatility}.
        Keys of snapshots from 0.4.11 have no "/N" suffix: their count is None (any)."""
        if not hasattr(self, "_vol_index"):
            vol = getattr(self.snapshot, "function_volatility", None)
            index: dict[str, dict[int | None, str]] | None = None
            if vol is not None:
                index = {}
                for key, v in vol.items():
                    base, slash, n = key.partition("/")
                    # exact names: a schema such as "App" keeps its case in pg_namespace and in search_path
                    index.setdefault(base, {})[int(n) if slash and n.isdigit() else None] = v
            self._vol_index = index
        return self._vol_index

    def _search_path(self) -> list[str]:
        path = list(getattr(self.resolver, "search_path", None) or ["public"])
        # pg_catalog is searched first unless search_path names it elsewhere
        # https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-SEARCH-PATH
        return path if "pg_catalog" in path else ["pg_catalog", *path]

    def _not_immutable(self, schema: str | None, name: str, nargs: int) -> tuple[str, bool] | None:
        """(label, changing) when the function the call resolves to is not IMMUTABLE.

        changing is False only for the STABLE built-ins known to depend on session settings alone
        (_SESSION_STABLE: concat(), date_trunc() of timestamptz ...); True for VOLATILE functions,
        for every other STABLE built-in (now(), one-argument age() / mxid_age(), pg_stat_get_*()
        ...) and for STABLE functions outside pg_catalog (their body is unknown).

        With pg_proc.provolatile in the snapshot (every function, pg_catalog included): an
        unqualified name is looked up along search_path, the first schema that has it wins,
        as in PostgreSQL; the overload with the same argument count is used, or the most
        volatile one when none matches exactly (default / VARIADIC arguments). Older snapshots
        fall back to the captured definitions of user functions."""
        labels = {"v": "VOLATILE", "s": "STABLE"}
        rank = {"i": 0, "s": 1, "v": 2}
        index = self._volatility_index()
        if index is not None:
            for sch in ([schema] if schema else self._search_path()):
                overloads = index.get(f"{sch}.{name}")
                if not overloads:
                    continue
                v = overloads.get(nargs) or overloads.get(None) \
                    or max(overloads.values(), key=lambda x: rank.get(x, 2))
                if v not in labels:
                    return None
                changing = v == "v" or sch != "pg_catalog" or not _session_stable(name)
                return f"{sch}.{name}() ({labels[v]})", changing
            return None
        defs = [f for f in self.snapshot.functions
                if f.name == name and (schema is None or f.schema == schema)]
        if defs and not all(_is_immutable(f.definition) for f in defs):
            return f"{defs[0].schema}.{defs[0].name}() (VOLATILE/STABLE)", True
        return None

    def _changing_calls(self, nodes: list[Any]) -> list[str]:
        """Expressions in ``nodes`` whose value can differ between the backup and the statement."""
        return self._condition_calls(nodes)[0]

    def _condition_calls(self, nodes: list[Any]) -> tuple[list[str], list[str]]:
        """(changing, session) expressions in ``nodes``.

        changing: values that can differ between the backup and the statement: VOLATILE
        functions, STABLE built-ins of time / transaction / session identity, STABLE functions
        outside pg_catalog, CURRENT_DATE & co, 'now'::date & co.
        session: other STABLE built-ins, whose result depends only on session settings."""
        found: list[str] = []
        session: list[str] = []
        index = self._volatility_index()
        catalog_known = index is not None and any(k.startswith("pg_catalog.") for k in index)
        for n in _walk(nodes):
            if isinstance(n, ast.FuncCall):
                schema, name = _func_name(n)
                # snapshots before 0.4.12 have no pg_catalog volatility: a fixed list stands in
                if not catalog_known and schema in (None, "pg_catalog") and name in _CHANGING_BUILTINS:
                    found.append(f"{name}()")
                    continue
                hit = self._not_immutable(schema, name, len(n.args or ()))
                if hit:
                    (found if hit[1] else session).append(hit[0])
            elif isinstance(n, getattr(ast, "SQLValueFunction", ())):
                op = getattr(n.op, "name", str(n.op)).upper()
                if "TIME" in op or "DATE" in op:
                    found.append(op.removeprefix("SVFOP_").removesuffix("_N"))
            elif isinstance(n, ast.TypeCast) and isinstance(n.arg, ast.A_Const):
                value = getattr(n.arg.val, "sval", None)
                if isinstance(value, str) and value.strip().lower() in _CHANGING_LITERALS:
                    found.append(f"'{value}'")
        return list(dict.fromkeys(found)), list(dict.fromkeys(session))

    # ----------------------------------------------------------------- one statement

    def _plan(self, stmt: ParsedStatement) -> RollbackPlan:
        plan = RollbackPlan(stmt.index, stmt.statement_type, stmt.line, stmt.sql, supported=False)

        def refuse(code: str, message: str) -> RollbackPlan:
            plan.notes.append(Note(code, message, Severity.WARNING))
            return plan

        if stmt.statement_type == "INSERT":
            return refuse("ROLLBACK_INSERT",
                          msg("INSERT için otomatik geri alma yok: eklenen satırların anahtarları ifade çalışmadan "
                          "bilinemez. İfadeyi 'RETURNING <anahtar>' ile çalıştırıp dönen anahtarları DELETE ile silin.", "No automatic rollback for INSERT: the keys of the inserted rows cannot be known before the "
"statement runs. Run it with 'RETURNING <key>' and DELETE the returned keys."))
        if stmt.statement_type not in {"UPDATE", "DELETE"}:
            return refuse("ROLLBACK_UNSUPPORTED",
                          msg(f"{stmt.statement_type} için otomatik geri alma desteklenmiyor", f"Automatic rollback is not supported for {stmt.statement_type}")
                          + (msg("; değişiklikten önce tabloyu pg_dump ile yedekleyin.", "; back up the table with pg_dump before the change.") if stmt.category is StatementCategory.DDL
                             or stmt.statement_type == "TRUNCATE" else "."))
        if any(n.code == "PARAMETERS_PRESENT" for n in stmt.notes):
            return refuse("ROLLBACK_PARAMETERS", msg("Parametreli ($1, ...) ifadeler için hangi satırların değişeceği bilinemez; "
                                                  "değerleri ifadeye yazarak tekrar deneyin.", "For parameterized ($1, ...) statements the changed rows cannot be known; "
"write the values into the statement and try again."))
        if any(m.nested for m in stmt.modifications):
            return refuse("ROLLBACK_MODIFYING_CTE", msg("WITH içinde ek yazma işlemi olan ifadeler desteklenmiyor.", "Statements with additional writes inside WITH are not supported."))

        node = parse_sql(stmt.sql)[0].stmt
        table = self.resolver.table(TableRef(node.relation.relname, node.relation.schemaname))
        if table is None:
            return refuse("ROLLBACK_TABLE_UNKNOWN", msg(f"{node.relation.relname} snapshot'ta bulunamadı.", f"{node.relation.relname} was not found in the snapshot."))
        keys = _key_columns(table)
        if keys is None:
            return refuse("ROLLBACK_NO_KEY", msg(f"{table.qualified} tablosunda PRIMARY KEY veya NOT NULL kolonlu UNIQUE "
                                             "indeks yok; satırlar güvenle eşleştirilemez.", f"{table.qualified} has no PRIMARY KEY or UNIQUE index on NOT NULL columns; "
"rows cannot be matched reliably."))

        ref = qi(node.relation.alias.aliasname) if node.relation.alias else qi(node.relation.relname)
        from_items = [_deparse(node.relation)]
        extra = node.usingClause if isinstance(node, ast.DeleteStmt) else node.fromClause
        from_items += [_deparse(f) for f in extra or ()]
        from_sql = ", ".join(from_items)
        where_sql = f" WHERE {_deparse(node.whereClause)}" if node.whereClause is not None else ""
        with_sql = f"{_deparse(node.withClause)} " if node.withClause is not None else ""
        types = {c.name: c.type for c in table.columns}

        try:
            if isinstance(node, ast.DeleteStmt):
                self._delete(plan, table, keys, ref, from_sql, where_sql, with_sql, types)
            else:
                self._update(plan, node, table, keys, ref, from_sql, where_sql, with_sql, types)
        except RollbackError as exc:
            plan.sets.clear()
            return refuse("ROLLBACK_TOO_LARGE", str(exc))
        except psycopg.Error as exc:
            plan.sets.clear()
            return refuse("ROLLBACK_QUERY_FAILED", msg(f"Yedek sorgusu çalışmadı: {str(exc).splitlines()[0]}", f"The backup query failed: {str(exc).splitlines()[0]}"))

        plan.supported = True
        changing, session = self._condition_calls(
            [node.whereClause, node.withClause, extra])
        if session:
            plan.notes.append(Note(
                "ROLLBACK_SESSION_DEPENDENT",
                msg(f"Satırları seçen koşuldaki {', '.join(session)} sonucu oturum ayarlarına (TimeZone, DateStyle "
                    "...) bağlı; zamanla değişmez. Yedeği ve ifadeyi aynı ayarlarla çalıştırın.",
                    f"The result of {', '.join(session)} in the condition that selects the rows depends on session "
                    "settings (TimeZone, DateStyle ...), not on time. Run the backup and the statement with the "
                    "same settings."),
                Severity.INFO))
        if changing:
            found = ", ".join(changing)
            plan.notes.append(Note(
                "ROLLBACK_VOLATILE_CONDITION",
                msg(f"Satırları seçen koşul (WHERE / WITH / FROM-USING) her çalıştırmada farklı sonuç verebilen "
                    f"ifadeler içeriyor: {found}. Yedeğin alındığı an ile ifadenin çalıştığı an arasında koşula "
                    "uyan satırlar değişebilir; yedekte olmayan satırlar geri alınamaz. Bu değerleri sabit yazın.",
                    f"The condition that selects the rows (WHERE / WITH / FROM-USING) has expressions whose result "
                    f"can differ on every run: {found}. The rows it matches can change between the backup and "
                    "running the statement; rows missing from the backup cannot be restored. Write these values "
                    "as constants."),
                Severity.WARNING))
        trigger_tables = sorted({s.table for s in plan.sets if self._has_side_effect_triggers(s.table, s.kind)})
        if trigger_tables:
            plan.notes.append(Note(
                "ROLLBACK_TRIGGER_SIDE_EFFECTS",
                msg(f"{', '.join(trigger_tables)} üzerindeki trigger'ların yan etkileri (ör. audit kayıtları) geri "
                "alınmaz; geri alma betiği çalışırken aynı trigger'lar tekrar tetiklenir.", f"Side effects of the triggers on {', '.join(trigger_tables)} (e.g. audit rows) are not "
"rolled back; the same triggers fire again while the rollback script runs."), Severity.WARNING))
        return plan

    def _fetch(self, sql: str) -> list[list[str | None]]:
        rows = self.conn.execute(f"{sql} LIMIT {self.max_rows + 1}").fetchall()
        if len(rows) > self.max_rows:
            raise RollbackError(msg(f"Yedeklenecek satır sayısı {self.max_rows:,} sınırını aşıyor (--max-rows). "
                                "Bu kadar büyük değişiklikler için pg_dump ile tablo yedeği alın.", f"The number of rows to back up exceeds the limit of {self.max_rows:,} (--max-rows). "
"For changes this large, back up the table with pg_dump."))
        return [list(r) for r in rows]

    # ----------------------------------------------------------------- DELETE

    def _delete(self, plan, table, keys, ref, from_sql, where_sql, with_sql, types) -> None:
        cols = _writable_columns(table)
        select = ", ".join(f"{ref}.{qi(c)}::text" for c in cols)
        # (tableoid, ctid) identifies a row within the one REPEATABLE READ snapshot every backup
        # query runs in; tableoid because a ctid is only unique within one partition
        query = (f"{with_sql}SELECT DISTINCT {ref}.tableoid::text, {ref}.ctid::text, {select} "
                 f"FROM {from_sql}{where_sql}")
        walk = _Walk(table)
        for r in self._fetch(query):
            walk.add((r[0], r[1]), table, r[2:], None, None)
        self._cascade(plan, walk)
        plan.sets.extend(walk.deleted_sets(plan, query))
        plan.sets.extend(walk.set_null_sets())

    def _cascade(self, plan, walk: "_Walk") -> None:
        """Back up what ON DELETE CASCADE / SET NULL / SET DEFAULT does to the rows in ``walk``.

        Level by level, like PostgreSQL's cascade: each level reads the rows that reference the
        rows found for the first time on the level before. A row reached again (another FK to the
        same parent, a diamond, a cycle in a self-referencing table) is not read twice. The walk
        stops when a level finds no new rows; past MAX_CASCADE_DEPTH levels it stops with a
        warning, but only if there is something left to back up."""
        frontier = walk.take_new()
        for depth in range(MAX_CASCADE_DEPTH + 1):
            if not frontier:
                return
            for parent, ids in frontier:
                for fk in self.resolver.foreign_keys_referencing(parent):
                    if not fk.enforced or fk.on_delete not in {"CASCADE", "SET NULL", "SET DEFAULT"}:
                        continue
                    child = self.resolver.table(TableRef(fk.table, fk.schema))
                    if child is None:
                        continue
                    join = _join(child, parent, fk, ids)
                    via = f"{fk.name} (ON DELETE {fk.on_delete})"
                    if depth == MAX_CASCADE_DEPTH:
                        rows = self._fetch(f"SELECT c.tableoid::text, c.ctid::text {join}")
                        if fk.on_delete != "CASCADE" or any((r[0], r[1]) not in walk.found for r in rows):
                            plan.notes.append(Note("ROLLBACK_CASCADE_DEPTH", msg(
                                f"FK cascade {MAX_CASCADE_DEPTH} seviyeden derin; daha alt seviyeler yedeklenmedi.",
                                f"FK cascade deeper than {MAX_CASCADE_DEPTH} levels; deeper levels were not backed up."),
                                Severity.WARNING))
                            return
                        continue
                    if fk.on_delete == "CASCADE":
                        cols = _writable_columns(child)
                        rows = self._fetch(
                            f"SELECT c.tableoid::text, c.ctid::text, p.tableoid::text, p.ctid::text, "
                            f"{', '.join(f'c.{qi(c)}::text' for c in cols)} {join}")
                        walk.visit(child)
                        for r in rows:
                            walk.add((r[0], r[1]), child, r[4:], (r[2], r[3]), via)
                        continue
                    keys = _key_columns(child)
                    if keys is None:
                        note = Note("ROLLBACK_NO_KEY", msg(
                            f"{child.qualified} ({via}) anahtarsız; SET NULL geri alınamaz.",
                            f"{child.qualified} ({via}) has no key; SET NULL cannot be rolled back."), Severity.WARNING)
                        if note not in plan.notes:
                            plan.notes.append(note)
                        continue
                    cols = keys + [c for c in fk.columns if c not in keys]
                    rows = self._fetch(f"SELECT c.tableoid::text, c.ctid::text, "
                                       f"{', '.join(f'c.{qi(c)}::text' for c in cols)} {join}")
                    walk.set_null(child, fk.name, via, keys, cols, rows)
            frontier = walk.take_new()

    # ----------------------------------------------------------------- UPDATE

    def _update(self, plan, node, table, keys, ref, from_sql, where_sql, with_sql, types) -> None:
        targets = []
        for rt in node.targetList or ():
            if not isinstance(rt, ast.ResTarget) or rt.indirection or isinstance(rt.val, ast.MultiAssignRef):
                raise RollbackError(msg("Çoklu atama veya dizi/alan elemanı güncellemesi (a[1] = ..., (a, b) = ...) "
                                    "desteklenmiyor.", "Multiple assignment or updates of array/field elements (a[1] = ..., (a, b) = ...) "
"are not supported."))
            targets.append((rt.name, rt.val))
        changed = [name for name, _ in targets]
        if set(changed) & set(keys):
            raise RollbackError(msg("Anahtar kolonu güncelleniyor; eski ve yeni anahtar eşlemesi olmadan geri alınamaz.", "A key column is updated; without a mapping of old to new keys it cannot be rolled back."))
        guarded = [name for name, expr in targets if _deterministic(expr) and not isinstance(expr, ast.SetToDefault)]
        unguarded = [c for c in changed if c not in guarded]
        select = [f"{ref}.{qi(k)}::text" for k in keys] + [f"{ref}.{qi(c)}::text" for c in changed]
        select += [f"({_deparse(expr)})::{types[name]}::text" for name, expr in targets if name in guarded]
        # every joined row, not one per key: with UPDATE ... FROM a target row can match several
        # source rows, and PostgreSQL then uses an unpredictable one of them
        # (https://www.postgresql.org/docs/18/sql-update.html, Notes). The old values are
        # the same in each; a new value that differs between them cannot be guarded.
        query = f"{with_sql}SELECT {', '.join(select)} FROM {from_sql}{where_sql}"
        fetched = self._fetch(query)
        n_old = len(keys) + len(changed)
        rows: dict[tuple, list[str | None]] = {}
        new_values: dict[tuple, set[tuple]] = {}
        for row in fetched:
            key = tuple(row[:len(keys)])
            rows.setdefault(key, row)
            new_values.setdefault(key, set()).add(tuple(row[n_old:]))
        ambiguous = [c for i, c in enumerate(guarded)
                     if any(len({v[i] for v in values}) > 1 for values in new_values.values())]
        if ambiguous:
            keep = [i for i, c in enumerate(guarded) if c not in ambiguous]
            guarded = [guarded[i] for i in keep]
            rows = {k: r[:n_old] + [r[n_old + i] for i in keep] for k, r in rows.items()}
            plan.notes.append(Note(
                "ROLLBACK_AMBIGUOUS_FROM",
                msg(f"UPDATE ... FROM bazı satırlar için birden çok kaynak satırla eşleşiyor ve {', '.join(ambiguous)} "
                    "için farklı yeni değerler veriyor; PostgreSQL bunlardan hangisini yazacağını önceden söylemez. "
                    "Bu kolonlar koruma (guard) dışında bırakıldı: geri alma, sonradan başkasının yaptığı "
                    "değişikliklerin üzerine yazabilir. Eşleşmeyi tekilleştirmek için FROM / WHERE'i düzeltin.",
                    f"UPDATE ... FROM matches some rows with several source rows that give different new values "
                    f"for {', '.join(ambiguous)}; PostgreSQL does not say in advance which one it writes. These "
                    "columns are left out of the guard: the rollback may overwrite later changes others make to "
                    "them. Fix FROM / WHERE so each row matches once."),
                Severity.WARNING))
        plan.sets.append(BackupSet(table.qualified, "updated", keys, keys + changed, types, list(rows.values()),
                                   guard_columns=guarded, query=query))
        if unguarded:
            plan.notes.append(Note(
                "ROLLBACK_PARTIAL_GUARD",
                msg(f"{', '.join(unguarded)} kolon(lar)ının yeni değeri önceden hesaplanamıyor (fonksiyon/alt sorgu); "
                "geri alma bu kolonlarda sonradan başkasının yaptığı değişikliklerin üzerine yazabilir.", f"The new value of column(s) {', '.join(unguarded)} cannot be computed in advance (function/subquery); "
"the rollback may overwrite later changes others make to these columns."),
                Severity.WARNING))

    # ----------------------------------------------------------------- helpers

    def _has_side_effect_triggers(self, qualified: str, kind: str) -> bool:
        table = self.resolver.table(qualified)
        event = {"deleted": "DELETE", "updated": "UPDATE", "set_null": "UPDATE"}[kind]
        restore_event = {"deleted": "INSERT", "updated": "UPDATE", "set_null": "UPDATE"}[kind]
        return bool(table) and any(
            (event in t.events or restore_event in t.events) and t.enabled != "D" for t in table.triggers)


# --------------------------------------------------------------------- script


def literal(value: str | None, typ: str) -> str:
    if value is None:
        return f"NULL::{typ}"
    return "'" + value.replace("'", "''") + f"'::{typ}"


def _values(rows: list[list[str | None]], types: list[str]) -> list[str]:
    return ["(" + ", ".join(literal(v, t) for v, t in zip(row, types)) + ")" for row in rows]


def render_script(package: RollbackPackage) -> str:
    out = [
        "-- ============================================================================",
        msg("-- SQL PreFlight geri alma betiği", "-- SQL PreFlight rollback script"),
        msg(f"-- Oluşturulma: {package.created_at} · veritabanı: {package.database}", f"-- Generated: {package.created_at} · database: {package.database}"),
        msg("-- Bu betik otomatik çalıştırılmaz. Önce inceleyin, mümkünse bir test ortamında deneyin.", "-- This script is not run automatically. Review it first, and try it in a test environment if possible."),
        msg("-- Tek bir transaction içinde çalışır; herhangi bir hata tüm geri almayı iptal eder.", "-- It runs in a single transaction; any error cancels the whole rollback."),
        "-- ============================================================================",
    ]
    for note in package.notes:
        out.append(msg(f"-- UYARI: {note.message}", f"-- WARNING: {note.message}"))
    supported = [p for p in package.plans if p.supported]
    for plan in package.plans:
        status = msg(f"{plan.row_count} satır yedeklendi", f"{plan.row_count} rows backed up") if plan.supported else msg("GERİ ALINAMAZ", "CANNOT BE ROLLED BACK")
        out.append(msg(f"-- #{plan.statement_index} {plan.statement_type} (satır {plan.line}): {status}", f"-- #{plan.statement_index} {plan.statement_type} (line {plan.line}): {status}"))
        for note in plan.notes:
            out.append(f"--   ! {note.message}")
    if not supported:
        out.append(msg("-- Geri alınabilecek ifade yok.", "-- No statement can be rolled back."))
        return "\n".join(out) + "\n"
    out += ["", "BEGIN;", "SET LOCAL lock_timeout = '5s';", ""]
    for plan in reversed(supported):  # undo the last statement first
        out.append(msg(f"-- ---- #{plan.statement_index} {plan.statement_type} geri alınıyor ----", f"-- ---- rolling back #{plan.statement_index} {plan.statement_type} ----"))
        sets = plan.sets
        for s in [s for s in sets if s.kind == "deleted"]:
            out += _restore_deleted(s)
        for s in [s for s in sets if s.kind in {"set_null", "updated"}]:
            out += _restore_updated(s)
    out += ["COMMIT;", ""]
    return "\n".join(out)


def _restore_deleted(s: BackupSet) -> list[str]:
    if not s.rows:
        return [msg(f"-- {s.table}: silinecek satır yok", f"-- {s.table}: no rows to delete"), ""]
    schema, _, name = s.table.partition(".")
    cols = ", ".join(qi(c) for c in s.columns)
    override = " OVERRIDING SYSTEM VALUE" if s.identity_always else ""
    out = [msg(f"-- {s.table}: {len(s.rows)} silinen satır geri ekleniyor", f"-- {s.table}: re-inserting {len(s.rows)} deleted rows") + (f" (cascade: {s.via})" if s.via else "")]
    for i in range(0, len(s.rows), _CHUNK):
        chunk = s.rows[i:i + _CHUNK]
        out.append(f"INSERT INTO {qn(schema, name)} ({cols}){override} VALUES")
        out.append(",\n".join("  " + v for v in _values(chunk, [s.types[c] for c in s.columns])) + ";")
    return out + [""]


def _restore_updated(s: BackupSet) -> list[str]:
    if not s.rows:
        return [msg(f"-- {s.table}: güncellenecek satır yok", f"-- {s.table}: no rows to update"), ""]
    schema, _, name = s.table.partition(".")
    changed = [c for c in s.columns if c not in s.key_columns]
    value_cols = s.columns + [f"__new_{c}" for c in s.guard_columns]
    value_types = [s.types[c] for c in s.columns] + [s.types[c] for c in s.guard_columns]
    sets = ", ".join(f"{qi(c)} = v.{qi(c)}" for c in changed)
    match = " AND ".join(f"t.{qi(k)} = v.{qi(k)}" for k in s.key_columns)
    guard = "".join(f" AND t.{qi(c)} IS NOT DISTINCT FROM v.{qi('__new_' + c)}" for c in s.guard_columns)
    label = msg("SET NULL ile değişen FK değerleri", "FK values changed by SET NULL") if s.kind == "set_null" else msg("güncellenen satırların eski değerleri", "old values of the updated rows")
    out = [msg(f"-- {s.table}: {len(s.rows)} satırın {label} geri yükleniyor", f"-- {s.table}: restoring the {label} of {len(s.rows)} rows")
           + (f" (cascade: {s.via})" if s.via else "")]
    if s.guard_columns:
        out.append(msg(f"-- Koruma: yalnızca {', '.join(s.guard_columns)} değeri hâlâ ifadenin yazdığı değerde olan satırlar "
                   "geri alınır (başkasının sonraki değişikliği ezilmez).", f"-- Guard: only rows whose {', '.join(s.guard_columns)} still hold the value the statement wrote "
"are rolled back (a later change by someone else is not overwritten)."))
    for i in range(0, len(s.rows), _CHUNK):
        chunk = s.rows[i:i + _CHUNK]
        out.append(f"UPDATE {qn(schema, name)} AS t SET {sets} FROM (VALUES")
        out.append(",\n".join("  " + v for v in _values(chunk, value_types)))
        out.append(f") AS v({', '.join(qi(c) for c in value_cols)}) WHERE {match}{guard};")
    return out + [""]


# --------------------------------------------------------------------- cascade walk

RowId = tuple[str, str]   # (tableoid, ctid) as text


def _only(table: Table) -> str:
    # PostgreSQL's own FK triggers use ONLY on a regular table and not on a partitioned one
    # (ri_triggers.c): an FK on an inheritance parent does not cover its children's rows.
    return "" if table.kind == "p" else "ONLY "


def _join(child: Table, parent: Table, fk, ids: list[RowId]) -> str:
    """FROM ... WHERE clause joining the ``child`` rows that reference the ``parent`` rows ``ids``
    through ``fk`` (aliases c and p). ctid = ANY lets the planner use a TID scan; the
    (tableoid, ctid) pair is what identifies the row."""
    on = " AND ".join(f"c.{qi(a)} = p.{qi(b)}" for a, b in zip(fk.columns, fk.ref_columns))
    tids = "{" + ",".join(f'"{t}"' for _, t in ids) + "}"
    pairs = ", ".join(f"({literal(o, 'oid')}, {literal(t, 'tid')})" for o, t in ids)
    return (f"FROM {_only(child)}{qn(child.schema, child.name)} c "
            f"JOIN {_only(parent)}{qn(parent.schema, parent.name)} p ON {on} "
            f"WHERE p.ctid = ANY({literal(tids, 'tid[]')}) AND (p.tableoid, p.ctid) IN (VALUES {pairs})")


@dataclass
class _Found:
    table: str
    values: list[str | None]
    vias: list[str] = field(default_factory=list)
    parents: set[RowId] = field(default_factory=set)


class _Walk:
    """The rows one DELETE removes, directly and through FK cascades, each once."""

    def __init__(self, root: Table) -> None:
        self.root = root
        self.tables: dict[str, Table] = {root.qualified: root}
        self.found: dict[RowId, _Found] = {}
        self._new: list[RowId] = []
        self._nulls: dict[tuple[str, str], tuple[Table, str, list[str], list[str], dict]] = {}

    def visit(self, table: Table) -> None:
        self.tables.setdefault(table.qualified, table)

    def add(self, rid: RowId, table: Table, values, parent: RowId | None, via: str | None) -> None:
        self.visit(table)
        f = self.found.get(rid)
        if f is None:
            f = self.found[rid] = _Found(table.qualified, list(values))
            self._new.append(rid)
        if via and via not in f.vias:
            f.vias.append(via)
        if parent is not None and parent != rid:
            f.parents.add(parent)

    def take_new(self) -> list[tuple[Table, list[RowId]]]:
        """Rows found since the last call, grouped by table: the next level's parents."""
        groups: dict[str, list[RowId]] = {}
        for rid in self._new:
            groups.setdefault(self.found[rid].table, []).append(rid)
        self._new = []
        return [(self.tables[t], ids) for t, ids in groups.items()]

    def set_null(self, child: Table, fk_name: str, via: str, keys, cols, rows) -> None:
        bucket = self._nulls.setdefault((child.qualified, fk_name), (child, via, keys, cols, {}))
        for r in rows:
            bucket[4].setdefault((r[0], r[1]), r[2:])

    def deleted_sets(self, plan, root_query: str) -> list[BackupSet]:
        """One set per table and level, parents before the rows that reference them: the
        re-insert must not hit an FK check. Levels are the longest path from a row without a
        parent in the backup (Kahn's algorithm), so a row reached by two paths of different
        length comes after both of its parents."""
        order = {rid: i for i, rid in enumerate(self.found)}
        children: dict[RowId, list[RowId]] = {}
        waiting = {rid: len(f.parents) for rid, f in self.found.items()}
        for rid, f in self.found.items():
            for p in f.parents:
                children.setdefault(p, []).append(rid)
        layers, done = [], set()
        layer = [rid for rid in self.found if waiting[rid] == 0]
        while layer:
            layers.append(layer)
            done.update(layer)
            nxt = []
            for rid in layer:
                for ch in children.get(rid, ()):
                    waiting[ch] -= 1
                    if waiting[ch] == 0:
                        nxt.append(ch)
            layer = sorted(nxt, key=order.__getitem__)
        rest = [rid for rid in self.found if rid not in done]
        if rest:
            layers.append(rest)
            plan.notes.append(Note("ROLLBACK_CASCADE_CYCLE", msg(
                f"Silinen satırların bir kısmı FK'lerle birbirine döngüsel bağlı ({len(rest)} satır); geri "
                "ekleme sırasında FK kontrolü hata verebilir (DEFERRABLE olmayan kısıtlarda).",
                f"Some deleted rows reference each other in a cycle through FKs ({len(rest)} rows); the "
                "re-insert can fail the FK check (for constraints that are not DEFERRABLE)."), Severity.WARNING))

        sets: list[BackupSet] = []
        filled: set[str] = set()
        for layer in layers:
            groups: dict[str, list[RowId]] = {}
            for rid in layer:
                groups.setdefault(self.found[rid].table, []).append(rid)
            for name, ids in groups.items():
                vias = list(dict.fromkeys(v for rid in ids for v in self.found[rid].vias))
                sets.append(self._set(name, [self.found[rid].values for rid in ids],
                                      ", ".join(vias) or None, root_query))
                filled.add(name)
        if self.root.qualified not in filled:
            sets.insert(0, self._set(self.root.qualified, [], None, root_query))
        # tables the cascade looked at and found nothing to delete in: still listed in the script
        sets += [self._set(name, [], None, root_query) for name in self.tables
                 if name not in filled and name != self.root.qualified]
        return sets

    def _set(self, name: str, rows, via, root_query: str) -> BackupSet:
        t = self.tables[name]
        return BackupSet(name, "deleted", _key_columns(t) or [], _writable_columns(t),
                         {c.name: c.type for c in t.columns}, rows, via=via,
                         query=root_query if name == self.root.qualified and via is None else "",
                         identity_always=any(c.identity == "a" for c in t.columns))

    def set_null_sets(self) -> list[BackupSet]:
        # a row that is also deleted comes back whole through the re-insert
        out = []
        for child, via, keys, cols, rows in self._nulls.values():
            kept = [v for rid, v in rows.items() if rid not in self.found]
            out.append(BackupSet(child.qualified, "set_null", keys, cols,
                                 {c.name: c.type for c in child.columns}, kept, via=via))
        return out
