"""The lock analyzer's predictions are checked against what PostgreSQL 18 really does.

Each statement is executed inside a transaction on the test database; the table locks
it holds are read from pg_locks and compared with the analyzer's prediction:

* every table PostgreSQL locked must be predicted, with the same (strongest) mode;
* every predicted lock that is not marked ``conditional`` must really be taken.

The transaction is rolled back afterwards, so the database is unchanged.
"""

from __future__ import annotations

import re

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import CONFLICTS, LockMode, blocked_operations, conflicts

pytestmark = pytest.mark.postgres

CASES = [
    # DML
    "SELECT * FROM shop.orders",
    "SELECT o.id FROM shop.orders o JOIN shop.users u ON u.id = o.user_id",
    "SELECT * FROM shop.orders WHERE id = 1 FOR UPDATE",
    "SELECT * FROM shop.orders WHERE id = 1 FOR KEY SHARE",
    "INSERT INTO shop.orders (user_id, total, status) VALUES (1, 1, 'x')",
    "INSERT INTO shop.orders (id, user_id) VALUES (1, 1) ON CONFLICT (id) DO UPDATE SET status = 'z'",
    "UPDATE shop.orders SET status = 'y' WHERE id = 1",
    "UPDATE shop.orders SET user_id = 2 WHERE id = 10",
    "DELETE FROM shop.orders WHERE id = 4000",
    "DELETE FROM shop.users WHERE id = 500",
    "MERGE INTO shop.orders o USING shop.users u ON o.user_id = u.id AND u.id = 7 "
    "WHEN MATCHED THEN UPDATE SET status = 'm'",
    "WITH d AS (DELETE FROM shop.audit_log RETURNING *) SELECT count(*) FROM d",
    # TRUNCATE / DROP
    "TRUNCATE shop.audit_log",
    "TRUNCATE shop.orders CASCADE",
    "DROP TABLE shop.never_analyzed",
    "DROP TABLE shop.order_items",
    "DROP TABLE shop.orders CASCADE",
    # indexes and maintenance
    "CREATE INDEX ix_p ON shop.orders (status)",
    "DROP INDEX shop.orders_open",
    "REINDEX TABLE shop.orders",
    "ANALYZE shop.orders",
    "CLUSTER shop.orders USING orders_pkey",
    # other DDL
    "CREATE TRIGGER t2 AFTER INSERT ON shop.orders FOR EACH ROW EXECUTE FUNCTION shop.audit()",
    "COMMENT ON TABLE shop.orders IS 'x'",
    "COMMENT ON COLUMN shop.orders.status IS 'x'",
    "GRANT SELECT ON shop.orders TO public",
    "LOCK TABLE shop.orders IN SHARE MODE",
    "CREATE TABLE shop.newt (id int, u bigint REFERENCES shop.users (id))",
    "CREATE TABLE shop.meas_2027 PARTITION OF shop.meas FOR VALUES FROM ('2027-01-01') TO ('2028-01-01')",
    "ALTER TABLE shop.meas ATTACH PARTITION shop.meas_2026 FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
    "ALTER TABLE shop.meas DETACH PARTITION shop.meas_2025",
    "ALTER TABLE shop.orders RENAME COLUMN status TO st",
    "ALTER TABLE shop.orders RENAME TO orders2",
    "ALTER TABLE shop.notes SET SCHEMA public",
    # ALTER TABLE subcommands
    "ALTER TABLE shop.orders ADD COLUMN c1 int",
    "ALTER TABLE shop.orders ADD COLUMN c2 int DEFAULT 5",
    "ALTER TABLE shop.orders DROP COLUMN status",
    "ALTER TABLE shop.orders ALTER COLUMN status TYPE varchar(20)",
    "ALTER TABLE shop.orders ALTER COLUMN status SET DEFAULT 'a'",
    "ALTER TABLE shop.orders ALTER COLUMN total SET NOT NULL",
    "ALTER TABLE shop.orders ALTER COLUMN created_at DROP NOT NULL",
    "ALTER TABLE shop.orders ALTER COLUMN status SET STATISTICS 500",
    "ALTER TABLE shop.orders ALTER COLUMN status SET (n_distinct = 5)",
    "ALTER TABLE shop.orders ALTER COLUMN status SET STORAGE EXTERNAL",
    "ALTER TABLE shop.orders ALTER COLUMN status SET COMPRESSION pglz",
    "ALTER TABLE shop.orders ADD CONSTRAINT ck CHECK (total >= 0)",
    "ALTER TABLE shop.orders ADD CONSTRAINT ck CHECK (total >= 0) NOT VALID",
    "ALTER TABLE shop.orders ADD CONSTRAINT nn NOT NULL total NOT VALID",
    "ALTER TABLE shop.order_items ADD CONSTRAINT fk2 FOREIGN KEY (order_id) REFERENCES shop.orders (id)",
    "ALTER TABLE shop.order_items ADD CONSTRAINT fk2 FOREIGN KEY (order_id) REFERENCES shop.orders (id) NOT VALID",
    "ALTER TABLE shop.orders VALIDATE CONSTRAINT orders_user_id_fkey",
    "ALTER TABLE shop.orders ADD CONSTRAINT uq UNIQUE (id, status)",
    "ALTER TABLE shop.orders DROP CONSTRAINT orders_user_id_fkey",
    "ALTER TABLE shop.order_items DROP CONSTRAINT order_items_qty_check",
    "ALTER TABLE shop.orders ALTER CONSTRAINT orders_user_id_fkey DEFERRABLE",
    "ALTER TABLE shop.audit_log ADD COLUMN uid bigint REFERENCES shop.users (id)",
    "ALTER TABLE shop.orders DISABLE TRIGGER orders_audit",
    "ALTER TABLE shop.orders ENABLE TRIGGER orders_audit",
    "ALTER TABLE shop.orders SET (fillfactor = 80)",
    "ALTER TABLE shop.orders SET (autovacuum_enabled = false)",
    "ALTER TABLE shop.audit_log SET UNLOGGED",
    "ALTER TABLE shop.orders CLUSTER ON orders_pkey",
    "ALTER TABLE shop.orders OWNER TO admin",
    "ALTER TABLE shop.orders REPLICA IDENTITY FULL",
    "ALTER TABLE shop.orders ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE shop.orders SET TABLESPACE pg_default",
]


