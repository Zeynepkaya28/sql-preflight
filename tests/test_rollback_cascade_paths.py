"""Rollback of FK cascade chains: every row PostgreSQL deletes through ON DELETE CASCADE is backed
up exactly once, whatever the constraint names (a name is only unique per table), however many
paths reach it (two FKs to the same parent, diamonds) and however deep a self-referencing tree
goes; and the rows are re-inserted parents first."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import MAX_CASCADE_DEPTH, RollbackBuilder
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS rc CASCADE;
CREATE SCHEMA rc;
-- 1. the same constraint name on two levels
CREATE TABLE rc.parent (id int PRIMARY KEY);
CREATE TABLE rc.child (id int PRIMARY KEY,
                       pid int CONSTRAINT fk_parent REFERENCES rc.parent ON DELETE CASCADE);
CREATE TABLE rc.grandchild (id int PRIMARY KEY,
                            cid int CONSTRAINT fk_parent REFERENCES rc.child ON DELETE CASCADE);
INSERT INTO rc.parent VALUES (1), (2);
INSERT INTO rc.child VALUES (10, 1), (11, 2);
INSERT INTO rc.grandchild VALUES (100, 10), (101, 10), (102, 11);
-- 2. two CASCADE FKs to the same parent, with and without a key
CREATE TABLE rc.users (id int PRIMARY KEY);
CREATE TABLE rc.msgs (id int PRIMARY KEY,
                      sender int REFERENCES rc.users ON DELETE CASCADE,
                      receiver int REFERENCES rc.users ON DELETE CASCADE);
CREATE TABLE rc.msgs_nokey (sender int REFERENCES rc.users ON DELETE CASCADE,
                            receiver int REFERENCES rc.users ON DELETE CASCADE, body text);
INSERT INTO rc.users VALUES (1), (2), (3);
INSERT INTO rc.msgs VALUES (1, 1, 2), (2, 2, 3), (3, 3, 3);
INSERT INTO rc.msgs_nokey VALUES (1, 2, 'x'), (1, 2, 'x'), (2, 3, 'y');
-- 3. diamond: a -> b -> d and a -> c -> d
CREATE TABLE rc.a (id int PRIMARY KEY);
CREATE TABLE rc.b (id int PRIMARY KEY, a int REFERENCES rc.a ON DELETE CASCADE);
CREATE TABLE rc.c (id int PRIMARY KEY, a int REFERENCES rc.a ON DELETE CASCADE);
CREATE TABLE rc.d (id int PRIMARY KEY, b int REFERENCES rc.b ON DELETE CASCADE,
                   c int REFERENCES rc.c ON DELETE CASCADE);
INSERT INTO rc.a VALUES (1);
INSERT INTO rc.b VALUES (1, 1);
INSERT INTO rc.c VALUES (1, 1);
INSERT INTO rc.d VALUES (1, 1, 1), (2, 1, NULL);
-- 4. a self-referencing tree
CREATE TABLE rc.nodes (id int PRIMARY KEY, parent_id int REFERENCES rc.nodes ON DELETE CASCADE);
"""

STATE = {
    "chain": "SELECT 'p', id, NULL::int FROM rc.parent UNION ALL SELECT 'c', id, pid FROM rc.child "
             "UNION ALL SELECT 'g', id, cid FROM rc.grandchild ORDER BY 1, 2",
    "msgs": "SELECT 'u', id, NULL, NULL FROM rc.users UNION ALL SELECT 'm', id, sender, receiver FROM rc.msgs "
            "ORDER BY 1, 2",
    "nokey": "SELECT sender, receiver, body FROM rc.msgs_nokey ORDER BY 1, 2, 3",
    "diamond": "SELECT 'a', id, NULL::int, NULL::int FROM rc.a UNION ALL SELECT 'b', id, a, NULL FROM rc.b "
               "UNION ALL SELECT 'c', id, a, NULL FROM rc.c UNION ALL SELECT 'd', id, b, c FROM rc.d ORDER BY 1, 2",
    "nodes": "SELECT id, parent_id FROM rc.nodes ORDER BY id",
}


@pytest.fixture
def rc(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA rc CASCADE")


def _tree(admin_dsn, levels: int) -> None:
    """A root (id 1) with two children per node, ``levels`` levels below the root."""
    rows, frontier, next_id = [(1, None)], [1], 2
    for _ in range(levels):
        new = []
        for parent in frontier:
            for _ in range(2):
                rows.append((next_id, parent))
                new.append(next_id)
                next_id += 1
        frontier = new
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("TRUNCATE rc.nodes")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO rc.nodes VALUES (%s, %s)", rows)


def _round_trip(admin_dsn, sql: str, state: str):
    snap = take_snapshot(admin_dsn, schemas=["rc"])
    with connect_readonly(admin_dsn) as conn:
        package = RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements)
    plan = package.plans[0]
    assert plan.supported, [n.message for n in plan.notes]
    body = "\n".join(l for l in package.script.splitlines() if l.strip() not in {"BEGIN;", "COMMIT;"})
    with psycopg.connect(admin_dsn) as conn:
        before = conn.execute(state).fetchall()
        conn.execute(sql)
        assert conn.execute(state).fetchall() != before
        conn.execute(body)               # raises on a duplicate key or an FK violation
        after = conn.execute(state).fetchall()
        conn.rollback()
    assert after == before
    return plan


def _deleted(plan, table: str) -> list[list[str | None]]:
    return [r for s in plan.sets if s.table == table and s.kind == "deleted" for r in s.rows]


