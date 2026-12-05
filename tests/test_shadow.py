"""Shadow database: rebuilt from a snapshot, it must plan like production."""

from __future__ import annotations

import pprint
import sys
from pathlib import Path

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.plan_compare import verify_shadow
from preflight.metadata import connect_readonly
from preflight.shadow import build_ddl
from preflight.shadow.database import _setting_value

sys.path.insert(0, str(Path(__file__).parent.parent / "prototypes"))
from stats_transfer_prototype import QUERIES  # noqa: E402

pytestmark = pytest.mark.postgres

EXTRA_QUERIES = [
    "SELECT * FROM app.invoices WHERE no = 1005",
    "SELECT * FROM app.events WHERE at = '2025-03-01' AND kind = 'k3'",
    "SELECT * FROM app.v_open_orders WHERE country = 'TR'",
    "SELECT * FROM app.customers WHERE app.normalize_country(country) = 'DE'",
    "SELECT * FROM app.mv_country_totals WHERE country = 'TR'",
    "SELECT o.id FROM app.orders o JOIN app.invoices i ON i.order_id = o.id WHERE i.total > 400",
]


def test_setting_units():
    assert _setting_value("524288", "8kB") == "4194304kB"
    assert _setting_value("4096", "kB") == "4096kB"
    assert _setting_value("1.1", None) == "1.1"


def test_ddl_covers_schema_objects(app_snapshot):
    steps, skipped = build_ddl(app_snapshot)
    kinds = {s.kind for s in steps}
    assert {"schema", "extension", "type", "sequence", "function", "table", "constraint", "index", "fk", "view"} <= kinds
    sql = "\n".join(s.sql for s in steps)
    assert "PARTITION BY RANGE (at)" in sql and "PARTITION OF" in sql
    assert "GENERATED ALWAYS AS (upper(code)) STORED" in sql
    assert "GENERATED ALWAYS AS IDENTITY" in sql
    assert 'COLLATE pg_catalog."C"' in sql
    assert "CREATE INDEX events_kind ON app.events" in sql  # not "ON ONLY"
    assert "WITH (fillfactor=80)" in sql
    assert "WITH NO DATA" in sql
    # partition-level clones of the parent's PK / index are not created twice
    assert not any(s.name.startswith("app.events_2025.") for s in steps if s.kind == "constraint")
    assert skipped == []


def test_shadow_builds_without_failures(app_shadow, app_snapshot):
    report = app_shadow.report
    assert report.failed == [], report.failed
    assert report.stats_problems == [], report.stats_problems
    assert report.settings_applied > 20
    conn = app_shadow.conn
    assert conn.execute("SHOW autovacuum").fetchone()[0] == "off"
    # no row data: every table is empty, but its file has production's size (sparse)
    assert conn.execute("SELECT count(*) FROM app.orders").fetchone()[0] == 0
    orders = app_snapshot.table("orders", "app")
    assert conn.execute("SELECT pg_relation_size('app.orders')").fetchone()[0] == orders.size_bytes
    pg_class = conn.execute("SELECT relpages, reltuples FROM pg_class WHERE oid = 'app.orders'::regclass").fetchone()
    assert pg_class == (orders.relpages, orders.reltuples)


def test_statistics_are_restored_exactly(app_shadow, app_snapshot):
    snap_stats = {s.attname: s for s in app_snapshot.table("orders", "app").stats}
    row = app_shadow.conn.execute(
        "SELECT most_common_vals::text, n_distinct, histogram_bounds::text FROM pg_stats "
        "WHERE schemaname = 'app' AND tablename = 'orders' AND attname = 'status'").fetchone()
    assert row[0] == snap_stats["status"].most_common_vals
    assert row[1] == pytest.approx(snap_stats["status"].n_distinct)
    tags = app_shadow.conn.execute(
        "SELECT most_common_elems::text FROM pg_stats WHERE schemaname = 'app' AND tablename = 'orders' "
        "AND attname = 'tags'").fetchone()[0]
    assert tags == snap_stats["tags"].most_common_elems


