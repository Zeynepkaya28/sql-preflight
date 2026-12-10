"""Ninth review (on 9a0efc3): RLS, --max-rows, temporary NULL and triggers, replica set per role /
database. Each expectation is checked against PostgreSQL 18:

* a role that is not the table owner and has no BYPASSRLS sees only the rows a policy allows, with
  no error; with row_security = off the same query fails ("query would be affected by row-level
  security policy");
* ALTER DATABASE / ALTER ROLE ... SET session_replication_role = replica starts every session of
  that database / role in replica mode, and FK actions do not fire."""

from __future__ import annotations

import json

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.cli import app
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres
runner = CliRunner()

SETUP = """
DROP SCHEMA IF EXISTS r9 CASCADE;
CREATE SCHEMA r9;
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'pf_rls') THEN
    CREATE ROLE pf_rls LOGIN PASSWORD 'pf_rls';
  END IF;
END $$;
GRANT USAGE ON SCHEMA r9 TO pf_rls;
-- RLS: pf_rls sees only owner = 'a'
CREATE TABLE r9.doc (id int PRIMARY KEY, owner text, note text);
INSERT INTO r9.doc VALUES (1, 'a', 'x'), (2, 'b', NULL), (3, 'b', 'y');
ALTER TABLE r9.doc ENABLE ROW LEVEL SECURITY;
CREATE POLICY doc_a ON r9.doc FOR SELECT USING (owner = 'a');
GRANT SELECT ON r9.doc TO pf_rls;
-- cascade: 3 parents, one child each
CREATE TABLE r9.p (id int PRIMARY KEY);
CREATE TABLE r9.c (id int PRIMARY KEY, p int REFERENCES r9.p ON DELETE CASCADE);
INSERT INTO r9.p VALUES (1), (2), (3);
INSERT INTO r9.c VALUES (1, 1), (2, 2), (3, 3);
CREATE TABLE r9.q (id int PRIMARY KEY);
INSERT INTO r9.q VALUES (1);
-- an FK cycle that is not deferrable, broken with a temporary NULL in x.y
CREATE TABLE r9.root (id int PRIMARY KEY);
INSERT INTO r9.root VALUES (1);
CREATE TABLE r9.x (id int PRIMARY KEY, root int REFERENCES r9.root ON DELETE CASCADE, y int);
CREATE TABLE r9.y (id int PRIMARY KEY, root int REFERENCES r9.root ON DELETE CASCADE,
                   x int CONSTRAINT y_x_fkey REFERENCES r9.x);
ALTER TABLE r9.x ADD CONSTRAINT x_y_fkey FOREIGN KEY (y) REFERENCES r9.y;
WITH a AS (INSERT INTO r9.x VALUES (1, 1, 1)) INSERT INTO r9.y VALUES (1, 1, 1);
CREATE FUNCTION r9.no_null() RETURNS trigger LANGUAGE plpgsql AS
  'BEGIN IF NEW.y IS NULL THEN RAISE EXCEPTION ''y is required''; END IF; RETURN NEW; END';
CREATE FUNCTION r9.no_null_x() RETURNS trigger LANGUAGE plpgsql AS
  'BEGIN IF NEW.x IS NULL THEN RAISE EXCEPTION ''x is required''; END IF; RETURN NEW; END';
"""


@pytest.fixture
def r9(admin_dsn):
    _run(admin_dsn, SETUP)
    yield
    _run(admin_dsn, "DROP SCHEMA r9 CASCADE; ALTER ROLE pf_rls RESET ALL")


def _run(dsn, sql: str):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql)


def _rls_dsn(admin_dsn) -> str:
    return make_conninfo(admin_dsn, user="pf_rls", password="pf_rls")


def _build(dsn, sql: str, snap=None, **kwargs):
    snap = snap or take_snapshot(dsn, schemas=["r9"])
    with connect_readonly(dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap), **kwargs).build(parse(sql).statements)


