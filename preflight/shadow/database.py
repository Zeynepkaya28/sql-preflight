"""An empty database whose planner behaves like production's.

Build steps (validated by prototypes/RESULTS.md, 13/13 identical plans):

1. Recreate the schema from the snapshot (ddl.py).
2. Restore statistics with PostgreSQL 18's pg_restore_relation_stats /
   pg_restore_attribute_stats (relpages, reltuples, relallvisible, relallfrozen and
   every pg_stats column).
   https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADMIN-STATSMOD
3. Apply production's planner settings (ALTER DATABASE ... SET).
4. Extend every table/index file to its production size as a sparse, all-zero file.
   The planner scales reltuples by the *current* number of blocks of the file
   (table_block_relation_estimate_size), so without this step every table looks
   empty (prototype mode A: 2/13 identical plans).

Statements of an analyzed script can then be applied (``apply_ddl``): touched heap
files are emptied first so the DDL does not scan gigabytes of zeros, and afterwards
statistics and file sizes are re-synchronised (CREATE INDEX resets the table's
relpages/reltuples; table rewrites create new, empty files).

Two connections: ``admin`` (superuser) builds the database, restores statistics and
sizes files; ``conn`` (the unprivileged runner role, see server.py) owns the recreated
objects and is the only one that executes analyzed SQL (``apply_ddl``, ``explain``).
Every such statement is also cancelled from outside after ``statement_timeout_s``.
"""

from __future__ import annotations

from preflight.i18n import msg

import contextlib
import math
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import psycopg

from preflight.common import Note, Severity
from preflight.metadata.models import ColumnStats, Snapshot, Table
from preflight.shadow.ddl import DdlStep, build_ddl, qi
from preflight.shadow.server import ShadowServer

_STAT_TYPES = {
    "null_frac": "real", "avg_width": "integer", "n_distinct": "real",
    "most_common_vals": "text", "most_common_freqs": "real[]", "histogram_bounds": "text",
    "correlation": "real", "most_common_elems": "text", "most_common_elem_freqs": "real[]",
    "elem_count_histogram": "real[]", "range_length_histogram": "text",
    "range_empty_frac": "real", "range_bounds_histogram": "text",
}
# Settings that are not planner inputs or must not be copied into the shadow.
_SKIP_SETTINGS = {"search_path", "lock_timeout", "statement_timeout", "block_size", "deadlock_timeout",
                  "max_locks_per_transaction", "max_parallel_workers", "max_parallel_maintenance_workers"}
_MAX_DDL_PASSES = 5
_BTREE_FILL = 0.9
# Steps that need superuser rights; their objects stay owned by the superuser.
_SUPERUSER_STEPS = {"extension"}


@dataclass
class DdlEffects:
    """What PostgreSQL actually did when a DDL statement ran in the shadow database."""

    measured: bool = False
    error: str | None = None
    rewritten: list[str] = field(default_factory=list)   # relations with a new relfilenode
    rebuilt_indexes: list[str] = field(default_factory=list)   # those of them that are indexes
    scanned: list[str] = field(default_factory=list)     # tables scanned by the statement
    new_indexes: list[str] = field(default_factory=list)

    @property
    def note(self) -> Note | None:
        if self.error is None:
            return None
        return Note("SHADOW_DDL_FAILED", msg(f"İfade gölge veritabanında uygulanamadı: {self.error}", f"The statement could not be applied in the shadow database: {self.error}"), Severity.WARNING)


@dataclass
class ShadowBuildReport:
    created: int = 0
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    stats_problems: list[str] = field(default_factory=list)
    settings_applied: int = 0
    notes: list[Note] = field(default_factory=list)


def _setting_value(setting: str, unit: str | None) -> str:
    if not unit:
        return setting
    digits = "".join(ch for ch in unit if ch.isdigit())
    base = unit[len(digits):]
    if digits:  # e.g. effective_cache_size '524288' with unit '8kB'
        return f"{int(setting) * int(digits)}{base}"
    return f"{setting}{unit}"