def test_same_constraint_name_on_two_levels(admin_dsn, rc):
    plan = _round_trip(admin_dsn, "DELETE FROM rc.parent WHERE id = 1", STATE["chain"])
    assert sorted(r[0] for r in _deleted(plan, "rc.grandchild")) == ["100", "101"]


def test_row_reached_by_two_fks_to_the_same_parent_is_inserted_once(admin_dsn, rc):
    plan = _round_trip(admin_dsn, "DELETE FROM rc.users WHERE id IN (1, 2)", STATE["msgs"])
    assert sorted(r[0] for r in _deleted(plan, "rc.msgs")) == ["1", "2"]     # msg 1 matches both FKs
    via = " ".join(s.via or "" for s in plan.sets if s.table == "rc.msgs")
    assert "msgs_sender_fkey" in via and "msgs_receiver_fkey" in via


def test_keyless_row_reached_twice_is_not_duplicated(admin_dsn, rc):
    plan = _round_trip(admin_dsn, "DELETE FROM rc.users WHERE id IN (1, 2)", STATE["nokey"])
    # the two identical (1, 2, 'x') rows are both real and both come back; (2, 3, 'y') once
    assert sorted(tuple(r) for r in _deleted(plan, "rc.msgs_nokey")) == [
        ("1", "2", "x"), ("1", "2", "x"), ("2", "3", "y")]


def test_diamond_rows_are_written_once_after_both_parents(admin_dsn, rc):
    plan = _round_trip(admin_dsn, "DELETE FROM rc.a WHERE id = 1", STATE["diamond"])
    assert sorted(r[0] for r in _deleted(plan, "rc.d")) == ["1", "2"]
    via = " ".join(s.via or "" for s in plan.sets if s.table == "rc.d")
    assert "d_b_fkey" in via and "d_c_fkey" in via
    order = [s.table for s in plan.sets if s.kind == "deleted"]
    assert order.index("rc.d") > max(order.index("rc.b"), order.index("rc.c"))


def test_self_referencing_tree_is_backed_up_to_the_bottom(admin_dsn, rc):
    _tree(admin_dsn, 3)                                         # 1 + 2 + 4 + 8 rows
    plan = _round_trip(admin_dsn, "DELETE FROM rc.nodes WHERE id = 1", STATE["nodes"])
    assert len(_deleted(plan, "rc.nodes")) == 15
    assert "ROLLBACK_CASCADE_DEPTH" not in {n.code for n in plan.notes}


def test_tree_exactly_as_deep_as_the_limit_needs_no_warning(admin_dsn, rc):
    _tree(admin_dsn, MAX_CASCADE_DEPTH)
    plan = _round_trip(admin_dsn, "DELETE FROM rc.nodes WHERE id = 1", STATE["nodes"])
    assert len(_deleted(plan, "rc.nodes")) == 2 ** (MAX_CASCADE_DEPTH + 1) - 1
    assert "ROLLBACK_CASCADE_DEPTH" not in {n.code for n in plan.notes}


def test_tree_deeper_than_the_limit_warns(admin_dsn, rc):
    _tree(admin_dsn, MAX_CASCADE_DEPTH + 1)
    snap = take_snapshot(admin_dsn, schemas=["rc"])
    with connect_readonly(admin_dsn) as conn:
        plan = RollbackBuilder(conn, snap, Resolver(snap)).build(
            parse("DELETE FROM rc.nodes WHERE id = 1").statements).plans[0]
    assert "ROLLBACK_CASCADE_DEPTH" in {n.code for n in plan.notes}


def test_inheritance_children_are_not_part_of_the_cascade(admin_dsn, rc):
    # an FK on an inheritance parent covers only the parent's own rows: PostgreSQL's cascade
    # deletes FROM ONLY, so a child table's row with the same pid stays
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE rc.inh (id int PRIMARY KEY, pid int REFERENCES rc.parent ON DELETE CASCADE);
            CREATE TABLE rc.inh_sub () INHERITS (rc.inh);
            INSERT INTO rc.inh VALUES (1, 1);
            INSERT INTO rc.inh_sub VALUES (2, 1);""")
    state = ("SELECT 'only', id, pid FROM ONLY rc.inh UNION ALL SELECT 'sub', id, pid FROM rc.inh_sub "
             "UNION ALL SELECT 'p', id, NULL FROM rc.parent ORDER BY 1, 2")
    plan = _round_trip(admin_dsn, "DELETE FROM rc.parent WHERE id = 1", state)
    assert [r[0] for r in _deleted(plan, "rc.inh")] == ["1"]


def test_set_null_is_skipped_for_a_row_that_is_also_deleted(admin_dsn, rc):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE rc.docs (id int PRIMARY KEY,
                                  owner int REFERENCES rc.users ON DELETE CASCADE,
                                  editor int REFERENCES rc.users ON DELETE SET NULL);
            INSERT INTO rc.docs VALUES (1, 1, 1), (2, 2, 1);""")
    plan = _round_trip(admin_dsn, "DELETE FROM rc.users WHERE id = 1",
                       "SELECT id, owner, editor FROM rc.docs ORDER BY id")
    assert [r[0] for r in _deleted(plan, "rc.docs")] == ["1"]
    nulls = [r for s in plan.sets if s.table == "rc.docs" and s.kind == "set_null" for r in s.rows]
    assert [r[0] for r in nulls] == ["2"]               # doc 1 comes back whole with the re-insert
