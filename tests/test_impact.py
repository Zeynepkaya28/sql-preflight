"""Impact analysis: row estimates, FK cascade tree, triggers, transaction blocks."""

from __future__ import annotations

import dataclasses
import psycopg
import pytest

from preflight.analyzers import LiveExplainSource, analyze_script
from preflight.analyzers.estimates import EstimateError, check_explainable
from preflight.analyzers.resolver import Resolver, parse_search_path
from preflight.analyzers.triggers import analyze_function_body, trigger_spec
from preflight.metadata import connect_readonly


def codes(notes) -> set[str]:
    return {n.code for n in notes}


# --------------------------------------------------------------------------- no database


def test_only_single_plain_statements_are_explained():
    check_explainable("UPDATE t SET a = 1 WHERE id = 2")
    for bad in ["SELECT 1; DROP TABLE t", "DROP TABLE t", "EXPLAIN ANALYZE DELETE FROM t",
                "SELECT * INTO x FROM t", "DO $$ BEGIN END $$"]:
        with pytest.raises(EstimateError):
            check_explainable(bad)


def test_plpgsql_body_analysis():
    body = analyze_function_body(
        "plpgsql",
        """
        DECLARE n int;
        BEGIN
          IF TG_OP = 'DELETE' THEN
            INSERT INTO shop.audit_log (tbl, op) VALUES (TG_TABLE_NAME, TG_OP);
          END IF;
          UPDATE stats SET c = c + 1 WHERE id = OLD.id;
          SELECT count(*) INTO n FROM other_table;
          PERFORM pg_notify('ch', 'x');
          RETURN NULL;
        END
        """,
    )
    assert body.analyzable
    assert {(w.table, w.operation) for w in body.writes} == {("shop.audit_log", "INSERT"), ("stats", "UPDATE")}
    assert "other_table" in body.reads
    assert not body.dynamic_sql and not body.may_raise


def test_dynamic_sql_and_raise_are_flagged():
    body = analyze_function_body(
        "plpgsql",
        "BEGIN IF NEW.x < 0 THEN RAISE EXCEPTION 'neg'; END IF; "
        "EXECUTE format('DELETE FROM %I', TG_TABLE_NAME); RETURN NEW; END",
    )
    assert body.dynamic_sql and body.may_raise
    assert not body.analyzable
    notice = analyze_function_body("plpgsql", "BEGIN RAISE NOTICE 'hi'; RETURN NEW; END")
    assert not notice.may_raise


def test_other_languages_are_not_silently_safe():
    assert not analyze_function_body("c", "my_c_func").analyzable
    assert not analyze_function_body("plpython3u", "return 'OK'").analyzable
    sql_body = analyze_function_body("sql", "INSERT INTO log VALUES (1); SELECT 1")
    assert sql_body.analyzable and sql_body.writes[0].table == "log"


def test_user_function_calls_inside_trigger_are_reported():
    body = analyze_function_body("plpgsql", "BEGIN PERFORM billing.recalc(NEW.id); RETURN NEW; END")
    assert body.analyzable and body.user_calls() == ["billing.recalc"]      # followed by impact.py: tests/test_hidden_calls.py


def test_trigger_spec():
    spec = trigger_spec(
        "CREATE TRIGGER t BEFORE UPDATE OF total, status ON shop.orders FOR EACH ROW "
        "WHEN ((new.total < (0)::numeric)) EXECUTE FUNCTION shop.f()"
    )
    assert spec.update_of == ("total", "status")
    assert "total" in spec.when


def test_search_path_parsing():
    assert parse_search_path('"$user", public', "app") == ["app", "public"]
    assert parse_search_path("shop, public", None) == ["shop", "public"]


# --------------------------------------------------------------------------- with PostgreSQL 18


@pytest.fixture(scope="module")
def live(admin_dsn):
    with connect_readonly(admin_dsn) as conn:
        yield LiveExplainSource(conn)


