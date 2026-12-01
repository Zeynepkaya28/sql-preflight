"""'preflight gate': blockers right before a deploy (real PostgreSQL 18)."""

from __future__ import annotations

import contextlib
import time

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers.pipeline import analyze_script
from preflight.cli import EXIT_RISK, app
from preflight.gate import check_gate
from preflight.metadata import connect_readonly
from preflight.metadata.role import setup_role_sql

pytestmark = pytest.mark.postgres
runner = CliRunner()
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
        assert blocker.session.application_name == "report-job" and blocker.session.xact_age >= 0.3
    assert _gate(admin_dsn, snapshot, ALTER).verdict == "go"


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
