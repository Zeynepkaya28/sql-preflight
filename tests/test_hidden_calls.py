"""Functions that a statement runs without naming them: the locks of PostgreSQL 18 against the report."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script
from preflight.gate import unchecked_statements
from preflight.metadata.snapshot import take_snapshot
from test_against_postgres import _errors, _run

STATEMENTS = (FIXTURES / "hidden_calls.txt").read_text(encoding="utf-8").splitlines()
DEPENDS_ON_ROWS = {"INSERT INTO ptt(a) VALUES(1)", "DELETE FROM ref0", "ALTER TABLE ixt ADD COLUMN z dm2"}     # a CHECK turns the value down


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS hidden_calls")
        conn.execute("CREATE DATABASE hidden_calls")
    dsn = make_conninfo(admin_dsn, dbname="hidden_calls")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"))
        conn.execute("SET search_path = g")
        conn.execute((FIXTURES / "hidden_calls.sql").read_text(encoding="utf-8"))
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE hidden_calls WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2", "other"], measure_throughput=False)


def _analyze(sql, snap):
    return analyze_script(sql, snap, search_path=["g"])


@pytest.mark.parametrize("script", STATEMENTS, ids=range(1, len(STATEMENTS) + 1))
def test_the_report_and_postgres_agree(db, snap, script):
    failed, error, locks = _run(db, script)
    analysis = _analyze(script, snap)
    reported = [_errors(sa) for sa in analysis.statements]
    assert not any(reported if failed is None else reported[:failed])
    if failed is not None:
        assert bool(reported[failed]) != (script in DEPENDS_ON_ROWS), error
        return
    listed = {lock.table: lock.level for lock in analysis.statements[-1].locks.tables}
    missing = {n: level for n, level in locks.items() if listed.get(n, 0) < level}
    assert not missing or unchecked_statements(analysis), missing


@pytest.mark.parametrize("sql, table, listed", [
    ("INSERT INTO deft (a) VALUES (1)", "g.aud", True), ("INSERT INTO deft (a, b, c) VALUES (1, 1, 1)", "g.aud", False),
    ("INSERT INTO deft VALUES (1, 1)", "g.aud", True), ("INSERT INTO deft VALUES (1, 1, DEFAULT)", "g.aud", True),
    ("INSERT INTO deft DEFAULT VALUES", "g.aud", True), ("UPDATE deft SET a = 1", "g.aud", False),
    ("UPDATE deft SET c = DEFAULT", "g.aud", True), ("DELETE FROM deft", "g.aud", False), ("COPY deft (a) FROM STDIN", "g.aud", True),
    ("COPY deft FROM STDIN", "g.aud", False), ("UPDATE ckt SET b = 1", "g.ref0", True), ("DELETE FROM ckt", "g.ref0", False),
    ("UPDATE dmt SET b = 1", "g.ref0", False), ("UPDATE dmt SET a = 1", "g.ref0", True), ("INSERT INTO twt VALUES (1)", "g.ref0", True),
    ("INSERT INTO tct VALUES (1)", "g.aud", True), ("INSERT INTO ownt (a) VALUES (1)", "other.priv", True),
    ("INSERT INTO townt VALUES (1)", "g2.onlyg2", True), ("DELETE FROM lone", "g.ref0", False),
    ("ALTER TABLE ckt DROP CONSTRAINT ckt_a_check; INSERT INTO ckt VALUES (1, 1)", "g.ref0", False),
    ("ALTER TABLE pix ALTER b SET DEFAULT wr(1); INSERT INTO pix (a) VALUES (1)", "g.aud", True),
    ("BEGIN; ALTER TABLE pix ALTER b SET DEFAULT wr(1); ROLLBACK; INSERT INTO pix (a) VALUES (1)", "g.aud", False),
])
def test_which_functions_a_write_runs(snap, sql, table, listed):
    last = _analyze(sql, snap).statements[-1]
    found = [lock for lock in last.locks.tables if lock.table == table]
    assert bool(found) == listed and all(lock.conditional for lock in found)


def test_a_body_that_cannot_be_read_leaves_the_statement_unchecked(snap):
    unknown = _analyze("INSERT INTO dynt (a) VALUES (1)", snap)
    assert unchecked_statements(unknown) and "HIDDEN_CALLS_NOT_ANALYZABLE" in {n.code for n in unknown.statements[0].impact.notes}
    assert not unchecked_statements(_analyze("INSERT INTO dynt VALUES (1, 1)", snap))
    assert not unchecked_statements(_analyze("INSERT INTO lone VALUES (1, 1)", snap))


def test_a_trigger_that_calls_a_function_nobody_can_read(snap):
    analysis = _analyze("CREATE OR REPLACE FUNCTION inner_w() RETURNS void LANGUAGE plpgsql AS $$BEGIN EXECUTE 'x'; END$$; INSERT INTO tct VALUES (1)", snap)
    assert [u.index for u in unchecked_statements(analysis)] == [2]


def test_built_in_and_extension_functions_do_not_block_the_gate(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS hidden_ext WITH (FORCE)")
        conn.execute("CREATE DATABASE hidden_ext")
    dsn = make_conninfo(admin_dsn, dbname="hidden_ext")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute('''CREATE SCHEMA extensions; CREATE EXTENSION "uuid-ossp" SCHEMA extensions; CREATE EXTENSION hstore;
            CREATE TABLE plain (id uuid DEFAULT gen_random_uuid(), at timestamptz DEFAULT clock_timestamp(), h hstore CHECK (akeys(h) IS NOT NULL),
                                t text CHECK (length(lower(t)) > 0), v tsvector GENERATED ALWAYS AS (to_tsvector('simple', t)) STORED);
            CREATE INDEX ON plain (lower(t), date_trunc('day', at, 'UTC'));
            CREATE TABLE ext (id uuid DEFAULT extensions.uuid_generate_v4(), a int);
            CREATE FUNCTION tell() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN
                NEW.at := clock_timestamp(); PERFORM pg_notify('c', to_jsonb(NEW)::text || pg_backend_pid() || txid_current());
                PERFORM set_config('a.b', coalesce(current_setting('a.c', true), 'x'), true); RETURN NEW; END$$;
            CREATE TRIGGER tell BEFORE INSERT OR UPDATE ON plain FOR EACH ROW WHEN (length(NEW.t) > 1) EXECUTE FUNCTION tell();''')
    snapshot = take_snapshot(dsn, schemas=["public"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE hidden_ext WITH (FORCE)")
    for sql, codes in (("INSERT INTO plain (t) VALUES ('ab')", set()), ("UPDATE plain SET t = 'ab'", set()), ("REINDEX TABLE plain", set()),
                       ("INSERT INTO ext (a) VALUES (1)", {"EXTENSION_FUNCTION"}), ("INSERT INTO ext VALUES (NULL, 1)", set())):
        analysis = analyze_script(sql, snapshot)
        assert unchecked_statements(analysis) == [], sql
        impact = analysis.statements[0].impact
        assert {n.code for n in impact.notes if "FUNCTION" in n.code or "HIDDEN" in n.code} == codes if impact else not codes, sql
