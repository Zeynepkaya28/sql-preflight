"""A table that the script renames or moves to another schema: its rows, foreign keys, triggers, sequences and publications go along, and
what is asked of production uses the name that production has. The locks are compared with PostgreSQL's in test_against_postgres.py."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script
from preflight.analyzers.estimates import LiveExplainSource
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.analyzers.verify_data import DataVerifier
from preflight.metadata.connection import connect_readonly
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

SCHEMA = """
    CREATE SCHEMA other;
    CREATE TABLE parent (id int PRIMARY KEY);
    CREATE TABLE child (id int PRIMARY KEY, parent_id int CONSTRAINT child_fk REFERENCES parent ON DELETE CASCADE);
    CREATE TABLE small (id int PRIMARY KEY, parent_id int);
    CREATE TABLE near_limit (id serial PRIMARY KEY);
    CREATE TABLE published (id int);
    CREATE PUBLICATION pub FOR TABLE published;
    INSERT INTO parent SELECT generate_series(1, 2000);
    INSERT INTO child SELECT g, g FROM generate_series(1, 2000) g;
    INSERT INTO small VALUES (1, 1), (2, 2);
    SELECT setval('near_limit_id_seq', 2100000000);
    ANALYZE;
"""
SWAP = "ALTER TABLE child RENAME TO tmp; ALTER TABLE small RENAME TO child; ALTER TABLE tmp RENAME TO small;"


@pytest.fixture(scope="module")
def dsn(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS renamed_tables")
        conn.execute("CREATE DATABASE renamed_tables")
    own = make_conninfo(admin_dsn, dbname="renamed_tables")
    with psycopg.connect(own, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield own
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE renamed_tables WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(dsn):
    return take_snapshot(dsn, schemas=["public", "other"], measure_throughput=False)


def _last(script: str, snapshot, source=None):
    return analyze_script(script, snapshot, source).statements[-1]


def _codes(sa) -> set[str]:
    return {n.code for part in (sa, sa.impact, sa.locks) if part is not None for n in part.notes}


@pytest.mark.parametrize("script, table, rows", [
    ("ALTER TABLE child RENAME TO child_old; DELETE FROM child_old", "public.child_old", 2000),
    ("ALTER TABLE child SET SCHEMA other; DELETE FROM other.child", "other.child", 2000),
    ("ALTER SCHEMA other RENAME TO o2; ALTER TABLE child SET SCHEMA o2; DELETE FROM o2.child", "o2.child", 2000),
    ("ALTER TABLE child SET SCHEMA public; DELETE FROM child", "public.child", 2000),
    ("ALTER TABLE child RENAME TO a; ALTER TABLE a RENAME TO b; DELETE FROM b", "public.b", 2000),
    ("ALTER TABLE child RENAME TO a; ALTER TABLE a RENAME TO child; DELETE FROM child", "public.child", 2000),
    (SWAP + "DELETE FROM small", "public.small", 2000),
    (SWAP + "DELETE FROM child", "public.child", 2),
    ("DROP TABLE small; ALTER TABLE child RENAME TO small; DELETE FROM small", "public.small", 2000),
    ("BEGIN; ALTER TABLE small RENAME TO a; ALTER TABLE child RENAME TO small; ROLLBACK; DELETE FROM small", "public.small", 2),
    # the new table's rows are not known; those of the old one are not its rows
    ("CREATE TABLE n (LIKE child); ALTER TABLE child RENAME TO child_old; ALTER TABLE n RENAME TO child; DELETE FROM child", "public.child", None),
])
def test_the_rows_are_those_of_the_renamed_table(snap, script, table, rows):
    sa = _last(script, snap)
    assert [(m.table, m.estimate.rows) for m in sa.impact.modifications] == [(table, rows)]
    assert "TABLE_NOT_IN_SNAPSHOT" not in _codes(sa)


@pytest.mark.parametrize("script, cascade", [
    ("ALTER TABLE child RENAME TO child_old; DELETE FROM parent", {("public.child_old", "DELETE")}),
    ("ALTER TABLE parent RENAME TO p2; DELETE FROM p2", {("public.child", "DELETE")}),
    ("ALTER TABLE child DROP CONSTRAINT child_fk; ALTER TABLE child RENAME TO child_old; DELETE FROM parent", set()),
    ("ALTER TABLE child RENAME TO child_old; ALTER TABLE child_old DROP CONSTRAINT child_fk; DELETE FROM parent", set()),
    ("DROP TABLE child; ALTER TABLE small RENAME TO child; DELETE FROM parent", set()),
])
def test_foreign_keys_go_along(snap, script, cascade):
    sa = _last(script, snap)
    assert {(n.table, n.action) for n in sa.impact.cascade} == cascade
    assert {t for t, _ in cascade} <= {lock.table for lock in sa.locks.tables}


def test_work_on_a_renamed_table_has_a_duration(snap):
    before = _last("CREATE INDEX ON child (parent_id)", snap).locks.duration
    after = _last("ALTER TABLE child RENAME TO child_old; CREATE INDEX ON child_old (parent_id)", snap).locks.duration
    assert after.seconds == before.seconds is not None


def test_the_sequence_and_the_publication_of_a_renamed_table(snap):
    assert "SEQUENCE_NOT_WIDENED" in _codes(_last("ALTER TABLE near_limit RENAME TO a; ALTER TABLE a ALTER id TYPE bigint", snap))
    assert "SEQUENCE_OVERFLOW_RISK" not in _codes(_last("DROP TABLE near_limit; ALTER TABLE small RENAME TO near_limit; INSERT INTO near_limit VALUES (5)", snap))
    assert "REPLICA_IDENTITY_MISSING" in _codes(_last("ALTER TABLE published RENAME TO a; DELETE FROM a", snap))
    assert "REPLICA_IDENTITY_MISSING" not in _codes(_last("DROP TABLE published; ALTER TABLE small RENAME TO published; DELETE FROM published", snap))


@pytest.mark.parametrize("script, rows, scanned", [
    ("ALTER TABLE child RENAME TO child_old; DELETE FROM child_old WHERE child_old.parent_id < 101", 100, "public.child_old"),
    ("ALTER TABLE child RENAME TO child_old; DELETE FROM child_old c WHERE c.parent_id < 101", 100, "public.child_old"),
    ("ALTER TABLE child RENAME TO c2; WITH child AS (SELECT 1) DELETE FROM c2 WHERE parent_id < 101", 100, "public.c2"),
    (SWAP + "DELETE FROM small WHERE parent_id < 101", 100, "public.small"),
])
def test_the_planner_is_asked_about_the_table_production_has(dsn, snap, script, rows, scanned):
    with connect_readonly(dsn) as conn:
        sa = _last(script, snap, LiveExplainSource(conn))
    assert sa.impact.modifications[0].estimate.rows == pytest.approx(rows, rel=0.1)
    assert sa.impact.seq_scanned == [scanned]


@pytest.mark.parametrize("last", ["DELETE FROM child WHERE id < 5", "SELECT * FROM child WHERE id < 5"])
def test_no_estimate_from_another_table_of_the_same_name(dsn, snap, last):
    script = "CREATE TABLE n (LIKE child); ALTER TABLE child RENAME TO child_old; ALTER TABLE n RENAME TO child;"
    with connect_readonly(dsn) as conn:
        sa = _last(script + last, snap, LiveExplainSource(conn))
    assert "ESTIMATE_FAILED" in _codes(sa)
    assert sa.impact.read_estimate is None or sa.impact.read_estimate.rows is None


def test_data_is_not_counted_in_another_table(dsn, snap):
    with connect_readonly(dsn) as conn:
        verifier = DataVerifier(conn)
        analysis = analyze_script(SWAP + "ALTER TABLE child ADD UNIQUE (parent_id); ALTER TABLE parent ADD UNIQUE (id)", snap, data_verifier=verifier)
    assert "DATA_NOT_VERIFIED" in _codes(analysis.statements[-2])
    assert "DATA_VERIFIED" in _codes(analysis.statements[-1])
    assert verifier.queries_run == 1


@pytest.mark.parametrize("script", [
    SWAP + "DELETE FROM child WHERE id = 1",
    "ALTER TABLE child RENAME TO child_old; DELETE FROM parent WHERE id = 1",
    "ALTER TABLE child SET SCHEMA other; DELETE FROM parent WHERE id = 1",
    "ALTER SCHEMA public RENAME TO gone; DELETE FROM public.parent WHERE id = 1",
    "DROP TABLE small; CREATE TABLE small (id int PRIMARY KEY); DELETE FROM small WHERE id = 1",
])
def test_no_backup_of_another_table_of_the_same_name(dsn, snap, script):
    with connect_readonly(dsn) as conn:
        plan = RollbackBuilder(conn, snap, Resolver(snap)).build(parse(script).statements).plans[-1]
    assert not plan.supported and not plan.sets
    assert [n.code for n in plan.notes] == ["ROLLBACK_TABLE_REPLACED"]


def test_a_backup_of_a_table_that_is_renamed_later_says_so(dsn, snap):
    with connect_readonly(dsn) as conn:
        def plan(script):
            return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(script).statements).plans[0]
        assert "ROLLBACK_TABLE_REPLACED" in {n.code for n in plan("DELETE FROM small WHERE id = 1; ALTER TABLE small RENAME TO small_old").notes}
        assert "ROLLBACK_TABLE_REPLACED" not in {n.code for n in plan("DELETE FROM small WHERE id = 1; ALTER TABLE child RENAME TO c2").notes}
        assert "ROLLBACK_TABLE_REPLACED" not in {n.code for n in plan("DELETE FROM small WHERE id = 1; ALTER TABLE small RENAME parent_id TO x").notes}
