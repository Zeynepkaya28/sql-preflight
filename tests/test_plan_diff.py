"""Plan comparison: differ unit tests and migration / rewrite workflows on a shadow DB."""

from __future__ import annotations

import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.plan_compare import compare_migration, compare_rewrite
from preflight.analyzers.plan_diff import DiffContext, broken_diff, diff_plans, plan_shape, text_plan


def node(ntype, cost, rows, children=(), **extra):
    n = {"Node Type": ntype, "Total Cost": cost, "Plan Rows": rows, **extra}
    if children:
        n["Plans"] = list(children)
    return n


def plan(root):
    return {"Plan": root}


INDEX_PLAN = plan(node("Bitmap Heap Scan", 40, 9, [node("Bitmap Index Scan", 4, 9, **{"Index Name": "orders_customer"})],
                       **{"Relation Name": "orders", "Schema": "app"}))
SEQ_PLAN = plan(node("Seq Scan", 8200, 9, **{"Relation Name": "orders", "Schema": "app"}))


# --------------------------------------------------------------------------- differ (no database)


def test_plan_shape_extracts_access_paths():
    shape = plan_shape(INDEX_PLAN)
    assert shape.accesses["app.orders"][0].label == "Bitmap Heap Scan (orders_customer)"
    assert shape.total_cost == 40


def test_index_loss_is_a_regression_with_cause():
    ctx = DiffContext(dropped_indexes={"orders_customer": 2})
    diff = diff_plans("q", INDEX_PLAN, SEQ_PLAN, ctx)
    assert diff.verdict == "regression"
    kinds = {c.kind for c in diff.changes}
    assert {"INDEX_SCAN_LOST", "COST_REGRESSION"} <= kinds
    lost = next(c for c in diff.changes if c.kind == "INDEX_SCAN_LOST")
    assert "#2 orders_customer" in lost.message


def test_new_index_is_an_improvement():
    ctx = DiffContext(created_indexes={"orders_customer": 3})
    diff = diff_plans("q", SEQ_PLAN, INDEX_PLAN, ctx)
    assert diff.verdict == "improvement"
    assert "#3 ile eklenen orders_customer" in next(c.message for c in diff.changes if c.kind == "INDEX_NOW_USED")


def test_identical_plans_are_unchanged():
    diff = diff_plans("q", INDEX_PLAN, INDEX_PLAN)
    assert diff.verdict == "unchanged" and diff.same_shape and not diff.changes


def test_small_cost_changes_are_not_regressions():
    within_noise = plan(node("Seq Scan", 8250, 9, **{"Relation Name": "orders", "Schema": "app"}))
    assert diff_plans("q", SEQ_PLAN, within_noise).verdict == "unchanged"
    moderately = plan(node("Seq Scan", 9500, 9, **{"Relation Name": "orders", "Schema": "app"}))
    assert diff_plans("q", SEQ_PLAN, moderately).verdict == "changed"  # +16%: below the 1.5x threshold


def test_sort_added_and_join_change():
    before = plan(node("Limit", 1, 10, [node("Index Scan", 100, 1000, **{"Relation Name": "t", "Index Name": "t_ts"})]))
    after = plan(node("Limit", 900, 10, [node("Sort", 900, 1000, [node("Seq Scan", 500, 1000, **{"Relation Name": "t"})])]))
    diff = diff_plans("q", before, after)
    assert {"SORT_ADDED", "INDEX_SCAN_LOST", "COST_REGRESSION"} <= {c.kind for c in diff.changes}
    j1 = plan(node("Nested Loop", 10, 5, **{"Join Type": "Inner"}))
    j2 = plan(node("Hash Join", 10, 5, **{"Join Type": "Inner"}))
    assert "JOIN_STRATEGY_CHANGED" in {c.kind for c in diff_plans("q", j1, j2).changes}


def test_estimate_change_names_lost_statistics():
    before = plan(node("Seq Scan", 100, 5000, **{"Relation Name": "t", "Schema": "s"}))
    after = plan(node("Seq Scan", 100, 50, **{"Relation Name": "t", "Schema": "s"}))
    diff = diff_plans("q", before, after, DiffContext(stats_lost={"s.t": ["status"]}))
    change = next(c for c in diff.changes if c.kind == "ESTIMATE_CHANGED")
    assert "status" in change.message


