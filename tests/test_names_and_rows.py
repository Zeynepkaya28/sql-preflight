"""Heavy locks taken inside triggers, types the script renames, names with a dot, two unique keys on the same columns, and tables without rows.
Each case was measured on PostgreSQL 18: the test runs the script and compares whether it fails and which tables it locks."""

from __future__ import annotations

import copy

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script
from preflight.metadata.snapshot import take_snapshot

SCHEMA = """
    CREATE TABLE other (id int);
    CREATE TABLE parent (id int PRIMARY KEY);
    CREATE TABLE child (id int REFERENCES parent);
    CREATE MATERIALIZED VIEW mv AS SELECT id FROM other;
    CREATE TABLE t_truncate (id int); CREATE TABLE t_cascade (id int); CREATE TABLE t_refresh (id int); CREATE TABLE t_lock (id int); CREATE TABLE t_temp (id int);
    CREATE FUNCTION f_truncate() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN TRUNCATE other; RETURN NEW; END';
    CREATE FUNCTION f_cascade() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN TRUNCATE parent CASCADE; RETURN NEW; END';
    CREATE FUNCTION f_refresh() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN REFRESH MATERIALIZED VIEW mv; RETURN NEW; END';
    CREATE FUNCTION f_lock() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN LOCK TABLE other IN SHARE MODE; RETURN NEW; END';
    CREATE FUNCTION f_temp() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN CREATE TEMP TABLE IF NOT EXISTS tmp(a int); TRUNCATE tmp; RETURN NEW; END';
    CREATE TRIGGER g AFTER INSERT ON t_truncate FOR EACH ROW EXECUTE FUNCTION f_truncate();
    CREATE TRIGGER g AFTER INSERT ON t_cascade FOR EACH ROW EXECUTE FUNCTION f_cascade();
    CREATE TRIGGER g AFTER INSERT ON t_refresh FOR EACH ROW EXECUTE FUNCTION f_refresh();
    CREATE TRIGGER g AFTER INSERT ON t_lock FOR EACH ROW EXECUTE FUNCTION f_lock();
    CREATE TRIGGER g AFTER INSERT ON t_temp FOR EACH ROW EXECUTE FUNCTION f_temp();

    CREATE TYPE st AS ENUM ('a', 'b');
    CREATE TABLE uses (id int, s st);
    INSERT INTO uses VALUES (1, 'a');

    CREATE TABLE users (id int PRIMARY KEY, a int, b int);
    INSERT INTO users SELECT g, g, g FROM generate_series(1, 50) g;
    CREATE INDEX "users.idx" ON users (a);
    CREATE UNIQUE INDEX "users.u" ON users (b);
    CREATE TABLE "my.table" (id int PRIMARY KEY, "a.b" int);
    CREATE FUNCTION tf() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END';
    CREATE TRIGGER "tr.g" BEFORE INSERT ON "my.table" FOR EACH ROW EXECUTE FUNCTION tf();
    CREATE TYPE "ty.p" AS ENUM ('a');
    CREATE TABLE dotted (x "ty.p");

    CREATE TABLE p2 (k int, CONSTRAINT p2_a UNIQUE (k));
    ALTER TABLE p2 ADD CONSTRAINT p2_b UNIQUE (k);
    CREATE TABLE c2 (k int CONSTRAINT c2_fk REFERENCES p2 (k));
    CREATE TABLE p3 (k int);
    CREATE UNIQUE INDEX p3_i ON p3 (k);
    CREATE UNIQUE INDEX p3_j ON p3 (k);
    CREATE TABLE c3 (k int CONSTRAINT c3_fk REFERENCES p3 (k));

    CREATE TABLE full_t (id int, v int);
    INSERT INTO full_t SELECT g, NULLIF(g % 5, 0) FROM generate_series(1, 100) g;
    ANALYZE;
    CREATE TABLE empty_t (id int, v int);
    CREATE TABLE never_analyzed (id int, v int);
    INSERT INTO never_analyzed VALUES (1, 1);
"""


