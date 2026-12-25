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
CREATE TABLE tr.d (v varchar(10) PRIMARY KEY);
CREATE TABLE tr.t (id int, c varchar(10) COLLATE "C", d varchar(10), ck varchar(10), nv varchar(10), bare varchar(10) COLLATE "C",
                   num numeric(10,2), "Mix" varchar(10) COLLATE "C", fk varchar(10) COLLATE "C" REFERENCES tr.p (k),
                   ic varchar(10) COLLATE "C", uq varchar(10) COLLATE "C" UNIQUE);
CREATE TABLE tr.fd (v varchar(10) REFERENCES tr.d (v));
INSERT INTO tr.p SELECT g::text FROM generate_series(1, 200) g;
INSERT INTO tr.d SELECT g::text FROM generate_series(1, 200) g;
INSERT INTO tr.fd SELECT g::text FROM generate_series(1, 200) g;
INSERT INTO tr.t SELECT g, g::text, g::text, 'a', 'a', 'x', 1, 'm', g::text, 'i', g::text FROM generate_series(1, 200) g;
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
CREATE INDEX ic_plain ON tr.t (ic);
ALTER TABLE tr.t ADD CONSTRAINT ic_check CHECK (ic <> 'zz');
ALTER TABLE tr.t ADD CONSTRAINT ic_check2 CHECK (ic <> 'yy');
ALTER TABLE tr.t ADD CONSTRAINT nv_check CHECK (nv <> 'zz') NOT VALID;
CREATE TABLE tr.part (id int, v varchar(10) COLLATE "C", n int, w varchar(10), u varchar(10)) PARTITION BY RANGE (id);
CREATE TABLE tr.part_1 PARTITION OF tr.part FOR VALUES FROM (0) TO (1000);
INSERT INTO tr.part SELECT g, g::text, g, g::text, g::text FROM generate_series(1, 200) g;
CREATE INDEX part_v ON tr.part (v);
CREATE INDEX part_w ON tr.part (id) INCLUDE (w);
CREATE INDEX part_1_u ON tr.part_1 (u);
CREATE INDEX part_1_local ON tr.part_1 (lower(v));
CREATE TABLE tr.pp (k int, v varchar(10), PRIMARY KEY (k, v)) PARTITION BY RANGE (k);
CREATE TABLE tr.pp_1 PARTITION OF tr.pp FOR VALUES FROM (0) TO (1000);
CREATE TABLE tr.fp (k int, v varchar(10), w varchar(10) REFERENCES tr.d (v), FOREIGN KEY (k, v) REFERENCES tr.pp (k, v)) PARTITION BY RANGE (k);
CREATE TABLE tr.fp_1 PARTITION OF tr.fp FOR VALUES FROM (0) TO (1000);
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
    # an index and CHECK constraints on one column
    "ALTER TABLE tr.t ALTER COLUMN ic TYPE text",
    'ALTER TABLE tr.t ALTER COLUMN ic TYPE text COLLATE "C"',
    "ALTER TABLE tr.t ALTER COLUMN ic TYPE text, ALTER COLUMN ck TYPE text",
    "ALTER TABLE tr.t ALTER COLUMN uq TYPE text",
    # both sides of a foreign key: not verified again, whether or not the key's index is rebuilt
    "ALTER TABLE tr.d ALTER COLUMN v TYPE text",
    "ALTER TABLE tr.fd ALTER COLUMN v TYPE text",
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


def _on_pg18(dsn: str, sql: str) -> tuple[str, set[str], int]:
    """The work PostgreSQL does, the indexes it rebuilds and the table scans beyond the one each index build
    makes (constraints verified again, on any table), in a transaction that is rolled back."""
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
        return "rewrite", set(), 0
    extra = sum(scans2.values()) - sum(scans.values()) - len(new)
    return ("index_build" if new else "scan" if extra else "metadata"), new, extra


def _names(sa) -> set[str]:
    found = [f.message for f in sa.migration.findings if f.code == "TYPE_CHANGE_INDEX_REBUILD"]
    known = ["c_plain", "c_second", "c_hash", "c_brin", "c_pattern", "c_lower", "c_where", "c_partial_key", "c_include",
             "only_id", "id_where", "d_plain", "d_lower", "num_plain", "mix_plain", "p_pkey", "d_pkey", "ic_plain",
             "t_uq_key", "bare_own", "part_v", "part_w", "part_1_u", "part_1_local"]
    listed = {w.strip(",") for m in found for w in m.split()}
    return {n for n in known if n in listed}