def _mode_from_pg(name: str) -> LockMode:
    # "ShareRowExclusiveLock" -> SHARE_ROW_EXCLUSIVE
    words = re.findall(r"[A-Z][a-z]+", name.removesuffix("Lock"))
    return LockMode["_".join(w.upper() for w in words)]


def observed_locks(dsn: str, sql: str) -> dict[str, LockMode]:
    kinds = ["r", "p", "m", "S"] + (["i"] if sql.startswith("REINDEX") else [])      # REINDEX: the locks on the indexes matter too
    with psycopg.connect(dsn) as conn:
        names = dict(
            conn.execute(
                "SELECT c.oid::int, n.nspname || '.' || c.relname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'shop' AND c.relkind::text = ANY(%s)", (kinds,)
            ).fetchall()
        )
        try:
            conn.execute(sql)
            rows = conn.execute(
                "SELECT relation::int, mode FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND locktype = 'relation'"
            ).fetchall()
        finally:
            conn.rollback()
    out: dict[str, LockMode] = {}
    for oid, mode in rows:
        if oid in names:
            level = _mode_from_pg(mode)
            out[names[oid]] = max(out.get(names[oid], level), level)
    return out


@pytest.mark.parametrize("sql", CASES)
def test_predicted_locks_match_pg_locks(admin_dsn, snapshot, sql):
    analysis = analyze_script(sql, snapshot)
    report = analysis.statements[0].locks
    assert report is not None, sql
    predicted = {l.table: l for l in report.tables}
    observed = observed_locks(admin_dsn, sql)

    for table, mode in observed.items():
        assert table in predicted, f"{sql}: {table} {mode.label} kilidi tahmin edilmedi"
        assert predicted[table].level == int(mode), (
            f"{sql}: {table} için tahmin {predicted[table].mode}, gerçek {mode.label}"
        )
    for table, lock in predicted.items():
        if not lock.conditional:
            assert table in observed, f"{sql}: {table} {lock.mode} tahmin edildi ama alınmadı"


def test_conflict_matrix_is_symmetric():
    for a in LockMode:
        for b in LockMode:
            assert conflicts(a, b) == conflicts(b, a), (a, b)


def test_conflict_matrix_examples_from_docs():
    assert not conflicts(LockMode.ROW_EXCLUSIVE, LockMode.ROW_EXCLUSIVE)    # concurrent writers
    assert conflicts(LockMode.SHARE, LockMode.ROW_EXCLUSIVE)               # CREATE INDEX vs writes
    assert not conflicts(LockMode.SHARE, LockMode.SHARE)                   # two CREATE INDEX
    assert conflicts(LockMode.SHARE_UPDATE_EXCLUSIVE, LockMode.SHARE_UPDATE_EXCLUSIVE)
    assert conflicts(LockMode.ACCESS_EXCLUSIVE, LockMode.ACCESS_SHARE)
    assert len(CONFLICTS[LockMode.ACCESS_SHARE]) == 1
    assert "SELECT" not in blocked_operations(LockMode.SHARE)
    assert "SELECT" in blocked_operations(LockMode.ACCESS_EXCLUSIVE)
