"""Estimates the planner cannot get right from per-column statistics (real PostgreSQL 18).

These tests are the source for the suggestions in preflight/analyzers/correlation.py:
which conditions get which note, and which extended statistics help which conditions.
"""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse
from preflight.scoring import RiskThresholds

ROWS = 200_000


def test_condition_kinds():
    stmt = parse("UPDATE t SET x = 1 WHERE a > b AND c = 5 AND d IN (1, 2) AND e BETWEEN 1 AND 3 "
                 "AND f < $1 AND g LIKE 'x%' AND a = b AND a <> 3 AND lower(h) = 'x'").statements[0]
    assert [c.kind for c in stmt.where] == ["column_comparison", "equality", "equality", "range", "range",
                                            "other", "column_comparison", "other", "equality"]


@pytest.fixture(scope="module")
def cz(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS cz CASCADE")
        conn.execute("CREATE SCHEMA cz")
        # shipped / received are almost always after committed (like TPC-H lineitem, benchmark D7);
        # b follows a, w is a function of a
        conn.execute(
            "CREATE TABLE cz.t AS SELECT g AS id, d AS committed, d + (random() * 20)::int AS shipped, "
            "d + (random() * 30)::int + 1 AS received, g % 100 AS a, g % 100 + (random() * 3)::int AS b, "
            "g % 50 AS w, 'x'::text AS pad "
            f"FROM generate_series(1, {ROWS}) g, LATERAL (SELECT (g * 7919) % 2000 AS d) x")
        conn.execute("ALTER TABLE cz.t ADD PRIMARY KEY (id)")
        conn.execute("CREATE TABLE cz.u (id int PRIMARY KEY, b int)")
        conn.execute("VACUUM ANALYZE cz.t")
        conn.execute("ANALYZE cz.u")
    yield take_snapshot(admin_dsn, schemas=["cz"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA cz CASCADE")


def _analyze(dsn, snap, sql, **kw):
    with connect_readonly(dsn) as conn:
        return analyze_script(sql, snap, LiveExplainSource(conn), **kw).statements[0]


def _codes(sa) -> set[str]:
    return {n.code for n in sa.impact.notes}


def _note(sa, code: str) -> str:
    return next(n.message for n in sa.impact.notes if n.code == code)


def _real(dsn, where: str) -> int:
    with psycopg.connect(dsn) as conn:
        return conn.execute(f"SELECT count(*) FROM cz.t WHERE {where}").fetchone()[0]


def _estimate(dsn, where: str) -> float:
    with psycopg.connect(dsn) as conn:
        return conn.execute(f"EXPLAIN (FORMAT JSON) SELECT * FROM cz.t WHERE {where}").fetchone()[0][0]["Plan"]["Plan Rows"]


def _with_statistics(dsn, definition: str, where: str) -> float:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"CREATE STATISTICS cz.s {definition} FROM cz.t")
        # ANALYZE reads a random sample whose size follows the largest statistics target
        # (https://www.postgresql.org/docs/18/sql-analyze.html, Notes; the object's own target:
        # https://www.postgresql.org/docs/18/sql-alterstatistics.html). At the default the (mcv) estimate
        # of RANGE ranged 5,600-9,500 between runs on PG 18 (CI failed once on it); at 1000 the sample
        # covers all 200,000 rows and the estimate was 17,005 every time, the real count.
        conn.execute("ALTER STATISTICS cz.s SET STATISTICS 1000")
        conn.execute("ANALYZE cz.t")
    try:
        return _estimate(dsn, where)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP STATISTICS cz.s")
            conn.execute("ANALYZE cz.t")


D7 = "received > committed AND shipped > committed"


@pytest.mark.postgres
def test_column_comparisons_are_flagged(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, f"UPDATE cz.t SET pad = 'y' WHERE {D7};")
    assert "COLUMN_COMPARISON_ESTIMATE" in _codes(sa)
    assert "received > committed; shipped > committed" in _note(sa, "COLUMN_COMPARISON_ESTIMATE")
    rows = sa.impact.modifications[0].estimate.rows
    # 1/3 per condition: rows / 9, while nearly every row matches
    assert abs(rows - ROWS / 9) < ROWS / 90
    assert _real(admin_dsn, D7) > 5 * rows
    # up to 3^2 = 9x too low: a threshold within that raises the risk
    sa = _analyze(admin_dsn, cz, f"UPDATE cz.t SET pad = 'y' WHERE {D7};",
                  thresholds=RiskThresholds(rows_yellow=1, rows_red=rows * 8))
    assert "ESTIMATE_MAY_BE_LOW" in {r.code for r in sa.risk.reasons}


@pytest.mark.postgres
def test_no_statistics_fix_a_column_comparison(admin_dsn, cz):
    """Source for 'CREATE STATISTICS does not fix this' in correlation.py."""
    for where in (D7, "a = b"):
        base = _estimate(admin_dsn, where)
        for definition in ("(dependencies, mcv, ndistinct) ON a, b, committed, shipped, received",
                           "ON (received > committed), (shipped > committed)", "ON (a = b)"):
            assert _with_statistics(admin_dsn, definition, where) == base, (where, definition)


@pytest.mark.postgres
def test_a_join_condition_is_not_a_column_comparison(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' FROM cz.u WHERE cz.t.id = cz.u.id AND cz.t.a > cz.u.b;")
    assert "COLUMN_COMPARISON_ESTIMATE" not in _codes(sa)


RANGE = "a < 10 AND b < 10"


@pytest.mark.postgres
def test_ranges_get_mcv_not_dependencies(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, f"DELETE FROM cz.t WHERE {RANGE};")
    text = _note(sa, "CORRELATED_PREDICATES")
    assert "(mcv) ON a, b" in text and "(dependencies) ON" not in text
    # equalities keep the dependencies suggestion
    assert "(dependencies) ON a, w" in _note(_analyze(admin_dsn, cz, "DELETE FROM cz.t WHERE a = 5 AND w = 5;"),
                                             "CORRELATED_PREDICATES")


@pytest.mark.postgres
def test_which_statistics_fix_a_range(admin_dsn, cz):
    """Source for the range suggestion: dependencies change nothing, mcv (with every row sampled) fixes it."""
    real, base = _real(admin_dsn, RANGE), _estimate(admin_dsn, RANGE)
    assert real > 5 * base
    assert _with_statistics(admin_dsn, "(dependencies) ON a, b", RANGE) < real / 5
    assert _with_statistics(admin_dsn, "(mcv) ON a, b", RANGE) > real / 3


@pytest.mark.postgres
def test_dependencies_do_not_cover_ranges(admin_dsn, cz):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE STATISTICS cz.dep (dependencies) ON a, b FROM cz.t")
        conn.execute("ANALYZE cz.t")
    try:
        snap = take_snapshot(admin_dsn, schemas=["cz"], measure_throughput=False)
        # the dependencies statistics do not help a range: the note still says so
        assert "CORRELATED_PREDICATES" in _codes(_analyze(admin_dsn, snap, f"DELETE FROM cz.t WHERE {RANGE};"))
        # but they do cover equalities
        assert "CORRELATED_PREDICATES" not in _codes(_analyze(admin_dsn, snap, "DELETE FROM cz.t WHERE a = 5 AND b = 5;"))
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP STATISTICS cz.dep")
            conn.execute("ANALYZE cz.t")


# --------------------------------------------------------------------------- the duration follows the rows


@pytest.mark.postgres
def test_a_row_estimate_that_may_be_low_gives_a_longer_duration_too(admin_dsn, cz):
    # Instacart D6 (benchmarks/RESULTS.md): rows 16x too low, so the calibrated duration was below the real one
    sa = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' WHERE a = 5 AND b = 5")
    d = sa.locks.duration
    rows = sa.impact.modifications[0].estimate.rows
    assert "CORRELATED_PREDICATES" in _codes(sa)
    # the most selective condition alone (a = 5 or b = 5: about 1% of the rows each, as the ANALYZE sample saw
    # it) bounds the rows from above
    factor = sa.impact.rows_may_be_low_by
    with psycopg.connect(admin_dsn) as conn:
        alone = min(conn.execute(f"EXPLAIN (FORMAT JSON) SELECT 1 FROM cz.t WHERE {c} = 5").fetchone()[0][0]
                    ["Plan"]["Plan Rows"] for c in ("a", "b"))
    assert alone == pytest.approx(ROWS / 100, rel=0.3)
    assert factor == pytest.approx(alone / rows)
    # only the row-dependent part grows: the full scan that finds the rows (no index on a, b) does not
    assert d.rows_seconds < d.seconds
    assert d.upper_seconds == pytest.approx(d.seconds + d.rows_seconds * (factor - 1))
    assert f"{factor:.3g}x" in d.basis or f"{factor:.3g} kata" in d.basis
    with psycopg.connect(admin_dsn) as conn:
        real = conn.execute("SELECT count(*) FROM cz.t WHERE a = 5 AND b = 5").fetchone()[0]
    assert rows * factor >= real > rows * 5        # the old fixed 5x figure did not reach the real count


@pytest.mark.postgres
def test_the_bound_is_in_the_note(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' WHERE a = 5 AND b = 5")
    note = next(n for n in sa.impact.notes if n.code == "CORRELATED_PREDICATES")
    assert "most selective condition alone" in note.message or "En seçici koşul" in note.message


@pytest.mark.postgres
def test_a_comparison_can_at_most_reach_the_whole_table(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' WHERE received > committed")
    rows = sa.impact.modifications[0].estimate.rows
    assert "COLUMN_COMPARISON_ESTIMATE" in _codes(sa)
    assert sa.impact.rows_may_be_low_by == pytest.approx(min(3.0, ROWS / rows), rel=0.05)


@pytest.mark.postgres
def test_the_longer_duration_can_make_row_locks_yellow(admin_dsn, cz):
    sql = "UPDATE cz.t SET pad = 'y' WHERE a = 5 AND b = 5"
    d = _analyze(admin_dsn, cz, sql).locks.duration
    # the red threshold between the estimate and the higher figure
    sa = _analyze(admin_dsn, cz, sql, thresholds=RiskThresholds(lock_seconds_red=(d.seconds + d.upper_seconds) / 2))
    reasons = [r for r in sa.risk.reasons if r.code == "LONG_ROW_LOCKS"]
    assert reasons and reasons[0].level.value == "yellow"
    plain = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' WHERE id < 10",
                     thresholds=RiskThresholds(lock_seconds_red=(d.seconds + d.upper_seconds) / 2))
    assert not any(r.code == "LONG_ROW_LOCKS" for r in plain.risk.reasons)


@pytest.mark.postgres
def test_correlated_conditions_in_an_in_subquery_bound_the_rows(admin_dsn, cz):
    # the Yelp reviews' D1 (benchmarks/RESULTS.md): city and state in an IN (SELECT ...) made the UPDATE's estimate
    # 6.4x too low, and nothing said so
    sql = "UPDATE cz.t SET pad = 'y' WHERE id IN (SELECT id FROM cz.t WHERE a = 5 AND b = 5)"
    sa = _analyze(admin_dsn, cz, sql)
    rows = sa.impact.modifications[0].estimate.rows
    assert "CORRELATED_PREDICATES" in _codes(sa)
    note = _note(sa, "CORRELATED_PREDICATES")
    assert "IN (SELECT ...)" in note
    factor = sa.impact.rows_may_be_low_by
    with psycopg.connect(admin_dsn) as conn:
        real = conn.execute("SELECT count(*) FROM cz.t WHERE a = 5 AND b = 5").fetchone()[0]
    assert real > rows * 5                     # far more than the estimate
    assert rows * factor >= real
    d = sa.locks.duration
    assert d.upper_seconds > d.seconds


@pytest.mark.postgres
def test_a_subquery_with_one_condition_gets_no_bound(admin_dsn, cz):
    sa = _analyze(admin_dsn, cz, "UPDATE cz.t SET pad = 'y' WHERE id IN (SELECT id FROM cz.t WHERE a = 5)")
    assert "CORRELATED_PREDICATES" not in _codes(sa)
    assert sa.impact.rows_may_be_low_by is None


@pytest.mark.postgres
def test_a_range_on_one_column_is_bounded_as_a_whole(admin_dsn, cz):
    # the NYC taxi trips' D6 (benchmarks/RESULTS.md): pickup >= 08:00 AND pickup < 09:00 taken one end at a time
    # bounded 6,051 estimated rows by 10 million, and a false ESTIMATE_MAY_BE_LOW followed
    sql = ("UPDATE cz.t SET pad = 'y' WHERE committed >= 100 AND committed < 110 "
           "AND shipped >= 100 AND shipped < 140")
    sa = _analyze(admin_dsn, cz, sql)
    rows = sa.impact.modifications[0].estimate.rows
    factor = sa.impact.rows_may_be_low_by or 1.0
    with psycopg.connect(admin_dsn) as conn:
        in_window = "SELECT * FROM cz.t WHERE committed >= 100 AND committed < 110"
        planned = conn.execute(f"EXPLAIN (FORMAT JSON) {in_window}").fetchone()[0][0]["Plan"]["Plan Rows"]
        window = conn.execute(f"SELECT count(*) FROM ({in_window})").fetchone()[0]
    # the bound is the planner's own estimate of the window. It is compared with that and not with the real count (1,000):
    # it comes from a random ANALYZE sample and was between 790 and 1,180 in about 300 runs
    assert rows * factor == pytest.approx(planned, rel=0.01)
    assert rows * factor < 3 * window      # one end alone (committed < 110) is ~11 times the window
