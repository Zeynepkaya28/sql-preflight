"""Metadata snapshot tests against a real PostgreSQL 18 (Docker)."""

from __future__ import annotations

import threading
import time

import psycopg
import pytest

from preflight.metadata import Snapshot, connect_readonly, take_snapshot
from preflight.metadata.snapshot import decode_trigger_type

pytestmark = pytest.mark.postgres


def codes(snap: Snapshot) -> set[str]:
    return {n.code for n in snap.notes}


# --------------------------------------------------------------------------- read-only guarantees


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO shop.audit_log (tbl, op) VALUES ('x', 'y')",
        "UPDATE shop.users SET status = 'x'",
        "DELETE FROM shop.order_items",
        "TRUNCATE shop.audit_log",
        "CREATE TABLE shop.should_not_exist (id int)",
        "ALTER TABLE shop.users ADD COLUMN x int",
        "SELECT nextval('shop.orders_id_seq')",
    ],
)
def test_readonly_connection_rejects_writes(admin_dsn, statement):
    with connect_readonly(admin_dsn) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute(statement)


def test_readonly_survives_user_supplied_options(admin_dsn):
    dsn = admin_dsn + ("&" if "?" in admin_dsn else "?") + "options=-c%20search_path%3Dshop"
    with connect_readonly(dsn) as conn:
        assert conn.execute("SHOW search_path").fetchone()[0] == "shop"
        assert conn.execute("SHOW transaction_read_only").fetchone()[0] == "on"
        assert conn.execute("SHOW lock_timeout").fetchone()[0] == "1s"
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM users")


