"""Writes through views and the partitions of a query: the locks and errors of PostgreSQL 18 against the report."""

from __future__ import annotations

import dataclasses
import time

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script
from preflight.gate import check_gate, unchecked_statements
from preflight.metadata import connect_readonly
from preflight.metadata.snapshot import take_snapshot
from test_against_postgres import _errors, _run

STATEMENTS = (FIXTURES / "view_writes.txt").read_text(encoding="utf-8").splitlines()
DEPENDS_ON_ROWS = {"DELETE FROM p WHERE id=1", "UPDATE v2 SET k=6000 WHERE k=5", "INSERT INTO vser VALUES (1,1)"}


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS view_writes")
        conn.execute("CREATE DATABASE view_writes")
    dsn = make_conninfo(admin_dsn, dbname="view_writes")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"))
        conn.execute("SET search_path = g")
        conn.execute((FIXTURES / "view_writes.sql").read_text(encoding="utf-8"))
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE view_writes WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2"], measure_throughput=False)


@pytest.mark.parametrize("script", STATEMENTS, ids=range(1, len(STATEMENTS) + 1))
def test_the_report_and_postgres_agree(db, snap, script):
    failed, error, locks = _run(db, script)
    analysis = analyze_script(script, snap, search_path=["g"])
    reported = [_errors(sa) for sa in analysis.statements]
    assert not any(reported if failed is None else reported[:failed])
    if failed is not None:
        assert bool(reported[failed]) != (script in DEPENDS_ON_ROWS), error
        return
    if unchecked_statements(analysis):
        # what the script itself creates or renames, and a prepared statement, are not followed: the report says so
        assert script.startswith(("CREATE", "PREPARE")) or " RENAME TO " in script or " SET SCHEMA " in script
        return
    listed = {lock.table: lock.level for lock in analysis.statements[-1].locks.tables}
    assert {n: level for n, level in locks.items() if listed.get(n, 0) < level} == {}


@pytest.mark.parametrize("sql, row", [
    ("COPY tr FROM STDIN", (1,)), ("COPY ru FROM STDIN", (1,)), ("COPY f FROM STDIN", (1, 1, 1)), ("COPY f (x) FROM STDIN", (1,)),
    ("COPY mtc FROM STDIN", (60, 1)), ("COPY mtc1 FROM STDIN", (60, 1)), ("COPY m1 FROM STDIN", (1, 1, 1)), ("COPY m11 FROM STDIN", (1, 1, 1)),
    ("COPY s (a) FROM STDIN", (1,)), ("COPY vio2 FROM STDIN", (1,)), ("COPY vio FROM STDIN", (1,)), ("COPY rp FROM STDIN", (1,)),
    ("COPY vov FROM STDIN", None), ("COPY vmt FROM STDIN", None), ("COPY mv FROM STDIN", None),
])
def test_copy_from_fires_triggers_and_checks_foreign_keys(db, snap, sql, row):
    [sa] = analyze_script(sql, snap, search_path=["g"]).statements
    with psycopg.connect(db, options="-c search_path=g") as conn:
        if row is None:
            with pytest.raises(psycopg.errors.WrongObjectType), conn.cursor().copy(sql):
                pass
            assert "COPY_NOT_A_TABLE" in _errors(sa)
            return
        with conn.cursor().copy(sql) as copy:
            copy.write_row(row)
        real = {name for name, in conn.execute(
            "SELECT DISTINCT n.nspname || '.' || c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE l.pid = pg_backend_pid() AND n.nspname IN ('g', 'g2') AND c.relkind IN ('r', 'p', 'v', 'S')")}
        conn.rollback()
    assert real <= {lock.table for lock in sa.locks.tables} and not _errors(sa)


def test_the_gate_sees_a_session_that_holds_one_partition(db, snap):
    analysis = analyze_script("UPDATE q SET b = 1", snap, search_path=["g"])
    with psycopg.connect(db) as holder, connect_readonly(db) as conn:
        holder.execute("LOCK TABLE ONLY g.q2 IN SHARE MODE")
        time.sleep(0.3)
        report = check_gate(conn, analysis, samples=2, interval=0.2, lock_timeout_s=0.1)
    assert report.verdict == "wait" and [(b.table, b.may_be_pruned) for b in report.blockers] == [("g.q2", True)]
    assert "PARTITION_MAY_BE_PRUNED" in {n.code for n in report.notes}


def test_a_snapshot_without_view_triggers_leaves_the_write_unknown(snap):
    old = dataclasses.replace(snap, views=[dataclasses.replace(v, triggers=None, rules=None, updatable=None) for v in snap.views])
    analysis = analyze_script("UPDATE v1 SET t = 'y'", old, search_path=["g"])
    assert unchecked_statements(analysis) and analysis.statements[0].risk.level.value != "green"
    assert "TABLE_NOT_IN_SNAPSHOT" not in {n.code for n in analysis.statements[0].impact.notes}


@pytest.mark.parametrize("sql, broken", [
    ("ALTER TABLE lone DROP COLUMN a CASCADE", True), ("ALTER TABLE lone RENAME TO other", True), ("ALTER TABLE lk RENAME TO other", False),
    ("ALTER TABLE lone RENAME TO other; CREATE TABLE lone (a int, b int)", False), ("BEGIN; ALTER TABLE lone RENAME TO other; ROLLBACK", False),
])
def test_a_function_that_the_script_breaks(snap, sql, broken):      # g.iof() inserts into g.lone (VALUES (1, 1))
    notes = [n for sa in analyze_script(sql, snap, search_path=["g"]).statements for n in sa.notes if n.code == "FUNCTION_BREAKS"]
    assert any("g.iof()" in n.message for n in notes) == broken


def test_a_trigger_of_the_script_and_an_assignment_to_new(snap):
    analysis = analyze_script(
        "CREATE FUNCTION tz() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN NEW.a := 1; INSERT INTO g.lg VALUES (1); RETURN NEW; END$$;"
        "CREATE TRIGGER tz BEFORE INSERT ON lk FOR EACH ROW EXECUTE FUNCTION tz(); INSERT INTO lk VALUES (1)", snap, search_path=["g"])
    last = analysis.statements[-1]
    assert "g.lg" in {lock.table for lock in last.locks.tables} and all(t.body.analyzable for t in last.impact.triggers)


def test_the_name_of_set_unlogged(snap):
    assert analyze_script("ALTER TABLE lk SET UNLOGGED", snap, search_path=["g"]).statements[0].statement.ddl.subcommands[0].action == "SET UNLOGGED"
