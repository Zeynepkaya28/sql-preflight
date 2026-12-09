"""Re-inserting deleted rows that reference each other. PostgreSQL checks an FK at the end of the
statement (DEFERRABLE INITIALLY DEFERRED ones at COMMIT), so - measured on PostgreSQL 18:

* a cycle inside one INSERT passes for every kind of FK, split over two INSERTs it fails;
* DEFERRABLE INITIALLY IMMEDIATE across INSERTs fails unless SET CONSTRAINTS ... DEFERRED;
* SET CONSTRAINTS <name> fails as a whole if a same-named constraint in the schema is not
  deferrable, SET CONSTRAINTS ALL DEFERRED leaves non-deferrable constraints immediate.

The script must either restore the rows or the plan must say it cannot."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres

CYCLE_CODES = {"ROLLBACK_CASCADE_CYCLE"}


@pytest.fixture
def fc(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS fc CASCADE; CREATE SCHEMA fc; "
                     "CREATE TABLE fc.root (id int PRIMARY KEY); INSERT INTO fc.root VALUES (1), (2);")
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA fc CASCADE")


def _setup(admin_dsn, sql: str) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(sql)


def _cycle(admin_dsn, mode: str, not_null: bool = False) -> None:
    """x <-> y across tables, both deleted by ON DELETE CASCADE from fc.root."""
    nn = " NOT NULL" if not_null else ""
    _setup(admin_dsn, f"""
        CREATE TABLE fc.x (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE, y int{nn});
        CREATE TABLE fc.y (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE, x int{nn}
                           CONSTRAINT y_x_fkey REFERENCES fc.x {mode});
        ALTER TABLE fc.x ADD CONSTRAINT x_y_fkey FOREIGN KEY (y) REFERENCES fc.y {mode};
        -- one statement: the FK checks run at its end
        WITH a AS (INSERT INTO fc.x VALUES (1, 1, 1), (2, 1, 2), (3, 2, 3))
        INSERT INTO fc.y VALUES (1, 1, 1), (2, 1, 2), (3, 2, 3);""")


STATE_XY = ("SELECT 'x', id, root, y FROM fc.x UNION ALL SELECT 'y', id, root, x FROM fc.y "
            "UNION ALL SELECT 'r', id, NULL, NULL FROM fc.root ORDER BY 1, 2")


def _build(admin_dsn, sql: str):
    snap = take_snapshot(admin_dsn, schemas=["fc"])
    with connect_readonly(admin_dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements)


def _round_trip(admin_dsn, sql: str, state: str):
    package = _build(admin_dsn, sql)
    plan = package.plans[0]
    assert plan.supported, [n.message for n in plan.notes]
    # autocommit: the DELETE commits, then the whole script runs with its own BEGIN ... COMMIT,
    # so deferred FK checks really happen at its COMMIT
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        before = conn.execute(state).fetchall()
        conn.execute(sql)
        assert conn.execute(state).fetchall() != before
        conn.execute(package.script)
        after = conn.execute(state).fetchall()
    assert after == before
    return package


def _codes(plan) -> set[str]:
    return {n.code for n in plan.notes}


def test_deferrable_initially_immediate_cycle_is_deferred(admin_dsn, fc):
    _cycle(admin_dsn, "DEFERRABLE INITIALLY IMMEDIATE")
    package = _round_trip(admin_dsn, "DELETE FROM fc.root WHERE id = 1", STATE_XY)
    assert "SET CONSTRAINTS ALL DEFERRED;" in package.script
    plan = package.plans[0]
    assert "ROLLBACK_FK_DEFERRED" in _codes(plan) and not _codes(plan) & CYCLE_CODES
    note = next(n for n in plan.notes if n.code == "ROLLBACK_FK_DEFERRED")
    assert "x_y_fkey" in note.message and "y_x_fkey" in note.message


def test_deferrable_initially_deferred_cycle(admin_dsn, fc):
    _cycle(admin_dsn, "DEFERRABLE INITIALLY DEFERRED")
    package = _round_trip(admin_dsn, "DELETE FROM fc.root WHERE id = 1", STATE_XY)
    assert "SET CONSTRAINTS" not in package.script          # checked at COMMIT already
    assert not _codes(package.plans[0]) & CYCLE_CODES


def test_not_deferrable_cycle_with_nullable_column_is_relinked(admin_dsn, fc):
    _cycle(admin_dsn, "")
    package = _round_trip(admin_dsn, "DELETE FROM fc.root WHERE id = 1", STATE_XY)
    plan = package.plans[0]
    assert "ROLLBACK_FK_RELINKED" in _codes(plan) and not _codes(plan) & CYCLE_CODES
    assert any(s.kind == "relinked" for s in plan.sets)
    assert "SET CONSTRAINTS" not in package.script


def test_not_deferrable_cycle_with_not_null_columns_is_refused(admin_dsn, fc):
    _cycle(admin_dsn, "", not_null=True)
    package = _build(admin_dsn, "DELETE FROM fc.root WHERE id = 1")
    plan = package.plans[0]
    assert not plan.supported and not plan.sets
    note = next(n for n in plan.notes if n.code == "ROLLBACK_CASCADE_CYCLE")
    assert "x_y_fkey" in note.message or "y_x_fkey" in note.message
    assert "INSERT INTO" not in package.script and "BEGIN;" not in package.script


def test_single_table_cycle_over_the_chunk_size_is_one_insert(admin_dsn, fc):
    _setup(admin_dsn, """
        CREATE TABLE fc.ring (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE,
                              nxt int REFERENCES fc.ring);
        INSERT INTO fc.ring SELECT g, 1, CASE WHEN g = 600 THEN 1 ELSE g + 1 END FROM generate_series(1, 600) g;
        INSERT INTO fc.ring VALUES (601, 2, 601);""")
    package = _round_trip(admin_dsn, "DELETE FROM fc.root WHERE id = 1",
                          "SELECT id, root, nxt FROM fc.ring ORDER BY id")
    assert package.script.count('INSERT INTO "fc"."ring"') == 1
    plan = package.plans[0]
    assert "ROLLBACK_FK_ONE_STATEMENT" in _codes(plan) and not _codes(plan) & CYCLE_CODES


def test_non_cascade_fk_between_deleted_rows_orders_the_inserts(admin_dsn, fc):
    # items and shipments both go with the order; items.shipment_id -> shipments is NO ACTION
    _setup(admin_dsn, """
        CREATE TABLE fc.orders (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE);
        CREATE TABLE fc.shipments (id int PRIMARY KEY, order_id int REFERENCES fc.orders ON DELETE CASCADE);
        CREATE TABLE fc.items (id int PRIMARY KEY, order_id int REFERENCES fc.orders ON DELETE CASCADE,
                               shipment_id int REFERENCES fc.shipments);
        INSERT INTO fc.orders VALUES (1, 1);
        INSERT INTO fc.shipments VALUES (1, 1);
        INSERT INTO fc.items VALUES (1, 1, 1), (2, 1, NULL);""")
    package = _round_trip(admin_dsn, "DELETE FROM fc.orders WHERE id = 1",
                          "SELECT 's', id, order_id, NULL FROM fc.shipments UNION ALL "
                          "SELECT 'i', id, order_id, shipment_id FROM fc.items ORDER BY 1, 2")
    sets = [s for s in package.plans[0].sets if s.kind == "deleted" and s.rows]
    shipments = next(i for i, s in enumerate(sets) if s.table == "fc.shipments")
    item_1 = next(i for i, s in enumerate(sets) if s.table == "fc.items" and any(r[0] == "1" for r in s.rows))
    assert shipments < item_1


def test_not_enforced_fk_is_left_out_of_order_and_cycles(admin_dsn, fc):
    # p -> q is NOT ENFORCED: no cycle, although both columns are NOT NULL and not deferrable
    _setup(admin_dsn, """
        CREATE TABLE fc.p (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE, q int NOT NULL);
        CREATE TABLE fc.q (id int PRIMARY KEY, root int REFERENCES fc.root ON DELETE CASCADE,
                           p int NOT NULL REFERENCES fc.p);
        ALTER TABLE fc.p ADD CONSTRAINT p_q_fkey FOREIGN KEY (q) REFERENCES fc.q NOT ENFORCED;
        INSERT INTO fc.p VALUES (1, 1, 1);
        INSERT INTO fc.q VALUES (1, 1, 1);""")
    package = _round_trip(admin_dsn, "DELETE FROM fc.root WHERE id = 1",
                          "SELECT 'p', id, q FROM fc.p UNION ALL SELECT 'q', id, p FROM fc.q ORDER BY 1, 2")
    plan = package.plans[0]
    assert not {c for c in _codes(plan) if c.startswith("ROLLBACK_FK_") or c in CYCLE_CODES}
    order = [s.table for s in plan.sets if s.kind == "deleted" and s.rows]
    assert order.index("fc.p") < order.index("fc.q")
