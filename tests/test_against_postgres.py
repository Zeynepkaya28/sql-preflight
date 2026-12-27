"""About 900 statements and short scripts, run on PostgreSQL 18 and compared with the report:

- a statement that PostgreSQL refuses is reported as one that fails, and no other statement is;
- every lock PostgreSQL takes on a table, view or sequence is in the report.

The schema is in fixtures/against_postgres.sql, the statements in fixtures/against_postgres.txt, one script per line. What the
report leaves out on purpose is listed here with the reason, and a line that no longer needs its entry fails too.
"""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import LockMode
from preflight.ci import run_ci
from preflight.config import Config
from preflight.gate import unchecked_statements
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

STATEMENTS = (FIXTURES / "against_postgres.txt").read_text(encoding="utf-8").splitlines()
RELATIONS = "SELECT c.oid, n.nspname || '.' || c.relname, c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace " \
            "WHERE n.nspname IN ('g', 'g2')"

DATA = "whether it fails depends on the rows"
UNKNOWN = "the name is not in the snapshot: the report says so and the gate does not let it pass"
MAYBE = "which of the joined tables a column of the view belongs to is not worked out: the report warns that the statement may fail"
VIEW = "writes through a view are reported as not determined"
NOT_REPORTED = {
    "CREATE UNIQUE INDEX ON p(t)": DATA,
    "UPDATE p SET id=999999 WHERE id=2999": DATA,
    "INSERT INTO p(id) VALUES(1) ON CONFLICT(u) DO UPDATE SET t='z'": DATA,
    "INSERT INTO lone DEFAULT VALUES": "NOT NULL is not checked against the values of an INSERT",
    "SELECT currval('s_id_seq')": "depends on the session",
    "CLUSTER p": "the snapshot does not say which index a table was clustered on",
    "CREATE TABLE z PARTITION OF q FOR VALUES FROM (50) TO (60)": "partition bounds are not compared",
    "ALTER TABLE lone OF comp": "the columns are not compared with the type",
    "ALTER TABLE lone ALTER a SET STORAGE EXTERNAL": "the storage a type allows is not checked",
    "CREATE POLICY pol ON p": "the snapshot has no list of policies",
    "ALTER PUBLICATION gpub ADD TABLE pubt": "the snapshot does not say how a table came into a publication",
    "CREATE VIEW z(x,y,k) AS SELECT * FROM lone": "the columns of a * are not counted",
    "CREATE TABLE z(a int REFERENCES z(a))": "a foreign key of a new table to itself is not checked",
    "CREATE EXTENSION plpgsql": "the snapshot leaves plpgsql out",
    "DROP VIEW vj; ALTER TABLE f ALTER y TYPE bigint; CREATE VIEW vj AS SELECT p.id,f.y FROM p JOIN f ON f.p_id=p.id; ALTER TABLE f ALTER y TYPE numeric": MAYBE,
    "INSERT INTO onev VALUES(1)": VIEW,
    "UPDATE vj SET y=1": VIEW,
    "INSERT INTO upv(nope) VALUES(1)": VIEW,
    **dict.fromkeys(["ALTER TABLE MixT ADD COLUMN z int", "CREATE TABLE z(LIKE nope)", "ALTER TABLE q DETACH PARTITION nope", "REINDEX INDEX nope",
                     "REFRESH MATERIALIZED VIEW nope", "SELECT * FROM nope", "SELECT nope(1)", "GRANT SELECT ON nope TO CURRENT_USER"], UNKNOWN),
}
# "Partition locks of plain queries and DML" in the README: which partitions remain after pruning is not worked out
PARTITIONS_NOT_LISTED = {
    "CREATE TABLE z AS SELECT * FROM q", "SELECT * FROM q", "SELECT * FROM q WHERE a=5", "INSERT INTO q VALUES (5,5)", "UPDATE q SET a=150 WHERE a=5",
    "DELETE FROM p WHERE id=1", "DELETE FROM q WHERE a=1", "MERGE INTO q USING f ON f.x=q.a WHEN MATCHED THEN DELETE",
}


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS against_postgres")
        conn.execute("CREATE DATABASE against_postgres")
    dsn = make_conninfo(admin_dsn, dbname="against_postgres")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"))
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE against_postgres WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2"], measure_throughput=False)


def _held(conn) -> set[tuple[int, str]]:
    return set(conn.execute("SELECT relation, mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation IS NOT NULL").fetchall())


