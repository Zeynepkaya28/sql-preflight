"""Rollback: backups are taken read-only and the generated script really restores the data.

Round trip: back up → run the statement → run the generated rollback script → every
affected row (including FK-cascaded children) must be identical to before. Everything
happens in one test transaction that is rolled back at the end.
"""

from __future__ import annotations

import json

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder, literal
from preflight.cli import EXIT_INPUT_ERROR, app
from preflight.metadata import connect_readonly
from preflight.parser import parse

runner = CliRunner()


def test_literal_round_trip_format():
    assert literal(None, "integer") == "NULL::integer"
    assert literal("O'Reilly", "text") == "'O''Reilly'::text"
    assert literal("{a,b}", "text[]") == "'{a,b}'::text[]"


pytestmark_pg = pytest.mark.postgres


def build(admin_dsn, snapshot, sql, max_rows=10_000):
    with connect_readonly(admin_dsn) as conn:
        return RollbackBuilder(conn, snapshot, Resolver(snapshot), max_rows).build(parse(sql).statements)


def script_body(script: str) -> str:
    """The script without BEGIN/COMMIT so it can run inside the test transaction."""
    return "\n".join(l for l in script.splitlines() if l.strip() not in {"BEGIN;", "COMMIT;"})


def rows(conn, sql) -> list[tuple]:
    return sorted(conn.execute(sql).fetchall(), key=repr)


STATE = {
    "users": "SELECT u::text FROM shop.users u WHERE id IN (250, 251)",
    "orders": "SELECT o::text FROM shop.orders o WHERE user_id IN (250, 251)",
    "items": "SELECT i::text FROM shop.order_items i WHERE order_id IN "
             "(SELECT id FROM shop.orders WHERE user_id IN (250, 251))",
    "reviews": "SELECT r::text FROM shop.reviews r WHERE id IN (249, 250)",
}


@pytestmark_pg
def test_delete_with_cascade_round_trip(admin_dsn, snapshot):
    sql = "DELETE FROM shop.users WHERE id IN (250, 251)"
    package = build(admin_dsn, snapshot, sql)
    plan = package.plans[0]
    assert plan.supported, plan.notes
    kinds = {(s.table, s.kind) for s in plan.sets}
    assert {("shop.users", "deleted"), ("shop.orders", "deleted"), ("shop.order_items", "deleted"),
            ("shop.reviews", "set_null")} <= kinds
    assert "OVERRIDING SYSTEM VALUE" in package.script            # users.id is GENERATED ALWAYS
    assert "email_len" not in package.script.split("INSERT INTO")[1].split("VALUES")[0]  # generated column skipped
    assert any(n.code == "ROLLBACK_TRIGGER_SIDE_EFFECTS" for n in plan.notes)  # orders_audit

    with psycopg.connect(admin_dsn) as conn:
        before = {k: rows(conn, q) for k, q in STATE.items()}
        assert before["orders"] and before["items"] and before["reviews"]
        conn.execute(sql)
        assert rows(conn, STATE["users"]) == []
        conn.execute(script_body(package.script))
        after = {k: rows(conn, q) for k, q in STATE.items()}
        conn.rollback()
    assert after == before


@pytestmark_pg
def test_update_round_trip_with_guard(admin_dsn, snapshot):
    sql = "UPDATE shop.orders SET total = total + 1, status = 'x' WHERE user_id = 7"
    package = build(admin_dsn, snapshot, sql)
    s = package.plans[0].sets[0]
    assert s.kind == "updated" and s.guard_columns == ["total", "status"] and len(s.rows) == 5
    with psycopg.connect(admin_dsn) as conn:
        q = "SELECT id, total, status FROM shop.orders WHERE user_id = 7 ORDER BY id"
        before = conn.execute(q).fetchall()
        conn.execute(sql)
        # someone else changes one of the rows after our update
        changed_id = before[0][0]
        conn.execute("UPDATE shop.orders SET status = 'by-someone-else' WHERE id = %s", (changed_id,))
        conn.execute(script_body(package.script))
        after = conn.execute(q).fetchall()
        conn.rollback()
    assert after[1:] == before[1:]                       # restored
    assert after[0][2] == "by-someone-else"              # the guard did not overwrite the later change


