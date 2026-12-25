"""Verifying a foreign key (ADD FOREIGN KEY, VALIDATE CONSTRAINT): its duration, scans and locks on PostgreSQL 18."""

import dataclasses

import psycopg
import pytest

from preflight.analyzers import analyze_script
from preflight.metadata.snapshot import take_snapshot

SETUP = """
DROP SCHEMA IF EXISTS fkd CASCADE;
CREATE SCHEMA fkd;
CREATE TABLE fkd.p (k int PRIMARY KEY, pad text);
CREATE TABLE fkd.f (a int, b int);
CREATE TABLE fkd.few (a int);
CREATE TABLE fkd.pp (k int PRIMARY KEY) PARTITION BY RANGE (k);
CREATE TABLE fkd.pp1 PARTITION OF fkd.pp FOR VALUES FROM (0) TO (1000);
CREATE TABLE fkd.pp2 PARTITION OF fkd.pp FOR VALUES FROM (1000) TO (50000);
CREATE TABLE fkd.fp (a int, b int) PARTITION BY RANGE (b);
CREATE TABLE fkd.fp1 PARTITION OF fkd.fp FOR VALUES FROM (0) TO (10000);
CREATE TABLE fkd.fp2 PARTITION OF fkd.fp FOR VALUES FROM (10000) TO (50000);
INSERT INTO fkd.p SELECT g, repeat('x', 50) FROM generate_series(1, 20000) g;
INSERT INTO fkd.f SELECT g, g FROM generate_series(1, 20000) g;
INSERT INTO fkd.few VALUES (1), (2);
INSERT INTO fkd.pp SELECT generate_series(1, 20000);
INSERT INTO fkd.fp SELECT g, g FROM generate_series(1, 20000) g;
ALTER TABLE fkd.f ADD CONSTRAINT f_nv FOREIGN KEY (a) REFERENCES fkd.p NOT VALID;
ALTER TABLE fkd.f ADD CONSTRAINT f_nv_pp FOREIGN KEY (a) REFERENCES fkd.pp NOT VALID;
ALTER TABLE fkd.f ADD CONSTRAINT f_ok FOREIGN KEY (b) REFERENCES fkd.p;
ALTER TABLE fkd.f ADD CONSTRAINT f_check CHECK (a > 0) NOT VALID;
ALTER TABLE fkd.fp ADD CONSTRAINT fp_nv FOREIGN KEY (a) REFERENCES fkd.p NOT VALID;
ANALYZE fkd.p; ANALYZE fkd.f; ANALYZE fkd.few; ANALYZE fkd.pp; ANALYZE fkd.fp;
"""


@pytest.fixture(scope="module")
def snap(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["fkd"], measure_throughput=False)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA fkd CASCADE")


