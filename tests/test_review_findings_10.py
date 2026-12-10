"""Tenth review (on f429bbe, v0.4.19): SET LOCAL and replica, DO INSTEAD rules checked before any
row is read, a row reached through two FKs counted once against --max-rows.

* SET LOCAL lasts until the end of the transaction; after its COMMIT the session value (here
  replica) is back, so SET LOCAL ... = origin must not turn the replica state off
  (https://www.postgresql.org/docs/18/sql-set.html).
* A DO INSTEAD rule refuses the plan; it is now decided before the backup queries run.
* A child row that references the deleted parent through two ON DELETE CASCADE FKs is backed up
  once and counted once."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS r10 CASCADE;
CREATE SCHEMA r10;
CREATE TABLE r10.p (id int PRIMARY KEY);
CREATE TABLE r10.c (id int PRIMARY KEY, p int REFERENCES r10.p ON DELETE CASCADE);
-- d references p twice; row 1 matches both FKs
CREATE TABLE r10.d (id int PRIMARY KEY,
                    a int CONSTRAINT d_a_fkey REFERENCES r10.p ON DELETE CASCADE,
                    b int CONSTRAINT d_b_fkey REFERENCES r10.p ON DELETE CASCADE);
INSERT INTO r10.p VALUES (1), (2);
INSERT INTO r10.c VALUES (1, 1), (2, 2);
INSERT INTO r10.d VALUES (1, 1, 1);
CREATE TABLE r10.t (id int PRIMARY KEY, v int);
INSERT INTO r10.t VALUES (1, 1), (2, 2);
CREATE TABLE r10.rp (id int PRIMARY KEY);
CREATE TABLE r10.rc (id int PRIMARY KEY, p int REFERENCES r10.rp ON DELETE CASCADE);
INSERT INTO r10.rp VALUES (1);
INSERT INTO r10.rc VALUES (1, 1);
"""


@pytest.fixture
def r10(admin_dsn):
    _run(admin_dsn, SETUP)
    yield
    _run(admin_dsn, "DROP SCHEMA r10 CASCADE")


def _run(dsn, sql: str):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql)


def _builder(dsn, conn, snap=None, **kwargs) -> RollbackBuilder:
    snap = snap or take_snapshot(dsn, schemas=["r10"])
    return RollbackBuilder(conn, snap, Resolver(snap), **kwargs)


def _build(dsn, sql: str, snap=None, **kwargs):
    with connect_readonly(dsn) as conn:
        return _builder(dsn, conn, snap, **kwargs).build(parse(sql).statements)


def _codes(plan) -> set[str]:
    return {n.code for n in plan.notes}


# ----------------------------------------------------------------- SET LOCAL and replica

def test_set_local_origin_does_not_end_replica(admin_dsn, r10):
    # PostgreSQL itself: after COMMIT the session is in replica again and the cascade does not fire
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("SET session_replication_role = replica")
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = origin")
        assert conn.execute("SHOW session_replication_role").fetchone()[0] == "replica"
    plan = _build(admin_dsn, "SET session_replication_role = replica;\nBEGIN;\n"
                             "SET LOCAL session_replication_role = origin;\nCOMMIT;\n"
                             "DELETE FROM r10.p WHERE id = 2;").plans[0]
    assert not plan.supported and "ROLLBACK_FK_TRIGGERS_OFF" in _codes(plan)
    # a plain SET still ends it
    assert _build(admin_dsn, "SET session_replication_role = replica;\nSET session_replication_role = origin;\n"
                             "DELETE FROM r10.p WHERE id = 2;").plans[0].supported


@pytest.fixture
def db_replica(admin_dsn, r10):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        db = conn.execute("SELECT current_database()").fetchone()[0]
        conn.execute(f'ALTER DATABASE "{db}" SET session_replication_role = replica')
    try:
        yield
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f'ALTER DATABASE "{db}" RESET session_replication_role')


def test_set_local_origin_does_not_override_the_database_setting(admin_dsn, db_replica):
    snap = take_snapshot(admin_dsn, schemas=["r10"])
    plan = _build(admin_dsn, "BEGIN;\nSET LOCAL session_replication_role = origin;\nCOMMIT;\n"
                             "DELETE FROM r10.p WHERE id = 2;", snap).plans[0]
    assert not plan.supported and "ROLLBACK_FK_TRIGGERS_OFF" in _codes(plan)
    assert _build(admin_dsn, "SET session_replication_role = origin;\nDELETE FROM r10.p WHERE id = 2;",
                  snap).plans[0].supported


# ----------------------------------------------------------------- INSTEAD rules before any read

def test_instead_rule_on_the_target_reads_no_rows(admin_dsn, r10):
    _run(admin_dsn, "CREATE RULE t_upd AS ON UPDATE TO r10.t DO INSTEAD NOTHING")
    with connect_readonly(admin_dsn) as conn:
        builder = _builder(admin_dsn, conn)
        plan = builder.build(parse("UPDATE r10.t SET v = 0 WHERE id > 0").statements).plans[0]
    assert not plan.supported and "ROLLBACK_RULE_INSTEAD" in _codes(plan)
    assert builder._rows_read == 0


def test_instead_rule_on_a_cascaded_child_stops_before_reading_it(admin_dsn, r10):
    _run(admin_dsn, "CREATE RULE rc_del AS ON DELETE TO r10.rc DO INSTEAD NOTHING")
    with connect_readonly(admin_dsn) as conn:
        builder = _builder(admin_dsn, conn)
        plan = builder.build(parse("DELETE FROM r10.rp WHERE id = 1").statements).plans[0]
    assert not plan.supported and not plan.sets
    assert "rc_del" in next(n for n in plan.notes if n.code == "ROLLBACK_RULE_INSTEAD").message
    assert builder._rows_read == 1      # the parent row only; the child was not read


def test_also_rule_is_still_a_warning(admin_dsn, r10):
    _run(admin_dsn, "CREATE RULE t_upd AS ON UPDATE TO r10.t DO ALSO NOTHING")
    plan = _build(admin_dsn, "UPDATE r10.t SET v = 0 WHERE id = 1").plans[0]
    assert plan.supported and "ROLLBACK_RULE_SIDE_EFFECTS" in _codes(plan)


# ----------------------------------------------------------------- --max-rows and rows reached twice

def test_row_reached_through_two_fks_is_counted_once(admin_dsn, r10):
    sql = "DELETE FROM r10.p WHERE id = 1"
    # p 1 + c 1 + d 1 (reached through d_a_fkey and d_b_fkey) = 3 rows, not 4
    plan = _build(admin_dsn, sql, max_rows=3).plans[0]
    assert plan.supported, plan.notes
    d = [s for s in plan.sets if s.table == "r10.d"]
    assert sum(len(s.rows) for s in d) == 1
    plan = _build(admin_dsn, sql, max_rows=2).plans[0]
    assert not plan.supported and "ROLLBACK_TOO_LARGE" in _codes(plan)
