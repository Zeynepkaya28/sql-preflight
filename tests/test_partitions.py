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