def _codes(plan) -> set[str]:
    return {n.code for n in plan.notes}


# ----------------------------------------------------------------- RLS

def test_rls_hidden_rows_refuse_the_rollback(admin_dsn, r9):
    with psycopg.connect(_rls_dsn(admin_dsn)) as conn:     # PostgreSQL itself: rows are filtered silently
        assert conn.execute("SELECT count(*) FROM r9.doc").fetchone()[0] == 1
    plan = _build(_rls_dsn(admin_dsn), "DELETE FROM r9.doc WHERE id > 0",
                  take_snapshot(admin_dsn, schemas=["r9"])).plans[0]
    assert not plan.supported and not plan.sets
    assert "ROLLBACK_RLS" in _codes(plan)
    # the owner / a superuser is not filtered: every row is backed up
    plan = _build(admin_dsn, "DELETE FROM r9.doc WHERE id > 0").plans[0]
    assert plan.supported and len(plan.sets[0].rows) == 3


def test_rls_hidden_rows_are_not_verified(admin_dsn, r9, tmp_path):
    script = tmp_path / "s.sql"
    script.write_text("ALTER TABLE r9.doc ALTER COLUMN note SET NOT NULL;", encoding="utf-8")
    snap = tmp_path / "snap.json"
    out = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "--schema", "r9", "-o", str(snap)])
    assert out.exit_code == 0, out.output
    out = runner.invoke(app, ["check", str(script), "--snapshot", str(snap), "--dsn", _rls_dsn(admin_dsn),
                              "--verify-data", "--json"])
    assert out.exit_code == 0, out.output
    notes = [n for s in json.loads(out.stdout)["statements"] for n in s["notes"] if n["code"].startswith("DATA_")]
    assert [n["code"] for n in notes] == ["DATA_NOT_VERIFIED"], notes
    assert "row-level security" in notes[0]["message"]


# ----------------------------------------------------------------- --max-rows per statement

def test_max_rows_counts_every_backup_query_of_the_statement(admin_dsn, r9):
    sql = "DELETE FROM r9.p WHERE id > 0"
    # 3 parent rows + 3 cascaded child rows: each query is under 4, the statement is not
    plan = _build(admin_dsn, sql, max_rows=4).plans[0]
    assert not plan.supported and "ROLLBACK_TOO_LARGE" in _codes(plan)
    assert _build(admin_dsn, sql, max_rows=6).plans[0].supported
    # the limit is per statement, not for the whole script
    two = _build(admin_dsn, "DELETE FROM r9.p WHERE id = 1;\nDELETE FROM r9.p WHERE id = 2;", max_rows=2).plans
    assert all(p.supported for p in two)


# ----------------------------------------------------------------- temporary NULL and triggers

def _relinked(plan) -> set[str]:
    return {s.table for s in plan.sets if s.kind == "relinked"}


def test_temporary_null_is_relinked_without_triggers(admin_dsn, r9):
    plan = _build(admin_dsn, "DELETE FROM r9.root WHERE id = 1").plans[0]
    assert plan.supported and _relinked(plan) == {"r9.x", "r9.y"}


def test_before_row_trigger_blocks_the_temporary_null(admin_dsn, r9):
    sql = "DELETE FROM r9.root WHERE id = 1"
    old_script = _build(admin_dsn, sql).script
    _run(admin_dsn, "CREATE TRIGGER x_no_null BEFORE INSERT OR UPDATE ON r9.x "
                    "FOR EACH ROW EXECUTE FUNCTION r9.no_null()")
    # the cycle is broken on the other side only
    plan = _build(admin_dsn, sql).plans[0]
    assert plan.supported and _relinked(plan) == {"r9.y"}
    # a trigger on both sides: nothing left to break the cycle with
    _run(admin_dsn, "CREATE TRIGGER y_no_null BEFORE INSERT ON r9.y FOR EACH ROW EXECUTE FUNCTION r9.no_null_x()")
    plan = _build(admin_dsn, sql).plans[0]
    assert not plan.supported
    message = next(n.message for n in plan.notes if n.code == "ROLLBACK_CASCADE_CYCLE")
    assert "x_no_null" in message and "y_no_null" in message
    # a disabled trigger does not count
    _run(admin_dsn, "ALTER TABLE r9.y DISABLE TRIGGER y_no_null")
    assert _relinked(_build(admin_dsn, sql).plans[0]) == {"r9.y"}
    # PostgreSQL itself: the script that put a temporary NULL into x stops half-way
    _run(admin_dsn, sql)
    with pytest.raises(psycopg.errors.RaiseException):
        _run(admin_dsn, old_script)


