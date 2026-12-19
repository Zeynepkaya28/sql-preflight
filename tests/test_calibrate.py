"""'preflight calibrate': [throughput] from the server's own pg_stat_statements history."""

from __future__ import annotations

import json

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.calibrate import calibrate
from preflight.cli import app
from preflight.config import load_config
from preflight.metadata import connect_readonly, take_snapshot

pytestmark = pytest.mark.postgres
runner = CliRunner()
MARKER = "calib-marker-91c2"


@pytest.fixture(scope="module")
def history(pg_container):
    """A server where a few migrations and a large UPDATE have already run."""
    from preflight.shadow import ShadowServer

    args = ["-c", "shared_preload_libraries=pg_stat_statements"]
    with ShadowServer(server_args=args, name_prefix="preflight-test-calib") as server:
        dsn = server.dsn("postgres")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_stat_statements")
            conn.execute("CREATE TABLE big (id bigint PRIMARY KEY, v int, pad text)")
            conn.execute("INSERT INTO big SELECT g, g % 100, repeat('x', 100) FROM generate_series(1, 300000) g")
            conn.execute("VACUUM ANALYZE big")
            conn.execute("SELECT pg_stat_statements_reset()")
            conn.execute(f"CREATE INDEX /* {MARKER} */ big_v ON big (v)")
            conn.execute("CREATE INDEX big_brin ON big USING brin (id)")      # a BRIN build gives no sample
            conn.execute("ALTER TABLE big ADD COLUMN r float8 DEFAULT random()")    # rewrite
            conn.execute("UPDATE big SET v = v + 1 WHERE id <= 200000")
            conn.execute("CREATE INDEX CONCURRENTLY big_pad ON big (pad)")
        yield dsn


def test_calibration_from_history(history):
    snap = take_snapshot(history)
    with connect_readonly(history) as conn:
        report = calibrate(conn, snap)
    fields = {s.field for s in report.samples}
    assert {"index_key_mb_per_s", "rewrite_mb_per_s", "dml_rows_per_s"} <= fields
    for s in report.samples:
        assert s.rate > 0 and s.seconds > 0
    dml = next(s for s in report.samples if s.field == "dml_rows_per_s")
    assert dml.amount == 200000 and dml.table == "public.big"
    for key, value in report.suggested.items():
        rates = sorted(s.rate for s in report.samples if s.field == key)
        assert value == pytest.approx(rates[len(rates) // 2] * 0.5) or len(rates) % 2 == 0
    codes = {n.code for n in report.notes}
    assert "CONCURRENTLY_SKIPPED" in codes and "CURRENT_SIZES" in codes
    assert "NO_SAMPLES" in codes          # nothing measured a plain scan: the default stays
    assert not any(s.field == "scan_mb_per_s" for s in report.samples)   # BRIN reads faster than a scan


def test_cli_prints_valid_toml_and_never_query_texts(history, tmp_path):
    result = runner.invoke(app, ["calibrate", "--dsn", history, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert MARKER not in result.stdout and "CREATE INDEX" not in result.stdout
    (tmp_path / ".preflight.toml").write_text(data["toml"], encoding="utf-8")
    config = load_config(root=tmp_path)                       # the suggestion is a valid configuration
    # the TOML suggestion is rounded to whole numbers
    assert config.throughput.index_key_mb_per_s == round(data["suggested"]["index_key_mb_per_s"])


def test_without_pg_stat_statements(admin_dsn, snapshot):
    with connect_readonly(admin_dsn) as conn:
        report = calibrate(conn, snapshot)
    assert report.samples == [] and "WORKLOAD_UNAVAILABLE" in {n.code for n in report.notes}