class ShadowDatabase:
    """One shadow database inside a :class:`ShadowServer`."""

    def __init__(self, server: ShadowServer, snapshot: Snapshot, name: str | None = None) -> None:
        self.server = server
        self.snapshot = snapshot
        self.name = name or f"shadow_{uuid.uuid4().hex[:10]}"
        self.admin: psycopg.Connection | None = None   # superuser: build only
        self.conn: psycopg.Connection | None = None    # runner role: analyzed SQL
        self.statement_timeout_s = 120.0
        self.report = ShadowBuildReport()
        self._search_path = snapshot.settings.get("search_path", {}).get("setting") or '"$user", public'
        self._new_indexes: dict[str, str] = {}   # index -> table, created by applied script DDL

    # ----------------------------------------------------------------- build

    def build(self) -> "ShadowDatabase":
        with psycopg.connect(self.server.dsn("postgres"), autocommit=True) as admin:
            # template0, not the default template1: whatever was added to template1 on the server
            # (tables, functions, extensions) must not end up in the shadow.
            # https://www.postgresql.org/docs/18/manage-ag-templatedbs.html
            admin.execute(f"CREATE DATABASE {qi(self.name)} OWNER {qi(self.server.runner_role)} TEMPLATE template0")
        self.admin = psycopg.connect(self.server.dsn(self.name), autocommit=True)
        self._check_block_size()
        self.report.notes.extend(getattr(self.server, "notes", []))
        self.admin.execute(f"SET search_path = {self._search_path}")
        self.admin.execute("SET check_function_bodies = off")
        steps, skipped = build_ddl(self.snapshot)
        self.report.skipped.extend(skipped)
        self._apply_steps(steps)
        self._restore_all_stats()
        self._apply_settings()
        self._extend_all()
        self._summarize()
        # opened last so the session starts with the planner settings set by ALTER DATABASE
        self.conn = psycopg.connect(self.server.runner_dsn(self.name), autocommit=True)
        self.conn.execute(f"SET search_path = {self._search_path}")
        self.conn.execute("SET check_function_bodies = off")
        return self

    def close(self) -> None:
        for name in ("conn", "admin"):
            conn = getattr(self, name)
            if conn is not None:
                conn.close()
                setattr(self, name, None)

    def drop(self) -> None:
        self.close()
        with psycopg.connect(self.server.dsn("postgres"), autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {qi(self.name)} WITH (FORCE)")

    def _check_block_size(self) -> None:
        shadow_bs = int(self.admin.execute("SHOW block_size").fetchone()[0])
        if shadow_bs != self.snapshot.server.block_size:
            self.report.notes.append(Note(
                "BLOCK_SIZE_MISMATCH",
                msg(f"Canlı block_size={self.snapshot.server.block_size}, gölge={shadow_bs}; dosya boyutları "
                "ve maliyetler farklı olur.", f"Production block_size={self.snapshot.server.block_size}, shadow={shadow_bs}; file sizes "
"and costs will differ."), Severity.WARNING))

    def _apply_steps(self, steps: list[DdlStep]) -> None:
        pending = list(steps)
        errors: dict[str, str] = {}
        for _ in range(_MAX_DDL_PASSES):
            retry = []
            for step in pending:
                try:
                    self._create(step)
                    self.report.created += 1
                    errors.pop(step.name, None)
                except psycopg.Error as exc:
                    errors[step.name] = str(exc).splitlines()[0]
                    retry.append(step)
            if not retry or len(retry) == len(pending):
                pending = retry
                break
            pending = retry
        for step in pending:
            self.report.failed.append(f"{step.kind} {step.name}: {errors.get(step.name)}")

    def _create(self, step: DdlStep) -> None:
        """Create one object owned by the runner role, so analyzed DDL can alter it.

        The definitions come from the snapshot file, so a snapshot is trusted like code: whoever
        can change it chooses the SQL run here. In the throwaway Docker container
        (``server.superuser_fallback``) extensions are created as superuser, and the rare object the
        runner role cannot create (e.g. a LEAKPROOF function) is retried as superuser. On a server
        given with --shadow-dsn everything runs as the runner role: only extensions PostgreSQL marks
        trusted can be created (the role owns the database), so a tampered snapshot cannot switch on
        dblink, postgres_fdw or an untrusted language there; anything else is reported as not created.
        The exception is an extension the user named with --shadow-allow-extension (e.g. postgis):
        that one is created as superuser.
        https://www.postgresql.org/docs/18/sql-createextension.html"""
        fallback = getattr(self.server, "superuser_fallback", False)
        allowed = getattr(self.server, "allowed_extensions", frozenset())
        if step.kind in _SUPERUSER_STEPS and (fallback or step.name.lower() in allowed):
            self.admin.execute(step.sql)
            return
        self.admin.execute(f"SET ROLE {qi(self.server.runner_role)}")
        try:
            self.admin.execute(step.sql)
        except psycopg.errors.InsufficientPrivilege:
            if not fallback:
                raise
            self.admin.execute("RESET ROLE")
            self.admin.execute(step.sql)
        finally:
            self.admin.execute("RESET ROLE")

    # ----------------------------------------------------------------- statistics

    def _restore_relation(self, schema: str, name: str, pages: int, tuples: float,
                          allvisible: int = 0, allfrozen: int | None = None) -> bool:
        args = ["'version', %s::int", "'schemaname', %s::text", "'relname', %s::text",
                "'relpages', %s::int", "'reltuples', %s::real", "'relallvisible', %s::int"]
        params: list[Any] = [self.snapshot.server.version_num, schema, name, pages, tuples, allvisible]
        if allfrozen is not None:
            args.append("'relallfrozen', %s::int")
            params.append(allfrozen)
        try:
            return bool(self.admin.execute(f"SELECT pg_restore_relation_stats({', '.join(args)})", params).fetchone()[0])
        except psycopg.Error:
            return False

    def _restore_attribute(self, schema: str, relname: str, stats: ColumnStats) -> bool:
        args = ["'version', %s::int", "'schemaname', %s::text", "'relname', %s::text",
                "'attname', %s::text", "'inherited', %s::bool"]
        params: list[Any] = [self.snapshot.server.version_num, schema, relname, stats.attname, stats.inherited]
        for key, typ in _STAT_TYPES.items():
            value = getattr(stats, key)
            if value is not None:
                args.append(f"'{key}', %s::{typ}")
                params.append(value)
        try:
            return bool(self.admin.execute(f"SELECT pg_restore_attribute_stats({', '.join(args)})", params).fetchone()[0])
        except psycopg.Error:
            return False

    def _restore_table_stats(self, table: Table, *, columns: bool) -> None:
        if not self._restore_relation(table.schema, table.name, table.relpages, table.reltuples,
                                      table.relallvisible, table.relallfrozen):
            self.report.stats_problems.append(table.qualified)
        for idx in table.indexes:
            if self._index_exists(table.schema, idx.name):
                self._restore_relation(table.schema, idx.name, idx.relpages, idx.reltuples)
                if columns:
                    for s in idx.stats:
                        self._restore_attribute(table.schema, idx.name, s)
            elif columns and idx.is_valid:
                # e.g. a partition index attached under a custom name in production
                self.report.stats_problems.append(msg(f"{table.schema}.{idx.name} (gölgede bu adla indeks yok)", f"{table.schema}.{idx.name} (no index with this name in the shadow)"))
        if columns:
            for s in table.stats:
                if not self._restore_attribute(table.schema, table.name, s):
                    self.report.stats_problems.append(f"{table.qualified}.{s.attname}")

    def _restore_all_stats(self) -> None:
        for table in self.snapshot.tables:
            if self._relation_exists(table.schema, table.name):
                self._restore_table_stats(table, columns=True)

    def _apply_settings(self) -> None:
        for name, info in self.snapshot.settings.items():
            if name in _SKIP_SETTINGS or info.get("context") not in {"user", "superuser"}:
                continue
            value = _setting_value(info["setting"], info.get("unit"))
            try:
                self.admin.execute(f"ALTER DATABASE {qi(self.name)} SET {name} = '{value}'")
                self.admin.execute(f"SET {name} = '{value}'")
                self.report.settings_applied += 1
            except psycopg.Error as exc:
                self.report.notes.append(Note("SETTING_NOT_APPLIED", f"{name}={value}: {str(exc).splitlines()[0]}"))

    # ----------------------------------------------------------------- files

    def _relation_exists(self, schema: str, name: str) -> bool:
        return self.admin.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{qi(schema)}.{qi(name)}",)).fetchone()[0]

    def _index_exists(self, schema: str, name: str) -> bool:
        return self._relation_exists(schema, name)

    def _extend(self, schema: str, name: str, size: int | None) -> None:
        if not size:
            return
        row = self.admin.execute(
            "SELECT pg_relation_filepath(c.oid), pg_relation_size(c.oid) FROM pg_class c "
            "WHERE c.oid = to_regclass(%s)", (f"{qi(schema)}.{qi(name)}",)).fetchone()
        if row is None or row[0] is None or row[1] >= size:
            return
        path = row[0]
        seg_bytes = 131072 * self.snapshot.server.block_size  # RELSEG_SIZE (1 GB segments)
        segments = max(1, math.ceil(size / seg_bytes))
        for seg in range(segments):
            seg_size = min(seg_bytes, size - seg * seg_bytes)
            self.server.set_file_size(path + (f".{seg}" if seg else ""), seg_size)

    def _table_size(self, table: Table) -> int | None:
        if table.kind == "p":
            return None
        return table.size_bytes if table.size_bytes is not None else table.relpages * self.snapshot.server.block_size

    def _extend_table(self, table: Table) -> None:
        self._extend(table.schema, table.name, self._table_size(table))
        for idx in table.indexes:
            size = idx.size_bytes if idx.size_bytes is not None else idx.relpages * self.snapshot.server.block_size
            self._extend(table.schema, idx.name, size)

    def _extend_all(self) -> None:
        for table in self.snapshot.tables:
            if self._relation_exists(table.schema, table.name):
                self._extend_table(table)

    # ----------------------------------------------------------------- script DDL

    def apply_ddl(self, sql: str, touched: list[str]) -> "DdlEffects":
        """Apply one DDL statement of the analyzed script and measure what PostgreSQL did.

        ``touched`` are the qualified tables the statement works on. The statement runs in
        its own transaction so that, before committing, we can read:
        * which relations got a new relfilenode (= table / index rewrite), and
        * which tables were scanned (pg_stat_xact_user_tables counts scans of the current
          transaction, including validation scans done by ALTER TABLE).
        Verified on PostgreSQL 18 (tests/test_migration.py). Statements that cannot run in
        a transaction block (CONCURRENTLY, VACUUM) are applied without measurement.
        """
        tables = [self.snapshot.table(*reversed(t.split(".", 1))) for t in touched if "." in t]
        tables = [t for t in tables if t is not None and t.kind in {"r", "m"}]
        for t in tables:  # empty the heap so the DDL does not scan the sparse zeros
            path = self.admin.execute("SELECT pg_relation_filepath(to_regclass(%s))",
                                     (f"{qi(t.schema)}.{qi(t.name)}",)).fetchone()[0]
            if path:
                self.server.shrink_relation(path)
        before_indexes = self._index_names(tables)
        effects = DdlEffects(measured=True)
        try:
            with self.conn.transaction():
                files_before = self._relfilenodes()
                scans_before = self._xact_scans()
                with self._watchdog():
                    self.conn.execute(sql)
                files_after = self._relfilenodes()
                scans_after = self._xact_scans()
            effects.rewritten = sorted(n for n, f in files_after.items() if n in files_before and files_before[n] != f)
            effects.rebuilt_indexes = [n for n in effects.rewritten if files_after[n][1] == "i"]
            effects.scanned = sorted(n for n, s in scans_after.items() if s > scans_before.get(n, 0))
        except psycopg.errors.ActiveSqlTransaction:
            effects.measured = False
            try:
                with self._watchdog():
                    self.conn.execute(sql)
            except psycopg.Error as exc:
                effects.error = str(exc).splitlines()[0]
        except psycopg.Error as exc:
            effects.error = str(exc).splitlines()[0]
        for t in tables:
            if not self._relation_exists(t.schema, t.name):
                continue
            self._restore_table_stats(t, columns=False)
            self._extend_table(t)
            for schema, index in self._index_names([t]) - before_indexes:
                self._new_indexes[f"{schema}.{index}"] = t.qualified
                effects.new_indexes.append(f"{schema}.{index}")
                self._size_new_index(t, schema, index)
        return effects

    @contextlib.contextmanager
    def using_path(self, path: str | None) -> Iterator[None]:
        """Run the analyzed SQL with another search_path (SQL text) than production's."""
        if path is None:
            yield
            return
        self.conn.execute(f"SET search_path = {path}")
        try:
            yield
        finally:
            self.conn.execute(f"SET search_path = {self._search_path}")

    @contextlib.contextmanager
    def _watchdog(self) -> Iterator[None]:
        """Cancel the runner's statement after ``statement_timeout_s``, from another session.

        The runner role has a statement_timeout default, but analyzed SQL can change that
        setting itself (e.g. inside a function); a pg_cancel_backend issued by a superuser
        session cannot be undone by it."""
        pid = self.conn.info.backend_pid
        fired = threading.Event()

        def cancel() -> None:
            fired.set()
            try:
                with psycopg.connect(self.server.dsn("postgres"), autocommit=True, connect_timeout=5) as c:
                    c.execute("SELECT pg_cancel_backend(%s)", (pid,))
            except psycopg.Error:
                pass

        timer = threading.Timer(self.statement_timeout_s, cancel)
        timer.daemon = True
        timer.start()
        try:
            yield
        except psycopg.errors.QueryCanceled as exc:
            if fired.is_set():
                raise psycopg.errors.QueryCanceled(
                    msg(f"gölge veritabanında {self.statement_timeout_s:g} sn zaman aşımı", f"timed out after {self.statement_timeout_s:g} s in the shadow database")) from exc
            raise
        finally:
            timer.cancel()

    def _relfilenodes(self) -> dict[str, tuple[int, str]]:
        """relation -> (relfilenode, relkind)"""
        rows = self.conn.execute(
            "SELECT n.nspname || '.' || c.relname, c.relfilenode, c.relkind::text FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'm', 'i', 't') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND n.nspname NOT LIKE 'pg\\_toast%%'").fetchall()
        return {name: (node, kind) for name, node, kind in rows}

    def _xact_scans(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT schemaname || '.' || relname, coalesce(seq_scan, 0) + coalesce(idx_scan, 0) "
            "FROM pg_catalog.pg_stat_xact_user_tables").fetchall()
        return dict(rows)

    def _index_names(self, tables: list[Table]) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for t in tables:
            rows = self.admin.execute(
                "SELECT n.nspname, c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE i.indrelid = to_regclass(%s)",
                (f"{qi(t.schema)}.{qi(t.name)}",)).fetchall()
            out |= {(r[0], r[1]) for r in rows}
        return out

    def _size_new_index(self, table: Table, schema: str, index: str) -> None:
        """Statistics and file size for an index that does not exist in production yet."""
        cols = self.admin.execute(
            "SELECT a.attname FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey::int2[]) k(attnum) "
            "LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
            "WHERE i.indexrelid = to_regclass(%s)", (f"{qi(schema)}.{qi(index)}",)).fetchall()
        widths = {s.attname: s.avg_width for s in table.stats if not s.inherited and s.avg_width}
        entry = 8 + 6 + sum(widths.get(c[0], 8) if c[0] else 16 for c in cols)
        rows = max(table.reltuples, 0.0)
        per_page = (self.snapshot.server.block_size - 24) * _BTREE_FILL / entry
        pages = max(1, math.ceil(rows / max(per_page, 1.0))) + 1
        self._restore_relation(schema, index, pages, rows)
        self._extend(schema, index, pages * self.snapshot.server.block_size)

    # ----------------------------------------------------------------- planning

    def explain(self, sql: str, *, generic: bool = False, costs_only: bool = False) -> dict[str, Any]:
        options = "FORMAT JSON, VERBOSE" + (", GENERIC_PLAN" if generic else "")
        with self._watchdog():
            return self.conn.execute(f"EXPLAIN ({options}) {sql}").fetchone()[0][0]

    def _summarize(self) -> None:
        gin = [f"{t.schema}.{i.name}" for t in self.snapshot.tables for i in t.indexes if i.method == "gin"]
        if gin:
            # gincostestimate() reads entry/page counts from the GIN metapage, which VACUUM
            # maintains from real data; they cannot be transferred (prototypes/RESULTS.md).
            self.report.notes.append(Note(
                "GIN_COSTS_APPROXIMATE",
                msg(f"GIN indekslerinin ({', '.join(gin[:5])}{' ...' if len(gin) > 5 else ''}) maliyeti indeksin "
                "kendi metasayfasındaki istatistiklerle hesaplanır ve bunlar veri olmadan aktarılamaz; bu "
                "indeksleri kullanan sorgularda gölge planı canlıdan farklı olabilir (satır tahminleri etkilenmez).", f"The cost of GIN indexes ({', '.join(gin[:5])}{' ...' if len(gin) > 5 else ''}) is computed from "
"statistics in the index's own metapage, which cannot be transferred without data; for queries using "
"these indexes the shadow plan may differ from production (row estimates are not affected)."),
                Severity.WARNING))
        if self.report.failed:
            self.report.notes.append(Note(
                "SHADOW_OBJECTS_FAILED",
                msg(f"{len(self.report.failed)} nesne gölgede oluşturulamadı; bunlara dokunan sorguların "
                "planları canlıdan farklı olabilir: ", f"{len(self.report.failed)} objects could not be created in the shadow; plans of queries touching "
"them may differ from production: ") + "; ".join(self.report.failed[:5])
                + (" ..." if len(self.report.failed) > 5 else ""),
                Severity.WARNING))
            exts = [f.split(":", 1)[0].removeprefix("extension ") for f in self.report.failed
                    if f.startswith("extension ")]
            if exts and not getattr(self.server, "superuser_fallback", False):
                flags = " ".join(f"--shadow-allow-extension {e}" for e in exts)
                self.report.notes.append(Note(
                    "SHADOW_EXTENSION_NOT_ALLOWED",
                    msg(f"Bu eklentiler --shadow-dsn sunucusunda runner rolüyle kurulamadı (trusted değiller): "
                        f"{', '.join(exts)}. Sunucuyu siz yönetiyorsanız açıkça izin verin: {flags}",
                        f"These extensions could not be installed with the runner role on the --shadow-dsn server "
                        f"(they are not trusted): {', '.join(exts)}. If you control the server, allow them "
                        f"explicitly: {flags}"),
                    Severity.WARNING))
        if self.report.skipped:
            self.report.notes.append(Note(
                "SHADOW_OBJECTS_SKIPPED",
                msg("Gölgede yeniden oluşturulmayanlar: ", "Not recreated in the shadow: ") + "; ".join(self.report.skipped[:5])
                + (" ..." if len(self.report.skipped) > 5 else ""),
                Severity.WARNING))
        if self.report.stats_problems:
            self.report.notes.append(Note(
                "STATS_RESTORE_PROBLEMS",
                msg("Şu istatistikler tam aktarılamadı: ", "These statistics could not be transferred completely: ") + ", ".join(self.report.stats_problems[:8]),
                Severity.WARNING))


class ShadowExplainSource:
    """EstimateSource backed by a shadow database (no production connection needed)."""

    name = "shadow"
    # set for each statement by search_path.point_source
    search_path: str | None = None      # None: production's
    names_unsure: str | None = None     # why no estimate is possible

    def __init__(self, shadow: ShadowDatabase) -> None:
        self.shadow = shadow

    def explain(self, sql: str, *, generic: bool) -> dict[str, Any]:
        from preflight.analyzers.estimates import EstimateError, check_explainable

        check_explainable(sql)
        if self.names_unsure is not None:
            raise EstimateError(self.names_unsure)
        try:
            with self.shadow.using_path(self.search_path):
                return self.shadow.explain(sql, generic=generic)
        except psycopg.Error as exc:
            raise EstimateError(str(exc).splitlines()[0]) from exc

    def apply_ddl(self, sql: str, touched: list[str]) -> "DdlEffects":
        with self.shadow.using_path(self.search_path):
            return self.shadow.apply_ddl(sql, touched)
