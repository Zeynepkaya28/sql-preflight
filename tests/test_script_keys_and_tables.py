"""What later statements do with the foreign keys, tables, partitions and functions that the script itself made or changed: the rows that
a DELETE takes along, the locks, and whose rows are counted. The refusals are compared in test_against_postgres.py."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script
from preflight.i18n import current, set_language
from preflight.metadata.snapshot import take_snapshot

SCHEMA = """
    CREATE TABLE parent (id int PRIMARY KEY);
    CREATE TABLE child (id int, parent_id int CONSTRAINT child_fk REFERENCES parent ON DELETE CASCADE);
    CREATE TABLE loose (id int, parent_id int);
    INSERT INTO parent SELECT generate_series(1, 2000);
    INSERT INTO child SELECT g, g FROM generate_series(1, 2000) g;
    CREATE TABLE parts (id int PRIMARY KEY) PARTITION BY RANGE (id);
    CREATE TABLE parts_1 PARTITION OF parts FOR VALUES FROM (0) TO (100);
    CREATE TABLE parts_2 PARTITION OF parts FOR VALUES FROM (100) TO (200);
    CREATE TABLE of_parts (id int REFERENCES parts);
    ANALYZE;
"""


@pytest.fixture(scope="module")
def snap(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS script_keys")
        conn.execute("CREATE DATABASE script_keys")
    dsn = make_conninfo(admin_dsn, dbname="script_keys")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield take_snapshot(dsn, schemas=["public"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE script_keys WITH (FORCE)")


def _last(script: str, snapshot):
    return analyze_script(script, snapshot).statements[-1]


def _cascade(script: str, snapshot) -> set[tuple[str, str]]:
    return {(n.table, n.action) for n in _last(script, snapshot).impact.cascade}


DELETE = "DELETE FROM parent WHERE id = 1"


@pytest.mark.parametrize("before, expected", [
    ("", {("public.child", "DELETE")}),
    # the usual way to change ON DELETE: the old action must not be reported
    ("ALTER TABLE child DROP CONSTRAINT child_fk; ALTER TABLE child ADD CONSTRAINT child_fk FOREIGN KEY (parent_id) REFERENCES parent ON DELETE SET NULL;", {("public.child", "UPDATE")}),
    ("ALTER TABLE child DROP CONSTRAINT child_fk, ADD CONSTRAINT child_fk FOREIGN KEY (parent_id) REFERENCES parent;", {("public.child", "CHECK")}),
    ("ALTER TABLE child DROP CONSTRAINT child_fk;", set()),
    ("ALTER TABLE loose ADD FOREIGN KEY (parent_id) REFERENCES parent ON DELETE CASCADE NOT VALID;", {("public.child", "DELETE"), ("public.loose", "DELETE")}),
    ("CREATE TABLE made (parent_id int REFERENCES parent ON DELETE CASCADE);", {("public.child", "DELETE"), ("public.made", "DELETE")}),
    ("CREATE TABLE made (parent_id int REFERENCES parent ON DELETE CASCADE); DROP TABLE made;", {("public.child", "DELETE")}),
    ("ALTER TABLE loose ADD CONSTRAINT k FOREIGN KEY (parent_id) REFERENCES parent ON DELETE CASCADE; ALTER TABLE loose RENAME CONSTRAINT k TO k2; ALTER TABLE loose DROP CONSTRAINT k2;",
     {("public.child", "DELETE")}),
    ("BEGIN; ALTER TABLE loose ADD FOREIGN KEY (parent_id) REFERENCES parent ON DELETE CASCADE; ROLLBACK;", {("public.child", "DELETE")}),
])
def test_what_a_delete_takes_along(snap, before, expected):
    assert _cascade(before + DELETE, snap) == expected


def test_truncate_cascade_also_empties_what_the_script_linked(snap):
    script = "ALTER TABLE loose ADD FOREIGN KEY (parent_id) REFERENCES parent NOT VALID; TRUNCATE parent CASCADE"
    assert _cascade(script, snap) == {("public.child", "TRUNCATE"), ("public.loose", "TRUNCATE")}
    assert {t.table: t.level for t in _last(script, snap).locks.tables}["public.loose"] == 8


def test_a_table_made_again_does_not_have_the_rows_of_the_old_one(snap):
    assert _last("UPDATE child SET id = 1", snap).impact.modifications[0].estimate.rows == 2000
    made = _last("DROP TABLE child; CREATE TABLE child (id int, parent_id int); UPDATE child SET id = 1", snap)
    assert made.impact.modifications[0].estimate.rows is None
    # nor its foreign key
    insert = _last("DROP TABLE child; CREATE TABLE child (id int, parent_id int); INSERT INTO child VALUES (1, 1)", snap)
    assert {t.table for t in insert.locks.tables} == {"public.child"}


@pytest.mark.parametrize("script", ["DROP TABLE of_parts", "CREATE TABLE made (id int REFERENCES parts); DROP TABLE made"])
def test_dropping_a_table_locks_every_partition_it_references(snap, script):
    levels = {t.table: t.level for t in _last(script, snap).locks.tables}
    assert {levels.get(f"public.{name}") for name in ("parts", "parts_1", "parts_2")} == {8}


def test_a_function_that_is_only_kept_does_not_make_the_rest_uncertain(snap):
    script = "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'; CREATE VIEW v AS SELECT f(); ALTER TABLE child DROP COLUMN nosuch"
    assert [n.severity.value for n in _last(script, snap).locks.notes if n.code == "DOES_NOT_EXIST"] == ["error"]
    called = script.replace("CREATE VIEW v AS SELECT f()", "SELECT f()")       # it may have done anything
    assert [n.severity.value for n in _last(called, snap).locks.notes if n.code == "DOES_NOT_EXIST"] == ["warning"]


@pytest.mark.parametrize("language, text", [("tr", "bir bölüm; bölüme kolon eklenemez"), ("en", "is a partition; a column cannot be added to it")])
def test_both_languages(snap, language, text):
    before = current()
    set_language(language)
    try:
        script = "CREATE TABLE parts_3 PARTITION OF parts FOR VALUES FROM (200) TO (300); ALTER TABLE parts_3 ADD COLUMN x int"
        assert any(text in n.message for n in _last(script, snap).locks.notes)
    finally:
        set_language(before)
