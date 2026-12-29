"""What refused_calls.py, refused_index.py and refused_options.py say, beyond the statements of test_against_postgres.py:
what the database has added to PostgreSQL's own casts and operator classes, what an older snapshot changes, functions of the
script, and the locks found missing in the same comparison. Measured on PostgreSQL 18."""

from __future__ import annotations

import dataclasses
import random

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script, catalog
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import take_snapshot

SCHEMA = """
    CREATE TYPE st AS ENUM ('a', 'b'); CREATE DOMAIN whole AS int;
    CREATE TABLE t (id int PRIMARY KEY, st st, v varchar(10), txt text, n int, j json, w whole);
    CREATE TABLE f (id int CONSTRAINT f_fk REFERENCES t);
    CREATE TABLE m (a int) PARTITION BY RANGE (a); CREATE TABLE m1 PARTITION OF m FOR VALUES FROM (0) TO (10);
    CREATE FUNCTION own(a int, b int DEFAULT 1) RETURNS text LANGUAGE sql AS 'SELECT ''x''';
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS refused_calls")
        conn.execute("CREATE DATABASE refused_calls")
    dsn = make_conninfo(admin_dsn, dbname="refused_calls")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE refused_calls WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["public"], measure_throughput=False)


def _last(script: str, snapshot) -> list[tuple[str, str]]:
    last = analyze_script(script, snapshot).statements[-1]
    notes = [n for part in (last.locks, last.impact) if part is not None for n in part.notes]
    return [(n.code, n.severity.value) for n in notes if n.code in {"TYPE_MISMATCH", "NO_OPERATOR_CLASS", "INVALID_VALUE", "DOES_NOT_EXIST"}]


def _with(db: str, setup: str, undo: str, *scripts: str) -> tuple[Snapshot, list[bool]]:
    """The snapshot of the changed database, and whether PostgreSQL runs each script there."""
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute(setup)
        try:
            runs = []
            for script in scripts:
                try:
                    with conn.transaction(force_rollback=True):
                        conn.execute(script)
                    runs.append(True)
                except psycopg.Error:
                    runs.append(False)
            return take_snapshot(db, schemas=["public"], measure_throughput=False), runs
        finally:
            conn.execute(undo)


def test_a_cast_to_an_enum_makes_an_assignment_possible(db, snap):
    sql = "UPDATE t SET st = v"
    assert _last(sql, snap) == [("TYPE_MISMATCH", "error")]
    found, runs = _with(db, "CREATE CAST (varchar AS st) WITH INOUT AS IMPLICIT", "DROP CAST (varchar AS st)", sql)
    assert runs == [True] and _last(sql, found) == [("TYPE_MISMATCH", "warning")]
    data = found.to_dict()
    data["own_operators"] = False           # what a version before 0.4.56 wrote for the same database
    data.pop("own_operator_classes")
    assert _last(sql, Snapshot.from_dict(data)) == [("TYPE_MISMATCH", "warning")]


def test_an_operator_class_of_the_database_is_used(db, snap):
    sql = "CREATE INDEX ON t USING gist (n)"
    assert _last(sql, snap) == [("NO_OPERATOR_CLASS", "error")]
    assert _last(f"CREATE EXTENSION btree_gist; {sql}", snap) == [("NO_OPERATOR_CLASS", "warning")]
    assert _last(sql, dataclasses.replace(snap, own_operator_classes=None)) == [("NO_OPERATOR_CLASS", "warning")]
    found, runs = _with(db, "CREATE EXTENSION btree_gist", "DROP EXTENSION btree_gist", sql, "CREATE INDEX ON t USING gist (j)")
    assert runs == [True, False]
    assert (_last(sql, found), _last("CREATE INDEX ON t USING gist (j)", found)) == ([], [("NO_OPERATOR_CLASS", "error")])


@pytest.mark.parametrize("sql, expected", [
    ("SELECT own(1), own(1, 2), own(n, w), own('5') FROM t", []),
    ("SELECT own('x')", [("INVALID_VALUE", "error")]),
    ("SELECT own()", [("TYPE_MISMATCH", "error")]),
    ("SELECT own(1, 2, 3)", [("TYPE_MISMATCH", "error")]),
    ("SELECT own(txt) FROM t", [("TYPE_MISMATCH", "error")]),
    ("SELECT own(1) + 1", [("TYPE_MISMATCH", "error")]),
    ("CREATE FUNCTION own(a text) RETURNS text LANGUAGE sql AS 'SELECT a'; SELECT own(txt) FROM t", []),
    ("ALTER FUNCTION own(int, int) RENAME TO other; SELECT other(txt) FROM t", []),
    ("DROP FUNCTION own(int, int); CREATE FUNCTION own(a text) RETURNS text LANGUAGE sql AS 'SELECT a'; SELECT own(1)", []),
])
def test_the_functions_of_the_database_and_the_script(snap, sql, expected):
    assert _last(sql, snap) == expected


def test_a_snapshot_without_the_other_functions_says_nothing(snap):
    assert _last("SELECT upper(5)", snap) == [("TYPE_MISMATCH", "error")]
    assert _last("SELECT upper(5)", dataclasses.replace(snap, other_functions=None)) == []


@pytest.mark.parametrize("script, missing", [
    ("ALTER TABLE f ALTER CONSTRAINT f_fk NOT ENFORCED; ALTER TABLE f ALTER CONSTRAINT f_fk ENFORCED", {"public.t": 6}),
    ("CREATE VIEW x AS SELECT * FROM t FOR UPDATE", {"public.t": 2}),
    ("CREATE INDEX i ON ONLY m (a); CREATE INDEX i1 ON m1 (a); ALTER INDEX i ATTACH PARTITION i1", {"public.m": 1, "public.m1": 1}),
])
def test_locks_that_were_missing(db, snap, script, missing):
    *before, last = script.split("; ")
    held = "SELECT c.oid::regclass::text, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE l.pid = pg_backend_pid()"
    with psycopg.connect(db) as conn:
        for sql in before:
            conn.execute(sql)
        already = set(conn.execute(held).fetchall())
        conn.execute(last)
        taken = {name for name, _ in set(conn.execute(held).fetchall()) - already}
        conn.rollback()
    listed = {lock.table: lock.level for lock in analyze_script(script, snap).statements[-1].locks.tables}
    for name, level in missing.items():
        assert listed.get(name) == level
        assert name.removeprefix("public.") in taken or len(before) == 2        # locked by the CREATE INDEX already


def test_casts_and_assignments_exist_when_postgresql_says_so(db):
    """A sample of all pairs of types; the vector types are arrays that are not judged."""
    names = [t for t in catalog.types().values() if t.kind != "p" and not t.name.startswith("pg_") and "cstring" not in t.name
             and "int2vector" not in t.name and "oidvector" not in t.name and "gtsvector" not in t.name]
    pairs = random.Random(18).sample([(a, b) for a in names for b in names], 1500)
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("CREATE TEMP TABLE every (" + ", ".join(f'"{t.name}" {t.shown}' for t in names) + ")")
        for a, b in pairs:
            for sql, expected in ((f"SELECT NULL::{a.shown}::{b.shown}", catalog.castable(a.name, b.name)),
                                  (f'INSERT INTO every ("{b.name}") SELECT NULL::{a.shown}', catalog.assignable(a.name, b.name))):
                try:
                    conn.execute(f"EXPLAIN {sql}", prepare=False)
                    exists = True
                except psycopg.Error:
                    exists = False
                assert exists == expected, sql


@pytest.mark.parametrize("language, text", [("en", "There is no function upper(integer)"), ("tr", "upper(integer) diye bir fonksiyon yok")])
def test_both_languages(snap, language, text):
    from preflight import i18n

    before = i18n.current()
    i18n.set_language(language)
    try:
        last = analyze_script("SELECT upper(5)", snap).statements[-1]
        assert any(text in n.message for n in last.locks.notes)
    finally:
        i18n.set_language(before)


@pytest.mark.parametrize("sql", ["ALTER TABLE t SET (timescaledb.compress)", "CREATE INDEX ON t (n) WITH (timescaledb.transaction_per_chunk)",
                                 "CREATE TABLE x (a int) WITH (tsdb.hypertable)"])
def test_parameters_of_an_extension(db, snap, sql):
    """PostgreSQL refuses them; TimescaleDB takes them before PostgreSQL sees them."""
    from preflight.metadata.models import Extension

    def severities(snapshot):
        return [n.severity.value for n in analyze_script(sql, snapshot).statements[-1].locks.notes if n.code == "WRONG_OPTION"]

    with psycopg.connect(db) as conn, pytest.raises(psycopg.errors.InvalidParameterValue):
        conn.execute(sql)
    assert snap.extensions == [] and severities(snap) == ["error"]
    assert severities(dataclasses.replace(snap, extensions=[Extension("timescaledb", "2.20", "public")])) == ["warning"]
