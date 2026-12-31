"""What refused_queries.py, refused_names.py and refused_bounds.py say, beyond the statements of test_against_postgres.py:
no false errors in the views PostgreSQL ships with, what an older snapshot changes, and when an error is only possible."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from pglast import parse_sql
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script
from preflight.analyzers.refused_queries import output
from preflight.analyzers.resolver import Resolver
from preflight.i18n import set_language
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import take_snapshot

SYSTEM = "n.nspname IN ('pg_catalog', 'information_schema')"


@pytest.fixture(scope="module")
def db(admin_dsn):
    """The schema of test_against_postgres.py, and in the schema sys a table for each system table and view."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS refused_queries")
        conn.execute("CREATE DATABASE refused_queries")
    dsn = make_conninfo(admin_dsn, dbname="refused_queries")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"))
        conn.execute("CREATE SCHEMA sys")
        tables = conn.execute(f"""
            SELECT c.relname, string_agg(quote_ident(a.attname) || ' ' || CASE WHEN t.typtype = 'p' OR t.typname = '_pg_statistic'
                                         THEN 'text' ELSE format_type(a.atttypid, a.atttypmod) END, ', ' ORDER BY a.attnum)
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE {SYSTEM} AND c.relkind IN ('r', 'v') AND a.attname NOT IN ('xmin', 'xmax', 'ctid') GROUP BY c.oid, c.relname""").fetchall()
        conn.execute("; ".join(f'CREATE TABLE sys."{name}" ({columns})' for name, columns in tables))
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE refused_queries WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2"], measure_throughput=False)


def _notes(script: str, snapshot, path: str = "g") -> list[tuple[str, str]]:
    """(code, severity) of what the last statement is told about names, types and bounds."""
    codes = {"DOES_NOT_EXIST", "ALREADY_EXISTS", "AMBIGUOUS_COLUMN", "COLUMN_COUNT", "NAMED_TWICE", "TYPE_MISMATCH", "INVALID_VALUE",
             "NOT_NULL_MISSING", "PARTITION_BOUND"}
    last = analyze_script(script, snapshot, search_path=[path]).statements[-1]
    return [(n.code, n.severity.value) for n in (last.locks.notes if last.locks is not None else []) if n.code in codes]


