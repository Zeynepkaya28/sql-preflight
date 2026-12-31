"""IDE mode: back up the rows a statement will change and generate an inverse script.

This is the ONLY component that reads row data from production (allowed by the project
rules for IDE mode). Safeguards:
* read-only connection; all backup queries run in one REPEATABLE READ READ ONLY
  transaction, so parent and cascaded child rows come from the same snapshot;
* a row limit (``max_rows``) per statement, all its backup queries together (cascade levels
  included) - beyond it the plan is refused;
* ``row_security = off``: a row-level security policy that would hide rows from the backup makes
  the query fail instead, and the plan is refused;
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
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

import psycopg
from pglast import ast, parse_sql
from pglast.stream import RawStream

from preflight.analyzers import functions as fn, rollback_order
from preflight.analyzers.changes import tables_changed
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.search_path import ScriptSearchPath, quoted, unsure_names
from preflight.common import Note, Severity
from preflight.metadata.models import Snapshot, Table
from preflight.parser.models import ParsedStatement, StatementCategory, TableRef, cut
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
    guard_columns: list[str] = field(default_factory=list)   # updated / set_null: columns protected by the guard
    via: str | None = None            # FK that causes this set (cascade)
    query: str = ""
    identity_always: bool = False
    # deleted: rows that reference each other in a cycle; one INSERT, not split into _CHUNK rows
    single_statement: bool = False
    # updated / set_null / relinked: UPDATE ONLY, so a row of an inheritance child with the same
    # key is not changed (a key is unique per table, not across the hierarchy). False for a
    # partitioned table, where ONLY would match no rows.
    only: bool = False
    # updated: the rows of each UPDATE, when a unique index needs them written back one after the other (rollback_order.py)
    steps: list[list[int]] | None = None


@dataclass
class RollbackPlan:
    statement_index: int
    statement_type: str
    line: int
    sql: str
    supported: bool
    sets: list[BackupSet] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    defer_constraints: bool = False   # the script needs SET CONSTRAINTS ALL DEFERRED
    defer_unique: list[str] = field(default_factory=list)    # so do these deferrable UNIQUE and EXCLUDE constraints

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
# ALTER TABLE subcommands that make a trigger fire
# per backup set kind: (event of the statement, event of the rollback script's restore)
_SET_EVENTS = {"deleted": ("DELETE", "INSERT"), "updated": ("UPDATE", "UPDATE"),
               "set_null": ("UPDATE", "UPDATE"), "relinked": ("DELETE", "UPDATE")}
_ENABLE_TRIGGER = frozenset({"AT_EnableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig",
                             "AT_EnableTrigAll", "AT_EnableTrigUser"})
# FK actions (ON DELETE CASCADE / SET NULL / SET DEFAULT) are carried out by internal triggers on the
# referenced table. DISABLE TRIGGER ALL turns them off too, DISABLE TRIGGER USER does not
# (https://www.postgresql.org/docs/18/sql-altertable.html, DISABLE/ENABLE TRIGGER). Measured on PG18:
# after DISABLE TRIGGER ALL on the parent, deleting a parent row leaves its ON DELETE CASCADE
# children in place.
_DISABLE_ALL = frozenset({"AT_DisableTrigAll"})
_ENABLE_ALL = frozenset({"AT_EnableTrigAll"})
_COLUMN_CHANGES = {"AT_AddColumn": "added", "AT_DropColumn": "dropped", "AT_AlterColumnType": "retyped"}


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


def _null_unsafe(table: Table, types) -> dict[str, str] | None:
    """Columns where inserting a NULL (besides NOT NULL) can make the INSERT fail -> what it breaks;
    None when the table's definitions are unknown. Measured on PostgreSQL 18:

    * a CHECK constraint that mentions the column (CHECK (fk IS NOT NULL ...) rejects NULL; the
      expression is not evaluated here, so every CHECK on the column counts);
    * a unique index with NULLS NOT DISTINCT on the column: two NULLs conflict
      (https://www.postgresql.org/docs/18/sql-createindex.html);
    * a unique index or an exclusion constraint whose expression or WHERE mentions the column:
      COALESCE(fk, 0) maps every NULL to the same value. An exclusion element that is the plain
      column does not conflict on NULL (the operator returns NULL, not true:
      https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-EXCLUDE);
    * a domain type with NOT NULL or a CHECK constraint.

    A plain unique index (NULLS DISTINCT) is no problem: NULLs never conflict there."""
    from preflight.analyzers.functions import column_refs

    out: dict[str, str] = {}

    def add(cols, what: str) -> None:
        for c in cols:
            out.setdefault(c, what)

    for con in table.constraints:
        if con.type not in {"c", "x"} or not con.enforced:
            continue
        if con.definition is None:
            return None
        try:
            node = parse_sql(f"ALTER TABLE x ADD CONSTRAINT y {con.definition}")[0].stmt
        except Exception:  # noqa: BLE001 - an unparsable definition: be safe
            return None
        add(column_refs(node), msg(f"{con.name} CHECK kısıtını", f"the CHECK constraint {con.name}") if con.type == "c"
            else msg(f"{con.name} exclusion kısıtını", f"the exclusion constraint {con.name}"))
    for idx in table.indexes:
        if not idx.is_unique:
            continue
        if idx.definition is None:
            return None
        try:
            node = parse_sql(idx.definition)[0].stmt
        except Exception:  # noqa: BLE001
            return None
        what = msg(f"{idx.name} unique indeksini", f"the unique index {idx.name}")
        if node.nulls_not_distinct:
            add([e.name for e in node.indexParams or () if e.name], what)
        add(column_refs(node.indexParams) | column_refs(node.whereClause), what)
    strict = {(t.schema, t.name) for t in types
              if t.kind == "domain" and (t.domain_not_null or t.domain_constraints)}
    names = {f"{s}.{n}" for s, n in strict} | {n for _, n in strict}
    for col in table.columns:
        if col.type.replace('"', "") in names:
            add([col.name], msg(f"{col.type} domain kısıtını", f"the constraint of the domain {col.type}"))
    return out


def _parse_rule(sql: str) -> tuple[TableRef, str, str, bool] | None:
    """(table, name, event, DO INSTEAD) of a CREATE RULE statement or pg_get_ruledef output."""
    try:
        node = parse_sql(sql)[0].stmt
    except Exception:  # noqa: BLE001 - unparsable: the caller treats the rule as unknown
        return None
    if not isinstance(node, ast.RuleStmt) or node.relation is None:
        return None
    event = getattr(node.event, "name", str(node.event)).removeprefix("CMD_")
    return (TableRef(node.relation.relname, node.relation.schemaname), node.rulename, event, bool(node.instead))


def _is_immutable(definition: str) -> bool:
    return fn.declared_volatility(definition) == "i"


class RollbackBuilder:
    def __init__(self, conn: psycopg.Connection, snapshot: Snapshot, resolver: Resolver,
                 max_rows: int = MAX_ROWS_DEFAULT) -> None:
        self.conn = conn
        self.snapshot = snapshot
        self.resolver = resolver
        self.max_rows = max_rows
        self._script_triggers: set[str] = set()   # tables that get a trigger created / enabled by the script
        self._script_rules: dict[str, list[tuple[str, str, bool | None]]] = {}   # table -> rules the script creates
        self._replaced: dict[str, int] = {}         # name -> the statement that drops or renames the table, or gives another one the name
        # (table, column) -> the statements that rename, drop or add the column or change its type
        self._columns: dict[tuple[str, str], list[tuple[int, str]]] = {}
        self._redefined: set[str] = set()         # functions created or replaced by the script
        # FK triggers that do not fire while the script runs. session_replication_role = replica
        # fires only REPLICA / ALWAYS triggers, never the FK ones
        # (https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-SESSION-REPLICATION-ROLE).
        # SET LOCAL ends with its transaction; COMMITs are not followed, the state ends only
        # with RESET / SET ... TO DEFAULT / origin / local (conservative).
        self._replica_from: int | None = None     # statement that set replica
        self._fk_off: dict[str, int] = {}         # table -> statement that ran DISABLE TRIGGER ALL on it
        self._fk_on: set[str] = set()             # tables the script ran ENABLE TRIGGER ALL on
        # session_replication_role given by ALTER DATABASE / ALTER ROLE ... SET: a session starts with
        # it (RESET and SET ... TO DEFAULT return to it). The tool cannot know which role runs the
        # migration, nor options a client passes (PGOPTIONS); the README says so.
        settings = getattr(snapshot, "replication_role_settings", None) or []
        self._db_replica = any(s.get("role") is None and str(s.get("value", "")).lower() == "replica"
                               for s in settings)
        self._role_replica = sorted({s["role"] for s in settings
                                     if s.get("role") and str(s.get("value", "")).lower() == "replica"})
        self._explicit_role = False   # the script set origin / local itself

    # ----------------------------------------------------------------- entry point

    def build(self, statements: list[ParsedStatement]) -> RollbackPackage:
        package = RollbackPackage(created_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                                  database=self.snapshot.server.database)
        self.conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        # with RLS on, rows a policy hides would be left out of the backup without an error
        # https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-ROW-SECURITY
        self.conn.execute("SET LOCAL row_security = off")
        written: dict[str, int] = {}   # table -> first earlier statement of the script that changes it
        path = ScriptSearchPath(self.resolver)
        previous: ParsedStatement | None = None
        try:
            for stmt in statements:
                if previous is not None:
                    path.follow(previous)
                previous = stmt
                if stmt.statement_type in {"SET", "RESET"}:
                    self._track_replication_role(stmt)
                    continue
                if stmt.category is StatementCategory.TRANSACTION:
                    continue
                # each statement in its own savepoint: a failed backup query must not abort the
                # transaction for the statements after it (all of them still read one snapshot)
                self.conn.execute("SAVEPOINT pf_stmt")
                try:
                    # the backup queries carry the statement's own text: its unqualified names must mean the same
                    # tables here as in the script and in the resolver, whatever this connection's search_path is
                    self.conn.execute(f"SET LOCAL search_path = {quoted(self.resolver.search_path)}")
                    plan = self._plan(stmt)
                finally:
                    self.conn.execute("ROLLBACK TO SAVEPOINT pf_stmt")
                    self.conn.execute("RELEASE SAVEPOINT pf_stmt")
                self._earlier_writes(plan, self._tables_read(stmt, plan), written)
                package.plans.append(plan)
                for table in self._tables_changed(stmt) | {s.table for s in plan.sets}:
                    written.setdefault(table, stmt.index)
                self._remember_definitions(stmt)
        finally:
            self.conn.execute("ROLLBACK")
        for plan in package.plans:      # the rollback script is run when the whole script has run
            later = sorted({s.table for s in plan.sets if self._replaced.get(s.table, 0) > plan.statement_index})
            if plan.supported and later:
                plan.notes.append(Note("ROLLBACK_TABLE_REPLACED", msg(
                    f"Betik daha sonra {', '.join(later)} tablosunu düşürüyor ya da adını değiştiriyor "
                    f"(#{self._replaced[later[0]]}); geri alma betiği eski ada yazar. Önce o ifadeyi geri alın.",
                    f"The script drops or renames {', '.join(later)} later (#{self._replaced[later[0]]}); the rollback script writes to the "
                    "old name. Undo that statement first."), Severity.WARNING))
            changed = self._changed_columns({(s.table, c) for s in plan.sets for c in s.columns}, after=plan.statement_index)
            if plan.supported and not later and changed:
                plan.notes.append(Note("ROLLBACK_COLUMN_CHANGED", msg(
                    f"Betik daha sonra {changed} kolonunu değiştiriyor (adını, tipini ya da kendisini); geri alma betiği kolonun bugünkü "
                    "hâline göre yazılmıştır. Önce o ifadeyi geri alın.",
                    f"The script changes the column {changed} later (its name, its type, or it drops it); the rollback script is written "
                    "for the column as it is today. Undo that statement first."), Severity.WARNING))
        package.notes.append(Note(
            "BACKUP_POINT_IN_TIME",
            msg("Yedek, betiğin oluşturulduğu andaki veriyi içerir. Yedek ile asıl ifadenin çalıştırılması arasında "
            "değişen satırlar yedekte yoktur; ifadeyi yedekten hemen sonra çalıştırın.", "The backup holds the data as of the moment the script was generated. Rows that change between the "
"backup and running the statement are not in it; run the statement right after the backup."), Severity.WARNING))
        package.script = render_script(package)
        return package

    def _track_replication_role(self, stmt: ParsedStatement) -> None:
        ddl = stmt.ddl
        if ddl is None:
            return
        name = (ddl.object_name or "").lower()
        if stmt.statement_type == "RESET":
            if name in {"", "all", "session_replication_role"}:   # RESET ALL has no name
                self._replica_from = None
                self._explicit_role = False   # back to the role / database default
            return
        if name != "session_replication_role":
            return
        value = ddl.options.get("value")
        value = value.strip().strip("'\"").lower() if value is not None else None
        if value == "replica":
            if self._replica_from is None:
                self._replica_from = stmt.index
        elif value in {None, "origin", "local"}:    # None: SET ... TO DEFAULT
            # SET LOCAL lasts until the end of the transaction (and does nothing outside one); the
            # statements after its COMMIT run with the session / role / database value again. The
            # script's transaction boundaries are not tracked, so SET LOCAL never turns replica off
            # (https://www.postgresql.org/docs/18/sql-set.html)
            if ddl.options.get("local"):
                return
            self._replica_from = None
            self._explicit_role = value is not None

    def _fk_triggers_off(self, parent: Table, fk) -> str | None:
        """Why the FK's ON DELETE action may not run when the statement runs, or None."""
        if self._replica_from is not None:
            return msg(f"#{self._replica_from} SET session_replication_role = replica",
                       f"#{self._replica_from} SET session_replication_role = replica")
        if parent.qualified in self._fk_off:
            i = self._fk_off[parent.qualified]
            return msg(f"#{i} ALTER TABLE {parent.qualified} DISABLE TRIGGER ALL",
                       f"#{i} ALTER TABLE {parent.qualified} DISABLE TRIGGER ALL")
        if self._db_replica and not self._explicit_role:
            return msg("veritabanı için ALTER DATABASE ... SET session_replication_role = replica verilmiş; "
                       "her oturum replica modunda başlar",
                       "ALTER DATABASE ... SET session_replication_role = replica is set for the database; every "
                       "session starts in replica mode")
        if getattr(fk, "delete_trigger_enabled", None) is False and parent.qualified not in self._fk_on:
            return msg(f"{parent.qualified} üzerindeki FK trigger'ı canlıda kapalı (DISABLE TRIGGER ALL)",
                       f"the FK trigger on {parent.qualified} is disabled in the live database (DISABLE TRIGGER ALL)")
        return None

    def _remember_definitions(self, stmt: ParsedStatement) -> None:
        """Triggers and functions the script itself creates: the snapshot does not know them.
        A trigger created or enabled (ENABLE [ALWAYS | REPLICA] TRIGGER, ALL, USER) by an earlier
        statement fires during the later statements and during the rollback script."""
        ddl = stmt.ddl
        for name in self._names_changed(stmt):
            self._replaced.setdefault(name, stmt.index)
        if ddl is not None and ddl.target_table is not None:
            table = self.resolver.qualified(ddl.target_table)
            named = [(ddl.options["subname"], "renamed"), (ddl.options["new_name"], "renamed")] if ddl.object_type == "COLUMN" \
                and ddl.operation.endswith(" RENAME") else [(s.target, _COLUMN_CHANGES[s.raw_type]) for s in ddl.subcommands
                                                            if s.raw_type in _COLUMN_CHANGES]
            for column, how in named:
                self._columns.setdefault((table, column), []).append((stmt.index, how))
        if ddl is not None and ddl.target_table is not None and (
                ddl.operation == "CREATE TRIGGER" or any(s.raw_type in _ENABLE_TRIGGER for s in ddl.subcommands)):
            self._script_triggers.add(self.resolver.qualified(ddl.target_table))
        if ddl is not None and ddl.target_table is not None:
            target = self.resolver.qualified(ddl.target_table)
            for s in ddl.subcommands:
                # DISABLE TRIGGER "RI_ConstraintTrigger_..." names an FK trigger itself (superuser)
                if s.raw_type in _DISABLE_ALL or (
                        s.raw_type == "AT_DisableTrig" and (s.target or "").startswith("RI_ConstraintTrigger")):
                    self._fk_off[target] = stmt.index
                    self._fk_on.discard(target)
                elif s.raw_type in _ENABLE_ALL:
                    self._fk_off.pop(target, None)
                    self._fk_on.add(target)
        if stmt.statement_type in {"CREATE FUNCTION", "CREATE PROCEDURE"}:
            name = fn.created_function(stmt.sql)
            if name:
                self._redefined.add(fn.split_name(name)[1])
        if stmt.statement_type == "RULE":
            rule = _parse_rule(stmt.sql)
            if rule is not None:
                ref, name, event, instead = rule
                self._script_rules.setdefault(self.resolver.qualified(ref), []).append((name, event, instead))

    def _names_changed(self, stmt: ParsedStatement) -> list[str]:
        """The names of tables that stand for another table, or for none, after the statement."""
        ddl, r = stmt.ddl, self.resolver
        if ddl is None:
            return []
        if ddl.operation == "DROP TABLE":
            return [r.qualified(ref) for ref in stmt.tables_written]
        if ddl.object_type == "SCHEMA" and ddl.operation.endswith(" RENAME"):
            node = parse_sql(stmt.sql)[0].stmt
            inside = [t for t in r.snapshot.tables if t.schema in {node.subname, node.newname}]
            return [n for t in inside for n in (f"{node.subname}.{t.name}", f"{node.newname}.{t.name}")]
        if ddl.target_table is None or ddl.object_type not in {"TABLE", None} and not ddl.operation.endswith(" SET SCHEMA"):
            return []
        old = r.qualified(ddl.target_table)
        schema, _, bare = cut(old)
        if ddl.operation.endswith(" SET SCHEMA"):
            return [old, f"{ddl.options['new_schema']}.{bare}"]
        return [old, f"{schema}.{ddl.options['new_name']}"] if ddl.operation.endswith(" RENAME") else []

    def _rules(self, qualified: str) -> list[tuple[str, str, bool | None]]:
        """(name, event, instead) of the non-SELECT rules on the table, the snapshot's and those the
        script creates; instead is None when the definition is unknown (table locked during the
        snapshot)."""
        table = self.resolver.table(qualified)
        out: list[tuple[str, str, bool | None]] = []
        for r in table.rules if table is not None else ():
            event = (r.event or "").upper()
            if event == "SELECT":
                continue
            parsed = _parse_rule(r.definition) if r.definition else None
            out.append((r.name, event, parsed[3] if parsed else None))
        return out + [r for r in self._script_rules.get(qualified, []) if r[1] != "SELECT"]

    def _rule_problems(self, plan: RollbackPlan) -> tuple[list[str], list[str]]:
        """(INSTEAD, ALSO) rules that fire on the statement or on the rollback script's restore of
        one of the backed-up tables, as "table.rule (EVENT)". A rule rewrites the statement it fires
        on: DO INSTEAD replaces it, so the rows the backup holds are not what the statement changes
        and the rollback's own INSERT / UPDATE does something else (measured on PostgreSQL 18;
        https://www.postgresql.org/docs/18/rules-update.html). DO ALSO adds a statement whose writes
        are not rolled back. A rule whose definition is unknown counts as INSTEAD."""
        instead: list[str] = []
        also: list[str] = []
        for s in plan.sets:
            events = _SET_EVENTS[s.kind]
            for name, event, is_instead in self._rules(s.table):
                if event in events:
                    (also if is_instead is False else instead).append(f"{s.table}.{name} ({event})")
        return list(dict.fromkeys(instead)), list(dict.fromkeys(also))

    def _instead_rules(self, qualified: str, events: tuple[str, ...]) -> list[str]:
        """DO INSTEAD rules (or rules of unknown definition) on the table for these events, as
        "table.rule (EVENT)". Checked before the backup queries run, so a plan that will be refused
        reads no rows from production; ``_rule_problems`` checks the finished plan again."""
        return [f"{qualified}.{name} ({event})" for name, event, is_instead in self._rules(qualified)
                if event in events and is_instead is not False]

    @staticmethod
    def _instead_refusal(rules: list[str]) -> _Refusal:
        return _Refusal("ROLLBACK_RULE_INSTEAD", msg(
            f"Yedeklenen tablolarda ifadeyi ya da geri alma betiğinin INSERT / UPDATE'ini yeniden yazan "
            f"DO INSTEAD rule var (ya da rule tanımı bilinmiyor): {', '.join(rules)}. Yedek, ifadenin "
            "gerçekte değiştireceği satırları göstermez ve geri alma betiği başka bir şey yapar; değişiklikten "
            "önce tabloları pg_dump ile yedekleyin.",
            f"The backed-up tables have DO INSTEAD rules that rewrite the statement or the rollback script's "
            f"INSERT / UPDATE (or the rule's definition is unknown): {', '.join(rules)}. The backup does "
            "not show the rows the statement really changes, and the rollback script would do something else; "
            "back up the tables with pg_dump before the change."))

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
        schema = resolver.schema_of(rv.relname, lambda n: resolver.table(n) is not None or n in views)
        return f"{schema}.{rv.relname}" if schema is not None else resolver.qualified(TableRef(rv.relname, None))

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
        if not hasattr(self, "_vol_index"):
            self._vol_index = fn.volatility_index(self.snapshot)
        return self._vol_index

    def _search_path(self) -> list[str]:
        return fn.search_path(self.resolver)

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
        index = self._volatility_index()
        if index is not None:
            hit = fn.lookup(index, self._search_path(), schema, name, nargs)
            if hit is None or hit[1] not in labels:
                return None
            sch, v = hit
            changing = v == "v" or sch != "pg_catalog" or not _session_stable(name)
            return f"{sch}.{name}() ({labels[v]})", changing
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

    def _changed_columns(self, columns: Iterable[tuple[str, str]], after: int = 0) -> str:
        """Those of the (table, column) that a statement of the script changes; not the ones that it only adds."""
        return ", ".join(f"{t}.{c} (#{hits[0]})" for t, c in sorted(columns)
                         if (hits := [i for i, how in self._columns.get((t, c), ()) if i > after and how != "added"]))

    def _columns_named(self, node: Any, tables: set[str]) -> set[tuple[str, str]]:
        """The columns that an UPDATE or DELETE can mean, in every table it touches."""
        names = fn.column_refs(node) | {t.name for t in getattr(node, "targetList", None) or ()}
        return {(t, c) for t, c in self._columns if t in tables and c in names}

    # ----------------------------------------------------------------- one statement

    def _plan(self, stmt: ParsedStatement) -> RollbackPlan:
        plan = RollbackPlan(stmt.index, stmt.statement_type, stmt.line, stmt.sql, supported=False)
        self._rows_read = 0   # --max-rows counts every backup query of the statement together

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

        unsure = unsure_names(stmt, self.resolver)
        if unsure is not None:
            return refuse("ROLLBACK_SEARCH_PATH", msg(
                f"{unsure}. Yanlış tablo yedeklenebileceği için betik üretilmedi; tabloyu şema adıyla yazın.",
                f"{unsure}. No script was generated, because the wrong table could be backed up; write the table with "
                "its schema."))
        touched = self._tables_changed(stmt) | {self.resolver.qualified(t) for t in stmt.tables_read}
        if other := sorted(t for t in touched if t in self._replaced):
            return refuse("ROLLBACK_TABLE_REPLACED", msg(
                f"{other[0]} betikte daha önce düşürülüyor ya da ad değiştiriyor (#{self._replaced[other[0]]}); canlıda bu adla başka bir "
                "tablo olabilir. Yanlış tablo yedeklenebileceği için betik üretilmedi; önce o ifadeyi, sonra bunu ayrı ayrı çalıştırın.",
                f"The script drops or renames {other[0]} earlier (#{self._replaced[other[0]]}); production may have another table of that "
                "name. No script was generated, because the wrong table could be backed up; run that statement first, and this one "
                "separately."))
        node = parse_sql(stmt.sql)[0].stmt

        def refuse_columns(changed: str) -> RollbackPlan:
            return refuse("ROLLBACK_COLUMN_CHANGED", msg(
                f"Betik {changed} kolonunu daha önce değiştiriyor (adını, tipini ya da kendisini); canlıda bu adla başka bir kolon "
                "olabilir ya da hiç olmayabilir. Yanlış değerler yedeklenebileceği için betik üretilmedi; önce o ifadeyi, sonra bunu ayrı "
                "ayrı çalıştırın.",
                f"The script changes the column {changed} earlier (its name, its type, or it drops it); production may have another "
                "column of that name, or none. No script was generated, because the wrong values could be backed up; run that statement "
                "first, and this one separately."))

        if changed := self._changed_columns(self._columns_named(node, touched)):
            return refuse_columns(changed)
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
        if missing := [t.name for t in (node.targetList if isinstance(node, ast.UpdateStmt) else None) or ()
                       if isinstance(t, ast.ResTarget) and t.name not in types]:
            return refuse("ROLLBACK_COLUMN_UNKNOWN", msg(
                f"{table.qualified} tablosunda {', '.join(missing)} kolonu canlıda yok (betik onu daha önce ekliyor ya da ad yanlış); "
                "yedeklenecek eski değeri de yok. Kolonu ekleyen ifadeyi geri almak yeterliyse bu ifade için ayrıca bir şey gerekmez.",
                f"Production has no column {', '.join(missing)} in {table.qualified} (the script adds it earlier, or the name is "
                "wrong), so there is no old value to back up. If undoing the statement that adds the column is enough, nothing more is "
                "needed for this one."))

        # Without ONLY, DELETE / UPDATE on a regular table also changes the rows of its inheritance
        # children (CREATE TABLE ... INHERITS). Their rows would be backed up as the parent's, with
        # the parent's columns only, and put back into the parent; refused before reading rows.
        # A partitioned table is fine: an INSERT into it is routed to the right partition.
        # https://www.postgresql.org/docs/18/ddl-inherit.html
        if table.kind == "r" and node.relation.inh is not False and self._has_children(table):
            return refuse("ROLLBACK_INHERITANCE", msg(
                f"{table.qualified} tablosunun kalıtım (INHERITS) alt tabloları var ve ifade ONLY olmadan yazılmış: "
                "alt tabloların satırları da değişir. Yedek bu satırları ana tabloya geri ekler ve alt tablolara "
                f"özgü kolonları kaybeder. İfadeyi 'ONLY {table.qualified}' ile yazıp alt tabloları ayrı ayrı "
                "işleyin ya da değişiklikten önce tabloları pg_dump ile yedekleyin.",
                f"{table.qualified} has inheritance (INHERITS) children and the statement is written without "
                "ONLY: the children's rows change too. The backup would put those rows back into the parent and "
                f"lose the children's own columns. Write the statement with 'ONLY {table.qualified}' and handle "
                "the children one by one, or back up the tables with pg_dump before the change."))

        # a DO INSTEAD rule on the target refuses the plan: decide it before reading any rows
        root_rules = self._instead_rules(
            table.qualified, _SET_EVENTS["deleted" if isinstance(node, ast.DeleteStmt) else "updated"])
        if root_rules:
            exc = self._instead_refusal(root_rules)
            return refuse(exc.code, exc.message)

        try:
            if isinstance(node, ast.DeleteStmt):
                self._delete(plan, table, keys, ref, from_sql, where_sql, with_sql, types)
            else:
                self._update(plan, node, table, keys, ref, from_sql, where_sql, with_sql, types)
        except _Refusal as exc:
            plan.sets.clear()
            plan.defer_constraints = False
            return refuse(exc.code, exc.message)
        except RollbackError as exc:
            plan.sets.clear()
            return refuse("ROLLBACK_TOO_LARGE", str(exc))
        except psycopg.Error as exc:
            plan.sets.clear()
            if getattr(exc, "sqlstate", None) == "42501" and "row-level security" in str(exc):
                return refuse("ROLLBACK_RLS", msg(
                    f"Yedek sorgusu bir row-level security politikasına takıldı: {str(exc).splitlines()[0]}. "
                    "Okuyan rol tablonun sahibi değil ve BYPASSRLS yetkisi yok; politikanın gizlediği satırlar "
                    "yedeğe girmezdi. Betik üretilmedi; BYPASSRLS yetkisi olan bir rolle tekrar deneyin ya da "
                    "değişiklikten önce tabloyu pg_dump ile yedekleyin.",
                    f"The backup query hit a row-level security policy: {str(exc).splitlines()[0]}. The reading "
                    "role is not the table owner and has no BYPASSRLS; rows the policy hides would be missing "
                    "from the backup. No script was generated; try again with a role that has BYPASSRLS, or "
                    "back up the table with pg_dump before the change."))
            return refuse("ROLLBACK_QUERY_FAILED", msg(f"Yedek sorgusu çalışmadı: {str(exc).splitlines()[0]}", f"The backup query failed: {str(exc).splitlines()[0]}"))

        if changed := self._changed_columns({(s.table, c) for s in plan.sets for c in s.columns}):
            plan.sets.clear()
            plan.defer_constraints, plan.defer_unique = False, []
            return refuse_columns(changed)
        instead_rules, also_rules = self._rule_problems(plan)
        if instead_rules:
            plan.sets.clear()
            plan.defer_constraints = False
            exc = self._instead_refusal(instead_rules)
            return refuse(exc.code, exc.message)
        plan.supported = True
        if also_rules:
            plan.notes.append(Note(
                "ROLLBACK_RULE_SIDE_EFFECTS",
                msg(f"{', '.join(also_rules)} rule'u ifadeye ek bir ifade ekliyor; onun yazdıkları yedekte yoktur ve "
                    "geri alınmaz. Geri alma betiği çalışırken aynı rule tekrar çalışır.",
                    f"The rule(s) {', '.join(also_rules)} add a statement to the statement; what it writes is not in "
                    "the backup and is not rolled back. The same rule runs again while the rollback script runs."),
                Severity.WARNING))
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
        if self._role_replica and not self._explicit_role and any(s.via for s in plan.sets):
            roles = ", ".join(self._role_replica)
            plan.notes.append(Note(
                "ROLLBACK_REPLICA_ROLE_SETTING",
                msg(f"Şu roller için ALTER ROLE ... SET session_replication_role = replica verilmiş: {roles}. "
                    "Betik bu rollerden biriyle çalışırsa FK cascade / SET NULL eylemleri çalışmaz ve bu geri "
                    "alma betiği yanlış olur. Betiğin başına SET session_replication_role = origin yazın ya da "
                    "başka bir rolle çalıştırın.",
                    f"ALTER ROLE ... SET session_replication_role = replica is set for these roles: {roles}. If "
                    "the script runs as one of them, the FK cascade / SET NULL actions do not fire and this "
                    "rollback script is wrong. Put SET session_replication_role = origin at the top of the "
                    "script, or run it as another role."),
                Severity.WARNING))
        trigger_tables = sorted({s.table for s in plan.sets
                                 if self._has_side_effect_triggers(s.table, s.kind) or s.table in self._script_triggers})
        if trigger_tables:
            plan.notes.append(Note(
                "ROLLBACK_TRIGGER_SIDE_EFFECTS",
                msg(f"{', '.join(trigger_tables)} üzerindeki trigger'ların yan etkileri (ör. audit kayıtları) geri "
                "alınmaz; geri alma betiği çalışırken aynı trigger'lar tekrar tetiklenir.", f"Side effects of the triggers on {', '.join(trigger_tables)} (e.g. audit rows) are not "
"rolled back; the same triggers fire again while the rollback script runs."), Severity.WARNING))
        calls = fn.writing_calls(stmt.functions_called, self.snapshot, self._search_path(), self._redefined)
        if calls:
            plan.notes.append(Note(
                "ROLLBACK_FUNCTION_SIDE_EFFECTS",
                msg(f"İfade şu fonksiyonları çağırıyor: {', '.join(calls)}. VOLATILE (ya da volatility'si bilinmeyen) "
                    "bir fonksiyon başka tablolara yazabilir; o yazmalar yedekte yoktur ve bu betikle geri alınmaz.",
                    f"The statement calls these functions: {', '.join(calls)}. A VOLATILE function (or one whose "
                    "volatility is unknown) can write to other tables; those writes are not in the backup and this "
                    "script does not roll them back."),
                Severity.WARNING))
        return plan

    def _has_children(self, table: Table) -> bool:
        """Whether the table has inheritance children: the snapshot (tables of other schemas may
        be missing there), then production's catalog (pg_inherits; no row data)."""
        if any(t.parent == table.qualified for t in self.resolver.snapshot.tables):
            return True
        row = self.conn.execute("SELECT EXISTS (SELECT 1 FROM pg_inherits WHERE inhparent = to_regclass(%s))",
                                (f"{qi(table.schema)}.{qi(table.name)}",)).fetchone()
        return bool(row and row[0])

    def _fetch(self, sql: str, known: Collection[RowId] = frozenset()) -> list[list[str | None]]:
        """Rows of ``sql``, counted against --max-rows. ``known``: (tableoid, ctid) of rows already
        backed up; the query's first two columns are a row's (tableoid, ctid). A known row reached
        again (a second FK, a diamond, a cycle) is not counted twice. The LIMIT leaves room for every
        known row, so a cut-off result still has more than ``left`` new rows and is refused."""
        left = max(self.max_rows - getattr(self, "_rows_read", 0), 0)
        rows = self.conn.execute(f"{sql} LIMIT {left + len(known) + 1}").fetchall()
        new = sum(1 for r in rows if (r[0], r[1]) not in known) if known else len(rows)
        self._rows_read = getattr(self, "_rows_read", 0) + new
        if new > left:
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
            walk.add((r[0], r[1]), table, r[2:], None)
        self._cascade(plan, walk)
        plan.sets.extend(self._insert_sets(plan, walk, query))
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
                    off = self._fk_triggers_off(parent, fk)
                    if off:
                        raise _Refusal("ROLLBACK_FK_TRIGGERS_OFF", msg(
                            f"{_fk_label(fk)} (ON DELETE {fk.on_delete}) eylemini yapan FK trigger'ı ifade "
                            f"çalışırken çalışmayabilir: {off}. Alt satırlar değişmeden kalır ama yedekte "
                            "değişmiş görünür; geri alma betiği anahtar çakışmasıyla durur ya da satırları "
                            "çoğaltır. Betik üretilmedi; değişiklikten önce tabloları pg_dump ile yedekleyin.",
                            f"The FK trigger that carries out {_fk_label(fk)} (ON DELETE {fk.on_delete}) may not "
                            f"fire when the statement runs: {off}. The child rows stay as they are but the backup "
                            "shows them changed; the rollback script would stop on a key conflict or duplicate "
                            "rows. No script was generated; back up the tables with pg_dump before the change."))
                    child = self.resolver.table(TableRef(fk.table, fk.schema))
                    if child is None:
                        continue
                    # a DO INSTEAD rule on the child refuses the plan: decide it before reading its rows
                    child_rules = self._instead_rules(
                        child.qualified, _SET_EVENTS["deleted" if fk.on_delete == "CASCADE" else "set_null"])
                    if child_rules:
                        raise self._instead_refusal(child_rules)
                    join = _join(child, parent, fk, ids)
                    via = f"{fk.name} (ON DELETE {fk.on_delete})"
                    if depth == MAX_CASCADE_DEPTH:
                        rows = self._fetch(f"SELECT c.tableoid::text, c.ctid::text {join}", known=walk.found)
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
                            f"SELECT c.tableoid::text, c.ctid::text, "
                            f"{', '.join(f'c.{qi(c)}::text' for c in cols)} {join}", known=walk.found)
                        walk.visit(child)
                        for r in rows:
                            walk.add((r[0], r[1]), child, r[2:], via)
                        continue
                    keys = _key_columns(child)
                    if keys is None:
                        note = Note("ROLLBACK_NO_KEY", msg(
                            f"{child.qualified} ({via}) anahtarsız; SET NULL geri alınamaz.",
                            f"{child.qualified} ({via}) has no key; SET NULL cannot be rolled back."), Severity.WARNING)
                        if note not in plan.notes:
                            plan.notes.append(note)
                        continue
                    # ON DELETE SET NULL (col, ...) changes only those columns (PG15+)
                    changed = [c for c in _delete_set_columns(fk) if c not in keys]
                    cols = keys + changed
                    guard, new_values, unguarded = self._set_null_guard(child, fk, changed)
                    if unguarded:
                        note = Note("ROLLBACK_PARTIAL_GUARD", msg(
                            f"{child.qualified} ({via}): {', '.join(unguarded)} kolon(lar)ının varsayılan değeri "
                            "önceden hesaplanamıyor (fonksiyon / alt sorgu); geri alma bu kolonlarda sonradan "
                            "başkasının yaptığı değişikliklerin üzerine yazabilir.",
                            f"{child.qualified} ({via}): the default of column(s) {', '.join(unguarded)} cannot be "
                            "computed in advance (function / subquery); the rollback may overwrite later changes "
                            "others make to these columns."), Severity.WARNING)
                        if note not in plan.notes:
                            plan.notes.append(note)
                    rows = self._fetch(f"SELECT c.tableoid::text, c.ctid::text, "
                                       f"{', '.join([f'c.{qi(c)}::text' for c in cols] + new_values)} {join}",
                                       known=walk.found)
                    walk.set_null(child, fk.name, via, keys, cols, rows, guard)
            frontier = walk.take_new()

    def _set_null_guard(self, child: Table, fk, changed: list[str]) -> tuple[list[str], list[str], list[str]]:
        """(guarded columns, SELECT expressions of the value the FK action writes to each of them,
        unguarded columns). SET NULL writes NULL. SET DEFAULT writes the column default (NULL if
        there is none); a default with a function call or a subquery (now(), nextval()) cannot be
        computed in advance and is not guarded, nor is one whose text is unknown."""
        if fk.on_delete == "SET NULL":
            return changed, ["NULL::text"] * len(changed), []
        columns = {c.name: c for c in child.columns}
        guard, values, unguarded = [], [], []
        for name in changed:
            col = columns.get(name)
            if col is None:
                unguarded.append(name)
                continue
            if not col.has_default and col.default is None:
                guard.append(name)
                values.append("NULL::text")
                continue
            try:
                expr = parse_sql(f"SELECT {col.default}")[0].stmt.targetList[0].val if col.default else None
            except Exception:   # noqa: BLE001 - an unparsable default is not guarded
                expr = None
            if expr is None or not _deterministic(expr):
                unguarded.append(name)
                continue
            guard.append(name)
            values.append(f"({col.default})::{col.type}::text")
        return guard, values, unguarded

    def _fk_edges(self, walk: "_Walk") -> list[tuple[RowId, RowId, Any]]:
        """(row, referenced row, FK) for every enforced FK between two rows the DELETE removes,
        cascade or not: the re-insert has to put the referenced row first. NOT ENFORCED FKs are
        never checked (https://www.postgresql.org/docs/18/sql-createtable.html) and add nothing."""
        groups = walk.by_table()
        edges = []
        for name, ids in groups.items():
            child = walk.tables[name]
            for fk in self.resolver.foreign_keys_from(child):
                if not fk.enforced:
                    continue
                parent = self.resolver.table(TableRef(fk.ref_table, fk.ref_schema))
                if parent is None or parent.qualified not in groups:
                    continue
                rows = self.conn.execute(
                    f"SELECT c.tableoid::text, c.ctid::text, p.tableoid::text, p.ctid::text "
                    f"{_join(child, parent, fk, groups[parent.qualified])} AND {_ids('c', ids)}").fetchall()
                for r in rows:
                    a, b = (r[0], r[1]), (r[2], r[3])
                    if a != b:   # a row that references itself is checked after its own INSERT
                        edges.append((a, b, fk))
        return edges

    def _insert_sets(self, plan, walk: "_Walk", root_query: str) -> list[BackupSet]:
        """The deleted rows as INSERT sets in an order no FK check fails on.

        FK checks run at the end of each statement (DEFERRABLE INITIALLY DEFERRED ones at COMMIT),
        not per row, so rows that reference each other only need to be in the same statement, or
        to have their check deferred. Rows are layered parents first (Kahn's algorithm). A cycle
        within one table is written as one INSERT. A cycle across tables is broken by deferring its
        DEFERRABLE FKs (SET CONSTRAINTS ALL DEFERRED), then by inserting the remaining FK columns as
        NULL and writing them back with an UPDATE after every insert; if a column is NOT NULL the
        statement is not rolled back at all instead of producing a script that fails."""
        edges = self._fk_edges(walk)
        nodes = list(walk.found)
        order = {rid: i for i, rid in enumerate(nodes)}
        table_of = {rid: f.table for rid, f in walk.found.items()}

        def adjacency(idx):
            adj: dict[RowId, list[RowId]] = {}
            for i in idx:
                adj.setdefault(edges[i][0], []).append(edges[i][1])
            return adj

        removed: set[int] = set()
        nulled: dict[RowId, list] = {}
        deferred, one_insert, relinked, unsolved = [], [], [], []
        for comp in _sccs(nodes, adjacency(range(len(edges)))):
            if len(comp) < 2:
                continue
            members = set(comp)
            inner = [i for i, (a, b, _) in enumerate(edges) if a in members and b in members]
            if len({table_of[r] for r in comp}) == 1:
                one_insert += [edges[i][2] for i in inner]
                continue
            for i in inner:
                if edges[i][2].deferrable:
                    removed.add(i)
                    deferred.append(edges[i][2])
            rest = [i for i in inner if i not in removed]
            for sub in _sccs(comp, adjacency(rest)):
                if len(sub) < 2 or len({table_of[r] for r in sub}) == 1:
                    one_insert += [edges[i][2] for i in rest if edges[i][0] in sub and edges[i][1] in sub]
                    continue
                members = set(sub)
                cross = [i for i in rest if edges[i][0] in members and edges[i][1] in members
                         and table_of[edges[i][0]] != table_of[edges[i][1]]]
                blockers = {i: self._relink_blocker(walk.tables[table_of[edges[i][0]]], edges[i][2]) for i in cross}
                breakable = [i for i in cross if blockers[i] is None]
                left = [i for i in rest if edges[i][0] in members and edges[i][1] in members and i not in breakable]
                if any(len({table_of[r] for r in s}) > 1 for s in _sccs(sub, adjacency(left)) if len(s) > 1):
                    unsolved += [(edges[i][2], blockers[i]) for i in cross if i not in breakable]
                    continue
                for i in breakable:
                    removed.add(i)
                    nulled.setdefault(edges[i][0], []).append(edges[i][2])
                    relinked.append(edges[i][2])

        def labels(fks) -> str:
            return ", ".join(dict.fromkeys(_fk_label(fk) for fk in fks))

        if unsolved:
            reasons = "; ".join(dict.fromkeys(f"{_fk_label(fk)}: {why}" for fk, why in unsolved))
            raise _Refusal("ROLLBACK_CASCADE_CYCLE", msg(
                f"Silinen satırlar tablolar arası FK döngüsüyle birbirine bağlı ve döngü kırılamıyor. Ertelenemeyen "
                f"(NOT DEFERRABLE) FK'ler geçici NULL ile de çözülemiyor: {reasons}. Bu satırlar hiçbir sırayla kısıt "
                "kontrolüne takılmadan geri eklenemez; değişiklikten önce tabloları pg_dump ile yedekleyin.",
                f"The deleted rows reference each other in an FK cycle across tables that cannot be broken. The FKs "
                f"that are not DEFERRABLE cannot be broken with a temporary NULL either: {reasons}. No order "
                "re-inserts these rows without failing a constraint check; back up the tables with pg_dump before "
                "the change."))
        if any(not fk.initially_deferred for fk in deferred):
            plan.defer_constraints = True
        if deferred:
            how = (msg(" (betikte SET CONSTRAINTS ALL DEFERRED ile)", " (by SET CONSTRAINTS ALL DEFERRED in the script)")
                   if plan.defer_constraints else msg(" (INITIALLY DEFERRED)", " (INITIALLY DEFERRED)"))
            plan.notes.append(Note("ROLLBACK_FK_DEFERRED", msg(
                f"Silinen satırlar FK döngüsüyle birbirine bağlı; döngüdeki ertelenebilir FK'ler ({labels(deferred)}) "
                f"COMMIT'te kontrol ediliyor{how}.",
                f"The deleted rows reference each other in an FK cycle; the deferrable FKs in it ({labels(deferred)}) "
                f"are checked at COMMIT{how}."), Severity.INFO))
        if relinked:
            plan.notes.append(Note("ROLLBACK_FK_RELINKED", msg(
                f"Tablolar arası FK döngüsü: {labels(relinked)} kolonları önce NULL olarak ekleniyor ve bütün "
                "eklemelerden sonra bir UPDATE ile gerçek değerine getiriliyor.",
                f"FK cycle across tables: the columns of {labels(relinked)} are inserted as NULL first and set to "
                "their real values with an UPDATE after every insert."), Severity.INFO))
        if one_insert:
            plan.notes.append(Note("ROLLBACK_FK_ONE_STATEMENT", msg(
                f"Aynı tablodaki satırlar FK ile döngüsel bağlı ({labels(one_insert)}); FK kontrolü ifadenin sonunda "
                "yapıldığı için bu satırlar bölünmeden tek INSERT ile ekleniyor.",
                f"Rows of one table reference each other in a cycle ({labels(one_insert)}); the FK check runs at the "
                "end of the statement, so these rows are inserted by a single, unsplit INSERT."), Severity.INFO))

        # what is left is a DAG of single rows and single-table cycles: layer it
        units = _sccs(nodes, adjacency(i for i in range(len(edges)) if i not in removed))
        unit_of = {rid: u for u, comp in enumerate(units) for rid in comp}
        key = [min(order[r] for r in comp) for comp in units]
        parents: dict[int, set[int]] = {u: set() for u in range(len(units))}
        for i, (a, b, _) in enumerate(edges):
            if i not in removed and unit_of[a] != unit_of[b]:
                parents[unit_of[a]].add(unit_of[b])
        children: dict[int, list[int]] = {}
        for u, ps in parents.items():
            for p in ps:
                children.setdefault(p, []).append(u)
        waiting = {u: len(ps) for u, ps in parents.items()}
        layer = sorted((u for u in waiting if waiting[u] == 0), key=key.__getitem__)
        sets: list[BackupSet] = []
        filled: set[str] = set()
        while layer:
            groups: dict[str, tuple[list[RowId], bool]] = {}
            for u in layer:
                rows, single = groups.get(table_of[units[u][0]], ([], False))
                rows += sorted(units[u], key=order.__getitem__)
                groups[table_of[units[u][0]]] = (rows, single or len(units[u]) > 1)
            for name, (ids, single) in groups.items():
                sets.append(self._insert_set(walk, name, ids, nulled, root_query, single))
                filled.add(name)
            nxt = []
            for u in layer:
                for c in children.get(u, ()):
                    waiting[c] -= 1
                    if waiting[c] == 0:
                        nxt.append(c)
            layer = sorted(nxt, key=key.__getitem__)

        if walk.root.qualified not in filled:
            sets.insert(0, self._insert_set(walk, walk.root.qualified, [], nulled, root_query, False))
        # tables the cascade looked at and found nothing to delete in: still listed in the script
        sets += [self._insert_set(walk, name, [], nulled, root_query, False) for name in walk.tables
                 if name not in filled and name != walk.root.qualified]
        sets += self._relink_sets(walk, nulled)
        return sets

    def _relink_blocker(self, child: Table, fk) -> str | None:
        """Why the FK's columns cannot be inserted as NULL and written back by key later, or None
        when they can."""
        cols = {c.name: c for c in child.columns}
        writable = set(_writable_columns(child))
        keys = _key_columns(child)
        if keys is None:
            return msg(f"{child.qualified} tablosunun anahtarı yok", f"{child.qualified} has no key")
        for c in fk.columns:
            if c not in cols or c not in writable:
                return msg(f"{c} kolonu yazılamıyor", f"column {c} cannot be written")
            if cols[c].not_null:
                return msg(f"{c} kolonu NOT NULL", f"column {c} is NOT NULL")
            if c in keys:
                return msg(f"{c} anahtar kolonu", f"column {c} is a key column")
        unsafe = _null_unsafe(child, getattr(self.snapshot, "types", None) or [])
        hit = [(c, unsafe[c]) for c in fk.columns if c in unsafe] if unsafe is not None else None
        if hit is None:
            return msg(f"{child.qualified} tablosunun kısıt / indeks tanımları snapshot'ta yok (tablo kilitliydi); "
                       "geçici NULL'un bir kısıtı bozup bozmayacağı bilinemiyor",
                       f"the constraint / index definitions of {child.qualified} are not in the snapshot (the table "
                       "was locked); whether a temporary NULL breaks a constraint is unknown")
        if hit:
            c, what = hit[0]
            return msg(f"{c} kolonuna geçici NULL {what} bozar", f"a temporary NULL in column {c} breaks {what}")
        # a BEFORE ROW trigger on INSERT / UPDATE can reject the NULL or change the values the
        # script writes; a trigger the script itself creates or enables is unknown, so it counts
        triggers = [t.name for t in child.triggers if t.timing == "BEFORE" and t.level == "ROW"
                    and t.enabled != "D" and {"INSERT", "UPDATE"} & set(t.events)]
        if triggers:
            return msg(f"{child.qualified} üzerinde BEFORE INSERT / UPDATE satır trigger'ı var "
                       f"({', '.join(triggers)}); geçici NULL'u reddedebilir ya da değiştirebilir",
                       f"{child.qualified} has a BEFORE INSERT / UPDATE row trigger ({', '.join(triggers)}); it "
                       "can reject or change the temporary NULL")
        if child.qualified in self._script_triggers:
            return msg(f"betik {child.qualified} üzerinde trigger oluşturuyor ya da etkinleştiriyor; geçici "
                       "NULL'u reddedip reddetmeyeceği bilinemiyor",
                       f"the script creates or enables a trigger on {child.qualified}; whether it rejects the "
                       "temporary NULL is unknown")
        return None

    def _insert_set(self, walk, name, ids, nulled, root_query, single) -> BackupSet:
        t = walk.tables[name]
        cols = _writable_columns(t)
        rows = []
        for rid in ids:
            values = list(walk.found[rid].values)
            for fk in nulled.get(rid, ()):
                for c in fk.columns:
                    values[cols.index(c)] = None
            rows.append(values)
        via = ", ".join(dict.fromkeys(v for rid in ids for v in walk.found[rid].vias)) or None
        return BackupSet(name, "deleted", _key_columns(t) or [], cols, {c.name: c.type for c in t.columns}, rows,
                         via=via, query=root_query if name == walk.root.qualified and via is None else "",
                         identity_always=any(c.identity == "a" for c in t.columns), single_statement=single)

    def _relink_sets(self, walk, nulled) -> list[BackupSet]:
        """UPDATEs that write back the FK values inserted as NULL, one set per FK."""
        by_fk: dict[tuple, tuple[Any, list[RowId]]] = {}
        for rid, fks in nulled.items():
            for fk in fks:
                by_fk.setdefault((fk.schema, fk.table, fk.name), (fk, []))[1].append(rid)
        out = []
        for fk, ids in by_fk.values():
            t = walk.tables[walk.found[ids[0]].table]
            cols, keys = _writable_columns(t), _key_columns(t)
            picked = keys + [c for c in fk.columns if c not in keys]
            rows = [[walk.found[r].values[cols.index(c)] for c in picked] for r in ids]
            out.append(BackupSet(t.qualified, "relinked", keys, picked, {c.name: c.type for c in t.columns},
                                 rows, via=f"{fk.name}", only=t.kind != "p"))
        return out

    # ----------------------------------------------------------------- UPDATE

    def _update(self, plan, node, table, keys, ref, from_sql, where_sql, with_sql, types) -> None:
        targets = []
        for rt in node.targetList or ():
            if not isinstance(rt, ast.ResTarget) or rt.indirection or isinstance(rt.val, ast.MultiAssignRef):
                raise _Refusal("ROLLBACK_UNSUPPORTED", msg("Çoklu atama veya dizi/alan elemanı güncellemesi (a[1] = ..., (a, b) = ...) "
                                    "desteklenmiyor.", "Multiple assignment or updates of array/field elements (a[1] = ..., (a, b) = ...) "
"are not supported."))
            targets.append((rt.name, rt.val))
        changed = [name for name, _ in targets]
        if set(changed) & set(keys):
            raise _Refusal("ROLLBACK_KEY_UPDATE", msg("Anahtar kolonu güncelleniyor; eski ve yeni anahtar eşlemesi olmadan geri alınamaz.", "A key column is updated; without a mapping of old to new keys it cannot be rolled back."))
        guarded = [name for name, expr in targets if _deterministic(expr) and not isinstance(expr, ast.SetToDefault)]
        unguarded = [c for c in changed if c not in guarded]
        select = [f"{ref}.{qi(k)}::text" for k in keys] + [f"{ref}.{qi(c)}::text" for c in changed]
        select += [f"({_deparse(expr)})::{types[name]}::text" for name, expr in targets if name in guarded]
        unique = rollback_order.unique_keys(table, set(changed))
        others = sorted({c for k in unique.keys for c in k.columns} - {*keys, *changed})     # the rest of those keys
        select += [f"{ref}.{qi(c)}::text" for c in others]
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
            new_values.setdefault(key, set()).add(tuple(row[n_old:n_old + len(guarded)]))
        beside = [dict(zip(others, r[len(r) - len(others):])) for r in rows.values()] if others else [{} for _ in rows]
        rows = {k: r[:len(r) - len(others)] for k, r in rows.items()}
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
        backup = BackupSet(table.qualified, "updated", keys, keys + changed, types, list(rows.values()),
                           guard_columns=guarded, query=query, only=table.kind != "p")
        plan.sets.append(backup)
        self._write_back_order(plan, table, backup, unique, beside)
        if unguarded:
            plan.notes.append(Note(
                "ROLLBACK_PARTIAL_GUARD",
                msg(f"{', '.join(unguarded)} kolon(lar)ının yeni değeri önceden hesaplanamıyor (fonksiyon/alt sorgu); "
                "geri alma bu kolonlarda sonradan başkasının yaptığı değişikliklerin üzerine yazabilir.", f"The new value of column(s) {', '.join(unguarded)} cannot be computed in advance (function/subquery); "
"the rollback may overwrite later changes others make to these columns."),
                Severity.WARNING))

    def _write_back_order(self, plan: RollbackPlan, table: Table, s: BackupSet, unique: rollback_order.UniqueKeys,
                          beside: list[dict[str, str | None]]) -> None:
        """Without it, a unique index can refuse an old value that another row still has as its new one."""
        if len(s.rows) < 2:
            return
        plan.defer_unique = unique.deferrable
        n = len(s.columns)
        old = [{**b, **dict(zip(s.columns, r))} for b, r in zip(beside, s.rows)]
        new = [{**o, **dict(zip(s.guard_columns, r[n:]))} for o, r in zip(old, s.rows)]
        unguarded = set(s.columns) - set(s.key_columns) - set(s.guard_columns)
        sure = [k for k in unique.keys if not unguarded & set(k.columns)]
        unsure = [*unique.unknown, *(k.name for k in unique.keys if k not in sure)]
        try:
            s.steps = rollback_order.order(sure, old, new, s.types)
        except ValueError:
            unsure += [k.name for k in sure]
        if unsure:
            plan.notes.append(Note("ROLLBACK_UNIQUE_ORDER", msg(
                f"{', '.join(unsure)} için eski ve yeni değerlerin çakışıp çakışmayacağı hesaplanamadı. Bir satırın eski değeri başka "
                "bir satırın yeni değeriyse geri alma betiği 'duplicate key' hatası verir ve hiçbir şeyi değiştirmez; önce bir kopyada deneyin.",
                f"Whether old and new values collide in {', '.join(unsure)} could not be worked out. If the old value of one row is the new "
                "value of another, the rollback script fails with 'duplicate key' and changes nothing; try it on a copy first."),
                Severity.WARNING))

    # ----------------------------------------------------------------- helpers

    def _has_side_effect_triggers(self, qualified: str, kind: str) -> bool:
        table = self.resolver.table(qualified)
        event, restore_event = _SET_EVENTS[kind]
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
    out += ["", "BEGIN;", "SET LOCAL lock_timeout = '5s';"]
    if any(p.defer_constraints for p in supported):
        out += [msg("-- Silinen satırlar arasında ertelenebilir FK döngüsü var: DEFERRABLE kısıtlar COMMIT'te kontrol "
                    "edilir. ALL, çünkü SET CONSTRAINTS ad ile verildiğinde şemadaki aynı adlı ertelenemez bir kısıt "
                    "bütün komutu hataya düşürür; ertelenemez kısıtlar bundan etkilenmez.",
                    "-- The deleted rows contain a cycle of deferrable FKs: DEFERRABLE constraints are checked at "
                    "COMMIT. ALL, because SET CONSTRAINTS by name fails as a whole if a constraint of the same name "
                    "in the schema is not deferrable; constraints that are not deferrable are unaffected."),
                "SET CONSTRAINTS ALL DEFERRED;"]
    elif later := sorted({c for p in supported for c in p.defer_unique}):
        out += [msg(f"-- {', '.join(later)} DEFERRABLE: eski değerler yazılırken geçici olarak çakışabilir, COMMIT'te kontrol edilir.",
                    f"-- {', '.join(later)}: DEFERRABLE; the old values can collide while they are written back; checked at COMMIT."),
                "SET CONSTRAINTS ALL DEFERRED;"]
    out.append("")
    for plan in reversed(supported):  # undo the last statement first
        out.append(msg(f"-- ---- #{plan.statement_index} {plan.statement_type} geri alınıyor ----", f"-- ---- rolling back #{plan.statement_index} {plan.statement_type} ----"))
        sets = plan.sets
        for s in [s for s in sets if s.kind == "deleted"]:
            out += _restore_deleted(s)
        for s in [s for s in sets if s.kind in {"relinked", "set_null", "updated"}]:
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
    step = max(len(s.rows), 1) if s.single_statement else _CHUNK
    for i in range(0, len(s.rows), step):
        chunk = s.rows[i:i + step]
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
    # as text: json, xml, point and others have no "=", and that of box, circle and path only compares the area or the number of
    # points (https://www.postgresql.org/docs/18/functions-geometry.html)
    guard = "".join(f" AND t.{qi(c)}::text IS NOT DISTINCT FROM v.{qi('__new_' + c)}::text" for c in s.guard_columns)
    label = {"set_null": msg("SET NULL ile değişen FK değerleri", "FK values changed by SET NULL"),
             "relinked": msg("NULL olarak eklenen FK değerleri", "FK values inserted as NULL")}.get(
        s.kind, msg("güncellenen satırların eski değerleri", "old values of the updated rows"))
    out = [msg(f"-- {s.table}: {len(s.rows)} satırın {label} geri yükleniyor", f"-- {s.table}: restoring the {label} of {len(s.rows)} rows")
           + (f" (cascade: {s.via})" if s.via else "")]
    if s.guard_columns:
        out.append(msg(f"-- Koruma: yalnızca {', '.join(s.guard_columns)} değeri hâlâ ifadenin yazdığı değerde olan satırlar "
                   "geri alınır (başkasının sonraki değişikliği ezilmez).", f"-- Guard: only rows whose {', '.join(s.guard_columns)} still hold the value the statement wrote "
"are rolled back (a later change by someone else is not overwritten)."))
    update = f"UPDATE {'ONLY ' if s.only else ''}{qn(schema, name)} AS t SET"
    where = f") AS v({', '.join(qi(c) for c in value_cols)}) WHERE {match}{guard};"
    if s.steps is not None:
        out.append(msg("-- Bir satırın eski değeri başka bir satırın yeni değeri: UNIQUE indeks yüzünden satırlar sırayla yazılır.",
                       "-- The old value of one row is the new value of another: a UNIQUE index needs the rows written one after the other."))
    for step in s.steps if s.steps is not None else [range(len(s.rows))]:
        for i in range(0, len(step), _CHUNK):
            chunk = [s.rows[n] for n in step[i:i + _CHUNK]]
            out.append(f"{update} {sets} FROM (VALUES")
            out.append(",\n".join("  " + v for v in _values(chunk, value_types)))
            out.append(where)
    return out + [""]