def _shadow_state(app_dsn, shadow) -> dict:
    """What production and the shadow believe about the tables, for diagnosing a mismatch.

    Seen once in CI (not reproduced): the shadow estimated 1 row for app.customers where
    production estimated 35,058. Table size, reltuples and the country statistics on both
    sides tell whether stats, file size or production itself changed."""
    sql = """
        SELECT c.relname, c.relpages, c.reltuples, pg_relation_size(c.oid),
               (SELECT s.n_distinct FROM pg_stats s WHERE s.schemaname = 'app' AND s.tablename = c.relname
                  AND s.attname = 'country' LIMIT 1),
               (SELECT s.most_common_vals::text FROM pg_stats s WHERE s.schemaname = 'app'
                  AND s.tablename = c.relname AND s.attname = 'country' LIMIT 1)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'app' AND c.relname IN ('customers', 'orders')"""
    with psycopg.connect(app_dsn) as conn:
        production = conn.execute(sql).fetchall()
    return {"production": production, "shadow": shadow.admin.execute(sql).fetchall(),
            "build": {"failed": shadow.report.failed, "stats_problems": shadow.report.stats_problems,
                      "notes": [n.code for n in shadow.report.notes]}}


def test_shadow_plans_match_production(app_dsn, app_shadow):
    queries = ";\n".join(QUERIES + EXTRA_QUERIES) + ";"
    with connect_readonly(app_dsn) as conn:
        report = verify_shadow(app_shadow, LiveExplainSource(conn), queries)
    different = [(d.label, [c.message for c in d.changes]) for d in report.diffs if d.verdict != "same"]
    if different:  # pytest.fail: an assert message this long would be truncated in the CI log
        pytest.fail(pprint.pformat({"different": different, "state": _shadow_state(app_dsn, app_shadow)},
                                   width=120), pytrace=False)
    assert len(report.diffs) == len(QUERIES) + len(EXTRA_QUERIES)
    for diff in report.diffs:  # same plan shape and the same row estimate at the top
        assert diff.after_rows == pytest.approx(diff.before_rows, rel=0.01)


def test_gin_index_costs_are_flagged_not_hidden(app_dsn, app_shadow):
    """Known limitation (prototypes/RESULTS.md): GIN cost estimation reads metapage
    statistics that cannot be transferred. Row estimates still match, and the build
    report says so explicitly."""
    assert "GIN_COSTS_APPROXIMATE" in {n.code for n in app_shadow.report.notes}
    with connect_readonly(app_dsn) as conn:
        report = verify_shadow(app_shadow, LiveExplainSource(conn),
                               "SELECT * FROM app.customers WHERE country LIKE '%X1%';")
    diff = report.diffs[0]
    assert diff.after_rows == pytest.approx(diff.before_rows, rel=0.01)


def test_apply_ddl_resyncs_statistics_and_files(app_shadow, app_snapshot):
    orders = app_snapshot.table("orders", "app")
    assert app_shadow.apply_ddl("CREATE INDEX orders_amount ON app.orders (amount)", ["app.orders"]).error is None
    conn = app_shadow.conn
    # CREATE INDEX on the (emptied) table reset relpages/reltuples; they are restored
    assert conn.execute("SELECT relpages, reltuples FROM pg_class WHERE oid = 'app.orders'::regclass").fetchone() \
        == (orders.relpages, orders.reltuples)
    assert conn.execute("SELECT pg_relation_size('app.orders')").fetchone()[0] == orders.size_bytes
    pages, tuples = conn.execute(
        "SELECT relpages, reltuples FROM pg_class WHERE oid = 'app.orders_amount'::regclass").fetchone()
    pkey = next(i for i in orders.indexes if i.name == "orders_pkey")
    assert tuples == orders.reltuples
    assert 0.5 * pkey.relpages < pages < 2 * pkey.relpages  # a numeric btree ~ the bigint pkey
    plan = app_shadow.explain("SELECT * FROM app.orders WHERE amount = 3")["Plan"]
    assert plan["Node Type"] in {"Bitmap Heap Scan", "Index Scan"}