@pytestmark_pg
def test_update_with_from_and_partial_guard(admin_dsn, snapshot):
    sql = ("UPDATE shop.orders o SET status = 'paused', created_at = now() FROM shop.users u "
           "WHERE u.id = o.user_id AND u.id = 8")
    package = build(admin_dsn, snapshot, sql)
    plan = package.plans[0]
    assert plan.supported and plan.sets[0].guard_columns == ["status"]
    assert any(n.code == "ROLLBACK_PARTIAL_GUARD" and "created_at" in n.message for n in plan.notes)
    with psycopg.connect(admin_dsn) as conn:
        q = "SELECT o::text FROM shop.orders o WHERE user_id = 8 ORDER BY id"
        before = conn.execute(q).fetchall()
        conn.execute(sql)
        conn.execute(script_body(package.script))
        after = conn.execute(q).fetchall()
        conn.rollback()
    assert after == before


@pytestmark_pg
def test_delete_using_join(admin_dsn, snapshot):
    # the target (orders) has a key; its child order_items has none and holds duplicate rows,
    # which the cascade backup must keep (no DISTINCT on child rows)
    sql = "DELETE FROM shop.orders o USING shop.users u WHERE u.id = o.user_id AND u.email = 'user700@example.com'"
    package = build(admin_dsn, snapshot, sql)
    assert package.plans[0].supported, package.plans[0].notes
    with psycopg.connect(admin_dsn) as conn:
        owner = conn.execute("SELECT id FROM shop.users WHERE email = 'user700@example.com'").fetchone()[0]
        q = ("SELECT x FROM (SELECT i::text AS x FROM shop.order_items i WHERE order_id IN "
             f"(SELECT id FROM shop.orders WHERE user_id = {owner}) UNION ALL "
             f"SELECT o::text FROM shop.orders o WHERE user_id = {owner}) t(x)")
        before = rows(conn, q)
        conn.execute(sql)
        assert rows(conn, q) == []                      # the statement really removed these rows
        conn.execute(script_body(package.script))
        after = rows(conn, q)
        conn.rollback()
    assert len(before) > 5 and len(set(before)) < len(before)   # includes duplicate child rows
    assert after == before


@pytestmark_pg
@pytest.mark.parametrize(("sql", "code"), [
    ("INSERT INTO shop.audit_log (tbl, op) VALUES ('a', 'b')", "ROLLBACK_INSERT"),
    ("UPDATE shop.orders SET status = 'x' WHERE id = $1", "ROLLBACK_PARAMETERS"),
    ("DELETE FROM shop.audit_log WHERE id = 1", "ROLLBACK_NO_KEY"),            # no primary key
    ("DELETE FROM shop.order_items WHERE qty > 4", "ROLLBACK_NO_KEY"),         # duplicate rows possible
    ("UPDATE shop.orders SET id = id + 1 WHERE id = 1", "ROLLBACK_KEY_UPDATE"),  # key update refused
    ("TRUNCATE shop.orders", "ROLLBACK_UNSUPPORTED"),
    ("ALTER TABLE shop.orders DROP COLUMN status", "ROLLBACK_UNSUPPORTED"),
])
def test_unsupported_statements_are_explained(admin_dsn, snapshot, sql, code):
    plan = build(admin_dsn, snapshot, sql).plans[0]
    assert not plan.supported
    assert plan.notes[0].code == code


@pytestmark_pg
def test_row_limit(admin_dsn, snapshot):
    package = build(admin_dsn, snapshot, "UPDATE shop.orders SET status = 'x' WHERE total > 0", max_rows=100)
    plan = package.plans[0]
    assert not plan.supported and "100" in plan.notes[0].message
    assert "GERİ ALINAMAZ" in package.script