def test_broken_query():
    diff = broken_diff("q", INDEX_PLAN, 'column "x" does not exist')
    assert diff.verdict == "broken" and diff.changes[0].kind == "QUERY_BREAKS"


def test_text_plan():
    lines = text_plan(INDEX_PLAN)
    assert lines[0].startswith("Bitmap Heap Scan on app.orders")
    assert "using orders_customer" in lines[1]


# --------------------------------------------------------------------------- workflows on PostgreSQL 18

pg = pytest.mark.postgres

QUERIES = """
SELECT * FROM app.orders WHERE customer_id = $1;
SELECT id FROM app.orders ORDER BY created_at DESC LIMIT 10;
SELECT * FROM app.orders WHERE amount = 3;
SELECT * FROM app.customers WHERE tier = 3 AND country = 'TR';
"""


@pg
def test_migration_regressions_are_explained(app_shadow):
    migration = """
    BEGIN;
    DROP INDEX app.orders_customer;
    CREATE INDEX orders_amount ON app.orders (amount);
    COMMIT;
    UPDATE app.orders SET amount = 0 WHERE id = 1;
    ALTER TABLE app.customers ALTER COLUMN tier TYPE bigint;
    """
    report = compare_migration(app_shadow, QUERIES, migration)
    by_q = {d.label.split()[0]: d for d in report.diffs}

    q1 = by_q["#1"]
    assert q1.verdict == "regression"
    assert any(c.kind == "INDEX_SCAN_LOST" and "#2 orders_customer" in c.message for c in q1.changes)

    assert by_q["#2"].verdict == "unchanged"

    q3 = by_q["#3"]
    assert q3.verdict == "improvement"
    assert any(c.kind == "INDEX_NOW_USED" and "orders_amount" in c.message for c in q3.changes)

    steps = {s.index: s for s in report.migration_steps}
    assert not steps[1].applied and not steps[4].applied and not steps[5].applied  # BEGIN, COMMIT, UPDATE
    assert steps[2].applied and steps[3].applied and steps[6].applied

    lost = [n for n in report.notes if n.code == "STATS_LOST_AFTER_MIGRATION"]
    assert lost and "tier" in lost[0].message and "app.customers" in lost[0].message
    assert len(report.regressions) == 1


@pg
def test_migration_that_breaks_queries_or_fails(app_shadow):
    migration = """
    ALTER TABLE app.orders RENAME COLUMN amount TO total;
    ALTER TABLE app.orders ALTER COLUMN status TYPE text;
    """
    report = compare_migration(app_shadow, QUERIES, migration)
    broken = [d for d in report.diffs if d.verdict == "broken"]
    assert len(broken) == 1 and "amount" in broken[0].changes[0].message
    failed = [n for n in report.notes if n.code == "MIGRATION_STEP_FAILED"]
    assert failed and "view" in failed[0].message
    # renaming keeps column statistics: no false "statistics lost" warning
    assert not [n for n in report.notes if n.code == "STATS_LOST_AFTER_MIGRATION"]


@pg
def test_query_rewrite(app_shadow):
    before = "SELECT * FROM app.orders WHERE customer_id + 0 = 123;"
    after = "SELECT * FROM app.orders WHERE customer_id = 123;"
    report = compare_rewrite(app_shadow, before, after)
    assert report.diffs[0].verdict == "improvement"
    report = compare_rewrite(app_shadow, after, before)
    assert report.diffs[0].verdict == "regression"


@pg
def test_check_with_shadow_resolves_earlier_ddl(app_shadow, app_snapshot):
    from preflight.shadow import ShadowExplainSource

    sql = """
    ALTER TABLE app.orders ADD COLUMN note text;
    UPDATE app.orders SET note = 'x' WHERE customer_id = 42;
    ALTER TABLE app.orders ALTER COLUMN status TYPE text;
    """
    result = analyze_script(sql, app_snapshot, ShadowExplainSource(app_shadow))
    assert result.estimate_source == "shadow"
    update = result.statements[1].impact
    est = update.modifications[0].estimate
    assert est.source == "explain" and est.rows == pytest.approx(9, abs=4)
    assert "ESTIMATE_FAILED" not in {n.code for n in update.notes}
    failed = result.statements[2].notes
    assert failed and failed[0].code == "SHADOW_DDL_FAILED" and "canlıda da" in failed[0].message