def _scan_counters(dsn: str) -> dict[str, tuple[int, int]]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_stat_clear_snapshot()")
        rows = conn.execute(
            """
            SELECT relname,
                   coalesce(seq_scan, 0) + coalesce(idx_scan, 0),
                   coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0)
            FROM pg_stat_user_tables WHERE schemaname = 'shop'
            """
        ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def _wait_for_change(dsn: str, before: dict, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    current = _scan_counters(dsn)
    while current == before and time.monotonic() < deadline:
        time.sleep(0.25)
        current = _scan_counters(dsn)
    return current


def test_snapshot_never_reads_table_rows(admin_dsn):
    """Cumulative scan counters of user tables must not move during a snapshot.

    Statistics are flushed when a backend exits, so each step closes its connection
    and we poll. The positive control proves the measurement can see a real scan.
    """
    baseline = _scan_counters(admin_dsn)
    with psycopg.connect(admin_dsn) as conn:
        conn.execute("SELECT count(*) FROM shop.order_items").fetchone()
    after_control = _wait_for_change(admin_dsn, baseline, timeout=10)
    assert after_control["order_items"][0] > baseline["order_items"][0], "kontrol taraması görülmedi"

    take_snapshot(admin_dsn, schemas=["shop"])
    after_snapshot = _wait_for_change(admin_dsn, after_control, timeout=3)
    assert after_snapshot == after_control


# --------------------------------------------------------------------------- contents


def test_server_info(snapshot):
    assert snapshot.server.version_num >= 180000
    assert snapshot.server.database == "prod"
    assert snapshot.server.block_size == 8192
    assert "UNSUPPORTED_SERVER_VERSION" not in codes(snapshot)
    assert "random_page_cost" in snapshot.settings
    assert "work_mem" in snapshot.settings
    assert "default_statistics_target" in snapshot.settings


def test_tables_and_sizes(snapshot):
    assert {t.name for t in snapshot.tables} == {
        "users", "orders", "order_items", "audit_log", "notes", "never_analyzed", "shipments", "reviews",
        "meas", "meas_2025", "meas_2026",
    }
    meas = snapshot.table("meas")
    assert meas.kind == "p"
    assert snapshot.table("meas_2025").is_partition and snapshot.table("meas_2025").parent == "shop.meas"
    orders = snapshot.table("orders", "shop")
    assert orders.reltuples == pytest.approx(5000, rel=0.05)
    assert orders.relpages > 0
    assert orders.relallfrozen is not None  # pg_class.relallfrozen exists since PG18
    assert orders.size_bytes == orders.relpages * 8192
    assert orders.total_size_bytes > orders.size_bytes  # indexes + toast
    assert orders.size_is_estimate is False
    assert snapshot.table("never_analyzed").reltuples == -1


def test_columns(snapshot):
    users = {c.name: c for c in snapshot.table("users").columns}
    assert users["id"].identity == "a"
    assert users["id"].not_null is True
    assert users["status"].default == "'active'::text"
    assert users["email_len"].generated == "s"
    assert users["created_at"].type == "timestamp with time zone"
    orders = {c.name: c for c in snapshot.table("orders").columns}
    assert orders["total"].type == "numeric(12,2)"
    assert orders["id"].default.startswith("nextval(")


def test_indexes_and_expression_stats(snapshot):
    users = {i.name: i for i in snapshot.table("users").indexes}
    expr = users["users_email_lower"]
    assert expr.is_unique and expr.columns == [None]
    assert expr.stats, "ifade indeksinin istatistikleri pg_stats'tan alınmalı"
    assert users["users_pkey"].is_primary
    orders = {i.name: i for i in snapshot.table("orders").indexes}
    assert orders["orders_open"].is_partial
    assert orders["orders_user_id"].columns == ["user_id"]
    assert orders["orders_user_id"].method == "btree"
    assert orders["orders_user_id"].reltuples == pytest.approx(5000, rel=0.05)


def test_column_stats(snapshot):
    stats = {s.attname: s for s in snapshot.table("users").stats}
    status = stats["status"]
    assert status.n_distinct == 2
    assert status.most_common_vals == "{active,passive}"
    assert status.most_common_freqs == pytest.approx([0.9, 0.1], abs=0.02)
    assert stats["id"].histogram_bounds.startswith("{")
    assert snapshot.table("never_analyzed").stats == []


def test_foreign_keys(snapshot):
    fks = {f.name: f for f in snapshot.foreign_keys}
    cascade = next(f for f in fks.values() if f.table == "orders")
    assert (cascade.ref_table, cascade.columns, cascade.ref_columns) == ("users", ["user_id"], ["id"])
    assert cascade.on_delete == "CASCADE"
    assert cascade.on_update == "NO ACTION"
    assert cascade.enforced and cascade.validated and not cascade.is_inherited
    not_enforced = fks["notes_user_fk"]
    assert not_enforced.enforced is False


def test_triggers(snapshot):
    audit = snapshot.table("orders").triggers[0]
    assert (audit.name, audit.timing, audit.level) == ("orders_audit", "AFTER", "ROW")
    assert audit.events == ["INSERT", "UPDATE", "DELETE"]
    assert audit.function == "shop.audit"
    assert audit.function_language == "plpgsql"
    assert "INSERT INTO shop.audit_log" in audit.function_source
    # FK enforcement triggers are internal and must not be listed
    assert all(not t.name.startswith("RI_") for t in snapshot.table("users").triggers)


def test_trigger_type_decoding():
    # BEFORE (2) | ROW (1) | UPDATE (16)
    assert decode_trigger_type(19) == ("BEFORE", ["UPDATE"], "ROW")
    # INSTEAD (64) | ROW | INSERT (4)
    assert decode_trigger_type(69) == ("INSTEAD OF", ["INSERT"], "ROW")
    # AFTER, STATEMENT, TRUNCATE (32)
    assert decode_trigger_type(32) == ("AFTER", ["TRUNCATE"], "STATEMENT")


def test_caveats_are_reported(snapshot):
    notes = {n.code: n for n in snapshot.notes}
    assert "never_analyzed" in notes["NEVER_ANALYZED"].message
    dyn = [n for n in snapshot.notes if n.code == "TRIGGER_NOT_STATICALLY_ANALYZABLE"]
    assert len(dyn) == 1 and "users_dyn" in dyn[0].message
    assert "EXTENDED_STATS_VALUES_NOT_CAPTURED" in notes
    assert snapshot.extended_statistics[0].name == "orders_stat"


def test_json_roundtrip(snapshot, tmp_path):
    path = tmp_path / "snap.json"
    snapshot.save(path)
    loaded = Snapshot.load(path)
    assert loaded.to_dict() == snapshot.to_dict()
    assert loaded.table("orders").indexes[0].name


def test_schema_filter(admin_dsn):
    snap = take_snapshot(admin_dsn, schemas=["does_not_exist"])
    assert snap.tables == [] and snap.foreign_keys == []


# --------------------------------------------------------------------------- privileges and locks


def test_unprivileged_role_gets_explicit_warning(ro_role_dsn):
    snap = take_snapshot(ro_role_dsn, schemas=["shop"])
    users = snap.table("users")
    orders = snap.table("orders")
    assert users.can_read_stats and users.stats
    assert not orders.can_read_stats and orders.stats == []
    hidden = [n for n in snap.notes if n.code == "STATS_NOT_VISIBLE"]
    assert any("shop.orders" in n.message for n in hidden)
    assert not any("shop.users" in n.message for n in hidden)


def test_locked_table_does_not_block_snapshot(admin_dsn):
    """A long DDL holding ACCESS EXCLUSIVE on a table must not make the snapshot hang
    or fail; the size of that table is estimated and reported as such."""
    locker = psycopg.connect(admin_dsn)
    try:
        locker.execute("LOCK TABLE shop.order_items IN ACCESS EXCLUSIVE MODE")
        result: dict = {}

        def run():
            result["snap"] = take_snapshot(admin_dsn, schemas=["shop"], lock_timeout="200ms")

        worker = threading.Thread(target=run)
        worker.start()
        worker.join(timeout=30)
        assert not worker.is_alive(), "snapshot kilitli tabloda takıldı"
    finally:
        locker.rollback()
        locker.close()

    snap = result["snap"]
    items = snap.table("order_items")
    assert items.size_is_estimate is True
    assert items.size_bytes == items.relpages * snap.server.block_size
    note = next(n for n in snap.notes if n.code == "SIZE_ESTIMATED")
    assert "shop.order_items" in note.message

    # Lock-taking deparse functions were skipped for the locked table only ...
    assert items.definitions_incomplete is True
    check = next(c for c in items.constraints if c.type == "c")
    assert check.definition is None
    note = next(n for n in snap.notes if n.code == "DEFINITIONS_INCOMPLETE")
    assert "shop.order_items" in note.message and "shop.orders" not in note.message
    # ... but the lock-free parts are still complete for it,
    assert [c.name for c in items.columns] == ["order_id", "sku", "qty"]
    assert items.stats
    assert any(f.table == "order_items" and f.definition for f in snap.foreign_keys)
    # and the other tables are fully described.
    orders = snap.table("orders")
    assert orders.size_is_estimate is False and orders.definitions_incomplete is False
    assert all(i.definition for i in orders.indexes)


def test_column_default_flag_without_definition(snapshot):
    users = {c.name: c for c in snapshot.table("users").columns}
    assert users["status"].has_default is True
    assert users["email"].has_default is False


# --------------------------------------------------------------------------- least-privilege role


@pytest.fixture
def min_role_dsn(pg_container, admin_dsn, snapshot):
    """Role created by 'preflight setup-role' (no SELECT on any table); removed afterwards."""
    from preflight.metadata.role import setup_role_sql

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(setup_role_sql("pf_min", ["shop"]))
        conn.execute("ALTER ROLE pf_min PASSWORD 'pf_min'")
    host, port = pg_container.get_container_host_ip(), pg_container.get_exposed_port(5432)
    yield f"postgresql://pf_min:pf_min@{host}:{port}/prod"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA preflight_stats CASCADE")
        conn.execute("DROP OWNED BY pf_min")
        conn.execute("DROP ROLE pf_min")
        conn.execute("DROP ROLE IF EXISTS pf_owner")


def _stats(snap: Snapshot) -> dict:
    return {(t.qualified, s.attname, s.inherited): s for t in snap.tables for s in t.stats}


def test_least_privilege_role_reads_statistics_but_no_rows(min_role_dsn, snapshot):
    with psycopg.connect(min_role_dsn) as conn:
        # not even USAGE on the schema: the name 'shop.users' cannot be resolved, so look up by oid
        assert conn.execute(
            "SELECT has_table_privilege(c.oid, 'SELECT') FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE n.nspname = 'shop' AND c.relname = 'users'").fetchone()[0] is False
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM shop.users")
    snap = take_snapshot(min_role_dsn, schemas=["shop"])
    assert "STATS_VIA_FUNCTION" in codes(snap)
    assert "STATS_NOT_VISIBLE" not in codes(snap)
    # identical to what a superuser sees
    assert _stats(snap) == _stats(snapshot) and _stats(snap)
    assert [t.qualified for t in snap.tables] == [t.qualified for t in snapshot.tables]
    # the helper schema itself never ends up in a snapshot
    assert all(t.schema != "preflight_stats" for t in take_snapshot(min_role_dsn).tables)


def test_least_privilege_role_is_limited_to_its_schemas(min_role_dsn, admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS other")
        conn.execute("CREATE TABLE IF NOT EXISTS other.t AS SELECT g AS x FROM generate_series(1, 100) g")
        conn.execute("ANALYZE other.t")
    try:
        snap = take_snapshot(min_role_dsn, schemas=["other"])
        assert snap.table("t", "other").stats == []
        assert "STATS_NOT_VISIBLE" in codes(snap)   # said explicitly, never silently missing
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA other CASCADE")


def test_stats_function_works_when_owned_by_pg_read_all_data(min_role_dsn, admin_dsn, snapshot):
    """The script says the owner may be a superuser *or* a pg_read_all_data member; check the latter."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE ROLE pf_owner NOLOGIN IN ROLE pg_read_all_data")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA preflight_stats TO pf_owner")
        conn.execute("ALTER FUNCTION preflight_stats.pg_stats() OWNER TO pf_owner")
        conn.execute("ALTER FUNCTION preflight_stats.visible_schemas() OWNER TO pf_owner")
    snap = take_snapshot(min_role_dsn, schemas=["shop"])
    assert _stats(snap) == _stats(snapshot)
