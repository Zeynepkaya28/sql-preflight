"""Rollback when FK triggers do not fire, and SET NULL / SET DEFAULT restores. Measured on PostgreSQL 18:

* with session_replication_role = replica, or after ALTER TABLE <parent> DISABLE TRIGGER ALL, a
  parent DELETE leaves its ON DELETE CASCADE children in place; DISABLE TRIGGER USER does not;
* ON DELETE SET NULL (col) changes only that column (pg_constraint.confdelsetcols);
* ON DELETE SET DEFAULT writes the column default.

A backup that shows rows changed which the statement leaves alone makes a wrong script; the plan
must refuse. A restore must touch only the columns the action changed, and only rows that still
hold the value it wrote."""

from __future__ import annotations

import json

import psycopg
import pytest

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.common import to_jsonable
from preflight.metadata import connect_readonly, take_snapshot
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import _foreign_keys
from preflight.parser import parse

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS ft CASCADE;
CREATE SCHEMA ft;
CREATE TABLE ft.p (id int PRIMARY KEY);
CREATE TABLE ft.c (id int PRIMARY KEY, p int REFERENCES ft.p ON DELETE CASCADE);
INSERT INTO ft.p VALUES (1), (2);
INSERT INTO ft.c VALUES (1, 1), (2, 2);
CREATE TABLE ft.q (id int PRIMARY KEY);
INSERT INTO ft.q VALUES (1), (2);
-- SET NULL with a column list: only author changes, tenant stays
CREATE TABLE ft.a (tenant int, id int, PRIMARY KEY (tenant, id));
CREATE TABLE ft.post (id int PRIMARY KEY, tenant int, author int,
                      FOREIGN KEY (tenant, author) REFERENCES ft.a ON DELETE SET NULL (author));
INSERT INTO ft.a VALUES (1, 1), (1, 2), (2, 1);
INSERT INTO ft.post VALUES (1, 1, 1), (2, 1, 1), (3, 1, 2);
-- plain SET NULL
CREATE TABLE ft.u (id int PRIMARY KEY);
CREATE TABLE ft.doc (id int PRIMARY KEY, u int REFERENCES ft.u ON DELETE SET NULL);
INSERT INTO ft.u VALUES (1), (2);
INSERT INTO ft.doc VALUES (1, 1), (2, 1), (3, 2);
-- SET DEFAULT, constant default
CREATE TABLE ft.g (id int PRIMARY KEY);
CREATE TABLE ft.item (id int PRIMARY KEY, g int DEFAULT 0 REFERENCES ft.g ON DELETE SET DEFAULT);
INSERT INTO ft.g VALUES (0), (1), (2);
INSERT INTO ft.item VALUES (1, 1), (2, 1);
-- SET DEFAULT, a default with a function call (its value is NULL here, so the FK holds)
CREATE TABLE ft.h (id int PRIMARY KEY);
CREATE TABLE ft.ev (id int PRIMARY KEY,
                    h int DEFAULT nullif((random() * 0)::int, 0) REFERENCES ft.h ON DELETE SET DEFAULT);