# --------------------------------------------------------------------- cascade walk

RowId = tuple[str, str]   # (tableoid, ctid) as text


def _only(table: Table) -> str:
    # PostgreSQL's own FK triggers use ONLY on a regular table and not on a partitioned one
    # (ri_triggers.c): an FK on an inheritance parent does not cover its children's rows.
    return "" if table.kind == "p" else "ONLY "


def _ids(alias: str, ids: list[RowId]) -> str:
    """Condition selecting the rows ``ids`` of ``alias``. ctid = ANY lets the planner use a TID
    scan; the (tableoid, ctid) pair is what identifies the row."""
    tids = "{" + ",".join(f'"{t}"' for _, t in ids) + "}"
    pairs = ", ".join(f"({literal(o, 'oid')}, {literal(t, 'tid')})" for o, t in ids)
    return f"{alias}.ctid = ANY({literal(tids, 'tid[]')}) AND ({alias}.tableoid, {alias}.ctid) IN (VALUES {pairs})"


def _join(child: Table, parent: Table, fk, ids: list[RowId]) -> str:
    """FROM ... WHERE clause joining the ``child`` rows that reference the ``parent`` rows ``ids``
    through ``fk`` (aliases c and p)."""
    on = " AND ".join(f"c.{qi(a)} = p.{qi(b)}" for a, b in zip(fk.columns, fk.ref_columns))
    return (f"FROM {_only(child)}{qn(child.schema, child.name)} c "
            f"JOIN {_only(parent)}{qn(parent.schema, parent.name)} p ON {on} WHERE {_ids('p', ids)}")


