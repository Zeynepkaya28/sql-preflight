"""Seventh review: side effects the snapshot does not show.

--verify-data must not say "verified" when something in the script can change the counted data
out of sight: a VOLATILE user function (SELECT fn() included), a trigger the script creates or
enables, SET session_replication_role, ATTACH PARTITION. PRIMARY KEY USING INDEX checks NULLs.

Rollback must not break a cycle with a temporary NULL that another constraint rejects, and must
say so when the statement calls a function that can write elsewhere or a trigger the script
created fires. Every expectation is checked against PostgreSQL 18 itself."""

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

VERIFY_SETUP = """
DROP SCHEMA IF EXISTS v7 CASCADE;
CREATE SCHEMA v7;
CREATE TABLE v7.items (id int, code int);
INSERT INTO v7.items VALUES (1, 1), (2, 2);
CREATE FUNCTION v7.backfill() RETURNS void LANGUAGE sql VOLATILE AS 'UPDATE v7.items SET id = NULL WHERE id = 2';
CREATE FUNCTION v7.pure(int) RETURNS int LANGUAGE sql STABLE AS 'SELECT $1';
CREATE FUNCTION v7.trg() RETURNS trigger LANGUAGE plpgsql AS
  'BEGIN UPDATE v7.items SET id = NULL WHERE id = 2; RETURN NEW; END';
CREATE TABLE v7.other (x int);
CREATE TRIGGER other_t AFTER INSERT ON v7.other FOR EACH ROW EXECUTE FUNCTION v7.trg();
ALTER TABLE v7.other DISABLE TRIGGER other_t;
CREATE TABLE v7.log (x int);
CREATE TABLE v7.parted (id int, k int) PARTITION BY LIST (k);
CREATE TABLE v7.parted_1 PARTITION OF v7.parted FOR VALUES IN (1);
INSERT INTO v7.parted VALUES (1, 1);
CREATE TABLE v7.parted_2 (id int, k int);
INSERT INTO v7.parted_2 VALUES (NULL, 2);
CREATE TABLE v7.pk (a int, b int, c int);
INSERT INTO v7.pk VALUES (1, NULL, NULL);
CREATE UNIQUE INDEX pk_a ON v7.pk (a) INCLUDE (c);
CREATE UNIQUE INDEX pk_b ON v7.pk (b);
ANALYZE v7.items, v7.pk;
"""

SET_NOT_NULL = "ALTER TABLE v7.items ALTER COLUMN id SET NOT NULL;"


