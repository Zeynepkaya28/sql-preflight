"""With a cold cache, index searches read their pages one at a time from disk.

Measured on PostgreSQL 18 with the Instacart data (benchmarks/RESULTS.md, cold cache): D8, a DELETE that
finds its rows with 5,474 index searches, took 0.45 s warm and 6.9 s cold; the searches waited 5,954 ms
for 11,221 page reads while the 196 MB sequential scan beside them waited 4 ms. The report adds a
cold-cache figure: the duration plus one random read per page the plan's index searches read."""

from __future__ import annotations

import copy

import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.estimates import summarize_plan
from preflight.analyzers.lock_catalog import Throughput
from preflight.metadata.models import ColumnStats
from preflight.scoring import RiskLevel, RiskThresholds

DELETE = "DELETE FROM shop.orders WHERE user_id IN (SELECT id FROM shop.users WHERE email LIKE 'x%');"


def _plan(inner: str = "Index Scan", outer_rows: float = 5000, inner_rows: float = 2) -> dict:
    """The shape PostgreSQL 18 gave for D8: a Nested Loop whose inner side is an index scan."""
    inner_node = {"Node Type": inner, "Parent Relationship": "Inner", "Relation Name": "orders",
                  "Schema": "shop", "Alias": "orders", "Plan Rows": inner_rows, "Total Cost": 8}
    if inner != "Seq Scan":
        inner_node["Index Name"] = "orders_user_id"
    return {"Plan": {
        "Node Type": "ModifyTable", "Operation": "Delete", "Relation Name": "orders", "Schema": "shop",
        "Alias": "orders", "Plan Rows": 0, "Total Cost": 1000,
        "Plans": [{"Node Type": "Nested Loop", "Parent Relationship": "Outer",
                   "Plan Rows": outer_rows * inner_rows, "Total Cost": 1000,
                   "Plans": [{"Node Type": "Seq Scan", "Parent Relationship": "Outer", "Relation Name": "users",
                              "Schema": "shop", "Alias": "users", "Plan Rows": outer_rows, "Total Cost": 100},
                             inner_node]}]}}


class _Source:
    name = "explain"

    def __init__(self, plan: dict) -> None:
        self.plan = plan

    def explain(self, sql: str, *, generic: bool) -> dict:
        return self.plan


def _big(snapshot, correlation: float | None, pages: int = 1_000_000):
    """The test snapshot with shop.orders made large (10M rows, 8 GB) and user_id's correlation set."""
    snap = copy.deepcopy(snapshot)
    orders = next(t for t in snap.tables if t.schema == "shop" and t.name == "orders")
    orders.reltuples, orders.relpages, orders.size_bytes = 10_000_000, pages, pages * 8192
    orders.stats = [s for s in orders.stats if s.attname != "user_id"]
    orders.stats.append(ColumnStats(attname="user_id", inherited=False, correlation=correlation))
    return snap


def _duration(snap, plan, ms=1.0, thresholds=None):
    result = analyze_script(DELETE, snap, _Source(plan), throughput=Throughput(random_read_ms=ms),
                            **({"thresholds": thresholds} if thresholds else {}))
    return result.statements[0]


def test_the_inner_side_of_a_nested_loop_runs_once_per_outer_row():
    scans = summarize_plan(_plan(outer_rows=6272, inner_rows=90)).scans
    inner = next(s for s in scans if s.node_type == "Index Scan")
    outer = next(s for s in scans if s.node_type == "Seq Scan")
    assert inner.loops == 6272 and outer.loops == 1


def test_rows_stored_in_index_order_cost_one_heap_page_per_search(snapshot):
    d = _duration(_big(snapshot, correlation=1.0), _plan()).locks.duration
    # 5,000 searches x (1 index leaf + 1 heap page)
    assert d.random_reads == pytest.approx(10_000)
    assert d.cold_seconds == pytest.approx(d.seconds + 10.0)
    assert "10,000" in d.basis and "1 ms" in d.basis


def test_scattered_rows_cost_one_heap_page_each(snapshot):
    d = _duration(_big(snapshot, correlation=0.1), _plan()).locks.duration
    assert d.random_reads == pytest.approx(5000 * (1 + 2))


def test_an_index_only_scan_reads_no_heap_pages(snapshot):
    d = _duration(_big(snapshot, correlation=0.1), _plan(inner="Index Only Scan")).locks.duration
    assert d.random_reads == pytest.approx(5000)


def test_reads_are_capped_at_the_pages_there_are(snapshot):
    # a page read once stays cached: never more reads than table + index pages
    snap = _big(snapshot, correlation=0.1, pages=1000)
    index = next(i for t in snap.tables if t.name == "orders" for i in t.indexes if i.name == "orders_user_id")
    d = _duration(snap, _plan(), ms=1000).locks.duration
    assert d.random_reads == 1000 + index.relpages


def test_the_read_time_comes_from_the_configuration(snapshot):
    d = _duration(_big(snapshot, correlation=1.0), _plan(), ms=0.5).locks.duration
    assert d.cold_seconds == pytest.approx(d.seconds + 5.0)


def test_a_sequential_scan_gets_no_cold_figure(snapshot):
    # read-ahead makes it nearly as fast cold (4 ms of waiting for 196 MB in the measurement)
    d = _duration(_big(snapshot, correlation=1.0), _plan(inner="Seq Scan")).locks.duration
    assert d.cold_seconds is None and d.random_reads is None


