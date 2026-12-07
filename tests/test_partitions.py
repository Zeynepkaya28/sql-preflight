"""Partition operations: default partitions, DETACH CONCURRENTLY, indexes on partitioned tables."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import take_snapshot

pytestmark = pytest.mark.postgres

SETUP = """
CREATE SCHEMA part;
CREATE TABLE part.ev (id int, at date NOT NULL, kind text) PARTITION BY RANGE (at);
CREATE TABLE part.ev_2025 PARTITION OF part.ev FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE part.ev_2026 PARTITION OF part.ev FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
CREATE TABLE part.ev_def PARTITION OF part.ev DEFAULT;
INSERT INTO part.ev SELECT g, '2025-01-01'::date + (g % 700), 'k' || (g % 5) FROM generate_series(1, 5000) g;
CREATE TABLE part.lg (id int, at date NOT NULL) PARTITION BY RANGE (at);       -- no default partition
CREATE TABLE part.lg_2025 PARTITION OF part.lg FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE part.lg_2026 PARTITION OF part.lg FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
CREATE TABLE part.ev_2027 (id int, at date NOT NULL, kind text);
CREATE INDEX ev_2025_id ON part.ev_2025 (id);           -- CREATE INDEX ON part.ev (id) attaches this one
ANALYZE part.ev, part.lg;
"""
TEARDOWN = "DROP SCHEMA IF EXISTS part CASCADE;"


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(TEARDOWN)
        conn.execute(SETUP)
    yield admin_dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(TEARDOWN)


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["part"])


def _all_codes(result, index=1):
    sa = result.statements[index - 1]
    notes = [*sa.notes, *(sa.locks.notes if sa.locks else [])]
    findings = sa.migration.findings if sa.migration else []
    return {n.code for n in notes} | {f.code for f in findings}


def _locks(result, index=1):
    return {lock.table: lock.mode for lock in result.statements[index - 1].locks.tables}


def test_attach_locks_and_scans_the_default_partition(snap):
    result = analyze_script(
        "ALTER TABLE part.ev ATTACH PARTITION part.ev_2027 FOR VALUES FROM ('2027-01-01') TO ('2028-01-01');", snap)
    locks = _locks(result)
    # as seen in pg_locks on PostgreSQL 18.7
    assert locks["part.ev"] == "SHARE UPDATE EXCLUSIVE"
    assert locks["part.ev_2027"] == "ACCESS EXCLUSIVE" and locks["part.ev_def"] == "ACCESS EXCLUSIVE"
    assert "DEFAULT_PARTITION_SCAN" in _all_codes(result)


def test_create_partition_of_scans_the_default_partition(snap):
    result = analyze_script(
        "CREATE TABLE part.ev_2028 PARTITION OF part.ev FOR VALUES FROM ('2028-01-01') TO ('2029-01-01');", snap)
    assert _locks(result)["part.ev_def"] == "ACCESS EXCLUSIVE"
    assert "DEFAULT_PARTITION_SCAN" in _all_codes(result)
    plain = analyze_script(
        "CREATE TABLE part.lg_2027 PARTITION OF part.lg FOR VALUES FROM ('2027-01-01') TO ('2028-01-01');", snap)
    assert "DEFAULT_PARTITION_SCAN" not in _all_codes(plain)


def test_detach_concurrently_failures(snap):
    with_default = analyze_script("ALTER TABLE part.ev DETACH PARTITION part.ev_2025 CONCURRENTLY;", snap)
    assert "DETACH_CONCURRENTLY_DEFAULT" in _all_codes(with_default)
    in_tx = analyze_script("BEGIN;\nALTER TABLE part.lg DETACH PARTITION part.lg_2025 CONCURRENTLY;\nCOMMIT;", snap)
    assert "NOT_ALLOWED_IN_TRANSACTION" in _all_codes(in_tx, 2)
    fine = analyze_script("ALTER TABLE part.lg DETACH PARTITION part.lg_2025 CONCURRENTLY;", snap)
    assert not {"DETACH_CONCURRENTLY_DEFAULT", "NOT_ALLOWED_IN_TRANSACTION"} & _all_codes(fine)


def test_detach_does_not_suggest_concurrently_with_a_default_partition(snap):
    result = analyze_script("ALTER TABLE part.ev DETACH PARTITION part.ev_2025;", snap)
    finding = next(f for f in result.statements[0].migration.findings if f.code == "DETACH_BLOCKS")
    assert finding.alternative is None and "DEFAULT" in finding.message
    other = analyze_script("ALTER TABLE part.lg DETACH PARTITION part.lg_2025;", snap)
    finding = next(f for f in other.statements[0].migration.findings if f.code == "DETACH_BLOCKS")
    assert "CONCURRENTLY" in finding.alternative.steps[0]


def test_concurrent_index_on_partitioned_table_fails(snap):
    result = analyze_script("CREATE INDEX CONCURRENTLY ev_kind ON part.ev (kind);", snap)
    assert "CONCURRENT_INDEX_PARTITIONED" in _all_codes(result)


def test_index_on_partitioned_table_suggests_steps_that_work(db, snap):
    result = analyze_script("CREATE INDEX ev_kind ON part.ev (kind);", snap)
    finding = next(f for f in result.statements[0].migration.findings if f.code == "INDEX_NOT_CONCURRENT")
    steps = finding.alternative.steps
    assert steps[0] == "CREATE INDEX ev_kind ON ONLY part.ev (kind);"
    assert sum("CONCURRENTLY" in s for s in steps) == 3 and sum("ATTACH PARTITION" in s for s in steps) == 3
    # the suggested steps really work on PostgreSQL 18 and leave a valid partitioned index
    with psycopg.connect(db, autocommit=True) as conn:
        for step in steps:
            conn.execute(step)
        assert conn.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = 'part.ev_kind'::regclass").fetchone()[0]
        conn.execute("DROP INDEX part.ev_kind")


def test_on_only_index_is_not_flagged(snap):
    result = analyze_script("CREATE INDEX ev_kind ON ONLY part.ev (kind);", snap)
    assert "INDEX_NOT_CONCURRENT" not in _all_codes(result)


def test_partitioned_table_size_is_the_sum_of_its_leaves(snap):
    tables = {t.qualified: t for t in snap.tables}
    leaves = [tables[n] for n in ("part.ev_2025", "part.ev_2026", "part.ev_def")]
    assert tables["part.ev"].size_bytes == sum(t.size_bytes for t in leaves) > 0
    assert tables["part.ev"].total_size_bytes == sum(t.total_size_bytes for t in leaves)


def _pg_locks(dsn, sql):
    """Modes of the relation locks really taken by ``sql`` (in a transaction that is rolled back)."""
    with psycopg.connect(dsn) as conn:
        conn.execute(sql)
        rows = conn.execute("""
            SELECT n.nspname || '.' || c.relname, l.mode FROM pg_locks l
            JOIN pg_class c ON c.oid = l.relation JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE l.pid = pg_backend_pid() AND c.relkind IN ('r', 'p') AND n.nspname = 'part'
        """).fetchall()
        conn.rollback()
    out: dict[str, set[str]] = {}
    for rel, mode in rows:
        out.setdefault(rel, set()).add(mode)
    return out


@pytest.mark.parametrize("sql", [
    "ALTER TABLE part.ev ADD COLUMN extra int;",
    "TRUNCATE part.ev;",
])
def test_locks_reach_every_partition_unless_only(db, snap, sql):
    real = _pg_locks(db, sql)
    locks = _locks(analyze_script(sql, snap))
    for part in ("part.ev_2025", "part.ev_2026", "part.ev_def"):
        assert "AccessExclusiveLock" in real[part] and locks[part] == "ACCESS EXCLUSIVE", (sql, part)


def test_only_keeps_the_lock_on_the_parent(db, snap):
    sql = "ALTER TABLE ONLY part.ev ALTER COLUMN kind SET STATISTICS 200;"
    real = _pg_locks(db, sql)
    locks = _locks(analyze_script(sql, snap))
    assert "part.ev_2025" not in real and "part.ev_2025" not in locks
    assert "part.ev" in locks


@pytest.mark.parametrize("sql", [
    "CREATE INDEX ev_kind_all ON part.ev (kind);",
    "ALTER TABLE part.ev ALTER COLUMN kind SET STATISTICS 100;",
    "ALTER TABLE part.ev RENAME COLUMN kind TO kind2;",
])
def test_partition_locks_match_pg_locks(db, snap, sql):
    real = _pg_locks(db, sql)
    locks = _locks(analyze_script(sql, snap))
    for part in ("part.ev_2025", "part.ev_2026", "part.ev_def"):
        assert part in real and part in locks, (sql, part)


@pytest.mark.parametrize("sql", [
    "ALTER TABLE part.ev REPLICA IDENTITY FULL;",
    "ALTER TABLE part.ev OWNER TO CURRENT_USER;",
    "ALTER TABLE part.ev ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE part.ev ALTER COLUMN kind SET (n_distinct = 5);",
])
def test_parent_only_subcommands(db, snap, sql):
    real = _pg_locks(db, sql)
    locks = _locks(analyze_script(sql, snap))
    assert "part.ev_2025" not in real and "part.ev_2025" not in locks, sql


def test_an_existing_equivalent_partition_index_is_attached_not_built(db, snap):
    sql = "CREATE INDEX ev_id ON part.ev (id);"
    with psycopg.connect(db) as conn:        # PostgreSQL really attaches ev_2025_id
        conn.execute(sql)
        parent = conn.execute("""
            SELECT p.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
            JOIN pg_class p ON p.oid = i.inhparent WHERE c.relname = 'ev_2025_id'""").fetchone()
        conn.rollback()
    assert parent == ("ev_id",)
    sa = analyze_script(sql, snap).statements[0]
    assert "INDEX_ATTACHES_EXISTING" in {n.code for n in sa.locks.notes}
    full = analyze_script("CREATE INDEX ev_kind_x ON part.ev (kind);", snap).statements[0]
    assert "INDEX_ATTACHES_EXISTING" not in {n.code for n in full.locks.notes}
    assert sa.locks.duration.seconds < full.locks.duration.seconds
    # a different column order / a unique index is not equivalent: built in full
    for other in ("CREATE UNIQUE INDEX ev_u ON part.ev (id, at);", "CREATE INDEX ev_d ON part.ev (id DESC);"):
        assert "INDEX_ATTACHES_EXISTING" not in {n.code for n in analyze_script(other, snap).statements[0].locks.notes}


def test_create_index_on_only_is_instant(db, snap):
    sql = "CREATE INDEX ev_kind_only ON ONLY part.ev (kind);"
    real = _pg_locks(db, sql)
    sa = analyze_script(sql, snap).statements[0]
    assert "part.ev_2025" not in real and "part.ev_2025" not in _locks(analyze_script(sql, snap))
    assert sa.locks.duration.seconds == 0.0 and sa.locks.duration.work == "metadata"


def test_locked_partition_leaves_the_parent_size_unknown(db):
    locker = psycopg.connect(db)
    try:
        locker.execute("LOCK TABLE part.ev_2026 IN ACCESS EXCLUSIVE MODE")
        snap = take_snapshot(db, schemas=["part"], lock_timeout="200ms")
    finally:
        locker.rollback()
        locker.close()
    parent = next(t for t in snap.tables if t.qualified == "part.ev")
    assert parent.size_bytes is None and parent.total_size_bytes is None
    assert "part.ev" in next(n for n in snap.notes if n.code == "SIZE_UNKNOWN").message
    sa = analyze_script("ALTER TABLE part.ev ALTER COLUMN kind TYPE varchar(50);", snap).statements[0]
    assert sa.locks.duration.seconds is None
