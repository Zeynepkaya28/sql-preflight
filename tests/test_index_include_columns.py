"""INCLUDE columns of an index are stored in it but are not key columns: they take no part in
uniqueness (https://www.postgresql.org/docs/18/sql-createindex.html) and pg_index.indnkeyatts
counts only the key columns, which come first in indkey
(https://www.postgresql.org/docs/18/catalog-pg-index.html). Anything that needs "the key" of an
index - the rollback's row identity, the FK parent columns of --verify-data, batching, the FK
index check, the row-lock kind - must use the key columns only."""

from __future__ import annotations

import json
from types import SimpleNamespace

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers import analyze_script
from preflight.analyzers.batching import batch_key
from preflight.analyzers.impact import ImpactAnalyzer
from preflight.analyzers.migration import _primary_key
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder, _key_columns
from preflight.cli import app
from preflight.common import from_dict, to_jsonable
from preflight.metadata import connect_readonly, take_snapshot
from preflight.metadata.models import Index, Snapshot
from preflight.parser import parse

runner = CliRunner()

SETUP = """
DROP SCHEMA IF EXISTS ri7 CASCADE;
CREATE SCHEMA ri7;
CREATE TABLE ri7.parent (id int, note text, PRIMARY KEY (id) INCLUDE (note));
INSERT INTO ri7.parent VALUES (1, NULL), (2, 'b');
CREATE TABLE ri7.child (id int, parent_id int REFERENCES ri7.parent ON DELETE SET NULL,
                        PRIMARY KEY (id) INCLUDE (parent_id));
INSERT INTO ri7.child VALUES (10, 1), (11, 1), (12, 2);
CREATE TABLE ri7.coded (code int NOT NULL, extra text, UNIQUE (code) INCLUDE (extra));
INSERT INTO ri7.coded VALUES (1, NULL), (2, 'x');
CREATE TABLE ri7.refs (id int, pid int);
INSERT INTO ri7.refs VALUES (1, 1), (2, 2);
ANALYZE ri7.parent, ri7.child, ri7.coded, ri7.refs;
"""