@pytestmark_pg
def test_multiple_statements_are_undone_in_reverse_order(admin_dsn, snapshot):
    sql = ("UPDATE shop.reviews SET stars = 1 WHERE id = 10;\n"
           "DELETE FROM shop.reviews WHERE id = 10;")
    package = build(admin_dsn, snapshot, sql)
    script = package.script
    assert script.index("#2 DELETE geri alınıyor") < script.index("#1 UPDATE geri alınıyor")
    with psycopg.connect(admin_dsn) as conn:
        before = rows(conn, "SELECT r::text FROM shop.reviews r WHERE id = 10")
        conn.execute(sql)
        conn.execute(script_body(script))
        after = rows(conn, "SELECT r::text FROM shop.reviews r WHERE id = 10")
        conn.rollback()
    assert after == before


@pytestmark_pg
def test_cli_rollback(admin_dsn, tmp_path, monkeypatch):
    sql = tmp_path / "q.sql"
    sql.write_text("DELETE FROM shop.users WHERE id = 500;", encoding="utf-8")
    out = tmp_path / "rb"
    declined = runner.invoke(app, ["rollback", str(sql), "--dsn", admin_dsn, "-o", str(out)], input="n\n")
    assert declined.exit_code == 0 and not out.exists()           # nothing read without consent

    monkeypatch.setenv("PF_TEST_DSN", admin_dsn)
    result = runner.invoke(app, ["rollback", str(sql), "--dsn-env", "PF_TEST_DSN", "-o", str(out), "--yes", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["plans"][0]["supported"] and report["plans"][0]["rows"] > 1
    assert (out / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert "INSERT INTO" in (out / "rollback.sql").read_text(encoding="utf-8")
    backup = json.loads((out / "backup.json").read_text(encoding="utf-8"))
    assert backup["plans"][0]["sets"][0]["table"] == "shop.users"


def test_cli_rollback_requires_connection(tmp_path, monkeypatch):
    sql = tmp_path / "q.sql"
    sql.write_text("DELETE FROM t WHERE id = 1;", encoding="utf-8")
    assert runner.invoke(app, ["rollback", str(sql), "--yes"]).exit_code == EXIT_INPUT_ERROR
    monkeypatch.delenv("NOPE_DSN", raising=False)
    assert runner.invoke(app, ["rollback", str(sql), "--dsn-env", "NOPE_DSN", "--yes"]).exit_code == EXIT_INPUT_ERROR


def _codes(plan):
    return {n.code for n in plan.notes}


@pytestmark_pg
def test_a_failing_backup_query_does_not_abort_the_next_statements(admin_dsn, snapshot):
    sql = ("UPDATE shop.users SET status = 'x' WHERE no_such_column = 1;\n"
           "DELETE FROM shop.reviews WHERE id = 249;")
    first, second = build(admin_dsn, snapshot, sql).plans
    assert "ROLLBACK_QUERY_FAILED" in _codes(first)
    assert second.supported and second.row_count == 1, second.notes


@pytestmark_pg
def test_earlier_change_to_the_same_table_is_flagged(admin_dsn, snapshot):
    sql = ("UPDATE shop.reviews SET stars = 99 WHERE id = 249;\n"
           "DELETE FROM shop.reviews WHERE stars = 99;")
    first, second = build(admin_dsn, snapshot, sql).plans
    assert "ROLLBACK_EARLIER_CHANGE" not in _codes(first)
    assert "ROLLBACK_EARLIER_CHANGE" in _codes(second)


@pytestmark_pg
def test_time_dependent_condition_is_flagged(admin_dsn, snapshot):
    plan = build(admin_dsn, snapshot, "DELETE FROM shop.reviews WHERE id = 249 AND now() > '2000-01-01';").plans[0]
    assert "ROLLBACK_VOLATILE_CONDITION" in _codes(plan)
    plan = build(admin_dsn, snapshot, "DELETE FROM shop.reviews WHERE id = 249;").plans[0]
    assert "ROLLBACK_VOLATILE_CONDITION" not in _codes(plan)


@pytestmark_pg
def test_earlier_change_through_a_cascade_is_flagged(admin_dsn, snapshot):
    """#1 deletes users; ON DELETE CASCADE also deletes their orders (and order items). #2 backs
    up orders: its backup misses what #1 changes there."""
    sql = ("DELETE FROM shop.users WHERE id = 250;\n"
           "DELETE FROM shop.orders WHERE user_id = 251;")
    first, second = build(admin_dsn, snapshot, sql).plans
    assert second.supported, second.notes
    assert "ROLLBACK_EARLIER_CHANGE" in _codes(second), second.notes
    note = next(n for n in second.notes if n.code == "ROLLBACK_EARLIER_CHANGE")
    assert "shop.orders" in note.message and "shop.order_items" in note.message


@pytestmark_pg
def test_earlier_change_to_a_table_read_in_a_subquery_is_flagged(admin_dsn, snapshot):
    sql = ("UPDATE shop.users SET status = 'gone' WHERE id = 250;\n"
           "DELETE FROM shop.reviews WHERE id IN (SELECT r.id FROM shop.reviews r JOIN shop.users u "
           "ON true WHERE u.status = 'gone' AND r.id = 249);")
    _, second = build(admin_dsn, snapshot, sql).plans
    assert "ROLLBACK_EARLIER_CHANGE" in _codes(second), second.notes


def test_changing_expressions_are_found_in_where_with_and_using():
    from types import SimpleNamespace

    from pglast import parse_sql

    from preflight.metadata.models import Function

    funcs = [
        Function("app", "pick", "pick()", "CREATE OR REPLACE FUNCTION app.pick()\n RETURNS integer\n LANGUAGE sql\n"
                 "AS $function$ SELECT 1 $function$"),                               # VOLATILE (default)
        Function("app", "fixed", "fixed()", "CREATE OR REPLACE FUNCTION app.fixed()\n RETURNS integer\n LANGUAGE sql\n"
                 " IMMUTABLE\nAS $function$ SELECT 1 $function$"),
    ]
    builder = RollbackBuilder(None, SimpleNamespace(functions=funcs), None)

    def found(sql):
        node = parse_sql(sql)[0].stmt
        extra = node.usingClause if hasattr(node, "usingClause") else node.fromClause
        return builder._changing_calls([node.whereClause, node.withClause, extra])

    assert found("WITH c AS (SELECT now() AS t) DELETE FROM t USING c WHERE t.x < c.t") == ["now()"]
    assert found("DELETE FROM t WHERE id = nextval('s')") == ["nextval()"]
    assert found("DELETE FROM t WHERE pid = pg_catalog.pg_backend_pid()") == ["pg_backend_pid()"]
    assert found("DELETE FROM t WHERE d < current_date") == ["CURRENT_DATE"]
    assert found("DELETE FROM t WHERE d < 'now'::date") == ["'now'"]
    assert found("DELETE FROM t WHERE id = app.pick()") == ["app.pick() (VOLATILE/STABLE)"]
    assert found("DELETE FROM t WHERE id = app.fixed() AND lower(x) = 'a'") == []
    # the new value in SET is not part of the row selection (the guard covers it)
    assert found("UPDATE t SET d = now() WHERE id = 1") == []


def test_function_volatility_from_the_snapshot_covers_extension_functions():
    """pg_proc.provolatile is captured for extension and C functions too (which the function
    definitions leave out), so uuid_generate_v4() is flagged."""
    from types import SimpleNamespace

    from pglast import parse_sql

    snap = SimpleNamespace(functions=[], function_volatility={
        "pg_catalog.age/1": "s", "pg_catalog.age/2": "i", "pg_catalog.lower/1": "i", "pg_catalog.now/0": "s",
        "pg_catalog.random/0": "v", "public.uuid_generate_v4/0": "v", "other.lower/1": "v",
        "app.cfg/1": "s", "app.norm/1": "i"})
    builder = RollbackBuilder(None, snap, SimpleNamespace(search_path=["public"]))

    def found(sql):
        return builder._changing_calls([parse_sql(sql)[0].stmt.whereClause])

    assert found("DELETE FROM t WHERE id = uuid_generate_v4()") == ["public.uuid_generate_v4() (VOLATILE)"]
    assert found("DELETE FROM t WHERE k = app.cfg('x')") == ["app.cfg() (STABLE)"]
    assert found("DELETE FROM t WHERE k = app.norm(x)") == []
    assert found("DELETE FROM t WHERE k = other.cfg('x')") == []
    # built-ins come from pg_proc too, per argument count: one-argument age() uses current_date
    assert found("DELETE FROM t WHERE age(created_at) > interval '1 year'") == ["pg_catalog.age() (STABLE)"]
    assert found("DELETE FROM t WHERE age(a, b) > interval '1 year'") == []
    assert found("DELETE FROM t WHERE now() > d") == ["pg_catalog.now() (STABLE)"]
    # an unqualified name follows search_path (pg_catalog first): other.lower is not on it
    assert found("DELETE FROM t WHERE lower(x) = 'a'") == []
    assert found("DELETE FROM t WHERE other.lower(x) = 'a'") == ["other.lower() (VOLATILE)"]
    # with other on search_path, argument types (not known here) may pick other.lower over the
    # built-in, as abs(uuid) picks a user public.abs(uuid): the more volatile candidate counts
    on_path = RollbackBuilder(None, snap, SimpleNamespace(search_path=["other", "public"]))
    assert on_path._changing_calls([parse_sql("DELETE FROM t WHERE lower(x) = 'a'")[0].stmt.whereClause]) == \
        ["other.lower() (VOLATILE)"]


def test_snapshot_from_0_4_11_without_catalog_volatility_still_flags_builtins():
    from types import SimpleNamespace

    from pglast import parse_sql

    snap = SimpleNamespace(functions=[], function_volatility={"public.uuid_generate_v4": "v"})
    builder = RollbackBuilder(None, snap, None)
    where = parse_sql("DELETE FROM t WHERE d < now() AND id = uuid_generate_v4()")[0].stmt.whereClause
    assert builder._changing_calls([where]) == ["now()", "public.uuid_generate_v4() (VOLATILE)"]


@pytestmark_pg
def test_truncate_cascade_empties_tables_whatever_their_fk_action(admin_dsn, snapshot):
    """TRUNCATE orders CASCADE also empties shipments, whose FK is NO ACTION; #2 reads shipments."""
    second = "DELETE FROM shop.reviews WHERE id IN (SELECT 249 FROM shop.shipments);"
    _, plan = build(admin_dsn, snapshot, "TRUNCATE shop.orders CASCADE;\n" + second).plans
    note = next((n for n in plan.notes if n.code == "ROLLBACK_EARLIER_CHANGE"), None)
    assert note is not None and "shop.shipments" in note.message, plan.notes
    # without CASCADE no other table is touched (PostgreSQL refuses it while shipments references orders)
    _, plan = build(admin_dsn, snapshot, "TRUNCATE shop.orders;\n" + second).plans
    assert "ROLLBACK_EARLIER_CHANGE" not in _codes(plan)


@pytestmark_pg
def test_a_view_is_expanded_to_the_tables_under_it(admin_dsn, snapshot):
    import dataclasses

    from preflight.metadata.models import View

    defs = {"v_rev": "SELECT r.id FROM shop.reviews r",
            "v_v": "SELECT id FROM shop.v_rev",                         # a view of a view
            "v_locked": "SELECT id FROM shop.reviews"}
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for name, body in defs.items():
            conn.execute(f"CREATE OR REPLACE VIEW shop.{name} AS {body}")
    try:
        # v_locked: as if it was locked while the snapshot was taken (no definition)
        views = [View("shop", n, None if n == "v_locked" else body) for n, body in defs.items()]
        snap = dataclasses.replace(snapshot, views=views)
        sql = ("UPDATE shop.reviews SET stars = 5 WHERE id = 249;\n"
               "DELETE FROM shop.orders WHERE id IN (SELECT 1 FROM shop.v_v);")
        _, plan = build(admin_dsn, snap, sql).plans
        note = next((n for n in plan.notes if n.code == "ROLLBACK_EARLIER_CHANGE"), None)
        assert note is not None and "shop.reviews" in note.message, plan.notes
        _, plan = build(admin_dsn, snap, "UPDATE shop.reviews SET stars = 5 WHERE id = 249;\n"
                                         "DELETE FROM shop.orders WHERE id IN (SELECT 1 FROM shop.v_locked);").plans
        assert "ROLLBACK_VIEW_UNKNOWN" in _codes(plan)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP VIEW IF EXISTS shop.v_v, shop.v_rev, shop.v_locked")


def test_stable_builtins_that_depend_only_on_session_settings_are_a_note():
    """provolatile as measured on PostgreSQL 18: concat / format / date_trunc(timestamptz) are STABLE
    only because of TimeZone / DateStyle; now(), one-argument age() and txid_current() move."""
    from types import SimpleNamespace

    from pglast import parse_sql

    snap = SimpleNamespace(functions=[], function_volatility={
        "pg_catalog.date_trunc/2": "s", "pg_catalog.concat/1": "s", "pg_catalog.format/2": "s",
        "pg_catalog.now/0": "s", "pg_catalog.age/1": "s", "pg_catalog.age/2": "i",
        "pg_catalog.txid_current/0": "s", "pg_catalog.random/0": "v", "app.cfg/1": "s"})
    builder = RollbackBuilder(None, snap, SimpleNamespace(search_path=["public"]))

    def calls(sql):
        return builder._condition_calls([parse_sql(sql)[0].stmt.whereClause])

    assert calls("DELETE FROM events WHERE date_trunc('month', created_at) = '2024-01-01'") == \
        ([], ["pg_catalog.date_trunc() (STABLE)"])
    assert calls("DELETE FROM t WHERE concat(a, b) = 'x' AND format('%s', a) = 'y'") == \
        ([], ["pg_catalog.concat() (STABLE)", "pg_catalog.format() (STABLE)"])
    assert calls("DELETE FROM t WHERE now() > d AND age(d) > interval '1 day' AND txid_current() > 0") == \
        (["pg_catalog.now() (STABLE)", "pg_catalog.age() (STABLE)", "pg_catalog.txid_current() (STABLE)"], [])
    # VOLATILE built-ins and STABLE user functions stay warnings
    assert calls("DELETE FROM t WHERE random() < 0.5 AND k = app.cfg('x')") == \
        (["pg_catalog.random() (VOLATILE)", "app.cfg() (STABLE)"], [])


def test_a_schema_name_with_upper_case_letters_is_found():
    from types import SimpleNamespace

    from pglast import parse_sql

    snap = SimpleNamespace(functions=[], function_volatility={"pg_catalog.lower/1": "i", "App.f/1": "v"})
    builder = RollbackBuilder(None, snap, SimpleNamespace(search_path=["App"]))

    def found(sql):
        return builder._changing_calls([parse_sql(sql)[0].stmt.whereClause])

    assert found("DELETE FROM t WHERE f(x) = 1") == ["App.f() (VOLATILE)"]
    assert found('DELETE FROM t WHERE "App".f(x) = 1') == ["App.f() (VOLATILE)"]
    assert found("DELETE FROM t WHERE app.f(x) = 1") == []          # unquoted: the schema "app", not "App"


def _fk_resolver(fks):
    from types import SimpleNamespace

    tables = {"public.p", "public.c", "public.g"}
    return SimpleNamespace(
        search_path=["public"],
        qualified=lambda ref: f"{ref.schema or 'public'}.{ref.name}",
        table=lambda name: SimpleNamespace(qualified=name) if name in tables else None,
        descendants=lambda table: [],
        foreign_keys_referencing=lambda table: [fk for fk in fks if fk.ref == table.qualified])


def test_set_null_makes_an_update_that_follows_on_update_actions():
    """DELETE p -> c: ON DELETE SET NULL updates c -> g: ON UPDATE CASCADE (measured on PostgreSQL 18)."""
    from types import SimpleNamespace

    def fk(table, ref, on_delete, on_update):
        return SimpleNamespace(table=table, schema="public", ref=ref, enforced=True,
                               on_delete=on_delete, on_update=on_update)

    stmt = parse("DELETE FROM p WHERE id = 1;").statements[0]
    chain = [fk("c", "public.p", "SET NULL", "NO ACTION"), fk("g", "public.c", "NO ACTION", "CASCADE")]
    assert RollbackBuilder(None, None, _fk_resolver(chain))._tables_changed(stmt) == \
        {"public.p", "public.c", "public.g"}
    # c is updated, not deleted: g's ON DELETE CASCADE does not fire
    no_update = [fk("c", "public.p", "SET NULL", "NO ACTION"), fk("g", "public.c", "CASCADE", "NO ACTION")]
    assert RollbackBuilder(None, None, _fk_resolver(no_update))._tables_changed(stmt) == {"public.p", "public.c"}
    # ON DELETE CASCADE deletes in c, so g's ON DELETE CASCADE fires
    deletes = [fk("c", "public.p", "CASCADE", "NO ACTION"), fk("g", "public.c", "CASCADE", "NO ACTION")]
    assert RollbackBuilder(None, None, _fk_resolver(deletes))._tables_changed(stmt) == \
        {"public.p", "public.c", "public.g"}


def test_view_bodies_resolve_with_the_search_path_of_the_snapshot():
    """pg_get_viewdef leaves t unqualified because the snapshot session's search_path (public) finds
    it; analysing with --search-path other,public must not read other.t instead."""
    from types import SimpleNamespace

    from preflight.metadata.models import View

    def table(schema, name):
        return SimpleNamespace(schema=schema, name=name, qualified=f"{schema}.{name}", indexes=[], constraints=[], definitions_incomplete=False, kind="r", populated=None,
                               is_partition=False, parent=None)

    snap = SimpleNamespace(
        foreign_keys=[],
        tables=[table("public", "t"), table("other", "t"), table("public", "x")],
        views=[View("public", "v", " SELECT a\n   FROM t;")],
        sequences=[], types=[], sequence_usage=[], settings={"search_path": {"setting": "public"}}, server=SimpleNamespace(current_user="u"))
    builder = RollbackBuilder(None, snap, Resolver(snap, ["other", "public"]))
    stmt = parse("DELETE FROM x WHERE id IN (SELECT a FROM public.v);").statements[0]
    read = builder._tables_read(stmt, SimpleNamespace(sets=[], supported=True, notes=[]))
    assert "public.t" in read and "other.t" not in read


def test_a_stable_builtin_not_known_to_depend_only_on_settings_is_a_warning():
    """mxid_age() and pg_stat_get_*() are STABLE on PostgreSQL 18 but move with time; a STABLE
    built-in missing from the session-settings list warns instead of passing silently."""
    from types import SimpleNamespace

    from pglast import parse_sql

    snap = SimpleNamespace(functions=[], function_volatility={
        "pg_catalog.mxid_age/1": "s", "pg_catalog.pg_stat_get_live_tuples/1": "s",
        "pg_catalog.pg_some_future_function/0": "s", "pg_catalog.date_eq_timestamptz/2": "s",
        "pg_catalog.jsonb_path_exists_tz/4": "s", "pg_catalog.to_char/2": "s"})
    builder = RollbackBuilder(None, snap, SimpleNamespace(search_path=["public"]))

    def calls(sql):
        return builder._condition_calls([parse_sql(sql)[0].stmt.whereClause])

    assert calls("DELETE FROM t WHERE mxid_age(relminmxid) > 1000") == (["pg_catalog.mxid_age() (STABLE)"], [])
    assert calls("DELETE FROM t WHERE pg_stat_get_live_tuples(oid) > 0") == \
        (["pg_catalog.pg_stat_get_live_tuples() (STABLE)"], [])
    assert calls("DELETE FROM t WHERE pg_some_future_function() > 0") == \
        (["pg_catalog.pg_some_future_function() (STABLE)"], [])
    assert calls("DELETE FROM t WHERE date_eq_timestamptz(d, ts) AND to_char(ts, 'YYYY') = '2024'") == \
        ([], ["pg_catalog.date_eq_timestamptz() (STABLE)", "pg_catalog.to_char() (STABLE)"])
