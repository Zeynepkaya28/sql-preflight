"""'preflight gate': blockers right before a deploy (real PostgreSQL 18)."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time

import psycopg
import pytest
from typer.testing import CliRunner

from preflight import gate
from preflight.analyzers.pipeline import analyze_script
from preflight.cli import EXIT_INPUT_ERROR, EXIT_RISK, app
from preflight.gate import check_gate
from preflight.metadata import connect_readonly
from preflight.metadata.role import setup_role_sql
from preflight.scoring import RiskThresholds

pytestmark = pytest.mark.postgres
runner = CliRunner()
BUSY_SESSIONS = int(RiskThresholds().busy_sessions_yellow)
ALTER = "ALTER TABLE shop.users ADD COLUMN gate_x int DEFAULT 1;"
CONCURRENT = "CREATE INDEX CONCURRENTLY users_gate ON shop.users (status);"


@contextlib.contextmanager
def open_reader(dsn: str, application_name: str = "report-job"):
    """A session that read shop.users inside a transaction it has not closed (idle in transaction)."""
    conn = psycopg.connect(dsn, application_name=application_name)
    conn.execute("SELECT 1 FROM shop.users LIMIT 1")
    try:
        yield conn.info.backend_pid
    finally:
        conn.rollback()
        conn.close()


def _gate(dsn, snapshot, sql, **kw):
    kw = {"samples": 2, "interval": 0.2, "lock_timeout_s": 0.1, **kw}
    with connect_readonly(dsn) as conn:
        return check_gate(conn, analyze_script(sql, snapshot), **kw)


def test_long_reader_blocks_an_access_exclusive_migration(admin_dsn, snapshot):
    with open_reader(admin_dsn) as pid:
        time.sleep(0.3)
        report = _gate(admin_dsn, snapshot, ALTER)
        assert report.verdict == "wait"
        blocker = next(b for b in report.blockers if b.pid == pid)
        assert (blocker.table, blocker.held_mode, blocker.needed_mode) == \
            ("shop.users", "ACCESS SHARE", "ACCESS EXCLUSIVE")
        assert blocker.session.state == "idle in transaction"
        assert blocker.session.application_name == "report-job" and blocker.session.xact_age >= 0.1   # the lock timeout of _gate
    assert _gate(admin_dsn, snapshot, ALTER).verdict == "go"


def test_a_server_clock_that_is_set_back_does_not_hide_a_blocker(admin_dsn, snapshot, monkeypatch):
    real = gate._activity

    def set_back(conn):
        sessions, source = real(conn)
        return {pid: dataclasses.replace(s, xact_age=-1.0) for pid, s in sessions.items()}, source

    monkeypatch.setattr(gate, "_activity", set_back)
    with open_reader(admin_dsn) as pid:
        report = _gate(admin_dsn, snapshot, ALTER)
        assert report.verdict == "wait" and [b.pid for b in report.blockers] == [pid]
        assert report.blockers[0].session.xact_age >= 0.1
        # not seen for as long as the lock timeout: nothing says that it holds the lock that long
        assert _gate(admin_dsn, snapshot, ALTER, lock_timeout_s=30).verdict == "go"


def test_short_transactions_of_one_session_are_no_blocker(admin_dsn, snapshot, monkeypatch):
    """Seen in every sample, but each time in another transaction."""
    with psycopg.connect(admin_dsn) as conn:
        def next_transaction(_seconds):
            conn.rollback()
            conn.execute("SELECT 1 FROM shop.users LIMIT 1")

        real = gate._activity
        monkeypatch.setattr(gate, "_activity", lambda c: (
            {pid: dataclasses.replace(s, xact_age=0.01) for pid, s in real(c)[0].items()}, "pg_stat_activity"))
        next_transaction(0)
        monkeypatch.setattr(gate.time, "sleep", next_transaction)
        assert _gate(admin_dsn, snapshot, ALTER, lock_timeout_s=0.0001).verdict == "wait"      # 0.01 s is longer than that
        assert _gate(admin_dsn, snapshot, ALTER, lock_timeout_s=0.02).verdict == "go"


def test_a_statement_that_fails_is_named(admin_dsn, snapshot):
    report = _gate(admin_dsn, snapshot, f"{ALTER} ALTER TABLE shop.users DROP COLUMN no_such_column;")
    note = next(n for n in report.notes if n.code == "STATEMENTS_FAIL")
    assert "#2" in note.message and "#1" not in note.message
    assert not any(n.code == "STATEMENTS_FAIL" for n in _gate(admin_dsn, snapshot, ALTER).notes)


def test_concurrently_waits_for_any_old_transaction(admin_dsn, snapshot):
    with open_reader(admin_dsn) as pid:
        time.sleep(0.3)
        report = _gate(admin_dsn, snapshot, CONCURRENT, old_xact_s=0.2)
        assert report.blockers == []                     # ACCESS SHARE does not conflict ...
        assert pid in {s.pid for s in report.old_transactions}   # ... but the old snapshot is waited for
        assert report.verdict == "wait"


def test_least_privilege_role_with_and_without_activity(admin_dsn, snapshot, pg_container):
    host, port = pg_container.get_container_host_ip(), pg_container.get_exposed_port(5432)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(setup_role_sql("pf_gate", ["shop"]))
        conn.execute("ALTER ROLE pf_gate PASSWORD 'pf_gate'")
    dsn = f"postgresql://pf_gate:pf_gate@{host}:{port}/prod"
    try:
        with open_reader(admin_dsn) as pid:
            report = _gate(dsn, snapshot, ALTER)
            # pg_locks is readable by everyone: the persistent holder is found without any age
            assert report.verdict == "wait" and pid in {b.pid for b in report.blockers}
            assert "ACTIVITY_HIDDEN" in {n.code for n in report.notes}
            with psycopg.connect(admin_dsn, autocommit=True) as conn:
                conn.execute("DROP SCHEMA preflight_stats CASCADE")
                conn.execute(setup_role_sql("pf_gate", ["shop"], activity=True))
            time.sleep(0.2)
            report = _gate(dsn, snapshot, ALTER)
            blocker = next(b for b in report.blockers if b.pid == pid)
            assert blocker.session.state == "idle in transaction" and blocker.session.xact_age > 0
            assert report.activity_source == "preflight_stats.activity()"
            assert "ACTIVITY_HIDDEN" not in {n.code for n in report.notes}
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS preflight_stats CASCADE")
            conn.execute("DROP OWNED BY pf_gate")
            conn.execute("DROP ROLE pf_gate")


def test_gate_cli_exit_codes(admin_dsn, tmp_path):
    sql = tmp_path / "m.sql"
    sql.write_text(ALTER, encoding="utf-8")
    args = ["gate", str(sql), "--dsn", admin_dsn, "--samples", "2", "--interval", "0.2", "--lock-timeout", "0.1"]
    with open_reader(admin_dsn):
        time.sleep(0.3)
        result = runner.invoke(app, args)
        assert result.exit_code == EXIT_RISK, result.output
        assert "BEKLEYİN" in result.output and "report-job" in result.output
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def test_concurrently_is_read_from_the_parse_tree(admin_dsn, snapshot):
    """Only statements that really wait for older snapshots trigger the old-transaction check."""
    with open_reader(admin_dsn) as pid:
        time.sleep(0.3)
        for sql in (
            "/* CONCURRENTLY */ ANALYZE shop.users;",
            "COMMENT ON TABLE shop.users IS 'created concurrently';",
        ):
            report = _gate(admin_dsn, snapshot, sql, old_xact_s=0.2)
            assert pid not in {s.pid for s in report.old_transactions}, sql
            assert report.verdict == "go", sql
        report = _gate(admin_dsn, snapshot, "REINDEX INDEX CONCURRENTLY shop.users_pkey;", old_xact_s=0.2)
        assert pid in {s.pid for s in report.old_transactions}


@pytest.fixture(scope="module")
def prepared_dsn(pg_container):
    """A separate PostgreSQL 18 that allows PREPARE TRANSACTION (the setting needs a restart)."""
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError:  # older testcontainers releases
        from testcontainers.postgres import PostgresContainer
    container = PostgresContainer("postgres:18", username="admin", password="admin", dbname="prod")
    container.with_command("postgres -c max_prepared_transactions=10")
    with container:
        dsn = container.get_connection_url(driver=None)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA shop; CREATE TABLE shop.users (id int PRIMARY KEY, status text)")
        yield dsn


def test_prepared_transaction_holding_a_lock_is_a_blocker(prepared_dsn):
    from preflight.metadata import take_snapshot

    snap = take_snapshot(prepared_dsn, schemas=["shop"])
    conn = psycopg.connect(prepared_dsn)
    conn.execute("LOCK TABLE shop.users IN ACCESS SHARE MODE")
    conn.execute("PREPARE TRANSACTION 'pf_test'")
    conn.close()                                   # the lock outlives the session
    try:
        report = _gate(prepared_dsn, snap, ALTER)
        assert report.verdict == "wait"
        blocker = next(b for b in report.blockers if b.prepared == "pf_test")
        assert blocker.pid is None and blocker.table == "shop.users"
        assert [p.gid for p in report.prepared] == ["pf_test"]
        assert "PREPARED_TRANSACTIONS" in {n.code for n in report.notes}
    finally:
        with psycopg.connect(prepared_dsn, autocommit=True) as c:
            c.execute("ROLLBACK PREPARED 'pf_test'")
    assert _gate(prepared_dsn, snap, ALTER).verdict == "go"


def test_a_busy_server_is_pointed_out(admin_dsn, snapshot):
    # the load benchmark: the main figure was too low for 3 of 16 statements with 32 clients
    quiet = _gate(admin_dsn, snapshot, ALTER)
    assert quiet.active_sessions < BUSY_SESSIONS and "SERVER_BUSY" not in {n.code for n in quiet.notes}
    with contextlib.ExitStack() as stack:
        conns = [stack.enter_context(psycopg.connect(admin_dsn, autocommit=True)) for _ in range(BUSY_SESSIONS)]
        for conn in conns:
            conn.pgconn.send_query(b"SELECT pg_sleep(20)")
        time.sleep(0.3)
        busy = _gate(admin_dsn, snapshot, ALTER)
        for conn in conns:
            conn.pgconn.get_cancel().cancel()
            while conn.pgconn.get_result() is not None:
                pass
    assert busy.active_sessions >= BUSY_SESSIONS
    note = next(n for n in busy.notes if n.code == "SERVER_BUSY")
    assert str(busy.active_sessions) in note.message
    assert busy.verdict == "go"        # a warning, not a blocker


def test_an_idle_connection_is_not_load(admin_dsn, snapshot):
    with contextlib.ExitStack() as stack:
        for _ in range(BUSY_SESSIONS):
            stack.enter_context(psycopg.connect(admin_dsn, autocommit=True))
        assert "SERVER_BUSY" not in {n.code for n in _gate(admin_dsn, snapshot, ALTER).notes}


def test_the_busy_threshold_comes_from_the_configuration(admin_dsn, snapshot, tmp_path, monkeypatch):
    """What is usual differs per server: 8 sessions are nothing on a large one, a lot on a small one."""
    (tmp_path / "m.sql").write_text(ALTER, encoding="utf-8")
    snapshot.save(tmp_path / "s.json")
    monkeypatch.chdir(tmp_path)

    def codes(*extra):
        args = ["gate", "m.sql", "--dsn", admin_dsn, "--snapshot", "s.json", "--samples", "1", "--json", *extra]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        return {n["code"] for n in json.loads(result.output)["notes"]}

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.pgconn.send_query(b"SELECT pg_sleep(20)")
        time.sleep(0.3)
        assert "SERVER_BUSY" not in codes()
        (tmp_path / "low.toml").write_text("[thresholds]\nbusy_sessions_yellow = 1\n", encoding="utf-8")
        assert "SERVER_BUSY" in codes("--config", "low.toml")
        (tmp_path / ".preflight.toml").write_text("[thresholds]\nbusy_sessions_yellow = 1\n", encoding="utf-8")
        assert "SERVER_BUSY" in codes()
        conn.pgconn.get_cancel().cancel()
        while conn.pgconn.get_result() is not None:
            pass


@pytest.mark.parametrize("setting", ["busy_session = 1", 'busy_sessions_yellow = "abc"', "busy_sessions_yellow = -5"])
def test_a_wrong_setting_is_an_input_error(tmp_path, monkeypatch, setting):
    """Not exit code 1: that means "wait", and would look like a blocked deploy."""
    (tmp_path / "m.sql").write_text(ALTER, encoding="utf-8")
    (tmp_path / ".preflight.toml").write_text(f"[thresholds]\n{setting}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["gate", "m.sql", "--dsn", "postgresql://127.0.0.1:1/x"])
    assert result.exit_code == EXIT_INPUT_ERROR and "busy_session" in result.output
