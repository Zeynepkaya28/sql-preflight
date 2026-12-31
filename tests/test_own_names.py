"""The indexes and sequences that belong to a table (own_names.py), and the settings in SET, beyond the scripts of
test_against_postgres.py: names that are too long, older snapshots, names that cannot be worked out, savepoints."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.own_names import object_name
from preflight.metadata.snapshot import take_snapshot

SCHEMA = """
    CREATE TABLE t (id serial PRIMARY KEY, a int, b int);
    CREATE INDEX t_b ON t (b) WHERE a > 0;
    CREATE TABLE parent (id int PRIMARY KEY);
    CREATE TABLE part (a int) PARTITION BY RANGE (a);
    CREATE TABLE part_1 PARTITION OF part FOR VALUES FROM (0) TO (10);
    CREATE INDEX part_a ON part (a);
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    from psycopg.conninfo import make_conninfo

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS own_names")
        conn.execute("CREATE DATABASE own_names")
    dsn = make_conninfo(admin_dsn, dbname="own_names")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE own_names WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["public"], measure_throughput=False)


def _notes(script: str, snapshot) -> list[tuple[str, str]]:
    """What the report says about existing and missing objects, for the whole script."""
    return [(n.code, n.severity.value) for sa in analyze_script(script, snapshot).statements for n in (sa.locks.notes if sa.locks is not None else [])
            if n.code in {"ALREADY_EXISTS", "DOES_NOT_EXIST", "INDEX_REQUIRED", "INVALID_VALUE"}]


def _runs(dsn: str, script: str) -> bool:
    with psycopg.connect(dsn) as conn:
        try:
            conn.execute(script)
        except psycopg.Error:
            return False
        finally:
            conn.rollback()
    return True


@pytest.mark.parametrize("table, column", [
    ("t" * 63, "c" * 63), ("t" * 40, "c" * 10), ("t" * 10, "c" * 60), ("ş" * 31, "ğ" * 31), ("tablo_adı_" * 5, "kolon_ş" * 4), ("t" * 60, "c")])
def test_a_long_name_is_cut_as_postgres_does(db, table, column):
    with psycopg.connect(db) as conn:
        conn.execute(f'CREATE TABLE "{table}" ("{column}" int)')
        conn.execute(f'CREATE INDEX ON "{table}" ("{column}")')
        found = conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = %s", (table,)).fetchone()[0]
        conn.rollback()
    assert object_name(table, column, "idx") == found


@pytest.mark.parametrize("script", [
    "SAVEPOINT a; ALTER TABLE t ADD COLUMN z int; ROLLBACK TO a; ALTER TABLE t ADD COLUMN z int",
    "SAVEPOINT a; CREATE INDEX ON t (a); ROLLBACK TO SAVEPOINT a; CREATE INDEX t_a_idx ON t (a)",
    "SAVEPOINT a; DROP INDEX t_b; ROLLBACK TO a; DROP INDEX t_b; CREATE INDEX t_b ON t (b)",
    "SAVEPOINT a; DROP TABLE t; ROLLBACK TO a; RELEASE a; ALTER SEQUENCE t_id_seq RESTART; ALTER INDEX t_pkey RENAME TO x",
])
def test_a_savepoint_without_begin_is_followed(db, snap, script):
    """Migration tools open the transaction themselves."""
    assert _runs(db, f"BEGIN; {script}")
    assert _notes(script, snap) == []


def test_a_name_that_is_not_worked_out_is_not_certain(db, snap):
    script = "CREATE TABLE x (LIKE t INCLUDING ALL); DROP INDEX x_b_idx"
    assert _runs(db, script)
    assert _notes(script, snap) == [("DOES_NOT_EXIST", "warning")]
    assert _notes("DROP INDEX x_b_idx", snap) == [("DOES_NOT_EXIST", "error")]
    # the snapshot does not say which index of a partition belongs to which one of the parent
    assert _notes("DROP INDEX part_a; CREATE INDEX part_1_a_idx ON part_1 (a)", snap) == []
    assert _notes("DROP INDEX part_a; ALTER INDEX part_1_a_idx RENAME TO y", snap) == [("DOES_NOT_EXIST", "warning")]


