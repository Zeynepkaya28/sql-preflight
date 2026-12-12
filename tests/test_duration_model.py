"""Duration estimates: the cost of finding the rows, and speeds measured from a short history."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.lock_catalog import Throughput
from preflight.analyzers.pipeline import analyze_script
from preflight.calibrate import calibrate
from preflight.metadata import connect_readonly, take_snapshot
from preflight.metadata.snapshot import FEW_SAMPLES_FACTOR


@pytest.fixture(scope="module")
def dm(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS dm CASCADE")
        conn.execute("CREATE SCHEMA dm")
        conn.execute("CREATE TABLE dm.big (id bigint PRIMARY KEY, k int, pad text)")
        conn.execute("INSERT INTO dm.big SELECT g, g % 1000, repeat('x', 200) FROM generate_series(1, 200000) g")
        conn.execute("CREATE TABLE dm.small (id int PRIMARY KEY, flag int)")
        conn.execute("INSERT INTO dm.small SELECT g, 0 FROM generate_series(1, 1000) g")
        conn.execute("VACUUM ANALYZE dm.big, dm.small")
    yield take_snapshot(admin_dsn, schemas=["dm"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA dm CASCADE")


def _duration(dsn, snap, sql):
    with connect_readonly(dsn) as conn:
        return analyze_script(sql, snap, LiveExplainSource(conn)).statements[0].locks.duration


@pytest.mark.postgres
def test_finding_the_rows_by_a_full_scan_is_counted(admin_dsn, dm):
    # few rows change, but finding them reads all of dm.big (no index on pad, k)
    sql = "UPDATE dm.small SET flag = 1 WHERE id IN (SELECT k FROM dm.big WHERE pad LIKE 'y%');"
    d = _duration(admin_dsn, dm, sql)
    big_mb = dm.table("big", "dm").size_bytes / 1024 / 1024
    assert "full scan" in d.basis or "tam tarama" in d.basis
    assert d.seconds >= big_mb / Throughput().scan_mb_per_s
    # an index lookup reads no table in full: only the rows count
    d = _duration(admin_dsn, dm, "UPDATE dm.big SET k = 0 WHERE id = 5;")
    assert "full scan" not in d.basis and "tam tarama" not in d.basis


@pytest.fixture(scope="module")
def one_run(pg_container):
    """A server whose history holds a single CREATE INDEX."""
    from preflight.shadow import ShadowServer

    with ShadowServer(server_args=["-c", "shared_preload_libraries=pg_stat_statements"],
                      name_prefix="preflight-test-few") as server:
        dsn = server.dsn("postgres")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_stat_statements")
            conn.execute("CREATE TABLE big (id bigint PRIMARY KEY, a int, pad text)")
            conn.execute("INSERT INTO big SELECT g, g % 97, repeat('x', 100) FROM generate_series(1, 300000) g")
            conn.execute("VACUUM ANALYZE big")
            conn.execute("SELECT pg_stat_statements_reset()")
            conn.execute("CREATE INDEX big_a ON big (a)")
        yield server


@pytest.mark.postgres
def test_a_speed_from_one_past_run_is_used_with_a_further_margin(one_run):
    dsn = one_run.dsn("postgres")
    snap = take_snapshot(dsn, schemas=["public"])
    assert snap.throughput is not None
    assert snap.throughput["samples"]["index_build_mb_per_s"] == 1
    with psycopg.connect(dsn) as conn:
        suggested = calibrate(conn, take_snapshot(dsn, schemas=["public"], measure_throughput=False)).suggested
    expected = suggested["index_build_mb_per_s"] * FEW_SAMPLES_FACTOR
    assert snap.throughput["values"]["index_build_mb_per_s"] == pytest.approx(expected, rel=0.05)
    note = next(n for n in snap.notes if n.code == "THROUGHPUT_MEASURED")
    assert "index_build_mb_per_s" in note.message and ("1-2" in note.message)


@pytest.mark.postgres
def test_the_snapshot_keeps_the_median_speed_too(one_run):
    # the cautious value is 50% of the median, and 50% again with one or two past runs
    dsn = one_run.dsn("postgres")
    snap = take_snapshot(dsn, schemas=["public"])
    with psycopg.connect(dsn) as conn:
        report = calibrate(conn, take_snapshot(dsn, schemas=["public"], measure_throughput=False))
    typical = snap.throughput["typical"]["index_build_mb_per_s"]
    assert typical == pytest.approx(report.medians["index_build_mb_per_s"], rel=0.05)
    assert typical == pytest.approx(snap.throughput["values"]["index_build_mb_per_s"] * 4, rel=0.05)