def _count(dsn: str, sql: str) -> int:
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql).fetchone()[0]


@pytest.mark.postgres
def test_explain_dml_on_readonly_connection_changes_nothing(admin_dsn, live):
    before = _count(admin_dsn, "SELECT count(*) FROM shop.users")
    plan = live.explain("DELETE FROM shop.users WHERE status = 'passive'", generic=False)
    assert plan["Plan"]["Node Type"] == "ModifyTable"
    assert _count(admin_dsn, "SELECT count(*) FROM shop.users") == before


@pytest.mark.postgres
def test_delete_cascade_estimates_match_reality(admin_dsn, snapshot, live):
    sql = "DELETE FROM shop.users WHERE status = 'passive'"
    sa = analyze_script(sql, snapshot, live).statements[0]
    impact = sa.impact

    mod = impact.modifications[0]
    actual_users = _count(admin_dsn, "SELECT count(*) FROM shop.users WHERE status = 'passive'")
    assert mod.estimate.source == "explain"
    assert mod.estimate.rows == pytest.approx(actual_users, rel=0.1)
    assert mod.estimate.confidence == "high"
    assert mod.estimate.percent == pytest.approx(10, abs=1)

    by_table = {}

    def walk(nodes):
        for n in nodes:
            by_table[n.table] = n
            walk(n.children)

    walk(impact.cascade)
    orders = by_table["shop.orders"]
    assert orders.action == "DELETE" and orders.rule == "ON DELETE CASCADE"
    actual_orders = _count(
        admin_dsn,
        "SELECT count(*) FROM shop.orders WHERE user_id IN (SELECT id FROM shop.users WHERE status = 'passive')",
    )
    assert orders.estimated_rows == pytest.approx(actual_orders, rel=0.2)
    assert orders.fk_indexed is True

    items = by_table["shop.order_items"]
    actual_items = _count(
        admin_dsn,
        "SELECT count(*) FROM shop.order_items WHERE order_id IN (SELECT o.id FROM shop.orders o "
        "JOIN shop.users u ON u.id = o.user_id WHERE u.status = 'passive')",
    )
    assert items.estimated_rows == pytest.approx(actual_items, rel=0.2)
    assert items.fk_indexed is False
    assert "FK_NOT_INDEXED" in codes(impact.notes)

    shipments = by_table["shop.shipments"]
    assert shipments.action == "CHECK" and shipments.may_fail
    assert "FK_RESTRICT" in codes(impact.notes)

    notes_node = by_table["shop.notes"]
    assert notes_node.action == "NONE"  # NOT ENFORCED FK: no cascade, no check

    audit = [t for t in impact.triggers if t.trigger == "orders_audit"]
    assert audit and audit[0].origin.startswith("cascade")
    assert audit[0].fires == pytest.approx(orders.estimated_rows)
    assert ("shop.audit_log", "INSERT") in {(w.table, w.operation) for w in audit[0].body.writes}

    tables = {l.table: l for l in sa.locks.tables}
    assert tables["shop.users"].mode == "ROW EXCLUSIVE" and not tables["shop.users"].conditional
    assert tables["shop.audit_log"].conditional
    assert tables["shop.shipments"].mode == "ROW SHARE"
    kinds = {(r.table, r.kind) for r in sa.locks.row_locks}
    assert ("shop.users", "FOR UPDATE") in kinds and ("shop.order_items", "FOR UPDATE") in kinds


