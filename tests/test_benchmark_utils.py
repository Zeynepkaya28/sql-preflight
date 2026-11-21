"""Metric helpers of the benchmark script (benchmarks/run_benchmark.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "benchmarks"))
from run_benchmark import q_error, summary  # noqa: E402
from workload import DDL, DML, QUERIES  # noqa: E402

from preflight.parser import parse  # noqa: E402


def test_q_error_is_symmetric_and_clamped():
    assert q_error(100, 10) == q_error(10, 100) == 10
    assert q_error(0, 0) == 1           # both clamped to 1
    assert q_error(5, 0) == 5
    assert q_error(None, 3) is None


def test_summary_percentiles():
    s = summary([1, 1, 2, 4, 10])
    assert s["n"] == 5 and s["median"] == 2 and s["max"] == 10
    assert s["within_2x"] == pytest.approx(0.6) and s["within_10x"] == 1
    assert summary([])["n"] == 0


def test_workload_parses_with_the_tool():
    for item in [*DML, *DDL, *QUERIES]:
        result = parse(item.sql)
        assert result.ok and len(result.statements) == 1, item.id
