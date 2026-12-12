"""Cascade fan-out when the child's n_distinct is far below the parent's row count (PostgreSQL 18).

On the 34M-row Instacart order_products table ANALYZE estimated n_distinct(order_id) at
374k-394k for 3.35M real values, so dividing the child rows by n_distinct gave 87 children
per order instead of 9.9 and cascade estimates 10x too high (benchmarks/RESULTS.md, Instacart).
The planner's join estimate divides by the larger side's distinct count, the parent's key.

Here the undercount is set with ALTER COLUMN ... SET (n_distinct = ...), which overrides what
ANALYZE estimates (https://www.postgresql.org/docs/18/sql-altertable.html), so the test does
not depend on ANALYZE's random sample.
"""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import connect_readonly, take_snapshot
from preflight.scoring.risk import RiskThresholds

DELETE = "DELETE FROM fo.parent WHERE id <= 2000"


@pytest.fixture(scope="module")
def fo(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS fo CASCADE")
        conn.execute("CREATE SCHEMA fo")
        conn.execute("CREATE TABLE fo.parent (id int PRIMARY KEY)")
        conn.execute("CREATE TABLE fo.child (id int PRIMARY KEY, "
                     "parent_id int NOT NULL REFERENCES fo.parent ON DELETE CASCADE)")
        conn.execute("CREATE INDEX ON fo.child (parent_id)")
        conn.execute("INSERT INTO fo.parent SELECT generate_series(1, 20000)")
        # five children for every parent: 100,000 rows, 20,000 distinct parent_id values
        conn.execute("INSERT INTO fo.child SELECT g, (g - 1) / 5 + 1 FROM generate_series(1, 100000) g")
        # ANALYZE undercounting by 10x, as on the large table
        conn.execute("ALTER TABLE fo.child ALTER COLUMN parent_id SET (n_distinct = 2000)")
        conn.execute("VACUUM ANALYZE fo.parent, fo.child")
        assert conn.execute("SELECT n_distinct FROM pg_stats WHERE schemaname = 'fo' AND tablename = 'child' "
                            "AND attname = 'parent_id'").fetchone()[0] == 2000
    yield take_snapshot(admin_dsn, schemas=["fo"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA fo CASCADE")


def _analyze(dsn, snap, sql, thresholds=None):
    with connect_readonly(dsn) as conn:
        return analyze_script(sql, snap, LiveExplainSource(conn), thresholds=thresholds).statements[0]


@pytest.mark.postgres
def test_children_are_estimated_as_the_planner_joins(admin_dsn, fo):
    sa = _analyze(admin_dsn, fo, DELETE)
    with psycopg.connect(admin_dsn) as conn:
        real = conn.execute("SELECT count(*) FROM fo.child WHERE parent_id <= 2000").fetchone()[0]
        planner = conn.execute("EXPLAIN (FORMAT JSON) SELECT 1 FROM fo.child c JOIN fo.parent p "
                               "ON p.id = c.parent_id WHERE p.id <= 2000").fetchone()[0][0]["Plan"]["Plan Rows"]
    est = sa.impact.total_cascade_rows()
    assert real == 10000
    # by n_distinct alone it was 2,000 parents x 50 = 100,000 (10x)
    assert real / 2 <= est <= real * 2, est
    assert planner / 2 <= est <= planner * 2, (est, planner)


@pytest.mark.postgres
def test_the_higher_figure_is_kept_and_explained(admin_dsn, fo):
    sa = _analyze(admin_dsn, fo, DELETE)
    node = sa.impact.cascade[0]
    assert node.upper_rows is not None and node.upper_rows >= 5 * node.estimated_rows
    note = next(n for n in sa.impact.notes if n.code == "CASCADE_FANOUT_RANGE")
    assert "SET (n_distinct" in note.message and "fo.child" in note.message


@pytest.mark.postgres
def test_a_higher_figure_above_the_threshold_gives_yellow(admin_dsn, fo):
    # estimate ~10,000 (below 50,000); the higher figure ~100,000 is above it
    sa = _analyze(admin_dsn, fo, DELETE, RiskThresholds(rows_yellow=200_000, rows_red=50_000))
    codes = {r.code: r.level.value for r in sa.risk.reasons}
    assert codes.get("CASCADE_MAY_BE_HIGHER") == "yellow", codes
    assert "CASCADE_ROWS" not in codes
