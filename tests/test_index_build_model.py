"""Index build duration: a table scan plus the work on the indexed values, not the table's size alone.

On PostgreSQL 18 with StackSample (benchmarks/RESULTS.md, index builds), one 1.2 GB table took 0.44 s for a
B-tree on two integers, 1.6 s for one on the title and 72.6 s for a GIN full-text index on the body; the
table-size formula gave all of them the same figure."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.lock_catalog import HASH_DUPLICATE_SECONDS, INDEX_TUPLE_OVERHEAD, Throughput
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import take_snapshot

pytestmark = pytest.mark.postgres
FAST = Throughput(scan_mb_per_s=1000, index_key_mb_per_s=50, gin_mb_per_s=20, index_build_mb_per_s=100, source="test")


@pytest.fixture(scope="module")
def ib(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS ib CASCADE")
        conn.execute("CREATE SCHEMA ib")
        conn.execute("CREATE TABLE ib.posts (id int NOT NULL, score int, title text, body text)")
        conn.execute("INSERT INTO ib.posts SELECT g, g % 50, 'title ' || g, repeat(md5(g::text), 20) "
                     "FROM generate_series(1, 50000) g")
        conn.execute("CREATE INDEX posts_score ON ib.posts (score)")
        conn.execute("VACUUM ANALYZE ib.posts")
    yield take_snapshot(admin_dsn, schemas=["ib"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA ib CASCADE")


def _d(snap, sql, throughput=FAST):
    return analyze_script(sql, snap, throughput=throughput).statements[0].locks.duration


def _width(snap, column):
    t = snap.table("posts", "ib")
    return next(s.avg_width for s in t.stats if s.attname == column)


def test_a_narrow_key_is_cheaper_than_a_wide_one(ib):
    narrow = _d(ib, "CREATE INDEX x ON ib.posts (score);")
    wide = _d(ib, "CREATE INDEX x ON ib.posts (body);")
    assert wide.seconds > 3 * narrow.seconds        # the table-size formula gave both the same
    t = ib.table("posts", "ib")
    rows, table_mb = t.reltuples, t.size_bytes / 1024 / 1024
    entries = rows * (_width(ib, "body") + INDEX_TUPLE_OVERHEAD) / 1024 / 1024
    assert wide.seconds == pytest.approx(table_mb / 1000 + entries / 50)
    assert wide.work_mb == (("index_key_mb_per_s", pytest.approx(entries)),)
    assert "btree" in wide.basis and "(test)" in wide.basis


def test_gin_uses_its_own_speed(ib):
    d = _d(ib, "CREATE INDEX x ON ib.posts USING gin (to_tsvector('english', body));")
    (key, mb), = d.work_mb
    rows = ib.table("posts", "ib").reltuples
    assert key == "gin_mb_per_s" and mb == pytest.approx(rows * _width(ib, "body") * 2 / 1024 / 1024)
    assert "gin" in d.basis


def test_an_expression_counts_the_columns_it_reads(ib):
    expr = _d(ib, "CREATE INDEX x ON ib.posts (md5(body));")
    plain = _d(ib, "CREATE INDEX x ON ib.posts (body);")
    assert expr.seconds == pytest.approx(plain.seconds)     # on the safe side: body's width, not md5's


def test_other_methods_keep_the_table_size_and_say_so(ib):
    d = _d(ib, "CREATE INDEX x ON ib.posts USING hash (id);")       # unique: no duplicate cost to speak of
    table_mb = ib.table("posts", "ib").size_bytes / 1024 / 1024
    assert d.seconds == pytest.approx(table_mb / 100, rel=0.01)
    assert "B-tree" in d.basis and "hash" in d.basis


def test_a_hash_index_on_repeated_values_costs_their_square(ib):
    # 50 values of 1,000 rows: 50 * 1000^2 * HASH_DUPLICATE_SECONDS on top of the table-size figure
    unique = _d(ib, "CREATE INDEX x ON ib.posts USING hash (id);")
    repeated = _d(ib, "CREATE INDEX x ON ib.posts USING hash (score);")
    assert repeated.seconds - unique.seconds == pytest.approx(50 * 1000 ** 2 * HASH_DUPLICATE_SECONDS, rel=0.15)
    assert "equal keys" in repeated.basis or "eşit anahtarlar" in repeated.basis


@pytest.fixture(scope="module")
def hz(admin_dsn):
    # the NYC taxi trips (benchmarks/RESULTS.md): a hash index on a column where one value fills almost every row
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS hz CASCADE")
        conn.execute("CREATE SCHEMA hz")
        conn.execute("CREATE TABLE hz.t AS SELECT g AS u, (CASE WHEN g % 50 = 0 THEN g % 7 ELSE 1 END) AS k "
                     "FROM generate_series(1, 300000) g")
        conn.execute("VACUUM ANALYZE hz.t")
    yield take_snapshot(admin_dsn, schemas=["hz"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA hz CASCADE")


def test_a_hash_index_on_one_common_value_is_far_slower(admin_dsn, hz):
    def build(col):
        with psycopg.connect(admin_dsn) as conn:
            start = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            conn.execute(f"CREATE INDEX ON hz.t USING hash ({col})")
            took = (conn.execute("SELECT clock_timestamp()").fetchone()[0] - start).total_seconds()
            conn.rollback()
        return took
    real_common, real_unique = build("k"), build("u")
    assert real_common > 3 * real_unique                     # the square, measured
    common = _d(hz, "CREATE INDEX x ON hz.t USING hash (k);")
    unique = _d(hz, "CREATE INDEX x ON hz.t USING hash (u);")
    # ~294k rows of one value: ~17 s of duplicate cost, where the table-size figure alone is a fraction of a second
    assert common.seconds > 50 * unique.seconds
    assert common.seconds > real_common


def test_constraints_and_reindex_build_btree_entries(ib):
    pk = _d(ib, "ALTER TABLE ib.posts ADD PRIMARY KEY (id);")
    assert [k for k, _ in pk.work_mb] == ["index_key_mb_per_s"]
    one = _d(ib, "REINDEX INDEX ib.posts_score;")
    table = _d(ib, "REINDEX TABLE ib.posts;")
    assert [k for k, _ in one.work_mb] == ["index_key_mb_per_s"]
    assert table.seconds == pytest.approx(one.seconds)      # the table has one index


def test_an_old_index_build_speed_alone_is_pointed_out(ib):
    old = Throughput(index_build_mb_per_s=300, source=".preflight.toml [throughput]")
    d = _d(ib, "CREATE INDEX x ON ib.posts (title);", old)
    assert "index_key_mb_per_s" in d.basis and d.default_speed


def test_brin_is_a_table_scan(ib):
    # sharing the "other methods" speed with hash made the calibrated hash figure 9x too low on the flight delays
    d = _d(ib, "CREATE INDEX x ON ib.posts USING brin (id);")
    table_mb = ib.table("posts", "ib").size_bytes / 1024 / 1024
    assert d.seconds == pytest.approx(table_mb / 1000)
    assert d.work_mb == (("scan_mb_per_s", pytest.approx(table_mb)),)
    assert "brin" in d.basis and "B-tree" not in d.basis