def test_trigger_created_by_the_script_blocks_the_temporary_null(admin_dsn, r9):
    plans = _build(admin_dsn, "CREATE TRIGGER x_t BEFORE UPDATE ON r9.x FOR EACH ROW "
                              "EXECUTE FUNCTION r9.no_null();\nDELETE FROM r9.root WHERE id = 1;").plans
    assert plans[1].supported and _relinked(plans[1]) == {"r9.y"}


# ----------------------------------------------------------------- replica set per database / role

@pytest.fixture
def db_replica(admin_dsn, r9):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        db = conn.execute("SELECT current_database()").fetchone()[0]
        conn.execute(f'ALTER DATABASE "{db}" SET session_replication_role = replica')
    try:
        yield
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f'ALTER DATABASE "{db}" RESET session_replication_role')


def test_database_replica_setting_refuses_cascades(admin_dsn, db_replica):
    snap = take_snapshot(admin_dsn, schemas=["r9"])
    assert snap.replication_role_settings == [{"role": None, "all_databases": False, "value": "replica"}]
    # PostgreSQL itself: a new session starts in replica mode and the cascade does not fire
    with psycopg.connect(admin_dsn) as conn:
        conn.execute("DELETE FROM r9.p WHERE id = 1")
        assert conn.execute("SELECT count(*) FROM r9.c WHERE p = 1").fetchone()[0] == 1
        conn.rollback()
    plan = _build(admin_dsn, "DELETE FROM r9.p WHERE id = 1", snap).plans[0]
    assert not plan.supported and "ROLLBACK_FK_TRIGGERS_OFF" in _codes(plan)
    # the script sets origin itself
    assert _build(admin_dsn, "SET session_replication_role = origin;\nDELETE FROM r9.p WHERE id = 1;",
                  snap).plans[0].supported
    # RESET goes back to the database default
    assert not _build(admin_dsn, "SET session_replication_role = origin;\nRESET session_replication_role;\n"
                                 "DELETE FROM r9.p WHERE id = 1;", snap).plans[0].supported
    # no FK action: not affected
    assert _build(admin_dsn, "DELETE FROM r9.q WHERE id = 1", snap).plans[0].supported


def test_role_replica_setting_is_a_warning(admin_dsn, r9):
    _run(admin_dsn, "ALTER ROLE pf_rls SET session_replication_role = replica")
    snap = take_snapshot(admin_dsn, schemas=["r9"])
    assert {"role": "pf_rls", "all_databases": True, "value": "replica"} in snap.replication_role_settings
    plan = _build(admin_dsn, "DELETE FROM r9.p WHERE id = 1", snap).plans[0]
    assert plan.supported
    assert "pf_rls" in next(n.message for n in plan.notes if n.code == "ROLLBACK_REPLICA_ROLE_SETTING")
    assert "ROLLBACK_REPLICA_ROLE_SETTING" not in _codes(_build(admin_dsn, "DELETE FROM r9.q WHERE id = 1", snap).plans[0])
    assert "ROLLBACK_REPLICA_ROLE_SETTING" not in _codes(_build(
        admin_dsn, "SET session_replication_role = origin;\nDELETE FROM r9.p WHERE id = 1;", snap).plans[0])