def _run(dsn: str, script: str) -> tuple[int | None, str, dict[str, int]]:
    """(the index of the statement that fails, its error, the locks the last statement adds)."""
    with psycopg.connect(dsn, options="-c search_path=g") as conn:
        relations = {oid: (name, kind) for oid, name, kind in conn.execute(RELATIONS)}
        before: set[tuple[int, str]] = set()
        for i, stmt in enumerate(parse(script).statements):
            before = _held(conn) if i else set()
            try:
                if stmt.sql.startswith("COPY"):
                    with conn.cursor().copy(stmt.sql) as copy:
                        if "FROM STDIN" not in stmt.sql:
                            list(copy)
                else:
                    conn.execute(stmt.sql)
            except psycopg.Error as error:
                return i, str(error).splitlines()[0], {}
        locks: dict[str, int] = {}
        for oid, mode in _held(conn) - before:
            name, kind = relations.get(oid, ("", ""))
            if kind and kind in "rpvmfS":
                level = next(int(m) for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
                locks[name] = max(level, locks.get(name, 0))
        conn.rollback()
    return None, "", locks


def _errors(sa) -> list[str]:
    found = [n.code for part in (sa.locks, sa.impact) if part is not None for n in part.notes if n.severity.value == "error"]
    found += [n.code for n in sa.notes if n.severity.value == "error"]
    return found + [n.code for n in (sa.impact.notes if sa.impact is not None else []) if n.code in {"DROP_REFERENCED", "TRUNCATE_REFERENCED"}]


def _codes(sa) -> set[str]:
    return {n.code for n in sa.locks.notes}


@pytest.mark.parametrize("script", STATEMENTS, ids=range(1, len(STATEMENTS) + 1))
def test_the_report_and_postgres_agree(db, snap, script):
    failed, error, locks = _run(db, script)
    analysis = analyze_script(script, snap, search_path=["g"])
    reported = [_errors(sa) for sa in analysis.statements]
    before = reported if failed is None else reported[:failed]
    assert not any(before), f"PostgreSQL runs it: {before}"
    if failed is not None:
        assert bool(reported[failed]) != (script in NOT_REPORTED), f"{error}; reported: {reported[failed]}"
        if NOT_REPORTED.get(script) in {UNKNOWN, VIEW}:
            assert unchecked_statements(analysis)
        if NOT_REPORTED.get(script) == MAYBE:
            assert "COLUMN_MAY_BE_IN_USE" in _codes(analysis.statements[failed])
        return
    assert script not in NOT_REPORTED
    if unchecked_statements(analysis):
        return
    listed = {lock.table: lock.level for lock in analysis.statements[-1].locks.tables} if analysis.statements[-1].locks else {}
    missing = {name: level for name, level in locks.items() if listed.get(name, 0) < level}
    assert bool(missing) == (script in PARTITIONS_NOT_LISTED), missing


def test_every_exception_is_still_a_statement():
    assert set(NOT_REPORTED) | PARTITIONS_NOT_LISTED <= set(STATEMENTS)


def test_the_files_of_a_ci_run_share_what_the_script_did(tmp_path, snap):
    (tmp_path / "1.sql").write_text("CREATE TABLE g.fresh (id int PRIMARY KEY); ALTER TABLE g.lone ADD COLUMN later int;", encoding="utf-8")
    (tmp_path / "2.sql").write_text("CREATE TABLE g.child (id int REFERENCES g.fresh); ALTER TABLE g.lone ADD COLUMN later int;", encoding="utf-8")
    (tmp_path / "3.sql").write_text("DROP TABLE g.fresh; ALTER TABLE g.lone DROP COLUMN later;", encoding="utf-8")
    report = run_ci(["1.sql", "2.sql", "3.sql"], tmp_path, Config(), snap, None)
    assert [[_errors(sa) for sa in f.analysis.statements] for f in report.files] == [[[], []], [[], ["ALREADY_EXISTS"]], [["DEPENDENTS_EXIST"], []]]


@pytest.mark.parametrize("sql", ["DROP TABLE p CASCADE", "DROP TYPE en CASCADE", "ALTER TABLE p DROP COLUMN id CASCADE"])
def test_an_older_snapshot_does_not_know_what_a_cascade_drops(snap, sql):
    old = dataclasses.replace(snap, dependencies=None)
    analysis = analyze_script(sql, old, search_path=["g"])
    assert "DEPENDENTS_UNKNOWN" in _codes(analysis.statements[0]) and unchecked_statements(analysis)
    assert analysis.risk.level.value != "green"
    assert not unchecked_statements(analyze_script(sql, snap, search_path=["g"]))


def test_after_a_statement_with_an_unknown_effect_a_refusal_is_only_possible(snap):
    drop = "ALTER TABLE lone DROP COLUMN no_such_column"
    assert _errors(analyze_script(drop, snap, search_path=["g"]).statements[0]) == ["DOES_NOT_EXIST"]
    after = analyze_script(f"DO $$ BEGIN PERFORM 1; END $$; {drop}", snap, search_path=["g"]).statements[1]
    note = next(n for n in after.locks.notes if n.code == "DOES_NOT_EXIST")
    assert note.severity.value == "warning"


def test_what_a_cascade_drops_is_listed(snap):
    sa = analyze_script("DROP TABLE p CASCADE", snap, search_path=["g"]).statements[0]
    note = next(n for n in sa.locks.notes if n.code == "CASCADE_DROPS_DEPENDENTS")
    assert "g.vj" in note.message and "g.mv" in note.message
    assert any("f_fk" in reason for lock in sa.locks.tables for reason in lock.reasons)       # foreign keys: next to the lock on their table
