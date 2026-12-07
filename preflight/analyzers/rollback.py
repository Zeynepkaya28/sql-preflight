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


def _key_columns(table: Table) -> list[str] | None:
    for idx in table.indexes:
        if idx.is_primary and None not in idx.columns:
            return list(idx.columns)
    not_null = {c.name for c in table.columns if c.not_null}
    for idx in table.indexes:
        if idx.is_unique and idx.is_valid and not idx.is_partial and None not in idx.columns \
                and set(idx.columns) <= not_null:
            return list(idx.columns)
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
    parts = [str(p).lower() for p in parts if p is not None]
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
        """Tables the statement writes: its targets, their partitions, and the tables FK actions
        reach from them (ON DELETE / ON UPDATE CASCADE, SET NULL, SET DEFAULT), at every level."""
        out = {self.resolver.qualified(m.table) for m in stmt.modifications}
        if stmt.ddl is not None and stmt.ddl.target_table is not None:
            out.add(self.resolver.qualified(stmt.ddl.target_table))
        events = {e.upper() for m in stmt.modifications for e in (m.events or [m.operation])} \
            | {m.operation.upper() for m in stmt.modifications} or {stmt.statement_type}
        todo = list(out)
        while todo:
            table = self.resolver.table(todo.pop())
            if table is None:
                continue
            reached = [t.qualified for t in self.resolver.descendants(table)]
            for fk in self.resolver.foreign_keys_referencing(table):
                actions = {fk.on_delete if "DELETE" in events or "TRUNCATE" in events else None,
                           fk.on_update if "UPDATE" in events or "MERGE" in events else None}
                if fk.enforced and actions & {"CASCADE", "SET NULL", "SET DEFAULT"}:
                    reached.append(self.resolver.qualified(TableRef(fk.table, fk.schema)))
            for name in reached:
                if name not in out:
                    out.add(name)
                    todo.append(name)
        return out

    def _tables_read(self, stmt: ParsedStatement, plan: RollbackPlan) -> set[str]:
        """Every table the backup queries read: the target, FROM / USING, sub-selects in WHERE and
        WITH, and the cascaded child tables backed up with it."""
        out = {s.table for s in plan.sets}
        try:
            tree = parse_sql(stmt.sql)
        except Exception:   # noqa: BLE001 - the statement was parsed before; be safe anyway
            return out
        ctes = {n.ctename for n in _walk(tree) if isinstance(n, ast.CommonTableExpr)}
        for n in _walk(tree):
            if isinstance(n, ast.RangeVar) and not (n.schemaname is None and n.relname in ctes):
                out.add(self.resolver.qualified(TableRef(n.relname, n.schemaname)))
        return out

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

    def _not_immutable(self, schema: str | None, name: str) -> str | None:
        """A label when a function outside pg_catalog that the call can resolve to is not
        IMMUTABLE. Uses pg_proc.provolatile from the snapshot (extension and C functions
        included); an older snapshot without it falls back to the captured definitions.
        An unqualified name matches the function in any schema (the search_path at run time
        is not known), so it errs toward a warning."""
        names = {"v": "VOLATILE", "s": "STABLE"}
        vol = getattr(self.snapshot, "function_volatility", None)
        if vol is not None:
            hits = sorted((k, v) for k, v in vol.items()
                          if k.rpartition(".")[2].lower() == name
                          and (schema is None or k.rpartition(".")[0].lower() == schema) and v in names)
            return f"{hits[0][0]}() ({names[hits[0][1]]})" if hits else None
        defs = [f for f in self.snapshot.functions
                if f.name.lower() == name and (schema is None or f.schema.lower() == schema)]
        if defs and not all(_is_immutable(f.definition) for f in defs):
            return f"{defs[0].schema}.{defs[0].name}() (VOLATILE/STABLE)"
        return None

    def _changing_calls(self, nodes: list[Any]) -> list[str]:
        """Expressions in ``nodes`` whose value can differ between the backup and the statement:
        built-in time / random / sequence / session functions, CURRENT_DATE & co, 'now'::date &
        co, and functions from the snapshot that are not IMMUTABLE."""
        found: list[str] = []
        for n in _walk(nodes):
            if isinstance(n, ast.FuncCall):
                schema, name = _func_name(n)
                if schema in (None, "pg_catalog") and name in _CHANGING_BUILTINS:
                    found.append(f"{name}()")
                    continue
                label = self._not_immutable(schema, name)
                if label:
                    found.append(label)
            elif isinstance(n, getattr(ast, "SQLValueFunction", ())):
                op = getattr(n.op, "name", str(n.op)).upper()
                if "TIME" in op or "DATE" in op:
                    found.append(op.removeprefix("SVFOP_").removesuffix("_N"))
            elif isinstance(n, ast.TypeCast) and isinstance(n.arg, ast.A_Const):
                value = getattr(n.arg.val, "sval", None)
                if isinstance(value, str) and value.strip().lower() in _CHANGING_LITERALS:
                    found.append(f"'{value}'")
        return list(dict.fromkeys(found))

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
        changing = self._changing_calls(
            [node.whereClause, node.withClause, extra])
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
        query = f"{with_sql}SELECT DISTINCT {select} FROM {from_sql}{where_sql}"
        plan.sets.append(BackupSet(
            table.qualified, "deleted", keys, cols, types, self._fetch(query), query=query,
            identity_always=any(c.identity == "a" for c in table.columns)))

        def subquery(ref_cols: list[str]) -> str:
            return f"({with_sql}SELECT {', '.join(f'{ref}.{qi(c)}' for c in ref_cols)} FROM {from_sql}{where_sql})"

        self._cascade(plan, table, subquery, set(), 0)

    def _cascade(self, plan, parent: Table, parent_rows, seen: set[str], depth: int) -> None:
        """``parent_rows(cols)`` returns a subquery selecting ``cols`` of the parent rows being deleted."""
        if depth >= MAX_CASCADE_DEPTH:
            plan.notes.append(Note("ROLLBACK_CASCADE_DEPTH",
                                   msg(f"FK cascade {MAX_CASCADE_DEPTH} seviyeden derin; daha alt seviyeler yedeklenmedi.", f"FK cascade deeper than {MAX_CASCADE_DEPTH} levels; deeper levels were not backed up."),
                                   Severity.WARNING))
            return
        for fk in self.resolver.foreign_keys_referencing(parent):
            if not fk.enforced or fk.on_delete not in {"CASCADE", "SET NULL", "SET DEFAULT"} or fk.name in seen:
                continue
            child = self.resolver.table(TableRef(fk.table, fk.schema))
            if child is None:
                continue
            types = {c.name: c.type for c in child.columns}
            cond = f"({', '.join(qi(c) for c in fk.columns)}) IN {parent_rows(fk.ref_columns)}"
            name = qn(child.schema, child.name)
            via = f"{fk.name} (ON DELETE {fk.on_delete})"
            if fk.on_delete == "CASCADE":
                cols = _writable_columns(child)
                query = f"SELECT {', '.join(qi(c) + '::text' for c in cols)} FROM {name} WHERE {cond}"
                plan.sets.append(BackupSet(child.qualified, "deleted", _key_columns(child) or [], cols, types,
                                           self._fetch(query), via=via, query=query,
                                           identity_always=any(c.identity == "a" for c in child.columns)))

                def child_rows(cols: list[str], _name=name, _cond=cond) -> str:
                    return f"(SELECT {', '.join(qi(c) for c in cols)} FROM {_name} WHERE {_cond})"

                self._cascade(plan, child, child_rows, seen | {fk.name}, depth + 1)
            else:
                keys = _key_columns(child)
                if keys is None:
                    plan.notes.append(Note("ROLLBACK_NO_KEY",
                                           msg(f"{child.qualified} ({via}) anahtarsız; SET NULL geri alınamaz.", f"{child.qualified} ({via}) has no key; SET NULL cannot be rolled back."), Severity.WARNING))
                    continue
                cols = keys + [c for c in fk.columns if c not in keys]
                query = f"SELECT {', '.join(qi(c) + '::text' for c in cols)} FROM {name} WHERE {cond}"
                plan.sets.append(BackupSet(child.qualified, "set_null", keys, cols, types, self._fetch(query),
                                           via=via, query=query))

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
        query = f"{with_sql}SELECT DISTINCT ON ({', '.join(f'{ref}.{qi(k)}' for k in keys)}) {', '.join(select)} " \
                f"FROM {from_sql}{where_sql}"
        plan.sets.append(BackupSet(table.qualified, "updated", keys, keys + changed, types, self._fetch(query),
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
