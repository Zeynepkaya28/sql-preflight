"""A lock duration computed with the built-in speeds is labelled as an upper bound.

The defaults are deliberately slow; the benchmark measured 4-16x faster speeds on its machine
(benchmarks/RESULTS.md). The risk level stays the same - a cautious answer is not hidden - but the
reader learns that the number is an upper bound and how to give production's speeds instead."""

from __future__ import annotations

import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import Throughput
from preflight.scoring import RiskLevel, RiskThresholds

TIGHT = RiskThresholds(lock_seconds_yellow=0.000001, lock_seconds_red=0.00001)
INDEX = "SET lock_timeout = '3s'; CREATE INDEX orders_status ON shop.orders (status);"


def _lock_reason(result):
    reasons = [r for r in result.statements[1].risk.reasons if r.code == "LONG_BLOCKING_LOCK"]
    assert reasons, [r.code for r in result.statements[1].risk.reasons]
    return reasons[0]


def test_is_default():
    assert all(Throughput().is_default(k) for k in ("scan_mb_per_s", "index_key_mb_per_s",
                                                     "rewrite_mb_per_s", "dml_rows_per_s"))
    measured = Throughput.from_snapshot({"values": {"rewrite_mb_per_s": 100}})
    assert not measured.is_default("rewrite_mb_per_s") and measured.is_default("scan_mb_per_s")
    configured = Throughput(index_key_mb_per_s=400, source=".preflight.toml [throughput]")
    assert not configured.is_default("index_key_mb_per_s") and configured.is_default("rewrite_mb_per_s")


def test_default_speed_is_an_upper_bound(snapshot):
    result = analyze_script(INDEX, snapshot, thresholds=TIGHT)
    duration = result.statements[1].locks.duration
    assert duration.seconds and duration.default_speed
    reason = _lock_reason(result)
    assert result.statements[1].risk.level is RiskLevel.RED       # the level does not change
    assert "preflight calibrate" in reason.message and "[throughput]" in reason.message


def test_measured_or_configured_speed_is_not_labelled(snapshot):
    for throughput in (Throughput(index_key_mb_per_s=400, scan_mb_per_s=400, source=".preflight.toml [throughput]"),
                       Throughput.from_snapshot({"values": {"index_key_mb_per_s": 400, "scan_mb_per_s": 400}})):
        result = analyze_script(INDEX, snapshot, thresholds=TIGHT, throughput=throughput)
        assert not result.statements[1].locks.duration.default_speed
        assert "preflight calibrate" not in _lock_reason(result).message


def test_transaction_total_is_an_upper_bound(snapshot):
    sql = "BEGIN;\nCREATE INDEX orders_status ON shop.orders (status);\nSELECT 1;\nCOMMIT;"
    block = analyze_script(sql, snapshot).transactions[0]
    note = next(n for n in block.notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS")
    assert "~" in note.message and ("üst sınır" in note.message or "upper bound" in note.message)
    measured = Throughput(index_key_mb_per_s=400, scan_mb_per_s=400, source=".preflight.toml [throughput]")
    block = analyze_script(sql, snapshot, throughput=measured).transactions[0]
    note = next(n for n in block.notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS")
    assert "üst sınır" not in note.message and "upper bound" not in note.message


def test_measured_medians_give_an_expected_duration(snapshot):
    measured = Throughput.from_snapshot({"values": {"index_key_mb_per_s": 100, "scan_mb_per_s": 100},
                                         "typical": {"index_key_mb_per_s": 400, "scan_mb_per_s": 400}})
    duration = analyze_script(INDEX, snapshot, throughput=measured).statements[1].locks.duration
    assert duration.expected_seconds == pytest.approx(duration.seconds / 4)


def test_an_index_build_with_a_default_scan_speed_stays_an_upper_bound(snapshot):
    # building an index scans the table first; with only the index speed measured, the scan part uses the
    # default speed, so the figure is still partly the cautious one and is labelled as such
    measured = Throughput.from_snapshot({"values": {"index_key_mb_per_s": 100}, "typical": {"index_key_mb_per_s": 400}})
    d = analyze_script(INDEX, snapshot, throughput=measured).statements[1].locks.duration
    assert d.default_speed and d.expected_seconds is None


def test_rows_get_an_expected_duration_too(snapshot):
    sql = "UPDATE shop.orders SET status = 'x';"   # no WHERE: rows from the statistics, no EXPLAIN needed
    measured = Throughput.from_snapshot({"values": {"dml_rows_per_s": 10_000, "scan_mb_per_s": 50},
                                         "typical": {"dml_rows_per_s": 40_000, "scan_mb_per_s": 200}})
    d = analyze_script(sql, snapshot, throughput=measured).statements[0].locks.duration
    assert d.seconds and d.expected_seconds == pytest.approx(d.seconds / 4)


def test_no_expected_duration_without_medians(snapshot):
    # older snapshots, .preflight.toml values and the defaults: only the cautious figure
    for throughput in (None, Throughput(index_key_mb_per_s=400, scan_mb_per_s=400, source=".preflight.toml [throughput]"),
                       Throughput.from_snapshot({"values": {"index_key_mb_per_s": 400, "scan_mb_per_s": 400}})):
        d = analyze_script(INDEX, snapshot, throughput=throughput).statements[1].locks.duration
        assert d.expected_seconds is None


def test_the_risk_level_still_uses_the_cautious_figure(snapshot):
    measured = Throughput.from_snapshot({"values": {"index_key_mb_per_s": 100, "scan_mb_per_s": 100},
                                         "typical": {"index_key_mb_per_s": 400, "scan_mb_per_s": 400}})
    seconds = analyze_script(INDEX, snapshot, throughput=measured).statements[1].locks.duration.seconds
    # red between the expected and the cautious figure: still red
    result = analyze_script(INDEX, snapshot, throughput=measured,
                            thresholds=RiskThresholds(lock_seconds_yellow=seconds / 10, lock_seconds_red=seconds / 2))
    assert result.statements[1].risk.level is RiskLevel.RED


def test_the_expected_figure_says_it_is_for_a_warm_cache(snapshot):
    # cold caches made the benchmark's statements up to 4x slower (benchmarks/RESULTS.md, cold cache)
    import io

    from rich.console import Console

    from preflight.output import render_check

    measured = Throughput.from_snapshot({"values": {"index_key_mb_per_s": 100, "scan_mb_per_s": 100},
                                         "typical": {"index_key_mb_per_s": 400, "scan_mb_per_s": 400}})
    out = io.StringIO()
    render_check(Console(file=out, width=200, highlight=False), analyze_script(INDEX, snapshot, throughput=measured),
                 "x.sql")
    text = out.getvalue()
    assert "sıcak önbellekte" in text or "warm cache" in text
