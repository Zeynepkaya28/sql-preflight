"""Migration analyzer: measured work in the shadow, findings and safe alternatives.

The safe alternatives are not just text: they are run through the analyzer again on the
shadow database to check that they really avoid the scan / rewrite / strong lock.
"""

from __future__ import annotations

import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.migration import ident
from preflight.shadow import ShadowExplainSource

pytestmark = pytest.mark.postgres


def run(sql, snapshot, shadow=None):
    source = ShadowExplainSource(shadow) if shadow is not None else None
    return analyze_script(sql, snapshot, source)


def first(result):
    return next(sa for sa in result.statements if sa.migration is not None)


def finding(sa, code):
    return next((f for f in sa.migration.findings if f.code == code), None)


def test_ident_quoting():
    assert ident("orders") == "orders"
    assert ident("Order Items") == '"Order Items"'


@pytest.mark.parametrize(
    ("sql", "work"),
    [
        ("ALTER TABLE app.orders ADD COLUMN c int DEFAULT 5", "metadata"),
        ("ALTER TABLE app.orders ADD COLUMN c timestamptz DEFAULT now()", "metadata"),
        ("ALTER TABLE app.orders ADD COLUMN c uuid DEFAULT gen_random_uuid()", "rewrite"),
        ("ALTER TABLE app.orders ADD COLUMN c numeric GENERATED ALWAYS AS (amount * 2) STORED", "rewrite"),
        ("ALTER TABLE app.orders ADD COLUMN c numeric GENERATED ALWAYS AS (amount * 2) VIRTUAL", "metadata"),
        ("ALTER TABLE app.customers ALTER COLUMN tier TYPE bigint", "rewrite"),
        ("ALTER TABLE app.audit ALTER COLUMN note TYPE varchar", "metadata"),
        ("ALTER TABLE app.customers ADD CONSTRAINT c_tier CHECK (tier >= 0)", "scan"),
        ("ALTER TABLE app.customers ADD CONSTRAINT c_tier CHECK (tier >= 0) NOT VALID", "metadata"),
        ("ALTER TABLE app.invoices ALTER COLUMN code SET NOT NULL", "scan"),
        ("CREATE INDEX orders_amount ON app.orders (amount)", "index_build"),
        ("ALTER TABLE app.customers ADD CONSTRAINT c_country UNIQUE (country)", "index_build"),
        ("ALTER TABLE app.orders DROP COLUMN tags", "metadata"),
    ],
)
def test_work_is_measured_in_shadow(app_shadow, app_snapshot, sql, work):
    sa = first(run(sql, app_snapshot, app_shadow))
    assert sa.migration.work_source == "shadow", sa.notes
    assert sa.migration.work == work
    assert sa.locks.duration.work == work  # lock duration uses the measured work


def test_not_null_with_existing_check_skips_scan(app_shadow, app_snapshot):
    result = run("ALTER TABLE app.invoices ADD CONSTRAINT code_nn CHECK (code IS NOT NULL);"
                 "ALTER TABLE app.invoices ALTER COLUMN code SET NOT NULL;", app_snapshot, app_shadow)
    second = result.statements[1]
    assert second.migration.work == "metadata"
    assert finding(second, "NOT_NULL_SCAN") is None


def test_alternative_for_check_constraint_really_avoids_the_scan(app_shadow, app_snapshot):
    # the original statement is analyzed without the shadow, so the shadow still has the
    # production schema when the alternative is measured there
    sa = first(run("ALTER TABLE app.customers ADD CONSTRAINT c_tier CHECK (tier >= 0)", app_snapshot))
    f = finding(sa, "CHECK_VALIDATION_SCAN")
    assert f is not None and len(f.alternative.steps) == 2
    assert f.alternative.steps[0].endswith("NOT VALID;")
    alt = run("\n".join(f.alternative.steps), app_snapshot, app_shadow)
    add, validate = alt.statements
    assert add.migration.work == "metadata"
    assert validate.migration.work == "scan"
    assert validate.locks.strongest == "SHARE UPDATE EXCLUSIVE"


def test_alternative_for_set_not_null_pg18(app_shadow, app_snapshot):
    sa = first(run("ALTER TABLE app.invoices ALTER COLUMN code SET NOT NULL", app_snapshot))
    f = finding(sa, "NOT_NULL_SCAN")
    assert "NOT NULL code NOT VALID" in f.alternative.steps[0]
    alt = run("\n".join(f.alternative.steps), app_snapshot, app_shadow)
    assert [s.migration.work for s in alt.statements] == ["metadata", "scan"]
    assert alt.statements[1].locks.strongest == "SHARE UPDATE EXCLUSIVE"
    assert all(not s.notes for s in alt.statements)  # both steps run without errors in the shadow


def test_alternative_for_foreign_key(app_shadow, app_snapshot):
    sql = "ALTER TABLE app.invoices ADD CONSTRAINT inv_order FOREIGN KEY (order_id) REFERENCES app.orders (id)"
    sa = first(run(sql, app_snapshot, app_shadow))
    f = finding(sa, "FK_VALIDATION_SCAN")
    assert f.alternative.steps == [
        "ALTER TABLE app.invoices ADD CONSTRAINT inv_order FOREIGN KEY (order_id) REFERENCES app.orders (id) NOT VALID;",
        "ALTER TABLE app.invoices VALIDATE CONSTRAINT inv_order;",
    ]


