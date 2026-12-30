"""What refused_types.py, refused_clauses.py and constraint_names.py say beyond the statements of test_against_postgres.py: snapshots
without the new fields, materialized views and domains that the snapshot describes, and tables that a WITH writes to."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script
from preflight.i18n import current, set_language
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

SCHEMA = """
    CREATE TABLE t (id int PRIMARY KEY, a int, b int);
    CREATE TABLE log (x int);
    CREATE MATERIALIZED VIEW empty AS SELECT id FROM t WITH NO DATA;
    CREATE UNIQUE INDEX empty_id ON empty (id);
    CREATE MATERIALIZED VIEW plain AS SELECT id FROM t;
    CREATE DOMAIN positive AS int CONSTRAINT is_positive CHECK (VALUE > 0) NOT NULL;
"""


@pytest.fixture(scope="module")
def snap(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS refused_types")
        conn.execute("CREATE DATABASE refused_types")
    dsn = make_conninfo(admin_dsn, dbname="refused_types")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield take_snapshot(dsn, schemas=["public"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE refused_types WITH (FORCE)")


def _codes(script: str, snapshot, severity: str = "error") -> list[str]:
    sa = analyze_script(script, snapshot).statements[-1]
    return [n.code for n in (sa.locks.notes if sa.locks is not None else []) if n.severity.value == severity]


def test_the_snapshot_has_the_new_fields_and_can_be_stored(snap):
    assert {t.name: t.populated for t in snap.tables} == {"t": None, "log": None, "empty": False, "plain": True}
    positive = next(t for t in snap.types if t.name == "positive")
    assert sorted(positive.domain_constraint_names) == [["is_positive", "c"], ["positive_not_null", "n"]]
    assert Snapshot.from_dict(snap.to_dict()).types == snap.types


@pytest.mark.parametrize("sql, code", [
    ("SELECT * FROM empty", "NOT_POPULATED"),
    ("REFRESH MATERIALIZED VIEW CONCURRENTLY empty", "NOT_POPULATED"),
    ("REFRESH MATERIALIZED VIEW empty; SELECT * FROM empty", None),
    ("REFRESH MATERIALIZED VIEW empty; REFRESH MATERIALIZED VIEW CONCURRENTLY empty", None),
    ("REFRESH MATERIALIZED VIEW CONCURRENTLY plain", "NO_UNIQUE_KEY"),
    ("CREATE UNIQUE INDEX ON plain (id); REFRESH MATERIALIZED VIEW CONCURRENTLY plain", None),
    ("ALTER DOMAIN positive DROP CONSTRAINT nosuch", "DOES_NOT_EXIST"),
    ("ALTER DOMAIN positive DROP CONSTRAINT is_positive", None),
    ("ALTER DOMAIN positive DROP CONSTRAINT positive_not_null", None),
    ("ALTER DOMAIN positive DROP NOT NULL; ALTER DOMAIN positive DROP CONSTRAINT positive_not_null", "DOES_NOT_EXIST"),
])
def test_what_the_snapshot_describes(snap, sql, code):
    assert _codes(sql, snap) == ([code] if code else [])


def test_an_older_snapshot_says_nothing_about_them(snap):
    old = dataclasses.replace(snap, tables=[dataclasses.replace(t, populated=None) for t in snap.tables],
                              types=[dataclasses.replace(t, domain_constraint_names=None) for t in snap.types])
    for sql in ("SELECT * FROM empty", "ALTER DOMAIN positive DROP CONSTRAINT nosuch"):
        assert _codes(sql, old) == []


@pytest.mark.parametrize("sql", [
    "CREATE TABLE n AS WITH d AS (DELETE FROM log RETURNING x) SELECT x FROM d",
    "WITH d AS (DELETE FROM log RETURNING x) SELECT x INTO n FROM d",
])
def test_a_table_that_a_with_writes_to_is_not_a_new_one(snap, sql):
    first, later = analyze_script(f"{sql}; ALTER TABLE log ADD COLUMN y int", snap).statements
    assert {t.table: t.level for t in first.locks.tables}["public.log"] == 3       # ROW EXCLUSIVE
    assert {t.table: t.level for t in later.locks.tables}["public.log"] == 8
    assert not [n for n in later.locks.notes if n.severity.value == "error"]
    assert "DOES_NOT_EXIST" in _codes(f"{sql}; ALTER TABLE log DROP COLUMN nosuch", snap)


def test_a_with_can_have_the_name_of_the_table_it_reads():
    assert [t.name for t in parse("WITH t AS (SELECT * FROM t) SELECT * FROM t").statements[0].tables_read] == ["t"]
    assert parse("WITH RECURSIVE t AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM t) SELECT * FROM t").statements[0].tables_read == []
    assert parse("WITH u AS (SELECT 1 AS n), t AS (SELECT * FROM u) SELECT * FROM t").statements[0].tables_read == []
    # the name ends with the query that has the WITH
    assert [t.name for t in parse("SELECT * FROM (WITH t AS (SELECT 1 AS n) SELECT * FROM t) x, t").statements[0].tables_read] == ["t"]


def test_inheritance_that_would_go_in_a_circle_does_not_stop_the_analysis(snap):
    script = "CREATE TABLE p1 () INHERITS (t); ALTER TABLE t INHERIT p1; ALTER TABLE t ADD CONSTRAINT k CHECK (a > 0); ALTER TABLE p1 DROP CONSTRAINT k"
    codes = [[n.code for n in sa.locks.notes if n.severity.value == "error"] for sa in analyze_script(script, snap).statements]
    assert codes == [[], ["NOT_ALLOWED_HERE"], [], ["INHERITED"]]


@pytest.mark.parametrize("language, text", [("tr", "henüz doldurulmadı"), ("en", "has not been filled yet")])
def test_both_languages(snap, language, text):
    before = current()
    set_language(language)
    try:
        assert any(text in n.message for n in analyze_script("SELECT * FROM empty", snap).statements[-1].locks.notes)
    finally:
        set_language(before)
