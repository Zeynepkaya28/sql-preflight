"""ALTER COLUMN TYPE that keeps the rows can still rebuild indexes and scan the table.

PostgreSQL rebuilds the column's indexes when its collation changes (also when the statement just leaves COLLATE
out), rebuilds expression and partial indexes on the column in any case, and verifies its CHECK constraints
again. Each statement runs on PostgreSQL 18; the rules and the shadow must name the same work and indexes."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.resolver import _same_collation
from preflight.metadata import take_snapshot
from preflight.shadow import ShadowDatabase, ShadowExplainSource

SETUP = """
DROP SCHEMA IF EXISTS tr CASCADE;
CREATE SCHEMA tr;
CREATE TABLE tr.p (k varchar(10) COLLATE "C" PRIMARY KEY);
CREATE TABLE tr.t (id int, c varchar(10) COLLATE "C", d varchar(10), ck varchar(10), nv varchar(10), bare varchar(10) COLLATE "C",
                   num numeric(10,2), "Mix" varchar(10) COLLATE "C", fk varchar(10) COLLATE "C" REFERENCES tr.p (k));
INSERT INTO tr.p SELECT g::text FROM generate_series(1, 200) g;
INSERT INTO tr.t SELECT g, g::text, g::text, 'a', 'a', 'x', 1, 'm', g::text FROM generate_series(1, 200) g;
CREATE INDEX c_plain ON tr.t (c);
CREATE INDEX c_second ON tr.t (id, c);
CREATE INDEX c_hash ON tr.t USING hash (c);
CREATE INDEX c_brin ON tr.t USING brin (c);
CREATE INDEX c_pattern ON tr.t (c text_pattern_ops);
CREATE INDEX c_lower ON tr.t (lower(c));
CREATE INDEX c_where ON tr.t (id) WHERE c > 'a';
CREATE INDEX c_partial_key ON tr.t (c) WHERE id > 5;
CREATE INDEX c_include ON tr.t (id) INCLUDE (c);
CREATE INDEX only_id ON tr.t (id);
CREATE INDEX id_where ON tr.t (id) WHERE id > 5;
CREATE INDEX d_plain ON tr.t (d);
CREATE INDEX d_lower ON tr.t (lower(d));
CREATE INDEX num_plain ON tr.t (num);
CREATE INDEX mix_plain ON tr.t ("Mix");
ALTER TABLE tr.t ADD CONSTRAINT ck_check CHECK (ck <> 'zz');
ALTER TABLE tr.t ADD CONSTRAINT nv_check CHECK (nv <> 'zz') NOT VALID;
CREATE TABLE tr.part (id int, v varchar(10) COLLATE "C", n int, w varchar(10), u varchar(10)) PARTITION BY RANGE (id);
CREATE TABLE tr.part_1 PARTITION OF tr.part FOR VALUES FROM (0) TO (1000);
INSERT INTO tr.part SELECT g, g::text, g, g::text, g::text FROM generate_series(1, 200) g;
CREATE INDEX part_v ON tr.part (v);
CREATE INDEX part_w ON tr.part (id) INCLUDE (w);
CREATE INDEX part_1_u ON tr.part_1 (u);
CREATE INDEX part_1_local ON tr.part_1 (lower(v));
ANALYZE tr.p; ANALYZE tr.t; ANALYZE tr.part;
"""
STATEMENTS = [
    "ALTER TABLE tr.t ALTER COLUMN c TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN c TYPE varchar(10)",
    'ALTER TABLE tr.t ALTER COLUMN c TYPE text COLLATE "C"',
    'ALTER TABLE tr.t ALTER COLUMN c TYPE text COLLATE pg_catalog."C"',
    'ALTER TABLE tr.t ALTER COLUMN c TYPE text COLLATE "POSIX"',
    "ALTER TABLE tr.t ALTER COLUMN d TYPE text",
    'ALTER TABLE tr.t ALTER COLUMN d TYPE text COLLATE "default"',
    'ALTER TABLE tr.t ALTER COLUMN d TYPE varchar(20) COLLATE "C"',
    "ALTER TABLE tr.t ALTER COLUMN bare TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN ck TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN nv TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN num TYPE numeric(12,2)",
    "ALTER TABLE tr.t ALTER COLUMN fk TYPE text",
    'ALTER TABLE tr.t ALTER COLUMN "Mix" TYPE text',
    "ALTER TABLE tr.p ALTER COLUMN k TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN c TYPE text, ALTER COLUMN d TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN c TYPE text, ALTER COLUMN id TYPE bigint",
    "ALTER TABLE tr.part ALTER COLUMN v TYPE text",
    'ALTER TABLE tr.part ALTER COLUMN v TYPE text COLLATE "C"',
    "ALTER TABLE tr.part ALTER COLUMN n TYPE bigint",
    "ALTER TABLE tr.part ALTER COLUMN w TYPE varchar(20)",
    "ALTER TABLE tr.part ALTER COLUMN u TYPE text",
]
# a partition's copy of the parent's index is reported under the parent's name
PARENT = {"part_1_v_idx": "part_v", "part_1_id_w_idx": "part_w"}


@pytest.fixture(scope="module")
def tr(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["tr"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA tr CASCADE")


def _on_pg18(dsn: str, sql: str) -> tuple[str, set[str]]:
    """The work PostgreSQL does and the indexes it rebuilds, in a transaction that is rolled back."""
    def state(conn):
        files = {n: (f, k) for n, f, k in conn.execute(
            "SELECT relname, relfilenode, relkind::text FROM pg_class WHERE relnamespace = 'tr'::regnamespace "
            "AND relkind IN ('r', 'i')")}
        scans = dict(conn.execute("SELECT relname, seq_scan FROM pg_stat_xact_user_tables WHERE schemaname = 'tr'"))
        return files, scans

    with psycopg.connect(dsn) as conn:
        files, scans = state(conn)
        conn.execute(sql)
        files2, scans2 = state(conn)
        conn.rollback()
    new = {n for n in files2 if files[n] != files2[n]}
    if any(files2[n][1] == "r" for n in new):
        return "rewrite", set()
    return ("index_build" if new else "scan" if scans2 != scans else "metadata"), new


def _names(sa) -> set[str]:
    found = [f.message for f in sa.migration.findings if f.code == "TYPE_CHANGE_INDEX_REBUILD"]
    known = ["c_plain", "c_second", "c_hash", "c_brin", "c_pattern", "c_lower", "c_where", "c_partial_key", "c_include",
             "only_id", "id_where", "d_plain", "d_lower", "num_plain", "mix_plain", "p_pkey", "part_v", "part_w", "part_1_u", "part_1_local"]
    listed = {w.strip(",") for m in found for w in m.split()}
    return {n for n in known if n in listed}


@pytest.mark.postgres
@pytest.mark.parametrize("sql", STATEMENTS)
def test_rules_match_postgres18(admin_dsn, tr, sql):
    work, rebuilt = _on_pg18(admin_dsn, sql)
    sa = analyze_script(sql + ";", tr).statements[0]
    assert (sa.migration.work_source, sa.migration.work, sa.locks.duration.work) == ("rules", work, work)
    if work != "rewrite":
        assert _names(sa) == {PARENT.get(n, n) for n in rebuilt}
        assert ("TYPE_CHANGE_CHECK_SCAN" in {f.code for f in sa.migration.findings}) == (work == "scan")


@pytest.fixture(scope="module")
def tr_shadow(shadow_server, tr):
    db = ShadowDatabase(shadow_server, tr).build()
    yield db
    db.drop()


@pytest.mark.postgres
@pytest.mark.parametrize("sql", [
    'ALTER TABLE tr.t ALTER COLUMN bare TYPE text', "ALTER TABLE tr.t ALTER COLUMN ck TYPE text",
    "ALTER TABLE tr.p ALTER COLUMN k TYPE text", "ALTER TABLE tr.t ALTER COLUMN d TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN c TYPE text", "ALTER TABLE tr.part ALTER COLUMN v TYPE text",
    "ALTER TABLE tr.part ALTER COLUMN n TYPE bigint"])
def test_the_shadow_measures_rebuilt_indexes(admin_dsn, tr, tr_shadow, sql):
    work, rebuilt = _on_pg18(admin_dsn, sql)
    sa = analyze_script(sql + ";", tr, ShadowExplainSource(tr_shadow)).statements[0]
    assert (sa.migration.work_source, sa.migration.work, sa.locks.duration.work) == ("shadow", work, work), sa.notes
    assert _names(sa) == {PARENT.get(n, n) for n in rebuilt}


@pytest.mark.postgres
def test_leaving_collate_out_is_a_long_lock_on_a_large_table(tr):
    """The case a review found: reported as an instant catalog change."""
    big = dataclasses.replace(tr, tables=[
        dataclasses.replace(t, reltuples=2e8, relpages=2_000_000, size_bytes=16 * 2**30, total_size_bytes=30 * 2**30)
        if t.name == "p" else t for t in tr.tables])
    sa = analyze_script("ALTER TABLE tr.p ALTER COLUMN k TYPE text;", big).statements[0]
    assert sa.locks.duration.seconds > 600 and sa.risk.level.value == "red"
    kept = analyze_script('ALTER TABLE tr.p ALTER COLUMN k TYPE text COLLATE "C";', big).statements[0]
    assert kept.migration.work == "metadata" and kept.locks.duration.seconds == 0
    # sorted in the default collation from now on, not byte by byte as before
    same = analyze_script('ALTER TABLE tr.p ALTER COLUMN k TYPE text COLLATE "POSIX";', big).statements[0]
    assert sa.locks.duration.seconds > 2 * same.locks.duration.seconds


@pytest.mark.postgres
def test_the_alternatives_are_lighter(admin_dsn, tr):
    def alternative(sql, code):
        sa = analyze_script(sql + ";", tr).statements[0]
        return next(f.alternative for f in sa.migration.findings if f.code == code)

    keep = alternative("ALTER TABLE tr.p ALTER COLUMN k TYPE text", "TYPE_CHANGE_INDEX_REBUILD")
    assert _on_pg18(admin_dsn, keep.steps[0]) == ("metadata", set())
    check = alternative("ALTER TABLE tr.t ALTER COLUMN ck TYPE text", "TYPE_CHANGE_CHECK_SCAN")
    assert len(check.steps) == 2
    assert _on_pg18(admin_dsn, check.steps[0]) == ("metadata", set())
    with psycopg.connect(admin_dsn) as conn:
        for step in check.steps:
            conn.execute(step)
        assert conn.execute("SELECT convalidated FROM pg_constraint WHERE conname = 'ck_check'").fetchone()[0]
        conn.rollback()


@pytest.mark.postgres
def test_an_index_with_its_own_collation_is_counted_although_postgresql_keeps_it(admin_dsn, tr):
    """The cautious side: the rules do not tell which collation an index key was given."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute('CREATE INDEX bare_own ON tr.t (bare COLLATE "en_US.utf8")')
        try:
            sql = "ALTER TABLE tr.t ALTER COLUMN bare TYPE text"
            assert _on_pg18(admin_dsn, sql) == ("metadata", set())
            snap = take_snapshot(admin_dsn, schemas=["tr"], measure_throughput=False)
            assert analyze_script(sql + ";", snap).statements[0].migration.work == "index_build"
        finally:
            conn.execute("DROP INDEX tr.bare_own")


@pytest.mark.parametrize(("old", "new", "same"), [
    (None, None, True), (None, '"default"', True), (None, '"C"', False),
    ('pg_catalog."C"', None, False), ('pg_catalog."C"', '"C"', True), ('pg_catalog."C"', '"pg_catalog"."C"', True),
    ('pg_catalog."en-x-icu"', '"en-x-icu"', True), ('pg_catalog."C"', '"POSIX"', False),
    ('app.tr_ci', '"app"."tr_ci"', True), ('app.tr_ci', '"tr_ci"', False),      # which schema: not known
    ('"a.b"."c""d"', '"a.b"."c""d"', True),
])
def test_same_collation(old, new, same):
    assert _same_collation(old, new) is same
