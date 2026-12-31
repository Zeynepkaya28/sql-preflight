"""``preflight rollback`` writes the old values back: types without "=", UNIQUE columns whose values move from row to row, and columns that the
script adds, renames or drops. Each script is run on PostgreSQL 18 and undone with the generated one."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.metadata.connection import connect_readonly
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse


@pytest.fixture
def database(admin_dsn):
    def drop():
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE IF EXISTS rollback_values WITH (FORCE)")

    def make(schema):
        drop()
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("CREATE DATABASE rollback_values")
        own = make_conninfo(admin_dsn, dbname="rollback_values")
        with psycopg.connect(own, autocommit=True) as conn:
            conn.execute(schema)
            conn.execute("ANALYZE")
        return own
    yield make
    drop()


def _plan(dsn, script):
    snap = take_snapshot(dsn, schemas=["public"], measure_throughput=False)
    with connect_readonly(dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(script).statements)


def _codes(plan):
    return {n.code for p in plan.plans for n in p.notes}


def _round_trip(dsn, script):
    """Runs the script and its rollback; the rows before, between and after."""
    plan = _plan(dsn, script)
    assert any(p.supported for p in plan.plans), _codes(plan)
    body = "\n".join(line for line in plan.script.splitlines() if not line.startswith("\\"))
    with psycopg.connect(dsn, autocommit=True) as conn:
        def rows():
            return conn.execute("SELECT t::text FROM t ORDER BY 1").fetchall()
        before = rows()
        conn.execute(script)
        between = rows()
        conn.execute(body)
        return before, between, rows(), plan


@pytest.mark.parametrize("kind, old, new", [
    ("json", "'1'", "'2'"),
    ("xml", "'<a/>'", "'<b/>'"),
    ("point", "'(1,1)'", "'(2,2)'"),
    ("json[]", "ARRAY['1'::json]", "ARRAY['2'::json]"),
    ("box", "'(1,1),(0,0)'", "'(2,2),(1,1)'"),         # the same area: "=" says they are equal
    ("numeric", "1.50", "2.5"),
])
def test_types_without_an_equality(database, kind, old, new):
    dsn = database(f"CREATE TABLE t (id int PRIMARY KEY, v {kind}); INSERT INTO t VALUES (1, {old}), (2, NULL)")
    before, between, after, _ = _round_trip(dsn, f"UPDATE t SET v = {new}")
    assert before != between
    assert after == before


def test_a_value_changed_since_is_kept_for_a_type_without_an_equality(database):
    dsn = database("CREATE TABLE t (id int PRIMARY KEY, v json); INSERT INTO t VALUES (1, '1'), (2, '1')")
    script = _plan(dsn, "UPDATE t SET v = '2'").script
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("UPDATE t SET v = '2'")
        conn.execute("UPDATE t SET v = '3' WHERE id = 2")
        conn.execute("\n".join(line for line in script.splitlines() if not line.startswith("\\")))
        assert conn.execute("SELECT v::text FROM t ORDER BY id").fetchall() == [("1",), ("3",)]


NUMBERS = "INSERT INTO t (id, pos) SELECT g, g FROM generate_series(1, 6) g"


@pytest.mark.parametrize("schema, script", [
    ("CREATE TABLE t (id int PRIMARY KEY, pos int UNIQUE);" + NUMBERS, "UPDATE t SET pos = pos - 1"),
    ("CREATE TABLE t (id int PRIMARY KEY, pos int UNIQUE DEFERRABLE);" + NUMBERS, "UPDATE t SET pos = 7 - pos"),
    ("CREATE TABLE t (id int PRIMARY KEY, pos int, g int NOT NULL DEFAULT 1, UNIQUE (g, pos));" + NUMBERS, "UPDATE t SET pos = pos - 1"),
])
def test_values_that_move_in_a_unique_column(database, schema, script):
    before, between, after, plan = _round_trip(database(schema), script)
    assert before != between
    assert after == before
    assert "ROLLBACK_UNIQUE_ORDER" not in _codes(plan)


def test_an_expression_index_on_a_changed_column_is_reported(database):
    dsn = database("CREATE TABLE t (id int PRIMARY KEY, pos int); CREATE UNIQUE INDEX ON t ((pos * 2));" + NUMBERS)
    assert "ROLLBACK_UNIQUE_ORDER" in _codes(_plan(dsn, "UPDATE t SET pos = pos - 1"))


@pytest.mark.parametrize("script, code", [
    ("ALTER TABLE t ADD COLUMN z int; UPDATE t SET z = 1", "ROLLBACK_COLUMN_UNKNOWN"),
    ("ALTER TABLE t RENAME v TO z; UPDATE t SET z = 5", "ROLLBACK_COLUMN_CHANGED"),
    ("ALTER TABLE t RENAME v TO x; ALTER TABLE t RENAME w TO v; UPDATE t SET v = 5", "ROLLBACK_COLUMN_CHANGED"),
    ("ALTER TABLE t ALTER v TYPE bigint; UPDATE t SET v = 5", "ROLLBACK_COLUMN_CHANGED"),
])
def test_columns_that_the_script_changes_first(database, script, code):
    plan = _plan(database("CREATE TABLE t (id int PRIMARY KEY, v int, w int); INSERT INTO t VALUES (1, 1, 2)"), script)
    assert not plan.plans[-1].supported
    assert code in _codes(plan)


def test_a_column_that_the_script_changes_later_is_a_warning(database):
    plan = _plan(database("CREATE TABLE t (id int PRIMARY KEY, v int); INSERT INTO t VALUES (1, 1)"),
                 "UPDATE t SET v = 5; ALTER TABLE t DROP v")
    assert plan.plans[0].supported
    assert "ROLLBACK_COLUMN_CHANGED" in _codes(plan)