@pytest.mark.postgres
def test_update_of_column_filter_and_dynamic_trigger(snapshot, live):
    # orders_total_check is BEFORE UPDATE OF total: not fired by a status update
    sa = analyze_script("UPDATE shop.orders SET status = 'x' WHERE id = 5", snapshot, live).statements[0]
    names = {t.trigger for t in sa.impact.triggers}
    assert names == {"orders_audit"}
    assert sa.locks.row_locks[0].kind == "FOR NO KEY UPDATE"

    sa = analyze_script("UPDATE shop.orders SET total = 1 WHERE id = 5", snapshot, live).statements[0]
    check = next(t for t in sa.impact.triggers if t.trigger == "orders_total_check")
    assert check.conditional and "total" in check.condition
    assert check.body.may_raise
    assert "TRIGGER_MAY_RAISE" in codes(sa.impact.notes)

    sa = analyze_script("UPDATE shop.users SET status = 'x' WHERE id = 1", snapshot, live).statements[0]
    assert "TRIGGER_NOT_ANALYZABLE" in codes(sa.impact.notes)
    assert not sa.impact.complete


@pytest.mark.postgres
def test_update_of_referenced_key_reports_on_update_rule(snapshot):
    sa = analyze_script("UPDATE shop.orders SET id = id + 1 WHERE id < 10", snapshot).statements[0]
    rules = {(n.table, n.rule, n.action) for n in sa.impact.cascade}
    assert ("shop.order_items", "ON UPDATE NO ACTION", "CHECK") in rules
    assert sa.locks.row_locks[0].kind == "FOR UPDATE"  # key column changes


@pytest.mark.postgres
def test_generic_plan_for_parameters(snapshot, live):
    sa = analyze_script("DELETE FROM shop.orders WHERE user_id = $1", snapshot, live).statements[0]
    est = sa.impact.modifications[0].estimate
    assert est.source == "explain_generic"
    assert est.confidence == "medium"
    assert est.rows == pytest.approx(5, abs=3)


@pytest.mark.postgres
def test_without_estimate_source_rows_are_unknown_not_zero(snapshot):
    result = analyze_script("DELETE FROM shop.orders WHERE status = 'open'; DELETE FROM shop.audit_log", snapshot)
    assert "NO_ESTIMATE_SOURCE" in codes(result.notes)
    first, second = (sa.impact for sa in result.statements)
    assert first.modifications[0].estimate.rows is None
    assert first.modifications[0].estimate.confidence == "unknown"
    assert "ESTIMATE_UNAVAILABLE" in codes(first.notes) and not first.complete
    assert second.modifications[0].estimate.source == "no_where"
    assert result.statements[0].locks.duration.seconds is None


@pytest.mark.postgres
def test_truncate_without_cascade_fails_on_referenced_table(snapshot):
    sa = analyze_script("TRUNCATE shop.orders", snapshot).statements[0]
    assert "TRUNCATE_REFERENCED" in codes(sa.impact.notes)
    sa = analyze_script("TRUNCATE shop.orders CASCADE", snapshot).statements[0]
    truncated = {n.table for n in sa.impact.cascade if n.action == "TRUNCATE"}
    assert truncated == {"shop.order_items", "shop.shipments"}


@pytest.mark.postgres
def test_drop_table_reports_referencing_tables(snapshot):
    sa = analyze_script("DROP TABLE shop.orders", snapshot).statements[0]
    assert "DROP_REFERENCED" in codes(sa.impact.notes)
    assert "DEPENDENTS_UNKNOWN" not in codes(sa.impact.notes)
    old = dataclasses.replace(snapshot, dependencies=None)      # a snapshot from before they were captured
    assert "DEPENDENTS_UNKNOWN" in codes(analyze_script("DROP TABLE shop.orders", old).statements[0].impact.notes)


@pytest.mark.postgres
def test_unqualified_names_follow_search_path(snapshot):
    result = analyze_script("DELETE FROM orders WHERE id = 1", snapshot, search_path=["shop"])
    assert result.statements[0].impact.modifications[0].table == "shop.orders"
    result = analyze_script("DELETE FROM orders WHERE id = 1", snapshot)  # default: "$user", public
    assert "TABLE_NOT_IN_SNAPSHOT" in codes(result.statements[0].impact.notes)
    assert Resolver(snapshot, ["shop"]).index("orders_open")[0].name == "orders"


# --------------------------------------------------------------------------- script level


