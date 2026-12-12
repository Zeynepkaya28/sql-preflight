"""Risk scoring: levels, reasons, thresholds, and 'incomplete is never green'."""

from __future__ import annotations

import pytest

from preflight.analyzers import analyze_script
from preflight.scoring import RiskLevel, RiskThresholds
from preflight.shadow import ShadowExplainSource


def codes(risk) -> set[str]:
    return {r.code for r in risk.reasons}


def test_parse_only_is_never_green():
    result = analyze_script("SELECT 1;")
    assert result.risk.level is RiskLevel.YELLOW
    assert "SNAPSHOT_MISSING" in codes(result.risk)


def test_dynamic_code_is_yellow_even_without_snapshot():
    result = analyze_script("DO $$ BEGIN EXECUTE 'DROP TABLE x'; END $$;")
    assert result.statements[0].risk.level is RiskLevel.YELLOW
    assert "DYNAMIC_CODE" in codes(result.statements[0].risk)


def test_levels_have_emoji_and_labels():
    assert RiskLevel.RED.emoji == "🔴" and RiskLevel.YELLOW.emoji == "🟡" and RiskLevel.GREEN.emoji == "🟢"
    assert RiskLevel.RED.label == "Yüksek risk"


pg = pytest.mark.postgres


@pg
def test_statement_that_will_fail_is_red(snapshot):
    result = analyze_script("BEGIN; CREATE INDEX CONCURRENTLY ix ON shop.orders (status); COMMIT;", snapshot)
    risk = result.statements[1].risk
    assert risk.level is RiskLevel.RED
    assert "NOT_ALLOWED_IN_TRANSACTION" in codes(risk)


@pg
def test_unknown_row_count_is_not_green(snapshot):
    result = analyze_script("DELETE FROM shop.orders WHERE status = 'open'", snapshot)
    risk = result.statements[0].risk
    assert risk.level is RiskLevel.YELLOW
    assert "IMPACT_INCOMPLETE" in codes(risk)


@pg
def test_delete_without_where_thresholds(snapshot):
    sql = "DELETE FROM shop.audit_log"
    strict = RiskThresholds(rows_yellow=1, rows_red=10)
    result = analyze_script("DELETE FROM shop.orders", snapshot, thresholds=strict)
    risk = result.statements[0].risk
    assert risk.level is RiskLevel.RED
    assert any(r.code == "MANY_ROWS" and "WHERE koşulu olmadan" in r.message for r in risk.reasons)
    # default thresholds: 5000 rows without WHERE is still at least yellow
    result = analyze_script("DELETE FROM shop.orders", snapshot)
    assert result.statements[0].risk.level.rank >= RiskLevel.YELLOW.rank
    assert analyze_script(sql, snapshot).statements[0].risk is not None


@pg
def test_cascade_and_fk_findings_raise_risk(snapshot):
    result = analyze_script("DELETE FROM shop.users WHERE id = 500", snapshot)
    risk = result.statements[0].risk
    assert "FK_RESTRICT" in codes(risk)  # shop.shipments references orders (NO ACTION)


@pg
def test_drop_and_truncate_are_red(snapshot):
    for sql in ("DROP TABLE shop.audit_log", "TRUNCATE shop.order_items"):
        risk = analyze_script(sql, snapshot).statements[0].risk
        assert risk.level is RiskLevel.RED, (sql, risk.reasons)


@pg
def test_clean_statement_with_shadow_is_green(app_shadow, app_snapshot):
    result = analyze_script("SET lock_timeout = '3s'; SELECT * FROM app.orders WHERE id = 5;",
                            app_snapshot, ShadowExplainSource(app_shadow))
    assert result.statements[1].risk.level is RiskLevel.GREEN
    assert result.risk.level is RiskLevel.GREEN
    assert "NO_RISK_FOUND" in codes(result.risk)


@pg
def test_lock_duration_thresholds(app_shadow, app_snapshot):
    sql = "SET lock_timeout = '3s'; CREATE INDEX orders_amount ON app.orders (amount);"
    tight = RiskThresholds(lock_seconds_yellow=0.01, lock_seconds_red=0.1)
    result = analyze_script(sql, app_snapshot, ShadowExplainSource(app_shadow), thresholds=tight)
    risk = result.statements[1].risk
    assert risk.level is RiskLevel.RED
    assert "LONG_BLOCKING_LOCK" in codes(risk)


@pg
def test_plan_regressions_feed_overall_risk(app_shadow, app_snapshot):
    result = analyze_script(
        "SET lock_timeout = '3s'; DROP INDEX CONCURRENTLY app.orders_customer;",
        app_snapshot, ShadowExplainSource(app_shadow),
        queries_sql="SELECT * FROM app.orders WHERE customer_id = 42;",
    )
    assert "plan_diff" in result.analysis_scope
    assert result.plan_diffs[0].verdict == "regression"
    regression = next(r for r in result.risk.reasons if r.code == "PLAN_REGRESSION")
    assert regression.level is RiskLevel.RED  # cost ratio far above 10x
    assert result.risk.level is RiskLevel.RED


@pg
def test_repeated_findings_are_collapsed(snapshot):
    sql = ";".join(f"ALTER TABLE shop.orders ADD COLUMN c{i} int" for i in range(4)) + ";"
    result = analyze_script(sql, snapshot)
    queue = [r for r in result.risk.reasons if r.code == "LOCK_QUEUE"]
    assert len(queue) == 1 and "#1, #2, #3, #4" in queue[0].message


# --------------------------------------------------------------------------- statement level, no snapshot


@pytest.mark.parametrize("sql, codes", [
    ("DELETE FROM users;", {"NO_WHERE_CLAUSE", "IMPACT_UNKNOWN"}),
    ("UPDATE accounts SET balance = 0;", {"NO_WHERE_CLAUSE", "IMPACT_UNKNOWN"}),
    ("DELETE FROM users WHERE id = 1;", {"IMPACT_UNKNOWN"}),
])
def test_data_modifying_statement_without_snapshot_is_never_green(sql, codes):
    """The statement's own level is what the editor and the PR report show next to it."""
    from preflight.analyzers.pipeline import analyze_script

    sa = analyze_script(sql).statements[0]
    assert sa.risk.level is RiskLevel.YELLOW
    assert codes <= {r.code for r in sa.risk.reasons}


def test_read_only_statement_without_snapshot_stays_green_on_its_own():
    from preflight.analyzers.pipeline import analyze_script

    result = analyze_script("SELECT 1;")
    assert result.statements[0].risk.level is RiskLevel.GREEN
    assert result.risk.level is RiskLevel.YELLOW      # the script still says the snapshot is missing



@pg
def test_lock_queue_warnings_point_to_the_gate(snapshot):
    # the check cannot see open transactions; the deploy-time gate can
    sa = analyze_script("ALTER TABLE shop.orders ADD COLUMN x text;", snapshot).statements[0]
    lock_queue = next(r for r in sa.risk.reasons if r.code == "LOCK_QUEUE")
    finding = next(f for f in sa.migration.findings if f.code == "LOCK_TIMEOUT_MISSING")
    assert "preflight gate" in lock_queue.message
    assert "preflight gate" in finding.message
