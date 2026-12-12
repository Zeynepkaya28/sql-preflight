"""Cascade estimates on skewed child data (real PostgreSQL 18).

When one parent has far more children than the average, the uniform n_distinct estimate is
off by orders of magnitude (benchmarks/run_skew_load.py, S10: 24 estimated, 13,985 real).
When the statement names the parent keys, the planner estimates the children for exactly
those keys, from the child column's most-common-values list.
"""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse


def test_equality_values_are_kept():
    where = parse("DELETE FROM t WHERE id = 1 AND k IN (2, 'x') AND 3 = j AND a < 4").statements[0].where
    assert [c.values for c in where] == [["1"], ["2", "'x'"], ["3"], None]


@pytest.fixture(scope="module")
def sk(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS sk CASCADE")
        conn.execute("CREATE SCHEMA sk")
        conn.execute("CREATE TABLE sk.parent (id int PRIMARY KEY)")
        conn.execute("CREATE TABLE sk.child (id int PRIMARY KEY, parent_id int REFERENCES sk.parent ON DELETE CASCADE)")
        conn.execute("INSERT INTO sk.parent SELECT generate_series(1, 10000)")
        # parent 1 has 30,000 children, parent 2 has 10,000; every other parent has 1
        conn.execute("INSERT INTO sk.child SELECT g, CASE WHEN g <= 30000 THEN 1 WHEN g <= 40000 THEN 2 "
                     "ELSE g - 40000 + 2 END FROM generate_series(1, 49998) g")
        conn.execute("VACUUM ANALYZE sk.parent, sk.child")
    yield take_snapshot(admin_dsn, schemas=["sk"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA sk CASCADE")


def _cascade(dsn, snap, sql, live=True):
    if not live:
        return analyze_script(sql, snap).statements[0].impact.total_cascade_rows()
    with connect_readonly(dsn) as conn:
        return analyze_script(sql, snap, LiveExplainSource(conn)).statements[0].impact.total_cascade_rows()


def _real(dsn, sql):
    with psycopg.connect(dsn) as conn:
        before = conn.execute("SELECT count(*) FROM sk.child").fetchone()[0]
        conn.execute(sql)
        after = conn.execute("SELECT count(*) FROM sk.child").fetchone()[0]
        conn.rollback()
    return before - after


@pytest.mark.postgres
@pytest.mark.parametrize("sql", [
    "DELETE FROM sk.parent WHERE id = 1",
    "DELETE FROM sk.parent WHERE id IN (1, 2)",
    "DELETE FROM sk.parent WHERE id = 500",
])
def test_named_parent_keys_use_the_child_statistics(admin_dsn, sk, sql):
    real = _real(admin_dsn, sql)
    est = _cascade(admin_dsn, sk, sql)
    assert real / 2 <= max(est, 1) <= max(real, 1) * 2, (est, real)


@pytest.mark.postgres
def test_unknown_keys_fall_back_to_the_average(admin_dsn, sk):
    # a parameter, a range, or no estimate source: the keys are not known, so n_distinct is used
    with connect_readonly(admin_dsn) as conn:
        sa = analyze_script("DELETE FROM sk.parent WHERE id < 3;", sk, LiveExplainSource(conn)).statements[0]
    node = sa.impact.cascade[0]
    assert "n_distinct" in " ".join(node.reasons)
    assert _cascade(admin_dsn, sk, "DELETE FROM sk.parent WHERE id = 1;", live=False) is None   # no rows estimate