@pytest.fixture
def ri7(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["ri7"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA ri7 CASCADE")


def _index(snap, table, name):
    t = next(t for t in snap.tables if t.qualified == f"ri7.{table}")
    return next(i for i in t.indexes if i.name == name)


def _round_trip(admin_dsn, snap, sql, state):
    with connect_readonly(admin_dsn) as conn:
        package = RollbackBuilder(conn, snap, Resolver(snap)).build(parse(sql).statements)
    plan = package.plans[0]
    assert plan.supported, [n.message for n in plan.notes]
    body = "\n".join(l for l in package.script.splitlines() if l.strip() not in {"BEGIN;", "COMMIT;"})
    with psycopg.connect(admin_dsn) as conn:
        before = conn.execute(state).fetchall()
        conn.execute(sql)
        assert conn.execute(state).fetchall() != before
        conn.execute(body)
        after = conn.execute(state).fetchall()
        conn.rollback()
    assert after == before
    return plan


@pytest.mark.postgres
def test_snapshot_reads_the_key_column_count(ri7):
    pk = _index(ri7, "parent", "parent_pkey")
    assert pk.columns == ["id", "note"] and pk.n_key_columns == 1
    assert pk.key_columns == ["id"] and pk.include_columns == ["note"]
    uq = _index(ri7, "coded", "coded_code_extra_key")    # PostgreSQL names it after all columns
    assert uq.n_key_columns == 1 and uq.key_columns == ["code"] and uq.include_columns == ["extra"]
    # survives the JSON round trip
    again = Snapshot.from_dict(json.loads(json.dumps(ri7.to_dict())))
    assert _index(again, "parent", "parent_pkey").n_key_columns == 1


@pytest.mark.postgres
def test_update_of_an_include_column_rolls_back_by_the_key(admin_dsn, ri7):
    # note is NULL in row 1: matching it as a key (t.note = v.note) would never restore the row,
    # and updating it would be refused as a "key column update"
    plan = _round_trip(admin_dsn, ri7, "UPDATE ri7.parent SET note = 'z' WHERE id IN (1, 2)",
                       "SELECT id, note FROM ri7.parent ORDER BY id")
    assert plan.sets[0].key_columns == ["id"]


@pytest.mark.postgres
def test_on_delete_set_null_of_an_include_column_is_restored(admin_dsn, ri7):
    plan = _round_trip(admin_dsn, ri7, "DELETE FROM ri7.parent WHERE id = 1",
                       "SELECT 'c', id, parent_id::text FROM ri7.child UNION ALL "
                       "SELECT 'p', id, note FROM ri7.parent ORDER BY 1, 2")
    child = next(s for s in plan.sets if s.table == "ri7.child")
    assert child.kind == "set_null" and child.key_columns == ["id"]


@pytest.mark.postgres
def test_unique_index_with_a_nullable_include_column_is_a_key(admin_dsn, ri7):
    plan = _round_trip(admin_dsn, ri7, "UPDATE ri7.coded SET extra = 'y'",
                       "SELECT code, extra FROM ri7.coded ORDER BY code")
    assert plan.sets[0].key_columns == ["code"]


@pytest.mark.postgres
def test_fk_without_column_list_uses_the_parent_primary_key(admin_dsn, ri7, tmp_path):
    def codes(sql_text):
        script = tmp_path / "s.sql"
        script.write_text(sql_text, encoding="utf-8")
        out = runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"])
        assert out.exit_code == 0, out.output
        return [{n["code"] for n in s["notes"] if n["code"].startswith("DATA_")}
                for s in json.loads(out.stdout)["statements"]]

    fk = "ALTER TABLE ri7.refs ADD FOREIGN KEY (pid) REFERENCES ri7.parent;"
    assert codes(fk) == [{"DATA_VERIFIED"}]
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO ri7.refs VALUES (3, 99)")
    assert codes(fk) == [{"DATA_VIOLATES"}]


@pytest.mark.postgres
def test_update_of_an_include_column_takes_no_key_update_lock(ri7):
    # measured on PostgreSQL 18: an UPDATE of an INCLUDE column does not conflict with
    # FOR KEY SHARE, an UPDATE of a key column does
    sa = analyze_script("UPDATE ri7.coded SET extra = 'y' WHERE code = 1", ri7).statements[0]
    assert sa.locks.row_locks[0].kind == "FOR NO KEY UPDATE"
    sa = analyze_script("UPDATE ri7.coded SET code = 3 WHERE code = 1", ri7).statements[0]
    assert sa.locks.row_locks[0].kind == "FOR UPDATE"


# ------------------------------------------------------------ old snapshots / unit tests

def _idx(definition, columns, *, n=None, primary=True, unique=True):
    return Index(name="i", definition=definition, method="btree", columns=columns, is_unique=unique,
                 is_primary=primary, is_valid=True, is_ready=True, is_partial=False, reltuples=0,
                 relpages=0, n_key_columns=n)


def _table(*indexes, not_null=("id", "code")):
    return SimpleNamespace(indexes=list(indexes), columns=[
        SimpleNamespace(name=c, not_null=c in not_null, type="integer") for c in ("id", "note", "code")])


INCLUDE_DEF = "CREATE UNIQUE INDEX i ON s.t USING btree (id) INCLUDE (note)"


def test_old_snapshot_without_the_count_parses_the_definition():
    idx = _idx(INCLUDE_DEF, ["id", "note"])
    assert idx.key_columns == ["id"] and idx.include_columns == ["note"]
    assert _key_columns(_table(idx)) == ["id"]
    assert _idx("CREATE UNIQUE INDEX i ON s.t USING btree (id, note)", ["id", "note"]).key_columns == ["id", "note"]
    # an old snapshot loads with the field missing
    data = {k: v for k, v in to_jsonable(idx).items() if k != "n_key_columns"}
    assert from_dict(Index, data).key_columns == ["id"]


def test_unknown_split_is_never_treated_as_a_key():
    idx = _idx(None, ["id", "note"])                 # no count, no definition (table was locked)
    assert idx.key_columns is None and idx.include_columns is None
    assert _key_columns(_table(idx)) is None
    assert _key_columns(_table(_idx(None, ["code"], primary=False))) is None
    assert batch_key(_table(_idx(None, ["id"]))) is None
    assert _primary_key(_table(_idx(None, ["id"]))) is None
    assert not ImpactAnalyzer._fk_indexed(_table(_idx(None, ["id", "note"], unique=False)), ["id"])


def test_include_columns_are_not_used_as_keys_elsewhere():
    idx = _idx(INCLUDE_DEF, ["id", "note"], n=1)
    assert batch_key(_table(idx)) == ("id", "integer")            # a single-column key
    assert _primary_key(_table(idx)) == "id"
    # an FK on note is not covered by an index that merely INCLUDEs it
    assert not ImpactAnalyzer._fk_indexed(_table(_idx(None, ["code", "note"], n=1, unique=False)), ["code", "note"])
    assert ImpactAnalyzer._fk_indexed(_table(idx), ["id"])