def test_a_small_cold_cost_is_not_shown(snapshot):
    d = _duration(_big(snapshot, correlation=1.0), _plan(outer_rows=10)).locks.duration
    assert d.cold_seconds is None


def test_a_long_cold_figure_warns_but_keeps_the_level(snapshot):
    thresholds = RiskThresholds(lock_seconds_red=8.0)
    s = _duration(_big(snapshot, correlation=1.0), _plan(), thresholds=thresholds)
    d = s.locks.duration
    assert d.seconds < 8.0 <= d.cold_seconds
    reasons = [r for r in s.risk.reasons if r.code == "LONG_ROW_LOCKS"]
    assert reasons and reasons[0].level is RiskLevel.YELLOW
    assert "soğuk" in reasons[0].message or "cold" in reasons[0].message
    assert s.risk.level is not RiskLevel.RED


# -- production's cache statistics (snapshot.throughput["cache"])

from preflight.analyzers.lock_catalog import CacheStats  # noqa: E402
from preflight.config import ConfigError, load_config  # noqa: E402
from preflight.metadata.models import Snapshot  # noqa: E402


def _with_cache(snapshot, correlation=1.0, **cache):
    snap = _big(snapshot, correlation)
    snap.throughput = {"cache": cache}
    return snap


def test_cache_stats_from_a_snapshot_ignore_bad_values():
    stats = CacheStats.from_snapshot({"cache": {"hit_ratio": {"a.t": 0.9, "a.i": 1.5, "a.x": "y", "a.b": True},
                                                "read_ms": -1}})
    assert stats.hit_ratio == (("a.t", 0.9),) and stats.read_ms is None
    assert CacheStats.from_snapshot({"values": {}}) is None and CacheStats.from_snapshot(None) is None


def test_past_hit_ratios_give_a_likely_figure(snapshot):
    snap = _with_cache(snapshot, hit_ratio={"shop.orders": 0.9, "shop.orders_user_id": 0.5})
    d = _duration(snap, _plan()).locks.duration
    # 5,000 index pages x 50% + 5,000 table pages x 10% from disk
    assert d.random_reads == pytest.approx(10_000) and d.likely_reads == pytest.approx(3000)
    assert d.likely_cold_seconds == pytest.approx(d.seconds + 3.0)
    assert "90%" in d.basis and "50%" in d.basis


def test_a_relation_without_a_ratio_counts_as_all_from_disk(snapshot):
    snap = _with_cache(snapshot, hit_ratio={"shop.orders": 1.0})
    d = _duration(snap, _plan()).locks.duration
    assert d.likely_reads == pytest.approx(5000)          # the index pages


def test_no_ratios_no_likely_figure(snapshot):
    d = _duration(_with_cache(snapshot, read_ms=0.2), _plan()).locks.duration
    assert d.cold_seconds is not None and d.likely_cold_seconds is None


def test_a_slower_measured_read_time_is_used(snapshot):
    d = _duration(_with_cache(snapshot, read_ms=2.0), _plan(), ms=1.0).locks.duration
    assert d.cold_seconds == pytest.approx(d.seconds + 20.0)
    assert "measured" in d.basis or "ölçülen" in d.basis


def test_a_faster_measured_read_time_is_not_used(snapshot):
    # pg_stat_io's mean includes kernel-cache and read-ahead reads: lower than a random disk read
    d = _duration(_with_cache(snapshot, read_ms=0.1), _plan(), ms=1.0).locks.duration
    assert d.cold_seconds == pytest.approx(d.seconds + 10.0)


def test_a_configured_read_time_wins(snapshot):
    snap = _with_cache(snapshot, read_ms=2.0)
    configured = Throughput(random_read_ms=0.5, source=".preflight.toml [throughput]")
    result = analyze_script(DELETE, snap, _Source(_plan()), throughput=configured)
    d = result.statements[0].locks.duration
    assert d.cold_seconds == pytest.approx(d.seconds + 5.0)


def test_cache_is_not_a_setting(tmp_path):
    (tmp_path / ".preflight.toml").write_text("[throughput]\ncache = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_path / ".preflight.toml")
    (tmp_path / ".preflight.toml").write_text("[throughput]\nrandom_read_ms = 0.5\n", encoding="utf-8")
    assert load_config(tmp_path / ".preflight.toml").throughput.random_read_ms == 0.5


def test_a_snapshot_measures_the_hit_ratios_with_a_plain_role(ro_role_dsn):
    # pg_statio_* and pg_stat_io need no privilege (checked on PostgreSQL 18); track_io_timing is off
    from preflight.metadata import take_snapshot

    snap = take_snapshot(ro_role_dsn, schemas=["shop"])
    cache = (snap.throughput or {}).get("cache", {})
    assert cache.get("hit_ratio"), snap.notes
    assert all(0 <= v <= 1 for v in cache["hit_ratio"].values())
    assert "read_ms" not in cache and any(n.code == "READ_TIME_NOT_MEASURED" for n in snap.notes)
    # stored in the snapshot file as it is
    assert Snapshot.from_dict(snap.to_dict()).throughput["cache"] == cache