INSERT INTO ft.h VALUES (1);
INSERT INTO ft.ev VALUES (1, 1);
"""


@pytest.fixture
def ft(admin_dsn):
    _run(admin_dsn, SETUP)
    yield
    _run(admin_dsn, "DROP SCHEMA ft CASCADE")


def _run(admin_dsn, sql: str):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(sql)


def _rows(admin_dsn, sql: str):
    with psycopg.connect(admin_dsn) as conn:
        return conn.execute(sql).fetchall()


def _build(admin_dsn, sql: str, snap=None):
    snap = snap or take_snapshot(admin_dsn, schemas=["ft"])
    with connect_readonly(admin_dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements)


def _note(plan, code: str) -> str:
    return next(n.message for n in plan.notes if n.code == code)


# ----------------------------------------------------------------- FK triggers off

def test_replica_role_refuses_a_cascading_delete(admin_dsn, ft):
    sql = "SET session_replication_role = replica;\nDELETE FROM ft.p WHERE id = 1;"
    plan = _build(admin_dsn, sql).plans[0]
    assert not plan.supported and not plan.sets
    message = _note(plan, "ROLLBACK_FK_TRIGGERS_OFF")
    assert "#1" in message and "c_p_fkey" in message
    # PostgreSQL itself: the child row stays
    with psycopg.connect(admin_dsn) as conn:
        conn.execute(sql)
        assert conn.execute("SELECT count(*) FROM ft.c WHERE p = 1").fetchone()[0] == 1
        conn.rollback()


@pytest.mark.parametrize("on", [
    "SET session_replication_role = replica;",
    "SET LOCAL session_replication_role = 'replica';",
    "SET session_replication_role TO REPLICA;",
])
def test_every_spelling_of_replica_counts(admin_dsn, ft, on):
    assert not _build(admin_dsn, f"{on}\nDELETE FROM ft.p WHERE id = 1;").plans[0].supported


@pytest.mark.parametrize("off", [
    "RESET session_replication_role;",
    "RESET ALL;",
    "SET session_replication_role TO DEFAULT;",
    "SET session_replication_role = origin;",
    "SET session_replication_role = 'local';",
])
def test_replica_role_ends(admin_dsn, ft, off):
    sql = f"SET session_replication_role = replica;\n{off}\nDELETE FROM ft.p WHERE id = 1;"
    plan = _build(admin_dsn, sql).plans[0]
    assert plan.supported, [n.message for n in plan.notes]
    assert {s.table for s in plan.sets} == {"ft.p", "ft.c"}


@pytest.mark.parametrize("value", ["origin", "'local'", "DEFAULT"])
def test_set_local_does_not_end_replica(admin_dsn, ft, value):
    """SET LOCAL ends with its transaction: after its COMMIT the session is in replica again."""
    sql = (f"SET session_replication_role = replica;\nBEGIN;\nSET LOCAL session_replication_role = {value};\n"
           "COMMIT;\nDELETE FROM ft.p WHERE id = 1;")
    assert not _build(admin_dsn, sql).plans[0].supported


def test_delete_without_fk_actions_is_supported_in_replica_mode(admin_dsn, ft):
    plan = _build(admin_dsn, "SET session_replication_role = replica;\nDELETE FROM ft.q WHERE id = 1;").plans[0]
    assert plan.supported
    assert not any(n.code == "ROLLBACK_FK_TRIGGERS_OFF" for n in plan.notes)


def test_disable_trigger_all_on_the_parent(admin_dsn, ft):
    plans = _build(admin_dsn, "ALTER TABLE ft.p DISABLE TRIGGER ALL;\nDELETE FROM ft.p WHERE id = 1;").plans
    assert not plans[1].supported
    assert "#1" in _note(plans[1], "ROLLBACK_FK_TRIGGERS_OFF")
    # another parent is not affected
    assert _build(admin_dsn, "ALTER TABLE ft.q DISABLE TRIGGER ALL;\nDELETE FROM ft.p WHERE id = 1;").plans[1].supported
    # USER leaves the FK triggers on
    assert _build(admin_dsn, "ALTER TABLE ft.p DISABLE TRIGGER USER;\nDELETE FROM ft.p WHERE id = 1;").plans[1].supported
    # ENABLE TRIGGER ALL turns them on again
    assert _build(admin_dsn, "ALTER TABLE ft.p DISABLE TRIGGER ALL;\nALTER TABLE ft.p ENABLE TRIGGER ALL;\n"
                             "DELETE FROM ft.p WHERE id = 1;").plans[2].supported
    # PostgreSQL itself
    with psycopg.connect(admin_dsn) as conn:
        conn.execute("ALTER TABLE ft.p DISABLE TRIGGER USER; DELETE FROM ft.p WHERE id = 1")
        assert conn.execute("SELECT count(*) FROM ft.c WHERE p = 1").fetchone()[0] == 0
        conn.rollback()
        conn.execute("ALTER TABLE ft.p DISABLE TRIGGER ALL; DELETE FROM ft.p WHERE id = 1")
        assert conn.execute("SELECT count(*) FROM ft.c WHERE p = 1").fetchone()[0] == 1
        conn.rollback()


def test_fk_trigger_already_disabled_in_the_live_database(admin_dsn, ft):
    _run(admin_dsn, "ALTER TABLE ft.p DISABLE TRIGGER ALL")
    snap = take_snapshot(admin_dsn, schemas=["ft"])
    fk = next(f for f in snap.foreign_keys if f.name == "c_p_fkey")
    assert fk.delete_trigger_enabled is False
    assert next(f for f in snap.foreign_keys if f.name == "doc_u_fkey").delete_trigger_enabled is True
    plan = _build(admin_dsn, "DELETE FROM ft.p WHERE id = 1;", snap).plans[0]
    assert not plan.supported and "ROLLBACK_FK_TRIGGERS_OFF" in {n.code for n in plan.notes}
    # the script turns them on first
    assert _build(admin_dsn, "ALTER TABLE ft.p ENABLE TRIGGER ALL;\nDELETE FROM ft.p WHERE id = 1;",
                  snap).plans[1].supported


# ----------------------------------------------------------------- SET NULL / SET DEFAULT restores

def test_set_null_column_list_restores_only_that_column(admin_dsn, ft):
    snap = take_snapshot(admin_dsn, schemas=["ft"])
    assert next(f for f in snap.foreign_keys if f.table == "post").delete_set_columns == ["author"]
    sql = "DELETE FROM ft.a WHERE tenant = 1 AND id = 1"
    package = _build(admin_dsn, sql, snap)
    s = next(s for s in package.plans[0].sets if s.table == "ft.post")
    assert s.columns == ["id", "author"] and s.guard_columns == ["author"]
    _run(admin_dsn, sql)
    _run(admin_dsn, "UPDATE ft.post SET tenant = 2 WHERE id = 1")       # someone else moves post 1
    _run(admin_dsn, package.script)
    assert _rows(admin_dsn, "SELECT id, tenant, author FROM ft.post ORDER BY id") == \
        [(1, 2, 1), (2, 1, 1), (3, 1, 2)]          # tenant of post 1 is not written back


def test_set_null_guard_skips_rows_changed_later(admin_dsn, ft):
    sql = "DELETE FROM ft.u WHERE id = 1"
    package = _build(admin_dsn, sql)
    assert "-- Koruma: yalnızca u " in package.script or "-- Guard: only rows whose u " in package.script
    _run(admin_dsn, sql)
    _run(admin_dsn, "INSERT INTO ft.u VALUES (3); UPDATE ft.doc SET u = 3 WHERE id = 1")
    _run(admin_dsn, package.script)
    assert _rows(admin_dsn, "SELECT id, u FROM ft.doc ORDER BY id") == [(1, 3), (2, 1), (3, 2)]


def test_set_default_constant_is_guarded(admin_dsn, ft):
    sql = "DELETE FROM ft.g WHERE id = 1"
    package = _build(admin_dsn, sql)
    s = next(s for s in package.plans[0].sets if s.table == "ft.item")
    assert s.guard_columns == ["g"]
    _run(admin_dsn, sql)
    assert _rows(admin_dsn, "SELECT id, g FROM ft.item ORDER BY id") == [(1, 0), (2, 0)]
    _run(admin_dsn, "UPDATE ft.item SET g = 2 WHERE id = 1")
    _run(admin_dsn, package.script)
    assert _rows(admin_dsn, "SELECT id, g FROM ft.item ORDER BY id") == [(1, 2), (2, 1)]


def test_set_default_with_a_function_is_not_guarded(admin_dsn, ft):
    sql = "DELETE FROM ft.h WHERE id = 1"
    package = _build(admin_dsn, sql)
    plan = package.plans[0]
    assert plan.supported
    assert next(s for s in plan.sets if s.table == "ft.ev").guard_columns == []
    assert "ft.ev" in _note(plan, "ROLLBACK_PARTIAL_GUARD")
    _run(admin_dsn, sql)
    _run(admin_dsn, package.script)
    assert _rows(admin_dsn, "SELECT id, h FROM ft.ev") == [(1, 1)]


def test_older_snapshot_without_the_new_fields(admin_dsn, ft):
    data = json.loads(json.dumps(to_jsonable(take_snapshot(admin_dsn, schemas=["ft"]))))
    for fk in data["foreign_keys"]:
        fk.pop("delete_set_columns")
        fk.pop("delete_trigger_enabled")
    snap = Snapshot.from_dict(data)
    assert all(f.delete_set_columns is None and f.delete_trigger_enabled is None for f in snap.foreign_keys)
    # the column list is still read from the constraint definition
    s = next(s for s in _build(admin_dsn, "DELETE FROM ft.a WHERE tenant = 1 AND id = 1", snap).plans[0].sets
             if s.table == "ft.post")
    assert s.columns == ["id", "author"]
    # the SET NULL guard works without them
    sql = "DELETE FROM ft.u WHERE id = 1"
    package = _build(admin_dsn, sql, snap)
    assert next(s for s in package.plans[0].sets if s.table == "ft.doc").guard_columns == ["u"]
    _run(admin_dsn, sql)
    _run(admin_dsn, "INSERT INTO ft.u VALUES (3); UPDATE ft.doc SET u = 3 WHERE id = 2")
    _run(admin_dsn, package.script)
    assert _rows(admin_dsn, "SELECT id, u FROM ft.doc ORDER BY id") == [(1, 1), (2, 3), (3, 2)]


def test_foreign_key_query_before_pg15_does_not_read_confdelsetcols():
    """pg_constraint.confdelsetcols exists since PostgreSQL 15."""
    seen = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            seen.append(sql)

        def fetchall(self):
            return []

    class Conn:
        def cursor(self, **kwargs):
            return Cursor()

    for version, has in ((140000, False), (150000, True), (180000, True)):
        seen.clear()
        assert _foreign_keys(Conn(), [1], version) == []
        assert ("confdelsetcols" in seen[0]) is has, version
        assert ("NULL::text[] AS delete_set_columns" in seen[0]) is not has, version