@pytest.mark.postgres
@pytest.mark.parametrize("sql", STATEMENTS)
def test_rules_match_postgres18(admin_dsn, tr, sql):
    work, rebuilt, extra = _on_pg18(admin_dsn, sql)
    sa = analyze_script(sql + ";", tr).statements[0]
    assert (sa.migration.work_source, sa.migration.work, sa.locks.duration.work) == ("rules", work, work)
    if work != "rewrite":
        assert _names(sa) == {PARENT.get(n, n) for n in rebuilt}
        assert ("TYPE_CHANGE_CHECK_SCAN" in {f.code for f in sa.migration.findings}) == (extra == 1)
        assert extra in (0, 1)      # one scan verifies all CHECK constraints; a foreign key would add its own
        assert ("CHECK" in sa.locks.duration.basis) == (work == "index_build" and extra == 1)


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
    "ALTER TABLE tr.part ALTER COLUMN n TYPE bigint", "ALTER TABLE tr.t ALTER COLUMN ic TYPE text",
    # the statements run one after the other in one shadow: each on columns of its own
    "ALTER TABLE tr.t ALTER COLUMN \"Mix\" TYPE text, ALTER COLUMN uq TYPE text"])
def test_the_shadow_measures_rebuilt_indexes(admin_dsn, tr, tr_shadow, sql):
    work, rebuilt, _ = _on_pg18(admin_dsn, sql)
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
    assert _on_pg18(admin_dsn, keep.steps[0]) == ("metadata", set(), 0)
    check = alternative("ALTER TABLE tr.t ALTER COLUMN ck TYPE text", "TYPE_CHANGE_CHECK_SCAN")
    assert len(check.steps) == 2
    assert _on_pg18(admin_dsn, check.steps[0]) == ("metadata", set(), 0)
    with psycopg.connect(admin_dsn) as conn:
        for step in check.steps:
            conn.execute(step)
        assert conn.execute("SELECT convalidated FROM pg_constraint WHERE conname = 'ck_check'").fetchone()[0]
        conn.rollback()


