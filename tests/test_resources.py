"""Disk / WAL estimates and correlated-predicate warnings (real PostgreSQL 18)."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import connect_readonly, take_snapshot
from preflight.scoring import RiskThresholds

pytestmark = pytest.mark.postgres
ROWS = 200_000


@pytest.fixture(scope="module")
def big(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS rs CASCADE")
        conn.execute("CREATE SCHEMA rs")
        # day and week are strongly correlated: week = day / 7
        conn.execute("CREATE TABLE rs.t (id bigint PRIMARY KEY, day int NOT NULL, week int NOT NULL, pad text)")
        conn.execute(f"INSERT INTO rs.t SELECT g, g % 700, (g % 700) / 7, repeat('x', 40) "
                     f"FROM generate_series(1, {ROWS}) g")
        conn.execute("VACUUM ANALYZE rs.t")
    yield take_snapshot(admin_dsn, schemas=["rs"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA rs CASCADE")


def _real_wal(dsn: str, sql: str) -> int:
    """WAL bytes the statement really writes (run in a transaction that is rolled back)."""
    with psycopg.connect(dsn) as conn:
        conn.execute("CHECKPOINT")   # so full-page images are included like right after a checkpoint
        start = conn.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
        conn.execute(sql)
        end = conn.execute("SELECT pg_current_wal_insert_lsn()").fetchone()[0]
        size = conn.execute("SELECT pg_wal_lsn_diff(%s, %s)", (end, start)).fetchone()[0]
        conn.rollback()
    return int(size)


def _analyze(dsn, snap, sql, **kw):
    with connect_readonly(dsn) as conn:
        return analyze_script(sql, snap, LiveExplainSource(conn), **kw).statements[0]


@pytest.mark.parametrize("sql", [
    "ALTER TABLE rs.t ALTER COLUMN day TYPE bigint;",   # rewrite
    "UPDATE rs.t SET pad = 'y';",                        # every row gets a new version
])
def test_wal_estimate_is_within_the_right_order_of_magnitude(admin_dsn, big, sql):
    est = _analyze(admin_dsn, big, sql).locks.resources
    assert est is not None and est.wal_bytes and est.disk_bytes
    real = _real_wal(admin_dsn, sql)
    assert real / 4 < est.wal_bytes < real * 4, (est.wal_bytes, real)


def test_rewrite_needs_a_full_extra_copy(admin_dsn, big):
    sa = _analyze(admin_dsn, big, "ALTER TABLE rs.t ALTER COLUMN day TYPE bigint;")
    assert sa.locks.resources.disk_bytes == big.table("t", "rs").total_size_bytes
    assert "RESOURCES" in {n.code for n in sa.locks.notes}
    sa = _analyze(admin_dsn, big, "ALTER TABLE rs.t ALTER COLUMN day TYPE bigint;",
                  thresholds=RiskThresholds(disk_gb_yellow=0.001))
    assert "LARGE_DISK_USAGE" in {r.code for r in sa.risk.reasons}


def test_correlated_predicates_are_flagged(admin_dsn, big):
    sql = "DELETE FROM rs.t WHERE day = 70 AND week = 10;"
    sa = _analyze(admin_dsn, big, sql)
    codes = {n.code for n in sa.impact.notes}
    assert "CORRELATED_PREDICATES" in codes
    assert "(dependencies) ON day, week" in next(n.message for n in sa.impact.notes if n.code == "CORRELATED_PREDICATES")
    rows = sa.impact.modifications[0].estimate.rows
    # the planner multiplies selectivities: far below the real 285 rows
    with psycopg.connect(admin_dsn) as conn:
        real = conn.execute("SELECT count(*) FROM rs.t WHERE day = 70 AND week = 10").fetchone()[0]
    assert rows < real / 5
    # close to a threshold: the possible underestimate raises the risk
    sa = _analyze(admin_dsn, big, sql, thresholds=RiskThresholds(rows_yellow=1, rows_red=rows * 3))
    assert "ESTIMATE_MAY_BE_LOW" in {r.code for r in sa.risk.reasons}
    # single-column conditions: nothing to say
    assert "CORRELATED_PREDICATES" not in {n.code for n in _analyze(admin_dsn, big, "DELETE FROM rs.t WHERE day = 70;").impact.notes}


def _estimates(dsn: str, kinds: str) -> list[float]:
    """Row estimates for 20 (day, week) combinations; each really matches ~286 rows."""
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"CREATE STATISTICS rs.t_kind ({kinds}) ON day, week FROM rs.t")
        conn.execute("ANALYZE rs.t")
        try:
            out = []
            for day in range(0, 700, 35):
                plan = conn.execute("EXPLAIN (FORMAT JSON) DELETE FROM rs.t WHERE day = %s AND week = %s",
                                    (day, day // 7)).fetchone()[0]
                out.append(plan[0]["Plan"]["Plans"][0]["Plan Rows"])
            return out
        finally:
            conn.execute("DROP STATISTICS rs.t_kind")
            conn.execute("ANALYZE rs.t")


def test_which_extended_statistics_fix_the_estimate(admin_dsn, big):
    """Source for the suggestion in correlation.py (measured on PostgreSQL 18).

    ``dependencies`` fixes every combination. With ``mcv`` added the result depends on the
    ANALYZE sample: a combination in the MCV list (~100 of 700) is estimated well, any other
    one as badly as without statistics, because the MCV list takes over the clauses and the
    dependency is not applied to them. One run happened to hit 333 for (70, 10), another 3."""
    real = 200_000 / 700
    assert all(rows > real / 3 for rows in _estimates(admin_dsn, "dependencies"))
    with_mcv = _estimates(admin_dsn, "dependencies, mcv")
    assert sum(rows < real / 5 for rows in with_mcv) >= 5, with_mcv


def test_extended_statistics_and_the_shadow(admin_dsn, big, shadow_server):
    from preflight.shadow import ShadowDatabase, ShadowExplainSource

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE STATISTICS rs.t_day_week (dependencies) ON day, week FROM rs.t")
        conn.execute("ANALYZE rs.t")
    try:
        snap = take_snapshot(admin_dsn, schemas=["rs"])
        sql = "DELETE FROM rs.t WHERE day = 70 AND week = 10;"
        live = _analyze(admin_dsn, snap, sql)
        assert not {"CORRELATED_PREDICATES", "EXT_STATS_NOT_IN_SHADOW"} & {n.code for n in live.impact.notes}
        db = ShadowDatabase(shadow_server, snap).build()
        try:
            shadow = analyze_script(sql, snap, ShadowExplainSource(db)).statements[0]
        finally:
            db.drop()
        assert "EXT_STATS_NOT_IN_SHADOW" in {n.code for n in shadow.impact.notes}
        # and that is real: production now estimates much higher than the shadow can
        assert live.impact.modifications[0].estimate.rows > 5 * shadow.impact.modifications[0].estimate.rows
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP STATISTICS rs.t_day_week")
            conn.execute("ANALYZE rs.t")
