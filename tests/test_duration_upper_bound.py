"""A lock duration computed with the built-in speeds is labelled as an upper bound.

The defaults are deliberately slow; the benchmark measured 4-16x faster speeds on its machine
(benchmarks/RESULTS.md). The risk level stays the same - a cautious answer is not hidden - but the
reader learns that the number is an upper bound and how to give production's speeds instead."""

from __future__ import annotations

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
    assert all(Throughput().is_default(k) for k in ("scan_mb_per_s", "index_build_mb_per_s",
                                                     "rewrite_mb_per_s", "dml_rows_per_s"))
    measured = Throughput.from_snapshot({"values": {"rewrite_mb_per_s": 100}})
    assert not measured.is_default("rewrite_mb_per_s") and measured.is_default("scan_mb_per_s")
    configured = Throughput(index_build_mb_per_s=400, source=".preflight.toml [throughput]")
    assert not configured.is_default("index_build_mb_per_s") and configured.is_default("rewrite_mb_per_s")


def test_default_speed_is_an_upper_bound(snapshot):
    result = analyze_script(INDEX, snapshot, thresholds=TIGHT)
    duration = result.statements[1].locks.duration
    assert duration.seconds and duration.default_speed
    reason = _lock_reason(result)
    assert result.statements[1].risk.level is RiskLevel.RED       # the level does not change
    assert "preflight calibrate" in reason.message and "[throughput]" in reason.message


def test_measured_or_configured_speed_is_not_labelled(snapshot):
    for throughput in (Throughput(index_build_mb_per_s=400, source=".preflight.toml [throughput]"),
                       Throughput.from_snapshot({"values": {"index_build_mb_per_s": 400}})):
        result = analyze_script(INDEX, snapshot, thresholds=TIGHT, throughput=throughput)
        assert not result.statements[1].locks.duration.default_speed
        assert "preflight calibrate" not in _lock_reason(result).message


def test_transaction_total_is_an_upper_bound(snapshot):
    sql = "BEGIN;\nCREATE INDEX orders_status ON shop.orders (status);\nSELECT 1;\nCOMMIT;"
    block = analyze_script(sql, snapshot).transactions[0]
    note = next(n for n in block.notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS")
    assert "~" in note.message and ("üst sınır" in note.message or "upper bound" in note.message)
    measured = Throughput(index_build_mb_per_s=400, source=".preflight.toml [throughput]")
    block = analyze_script(sql, snapshot, throughput=measured).transactions[0]
    note = next(n for n in block.notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS")
    assert "üst sınır" not in note.message and "upper bound" not in note.message