@pytest.fixture
def v7(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(VERIFY_SETUP)
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA v7 CASCADE")


def _codes(admin_dsn, tmp_path, sql_text):
    script = tmp_path / "s.sql"
    script.write_text(sql_text, encoding="utf-8")
    out = runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"])
    assert out.exit_code == 0, out.output
    return [{n["code"] for n in s["notes"] if n["code"].startswith("DATA_")}
            for s in json.loads(out.stdout)["statements"]]


def _fails(admin_dsn, sql_text) -> bool:
    """Does PostgreSQL reject the script? Run in a transaction and rolled back."""
    with psycopg.connect(admin_dsn) as conn:
        try:
            conn.execute(sql_text)
            return False
        except psycopg.errors.NotNullViolation:
            return True
        finally:
            conn.rollback()


def test_volatile_function_call_is_not_verified(admin_dsn, tmp_path, v7):
    sql_text = f"SELECT v7.backfill();\n{SET_NOT_NULL}"
    assert _codes(admin_dsn, tmp_path, sql_text) == [set(), {"DATA_NOT_VERIFIED"}]
    assert _fails(admin_dsn, sql_text)            # the clean count today would have been wrong


def test_stable_and_builtin_calls_keep_the_count(admin_dsn, tmp_path, v7):
    assert _codes(admin_dsn, tmp_path, f"SELECT v7.pure(1), count(*), lower('A') FROM v7.items;\n{SET_NOT_NULL}") == \
        [set(), {"DATA_VERIFIED"}]
    # replaced by the script: the snapshot's STABLE no longer applies
    assert _codes(admin_dsn, tmp_path, "CREATE OR REPLACE FUNCTION v7.pure(int) RETURNS int LANGUAGE sql "
                  f"AS 'SELECT $1';\nSELECT v7.pure(1);\n{SET_NOT_NULL}")[-1] == {"DATA_NOT_VERIFIED"}


def test_trigger_enabled_or_created_by_the_script_is_followed(admin_dsn, tmp_path, v7):
    enabled = f"ALTER TABLE v7.other ENABLE TRIGGER other_t;\nINSERT INTO v7.other VALUES (1);\n{SET_NOT_NULL}"
    assert _codes(admin_dsn, tmp_path, enabled)[-1] == {"DATA_NOT_VERIFIED"}
    assert _fails(admin_dsn, enabled)
    created = ("CREATE TRIGGER log_t AFTER INSERT ON v7.log FOR EACH ROW EXECUTE FUNCTION v7.trg();\n"
               f"INSERT INTO v7.log VALUES (1);\n{SET_NOT_NULL}")
    assert _codes(admin_dsn, tmp_path, created)[-1] == {"DATA_NOT_VERIFIED"}
    assert _fails(admin_dsn, created)
    # the disabled trigger alone does not fire
    assert _codes(admin_dsn, tmp_path, f"INSERT INTO v7.other VALUES (1);\n{SET_NOT_NULL}")[-1] == {"DATA_VERIFIED"}


def test_session_replication_role_is_opaque(admin_dsn, tmp_path, v7):
    assert _codes(admin_dsn, tmp_path, f"SET session_replication_role = replica;\n{SET_NOT_NULL}")[-1] == \
        {"DATA_NOT_VERIFIED"}


def test_attach_partition_changes_the_parent(admin_dsn, tmp_path, v7):
    sql_text = ("ALTER TABLE v7.parted ATTACH PARTITION v7.parted_2 FOR VALUES IN (2);\n"
                "ALTER TABLE v7.parted ALTER COLUMN id SET NOT NULL;")
    assert _codes(admin_dsn, tmp_path, sql_text) == [set(), {"DATA_NOT_VERIFIED"}]
    assert _fails(admin_dsn, sql_text)


def test_primary_key_using_index_counts_key_nulls(admin_dsn, tmp_path, v7):
    bad = "ALTER TABLE v7.pk ADD CONSTRAINT pk_pk PRIMARY KEY USING INDEX pk_b;"
    good = "ALTER TABLE v7.pk ADD CONSTRAINT pk_pk PRIMARY KEY USING INDEX pk_a;"   # c is INCLUDE: not checked
    assert _codes(admin_dsn, tmp_path, bad) == [{"DATA_VIOLATES"}]
    assert _fails(admin_dsn, bad)
    assert _codes(admin_dsn, tmp_path, good) == [{"DATA_VERIFIED"}]
    assert not _fails(admin_dsn, good)
    assert _codes(admin_dsn, tmp_path, "ALTER TABLE v7.pk ADD CONSTRAINT pk_u UNIQUE USING INDEX pk_b;") == [set()]


# ----------------------------------------------------------------- rollback

@pytest.fixture
def r7(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS r7 CASCADE; CREATE SCHEMA r7; "
                     "CREATE TABLE r7.root (id int PRIMARY KEY); INSERT INTO r7.root VALUES (1), (2);")
    yield
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA r7 CASCADE")


def _cycle(admin_dsn, extra: str = "", y_type: str = "int") -> None:
    """x <-> y across tables, NOT DEFERRABLE, nullable: the cycle is broken with a temporary NULL
    in x.y unless ``extra`` adds a constraint a NULL there breaks."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f"""
            CREATE TABLE r7.x (id int PRIMARY KEY, root int REFERENCES r7.root ON DELETE CASCADE, y {y_type});
            CREATE TABLE r7.y (id int PRIMARY KEY, root int REFERENCES r7.root ON DELETE CASCADE,
                               x int NOT NULL CONSTRAINT y_x_fkey REFERENCES r7.x);
            ALTER TABLE r7.x ADD CONSTRAINT x_y_fkey FOREIGN KEY (y) REFERENCES r7.y;
            {extra}
            WITH a AS (INSERT INTO r7.x VALUES (1, 1, 1), (2, 1, 2), (3, 2, 3))
            INSERT INTO r7.y VALUES (1, 1, 1), (2, 1, 2), (3, 2, 3);""")


def _build(admin_dsn, sql_text: str):
    snap = take_snapshot(admin_dsn, schemas=["r7"])
    with connect_readonly(admin_dsn) as conn:
        return RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql_text).statements)


STATE = "SELECT 'x', id, y FROM r7.x UNION ALL SELECT 'y', id, x FROM r7.y ORDER BY 1, 2"


def _restores(admin_dsn, package, sql_text) -> bool:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        before = conn.execute(STATE).fetchall()
        conn.execute(sql_text)
        conn.execute(package.script)
        return conn.execute(STATE).fetchall() == before


@pytest.mark.parametrize("extra, blocker", [
    ("ALTER TABLE r7.x ADD CONSTRAINT x_y_set CHECK (y IS NOT NULL OR id < 0);", "x_y_set"),
    ("ALTER TABLE r7.x ADD CONSTRAINT x_y_nnd UNIQUE NULLS NOT DISTINCT (y);", "x_y_nnd"),
    ("CREATE UNIQUE INDEX x_y_coalesce ON r7.x ((coalesce(y, 0)));", "x_y_coalesce"),
])
def test_temporary_null_that_breaks_a_constraint_is_refused(admin_dsn, r7, extra, blocker):
    _cycle(admin_dsn, extra)
    plan = _build(admin_dsn, "DELETE FROM r7.root WHERE id = 1").plans[0]
    assert not plan.supported and not plan.sets
    note = next(n for n in plan.notes if n.code == "ROLLBACK_CASCADE_CYCLE")
    assert blocker in note.message and "x_y_fkey" in note.message


def test_not_null_domain_is_refused(admin_dsn, r7):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE DOMAIN r7.yref AS int NOT NULL")
    _cycle(admin_dsn, y_type="r7.yref")
    plan = _build(admin_dsn, "DELETE FROM r7.root WHERE id = 1").plans[0]
    assert not plan.supported
    assert "yref" in next(n for n in plan.notes if n.code == "ROLLBACK_CASCADE_CYCLE").message


def test_plain_exclusion_constraint_allows_the_temporary_null(admin_dsn, r7):
    # EXCLUDE (y WITH =): y = NULL is NULL, not true, so NULLs never conflict (measured)
    _cycle(admin_dsn, "ALTER TABLE r7.x ADD CONSTRAINT x_y_excl EXCLUDE USING hash (y WITH =);")
    sql_text = "DELETE FROM r7.root WHERE id = 1"
    package = _build(admin_dsn, sql_text)
    assert package.plans[0].supported and any(s.kind == "relinked" for s in package.plans[0].sets)
    assert _restores(admin_dsn, package, sql_text)


def test_volatile_function_and_script_trigger_are_reported(admin_dsn, r7):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE r7.t (id int PRIMARY KEY, v int); INSERT INTO r7.t VALUES (1, 1);
            CREATE TABLE r7.audit (v int);
            CREATE FUNCTION r7.bump(int) RETURNS int LANGUAGE sql VOLATILE
              AS 'INSERT INTO r7.audit VALUES ($1) RETURNING $1 + 1';
            CREATE FUNCTION r7.same(int) RETURNS int LANGUAGE sql STABLE AS 'SELECT $1';
            CREATE FUNCTION r7.trg() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN OLD; END';""")
    package = _build(admin_dsn, "UPDATE r7.t SET v = r7.bump(v) WHERE id = 1;\n"
                     "UPDATE r7.t SET v = r7.same(v) WHERE id = 1;\n"
                     "CREATE TRIGGER t_del BEFORE DELETE ON r7.t FOR EACH ROW EXECUTE FUNCTION r7.trg();\n"
                     "DELETE FROM r7.t WHERE id = 1;")
    bump, same, _, delete = package.plans
    note = next(n for n in bump.notes if n.code == "ROLLBACK_FUNCTION_SIDE_EFFECTS")
    assert "r7.bump()" in note.message
    assert not any(n.code == "ROLLBACK_FUNCTION_SIDE_EFFECTS" for n in same.notes)
    assert any(n.code == "ROLLBACK_TRIGGER_SIDE_EFFECTS" for n in delete.notes)
