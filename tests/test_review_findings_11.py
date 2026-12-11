"""Eleventh review (on v0.4.20): traditional inheritance (CREATE TABLE ... INHERITS) in rollback and
--verify-data, VALIDATE CONSTRAINT, the environment of [[generate]] commands, and cutting the PR
comment by whole sections.

Measured on PostgreSQL 18 (https://www.postgresql.org/docs/18/ddl-inherit.html#DDL-INHERIT-CAVEATS):
* DELETE / UPDATE without ONLY on a regular parent change the children's rows too;
* a FOREIGN KEY reads the referenced table with ONLY: a key found only in a child is missing;
  and it checks only the referencing table's own rows;
* UNIQUE / PRIMARY KEY on a parent: a value repeated in a child is no duplicate;
* SET NOT NULL and a PRIMARY KEY's NOT NULL reach the children; ALTER TABLE ONLY ... SET NOT
  NULL does not look at them."""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder, render_script
from preflight.analyzers.verify_data import DataVerifier
from preflight.ci import GENERATE_HIDDEN_ENV, run_ci
from preflight.config import load_config
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse
from preflight.report_md import MAX_COMMENT_CHARS, _assemble

SETUP = """
DROP SCHEMA IF EXISTS r11 CASCADE;
CREATE SCHEMA r11;
CREATE TABLE r11.p (id int PRIMARY KEY, v int);
CREATE TABLE r11.c (w int) INHERITS (r11.p);
INSERT INTO r11.p VALUES (1, 1);
INSERT INTO r11.c VALUES (1, 1, 10), (2, NULL, 20);
-- a regular table without children, and one with a child that has a duplicate key
CREATE TABLE r11.plain (id int PRIMARY KEY, v int);
INSERT INTO r11.plain VALUES (1, 1), (2, 2);
-- referencing table: key 2 exists only in the child r11.c
CREATE TABLE r11.ref (pid int);
INSERT INTO r11.ref VALUES (1), (2);
-- a parent whose child has an orphan the FK does not check
CREATE TABLE r11.q (id int PRIMARY KEY);
INSERT INTO r11.q VALUES (1);
CREATE TABLE r11.fp (qid int);
CREATE TABLE r11.fc () INHERITS (r11.fp);
INSERT INTO r11.fp VALUES (1);
INSERT INTO r11.fc VALUES (5);
-- a NOT VALID foreign key with one orphan, MATCH FULL
CREATE TABLE r11.nv (a int, b int);
INSERT INTO r11.nv VALUES (1, NULL);
CREATE TABLE r11.nvp (a int, b int, PRIMARY KEY (a, b));
ALTER TABLE r11.nv ADD CONSTRAINT nv_fk FOREIGN KEY (a, b) REFERENCES r11.nvp MATCH FULL NOT VALID;
ALTER TABLE r11.nv ADD CONSTRAINT nv_check CHECK (a > 0) NOT VALID;
"""


