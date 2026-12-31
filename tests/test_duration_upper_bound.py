"""A lock duration computed with the built-in speeds is labelled as an upper bound.

The defaults are deliberately slow; the benchmark measured 4-16x faster speeds on its machine
(benchmarks/RESULTS.md). The risk level stays the same - a cautious answer is not hidden - but the
reader learns that the number is an upper bound and how to give production's speeds instead."""

from __future__ import annotations

import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import DEFAULT_THROUGHPUT, FAST_SERVER, Throughput
from preflight.analyzers.locks import fmt_seconds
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


BIG = 40 * 1024 ** 3


def _big(snapshot):
    """The same schema with a large orders table, so that the figures are seconds and not "under 1 s"."""
    import copy

    big = copy.deepcopy(snapshot)
    table = next(t for t in big.tables if t.qualified == "shop.orders")
    table.size_bytes = table.total_size_bytes = BIG
    table.reltuples = 200_000_000
    return big


def _text(result) -> str:
    import io

    from rich.console import Console

    from preflight.output import render_check

    out = io.StringIO()
    render_check(Console(file=out, width=400, highlight=False), result, "x.sql")
    return out.getvalue()


def test_default_speeds_also_give_the_figure_of_a_fast_server(snapshot):
    sql = "ALTER TABLE shop.orders ALTER COLUMN id TYPE numeric; UPDATE shop.orders SET status = 'x';"
    rewrite, rows = [s.locks.duration for s in analyze_script(sql, _big(snapshot)).statements]
    assert rewrite.default_speed and rewrite.expected_seconds is None
    assert rewrite.fast_seconds and rewrite.fast_seconds < rewrite.seconds / 3
    slow, fast = (200_000_000 / rate + BIG / 1024 ** 2 / mb for rate, mb in (
        (DEFAULT_THROUGHPUT.dml_rows_per_s, DEFAULT_THROUGHPUT.scan_mb_per_s), (FAST_SERVER["dml_rows_per_s"], FAST_SERVER["scan_mb_per_s"])))
    assert rows.fast_seconds / rows.seconds == pytest.approx(fast / slow, rel=0.35)


def test_every_built_in_speed_has_a_fast_one():
    speeds = [f for f in Throughput.__dataclass_fields__ if f.endswith(("mb_per_s", "rows_per_s"))]
    assert set(FAST_SERVER) == set(speeds)
    assert all(FAST_SERVER[key] > 2 * getattr(DEFAULT_THROUGHPUT, key) for key in speeds)


def test_the_reports_show_both_figures(snapshot):
    big = _big(snapshot)
    result = analyze_script("BEGIN;\nCREATE INDEX orders_status ON shop.orders (status);\nSELECT 1;\nCOMMIT;", big)
    d = result.statements[1].locks.duration
    both = (f"hızlı bir sunucuda ~{fmt_seconds(d.fast_seconds)}, en çok ~{fmt_seconds(d.seconds)}",
            f"~{fmt_seconds(d.fast_seconds)} on a fast server, at most ~{fmt_seconds(d.seconds)}")
    note = next(n for n in result.transactions[0].notes if n.code == "LOCK_HELD_ACROSS_STATEMENTS")
    assert max(_text(result).count(b) for b in both) >= 3       # the statement, the transaction and its note
    assert any(b in note.message for b in both)
    message = _lock_reason(result).message
    assert f"~{fmt_seconds(d.fast_seconds)}" in message and ("hızlı bir sunucuda" in message or "on a fast server" in message)


def test_the_same_figure_is_not_written_twice(snapshot):
    result = analyze_script(INDEX, snapshot, thresholds=TIGHT)     # a small table: both are under a second
    d = result.statements[1].locks.duration
    assert d.fast_seconds and d.fast_seconds < d.seconds < 1
    text = _text(result) + _lock_reason(result).message
    assert "hızlı bir sunucuda" not in text and "on a fast server" not in text
    assert "en çok ~" in text or "at most ~" in text


def test_the_fast_figure_does_not_lower_the_risk(snapshot):
    big = _big(snapshot)
    d = analyze_script(INDEX, big).statements[1].locks.duration
    between = RiskThresholds(lock_seconds_yellow=d.fast_seconds / 2, lock_seconds_red=(d.fast_seconds + d.seconds) / 2)
    assert analyze_script(INDEX, big, thresholds=between).statements[1].risk.level is RiskLevel.RED


def test_measured_and_configured_speeds_have_no_fast_figure(snapshot):
    values = {k: 400 for k in FAST_SERVER}
    for throughput in (Throughput(**values, source=".preflight.toml [throughput]"), Throughput.from_snapshot({"values": values}),
                       Throughput.from_snapshot({"values": values, "typical": {k: 800 for k in values}})):
        for sa in analyze_script(INDEX, _big(snapshot), throughput=throughput).statements[1:]:
            assert sa.locks.duration.fast_seconds is None and "hızlı bir sunucuda" not in _text_of(sa)


def _text_of(sa) -> str:
    return " ".join(r.message for r in sa.risk.reasons)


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