def test_rewrite_ddl_is_resized(app_shadow, app_snapshot):
    customers = app_snapshot.table("customers", "app")
    assert app_shadow.apply_ddl("ALTER TABLE app.customers ALTER COLUMN tier TYPE bigint", ["app.customers"]).error is None
    size = app_shadow.conn.execute("SELECT pg_relation_size('app.customers')").fetchone()[0]
    assert size == customers.size_bytes  # new relfilenode re-extended


def test_failing_ddl_is_reported(app_shadow):
    note = app_shadow.apply_ddl("ALTER TABLE app.orders ALTER COLUMN status TYPE text", ["app.orders"]).note
    assert note is not None and note.code == "SHADOW_DDL_FAILED"
    assert "view" in note.message


def test_shadow_never_touches_production(app_dsn, shadow_server, app_snapshot):
    """Building a shadow only needs the snapshot; production stays unchanged."""
    from preflight.shadow import ShadowDatabase

    with psycopg.connect(app_dsn) as conn:
        before = conn.execute("SELECT count(*), sum(amount) FROM app.orders").fetchone()
    db = ShadowDatabase(shadow_server, app_snapshot).build()
    db.drop()
    with psycopg.connect(app_dsn) as conn:
        assert conn.execute("SELECT count(*), sum(amount) FROM app.orders").fetchone() == before


# --------------------------------------------------------------------------- sandbox


def test_analyzed_sql_runs_without_superuser_rights(app_shadow):
    """SQL from the analyzed script (a pull request in CI) must not reach the container's OS."""
    who = app_shadow.conn.execute(
        "SELECT session_user, rolsuper FROM pg_roles WHERE rolname = session_user").fetchone()
    assert who == ("preflight_runner", False)
    attempts = [
        # RESET ROLE would undo a mere SET ROLE; with a separate login role there is nothing to reset to
        "DO $$ BEGIN RESET ROLE; EXECUTE 'COPY (SELECT 1) TO PROGRAM ''true'''; END $$",
        "CREATE TABLE app.leak AS SELECT pg_read_file('/etc/passwd') AS x",
        "CREATE FUNCTION app.sh() RETURNS void LANGUAGE c AS '/bin/sh', 'main'",
    ]
    for sql in attempts:
        effects = app_shadow.apply_ddl(sql, [])
        assert effects.error and "permission denied" in effects.error, (sql, effects.error)
    # the recreated objects belong to the runner, so ordinary migrations still work
    assert app_shadow.apply_ddl("ALTER TABLE app.orders ADD COLUMN note text", ["app.orders"]).error is None


def test_runaway_statement_is_cancelled(app_shadow):
    """The analyzed SQL can lift its own statement_timeout; the watchdog cannot be lifted."""
    import time

    app_shadow.statement_timeout_s = 1
    started = time.monotonic()
    effects = app_shadow.apply_ddl(
        "DO $$ BEGIN SET LOCAL statement_timeout = 0; PERFORM pg_sleep(30); END $$", [])
    assert time.monotonic() - started < 10
    assert effects.error and "zaman aşımı" in effects.error, effects.error
    assert app_shadow.conn.execute("SELECT 1").fetchone()[0] == 1   # the session is still usable
    app_shadow.statement_timeout_s = 120


def test_shadow_container_is_restricted(shadow_server):
    import json
    import subprocess

    info = json.loads(subprocess.run(["docker", "inspect", shadow_server.name], capture_output=True,
                                     text=True, check=True).stdout)[0]["HostConfig"]
    assert [c.upper().removeprefix("CAP_") for c in info["CapDrop"]] == ["ALL"]
    assert "no-new-privileges" in info["SecurityOpt"]
    assert info["PidsLimit"] == 512
