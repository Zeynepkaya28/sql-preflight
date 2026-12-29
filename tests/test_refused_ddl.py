"""What refused_ddl.py and refused_shape.py say, beyond the statements of test_against_postgres.py: when a new enum label can
be used, what an older snapshot changes, and that a rolled back change is forgotten. Measured on PostgreSQL 18."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import take_snapshot

SCHEMA = """
    CREATE TYPE st AS ENUM ('a', 'b');
    CREATE TABLE t (id int PRIMARY KEY, st st, txt text, n int, at timestamptz);
    CREATE TABLE g (a int, b int GENERATED ALWAYS AS (a * 2) VIRTUAL, c int GENERATED ALWAYS AS IDENTITY);
    CREATE TABLE par (a int NOT NULL CONSTRAINT par_ck CHECK (a > 0)) PARTITION BY RANGE (a);
    CREATE TABLE no_check (a int NOT NULL); CREATE TABLE with_check (a int NOT NULL CONSTRAINT par_ck CHECK (a > 0));
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    from psycopg.conninfo import make_conninfo

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS refused_ddl")
        conn.execute("CREATE DATABASE refused_ddl")
    dsn = make_conninfo(admin_dsn, dbname="refused_ddl")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE refused_ddl WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["public"], measure_throughput=False)


def _last(script: str, snapshot, code: str) -> list[str]:
    """The severities of a note of the last statement."""
    last = analyze_script(script, snapshot).statements[-1]
    return [n.severity.value for n in (last.locks.notes if last.locks is not None else []) if n.code == code]


def _fails(dsn: str, script: str) -> str | None:
    """The error of a script that is run statement by statement, as psql does; the enum is put back afterwards."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            for statement in script.split(";"):
                conn.execute(statement)
        except psycopg.Error as error:
            return error.sqlstate
        finally:
            conn.execute("ROLLBACK")
            conn.execute("DROP TABLE IF EXISTS x; DROP TYPE IF EXISTS fresh")
            conn.execute("ALTER TABLE t ALTER st TYPE text; DROP TYPE st; CREATE TYPE st AS ENUM ('a', 'b'); ALTER TABLE t ALTER st TYPE st USING st::st")
    return None


@pytest.mark.parametrize("script, sqlstate, severity", [
    ("BEGIN; ALTER TYPE st ADD VALUE 'c'; SELECT * FROM t WHERE st = 'c'", "55P04", ["error"]),
    ("BEGIN; ALTER TYPE st ADD VALUE 'c'; COMMIT; SELECT * FROM t WHERE st = 'c'", None, []),
    ("ALTER TYPE st ADD VALUE 'c'; BEGIN; SELECT * FROM t WHERE st = 'c'", None, []),
    ("ALTER TYPE st ADD VALUE 'c'; SELECT * FROM t WHERE st = 'c'", None, ["warning"]),
    ("BEGIN; ALTER TYPE st ADD VALUE 'c'; ALTER TYPE st RENAME VALUE 'c' TO 'd'; SELECT * FROM t WHERE st = 'd'", "55P04", ["error"]),
    ("BEGIN; ALTER TYPE st ADD VALUE IF NOT EXISTS 'a'; SELECT * FROM t WHERE st = 'a'", None, []),
    ("BEGIN; CREATE TYPE fresh AS ENUM ('a'); ALTER TYPE fresh ADD VALUE 'b'; SELECT 'b'::fresh", None, []),
    ("BEGIN; ALTER TYPE st ADD VALUE 'c'; SELECT * FROM t WHERE st::text = 'c'", None, []),
])
def test_a_new_enum_label_can_be_used_after_its_transaction(db, snap, script, sqlstate, severity):
    assert _fails(db, script) == sqlstate
    assert _last(script, snap, "NEW_ENUM_VALUE") == severity


def test_what_is_rolled_back_is_forgotten(snap):
    add = "ALTER TYPE st ADD VALUE 'c'"
    assert _last(f"BEGIN; {add}; ROLLBACK; {add}", snap, "ALREADY_EXISTS") == []
    assert _last(f"BEGIN; {add}; COMMIT; {add}", snap, "ALREADY_EXISTS") == ["error"]
    assert _last(f"BEGIN; SAVEPOINT s; {add}; ROLLBACK TO s; SELECT * FROM t WHERE st = 'c'", snap, "INVALID_VALUE") == ["error"]
    drop = "ALTER TABLE g ALTER c DROP IDENTITY"
    insert = "INSERT INTO g (a, c) VALUES (1, 2)"
    assert _last(f"BEGIN; {drop}; ROLLBACK; {insert}", snap, "COLUMN_STATE") == ["error"]
    assert _last(f"BEGIN; {drop}; COMMIT; {insert}", snap, "COLUMN_STATE") == []


def test_an_operator_of_the_database_makes_a_missing_one_only_possible(snap):
    sql = "SELECT txt + n FROM t"
    assert snap.own_arithmetic is False and _last(sql, snap, "TYPE_MISMATCH") == ["error"]
    for own in (True, None):
        assert _last(sql, dataclasses.replace(snap, own_arithmetic=own), "TYPE_MISMATCH") == ["warning"]
    data = snap.to_dict()
    data.pop("own_arithmetic")              # a snapshot from before 0.4.55
    assert _last(sql, Snapshot.from_dict(data), "TYPE_MISMATCH") == ["warning"]


def test_the_snapshot_notices_an_added_arithmetic_operator(db):
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("CREATE OPERATOR + (LEFTARG = text, RIGHTARG = text, FUNCTION = textcat)")
        try:
            found = take_snapshot(db, schemas=["public"], measure_throughput=False)
            assert (found.own_operators, found.own_arithmetic) == (False, True)
        finally:
            conn.execute("DROP OPERATOR + (text, text)")
        conn.execute("CREATE EXTENSION pg_trgm")        # its % between texts is never judged
        try:
            found = take_snapshot(db, schemas=["public"], measure_throughput=False)
            assert found.own_arithmetic is False and _last("SELECT txt % txt FROM t", found, "TYPE_MISMATCH") == []
        finally:
            conn.execute("DROP EXTENSION pg_trgm")


def test_a_partition_needs_the_check_constraints_of_its_parent(db, snap):
    for table, expected in (("no_check", ["error"]), ("with_check", [])):
        sql = f"ALTER TABLE par ATTACH PARTITION {table} FOR VALUES FROM (1) TO (5)"
        with psycopg.connect(db) as conn:
            if expected:
                with pytest.raises(psycopg.errors.DatatypeMismatch, match="missing constraint"):
                    conn.execute(sql)
            else:
                conn.execute(sql)
            conn.rollback()
        assert _last(sql, snap, "COLUMNS_DIFFER") == expected


def test_a_function_named_like_an_aggregate_is_not_taken_for_one(snap):
    sql = "SELECT txt, max(n, 1) FROM t"
    assert _last("SELECT txt, max(n) FROM t", snap, "NOT_GROUPED") == ["error"]
    script = f"CREATE FUNCTION max(int, int) RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT 1'; {sql}"
    assert _last(script, snap, "NOT_GROUPED") == []


def test_after_a_statement_with_an_unknown_effect_a_refusal_is_only_possible(snap):
    assert _last("DO $$ BEGIN PERFORM 1; END $$; CREATE INDEX ON g (b)", snap, "COLUMN_STATE") == ["warning"]
    assert _last("CREATE INDEX ON g (b)", snap, "COLUMN_STATE") == ["error"]