_SET_COLUMNS = re.compile(r"ON DELETE SET (?:NULL|DEFAULT) \(([^)]*)\)")


def _delete_set_columns(fk) -> list[str]:
    """The FK columns ON DELETE SET NULL / SET DEFAULT changes: the (col, ...) list (PG15+), else all
    of them. A snapshot taken before delete_set_columns existed still has the list in the
    constraint definition (pg_get_constraintdef prints it)."""
    cols = getattr(fk, "delete_set_columns", None)
    if cols:
        return list(cols)
    m = _SET_COLUMNS.search(getattr(fk, "definition", None) or "")
    if m:
        named = [c.strip().strip('"') for c in m.group(1).split(",") if c.strip()]
        if named and all(c in fk.columns for c in named):
            return named
    return list(fk.columns)


def _fk_label(fk) -> str:
    return f"{fk.name} ({fk.schema}.{fk.table})"


def _sccs(nodes: list, adj: dict) -> list[list]:
    """Strongly connected components (Tarjan, iterative: a backup can hold thousands of rows).
    ``adj`` maps a node to the nodes it points to; nodes outside ``nodes`` are ignored."""
    inside = set(nodes)
    index: dict = {}
    low: dict = {}
    stack: list = []
    on: set = set()
    out: list[list] = []
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on.add(root)
        work = [(root, iter(adj.get(root, ())))]
        while work:
            v, it = work[-1]
            for w in it:
                if w not in inside:
                    continue
                if w not in index:
                    index[w] = low[w] = len(index)
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(adj.get(w, ()))))
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[v])
                if low[v] == index[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        on.discard(w)
                        comp.append(w)
                        if w == v:
                            break
                    out.append(comp)
    return out


class _Refusal(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class _Found:
    table: str
    values: list[str | None]
    vias: list[str] = field(default_factory=list)


class _Walk:
    """The rows one DELETE removes, directly and through FK cascades, each once."""

    def __init__(self, root: Table) -> None:
        self.root = root
        self.tables: dict[str, Table] = {root.qualified: root}
        self.found: dict[RowId, _Found] = {}
        self._new: list[RowId] = []
        self._nulls: dict[tuple[str, str], tuple[Table, str, list[str], list[str], dict, list[str]]] = {}

    def visit(self, table: Table) -> None:
        self.tables.setdefault(table.qualified, table)

    def add(self, rid: RowId, table: Table, values, via: str | None) -> None:
        self.visit(table)
        f = self.found.get(rid)
        if f is None:
            f = self.found[rid] = _Found(table.qualified, list(values))
            self._new.append(rid)
        if via and via not in f.vias:
            f.vias.append(via)

    def take_new(self) -> list[tuple[Table, list[RowId]]]:
        """Rows found since the last call, grouped by table: the next level's parents."""
        groups: dict[str, list[RowId]] = {}
        for rid in self._new:
            groups.setdefault(self.found[rid].table, []).append(rid)
        self._new = []
        return [(self.tables[t], ids) for t, ids in groups.items()]

    def by_table(self) -> dict[str, list[RowId]]:
        groups: dict[str, list[RowId]] = {}
        for rid, f in self.found.items():
            groups.setdefault(f.table, []).append(rid)
        return groups

    def set_null(self, child: Table, fk_name: str, via: str, keys, cols, rows, guard=()) -> None:
        """rows: (tableoid, ctid, *cols, *value the FK action writes to each guard column)."""
        bucket = self._nulls.setdefault((child.qualified, fk_name), (child, via, keys, cols, {}, list(guard)))
        for r in rows:
            bucket[4].setdefault((r[0], r[1]), r[2:])

    def set_null_sets(self) -> list[BackupSet]:
        # a row that is also deleted comes back whole through the re-insert
        out = []
        for child, via, keys, cols, rows, guard in self._nulls.values():
            kept = [v for rid, v in rows.items() if rid not in self.found]
            # guard: only rows whose FK columns still hold what the action wrote are restored
            out.append(BackupSet(child.qualified, "set_null", keys, cols,
                                 {c.name: c.type for c in child.columns}, kept, guard_columns=guard, via=via,
                                 only=child.kind != "p"))
        return out
