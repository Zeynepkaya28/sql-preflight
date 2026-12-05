"""Transaction ID / multixact wraparound warnings."""

from __future__ import annotations

import copy

import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.scoring import RiskLevel

pytestmark = pytest.mark.postgres


def _aged(snapshot, table="orders", xid_age=None, mxid_age=None, reloptions=None, db_xid_age=None):
    snap = copy.deepcopy(snapshot)
    t = snap.table(table, "shop")
    if xid_age is not None:
        t.xid_age = xid_age
    if mxid_age is not None:
        t.mxid_age = mxid_age
    if reloptions is not None:
        t.reloptions = reloptions
    if db_xid_age is not None:
        snap.server.xid_age = db_xid_age
    return snap


def _codes(result, index=1):
    return [n.code for n in result.statements[index - 1].notes]


def test_snapshot_captures_ages_and_settings(snapshot):
    assert isinstance(snapshot.server.xid_age, int) and snapshot.server.xid_age > 0
    assert isinstance(snapshot.server.mxid_age, int)
    orders = snapshot.table("orders", "shop")
    assert isinstance(orders.xid_age, int) and orders.xid_age >= 0
    assert snapshot.settings["autovacuum_freeze_max_age"]["setting"] == "200000000"
    assert snapshot.settings["vacuum_failsafe_age"]["setting"] == "1600000000"


def test_fresh_database_has_no_findings(snapshot):
    result = analyze_script("ALTER TABLE shop.orders ADD COLUMN note text;", snapshot)
    assert not {"ANTI_WRAPAROUND_VACUUM", "WRAPAROUND_FAILSAFE"} & set(_codes(result))
    assert "WRAPAROUND_IMMINENT" not in {n.code for n in result.notes}


def test_ddl_waits_for_anti_wraparound_vacuum(snapshot):
    snap = _aged(snapshot, xid_age=250_000_000)
    ddl = analyze_script("ALTER TABLE shop.orders ADD COLUMN note text;", snap)
    assert "ANTI_WRAPAROUND_VACUUM" in _codes(ddl)
    assert ddl.statements[0].risk.level is not RiskLevel.GREEN
    # row-level writes do not conflict with VACUUM's SHARE UPDATE EXCLUSIVE
    dml = analyze_script("INSERT INTO shop.orders (id, user_id, total, status) VALUES (999999, 1, 1, 'new');", snap)
    assert "ANTI_WRAPAROUND_VACUUM" not in _codes(dml)


def test_per_table_reloption_lowers_the_threshold(snapshot):
    snap = _aged(snapshot, xid_age=150_000, reloptions=["autovacuum_freeze_max_age=100000"])
    result = analyze_script("CREATE INDEX CONCURRENTLY orders_note ON shop.orders (status);", snap)
    assert "ANTI_WRAPAROUND_VACUUM" in _codes(result)       # SHARE UPDATE EXCLUSIVE conflicts with itself


def test_multixact_age(snapshot):
    snap = _aged(snapshot, mxid_age=450_000_000)
    result = analyze_script("ALTER TABLE shop.orders ADD COLUMN note text;", snap)
    assert "ANTI_WRAPAROUND_VACUUM" in _codes(result)
    assert any("MultiXact" in n.message for n in result.statements[0].notes)


def test_failsafe_is_red_even_for_plain_writes(snapshot):
    snap = _aged(snapshot, xid_age=1_700_000_000)
    result = analyze_script("UPDATE shop.orders SET status = 'x' WHERE id = 1;", snap)
    assert "WRAPAROUND_FAILSAFE" in _codes(result)
    assert result.statements[0].risk.level is RiskLevel.RED


def test_database_close_to_wraparound_is_red(snapshot):
    snap = _aged(snapshot, db_xid_age=2 ** 31 - 10_000_000)
    result = analyze_script("SELECT 1;", snap)
    assert "WRAPAROUND_IMMINENT" in {n.code for n in result.notes}
    assert result.risk.level is RiskLevel.RED


def test_old_snapshot_says_it_was_not_analyzed(snapshot):
    snap = copy.deepcopy(snapshot)
    snap.server.xid_age = None
    snap.table("orders", "shop").xid_age = 250_000_000
    result = analyze_script("ALTER TABLE shop.orders ADD COLUMN note text;", snap)
    assert "WRAPAROUND_NOT_CAPTURED" in {n.code for n in result.notes}
    assert "ANTI_WRAPAROUND_VACUUM" not in _codes(result)
