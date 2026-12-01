"""Lock impact: per-table query rates from pg_stat_statements (real PostgreSQL 18)."""

from __future__ import annotations

import json
from pathlib import Path

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.common import to_jsonable
from preflight.metadata import take_snapshot
from preflight.metadata.role import setup_role_sql
from preflight.scoring import RiskThresholds

pytestmark = pytest.mark.postgres

FIXTURES = Path(__file__).parent / "fixtures"
MARKER = "secret-marker-7f3a"
READS, WRITES = 300, 100


@pytest.fixture(scope="module")
def prod(pg_container):  # pg_container: only to skip cleanly when Docker is missing
    """A 'production' server with pg_stat_statements loaded and some traffic on it."""
    from preflight.shadow import ShadowServer

    args = ["-c", "shared_preload_libraries=pg_stat_statements", "-c", "pg_stat_statements.track=top"]
    with ShadowServer(server_args=args, name_prefix="preflight-test-pss") as server:
        dsn = server.dsn("postgres")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_stat_statements")
            conn.execute((FIXTURES / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("ANALYZE")
            conn.execute("SELECT pg_stat_statements_reset()")
            for i in range(READS):
                conn.execute(f"SELECT /* {MARKER} */ * FROM shop.users WHERE id = %s", (i,))
            for i in range(WRITES):
                conn.execute("UPDATE shop.orders SET status = 'x' WHERE id = %s", (i,))
            conn.execute("SELECT o.id FROM shop.orders o JOIN shop.users u ON u.id = o.user_id WHERE u.id = 1")
            conn.execute("CREATE TEMP TABLE t_ignored (x int)")   # utility statement: not counted
        yield server


def _hosted_dsn(server, user: str, password: str) -> str:
    return f"postgresql://{user}:{password}@127.0.0.1:{server.port}/postgres"


def test_snapshot_captures_rates_but_never_query_texts(prod):
    snap = take_snapshot(prod.dsn("postgres"), schemas=["shop"])
    codes = {n.code for n in snap.notes}
    assert "WORKLOAD_CAPTURED" in codes and "WORKLOAD_HIDDEN" not in codes
    users, orders = snap.table("users", "shop").workload, snap.table("orders", "shop").workload
    assert users.reads_per_s > 0 and users.writes_per_s == 0
    assert orders.writes_per_s > 0 and orders.read_mean_ms is not None   # the join reads orders
    assert users.statements == 2 and orders.statements == 2
    assert users.read_mean_ms > 0 and orders.write_mean_ms > 0
    # the counters were reset a moment ago: the rates rest on a short window, and the snapshot says so
    assert "WORKLOAD_SHORT_WINDOW" in codes
    assert snap.table("audit_log", "shop").workload.reads_per_s == 0      # observed, idle
    dumped = json.dumps(to_jsonable(snap))
    assert MARKER not in dumped and "WHERE id" not in dumped


def test_lock_impact_counts_blocked_queries(prod):
    snap = take_snapshot(prod.dsn("postgres"), schemas=["shop"])
    users = snap.table("users", "shop").workload
    sql = "ALTER TABLE shop.users ADD COLUMN c int DEFAULT (random() * 10)::int;"   # rewrite: ACCESS EXCLUSIVE
    sa = analyze_script(sql, snap, thresholds=RiskThresholds(blocked_queries_yellow=1e-9)).statements[0]
    impact = next(w for w in sa.locks.workload if w.table == "shop.users")
    assert impact.blocks == "all"
    assert impact.queries_per_s == pytest.approx(users.reads_per_s + users.writes_per_s)
    assert impact.blocked_queries == pytest.approx(impact.queries_per_s * sa.locks.duration.seconds)
    assert "BLOCKED_QUERIES" in {r.code for r in sa.risk.reasons}

    # SHARE (CREATE INDEX) blocks writes only: the 300 reads on users do not wait
    sa = analyze_script("CREATE INDEX ON shop.orders (status);", snap).statements[0]
    impact = next(w for w in sa.locks.workload if w.table == "shop.orders")
    assert impact.blocks == "writes"
    assert impact.queries_per_s == pytest.approx(snap.table("orders", "shop").workload.writes_per_s)

    # SHARE UPDATE EXCLUSIVE (CONCURRENTLY) blocks neither: nothing to report
    sa = analyze_script("CREATE INDEX CONCURRENTLY ON shop.orders (status);", snap).statements[0]
    assert sa.locks.workload == []


def test_least_privilege_role_sees_workload_only_with_the_function(prod):
    admin = prod.dsn("postgres")
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(setup_role_sql("pf_plain", ["shop"]))
        conn.execute("ALTER ROLE pf_plain PASSWORD 'pf_plain'")
    snap = take_snapshot(_hosted_dsn(prod, "pf_plain", "pf_plain"), schemas=["shop"])
    assert "WORKLOAD_HIDDEN" in {n.code for n in snap.notes}            # said explicitly
    assert snap.table("users", "shop").workload.reads_per_s == 0

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("DROP SCHEMA preflight_stats CASCADE")
        conn.execute(setup_role_sql("pf_wl", ["shop"], workload=True))
        conn.execute("ALTER ROLE pf_wl PASSWORD 'pf_wl'")
    dsn = _hosted_dsn(prod, "pf_wl", "pf_wl")
    snap = take_snapshot(dsn, schemas=["shop"])
    codes = {n.code for n in snap.notes}
    assert "WORKLOAD_CAPTURED" in codes and "WORKLOAD_HIDDEN" not in codes
    assert snap.table("users", "shop").workload.reads_per_s > 0
    with psycopg.connect(dsn, autocommit=True) as conn:   # still no row access, and no other users' activity
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM shop.users")
        hidden = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE query <> '<insufficient privilege>' "
                              "AND usename <> current_user AND query <> ''").fetchone()[0]
        assert hidden == 0
        # the function returns DML entries only (no utility statements such as CREATE/ALTER ROLE)
        texts = [r[0] for r in conn.execute("SELECT query FROM preflight_stats.statements()").fetchall()]
        assert texts and not any(t.lstrip().upper().startswith(("CREATE", "ALTER", "DROP")) for t in texts)


def test_without_extension_the_snapshot_says_so(snapshot):
    assert "WORKLOAD_UNAVAILABLE" in {n.code for n in snapshot.notes}
    assert all(t.workload is None for t in snapshot.tables)
