"""Sixth review: --verify-data must not say "verified" for data the script changes first
(TRUNCATE, FK cascades, triggers, a type change in the same ALTER TABLE); the rollback must not
guard a value UPDATE ... FROM picks unpredictably, nor match rows by a custom-equality index."""

from __future__ import annotations

import json
from types import SimpleNamespace

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder, _key_columns
from preflight.cli import app
from preflight.metadata import connect_readonly, take_snapshot
from preflight.metadata.models import Index
from preflight.parser import parse

runner = CliRunner()

SETUP = """
DROP SCHEMA IF EXISTS r6 CASCADE;
CREATE SCHEMA r6;
CREATE TABLE r6.parents (id int PRIMARY KEY);
INSERT INTO r6.parents VALUES (1), (2);
CREATE TABLE r6.children (id int PRIMARY KEY, pid int);           -- every pid has a parent today
INSERT INTO r6.children VALUES (10, 1), (11, 2);
CREATE TABLE r6.kids (id int PRIMARY KEY, pid int REFERENCES r6.parents ON DELETE CASCADE, tag int);
INSERT INTO r6.kids VALUES (20, 1, 1), (21, 2, 2);
CREATE TABLE r6.nums (x numeric);
INSERT INTO r6.nums VALUES (1.2), (1.4);                             -- distinct now, both 1 as int
CREATE TABLE r6.logged (id int PRIMARY KEY, v int);
INSERT INTO r6.logged VALUES (1, 0);
CREATE FUNCTION r6.wipe() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN DELETE FROM r6.parents WHERE id = 2; RETURN NULL; END $$;
CREATE TRIGGER wipe AFTER UPDATE ON r6.logged FOR EACH STATEMENT EXECUTE FUNCTION r6.wipe();
ANALYZE r6.parents, r6.children, r6.kids, r6.nums, r6.logged;
"""

FK = "ALTER TABLE r6.children ADD FOREIGN KEY (pid) REFERENCES r6.parents;"


def _codes(admin_dsn, tmp_path, sql_text):
    script = tmp_path / "s.sql"
    script.write_text(sql_text, encoding="utf-8")
    out = runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"])
    assert out.exit_code == 0, out.output
    return [{n["code"] for n in s["notes"] if n["code"].startswith("DATA_")}
            for s in json.loads(out.stdout)["statements"]]


@pytest.fixture
def r6(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA r6 CASCADE")


def _postgres_fails(admin_dsn, script: str) -> bool:
    with psycopg.connect(admin_dsn) as conn:
        try:
            conn.execute(script)
            return False
        except psycopg.errors.IntegrityError:
            return True
        finally:
            conn.rollback()


@pytest.mark.postgres
def test_data_changed_earlier_by_truncate_cascades_or_triggers_is_not_verified(admin_dsn, tmp_path, r6):
    assert _codes(admin_dsn, tmp_path, FK) == [{"DATA_VERIFIED"}]
    cases = [
        "TRUNCATE r6.parents CASCADE;",                     # parents emptied: every child is an orphan
        "UPDATE r6.logged SET v = 1;",                      # its trigger deletes a parent
    ]
    for first in cases:
        assert _codes(admin_dsn, tmp_path, f"{first}\n{FK}") == [set(), {"DATA_NOT_VERIFIED"}], first
        assert _postgres_fails(admin_dsn, f"{first}\n{FK}"), first
    # plain TRUNCATE of the table itself, and a table emptied through TRUNCATE ... CASCADE
    unique = "ALTER TABLE r6.kids ADD UNIQUE (tag);"
    for first in ["TRUNCATE r6.kids;", "TRUNCATE r6.parents CASCADE;", "DELETE FROM r6.parents WHERE id = 1;"]:
        assert _codes(admin_dsn, tmp_path, f"{first}\n{unique}") == [set(), {"DATA_NOT_VERIFIED"}], first


@pytest.mark.postgres
def test_a_type_change_in_the_same_alter_table_is_not_verified(admin_dsn, tmp_path, r6):
    statement = "ALTER TABLE r6.nums ADD UNIQUE (x), ALTER COLUMN x TYPE int;"
    assert _codes(admin_dsn, tmp_path, "ALTER TABLE r6.nums ADD UNIQUE (x);") == [{"DATA_VERIFIED"}]
    assert _codes(admin_dsn, tmp_path, statement) == [{"DATA_NOT_VERIFIED"}]
    # the type change runs first although it is written last: 1.2 and 1.4 both become 1
    assert _postgres_fails(admin_dsn, statement)


@pytest.mark.postgres
def test_update_from_with_several_matches_drops_the_guard_of_that_column(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("""
            DROP SCHEMA IF EXISTS rb6 CASCADE; CREATE SCHEMA rb6;
            CREATE TABLE rb6.t (id int PRIMARY KEY, v int, w int);
            INSERT INTO rb6.t VALUES (1, 0, 0), (2, 0, 0);
            CREATE TABLE rb6.src (tid int, v int);
            INSERT INTO rb6.src VALUES (1, 10), (1, 20), (2, 5);""")
    try:
        snap = take_snapshot(admin_dsn, schemas=["rb6"])
        sql = "UPDATE rb6.t SET v = s.v, w = 7 FROM rb6.src s WHERE s.tid = t.id;"
        with connect_readonly(admin_dsn) as conn:
            plan = RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements).plans[0]
        backup = plan.sets[0]
        assert "ROLLBACK_AMBIGUOUS_FROM" in {n.code for n in plan.notes}
        assert backup.guard_columns == ["w"]                       # w = 7 is the same for every match
        assert sorted(r[0] for r in backup.rows) == ["1", "2"]     # one row per key
        # without a second match the guard stays
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DELETE FROM rb6.src WHERE v = 20")
        with connect_readonly(admin_dsn) as conn:
            plan = RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements).plans[0]
        assert plan.sets[0].guard_columns == ["v", "w"]
        assert "ROLLBACK_AMBIGUOUS_FROM" not in {n.code for n in plan.notes}
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA rb6 CASCADE")


def _table(definition, primary=False):
    idx = Index(name="u", definition=definition, method="btree", columns=["code"], is_unique=True,
                is_primary=primary, is_valid=True, is_ready=True, is_partial=False, reltuples=0, relpages=0)
    return SimpleNamespace(indexes=[idx], columns=[SimpleNamespace(name="code", not_null=True)])


def test_an_index_with_collate_or_opclass_is_not_a_rollback_key():
    plain = 'CREATE UNIQUE INDEX u ON s.t USING btree (code)'
    assert _key_columns(_table(plain)) == ["code"]
    assert _key_columns(_table(plain, primary=True)) == ["code"]
    assert _key_columns(_table('CREATE UNIQUE INDEX u ON s.t USING btree (code COLLATE "C")')) is None
    assert _key_columns(_table("CREATE UNIQUE INDEX u ON s.t USING btree (code text_pattern_ops)")) is None
    assert _key_columns(_table(None)) is None                    # locked during the snapshot: unknown
