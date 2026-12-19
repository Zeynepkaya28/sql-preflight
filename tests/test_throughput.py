"""Configurable throughput ([throughput] in .preflight.toml) drives lock-duration estimates."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import DEFAULT_THROUGHPUT, Throughput, Work
from preflight.cli import EXIT_INPUT_ERROR, app
from preflight.config import ConfigError, load_config

sys.path.insert(0, str(Path(__file__).parent.parent / "benchmarks"))
from run_benchmark import suggested_throughput  # noqa: E402

runner = CliRunner()


def test_defaults_are_unchanged_and_conservative():
    assert DEFAULT_THROUGHPUT.mb_per_s(Work.SCAN) == 150
    assert DEFAULT_THROUGHPUT.mb_per_s(Work.INDEX_BUILD) == 50
    assert DEFAULT_THROUGHPUT.mb_per_s(Work.REWRITE) == 40
    assert DEFAULT_THROUGHPUT.dml_rows_per_s == 20_000
    assert DEFAULT_THROUGHPUT.source == "varsayılan"


def test_config_throughput(tmp_path):
    path = tmp_path / ".preflight.toml"
    path.write_text("[throughput]\nscan_mb_per_s = 800\ndml_rows_per_s = 45000\n", encoding="utf-8")
    t = load_config(path).throughput
    assert t.scan_mb_per_s == 800 and t.dml_rows_per_s == 45_000
    assert t.index_build_mb_per_s == 50          # not given: default kept
    assert t.source == ".preflight.toml [throughput]"
    assert load_config(root=tmp_path / "nowhere").throughput == DEFAULT_THROUGHPUT


@pytest.mark.parametrize("content", [
    "[throughput]\nscan_mb_per_s = 0",
    "[throughput]\nscan_mb_per_s = -5",
    "[throughput]\nscan_mb_per_s = true",
    '[throughput]\nscan_mb_per_s = "fast"',
    "[throughput]\nscan_mbps = 100",          # typo: unknown key
    "[throughput]\nsource = 1",               # internal field is not settable
])
def test_invalid_throughput(tmp_path, content):
    path = tmp_path / "c.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_benchmark_suggestion_round_trips_through_config(tmp_path):
    calibration = {"mb_per_s": {"scan": {"measured_median": 1615.3}, "index_build": {"measured_median": 613.0},
                                "rewrite": {"measured_median": 202.4}},
                   "dml_rows_per_s": {"measured_median": 92816.0}}
    snippet = suggested_throughput(calibration)
    path = tmp_path / ".preflight.toml"
    path.write_text(snippet, encoding="utf-8")
    t = load_config(path).throughput
    assert (t.scan_mb_per_s, t.index_build_mb_per_s, t.rewrite_mb_per_s, t.dml_rows_per_s) == (810, 310, 100, 46_000)
    assert suggested_throughput({"mb_per_s": {}, "dml_rows_per_s": {}}) == ""


def test_example_config_documents_throughput():
    text = (Path(__file__).parent.parent / "examples" / ".preflight.toml").read_text(encoding="utf-8")
    assert "[throughput]" in text


@pytest.mark.postgres
def test_duration_scales_with_throughput(snapshot):
    sql = "CREATE INDEX orders_status ON shop.orders (status)"
    default = analyze_script(sql, snapshot).statements[0].locks.duration
    fast = analyze_script(sql, snapshot, throughput=Throughput(index_key_mb_per_s=150, scan_mb_per_s=1500,
                                                               source="test")) \
        .statements[0].locks.duration
    assert default.seconds == pytest.approx(fast.seconds * 10)
    assert "varsayılan" in default.basis and "(test)" in fast.basis

    rows = "DELETE FROM shop.audit_log"
    slow = analyze_script(rows, snapshot, throughput=Throughput(dml_rows_per_s=10)).statements[0].locks.duration
    assert "10 satır/sn" in slow.basis


@pytest.mark.postgres
def test_check_and_ci_read_throughput_from_config(snapshot, tmp_path, monkeypatch):
    snap = tmp_path / "snap.json"
    snapshot.save(snap)
    (tmp_path / "m.sql").write_text("CREATE INDEX orders_status ON shop.orders (status);", encoding="utf-8")
    (tmp_path / ".preflight.toml").write_text("[throughput]\nindex_key_mb_per_s = 500\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["check", "m.sql", "--snapshot", str(snap), "--json"])
    assert result.exit_code == 0, result.output
    basis = json.loads(result.stdout)["statements"][0]["locks"]["duration"]["basis"]
    assert "500 MB/sn (.preflight.toml [throughput])" in basis

    out = tmp_path / "r.json"
    result = runner.invoke(app, ["ci", "m.sql", "--root", str(tmp_path), "--snapshot", str(snap), "--no-shadow",
                                 "--json-out", str(out)])
    assert result.exit_code == 0, result.output
    report = json.loads(out.read_text(encoding="utf-8"))
    stmt = report["files"][0]["analysis"]["statements"][0]
    assert "500 MB/sn" in stmt["locks"]["duration"]["basis"]

    (tmp_path / ".preflight.toml").write_text("[throughput]\nindex_key_mb_per_s = 0\n", encoding="utf-8")
    assert runner.invoke(app, ["check", "m.sql", "--snapshot", str(snap)]).exit_code == EXIT_INPUT_ERROR
