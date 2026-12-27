"""Tables with inheritance children (CREATE TABLE ... INHERITS): the locks, scans and durations against PostgreSQL 18."""

import dataclasses
import json

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import LockMode
from preflight.gate import check_gate
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import take_snapshot

pytestmark = pytest.mark.postgres

ROWS = "SELECT g, g, 'x' FROM generate_series(1, 3000) g"
SETUP = f"""
DROP SCHEMA IF EXISTS ih CASCADE; DROP SCHEMA IF EXISTS ih_other CASCADE;
CREATE SCHEMA ih; CREATE SCHEMA ih_other;
SET search_path = ih;
CREATE TABLE ref (k int PRIMARY KEY); INSERT INTO ref SELECT generate_series(1, 3000);
CREATE TABLE ref2 (k int PRIMARY KEY); INSERT INTO ref2 SELECT generate_series(1, 3000);
CREATE TABLE other (z int);
CREATE TABLE p (a int, b int, t text, nn int NOT NULL DEFAULT 1, CONSTRAINT p_ck CHECK (a > 0), CONSTRAINT p_ni CHECK (a > -1) NO INHERIT);
CREATE TABLE c1 (CONSTRAINT c1_pk PRIMARY KEY (a), CONSTRAINT c1_ref2 FOREIGN KEY (b) REFERENCES ref2) INHERITS (p);
CREATE TABLE c2 () INHERITS (p, other);
CREATE TABLE g1 () INHERITS (c1);
CREATE TABLE uses_c1 (a int CONSTRAINT uses_c1_fk REFERENCES c1);
INSERT INTO p {ROWS}; INSERT INTO c1 {ROWS}; INSERT INTO c2 {ROWS}; INSERT INTO g1 {ROWS};
CREATE INDEX c1_b ON c1 (b); CREATE INDEX c1_t ON c1 (t); CREATE INDEX p_t ON p (t); CREATE UNIQUE INDEX p_bnn ON p (b, nn);
ALTER TABLE p ADD CONSTRAINT p_nv CHECK (b > 0) NOT VALID;
ALTER TABLE p ADD CONSTRAINT p_fk FOREIGN KEY (b) REFERENCES ref;
ALTER TABLE p ADD CONSTRAINT p_fknv FOREIGN KEY (a) REFERENCES ref NOT VALID;
ALTER TABLE p ADD CONSTRAINT p_uq UNIQUE (a);
CREATE FUNCTION tf() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END';
CREATE TRIGGER tg BEFORE INSERT ON p FOR EACH ROW EXECUTE FUNCTION tf();
CREATE RULE ru AS ON DELETE TO p WHERE false DO ALSO NOTHING;

CREATE TABLE s (a int, b int); CREATE TABLE s1 () INHERITS (s); CREATE TABLE s2 () INHERITS (s1);
CREATE TABLE lone (a int CONSTRAINT lone_ref REFERENCES ref, b int); CREATE TABLE like_s (a int, b int);
CREATE TABLE rk (k int PRIMARY KEY); CREATE TABLE rk1 () INHERITS (rk); CREATE TABLE uses_rk (k int CONSTRAINT uses_rk_fk REFERENCES rk);
CREATE TABLE q (a int, b int CONSTRAINT q_ref REFERENCES ref, CONSTRAINT q_ck CHECK (a >= 0)) PARTITION BY RANGE (a);
CREATE TABLE q1 PARTITION OF q FOR VALUES FROM (0) TO (10); CREATE TABLE q2 PARTITION OF q FOR VALUES FROM (10) TO (20);
CREATE TABLE out (a int, b int); CREATE TABLE ih_other.away () INHERITS (out);
ANALYZE;
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield admin_dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA ih, ih_other CASCADE")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["ih"], measure_throughput=False)


def _real(dsn, sql):
    """(strongest lock per table, tables scanned) of the statement on PostgreSQL 18."""
    kinds = ["r", "p"] + (["i"] if sql.startswith("REINDEX") else [])       # REINDEX: the locks on the indexes matter too
    counts = "SELECT schemaname || '.' || relname, seq_scan FROM pg_stat_xact_user_tables"
    with psycopg.connect(dsn) as conn:
        conn.execute("SET search_path = ih")
        names = dict(conn.execute("SELECT c.oid, n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n "
                                  "ON n.oid = c.relnamespace WHERE n.nspname LIKE 'ih%%' AND c.relkind::text = ANY(%s)", (kinds,)).fetchall())
        before = dict(conn.execute(counts).fetchall())
        conn.execute(sql)
        scans = {t for t, n in conn.execute(counts) if n > before.get(t, 0)}
        locks = {}
        for oid, mode in conn.execute("SELECT relation, mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation IS NOT NULL"):
            level = next(m for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
            if oid in names:
                locks[names[oid]] = max(level, locks.get(names[oid], level))
        conn.rollback()
    return {t: m.label for t, m in locks.items()}, scans


def _one(sql, snap):
    return analyze_script(sql + ";", snap, search_path=["ih"]).statements[-1]


def _codes(sa):
    return {n.code for n in sa.locks.notes}


ALTER = [f"ALTER TABLE p {s}" for s in [
    "ADD COLUMN n int", "ADD COLUMN n float DEFAULT random()", "ADD COLUMN n int REFERENCES ref", "ADD COLUMN n int UNIQUE",
    "ADD COLUMN n int CHECK (n > 0)", "ADD COLUMN n int DEFAULT 1 REFERENCES ref", "ADD COLUMN n float DEFAULT random() UNIQUE",
    "ADD COLUMN n int GENERATED ALWAYS AS (a + 1) STORED",
    "DROP COLUMN b", "DROP COLUMN t", "DROP COLUMN a CASCADE", "ALTER b TYPE bigint", "ALTER a TYPE bigint", "ALTER t TYPE varchar",
    "ALTER t TYPE text COLLATE \"C\"", "ALTER b SET DEFAULT 1", "ALTER b DROP DEFAULT", "ALTER b SET NOT NULL", "ALTER nn DROP NOT NULL",
    "ALTER b SET STATISTICS 5", "ALTER t SET STORAGE EXTERNAL", "ALTER t SET COMPRESSION pglz", "ALTER b SET (n_distinct = 5)",
    "ALTER b RESET (n_distinct)", "ALTER nn DROP DEFAULT, ALTER nn ADD GENERATED ALWAYS AS IDENTITY",
    "ADD CHECK (b > 0)", "ADD CHECK (b > 0) NOT VALID", "ADD CHECK (b > 0) NO INHERIT", "ADD CHECK (b > 0) NOT ENFORCED",
    "ADD CONSTRAINT x NOT NULL b", "ADD CONSTRAINT x NOT NULL b NOT VALID", "ADD UNIQUE (b)", "ADD PRIMARY KEY (b)", "ADD PRIMARY KEY (b, nn)",
    "ADD CONSTRAINT x UNIQUE USING INDEX p_bnn", "ADD EXCLUDE USING btree (b WITH =)", "ADD FOREIGN KEY (b) REFERENCES ref2",
    "ADD FOREIGN KEY (b) REFERENCES ref2 NOT VALID", "VALIDATE CONSTRAINT p_nv", "VALIDATE CONSTRAINT p_fknv", "ALTER CONSTRAINT p_fk DEFERRABLE",
    "DROP CONSTRAINT p_ck", "DROP CONSTRAINT p_ni", "DROP CONSTRAINT p_fk", "DROP CONSTRAINT p_uq", "DROP CONSTRAINT p_nn_not_null",
    "RENAME COLUMN b TO bb", "RENAME CONSTRAINT p_ck TO p_ck2", "RENAME CONSTRAINT p_ni TO p_ni2", "RENAME CONSTRAINT p_uq TO p_uq2",
    "RENAME TO p2", "SET SCHEMA ih_other", "OWNER TO CURRENT_USER", "SET (fillfactor = 50)", "RESET (fillfactor)", "SET UNLOGGED", "SET LOGGED",
    "SET ACCESS METHOD heap", "SET TABLESPACE pg_default", "SET WITHOUT CLUSTER", "CLUSTER ON p_t", "REPLICA IDENTITY FULL",
    "ENABLE ROW LEVEL SECURITY", "FORCE ROW LEVEL SECURITY", "DISABLE TRIGGER tg", "ENABLE ALWAYS TRIGGER tg", "DISABLE TRIGGER ALL",
    "DISABLE RULE ru", "ENABLE REPLICA RULE ru",
    "ALTER b SET STATISTICS 5, OWNER TO CURRENT_USER", "ALTER b SET STATISTICS 5, SET UNLOGGED", "ALTER b SET NOT NULL, SET UNLOGGED",
    "SET (fillfactor = 50), VALIDATE CONSTRAINT p_nv", "ADD COLUMN n int, ADD UNIQUE (b)", "ADD UNIQUE (b), ADD CHECK (b > 0)",
]] + [f"ALTER TABLE ONLY p {s}" for s in [
    "ALTER b SET NOT NULL", "ALTER b SET STATISTICS 5", "ALTER b SET DEFAULT 1", "DROP COLUMN b", "DROP CONSTRAINT p_ck", "DROP CONSTRAINT p_ni",
    "ALTER nn DROP NOT NULL", "ADD UNIQUE (b)", "ADD FOREIGN KEY (b) REFERENCES ref2",
]]
OTHERS = [
    "ALTER TABLE c1 ADD COLUMN n int", "ALTER TABLE c2 ADD COLUMN n int", "ALTER TABLE s1 SET UNLOGGED", "ALTER TABLE other ADD COLUMN n int",
    "ALTER TABLE lone DROP COLUMN a", "ALTER TABLE rk DROP COLUMN k CASCADE", "ALTER TABLE lone ADD FOREIGN KEY (b) REFERENCES rk",
    "ALTER TABLE q DROP COLUMN b", "ALTER TABLE q ALTER b SET STATISTICS 5, OWNER TO CURRENT_USER", "ALTER TABLE q RENAME CONSTRAINT q_ck TO q_ck2",
    "ALTER TABLE s1 NO INHERIT s", "ALTER TABLE like_s INHERIT s",
    "TRUNCATE s", "TRUNCATE ONLY s", "TRUNCATE p CASCADE", "TRUNCATE rk CASCADE", "TRUNCATE rk, uses_rk", "TRUNCATE s2",
    "DROP TABLE p CASCADE", "DROP TABLE c1 CASCADE", "DROP TABLE s CASCADE", "DROP TABLE s2", "DROP TABLE rk CASCADE",
    "LOCK TABLE p", "LOCK TABLE ONLY p", "LOCK TABLE p IN SHARE MODE", "LOCK TABLE q", "LOCK TABLE ONLY q",
    "ANALYZE p", "ANALYZE ONLY p", "ANALYZE s2", "ANALYZE q",
    "CREATE INDEX ON p (a)", "CREATE TRIGGER x BEFORE UPDATE ON p FOR EACH ROW EXECUTE FUNCTION tf()", "REINDEX TABLE p",
    "CLUSTER p USING p_t", "COMMENT ON TABLE p IS 'x'", "GRANT SELECT ON p TO PUBLIC", "COPY p TO '/dev/null'",
    "CREATE TABLE n () INHERITS (s)", "CREATE TABLE n (k2 int REFERENCES rk) INHERITS (rk)", "CREATE TABLE n (k2 int REFERENCES ref) INHERITS (s)",
    "CREATE TABLE n AS SELECT * FROM p", "CREATE VIEW n AS SELECT * FROM p", "CREATE MATERIALIZED VIEW n AS SELECT * FROM p",
    "SELECT * FROM p", "SELECT * FROM ONLY p", "SELECT * FROM p FOR UPDATE", "SELECT * FROM lone JOIN s USING (a)",
    "UPDATE p SET t = 'y' WHERE a = 1", "UPDATE p SET b = 2, nn = 2 WHERE a = 1", "UPDATE ONLY p SET t = 'y'", "DELETE FROM s", "DELETE FROM p WHERE a = -1",
    "INSERT INTO s VALUES (1, 1)", "INSERT INTO s SELECT a, b FROM p",
    "INSERT INTO p (a, b) VALUES (1, 1) ON CONFLICT (a) DO UPDATE SET t = 'z'",
    "MERGE INTO s USING ref ON s.a = ref.k WHEN MATCHED THEN DELETE", "MERGE INTO s USING ref ON s.a = ref.k WHEN NOT MATCHED THEN INSERT VALUES (1, 1)",
]


@pytest.mark.parametrize("sql", ALTER + OTHERS)
def test_every_lock_is_listed_with_its_mode(db, snap, sql):
    real, _ = _real(db, sql)
    listed = _one(sql, snap).locks.tables
    certain = {k.table: k.mode for k in listed if not k.conditional}
    possible = {k.table: k.mode for k in listed if k.conditional}
    assert certain.items() <= real.items(), (sql, real, certain)
    assert real.items() <= {**possible, **certain}.items(), (sql, real, certain)


@pytest.mark.parametrize("sql", ALTER)
def test_a_child_counts_in_the_duration_when_postgresql_reads_it(db, snap, sql):
    _, scans = _real(db, sql)
    for child in ("ih.c1", "ih.c2", "ih.g1"):
        big = dataclasses.replace(snap, tables=[
            dataclasses.replace(t, size_bytes=8 << 30, total_size_bytes=8 << 30) if t.qualified == child else t for t in snap.tables])
        slow = _one(sql, big).locks.duration.seconds > 5
        assert slow == (child in scans), (sql, child, scans)


@pytest.mark.parametrize("sql,held,waits", [
    *[(q, t, True) for q in ("VACUUM p", "VACUUM FULL p", "VACUUM ANALYZE p") for t in ("p", "c1", "g1")],
    *[(q, t, t == "p") for q in ("VACUUM ONLY p", "CLUSTER p USING p_t", "REINDEX TABLE CONCURRENTLY p", "CREATE INDEX CONCURRENTLY ON p (b)") for t in ("p", "c1")],
    ("VACUUM q", "q1", True), ("VACUUM FULL q", "q2", True),
])
def test_commands_outside_a_transaction_wait_for_the_locks_they_list(db, snap, sql, held, waits):
    with psycopg.connect(db) as holder, psycopg.connect(db, autocommit=True) as conn:
        holder.execute(f"LOCK TABLE ONLY ih.{held} IN SHARE UPDATE EXCLUSIVE MODE")
        conn.execute("SET search_path = ih"); conn.execute("SET lock_timeout = '150ms'")
        if waits:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute(sql)
        elif "CONCURRENTLY" not in sql:      # those also wait for the holder's transaction to end
            conn.execute(sql)
        holder.rollback()
    assert (f"ih.{held}" in {k.table for k in _one(sql, snap).locks.tables}) == waits


@pytest.mark.parametrize("sql", ["ALTER TABLE p ADD COLUMN n int;", "TRUNCATE p CASCADE;", "ALTER TABLE p ALTER b SET NOT NULL;", "DROP TABLE p CASCADE;"])
@pytest.mark.parametrize("held", ["c1", "c2", "g1"])
def test_gate_sees_a_session_on_a_child(db, snap, sql, held):
    analysis = analyze_script(sql, snap, search_path=["ih"])
    with psycopg.connect(db) as holder, psycopg.connect(db) as conn:
        holder.execute(f"SELECT 1 FROM ih.{held} LIMIT 1")
        report = check_gate(conn, analysis, samples=1, lock_timeout_s=0)
        holder.rollback()
    assert report.verdict == "wait" and f"ih.{held}" in {b.table for b in report.blockers}


def test_the_size_of_the_children_is_added(snap):
    gib = {t.qualified: dataclasses.replace(t, size_bytes=1 << 30, total_size_bytes=2 << 30) for t in snap.tables}
    big = dataclasses.replace(snap, tables=list(gib.values()))
    one = _one("ALTER TABLE lone ADD CHECK (b > 0)", big).locks.duration.seconds
    assert _one("ALTER TABLE p ADD CHECK (b > 0)", big).locks.duration.seconds == pytest.approx(4 * one)
    assert _one("ALTER TABLE p ADD CHECK (b > 0) NO INHERIT", big).locks.duration.seconds == pytest.approx(one)
    lone = _one("ALTER TABLE lone ADD COLUMN n float DEFAULT random()", big).locks
    family = _one("ALTER TABLE p ADD COLUMN n float DEFAULT random()", big).locks
    assert family.duration.seconds == pytest.approx(4 * lone.duration.seconds)
    assert family.resources.disk_bytes == pytest.approx(4 * lone.resources.disk_bytes, rel=0.01)


def test_an_unknown_size_of_a_child_makes_the_duration_unknown(snap):
    odd = dataclasses.replace(snap, tables=[dataclasses.replace(t, size_bytes=None) if t.name == "g1" else t for t in snap.tables])
    assert _one("ALTER TABLE p ADD CHECK (b > 0)", odd).locks.duration.seconds is None
    assert _one("ALTER TABLE p ADD PRIMARY KEY (b)", odd).locks.duration.seconds is None
    assert _one("ALTER TABLE p ADD UNIQUE (b)", odd).locks.duration.seconds is not None


def test_a_child_outside_the_snapshot_is_listed_and_said(db, snap):
    for sql in ("ALTER TABLE out ADD COLUMN n int", "UPDATE out SET b = 1", "TRUNCATE out"):
        sa = _one(sql, snap)
        assert "ih_other.away" in {k.table for k in sa.locks.tables}
        assert "INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT" in _codes(sa)
    assert "INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT" not in _codes(_one("ALTER TABLE p ADD COLUMN n int", snap))


def test_inherit_and_no_inherit_earlier_in_the_script_count(snap):
    def tables(script):
        return {k.table for k in _one(script, snap).locks.tables}
    assert "ih.like_s" in tables("ALTER TABLE like_s INHERIT s; ALTER TABLE s ADD COLUMN n int")
    assert tables("ALTER TABLE s1 NO INHERIT s; ALTER TABLE s ADD COLUMN n int") == {"ih.s"}


def test_an_older_snapshot_still_names_the_children_it_knows(snap):
    data = json.loads(json.dumps(snap.to_dict()))
    for t in data["tables"]:
        assert t.pop("inheritance_children") is not None
    old = Snapshot.from_dict(data)
    assert {"ih.s", "ih.s1", "ih.s2"} == {k.table for k in _one("ALTER TABLE s ADD COLUMN n int", old).locks.tables}
