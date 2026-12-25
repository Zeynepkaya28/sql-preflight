"""ATTACH / DETACH PARTITION, CREATE TABLE ... PARTITION OF, DROP TABLE of a partition and ALTER CONSTRAINT ... ENFORCED:
the locks, scans and durations against PostgreSQL 18."""

import dataclasses
import threading
import time

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import LockMode
from preflight.gate import check_gate
from preflight.metadata.snapshot import take_snapshot
from preflight.shadow import ShadowDatabase, ShadowExplainSource

pytestmark = pytest.mark.postgres

ROWS = "SELECT 100000 + g, g FROM generate_series(1, 5000) g"
SETUP = f"""
DROP SCHEMA IF EXISTS po CASCADE;
CREATE SCHEMA po;
SET search_path = po;
CREATE TABLE ref (k int PRIMARY KEY); INSERT INTO ref SELECT generate_series(1, 5000);
CREATE TABLE rp (k int PRIMARY KEY) PARTITION BY RANGE (k);
CREATE TABLE rp1 PARTITION OF rp FOR VALUES FROM (0) TO (2500); CREATE TABLE rp2 PARTITION OF rp FOR VALUES FROM (2500) TO (9000);
INSERT INTO rp SELECT generate_series(1, 5000);

CREATE TABLE plain (a int, b int) PARTITION BY RANGE (a);
CREATE TABLE plain1 PARTITION OF plain FOR VALUES FROM (0) TO (10);
CREATE TABLE def (a int, b int) PARTITION BY RANGE (a);
CREATE TABLE def1 PARTITION OF def FOR VALUES FROM (0) TO (10); CREATE TABLE def_d PARTITION OF def DEFAULT;
CREATE TABLE deep (a int, b int) PARTITION BY RANGE (a);
CREATE TABLE deep_d PARTITION OF deep DEFAULT PARTITION BY RANGE (a);
CREATE TABLE deep_d1 PARTITION OF deep_d FOR VALUES FROM (900000) TO (990000);
CREATE TABLE deep1 PARTITION OF deep FOR VALUES FROM (0) TO (10) PARTITION BY RANGE (a);
CREATE TABLE deep11 PARTITION OF deep1 FOR VALUES FROM (0) TO (5);
CREATE TABLE ix (a int, b int) PARTITION BY RANGE (a); CREATE INDEX ix_b ON ix (b); CREATE INDEX ix_expr ON ix ((b + 1));
CREATE TABLE fk (a int, b int CONSTRAINT fk_ref REFERENCES ref) PARTITION BY RANGE (a);
CREATE TABLE fk1 PARTITION OF fk FOR VALUES FROM (0) TO (10); CREATE TABLE fk_d PARTITION OF fk DEFAULT;
CREATE TABLE fkp (a int, b int CONSTRAINT fkp_rp REFERENCES rp) PARTITION BY RANGE (a);
CREATE TABLE fkp1 PARTITION OF fkp FOR VALUES FROM (0) TO (10);
CREATE TABLE fkn (a int, b int CONSTRAINT fkn_ref REFERENCES ref NOT ENFORCED) PARTITION BY RANGE (a);
CREATE TABLE top (a int, b int CONSTRAINT top_ref REFERENCES ref) PARTITION BY RANGE (a);
CREATE TABLE mid PARTITION OF top FOR VALUES FROM (0) TO (1000000) PARTITION BY RANGE (a);
CREATE TABLE pk (a int PRIMARY KEY, b int) PARTITION BY RANGE (a); CREATE TABLE pk1 PARTITION OF pk FOR VALUES FROM (0) TO (10);
CREATE TABLE uses (a int CONSTRAINT uses_pk REFERENCES pk);
CREATE TABLE usesp (a int CONSTRAINT usesp_pk REFERENCES pk) PARTITION BY RANGE (a);
CREATE TABLE usesp1 PARTITION OF usesp FOR VALUES FROM (0) TO (10);
CREATE TABLE self (a int PRIMARY KEY, b int CONSTRAINT self_self REFERENCES self) PARTITION BY RANGE (a);
CREATE TABLE self1 PARTITION OF self FOR VALUES FROM (0) TO (10);

CREATE TABLE child (a int, b int); INSERT INTO child {ROWS};
CREATE TABLE child_ck (a int, b int); INSERT INTO child_ck {ROWS};
ALTER TABLE child_ck ADD CHECK (a IS NOT NULL AND a >= 100000 AND a < 200000);
CREATE TABLE child_ix (a int, b int); INSERT INTO child_ix {ROWS}; CREATE INDEX child_ix_b ON child_ix (b);
CREATE TABLE child_fk (a int, b int REFERENCES ref); INSERT INTO child_fk {ROWS};
CREATE TABLE child_nv (a int, b int); INSERT INTO child_nv {ROWS}; ALTER TABLE child_nv ADD FOREIGN KEY (b) REFERENCES ref NOT VALID;
CREATE TABLE child_dc (a int, b int REFERENCES ref ON DELETE CASCADE); INSERT INTO child_dc {ROWS};
CREATE TABLE child_pk (a int PRIMARY KEY, b int); INSERT INTO child_pk {ROWS};
CREATE TABLE child_self (a int PRIMARY KEY, b int); INSERT INTO child_self SELECT 100000 + g, 100000 + g FROM generate_series(1, 5000) g;
CREATE TABLE child_nn (a int NOT NULL, b int); INSERT INTO child_nn {ROWS};
CREATE TABLE sub (a int, b int) PARTITION BY RANGE (a);
CREATE TABLE sub1 PARTITION OF sub FOR VALUES FROM (100000) TO (102000); CREATE TABLE sub2 PARTITION OF sub FOR VALUES FROM (102000) TO (200000);
INSERT INTO sub {ROWS};
CREATE TABLE empty_parent (a int, b int) PARTITION BY RANGE (a);

CREATE TABLE ne (b int CONSTRAINT ne_ref REFERENCES ref NOT ENFORCED); INSERT INTO ne SELECT generate_series(1, 5000);
CREATE TABLE nep (b int CONSTRAINT nep_rp REFERENCES rp NOT ENFORCED); INSERT INTO nep SELECT generate_series(1, 5000);
CREATE TABLE ok (b int CONSTRAINT ok_ref REFERENCES ref); INSERT INTO ok SELECT generate_series(1, 5000);
CREATE TABLE okp (b int CONSTRAINT okp_rp REFERENCES rp);
CREATE TABLE inh (a int); CREATE TABLE heir (a int);
ANALYZE;
"""
BOUND = "FOR VALUES FROM (100000) TO (200000)"


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield admin_dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA po CASCADE")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["po"], measure_throughput=False)