@pytest.mark.postgres
def test_an_index_with_its_own_collation_is_counted_only_without_the_shadow(admin_dsn, shadow_server, tr):
    """The cautious side: the rules do not tell which collation an index key was given. The shadow does."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute('CREATE INDEX bare_own ON tr.t (bare COLLATE "en_US.utf8")')
        try:
            sql = "ALTER TABLE tr.t ALTER COLUMN bare TYPE text"
            assert _on_pg18(admin_dsn, sql) == ("metadata", set(), 0)
            snap = take_snapshot(admin_dsn, schemas=["tr"], measure_throughput=False)
            assert analyze_script(sql + ";", snap).statements[0].migration.work == "index_build"
            # next to an index that is rebuilt: only that one is named and timed
            conn.execute("CREATE INDEX bare_plain ON tr.t (bare)")
            snap = take_snapshot(admin_dsn, schemas=["tr"], measure_throughput=False)
            rules = analyze_script(sql + ";", snap).statements[0]
            db = ShadowDatabase(shadow_server, snap).build()
            try:
                shadow = analyze_script(sql + ";", snap, ShadowExplainSource(db)).statements[0]
            finally:
                db.drop()
            assert _on_pg18(admin_dsn, sql)[1] == {"bare_plain"}
            assert "bare_own" in _names(rules) and "bare_own" not in _names(shadow)
            message = next(f.message for f in shadow.migration.findings if f.code == "TYPE_CHANGE_INDEX_REBUILD")
            assert "bare_plain" in message
            assert (len(rules.locks.duration.work_mb), len(shadow.locks.duration.work_mb)) == (2, 1)
        finally:
            conn.execute("DROP INDEX IF EXISTS tr.bare_plain")
            conn.execute("DROP INDEX tr.bare_own")


@pytest.mark.postgres
@pytest.mark.parametrize("sql", [
    "ALTER TABLE tr.p ALTER COLUMN k TYPE text", "ALTER TABLE tr.t ALTER COLUMN fk TYPE text",
    "ALTER TABLE tr.d ALTER COLUMN v TYPE text", "ALTER TABLE tr.fd ALTER COLUMN v TYPE text",
    "ALTER TABLE tr.fp ALTER COLUMN w TYPE text", "ALTER TABLE tr.fp ALTER COLUMN v TYPE text",
    "ALTER TABLE tr.pp ALTER COLUMN v TYPE text", "ALTER TABLE tr.t ALTER COLUMN c TYPE text"])
def test_the_other_table_of_a_foreign_key_is_locked_too(admin_dsn, tr, sql):
    with psycopg.connect(admin_dsn) as conn:
        conn.execute(sql)
        real = {n for n, in conn.execute(
            "SELECT DISTINCT 'tr.' || c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = pg_backend_pid() AND l.mode = 'AccessExclusiveLock' AND c.relkind IN ('r', 'p') "
            "AND c.relnamespace = 'tr'::regnamespace")}
        conn.rollback()
    sa = analyze_script(sql + ";", tr).statements[0]
    assert {t.table for t in sa.locks.tables if t.mode == "ACCESS EXCLUSIVE"} == real


@pytest.mark.postgres
def test_the_check_scan_is_added_to_the_index_builds(tr):
    def seconds(sql, constraints=True):
        tables = [dataclasses.replace(t, reltuples=1e8, relpages=1_000_000, size_bytes=8 * 2**30,
                                      constraints=t.constraints if constraints else [])
                  if t.name == "t" else t for t in tr.tables]
        return analyze_script(sql, dataclasses.replace(tr, tables=tables)).statements[0].locks.duration.seconds

    index = "ALTER TABLE tr.t ALTER COLUMN ic TYPE text;"
    scan = seconds("ALTER TABLE tr.t ALTER COLUMN ck TYPE text;")
    assert scan > 10
    assert seconds(index) == pytest.approx(seconds(index, constraints=False) + scan)
    # several columns with CHECK constraints: still one scan
    both = "ALTER TABLE tr.t ALTER COLUMN ic TYPE text, ALTER COLUMN ck TYPE text;"
    assert seconds(both) == pytest.approx(seconds(index))


@pytest.mark.postgres
@pytest.mark.parametrize(("sql", "index", "droppable"), [
    ('ALTER TABLE tr.t ALTER COLUMN d TYPE varchar(20) COLLATE "C"', "d_plain", True),
    ('ALTER TABLE tr.t ALTER COLUMN uq TYPE text COLLATE "POSIX"', "t_uq_key", False),
    ('ALTER TABLE tr.p ALTER COLUMN k TYPE text COLLATE "POSIX"', "p_pkey", False),
    ('ALTER TABLE tr.part ALTER COLUMN v TYPE text COLLATE "C"', "part_v", False),
])
def test_dropping_the_index_is_only_suggested_where_postgresql_allows_it(admin_dsn, tr, sql, index, droppable):
    sa = analyze_script(sql + ";", tr).statements[0]
    alt = next(f.alternative for f in sa.migration.findings if f.code == "TYPE_CHANGE_INDEX_REBUILD")
    assert ("DROP INDEX CONCURRENTLY" in alt.explanation) == droppable
    assert any("ADD COLUMN" in s for s in alt.steps) != droppable       # expand / contract instead
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        if droppable:
            definition = conn.execute("SELECT pg_get_indexdef(%s::regclass)", (f"tr.{index}",)).fetchone()[0]
            conn.execute(f"DROP INDEX CONCURRENTLY tr.{index}")
            conn.execute(definition)
        else:
            with pytest.raises(psycopg.Error):
                conn.execute(f"DROP INDEX CONCURRENTLY tr.{index}")


@pytest.mark.postgres
def test_an_index_the_replica_identity_or_a_foreign_key_needs_is_not_dropped(tr):
    def explanation(table, **index):
        tables = [dataclasses.replace(t, indexes=[dataclasses.replace(i, **index) for i in t.indexes])
                  if t.name == table else t for t in tr.tables]
        sql = f"ALTER TABLE tr.{table} ALTER COLUMN {'k' if table == 'p' else 'd'} TYPE text COLLATE \"POSIX\";"
        sa = analyze_script(sql, dataclasses.replace(tr, tables=tables)).statements[0]
        return next(f.alternative.explanation for f in sa.migration.findings if f.code == "TYPE_CHANGE_INDEX_REBUILD")

    assert "DROP INDEX CONCURRENTLY" in explanation("t")
    assert "DROP INDEX CONCURRENTLY" not in explanation("t", is_replica_identity=True)
    # a foreign key can point at a unique index that belongs to no constraint
    assert "DROP INDEX CONCURRENTLY" not in explanation("p", constraint=None, is_primary=False)


FK_SETUP = """
DROP SCHEMA IF EXISTS fkr CASCADE;
CREATE SCHEMA fkr;
CREATE TABLE fkr.p (k int PRIMARY KEY, v varchar(10) UNIQUE, o int);
CREATE TABLE fkr.f (a int CONSTRAINT f_a REFERENCES fkr.p, v varchar(10) CONSTRAINT f_v REFERENCES fkr.p (v), o int, nv int);
ALTER TABLE fkr.f ADD CONSTRAINT f_nv FOREIGN KEY (nv) REFERENCES fkr.p NOT VALID;
CREATE TABLE fkr.ne (a int, CONSTRAINT ne_a FOREIGN KEY (a) REFERENCES fkr.p NOT ENFORCED);
CREATE TABLE fkr.s (id int PRIMARY KEY, parent int CONSTRAINT s_parent REFERENCES fkr.s);
INSERT INTO fkr.p SELECT g, g::text, g FROM generate_series(1, 200) g;
INSERT INTO fkr.f SELECT g, g::text, g, g FROM generate_series(1, 200) g;
INSERT INTO fkr.ne SELECT g FROM generate_series(1, 200) g;
INSERT INTO fkr.s SELECT g, g FROM generate_series(1, 200) g;
ANALYZE fkr.p; ANALYZE fkr.f; ANALYZE fkr.ne; ANALYZE fkr.s;
"""


@pytest.fixture(scope="module")
def fkr(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(FK_SETUP)
    yield take_snapshot(admin_dsn, schemas=["fkr"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA fkr CASCADE")


@pytest.mark.postgres
@pytest.mark.parametrize(("table", "action", "verified"), [
    ("p", "ALTER k TYPE bigint", {"f_a"}),                  # f_nv is NOT VALID, ne_a NOT ENFORCED
    ("f", "ALTER a TYPE bigint", {"f_a"}),
    ("p", "ALTER o TYPE bigint", set()),
    ("f", "ALTER o TYPE bigint", set()),
    ("f", "ALTER nv TYPE bigint", set()),
    ("ne", "ALTER a TYPE bigint", set()),
    ("f", "ALTER v TYPE text", set()),                      # no rewrite
    ("f", "ALTER v TYPE text, ALTER o TYPE bigint", {"f_v"}),      # rewritten because of another column
    ("p", "ALTER v TYPE text, ALTER o TYPE bigint", {"f_v"}),
    ("f", "ALTER a TYPE bigint, ALTER v TYPE char(10)", {"f_a", "f_v"}),
    ("s", "ALTER id TYPE bigint", {"s_parent"}),
    ("s", "ALTER id TYPE bigint, ALTER parent TYPE bigint", {"s_parent"}),     # once
])
def test_a_rewrite_verifies_the_columns_foreign_keys_again(admin_dsn, fkr, table, action, verified):
    sql = f"ALTER TABLE fkr.{table} {action}"
    count = "SELECT sum(seq_scan) FROM pg_stat_xact_user_tables WHERE schemaname = 'fkr'"
    files = "SELECT relname, relfilenode FROM pg_class WHERE relnamespace = 'fkr'::regnamespace"
    with psycopg.connect(admin_dsn) as conn:
        before, old = conn.execute(count).fetchone()[0] or 0, set(conn.execute(files))
        conn.execute(sql)
        scans, new = conn.execute(count).fetchone()[0] or 0, set(conn.execute(files))
        conn.rollback()
    # one scan writes the table, one builds each index; each foreign key reads its two tables
    assert scans - before - len(new - old) == 2 * len(verified)
    sa = analyze_script(sql + ";", fkr).statements[0]
    notes = [n.message for n in sa.locks.notes if n.code == "FK_VERIFIED_AGAIN"]
    assert {n for n in ("f_a", "f_v", "f_nv", "ne_a", "s_parent") if any(n in m.replace(",", " ").replace(".", " ").split()
                                                                       for m in notes)} == verified


@pytest.mark.postgres
def test_the_duration_includes_the_foreign_keys_other_table(fkr):
    """A small table referenced by a large one: the large one decides how long the lock is held."""
    def analyze(**f):
        tables = [dataclasses.replace(t, reltuples=1e8, relpages=1_000_000, size_bytes=8 * 2**30, **f)
                  if t.name == "f" else t for t in fkr.tables]
        return analyze_script("ALTER TABLE fkr.p ALTER k TYPE bigint;", dataclasses.replace(fkr, tables=tables)).statements[0]

    sa = analyze()
    assert sa.locks.duration.seconds > 8 * 1024 / 150 and sa.risk.level.value == "red"
    alone = dataclasses.replace(fkr, foreign_keys=[])
    assert analyze_script("ALTER TABLE fkr.p ALTER k TYPE bigint;", alone).statements[0].locks.duration.seconds < 1
    # a referencing table that is not in the snapshot is said to be missing, not silently left out
    without = dataclasses.replace(fkr, tables=[t for t in fkr.tables if t.name != "f"])
    notes = analyze_script("ALTER TABLE fkr.p ALTER k TYPE bigint;", without).statements[0].locks.notes
    assert "FK_VERIFICATION_NOT_ESTIMATED" in {n.code for n in notes}


@pytest.mark.parametrize(("old", "new", "same"), [
    (None, None, True), (None, '"default"', True), (None, '"C"', False),
    ('pg_catalog."C"', None, False), ('pg_catalog."C"', '"C"', True), ('pg_catalog."C"', '"pg_catalog"."C"', True),
    ('pg_catalog."en-x-icu"', '"en-x-icu"', True), ('pg_catalog."C"', '"POSIX"', False),
    ('app.tr_ci', '"app"."tr_ci"', True), ('app.tr_ci', '"tr_ci"', False),      # which schema: not known
    ('"a.b"."c""d"', '"a.b"."c""d"', True),
])
def test_same_collation(old, new, same):
    assert _same_collation(old, new) is same
