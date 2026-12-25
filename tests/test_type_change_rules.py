"""ALTER COLUMN TYPE without a shadow: the rules know which type changes keep the rows.

The benchmark (benchmarks/RESULTS.md, M3 / M10 / M13) showed the rules predicting a rewrite for
numeric(15,2) -> numeric(16,2), varchar(n) -> varchar(m > n) and varchar -> text, which PostgreSQL 18
does without touching the table. Each case here is also run on PostgreSQL 18 and the rule's answer is
compared with the relfilenodes of the table and of the indexes on it."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.lock_catalog import type_change_keeps_rows
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import take_snapshot

# (snapshot type as format_type writes it, type as written in the migration, keeps the rows)
RULE_CASES = [
    ("character varying(10)", "varchar(20)", True),
    ("character varying(10)", "varchar(10)", True),
    ("character varying(10)", "varchar(5)", False),
    ("character varying(10)", "varchar", True),
    ("character varying(10)", "text", True),
    ("character varying", "text", True),
    ("character varying", "varchar(50)", False),
    ("text", "varchar", True),
    ("text", "varchar(50)", False),
    ("numeric(15,2)", "numeric(16, 2)", True),
    ("numeric(15,2)", "numeric(16, 3)", False),
    ("numeric(15,2)", "numeric(14, 2)", False),
    ("numeric(15,2)", "numeric", True),
    ("numeric", "numeric(20, 2)", False),
    ("numeric(10,0)", "numeric(12)", True),
    ("timestamp(3) without time zone", "timestamp(6)", True),
    ("timestamp(3) without time zone", "timestamp", True),
    ("timestamp(3) without time zone", "timestamp(1)", False),
    ("timestamp(3) without time zone", "timestamptz", False),
    ("timestamp(3) with time zone", "timestamptz(5)", True),
    ("time(2) without time zone", "time(5)", True),
    ("interval(2)", "interval (5)", True),
    ("interval(2)", "interval", True),
    ("interval day to second", "interval", False),
    ("bit varying(8)", "bit varying(16)", True),
    ("bit varying(8)", "varbit", True),
    ("character(5)", "char(10)", False),
    ("character(5)", "text", False),
    ("integer", "bigint", False),
    ("integer", "int4", True),
    ("text", "public.d_txt", False),
    ("character varying(20)", "varchar(30)[]", False),
    (None, "text", False),
]


@pytest.mark.parametrize(("old", "new", "keeps"), RULE_CASES)
def test_rule(old, new, keeps):
    assert type_change_keeps_rows(old, new) is keeps


SETUP = """
DROP SCHEMA IF EXISTS tc CASCADE;
CREATE SCHEMA tc;
CREATE TABLE tc.t (id int PRIMARY KEY, vc varchar(10), vu varchar, tx text, nm numeric(15,2), nu numeric,
                   ts timestamp(3), bv bit varying(8), ch char(5), i4 int);
INSERT INTO tc.t SELECT g, 'a', 'b', 'c', 1.5, 2, now(), B'101', 'x', g FROM generate_series(1, 100) g;
CREATE INDEX ON tc.t (vc); CREATE INDEX ON tc.t (nm); CREATE INDEX ON tc.t (tx); CREATE INDEX ON tc.t (ts);
ANALYZE tc.t;
"""

# The benchmark's three statements first, then the other side of each boundary. Statements that keep the rows
# but rebuild indexes or scan the table: tests/test_type_change_rebuilds.py.
STATEMENTS = [
    "ALTER TABLE tc.t ALTER COLUMN nm TYPE numeric(16,2)",
    "ALTER TABLE tc.t ALTER COLUMN vc TYPE varchar(200)",
    "ALTER TABLE tc.t ALTER COLUMN vc TYPE text",
    "ALTER TABLE tc.t ALTER COLUMN vu TYPE text",
    "ALTER TABLE tc.t ALTER COLUMN tx TYPE varchar",
    "ALTER TABLE tc.t ALTER COLUMN ts TYPE timestamp(6)",
    "ALTER TABLE tc.t ALTER COLUMN bv TYPE varbit",
    "ALTER TABLE tc.t ALTER COLUMN vc TYPE varchar(5)",
    "ALTER TABLE tc.t ALTER COLUMN nm TYPE numeric(16,3)",
    "ALTER TABLE tc.t ALTER COLUMN tx TYPE varchar(50)",
    "ALTER TABLE tc.t ALTER COLUMN nu TYPE numeric(20,2)",
    "ALTER TABLE tc.t ALTER COLUMN ch TYPE text",
    "ALTER TABLE tc.t ALTER COLUMN i4 TYPE bigint",
    "ALTER TABLE tc.t ALTER COLUMN vc TYPE varchar(20) USING upper(vc)",
]


@pytest.fixture(scope="module")
def tc(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["tc"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA tc CASCADE")


def _filenodes(conn) -> tuple:
    table = conn.execute("SELECT pg_relation_filenode('tc.t')").fetchone()[0]
    indexes = sorted(r[0] for r in conn.execute(
        "SELECT pg_relation_filenode(indexrelid) FROM pg_index WHERE indrelid = 'tc.t'::regclass"))
    return table, indexes


def _keeps_rows_on_pg18(dsn: str, sql: str) -> bool:
    """Run the statement in a transaction that is rolled back: True when neither the table nor
    any index got a new relfilenode."""
    with psycopg.connect(dsn) as conn:
        before = _filenodes(conn)
        conn.execute(sql)
        after = _filenodes(conn)
        conn.rollback()
    return before == after


@pytest.mark.postgres
@pytest.mark.parametrize("sql", STATEMENTS)
def test_rules_match_postgres18(admin_dsn, tc, sql):
    sa = analyze_script(sql + ";", tc).statements[0]
    assert sa.migration.work_source == "rules"
    keeps = _keeps_rows_on_pg18(admin_dsn, sql)
    codes = {n.code for n in sa.migration.findings}
    if keeps:
        assert sa.migration.work == "metadata", sa.migration.work
        assert "TYPE_CHANGE_REWRITE" not in codes
    else:
        assert sa.migration.work == "rewrite", sa.migration.work
        assert "TYPE_CHANGE_REWRITE" in codes


@pytest.mark.postgres
@pytest.mark.parametrize("earlier", [
    "ALTER TABLE tc.t ALTER COLUMN vc TYPE int USING length(vc)",     # retyped: the snapshot's varchar(10) is stale
    "ALTER TABLE tc.t RENAME COLUMN vc TO vc_old",                     # then ADD COLUMN vc below would be new
    "ALTER TABLE tc.t DROP COLUMN vc",
])
def test_earlier_column_change_falls_back_to_rewrite(tc, earlier):
    """Once the script changes the table's columns, the snapshot's types no longer describe them:
    varchar(10) -> varchar(30) is not claimed as a metadata change."""
    script = f"{earlier};\nALTER TABLE tc.t ADD COLUMN IF NOT EXISTS vc varchar(10);\n" \
             "ALTER TABLE tc.t ALTER COLUMN vc TYPE varchar(30);"
    last = analyze_script(script, tc).statements[-1]
    assert last.migration.work == "rewrite"
    assert "TYPE_CHANGE_REWRITE" in {n.code for n in last.migration.findings}


@pytest.mark.postgres
def test_without_earlier_change_the_same_statement_is_metadata(tc):
    last = analyze_script("ALTER TABLE tc.t ALTER COLUMN vc TYPE varchar(30);", tc).statements[-1]
    assert last.migration.work == "metadata"