def _real(dsn, sql):
    """(strongest lock per table, scans per table) of the statement on PostgreSQL 18; tables it only reads left out."""
    counts = "SELECT schemaname || '.' || relname, seq_scan FROM pg_stat_xact_user_tables"
    with psycopg.connect(dsn) as conn:
        conn.execute("SET search_path = po")
        before = dict(conn.execute(counts).fetchall())
        known = {r[0] for r in conn.execute("SELECT oid FROM pg_class")}
        conn.execute(sql)
        scans = {t: n - before.get(t, 0) for t, n in conn.execute(counts) if n > before.get(t, 0)}
        locks = {}
        for oid, table, mode in conn.execute(
                "SELECT c.oid, n.nspname || '.' || c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE l.pid = pg_backend_pid() AND c.relkind IN ('r', 'p') "
                "AND n.nspname = 'po'"):
            level = next(m for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
            if oid in known and level > LockMode.ACCESS_SHARE:
                locks[table] = max(level, locks.get(table, level))
        conn.rollback()
    return {t: m.label for t, m in locks.items()}, scans


def _one(sql, snap, source=None):
    return analyze_script(sql + ";", snap, source, search_path=["po"]).statements[-1]


def _locks(sa):
    return {lock.table: lock.mode for lock in sa.locks.tables if not lock.conditional}


def _codes(sa):
    return {n.code for n in sa.locks.notes} | {f.code for f in sa.migration.findings}


ATTACH = [f"ALTER TABLE {p} ATTACH PARTITION {c} {BOUND}" for p, c in [
    ("plain", "child"), ("plain", "child_ck"), ("def", "child"), ("deep", "child"), ("plain", "sub"), ("ix", "child"),
    ("ix", "child_ix"), ("ix", "sub"), ("fk", "child"), ("fk", "child_fk"), ("fk", "child_nv"), ("fk", "child_dc"), ("fk", "sub"),
    ("fkp", "child"), ("fkn", "child"), ("mid", "child"), ("pk", "child_pk"), ("pk", "child_nn"), ("self", "child_self")]]
OTHERS = [
    "ALTER TABLE empty_parent ATTACH PARTITION child DEFAULT", "ALTER TABLE plain ATTACH PARTITION child DEFAULT",
    "ALTER TABLE plain DETACH PARTITION plain1", "ALTER TABLE def DETACH PARTITION def1", "ALTER TABLE def DETACH PARTITION def_d",
    "ALTER TABLE deep DETACH PARTITION deep1", "ALTER TABLE fk DETACH PARTITION fk1", "ALTER TABLE fkp DETACH PARTITION fkp1",
    "ALTER TABLE pk DETACH PARTITION pk1", "ALTER TABLE self DETACH PARTITION self1",
    *(f"CREATE TABLE n1 PARTITION OF {p} {BOUND}" for p in ("plain", "def", "deep", "fk", "fkp", "mid", "pk")),
    "DROP TABLE plain1", "DROP TABLE def1", "DROP TABLE def_d", "DROP TABLE fk1", "DROP TABLE deep11", "DROP TABLE pk1 CASCADE",
    "ALTER TABLE ne ALTER CONSTRAINT ne_ref ENFORCED", "ALTER TABLE nep ALTER CONSTRAINT nep_rp ENFORCED",
    "ALTER TABLE ok ALTER CONSTRAINT ok_ref ENFORCED", "ALTER TABLE ok ALTER CONSTRAINT ok_ref NOT ENFORCED",
    "ALTER TABLE okp ALTER CONSTRAINT okp_rp NOT ENFORCED", "ALTER TABLE fk ALTER CONSTRAINT fk_ref NOT ENFORCED",
    "ALTER TABLE ne ALTER CONSTRAINT ne_ref NOT ENFORCED", "ALTER TABLE ok ALTER CONSTRAINT ok_ref DEFERRABLE",
    "ALTER TABLE ok DROP CONSTRAINT ok_ref", "ALTER TABLE okp DROP CONSTRAINT okp_rp",
    "ALTER TABLE heir INHERIT inh",
]


@pytest.mark.parametrize("sql", ATTACH + OTHERS)
def test_every_lock_is_listed_with_its_mode(db, snap, sql):
    real, _ = _real(db, sql)
    predicted = _locks(_one(sql, snap))
    if sql.startswith("DROP"):      # the dropped tables' own rows in pg_class are gone, so pg_locks cannot name them
        dropped = {t for t in predicted if t not in real}
        assert dropped <= {f"po.{sql.split()[2]}"}, (sql, real, predicted)
        predicted = {t: m for t, m in predicted.items() if t not in dropped}
    assert predicted == real, sql


@pytest.mark.parametrize("sql", ATTACH + OTHERS)
def test_a_statement_that_scans_is_never_called_instant(db, snap, sql):
    _, scans = _real(db, sql)
    scans = {t: n for t, n in scans.items() if t != "po.n1"}
    d = _one(sql, snap).locks.duration
    if scans:
        assert d.work in ("scan", "index_build") and d.verifies_foreign_key, (sql, scans)
    elif "child_ck" not in sql and "pk DETACH" not in sql:
        assert d.work == "metadata", (sql, d)


@pytest.mark.parametrize(("table", "mode", "parent", "partition"), [
    ("plain1", "ACCESS SHARE", "plain", "plain1"), ("fkp1", "ACCESS SHARE", "fkp", "fkp1"),
    ("rp1", "ROW EXCLUSIVE", "fkp", "fkp1"), ("uses", "ACCESS SHARE", "pk", "pk1")])
def test_detach_concurrently_waits_for_the_locks_it_lists(db, snap, table, mode, parent, partition):
    """It cannot run in a transaction, so pg_locks is read while it waits for another session."""
    sql = f"ALTER TABLE po.{parent} DETACH PARTITION po.{partition} CONCURRENTLY"
    predicted = _locks(_one(sql, snap))
    with psycopg.connect(db) as holder, psycopg.connect(db, autocommit=True) as worker, psycopg.connect(db, autocommit=True) as watch:
        holder.execute(f"LOCK TABLE po.{table} IN {mode} MODE")
        worker.execute("SET statement_timeout = '20s'")
        thread = threading.Thread(target=worker.execute, args=(sql,))
        thread.start()
        try:
            waiting = []
            for _ in range(100):
                waiting = watch.execute("SELECT relation::regclass::text, mode FROM pg_locks WHERE pid = %s AND NOT granted "
                                        "AND locktype = 'relation'", (worker.info.backend_pid,)).fetchall()
                if waiting:
                    break
                time.sleep(0.05)
        finally:
            holder.rollback()
            thread.join()
            watch.execute(f"ALTER TABLE po.{parent} ATTACH PARTITION po.{partition} FOR VALUES FROM (0) TO (10)")
    assert [w[0] for w in waiting] == [f"po.{table}"]
    assert predicted[f"po.{table}"].replace(" ", "") + "LOCK" == waiting[0][1].upper()


@pytest.mark.parametrize("sql", [
    f"ALTER TABLE po.plain ATTACH PARTITION child {BOUND}", "ALTER TABLE po.plain DETACH PARTITION plain1",
    "ALTER TABLE po.plain DETACH PARTITION plain1 CONCURRENTLY"])
def test_gate_sees_a_session_on_a_partition_named_without_its_schema(db, snap, sql):
    table = "child" if "child" in sql else "plain1"
    with psycopg.connect(db) as holder, psycopg.connect(db, autocommit=True) as conn:
        holder.execute(f"SELECT * FROM po.{table} LIMIT 1")
        report = check_gate(conn, analyze_script(sql + ";", snap, search_path=["po"]), samples=1, lock_timeout_s=0)
        holder.rollback()
    assert report.verdict == "wait"
    assert [b.table for b in report.blockers] == [f"po.{table}"]


# ----------------------------------------------------------------- durations

GB = 2**30


def _resized(snap, **sizes):
    return dataclasses.replace(snap, tables=[
        dataclasses.replace(t, reltuples=sizes[t.name] / 80, relpages=sizes[t.name] // 8192, size_bytes=sizes[t.name],
                            total_size_bytes=sizes[t.name]) if t.name in sizes else t for t in snap.tables])


def _seconds(sql, snap):
    return _one(sql, snap).locks.duration.seconds


def test_attach_is_timed_on_the_partition_not_on_the_parent(snap):
    sql = f"ALTER TABLE plain ATTACH PARTITION child {BOUND}"
    large = _one(sql, _resized(snap, child=8 * GB, plain=0))
    assert large.locks.duration.seconds == pytest.approx(8192 / 150, rel=0.01) and large.risk.level.value == "red"
    assert _seconds(sql, _resized(snap, child=8192, plain=8 * GB, plain1=8 * GB)) < 0.01


def test_attach_adds_the_default_partition_the_missing_indexes_and_the_foreign_keys(snap):
    big = _resized(snap, child=GB, child_ix=GB, child_fk=GB, child_nv=GB, def_d=2 * GB, fk_d=0, ref=GB)
    scan = 1024 / 150
    assert _seconds(f"ALTER TABLE def ATTACH PARTITION child {BOUND}", big) == pytest.approx(3 * scan, rel=0.01)
    one, two = (_one(f"ALTER TABLE ix ATTACH PARTITION {c} {BOUND}", big) for c in ("child_ix", "child"))
    assert scan * 2 < one.locks.duration.seconds < two.locks.duration.seconds
    assert "ix_expr" in one.locks.duration.basis and "ix_b" not in one.locks.duration.basis
    assert {"ix_b", "ix_expr"} <= set(two.locks.duration.basis.replace(",", " ").replace("(", " ").replace(")", " ").split())
    own = _seconds(f"ALTER TABLE fk ATTACH PARTITION child_fk {BOUND}", big)
    assert own == pytest.approx(scan, rel=0.01)                     # its own valid foreign key is used
    for child in ("child", "child_nv"):                             # none, or one that was never verified
        assert _seconds(f"ALTER TABLE fk ATTACH PARTITION {child} {BOUND}", big) > 3 * scan


def test_attach_says_what_it_builds_and_verifies_and_how_to_do_it_before(snap):
    sa = _one(f"ALTER TABLE ix ATTACH PARTITION child_ix {BOUND}", snap)
    finding = next(f for f in sa.migration.findings if f.code == "ATTACH_BUILDS_INDEX")
    assert finding.alternative.steps == ["CREATE INDEX CONCURRENTLY ON po.child_ix USING btree (((b + 1)));"] \
        or finding.alternative.steps == ["CREATE INDEX CONCURRENTLY ON po.child_ix USING btree ((b + 1));"]
    assert "ATTACH_VERIFIES_FK" in _codes(_one(f"ALTER TABLE fk ATTACH PARTITION child {BOUND}", snap))
    assert "ATTACH_VERIFIES_FK" not in _codes(_one(f"ALTER TABLE fk ATTACH PARTITION child_fk {BOUND}", snap))
    assert "ATTACH_BUILDS_INDEX" not in _codes(_one(f"ALTER TABLE pk ATTACH PARTITION child_pk {BOUND}", snap))


def test_the_suggested_index_is_used_by_attach(db, snap):
    step = next(f for f in _one(f"ALTER TABLE ix ATTACH PARTITION child_ix {BOUND}", snap).migration.findings
                if f.code == "ATTACH_BUILDS_INDEX").alternative.steps[0]
    with psycopg.connect(db) as conn:
        count = "SELECT count(*) FROM pg_index WHERE indrelid = 'po.child_ix'::regclass"
        conn.execute(step.replace(" CONCURRENTLY", ""))
        before = conn.execute(count).fetchone()
        conn.execute(f"ALTER TABLE po.ix ATTACH PARTITION po.child_ix {BOUND}")
        assert conn.execute(count).fetchone() == before
        conn.rollback()


def test_create_and_detach_count_the_tables_they_read(snap):
    big = _resized(snap, def_d=2 * GB, uses=GB, usesp1=0, pk1=GB)
    assert _seconds(f"CREATE TABLE n1 PARTITION OF def {BOUND}", big) == pytest.approx(2048 / 150, rel=0.01)
    assert _seconds("ALTER TABLE pk DETACH PARTITION pk1", big) > 1024 / 150    # is a row of the partition still referenced?
    assert _one("ALTER TABLE plain DETACH PARTITION plain1", big).locks.duration.work == "metadata"


def test_enforcing_a_foreign_key_verifies_it(snap):
    big = _resized(snap, ne=GB, ref=GB, ok=GB)
    sa = _one("ALTER TABLE ne ALTER CONSTRAINT ne_ref ENFORCED", big)
    assert sa.locks.duration.seconds == pytest.approx(_seconds("ALTER TABLE ok ADD FOREIGN KEY (b) REFERENCES ref", big), rel=0.01)
    assert sa.risk.level.value == "red"
    assert _one("ALTER TABLE ok ALTER CONSTRAINT ok_ref ENFORCED", big).locks.duration.seconds == 0
    assert "CONSTRAINT_NOT_IN_SNAPSHOT" in _codes(_one("ALTER TABLE ok ALTER CONSTRAINT nope ENFORCED", big))
    script = ("ALTER TABLE ok ADD CONSTRAINT late FOREIGN KEY (b) REFERENCES ref NOT ENFORCED; "
              "ALTER TABLE ok ALTER CONSTRAINT late ENFORCED")
    assert _seconds(script, big) == pytest.approx(sa.locks.duration.seconds, rel=0.01)


@pytest.mark.parametrize("name", ["ok_ref", "other"])
def test_a_constraint_added_again_under_its_old_name_is_verified(snap, name):
    big = _resized(snap, ok=GB, ref=GB)
    sa = _one(f"ALTER TABLE ok DROP CONSTRAINT ok_ref; ALTER TABLE ok ADD CONSTRAINT {name} FOREIGN KEY (b) REFERENCES ref "
              f"ON DELETE CASCADE NOT VALID; ALTER TABLE ok VALIDATE CONSTRAINT {name}", big)
    assert _locks(sa) == {"po.ok": "SHARE UPDATE EXCLUSIVE", "po.ref": "ROW SHARE"}
    assert sa.locks.duration.seconds > 2 * 1024 / 150
    check = _one("ALTER TABLE ok DROP CONSTRAINT ok_ref; ALTER TABLE ok ADD CONSTRAINT ok_ref CHECK (b > 0) NOT VALID; "
                 "ALTER TABLE ok VALIDATE CONSTRAINT ok_ref", big)
    assert _locks(check) == {"po.ok": "SHARE UPDATE EXCLUSIVE"}


@pytest.mark.parametrize(("create", "warned"), [
    ("CREATE TABLE np AS SELECT * FROM ref", True), ("SELECT * INTO np FROM ref", True),
    ("CREATE TABLE np (k int); INSERT INTO np SELECT k FROM ref", True), ("CREATE TABLE np (k int)", False)])
def test_a_referenced_table_the_script_filled_has_an_unknown_size(snap, create, warned):
    sa = _one(f"{create}; ALTER TABLE np ADD PRIMARY KEY (k); ALTER TABLE ok ADD FOREIGN KEY (b) REFERENCES np (k)", snap)
    assert ("FK_VERIFICATION_NOT_ESTIMATED" in _codes(sa)) is warned


@pytest.mark.parametrize(("script", "code", "seconds"), [
    (f"CREATE TABLE c2 AS SELECT * FROM child; ALTER TABLE plain ATTACH PARTITION c2 {BOUND}", "PARTITION_WORK_NOT_ESTIMATED", None),
    (f"CREATE TABLE c2 (a int, b int); ALTER TABLE plain ATTACH PARTITION c2 {BOUND}", None, 0),
    (f"ALTER TABLE plain ATTACH PARTITION elsewhere.c2 {BOUND}", "PARTITION_WORK_NOT_ESTIMATED", None),
    (f"CREATE TABLE p2 (a int, b int) PARTITION BY RANGE (a); ALTER TABLE p2 ATTACH PARTITION child {BOUND}",
     "PARTITION_PARENT_NOT_IN_SNAPSHOT", 1024 / 150)])
def test_unknown_sizes_are_said(snap, script, code, seconds):
    sa = _one(script, _resized(snap, child=GB))
    assert {c for c in _codes(sa) if c.startswith("PARTITION_")} == ({code} if code else set())
    assert sa.locks.duration.seconds == (seconds if seconds is None else pytest.approx(seconds, rel=0.01))


def test_the_shadow_knows_when_a_check_constraint_saves_the_scan(shadow_server, snap):
    shadow = ShadowDatabase(shadow_server, snap).build()
    try:
        source = ShadowExplainSource(shadow)
        big = _resized(snap, child=GB, child_ck=GB, def_d=GB)
        saved = analyze_script(f"ALTER TABLE po.plain ATTACH PARTITION po.child_ck {BOUND};", big, source).statements[0]
        assert saved.migration.work_source == "shadow", saved.notes
        assert saved.locks.duration.seconds == 0 and "ATTACH_SCAN" not in _codes(saved)
        read = analyze_script("ALTER TABLE po.def ATTACH PARTITION po.child FOR VALUES FROM (100000) TO (200000);", big, source).statements[0]
        assert read.migration.work_source == "shadow", read.notes
        assert read.locks.duration.seconds == pytest.approx(2 * 1024 / 150, rel=0.01)
        assert {"ATTACH_SCAN", "DEFAULT_PARTITION_SCAN"} <= _codes(read)
        built = analyze_script(f"ALTER TABLE po.ix ATTACH PARTITION po.child_ix {BOUND};", big, source).statements[0]
        assert built.locks.duration.work == "index_build" and "ATTACH_BUILDS_INDEX" in _codes(built), built.notes
    finally:
        shadow.drop()
