"""Twelfth review (on v0.4.21): --verify-data gaps that passed silently, CREATE UNIQUE INDEX ON ONLY a
partitioned table, the DSN named by ci --dsn-env in [[generate]] commands, ALTER DOMAIN constraints.

Every --verify-data answer is compared with what PostgreSQL 18 does with the statement."""

from __future__ import annotations

import sys
from pathlib import Path

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.verify_data import DataVerifier
from preflight.cli import app
from preflight.metadata import connect_readonly, take_snapshot

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS r12 CASCADE;
CREATE SCHEMA r12;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE TABLE r12.withnull (a int, b int);
INSERT INTO r12.withnull VALUES (NULL, 1), (2, 2);
CREATE TABLE r12.clean (a int);
INSERT INTO r12.clean VALUES (1), (2);
CREATE TABLE r12.ranges (r int4range);
INSERT INTO r12.ranges VALUES ('[1,5)'), ('[3,8)');
CREATE TABLE r12.parted (k int, a int) PARTITION BY LIST (k);
CREATE TABLE r12.parted_1 PARTITION OF r12.parted FOR VALUES IN (1);
CREATE TABLE r12.parted_2 PARTITION OF r12.parted FOR VALUES IN (2);
INSERT INTO r12.parted VALUES (1, 7), (2, 7), (1, 7);
CREATE DOMAIN r12.pos AS int;
CREATE TABLE r12.uses_domain (x r12.pos);
INSERT INTO r12.uses_domain VALUES (-1);
ALTER DOMAIN r12.pos ADD CONSTRAINT pos_check CHECK (VALUE > 0) NOT VALID;
ANALYZE r12.withnull, r12.clean, r12.ranges, r12.parted;
"""


@pytest.fixture
def r12(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["r12"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA r12 CASCADE")


def _verify(dsn, snap, sql: str) -> list[dict[str, str]]:
    with connect_readonly(dsn) as conn:
        analysis = analyze_script(sql, snap, data_verifier=DataVerifier(conn))
    return [{n.code: n.message for n in sa.notes if n.code.startswith("DATA_")} for sa in analysis.statements]


def _fails(dsn, sql: str) -> bool:
    """Whether PostgreSQL rejects the statement (run in a transaction that is rolled back)."""
    with psycopg.connect(dsn) as conn:
        try:
            conn.execute(sql)
            return False
        except psycopg.Error:
            return True
        finally:
            conn.rollback()


# ----------------------------------------------------------------- 1. ADD CONSTRAINT NOT NULL / EXCLUDE

def test_not_null_constraint_is_counted(admin_dsn, r12):
    bad = "ALTER TABLE r12.withnull ADD CONSTRAINT nn NOT NULL a"
    good = "ALTER TABLE r12.clean ADD CONSTRAINT nn NOT NULL a"
    notes = _verify(admin_dsn, r12, f"{bad};\n{good};")
    assert "DATA_VIOLATES" in notes[0] and _fails(admin_dsn, bad)
    assert "DATA_VERIFIED" in notes[1] and not _fails(admin_dsn, good)


def test_not_valid_not_null_constraint_counts_nothing(admin_dsn, r12):
    sql = "ALTER TABLE r12.withnull ADD CONSTRAINT nn NOT NULL a NOT VALID"
    assert _verify(admin_dsn, r12, sql + ";")[0] == {}
    assert not _fails(admin_dsn, sql)


def test_exclude_constraint_is_never_silent(admin_dsn, r12):
    sql = "ALTER TABLE r12.ranges ADD CONSTRAINT no_overlap EXCLUDE USING gist (r WITH &&)"
    notes = _verify(admin_dsn, r12, sql + ";")[0]
    assert "EXCLUDE" in notes["DATA_NOT_VERIFIED"]
    assert _fails(admin_dsn, sql)          # the ranges overlap: why a note is needed


# ----------------------------------------------------------------- 2. CREATE UNIQUE INDEX ON ONLY

def test_unique_index_on_only_a_partitioned_table_checks_no_data(admin_dsn, r12):
    on_only = "CREATE UNIQUE INDEX parted_u ON ONLY r12.parted (k, a)"
    whole = "CREATE UNIQUE INDEX parted_u ON r12.parted (k, a)"
    notes = _verify(admin_dsn, r12, f"{on_only};\n{whole};")
    assert "DATA_VIOLATES" not in notes[0] and "DATA_NO_CHECK" in notes[0]
    assert not _fails(admin_dsn, on_only)
    assert "DATA_VIOLATES" in notes[1] and _fails(admin_dsn, whole)     # unchanged


# ----------------------------------------------------------------- 4. ALTER DOMAIN

@pytest.mark.parametrize("sql", [
    "ALTER DOMAIN r12.pos ADD CONSTRAINT pos_check2 CHECK (VALUE > 0)",
    "ALTER DOMAIN r12.pos VALIDATE CONSTRAINT pos_check",
    "ALTER DOMAIN r12.pos SET NOT NULL",
])
def test_domain_constraints_are_never_silent(admin_dsn, r12, sql):
    notes = _verify(admin_dsn, r12, sql + ";")[0]
    assert "DATA_NOT_VERIFIED" in notes and "ALTER DOMAIN" in notes["DATA_NOT_VERIFIED"]


def test_not_valid_domain_constraint_needs_no_note(admin_dsn, r12):
    assert _verify(admin_dsn, r12, "ALTER DOMAIN r12.pos ADD CONSTRAINT p3 CHECK (VALUE > 0) NOT VALID;")[0] == {}


# ----------------------------------------------------------------- 3. ci --dsn-env and [[generate]]

def test_generate_command_does_not_see_the_dsn_env_variable(admin_dsn, tmp_path, monkeypatch):
    monkeypatch.setenv("CUSTOM_DSN", admin_dsn)
    monkeypatch.setenv("DATABASE_URL", admin_dsn)       # the same DSN under another name
    monkeypatch.setenv("SOME_SETTING", "kept")
    (tmp_path / "gen.py").write_text(
        "import os\n"
        "leaked = [n for n in ('CUSTOM_DSN', 'DATABASE_URL') if n in os.environ]\n"
        "assert not leaked, leaked\n"
        "assert os.environ['SOME_SETTING'] == 'kept'\n"
        "print('SELECT 1;')\n", encoding="utf-8")
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "x.py").write_text("# migration\n", encoding="utf-8")
    python = Path(sys.executable).as_posix()
    (tmp_path / ".preflight.toml").write_text(
        f"[[generate]]\nname = 'g'\nmatch = '^m/[^/]+[.]py$'\ncommand = ['{python}', 'gen.py']\n", encoding="utf-8")
    out = tmp_path / "r.json"
    result = CliRunner().invoke(app, ["ci", "--root", str(tmp_path), "--dsn-env", "CUSTOM_DSN", "--no-shadow",
                                      "--json-out", str(out), "m/x.py"])
    import json
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [f.get("error") for f in report["files"]] == [None], result.output