def test_create_index_alternative_and_new_tables(app_shadow, app_snapshot):
    sa = first(run("CREATE INDEX orders_amount ON app.orders (amount)", app_snapshot, app_shadow))
    f = finding(sa, "INDEX_NOT_CONCURRENT")
    assert f.alternative.steps == ["CREATE INDEX CONCURRENTLY orders_amount ON app.orders (amount);"]
    # an index on a table created by the same script needs no CONCURRENTLY
    result = run("CREATE TABLE app.fresh (id int); CREATE INDEX fresh_id ON app.fresh (id);", app_snapshot, app_shadow)
    assert result.statements[1].migration.findings == []


def test_concurrent_index_is_applied_but_not_measured(app_shadow):
    effects = app_shadow.apply_ddl("CREATE INDEX CONCURRENTLY orders_amount ON app.orders (amount)", ["app.orders"])
    assert effects.error is None and effects.measured is False
    assert effects.new_indexes == ["app.orders_amount"]


def test_unique_and_drop_index_alternatives(app_shadow, app_snapshot):
    sa = first(run("ALTER TABLE app.customers ADD CONSTRAINT c_country UNIQUE (country)", app_snapshot, app_shadow))
    f = finding(sa, "UNIQUE_INDEX_BUILD")
    assert f.alternative.steps[0].startswith("CREATE UNIQUE INDEX CONCURRENTLY c_country ON app.customers (country)")
    assert f.alternative.steps[1].endswith("UNIQUE USING INDEX c_country;")
    dup = finding(sa, "MAY_FAIL_DUPLICATES")
    assert dup is not None and "country" in dup.message
    sa = first(run("DROP INDEX app.orders_customer", app_snapshot, app_shadow))
    assert finding(sa, "DROP_INDEX_NOT_CONCURRENT").alternative.steps == ["DROP INDEX CONCURRENTLY app.orders_customer;"]


def test_rewrite_alternatives(app_shadow, app_snapshot):
    sa = first(run("ALTER TABLE app.customers ALTER COLUMN tier TYPE bigint", app_snapshot, app_shadow))
    f = finding(sa, "TYPE_CHANGE_REWRITE")
    assert "gölgede ölçüldü" in f.message
    assert f.alternative.steps[0] == "ALTER TABLE app.customers ADD COLUMN tier_new bigint;"
    assert any("BETWEEN :baslangic AND :bitis" in s for s in f.alternative.steps)

    sa = first(run("ALTER TABLE app.orders ADD COLUMN c numeric GENERATED ALWAYS AS (amount * 2) STORED",
                   app_snapshot))
    f = finding(sa, "ADD_COLUMN_REWRITE")
    assert "VIRTUAL" in f.alternative.steps[0]
    alt = run(f.alternative.steps[0], app_snapshot, app_shadow)
    assert first(alt).migration.work == "metadata"


def test_data_dependent_failures_from_statistics(app_shadow, app_snapshot):
    # invoices.billing is always NULL in the fixture: pg_stats null_frac = 1
    sa = first(run("ALTER TABLE app.invoices ALTER COLUMN billing SET NOT NULL", app_snapshot, app_shadow))
    assert finding(sa, "WILL_FAIL_NULLS") is not None
    assert sa.risk.level.value == "red"
    sa = first(run("ALTER TABLE app.orders ADD COLUMN c int NOT NULL", app_snapshot, app_shadow))
    assert finding(sa, "WILL_FAIL_NOT_NULL") is not None  # the shadow is empty: only statistics can tell


def test_shadow_failure_is_reported_and_red(app_shadow, app_snapshot):
    sa = first(run("ALTER TABLE app.orders ALTER COLUMN status TYPE text", app_snapshot, app_shadow))
    assert sa.notes[0].code == "SHADOW_DDL_FAILED"
    assert sa.migration.work_source == "rules"
    assert sa.risk.level.value == "red"


def test_rules_are_used_without_shadow(app_snapshot):
    sa = first(run("ALTER TABLE app.customers ALTER COLUMN tier TYPE bigint", app_snapshot))
    assert sa.migration.work_source == "rules"
    assert sa.migration.work == "rewrite"
    assert "--shadow" in finding(sa, "TYPE_CHANGE_REWRITE").message


def test_breaking_changes_and_lock_timeout(app_shadow, app_snapshot):
    sa = first(run("ALTER TABLE app.customers RENAME COLUMN country TO country_code", app_snapshot, app_shadow))
    assert finding(sa, "BREAKING_CHANGE") is not None
    assert finding(sa, "LOCK_TIMEOUT_MISSING").alternative.steps[0] == "SET lock_timeout = '5s';"
    result = run("SET lock_timeout = '2s'; DROP TABLE app.audit;", app_snapshot, app_shadow)
    drop = result.statements[1]
    assert finding(drop, "LOCK_TIMEOUT_MISSING") is None
    assert finding(drop, "DATA_LOSS") is not None
    assert drop.risk.level.value == "red"