@pytest.fixture(scope="module")
def dsn(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS names_and_rows")
        conn.execute("CREATE DATABASE names_and_rows")
    own = make_conninfo(admin_dsn, dbname="names_and_rows")
    with psycopg.connect(own, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield own
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE names_and_rows WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(dsn):
    return take_snapshot(dsn, schemas=["public"], measure_throughput=False)


def _last(script, snapshot):
    return analyze_script(script, snapshot).statements[-1]


def _notes(sa, severity=None):
    found = [n for part in (sa, sa.impact, sa.locks) if part is not None for n in part.notes] + (sa.migration.findings if sa.migration is not None else [])
    return {n.code for n in found if severity in (None, n.severity.value)}


def _levels(sa) -> dict[str, int]:
    return {lock.table: int(lock.level) for lock in sa.locks.tables}


def _fails(dsn, script) -> bool:
    with psycopg.connect(dsn) as conn:
        try:
            conn.execute(script)
        except psycopg.Error:
            return True
        finally:
            conn.rollback()
    return False


MODES = ["", "AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock",
         "AccessExclusiveLock"]


def _held(dsn, statement) -> dict[str, int]:
    with psycopg.connect(dsn) as conn:
        conn.execute(statement)
        rows = conn.execute(
            "SELECT 'public.' || c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = pg_backend_pid() AND c.relkind IN ('r', 'p', 'm') AND c.relnamespace = 'public'::regnamespace").fetchall()
        conn.rollback()
    held: dict[str, int] = {}
    for table, mode in rows:
        held[table] = max(held.get(table, 0), MODES.index(mode))
    return held


# ------------------------------------------------------------------ 1. locks inside triggers


@pytest.mark.parametrize("statement, table", [
    ("INSERT INTO t_truncate VALUES (1)", "public.other"),
    ("INSERT INTO t_cascade VALUES (1)", "public.child"),
    ("INSERT INTO t_refresh VALUES (1)", "public.mv"),
    ("INSERT INTO t_lock VALUES (1)", "public.other"),
])
def test_locks_of_statements_inside_triggers(dsn, snap, statement, table):
    sa, held = _last(statement, snap), _held(dsn, statement)
    ours = _levels(sa)
    assert ours[table] >= held[table] >= 5
    assert all(ours.get(t, 0) >= level for t, level in held.items())
    assert "STRONG_LOCK_IN_FUNCTION" in _notes(sa)


def test_a_temporary_table_inside_a_trigger_is_no_strong_lock(snap):
    assert "STRONG_LOCK_IN_FUNCTION" not in _notes(_last("INSERT INTO t_temp VALUES (1)", snap))


# ------------------------------------------------------------------ 2. renamed types

NEW_ENUM = "ALTER TYPE st RENAME TO st_old; CREATE TYPE st AS ENUM ('a', 'b', 'c'); "


@pytest.mark.parametrize("script", [
    NEW_ENUM + "ALTER TABLE uses ALTER s TYPE st USING s::text::st; DROP TYPE st_old",
    NEW_ENUM + "ALTER TABLE uses ALTER s TYPE st USING s::text::st; INSERT INTO uses VALUES (2, 'c')",
    NEW_ENUM + "DROP TYPE st_old",
    NEW_ENUM + "INSERT INTO uses VALUES (2, 'c')",
    NEW_ENUM + "DROP TYPE st",
    "ALTER TYPE st RENAME TO st_old; DROP TYPE st",
    "ALTER TYPE st RENAME TO st_old; CREATE TYPE st_old AS ENUM ('x')",
    "ALTER TYPE st RENAME TO st_old; INSERT INTO uses VALUES (2, 'b')",
])
def test_renamed_types(dsn, snap, script):
    assert bool(_notes(_last(script, snap), "error")) == _fails(dsn, script)


# ------------------------------------------------------------------ 3. names with a dot


@pytest.mark.parametrize("statement", [
    'DROP INDEX "users.idx"',
    'DROP INDEX public."users.idx"',
    'REINDEX INDEX "users.idx"',
    'ALTER INDEX "users.idx" RENAME TO "users.idx2"',
    'ALTER TABLE users ADD CONSTRAINT "users.uq" UNIQUE USING INDEX "users.u"',
    'CLUSTER users USING "users.idx"',
    'INSERT INTO "my.table" (id, "a.b") VALUES (1, 2)',
    'UPDATE "my.table" SET "a.b" = 1 WHERE id = 1',
    'DROP TRIGGER "tr.g" ON "my.table"',
    'DROP TYPE "ty.p" CASCADE',
])
def test_names_with_a_dot(dsn, snap, statement):
    sa, held = _last(statement, snap), _held(dsn, statement)
    assert not _notes(sa) & {"INDEX_NOT_IN_SNAPSHOT", "TABLE_NOT_IN_SNAPSHOT", "LOCKS_UNKNOWN"}
    assert not _notes(sa, "error")
    ours = _levels(sa)
    assert all(ours.get(t, 0) >= level for t, level in held.items())


@pytest.mark.parametrize("script", [
    'DROP INDEX "nope.idx"',
    'DROP INDEX "users.idx"; DROP INDEX "users.idx"',
    'ALTER INDEX "users.idx" RENAME TO "q.r"; DROP INDEX "users.idx"',
    'ALTER INDEX "users.idx" RENAME TO "q.r"; DROP INDEX "q.r"',
    'INSERT INTO "my.table" (id, nope) VALUES (1, 2)',
    'DROP TRIGGER "tr.h" ON "my.table"',
    'DROP TYPE "ty.p"',
    'ALTER TYPE "ty.p" RENAME TO "ty.q"; DROP TYPE "ty.q"',
    'CREATE DOMAIN "d.d" AS int; DROP DOMAIN "d.d"',
])
def test_a_missing_name_with_a_dot_is_an_error(dsn, snap, script):
    sa = _last(script, snap)
    said = bool(_notes(sa, "error")) or "INDEX_NOT_IN_SNAPSHOT" in _notes(sa)
    assert said == _fails(dsn, script)


# ------------------------------------------------------------------ 4. two unique keys on the same columns


@pytest.mark.parametrize("script", [
    "ALTER TABLE p2 DROP CONSTRAINT p2_a",
    "ALTER TABLE p2 DROP CONSTRAINT p2_b",
    "ALTER TABLE p2 RENAME CONSTRAINT p2_b TO z; ALTER TABLE p2 DROP CONSTRAINT z",
    "ALTER TABLE p2 RENAME TO p9; ALTER TABLE p9 DROP CONSTRAINT p2_b",
    "DROP INDEX p3_i",
    "DROP INDEX p3_j",
    "ALTER INDEX p3_i RENAME TO zz; DROP INDEX zz",
    "ALTER INDEX p3_j RENAME TO zz; DROP INDEX zz",
])
def test_the_key_that_a_foreign_key_depends_on(dsn, snap, script):
    sa = _last(script, snap)
    assert bool(_notes(sa, "error")) == _fails(dsn, script)
    assert "CONSTRAINT_MAY_BE_REFERENCED" not in _notes(sa)


@pytest.mark.parametrize("statement, child, dropped", [
    ("ALTER TABLE p2 DROP CONSTRAINT p2_a CASCADE", "public.c2", True),
    ("ALTER TABLE p2 DROP CONSTRAINT p2_b CASCADE", "public.c2", False),
    ("DROP INDEX p3_i CASCADE", "public.c3", True),
    ("DROP INDEX p3_j CASCADE", "public.c3", False),
])
def test_cascade_drops_only_the_foreign_keys_of_that_key(dsn, snap, statement, child, dropped):
    sa = _last(statement, snap)
    assert ("CASCADE_DROPS_FOREIGN_KEYS" in _notes(sa)) == dropped == (child in _levels(sa)) == (child in _held(dsn, statement))


def test_a_snapshot_without_the_index_of_the_foreign_key_still_warns(snap):
    old = copy.deepcopy(snap)
    for fk in old.foreign_keys:
        fk.ref_index = None
    for statement in ("ALTER TABLE p2 DROP CONSTRAINT p2_b", "DROP INDEX p3_j"):
        assert "CONSTRAINT_MAY_BE_REFERENCED" in _notes(_last(statement, old))


# ------------------------------------------------------------------ 8. tables without rows


@pytest.mark.parametrize("script, code", [
    ("ALTER TABLE never_analyzed ADD c int NOT NULL", "MAY_FAIL_NOT_NULL"),       # its rows could all be deleted ones
    ("ALTER TABLE empty_t ADD c int NOT NULL", None),
    ("ALTER TABLE empty_t ALTER v SET NOT NULL", None),
    ("INSERT INTO empty_t VALUES (1, 1); ALTER TABLE empty_t ADD c int NOT NULL", "WILL_FAIL_NOT_NULL"),
    ("ALTER TABLE full_t ADD c int NOT NULL", "WILL_FAIL_NOT_NULL"),
    ("ALTER TABLE full_t ALTER v SET NOT NULL", "WILL_FAIL_NULLS"),
    ("TRUNCATE full_t; ALTER TABLE full_t ADD c int NOT NULL", None),
    ("TRUNCATE full_t; ALTER TABLE full_t ALTER v SET NOT NULL", None),
    ("DELETE FROM full_t; ALTER TABLE full_t ADD c int NOT NULL", None),
    ("ALTER TABLE full_t ADD c int NOT NULL DEFAULT 1", None),
    ("ALTER TABLE full_t ADD c serial NOT NULL", None),
    ("CREATE TABLE n (id int); ALTER TABLE n ADD c int NOT NULL", None),
])
def test_not_null_and_the_rows_there_are(dsn, snap, script, code):
    codes = _notes(_last(script, snap)) & {"WILL_FAIL_NOT_NULL", "WILL_FAIL_NULLS", "MAY_FAIL_NOT_NULL", "MAY_FAIL_NULLS"}
    assert codes == ({code} if code else set())
    if code is None or code.startswith("WILL"):
        assert _fails(dsn, script) == (code is not None)
