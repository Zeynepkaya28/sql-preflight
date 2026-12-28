"""Event triggers: which statements fire them and what they lock, against PostgreSQL 18."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from pglast import parse_sql
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script, event_triggers
from preflight.gate import unchecked_statements
from preflight.metadata.models import EventTrigger, Snapshot
from preflight.metadata.redact import scan_definitions
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse
from test_against_postgres import _run

SETUP = """
CREATE TABLE g.ddl_log (tag text); CREATE TABLE g.dropped (o text); CREATE TABLE g.rw (o oid); CREATE TABLE g.aud (x int);
CREATE FUNCTION g.on_ddl() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN INSERT INTO g.ddl_log VALUES (tg_tag); END$$;
CREATE FUNCTION g.on_drop() RETURNS event_trigger LANGUAGE plpgsql SET search_path = g AS $$
DECLARE r record; BEGIN FOR r IN SELECT * FROM pg_event_trigger_dropped_objects() LOOP INSERT INTO dropped VALUES (r.object_identity); END LOOP; END$$;
CREATE FUNCTION g.on_rw() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN INSERT INTO g.rw VALUES (pg_event_trigger_table_rewrite_oid()); END$$;
CREATE EVENT TRIGGER e_idx ON ddl_command_end WHEN TAG IN ('CREATE INDEX', 'ALTER TABLE', 'CREATE TABLE') EXECUTE FUNCTION g.on_ddl();
CREATE EVENT TRIGGER e_drop ON sql_drop EXECUTE FUNCTION g.on_drop();
CREATE EVENT TRIGGER e_rw ON table_rewrite EXECUTE FUNCTION g.on_rw();
"""
NEW = "CREATE OR REPLACE FUNCTION g.on_ddl() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN INSERT INTO g.aud VALUES (1); END$$"
STATEMENTS = [
    "CREATE INDEX ON lone (a)", "ALTER TABLE lone ADD COLUMN q int", "ALTER TABLE lone SET UNLOGGED", "ALTER TABLE lone DROP COLUMN b",
    "DROP TABLE lg", "DROP TABLE IF EXISTS nope", "CREATE TABLE zz (a int)", "CREATE VIEW zz AS SELECT 1", "COMMENT ON TABLE lone IS 'x'",
    "TRUNCATE lone", "ALTER EVENT TRIGGER e_idx DISABLE; CREATE INDEX ON lone (a)", "DROP EVENT TRIGGER e_idx; CREATE INDEX ON lone (a)",
    "ALTER EVENT TRIGGER e_drop RENAME TO e2; DROP INDEX p_t", f"{NEW}; CREATE INDEX ON lone (a)", "ALTER TABLE s ALTER id DROP DEFAULT",
    "CREATE EVENT TRIGGER e_c ON ddl_command_start WHEN TAG IN ('COMMENT') EXECUTE FUNCTION on_ddl(); COMMENT ON TABLE lone IS 'x'",
    "INSERT INTO lone VALUES (1, 1)", "REFRESH MATERIALIZED VIEW mv", "ALTER TABLE f ALTER CONSTRAINT f_fk NOT ENFORCED",
]
OTHER = """CREATE ROLE zr; ALTER ROLE postgres SET work_mem = '5MB'; ALTER DATABASE event_tags SET work_mem = '5MB'
ALTER EVENT TRIGGER z_sql_drop DISABLE; COMMENT ON DATABASE event_tags IS 'x'; COMMENT ON ROLE postgres IS 'x'; GRANT CREATE ON DATABASE event_tags TO PUBLIC
GRANT pg_monitor TO CURRENT_USER; GRANT SELECT ON lone TO PUBLIC; REVOKE SELECT ON lone FROM PUBLIC; CREATE TEMP TABLE zt (a int)
SELECT 1 AS a INTO zt; CREATE TABLE zt AS SELECT 1 a; CREATE EXTENSION hstore; REINDEX TABLE p; CLUSTER p USING p_t; ANALYZE lone; LOCK TABLE lone
CREATE TABLE IF NOT EXISTS lone (a int); CREATE SCHEMA zs; CREATE STATISTICS zst ON a, b FROM lone; CREATE CAST (int AS bool) WITH INOUT
ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO PUBLIC; CREATE FUNCTION zz() RETURNS int LANGUAGE sql AS 'select 1'
CREATE AGGREGATE zz(int) (sfunc = int4pl, stype = int); CREATE OPERATOR === (leftarg = int, rightarg = int, function = int4eq)
CREATE COLLATION zc FROM "C"; CREATE TYPE zt AS ENUM ('a'); CREATE TYPE zt AS (a int); CREATE TYPE zt AS RANGE (subtype = int); CREATE TYPE zt
ALTER TABLE p RENAME TO pp; ALTER INDEX p_t RENAME TO zz; ALTER VIEW vj RENAME TO zz; ALTER TABLE vj RENAME TO zz; ALTER TABLE p_t RENAME TO zz
ALTER SEQUENCE s_id_seq OWNER TO postgres; ALTER FUNCTION trf() OWNER TO postgres; ALTER SCHEMA g2 OWNER TO postgres; ALTER TYPE en RENAME TO q
CREATE FOREIGN DATA WRAPPER yy; CREATE TEXT SEARCH CONFIGURATION zz (copy = simple); PREPARE x AS SELECT 1; DECLARE cc CURSOR FOR SELECT 1; NOTIFY x"""


def _database(admin_dsn, name, *scripts):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    dsn = make_conninfo(admin_dsn, dbname=name)
    with psycopg.connect(dsn, autocommit=True) as conn:
        for script in ((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"), *scripts):
            conn.execute(script)
    return dsn


def _drop(admin_dsn, name):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture(scope="module")
def db(admin_dsn):
    yield _database(admin_dsn, "event_triggers", SETUP)
    _drop(admin_dsn, "event_triggers")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2"], measure_throughput=False)


def _locks(sql, snap):
    return {lock.table for lock in analyze_script(sql, snap, search_path=["g"]).statements[-1].locks.tables}


def _codes(sa):
    return {n.code for n in sa.locks.notes}


def test_the_snapshot_has_them(snap):
    assert [(t.name, t.event, t.tags, t.enabled, t.function, t.function_language, t.extension) for t in snap.event_triggers] == [
        ("e_drop", "sql_drop", None, "O", "g.on_drop", "plpgsql", None),
        ("e_idx", "ddl_command_end", ["CREATE INDEX", "ALTER TABLE", "CREATE TABLE"], "O", "g.on_ddl", "plpgsql", None),
        ("e_rw", "table_rewrite", None, "O", "g.on_rw", "plpgsql", None)]
    assert Snapshot.from_dict(snap.to_dict()).event_triggers == snap.event_triggers


@pytest.mark.parametrize("script", STATEMENTS)
def test_the_locks_of_postgres_are_listed(db, snap, script):
    failed, error, locks = _run(db, script)
    if failed is not None:
        assert "depend" in error
        return
    assert set(locks) - {"g.zz"} <= _locks(script, snap)


@pytest.mark.parametrize("sql, table, listed", [
    ("CREATE INDEX ON lone (a)", "g.ddl_log", True), ("CREATE VIEW zz AS SELECT 1", "g.ddl_log", False), ("TRUNCATE lone", "g.ddl_log", False),
    ("ALTER EVENT TRIGGER e_idx DISABLE; CREATE INDEX ON lone (a)", "g.ddl_log", False), ("DROP TABLE lg", "g.dropped", True),
    ("ALTER TABLE lone ADD COLUMN q int", "g.rw", False), ("ALTER TABLE lone SET UNLOGGED", "g.rw", True),
    ("CREATE TABLE zz (a int)", "g.dropped", False), (f"{NEW}; CREATE INDEX ON lone (a)", "g.ddl_log", False),
])
def test_only_those_that_fire_count(snap, sql, table, listed):
    assert (table in _locks(sql, snap)) == listed


def test_the_tags_and_drops_are_those_of_postgres(admin_dsn):
    notice = "CREATE FUNCTION public.evf() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN RAISE NOTICE 'EV % %', tg_event, tg_tag; END$$;"
    dsn = _database(admin_dsn, "event_tags", notice + "".join(
        f"CREATE EVENT TRIGGER z_{e} ON {e} EXECUTE FUNCTION public.evf();" for e in ("ddl_command_start", "ddl_command_end", "sql_drop")))
    scripts = [s.strip() for line in OTHER.splitlines() for s in line.split("; ")]
    for name in ("against_postgres", "view_writes"):
        scripts += (FIXTURES / f"{name}.txt").read_text(encoding="utf-8").splitlines()
    got: list[str] = []
    wrong, checked = [], 0
    with psycopg.connect(dsn, options="-c search_path=g") as conn:
        conn.add_notice_handler(lambda d: got.append(d.message_primary))
        for script in dict.fromkeys(scripts):
            if "COPY" in script or "CONCURRENTLY" in script or not (parsed := parse(script)).ok:
                continue
            try:
                for stmt in parsed.statements:
                    got.clear()
                    conn.execute(stmt.sql)
            except psycopg.Error:
                conn.rollback()
                continue
            conn.rollback()
            node = parse_sql(parsed.statements[-1].sql)[0].stmt
            if type(node).__name__ == "DoStmt":     # the statements inside fire them
                continue
            checked += 1
            fired = [m[3:].split(" ", 1) for m in got if m.startswith("EV ")]
            if {tag for _, tag in fired} != event_triggers.command_tags(node) or (
                    any(event == "sql_drop" for event, _ in fired) and not event_triggers.may_drop(node)):
                wrong.append((script, fired, event_triggers.command_tags(node)))
    _drop(admin_dsn, "event_tags")
    assert not wrong and checked > 500


def _with(snap, **changes):
    trigger = EventTrigger("e", "ddl_command_end", None, "O", "g.f", "plpgsql", "x")
    return dataclasses.replace(snap, event_triggers=[dataclasses.replace(trigger, **changes)])


def test_one_that_cannot_be_read_blocks_the_gate_and_one_of_an_extension_does_not(snap):
    body = "CREATE FUNCTION g.f() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN EXECUTE 'x'; END$$"
    unknown = analyze_script("CREATE INDEX ON lone (a)", _with(snap, function_definition=body), search_path=["g"])
    assert unchecked_statements(unknown) and "FUNCTION_LOCKS_UNKNOWN" in _codes(unknown.statements[0])
    for changes in ({"extension": "pgaudit"}, {"function_language": "c", "function_definition": None}):
        known = analyze_script("CREATE INDEX ON lone (a)", _with(snap, **changes), search_path=["g"])
        assert not unchecked_statements(known) and "EVENT_TRIGGER_EXTENSION" in _codes(known.statements[0])


def test_an_older_snapshot_says_so_once(snap):
    old = dataclasses.replace(snap, event_triggers=None)
    analysis = analyze_script("SELECT 1; CREATE INDEX ON lone (a); CREATE INDEX ON lone (b)", old, search_path=["g"])
    assert ["EVENT_TRIGGERS_NOT_CAPTURED" in _codes(sa) for sa in analysis.statements] == [False, True, False]


def test_a_secret_in_the_function_of_one_is_reported(snap):
    body = "CREATE FUNCTION x.f() RETURNS event_trigger LANGUAGE plpgsql AS $$BEGIN PERFORM dblink('postgresql://u:hunter2secret@h/d'); END$$"
    found = dataclasses.replace(_with(snap, function="x.f", function_definition=body), notes=[])
    scan_definitions(found)
    assert any("x.f" in n.message for n in found.notes)