@pytest.fixture
def r11(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["r11"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA r11 CASCADE")


def _codes(plan) -> set[str]:
    return {n.code for n in plan.notes}


# ----------------------------------------------------------------- 1. rollback and inheritance

def _rollback(dsn, snap, sql: str):
    with connect_readonly(dsn) as conn:
        builder = RollbackBuilder(conn, snap, Resolver(snap))
        package = builder.build(parse(sql).statements)
    return builder, package


@pytest.mark.postgres
@pytest.mark.parametrize("sql", ["DELETE FROM r11.p WHERE v = 1", "UPDATE r11.p SET v = 5 WHERE id = 1"])
def test_statement_without_only_on_an_inheritance_parent_is_refused_before_reading(admin_dsn, r11, sql):
    builder, package = _rollback(admin_dsn, r11, sql)
    plan = package.plans[0]
    assert not plan.supported and "ROLLBACK_INHERITANCE" in _codes(plan)
    assert builder._rows_read == 0


@pytest.mark.postgres
def test_child_outside_the_snapshot_is_found_in_the_catalog(admin_dsn, r11):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("CREATE SCHEMA r11x; CREATE TABLE r11x.child () INHERITS (r11.plain)")
    try:
        plan = _rollback(admin_dsn, r11, "DELETE FROM r11.plain WHERE id = 1")[1].plans[0]
        assert "ROLLBACK_INHERITANCE" in _codes(plan)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA r11x CASCADE")


@pytest.mark.postgres
def test_only_is_supported_and_its_update_restores_only_the_parent(admin_dsn, r11):
    package = _rollback(admin_dsn, r11, "DELETE FROM ONLY r11.p WHERE v = 1;\nUPDATE ONLY r11.p SET v = 7 WHERE id = 1;")[1]
    deleted, updated = package.plans
    assert deleted.supported and updated.supported
    assert [len(s.rows) for s in deleted.sets] == [1]          # the parent's row only, not the child's id 1
    script = render_script(package)
    assert 'UPDATE ONLY "r11"."p" AS t' in script
    # the restore UPDATE leaves the child's row with the same key alone (measured)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("UPDATE ONLY r11.p SET v = 7 WHERE id = 1; UPDATE r11.c SET v = 7 WHERE id = 1")
        stmt = next(s for s in script.split(";\n") if 'UPDATE ONLY "r11"."p"' in s)
        conn.execute(stmt[stmt.index("UPDATE ONLY"):])
        assert conn.execute("SELECT v FROM ONLY r11.p WHERE id = 1").fetchone()[0] == 1
        assert conn.execute("SELECT v FROM r11.c WHERE id = 1").fetchone()[0] == 7


@pytest.mark.postgres
def test_table_without_children_is_unchanged(admin_dsn, r11):
    plan = _rollback(admin_dsn, r11, "DELETE FROM r11.plain WHERE id = 1")[1].plans[0]
    assert plan.supported


# ----------------------------------------------------------------- 2. --verify-data and inheritance

def _verify(dsn, snap, sql: str) -> list[dict[str, str]]:
    with connect_readonly(dsn) as conn:
        analysis = analyze_script(sql, snap, data_verifier=DataVerifier(conn))
    return [{n.code: n.message for n in sa.notes} for sa in analysis.statements]


@pytest.mark.postgres
def test_fk_parent_is_read_with_only(admin_dsn, r11):
    # PostgreSQL: Key (pid)=(2) is not present in table "p" (2 is only in the child)
    notes = _verify(admin_dsn, r11, "ALTER TABLE r11.ref ADD FOREIGN KEY (pid) REFERENCES r11.p (id);")[0]
    assert "DATA_VIOLATES" in notes and "1 " in notes["DATA_VIOLATES"]


@pytest.mark.postgres
def test_fk_counts_only_the_referencing_tables_own_rows(admin_dsn, r11):
    # the child's orphan (5) is not checked by the FK on the parent
    notes = _verify(admin_dsn, r11, "ALTER TABLE r11.fp ADD FOREIGN KEY (qid) REFERENCES r11.q;")[0]
    assert "DATA_VERIFIED" in notes, notes


@pytest.mark.postgres
def test_unique_and_pk_duplicates_are_counted_on_the_parent_only(admin_dsn, r11):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("ALTER TABLE r11.p DROP CONSTRAINT p_pkey")
    snap = take_snapshot(admin_dsn, schemas=["r11"])
    notes = _verify(admin_dsn, snap, "CREATE UNIQUE INDEX ON r11.p (id);\nALTER TABLE r11.p ADD UNIQUE (id);")
    assert all("DATA_VERIFIED" in n for n in notes), notes


@pytest.mark.postgres
def test_set_not_null_counts_children_unless_only(admin_dsn, r11):
    notes = _verify(admin_dsn, r11, "ALTER TABLE r11.p ALTER v SET NOT NULL;\nALTER TABLE ONLY r11.p ALTER v SET NOT NULL;")
    assert "DATA_VIOLATES" in notes[0]          # the child's NULL: PostgreSQL fails
    assert "DATA_VERIFIED" in notes[1], notes   # ONLY: PostgreSQL succeeds


# ----------------------------------------------------------------- 4. VALIDATE CONSTRAINT

@pytest.mark.postgres
def test_validate_of_a_not_valid_fk_is_counted(admin_dsn, r11):
    # MATCH FULL: (1, NULL) is partly NULL, a violation
    notes = _verify(admin_dsn, r11, "ALTER TABLE r11.nv VALIDATE CONSTRAINT nv_fk;")[0]
    assert "DATA_VIOLATES" in notes and "MATCH FULL" in notes["DATA_VIOLATES"]
    with psycopg.connect(admin_dsn, autocommit=True) as conn, pytest.raises(psycopg.errors.ForeignKeyViolation):
        conn.execute("ALTER TABLE r11.nv VALIDATE CONSTRAINT nv_fk")


@pytest.mark.postgres
def test_validate_of_other_constraints_is_never_silent(admin_dsn, r11):
    notes = _verify(admin_dsn, r11, "ALTER TABLE r11.nv VALIDATE CONSTRAINT nv_check;\n"
                                    "ALTER TABLE r11.nv VALIDATE CONSTRAINT not_there;")
    assert "CHECK" in notes[0]["DATA_NOT_VERIFIED"]
    assert "not_there" in notes[1]["DATA_NOT_VERIFIED"]


# ----------------------------------------------------------------- 3. [[generate]] environment

def test_generate_command_does_not_see_the_dsn_or_tokens(tmp_path, monkeypatch):
    for name in GENERATE_HIDDEN_ENV:
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("SOME_SETTING", "kept")
    (tmp_path / "gen.py").write_text(
        "import os\n"
        f"leaked = sorted(n for n in {sorted(GENERATE_HIDDEN_ENV)!r} if n in os.environ)\n"
        "assert not leaked, leaked\n"
        "assert os.environ['SOME_SETTING'] == 'kept'\n"
        "print('SELECT 1;')\n", encoding="utf-8")
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "x.py").write_text("# migration\n", encoding="utf-8")
    python = Path(sys.executable).as_posix()
    (tmp_path / ".preflight.toml").write_text(
        f"[[generate]]\nname = 'g'\nmatch = '^m/[^/]+[.]py$'\ncommand = ['{python}', 'gen.py']\n", encoding="utf-8")
    report = run_ci(["m/x.py"], tmp_path, load_config(root=tmp_path), None, None)
    assert report.files[0].error is None, report.files[0].error


# ----------------------------------------------------------------- 5. cutting the PR comment

def test_comment_is_cut_between_sections_not_inside_a_code_block():
    head = ["## head", ""]
    block = "<details><summary>s</summary>\n\n```sql\n-- </details> <details>\nSELECT 1;\n" + "x" * 20_000 + "\n```\n\n</details>\n"
    details = ["### Details\n", block, block, block, block]
    md = _assemble(head, details, ["### Notes", "", "- note", ""], "<sub>footer risk score</sub>")
    assert len(md) <= MAX_COMMENT_CHARS
    assert md.count("```") % 2 == 0                      # no open code block
    assert md.endswith("<sub>footer risk score</sub>")
    assert "- note" in md                                # the analysis notes are kept
    assert md.count("```sql") == 2
