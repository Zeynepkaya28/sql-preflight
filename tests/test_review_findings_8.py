"""Eighth review: overloads, rules, DETACH. Each expectation is checked against PostgreSQL 18.

* An unqualified call goes by argument types first: abs(uuid) reaches a VOLATILE public.abs(uuid)
  although pg_catalog comes first in search_path.
* A DO INSTEAD rule rewrites both the statement and the rollback script's INSERT / UPDATE: the
  rollback is refused. A DO ALSO rule gets a warning. Rules the script creates count too.
* DETACH PARTITION / NO INHERIT take rows away from the parent: a violation counted now is only
  DATA_VIOLATES_NOW, not DATA_VIOLATES."""

from __future__ import annotations

import json

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.cli import app
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres
runner = CliRunner()

SETUP = """
DROP SCHEMA IF EXISTS v8 CASCADE;
CREATE SCHEMA v8;
CREATE TABLE v8.items (id int, g uuid);
INSERT INTO v8.items VALUES (1, gen_random_uuid()), (2, gen_random_uuid());
-- same name as the built-in abs(), other argument type: an unqualified abs(uuid) calls this one
CREATE FUNCTION public.abs(uuid) RETURNS uuid LANGUAGE sql VOLATILE
  AS 'UPDATE v8.items SET id = NULL WHERE id = 2; SELECT $1';
CREATE TABLE v8.parted (id int, k int) PARTITION BY LIST (k);
CREATE TABLE v8.parted_1 PARTITION OF v8.parted FOR VALUES IN (1);
CREATE TABLE v8.parted_2 PARTITION OF v8.parted FOR VALUES IN (2);
INSERT INTO v8.parted VALUES (1, 1), (NULL, 2);
CREATE TABLE v8.inh_p (id int);
CREATE TABLE v8.inh_c () INHERITS (v8.inh_p);
INSERT INTO v8.inh_p VALUES (1);
INSERT INTO v8.inh_c VALUES (NULL);
CREATE TABLE v8.t (id int PRIMARY KEY, v int, g uuid);
CREATE TABLE v8.side (id int);
INSERT INTO v8.t VALUES (1, 1, gen_random_uuid()), (2, 2, gen_random_uuid());
CREATE TABLE v8.u (id int PRIMARY KEY);
INSERT INTO v8.u VALUES (1);
ANALYZE v8.items, v8.parted, v8.inh_p, v8.inh_c;
"""


@pytest.fixture
def v8(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA v8 CASCADE; DROP FUNCTION public.abs(uuid)")


def _codes(admin_dsn, tmp_path, sql_text):
    script = tmp_path / "s.sql"
    script.write_text(sql_text, encoding="utf-8")
    out = runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"])
    assert out.exit_code == 0, out.output
    return [{n["code"] for n in s["notes"] if n["code"].startswith("DATA_")}
            for s in json.loads(out.stdout)["statements"]]


def _fails(admin_dsn, sql_text) -> bool:
    with psycopg.connect(admin_dsn) as conn:
        try:
            conn.execute(sql_text)
            return False
        except psycopg.errors.NotNullViolation:
            return True
        finally:
            conn.rollback()


def _build(admin_dsn, sql_text: str):
    snap = take_snapshot(admin_dsn, schemas=["v8"])
    with connect_readonly(admin_dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql_text).statements)


# ----------------------------------------------------------------- overloads

def test_overload_in_a_user_schema_is_followed(admin_dsn, tmp_path, v8):
    sql_text = "SELECT abs(g) FROM v8.items;\nALTER TABLE v8.items ALTER COLUMN id SET NOT NULL;"
    assert _codes(admin_dsn, tmp_path, sql_text) == [set(), {"DATA_NOT_VERIFIED"}]
    assert _fails(admin_dsn, sql_text)              # public.abs(uuid) ran and wrote the NULL


def test_overload_reaches_the_rollback_warning(admin_dsn, v8):
    plan = _build(admin_dsn, "UPDATE v8.t SET g = abs(g) WHERE id = 1").plans[0]
    assert plan.supported
    note = next(n for n in plan.notes if n.code == "ROLLBACK_FUNCTION_SIDE_EFFECTS")
    assert "public.abs()" in note.message


# ----------------------------------------------------------------- DETACH / NO INHERIT

@pytest.mark.parametrize("change, parent", [
    ("ALTER TABLE v8.parted DETACH PARTITION v8.parted_2;", "v8.parted"),
    ("ALTER TABLE v8.inh_c NO INHERIT v8.inh_p;", "v8.inh_p"),
])
def test_detached_rows_do_not_fail_the_parent(admin_dsn, tmp_path, v8, change, parent):
    sql_text = f"{change}\nALTER TABLE {parent} ALTER COLUMN id SET NOT NULL;"
    assert _codes(admin_dsn, tmp_path, sql_text) == [set(), {"DATA_VIOLATES_NOW"}]
    assert not _fails(admin_dsn, sql_text)          # PostgreSQL agrees: no violation left
    # without the change the NULL is still there, and it is a real violation
    assert _codes(admin_dsn, tmp_path, f"ALTER TABLE {parent} ALTER COLUMN id SET NOT NULL;") == [{"DATA_VIOLATES"}]


# ----------------------------------------------------------------- rules

def test_instead_rule_on_the_restore_is_refused(admin_dsn, v8):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE RULE t_ins AS ON INSERT TO v8.t DO INSTEAD INSERT INTO v8.side VALUES (NEW.id)")
        # PostgreSQL itself: the restoring INSERT lands somewhere else
        conn.execute("INSERT INTO v8.t VALUES (9, 9, NULL)")
        assert conn.execute("SELECT count(*) FROM v8.t WHERE id = 9").fetchone()[0] == 0
    plan = _build(admin_dsn, "DELETE FROM v8.t WHERE id = 1").plans[0]
    assert not plan.supported and not plan.sets
    assert "t_ins" in next(n for n in plan.notes if n.code == "ROLLBACK_RULE_INSTEAD").message


def test_instead_rule_on_the_statement_is_refused(admin_dsn, v8):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE RULE t_del AS ON DELETE TO v8.t DO INSTEAD NOTHING")
    plan = _build(admin_dsn, "DELETE FROM v8.t WHERE id = 1").plans[0]
    assert not plan.supported
    assert "t_del" in next(n for n in plan.notes if n.code == "ROLLBACK_RULE_INSTEAD").message


def test_also_rule_is_a_warning(admin_dsn, v8):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE RULE t_upd AS ON UPDATE TO v8.t DO ALSO INSERT INTO v8.side VALUES (OLD.id)")
    plan = _build(admin_dsn, "UPDATE v8.t SET v = 5 WHERE id = 1").plans[0]
    assert plan.supported
    assert "t_upd" in next(n for n in plan.notes if n.code == "ROLLBACK_RULE_SIDE_EFFECTS").message
    # a rule on another event does not matter
    assert not any(n.code.startswith("ROLLBACK_RULE") for n in
                   _build(admin_dsn, "UPDATE v8.u SET id = 1 WHERE id = 1").plans[0].notes)


def test_rule_created_by_the_script_counts(admin_dsn, v8):
    plans = _build(admin_dsn, "CREATE RULE u_ins AS ON INSERT TO v8.u DO INSTEAD NOTHING;\n"
                              "DELETE FROM v8.u WHERE id = 1;").plans
    assert not plans[1].supported
    assert "u_ins" in next(n for n in plans[1].notes if n.code == "ROLLBACK_RULE_INSTEAD").message