def test_an_older_snapshot_does_not_know_whose_a_sequence_is(db, snap):
    old = dataclasses.replace(snap, sequence_usage=None)
    script = "DROP TABLE t; CREATE SEQUENCE t_id_seq"
    assert _runs(db, script)
    assert _notes(script, snap) == _notes(script, old) == []
    assert _notes("CREATE SEQUENCE t_id_seq", old) == [("ALREADY_EXISTS", "error")]
    assert _notes("ALTER SEQUENCE t_id_seq RESTART", old) == []


def test_the_index_of_a_new_constraint_cannot_be_dropped(db, snap):
    script = "CREATE TABLE x (a int UNIQUE); DROP INDEX x_a_key"
    assert not _runs(db, script)
    assert _notes(script, snap) == [("INDEX_REQUIRED", "error")]


@pytest.mark.parametrize("script", [
    "ALTER TABLE t ADD FOREIGN KEY (a) REFERENCES parent; ALTER TABLE t DROP CONSTRAINT t_a_fkey",
    "ALTER TABLE t ADD CONSTRAINT k FOREIGN KEY (a) REFERENCES parent; ALTER TABLE t RENAME CONSTRAINT k TO k2; ALTER TABLE t DROP CONSTRAINT k2",
])
def test_dropping_a_new_foreign_key_locks_the_referenced_table(db, snap, script):
    *first, last = script.split("; ")
    with psycopg.connect(db) as conn:
        for statement in first:
            conn.execute(statement)
        conn.execute(last)
        held = conn.execute("SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation = 'parent'::regclass").fetchall()
        conn.rollback()
    assert ("AccessExclusiveLock",) in held
    locks = {t.table: t.mode for t in analyze_script(script, snap).statements[-1].locks.tables}
    assert locks["public.parent"] == "ACCESS EXCLUSIVE"


def test_an_unknown_setting_is_a_warning_with_the_name_that_was_meant(snap):
    notes = [n for sa in analyze_script("SET lock_timout = '5s'", snap).statements for n in sa.locks.notes]
    assert [n.severity.value for n in notes] == ["warning"] and "lock_timeout" in notes[0].message
    assert _notes("SET lock_timeout = '5sec'", snap) == [("INVALID_VALUE", "error")]
    assert _notes("SET my_extension.option = 'x'; SET seed = 0.5", snap) == []


@pytest.mark.parametrize("last", ["DROP CONSTRAINT child_fk", "ADD CONSTRAINT child_fk CHECK (true)"])
def test_a_foreign_key_that_may_have_gone_with_a_key_is_neither_missing_nor_there(admin_dsn, last):
    """Two keys on the same column: the snapshot says which one the foreign key depends on; an older one does not."""
    from psycopg.conninfo import make_conninfo

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS own_names_two")
        conn.execute("CREATE DATABASE own_names_two")
    try:
        dsn = make_conninfo(admin_dsn, dbname="own_names_two")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("""CREATE TABLE two (id int CONSTRAINT two_pk PRIMARY KEY);
                            ALTER TABLE two ADD CONSTRAINT two_u UNIQUE (id);       -- in CREATE TABLE they would be merged
                            CREATE TABLE child (a int CONSTRAINT child_fk REFERENCES two)""")
        snapshot = take_snapshot(dsn, schemas=["public"], measure_throughput=False)
        for key, gone in (("two_pk", True), ("two_u", False)):         # PostgreSQL 18: it depends on the primary key
            code = "DOES_NOT_EXIST" if gone else "ALREADY_EXISTS"
            fails = gone == last.startswith("DROP")
            assert _notes(f"ALTER TABLE two DROP CONSTRAINT {key} CASCADE; ALTER TABLE child {last}", snapshot) == ([(code, "error")] if fails else [])
        for fk in snapshot.foreign_keys:
            fk.ref_index = None                                         # taken by a version before 0.4.62
        for key in ("two_pk", "two_u"):
            assert _notes(f"ALTER TABLE two DROP CONSTRAINT {key} CASCADE; ALTER TABLE child {last}", snapshot) == []
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP DATABASE own_names_two WITH (FORCE)")