@pytest.mark.postgres
def test_transaction_block_holds_locks_until_commit(snapshot):
    sql = """
    BEGIN;
    ALTER TABLE shop.orders ADD COLUMN note text;
    UPDATE shop.orders SET status = 'x' WHERE id = 1;
    COMMIT;
    """
    result = analyze_script(sql, snapshot)
    assert len(result.transactions) == 1
    block = result.transactions[0]
    assert (block.begin_statement, block.end_statement, block.statements) == (1, 4, [2, 3])
    assert block.locks[0].table == "shop.orders" and block.locks[0].mode == "ACCESS EXCLUSIVE"
    assert "LOCK_HELD_ACROSS_STATEMENTS" in codes(block.notes)
    assert result.statements[1].locks.held_until == "transaction"


@pytest.mark.postgres
def test_lock_timeout_suppresses_queue_warning(snapshot):
    bare = analyze_script("ALTER TABLE shop.orders ADD COLUMN x int", snapshot).statements[0]
    assert "LOCK_TIMEOUT_MISSING" in {f.code for f in bare.migration.findings}
    assert "LOCK_QUEUE" in {r.code for r in bare.risk.reasons}
    guarded = analyze_script("SET lock_timeout = '3s'; ALTER TABLE shop.orders ADD COLUMN x int", snapshot)
    assert "LOCK_TIMEOUT_MISSING" not in {f.code for f in guarded.statements[1].migration.findings}
    assert guarded.statements[1].risk.level.value == "green"


@pytest.mark.postgres
def test_statements_not_allowed_in_transaction(snapshot):
    result = analyze_script("BEGIN; CREATE INDEX CONCURRENTLY ix ON shop.orders (status); COMMIT;", snapshot)
    assert "NOT_ALLOWED_IN_TRANSACTION" in codes(result.statements[1].locks.notes)
    result = analyze_script("LOCK TABLE shop.orders", snapshot)
    assert "LOCK_OUTSIDE_TRANSACTION" in codes(result.statements[0].locks.notes)


@pytest.mark.postgres
def test_ddl_work_and_duration(snapshot):
    rewrite = analyze_script("ALTER TABLE shop.orders ALTER COLUMN status TYPE varchar(20)", snapshot)
    d = rewrite.statements[0].locks.duration
    assert d.work == "rewrite" and d.seconds > 0 and d.confidence == "low"
    fast = analyze_script("ALTER TABLE shop.orders ADD COLUMN c int DEFAULT 0", snapshot)
    assert fast.statements[0].locks.duration.work == "metadata"
    volatile = analyze_script("ALTER TABLE shop.orders ADD COLUMN c uuid DEFAULT gen_random_uuid()", snapshot)
    assert volatile.statements[0].locks.duration.work == "rewrite"
    unknown = analyze_script("ALTER TABLE shop.orders ADD COLUMN c int DEFAULT my_func()", snapshot)
    assert "WORK_UNKNOWN" in codes(unknown.statements[0].locks.notes)
    not_valid = analyze_script(
        "ALTER TABLE shop.orders ADD CONSTRAINT c CHECK (total > 0) NOT VALID; "
        "ALTER TABLE shop.orders VALIDATE CONSTRAINT c", snapshot)
    first, second = (sa.locks for sa in not_valid.statements)
    assert first.duration.work == "metadata" and first.strongest == "ACCESS EXCLUSIVE"
    assert second.duration.work == "scan" and second.strongest == "SHARE UPDATE EXCLUSIVE"


@pytest.mark.postgres
def test_estimate_failure_after_earlier_ddl_is_explained(snapshot, live):
    result = analyze_script(
        "ALTER TABLE shop.orders ADD COLUMN note text; UPDATE shop.orders SET note = 'x' WHERE id = 1",
        snapshot, live,
    )
    notes = codes(result.statements[1].impact.notes)
    assert {"ESTIMATE_FAILED", "DEPENDS_ON_EARLIER_DDL"} <= notes