def test_the_views_postgres_ships_with_have_no_errors_and_the_right_columns(db):
    snapshot = take_snapshot(db, schemas=["sys"], measure_throughput=False)
    checked = 0
    with psycopg.connect(db) as conn:
        views = conn.execute(f"SELECT c.relname, pg_get_viewdef(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                             f"WHERE {SYSTEM} AND c.relkind = 'v'").fetchall()
        conn.execute("SET search_path = sys")
        for name, query in views:
            sql = f"CREATE VIEW sys.new_{name} AS " + query.replace("pg_catalog.", "sys.").replace("information_schema.", "sys.").rstrip(";")
            conn.execute("SAVEPOINT s")
            try:
                conn.execute(sql)
            except psycopg.Error:           # reads one of the columns that could not be copied
                conn.execute("ROLLBACK TO s")
                continue
            columns = [c for c, in conn.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 ORDER BY attnum", (f"sys.new_{name}",))]
            conn.execute("ROLLBACK TO s")
            assert _notes(sql, snapshot, "sys") == [], name
            assert [c for c, _ in output(parse_sql(sql)[0].stmt, Resolver(snapshot, ["sys"])) or ()] == columns, name
            checked += 1
    assert checked > 80


@pytest.mark.parametrize("sql, code", [
    ("SELECT id FROM nosuch_alias.p", "DOES_NOT_EXIST"),
    ("ALTER TABLE lone OWNER TO nosuch", "DOES_NOT_EXIST"),
    ("CREATE TABLE z(a nosuch)", "DOES_NOT_EXIST"),
    ("SELECT nosuch(1)", "DOES_NOT_EXIST"),
    ("CREATE TABLE z(a int) TABLESPACE nosuch", "DOES_NOT_EXIST"),
    ("CREATE POLICY pol ON p", "ALREADY_EXISTS"),
    ("SELECT nope FROM vw", "DOES_NOT_EXIST"),
    ('CREATE TABLE z(a text COLLATE "nosuch")', "DOES_NOT_EXIST"),
    ("DO LANGUAGE nosuch 'x'", "DOES_NOT_EXIST"),
    ("CREATE FOREIGN TABLE z(a int) SERVER nosuch", "DOES_NOT_EXIST"),
    ("CREATE SERVER z FOREIGN DATA WRAPPER nosuch", "DOES_NOT_EXIST"),
    ("DROP STATISTICS nosuch", "DOES_NOT_EXIST"),
    ("SELECT to_tsvector('nosuch', t) FROM p", "DOES_NOT_EXIST"),
])
def test_an_older_snapshot_without_the_names_reports_nothing_about_them(snap, sql, code):
    data = snap.to_dict()
    for name in ("roles", "tablespaces", "type_names", "other_functions", "policies", "own_operators", "own_arithmetic", "relation_names", "schema_names", "other_names"):
        data.pop(name, None)
    for view in data["views"]:
        view.pop("columns", None)
    assert _notes(sql, Snapshot.from_dict(data)) == []
    assert _notes(sql, snap) == ([(code, "error")] if code else [])


def test_an_operator_added_to_the_database_makes_a_mismatch_only_possible(snap):
    sql = "SELECT * FROM p WHERE t = 5"
    assert _notes(sql, snap) == [("TYPE_MISMATCH", "error")]
    for own in (True, None):
        assert _notes(sql, dataclasses.replace(snap, own_operators=own)) == [("TYPE_MISMATCH", "warning")]


def test_the_snapshot_notices_an_added_comparison(db):
    with psycopg.connect(db, autocommit=True) as conn:
        assert take_snapshot(db, schemas=["g"], measure_throughput=False).own_operators is False
        conn.execute("CREATE FUNCTION g.eq_ti(text, int) RETURNS bool LANGUAGE sql IMMUTABLE AS 'SELECT $1 = $2::text'")
        conn.execute("CREATE OPERATOR g.= (LEFTARG = text, RIGHTARG = int, FUNCTION = g.eq_ti)")
        try:
            assert take_snapshot(db, schemas=["g"], measure_throughput=False).own_operators is True
        finally:
            conn.execute("DROP FUNCTION g.eq_ti CASCADE")


def test_after_a_statement_with_an_unknown_effect_nothing_is_certain(snap):
    assert _notes("SELECT nope FROM p", snap) == [("DOES_NOT_EXIST", "error")]
    assert _notes("DO $$ BEGIN NULL; END $$; SELECT nope FROM p", snap) == [("DOES_NOT_EXIST", "warning")]


@pytest.mark.parametrize("bounds, overlap", [
    ("FROM ('2024-01-01 10:00') TO ('2024-01-01 12:00')", False),
    ("FROM ('2024-01-01 11:00') TO ('2024-01-01 12:01')", True),
    ("FROM ('2024-01-01 10:00+00') TO ('2024-01-01 12:30+00')", False),      # inside z1 only in some time zones
    ("FROM ('2023-06-01') TO ('2024-01-20')", True),
    ("FROM ('2024-02-01') TO ('2024-03-01')", False),
    ("FROM ('2024-01-31 23:00+00') TO ('2024-03-01')", False),
])
def test_timestamps_without_a_zone_overlap_only_when_they_do_in_every_time_zone(snap, bounds, overlap):
    script = ("CREATE TABLE z(a timestamptz) PARTITION BY RANGE (a);"
              "CREATE TABLE z1 PARTITION OF z FOR VALUES FROM ('2024-01-01 12:00') TO ('2024-02-01');"
              f"CREATE TABLE z2 PARTITION OF z FOR VALUES {bounds}")
    assert _notes(script, snap) == ([("PARTITION_BOUND", "error")] if overlap else [])


@pytest.mark.parametrize("sql, tr, en", [
    ("SELECT f.nope FROM p JOIN f ON f.p_id = p.id", "g.f üzerinde nope kolonu yok; ifade hata verir.", "g.f has no column nope; the statement fails."),
    ("INSERT INTO lone(b) VALUES (1)",
     "g.lone tablosunun a kolonu NOT NULL ve varsayılan değeri yok; INSERT ona değer vermiyor, ifade hata verir.",
     "g.lone: the column a is NOT NULL without a default, and the INSERT gives it no value; the statement fails."),
    ("UPDATE p SET e = 'z'", "'z', g.en tipinde bir değer değil (olanlar: a, b); ifade hata verir.",
     "'z' is not a value of the type g.en (there are: a, b); the statement fails."),
])
def test_the_messages(snap, sql, tr, en):
    try:
        for language, text in (("tr", tr), ("en", en)):
            set_language(language)
            notes = analyze_script(sql, snap, search_path=["g"]).statements[0].locks.notes
            assert text in [n.message for n in notes]
    finally:
        set_language("tr")