def _resized(snap, **sizes):
    """Tables with other row counts, 80 bytes a row."""
    return dataclasses.replace(snap, tables=[
        dataclasses.replace(t, reltuples=float(sizes[t.name]), relpages=sizes[t.name] // 100, size_bytes=sizes[t.name] * 80)
        if t.name in sizes else t for t in snap.tables])


def _verifies(duration) -> bool:
    return "FK doğrulaması" in duration.basis


@pytest.mark.postgres
@pytest.mark.parametrize(("sql", "scans"), [
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.p", {"f": 1, "p": 1}),
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.p NOT VALID", {}),
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.p NOT ENFORCED", {}),
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.p, ADD FOREIGN KEY (b) REFERENCES fkd.p", {"f": 2, "p": 2}),
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.p, ADD CHECK (b > 0)", {"f": 2, "p": 1}),
    ("f ADD FOREIGN KEY (a) REFERENCES fkd.pp", {"f": 1, "pp1": 1, "pp2": 1}),
    ("fp ADD FOREIGN KEY (a) REFERENCES fkd.p", {"fp1": 1, "fp2": 1, "p": 2}),     # once per partition
    ("few ADD FOREIGN KEY (a) REFERENCES fkd.p", {"few": 1}),                       # looked up in the index
    ("f ADD COLUMN z int REFERENCES fkd.p", {}),
    ("f ADD COLUMN z int DEFAULT 1 REFERENCES fkd.p", {"f": 1, "p": 1}),
    ("f VALIDATE CONSTRAINT f_nv", {"f": 1, "p": 1}),
    ("f VALIDATE CONSTRAINT f_nv_pp", {"f": 1, "pp1": 1, "pp2": 1}),
    ("fp VALIDATE CONSTRAINT fp_nv", {"fp1": 1, "fp2": 1, "p": 2}),
    ("f VALIDATE CONSTRAINT f_check", {"f": 1}),
])
def test_scans_and_locks_match_postgres18(admin_dsn, snap, sql, scans):
    sql = f"ALTER TABLE fkd.{sql}"
    count = "SELECT relname, seq_scan FROM pg_stat_xact_user_tables WHERE schemaname = 'fkd'"
    with psycopg.connect(admin_dsn) as conn:
        before = dict(conn.execute(count))
        conn.execute(sql)
        real = {n: s - before.get(n, 0) for n, s in conn.execute(count) if s - before.get(n, 0)}
        locked = {(f"fkd.{n}", m) for n, m in conn.execute(
            "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = pg_backend_pid() AND c.relkind IN ('r', 'p') AND l.mode <> 'AccessShareLock' "
            "AND c.relnamespace = 'fkd'::regnamespace")}
        conn.rollback()
    assert real == scans
    sa = analyze_script(sql + ";", snap).statements[0]
    d = sa.locks.duration
    assert (d.seconds > 0) == bool(scans)
    assert _verifies(d) == any(n.startswith("p") for n in scans) or "few" in scans
    if "few" in scans:
        assert "2 indeks araması" in d.basis and "eşleştirme" not in d.basis
    # the tool names the strongest lock on each table
    tool = {(t.table, t.mode.title().replace(" ", "") + "Lock") for t in sa.locks.tables}
    assert tool <= locked and {n for n, _ in tool} == {n for n, _ in locked}


@pytest.mark.postgres
def test_the_duration_covers_both_tables_and_matching_their_rows(snap):
    """Two tables of 10 million rows: 5.5 s, yellow, when only the referencing one was read."""
    big = _resized(snap, f=10_000_000, p=10_000_000)
    add = analyze_script("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p;", big).statements[0]
    scan = analyze_script("ALTER TABLE fkd.f VALIDATE CONSTRAINT f_check;", big).statements[0].locks.duration.seconds
    assert add.locks.duration.seconds > 5 * scan and add.risk.level.value == "red"
    # VALIDATE CONSTRAINT does the same work
    validate = analyze_script("ALTER TABLE fkd.f VALIDATE CONSTRAINT f_nv;", big).statements[0].locks.duration.seconds
    assert validate == pytest.approx(add.locks.duration.seconds)
    # a CHECK in the same statement is one more scan
    both = analyze_script("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p, ADD CHECK (b > 0);", big).statements[0]
    assert both.locks.duration.seconds == pytest.approx(add.locks.duration.seconds + scan)


@pytest.mark.postgres
def test_a_small_table_referencing_a_large_one_is_looked_up(snap):
    def seconds(rows):
        s = _resized(snap, few=rows, p=50_000_000)
        return analyze_script("ALTER TABLE fkd.few ADD FOREIGN KEY (a) REFERENCES fkd.p;", s).statements[0].locks.duration.seconds

    assert seconds(0) == 0 and seconds(1000) == pytest.approx(2, abs=0.1)
    assert seconds(10_000_000) > 60
    values = [seconds(n) for n in (0, 100, 10_000, 100_000, 1_000_000, 10_000_000)]
    assert values == sorted(values)


@pytest.mark.postgres
def test_each_partition_is_matched_with_the_whole_referenced_table(snap):
    parts = _resized(snap, fp1=5_000_000, fp2=5_000_000, fp=10_000_000, p=10_000_000)
    plain = _resized(snap, f=10_000_000, p=10_000_000)
    one = analyze_script("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p;", plain).statements[0].locks.duration.seconds
    two = analyze_script("ALTER TABLE fkd.fp ADD FOREIGN KEY (a) REFERENCES fkd.p;", parts).statements[0].locks.duration.seconds
    assert two == pytest.approx(1.5 * one, rel=0.05)


@pytest.mark.postgres
def test_validating_a_foreign_key_added_earlier_in_the_script(snap):
    big = _resized(snap, f=10_000_000, p=10_000_000)
    result = analyze_script("ALTER TABLE fkd.f ADD CONSTRAINT n FOREIGN KEY (a) REFERENCES fkd.p NOT VALID;\n"
                            "ALTER TABLE fkd.f VALIDATE CONSTRAINT n;", big)
    first, second = (s.locks for s in result.statements)
    assert first.duration.seconds == 0 and second.duration.seconds > 10
    assert {(t.table, t.mode) for t in second.tables} == {("fkd.f", "SHARE UPDATE EXCLUSIVE"), ("fkd.p", "ROW SHARE")}


@pytest.mark.postgres
@pytest.mark.parametrize(("sql", "code"), [
    ("ALTER TABLE fkd.f VALIDATE CONSTRAINT not_there;", "CONSTRAINT_NOT_IN_SNAPSHOT"),
    ("ALTER TABLE fkd.f VALIDATE CONSTRAINT f_check;", None),
    ("ALTER TABLE fkd.f ADD CONSTRAINT c2 CHECK (b > 0) NOT VALID; ALTER TABLE fkd.f VALIDATE CONSTRAINT c2;", None),
    ("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p;", "FK_VERIFICATION_NOT_ESTIMATED"),
])
def test_what_is_missing_is_said(snap, sql, code):
    if code == "FK_VERIFICATION_NOT_ESTIMATED":
        snap = dataclasses.replace(snap, tables=[t for t in snap.tables if t.name != "p"])
    sa = analyze_script(sql, snap).statements[-1]
    found = {n.code for n in sa.locks.notes} & {"CONSTRAINT_NOT_IN_SNAPSHOT", "FK_VERIFICATION_NOT_ESTIMATED"}
    assert found == ({code} if code else set())
    assert sa.locks.duration.seconds > 0


@pytest.mark.postgres
def test_foreign_keys_are_no_measure_of_the_scan_speed(snap):
    """Calibration reads past statements: one that verified a foreign key took far longer than a scan."""
    def flag(sql):
        return analyze_script(sql, snap).statements[0].locks.duration.verifies_foreign_key

    assert flag("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p;")
    assert flag("ALTER TABLE fkd.f VALIDATE CONSTRAINT f_ok;")      # valid by now: this is the run that did it
    assert not flag("ALTER TABLE fkd.f VALIDATE CONSTRAINT f_check;")
    assert not flag("ALTER TABLE fkd.f ADD FOREIGN KEY (a) REFERENCES fkd.p NOT VALID;")
