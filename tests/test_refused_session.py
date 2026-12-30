"""What refused_session.py, refused_utility.py and constraint_names.py say, beyond the statements of test_against_postgres.py, which
runs every script inside a transaction that is already open: scripts with a BEGIN of their own, several files, older servers."""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from preflight.analyzers import analyze_script
from preflight.i18n import current, set_language
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

SCHEMA = """
    CREATE TABLE t (id int PRIMARY KEY, a int NOT NULL, b int CHECK (b > 0));
    CREATE TABLE child (id int REFERENCES t DEFERRABLE, other int REFERENCES t);
    INSERT INTO t SELECT g, g, g FROM generate_series(1, 5) g;
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS refused_session")
        conn.execute("CREATE DATABASE refused_session")
    dsn = make_conninfo(admin_dsn, dbname="refused_session")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(SCHEMA)
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE refused_session WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["public"], measure_throughput=False)


def _notes(script: str, snapshot, index: int = -1) -> list[tuple[str, str]]:
    sa = analyze_script(script, snapshot).statements[index]
    return [(n.code, n.severity.value) for n in (sa.locks.notes if sa.locks is not None else []) if n.severity.value in {"error", "warning"}]


def _first_error(dsn: str, script: str) -> int | None:
    """The index of the statement that PostgreSQL refuses when the script runs in autocommit mode, as psql runs it."""
    with psycopg.connect(dsn, autocommit=True, prepare_threshold=None) as conn:
        for i, stmt in enumerate(parse(script).statements):
            try:
                conn.execute(stmt.sql)
            except psycopg.Error:
                conn.execute("ROLLBACK")
                return i
        conn.execute("ROLLBACK")
    return None


# every script leaves the database as it was
SCRIPTS = [
    "BEGIN; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE; SELECT 1; ROLLBACK",
    "BEGIN; SELECT 1; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
    "BEGIN; SELECT 1; SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
    "BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT 1; SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
    "BEGIN ISOLATION LEVEL REPEATABLE READ; SELECT 1; SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
    "BEGIN; SAVEPOINT a; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
    "BEGIN; SET LOCAL lock_timeout = '1s'; LOCK TABLE t; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
    "BEGIN READ ONLY; SELECT * FROM t; COMMIT; BEGIN; UPDATE t SET a = a; ROLLBACK",
    "BEGIN READ ONLY; UPDATE t SET a = a",
    "BEGIN READ ONLY; SELECT 1; SET TRANSACTION READ WRITE",
    "BEGIN READ ONLY; SET TRANSACTION READ WRITE; UPDATE t SET a = a; ROLLBACK",
    "SET default_transaction_read_only = on; BEGIN; UPDATE t SET a = a",
    "SET default_transaction_read_only = on; BEGIN READ WRITE; UPDATE t SET a = a; ROLLBACK",
    "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY; BEGIN; CREATE TABLE n (a int)",
    "BEGIN; SAVEPOINT a; RELEASE a; ROLLBACK TO a",
    "BEGIN; SAVEPOINT a; SAVEPOINT b; ROLLBACK TO a; ROLLBACK TO b",
    "BEGIN; SAVEPOINT a; SAVEPOINT a; RELEASE a; ROLLBACK TO a; ROLLBACK",
    "BEGIN; ROLLBACK TO a",
    "BEGIN; SAVEPOINT a; COMMIT; BEGIN; ROLLBACK TO a",
    "BEGIN; DECLARE c CURSOR FOR SELECT id FROM t; FETCH c; COMMIT; FETCH c",
    "BEGIN; DECLARE c CURSOR WITH HOLD FOR SELECT id FROM t; COMMIT; FETCH c; CLOSE c",
    "BEGIN; DECLARE c CURSOR WITH HOLD FOR SELECT id FROM t; ROLLBACK; FETCH c",
    "BEGIN; SAVEPOINT a; DECLARE c CURSOR FOR SELECT id FROM t; ROLLBACK TO a; FETCH c",
    "BEGIN; DECLARE c CURSOR FOR SELECT id FROM t; SAVEPOINT a; CLOSE c; ROLLBACK TO a; FETCH c",
    "BEGIN; DECLARE c CURSOR FOR SELECT id FROM t FOR UPDATE; FETCH c; UPDATE t SET a = a WHERE CURRENT OF c; ROLLBACK",
    "BEGIN; DECLARE c CURSOR FOR SELECT id FROM t FOR UPDATE; UPDATE t SET a = a WHERE CURRENT OF c",
    "BEGIN; PREPARE s AS SELECT 1; ROLLBACK; EXECUTE s; DEALLOCATE s",
    "BEGIN; PREPARE s AS SELECT 1; SAVEPOINT a; DEALLOCATE s; ROLLBACK TO a; EXECUTE s",
    "PREPARE s AS SELECT 1; PREPARE s AS SELECT 2",
    "PREPARE s AS SELECT 1; DISCARD ALL; EXECUTE s",
    "PREPARE s(int) AS SELECT * FROM t WHERE id = $1; EXECUTE s(1, 2)",
    "PREPARE s(int, text) AS SELECT * FROM t WHERE id = $1; EXECUTE s(1, 'x'); EXECUTE s('1', NULL)",
    "BEGIN; SET CONSTRAINTS child_id_fkey DEFERRED; SET CONSTRAINTS ALL IMMEDIATE; ROLLBACK",
    "BEGIN; SET CONSTRAINTS child_other_fkey DEFERRED",
    "BEGIN; CREATE TABLE n (a int CHECK (a > 0)); ALTER TABLE n DROP CONSTRAINT n_a_check; ALTER TABLE n DROP CONSTRAINT n_a_check",
]


@pytest.mark.parametrize("script", SCRIPTS)
def test_scripts_with_transactions_of_their_own(db, snap, script):
    failed = _first_error(db, script)
    errors = [any(severity == "error" for _, severity in _notes(script, snap, i)) for i in range(len(parse(script).statements))]
    assert errors == [i == failed for i in range(len(errors))]


@pytest.mark.parametrize("sql, code", [
    ("FETCH c", "DOES_NOT_EXIST"), ("CLOSE c", "DOES_NOT_EXIST"), ("UPDATE t SET a = a WHERE CURRENT OF c", "DOES_NOT_EXIST"),
    ("EXECUTE s", "DOES_NOT_EXIST"), ("DEALLOCATE s", "DOES_NOT_EXIST"), ("ROLLBACK TO a", "DOES_NOT_EXIST"),
    ("SET TRANSACTION READ ONLY; UPDATE t SET a = a", "READ_ONLY_TRANSACTION"),
])
def test_what_depends_on_the_session_is_a_warning(snap, sql, code):
    assert (code, "warning") in _notes(sql, snap) and not any(severity == "error" for _, severity in _notes(sql, snap))


def test_a_not_null_constraint_has_a_name_since_postgresql_18(snap):
    script = "CREATE TABLE n (a int NOT NULL); ALTER TABLE n DROP CONSTRAINT nosuch"
    assert ("DOES_NOT_EXIST", "error") in _notes(script, snap)
    old = dataclasses.replace(snap, server=dataclasses.replace(snap.server, version_num=170000))
    assert not any(severity == "error" for _, severity in _notes("CREATE TABLE n (a int NOT NULL); ALTER TABLE n DROP CONSTRAINT n_a_not_null", old))


def test_an_option_of_an_extension_is_possible(snap):
    assert ("INVALID_VALUE", "warning") in _notes("EXPLAIN (plan_hints) SELECT 1", snap)
    assert ("INVALID_VALUE", "error") in _notes("VACUUM (nosuch) t", snap)


def test_each_file_of_a_ci_run_has_a_session_of_its_own(tmp_path, snap):
    from preflight.ci import run_ci
    from preflight.config import Config

    (tmp_path / "1.sql").write_text("PREPARE s AS SELECT 1; DECLARE c CURSOR WITH HOLD FOR SELECT 1;", encoding="utf-8")
    (tmp_path / "2.sql").write_text("PREPARE s AS SELECT 1; DECLARE c CURSOR WITH HOLD FOR SELECT 1;", encoding="utf-8")
    report = run_ci(["1.sql", "2.sql"], tmp_path, Config(), snap, None)
    assert not [n.code for f in report.files for sa in f.analysis.statements if sa.locks is not None for n in sa.locks.notes if n.severity.value == "error"]


@pytest.mark.parametrize("language, text", [("tr", "savepoint betiğin bu noktasında yok"), ("en", "There is no savepoint a at this point of the script")])
def test_both_languages(snap, language, text):
    before = current()
    set_language(language)
    try:
        assert any(text in n.message for n in analyze_script("BEGIN; ROLLBACK TO a", snap).statements[-1].locks.notes)
    finally:
        set_language(before)
