"""Safe defaults: automatic redaction of sensitive-looking columns, durations from the speeds
measured on production, and a short lock wait for EXPLAIN on production."""

from __future__ import annotations

import copy
import json
import threading
import time

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.estimates import EstimateError
from preflight.analyzers.lock_catalog import Throughput
from preflight.analyzers.pipeline import analyze_script
from preflight.cli import app
from preflight.metadata import connect_readonly, take_snapshot
from preflight.metadata.redact import is_sensitive_column

runner = CliRunner()


# ----------------------------------------------------------------- automatic redaction

@pytest.mark.parametrize("name", ["email", "user_email", "phone_number", "tc_kimlik_no", "tckn", "iban",
                                  "client_ip", "password_hash", "şifre", "shipping_address", "birth_date"])
def test_sensitive_names(name):
    assert is_sensitive_column(name)


@pytest.mark.parametrize("name", ["status", "description", "ship_date", "tcp_port", "utc_offset",
                                  "pipeline", "total", "created_at", "quantity"])
def test_harmless_names(name):
    assert not is_sensitive_column(name)


def _stats(data, table, column):
    t = next(t for t in data["tables"] if t["schema"] == "shop" and t["name"] == table)
    return next(s for s in t["stats"] if s["attname"] == column)


@pytest.mark.postgres
def test_snapshot_redacts_sensitive_columns_by_default(admin_dsn, tmp_path):
    out = tmp_path / "snap.json"
    result = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(out), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text(encoding="utf-8"))
    email = _stats(data, "users", "email")
    assert email["most_common_vals"] is None and email["histogram_bounds"] is None
    assert email["n_distinct"] is not None                       # value-free statistics stay
    assert _stats(data, "users", "status")["most_common_vals"]  # other columns keep their values
    # the expression index lower(email) holds e-mail values too
    users = next(t for t in data["tables"] if t["schema"] == "shop" and t["name"] == "users")
    lowered = next(i for i in users["indexes"] if i["name"] == "users_email_lower")
    assert all(s["most_common_vals"] is None and s["histogram_bounds"] is None for s in lowered["stats"])
    assert any(n["code"] == "STATS_AUTO_REDACTED" for n in data["notes"])
    assert "--no-auto-redact" in result.stderr

    kept = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(out), "--no-auto-redact"])
    assert kept.exit_code == 0, kept.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert _stats(data, "users", "email")["histogram_bounds"]


# ----------------------------------------------------------------- measured durations

DDL = "CREATE INDEX orders_note ON shop.orders (status);"


def _basis(result):
    return result.statements[0].locks.duration.basis


@pytest.mark.postgres
def test_measured_speeds_are_used_unless_configured(snapshot):
    default = analyze_script(DDL, snapshot)
    measured = copy.deepcopy(snapshot)
    measured.throughput = {"values": {"index_build_mb_per_s": 5000.0}, "samples": {"index_build_mb_per_s": 4}}
    fast = analyze_script(DDL, measured)
    assert fast.statements[0].locks.duration.seconds < default.statements[0].locks.duration.seconds
    assert "5,000 MB" in _basis(fast) and ("measured" in _basis(fast) or "ölçüldü" in _basis(fast))
    # explicit [throughput] settings win over the measurement
    configured = Throughput(index_build_mb_per_s=7.0, source=".preflight.toml [throughput]")
    slow = analyze_script(DDL, measured, throughput=configured)
    assert ".preflight.toml" in _basis(slow)


def test_throughput_from_snapshot_ignores_bad_values():
    assert Throughput.from_snapshot(None) is None
    assert Throughput.from_snapshot({"values": {"scan_mb_per_s": -1, "bogus": 3}}) is None
    t = Throughput.from_snapshot({"values": {"scan_mb_per_s": 900}})
    assert t.scan_mb_per_s == 900 and t.measured == ("scan_mb_per_s",)
    assert t.dml_rows_per_s == Throughput().dml_rows_per_s       # not measured: the default stays


@pytest.fixture(scope="module")
def busy_history(pg_container):
    """A server whose pg_stat_statements has enough past DDL to measure the index build speed."""
    from preflight.shadow import ShadowServer

    with ShadowServer(server_args=["-c", "shared_preload_libraries=pg_stat_statements"],
                      name_prefix="preflight-test-measure") as server:
        dsn = server.dsn("postgres")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_stat_statements")
            conn.execute("CREATE TABLE big (id bigint PRIMARY KEY, a int, b int, c int, pad text)")
            conn.execute("INSERT INTO big SELECT g, g % 97, g % 89, g % 83, repeat('x', 100) "
                         "FROM generate_series(1, 300000) g")
            conn.execute("VACUUM ANALYZE big")
            conn.execute("SELECT pg_stat_statements_reset()")
            for col in ("a", "b", "c"):
                conn.execute(f"CREATE INDEX big_{col} ON big ({col})")
        yield server


@pytest.mark.postgres
def test_snapshot_measures_speeds(busy_history):
    snap = take_snapshot(busy_history.dsn("postgres"), schemas=["public"])
    assert snap.throughput is not None
    assert snap.throughput["samples"]["index_build_mb_per_s"] == 3
    assert snap.throughput["values"]["index_build_mb_per_s"] > 0
    assert any(n.code == "THROUGHPUT_MEASURED" for n in snap.notes)


@pytest.mark.postgres
def test_least_privilege_role_measures_speeds_with_the_workload_function(busy_history):
    """setup-role --workload gives the role preflight_stats.durations(); without it the role sees
    only '<insufficient privilege>' texts and the snapshot says why nothing was measured."""
    from preflight.metadata.role import setup_role_sql

    admin = busy_history.dsn("postgres")

    def hosted(user):
        return f"postgresql://{user}:{user}@127.0.0.1:{busy_history.port}/postgres"

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(setup_role_sql("pf_thr_plain", ["public"]))
        conn.execute("ALTER ROLE pf_thr_plain PASSWORD 'pf_thr_plain'")
    plain = take_snapshot(hosted("pf_thr_plain"), schemas=["public"])
    assert "values" not in (plain.throughput or {})     # no speeds; the cache statistics may be there
    note = next(n for n in plain.notes if n.code == "THROUGHPUT_NOT_MEASURED")
    assert "setup-role --workload" in note.message

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("DROP SCHEMA preflight_stats CASCADE")
        conn.execute(setup_role_sql("pf_thr_wl", ["public"], workload=True))
        conn.execute("ALTER ROLE pf_thr_wl PASSWORD 'pf_thr_wl'")
    measured = take_snapshot(hosted("pf_thr_wl"), schemas=["public"])
    assert measured.throughput is not None
    assert measured.throughput["samples"]["index_build_mb_per_s"] == 3
    with psycopg.connect(hosted("pf_thr_wl"), autocommit=True) as conn:
        texts = [r[0] for r in conn.execute("SELECT query FROM preflight_stats.durations()").fetchall()]
        # only DDL and UPDATE/DELETE: no SELECTs, no role management
        assert texts and all(t.lstrip().upper().startswith(("CREATE INDEX", "UPDATE", "DELETE", "ALTER TABLE",
                                                             "VACUUM", "WITH")) for t in texts)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM big LIMIT 1")


@pytest.mark.postgres
def test_snapshot_without_pg_stat_statements_says_so(snapshot):
    assert "values" not in (snapshot.throughput or {})  # no speeds; the cache statistics may be there
    assert any(n.code == "THROUGHPUT_NOT_MEASURED" for n in snapshot.notes)


# ----------------------------------------------------------------- EXPLAIN lock wait

@pytest.mark.postgres
def test_waiting_lock_request_holds_up_later_ones(admin_dsn):
    """Why EXPLAIN must not wait long: a request waiting for a lock makes later conflicting
    requests queue behind it, even ones compatible with the lock actually held."""
    with psycopg.connect(admin_dsn) as holder, psycopg.connect(admin_dsn) as waiter, \
            psycopg.connect(admin_dsn, autocommit=True) as later, psycopg.connect(admin_dsn, autocommit=True) as watch:
        holder.execute("LOCK TABLE shop.notes IN SHARE MODE")
        done = threading.Event()

        def wait_for_row_exclusive():
            try:
                waiter.execute("SET lock_timeout = '3s'")
                waiter.execute("LOCK TABLE shop.notes IN ROW EXCLUSIVE MODE")   # conflicts with SHARE
            except psycopg.Error:
                pass
            finally:
                waiter.rollback()
                done.set()

        threading.Thread(target=wait_for_row_exclusive, daemon=True).start()
        for _ in range(50):
            if watch.execute("SELECT count(*) FROM pg_locks WHERE relation = 'shop.notes'::regclass "
                             "AND NOT granted").fetchone()[0]:
                break
            time.sleep(0.05)
        later.execute("SET lock_timeout = '300ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            later.execute("BEGIN; LOCK TABLE shop.notes IN SHARE MODE")   # compatible with SHARE, still waits
        later.execute("ROLLBACK")
        holder.rollback()
        done.wait(5)


@pytest.mark.postgres
def test_live_explain_gives_up_quickly_on_a_busy_table(admin_dsn):
    with psycopg.connect(admin_dsn) as holder:
        holder.execute("LOCK TABLE shop.notes IN ACCESS EXCLUSIVE MODE")
        with connect_readonly(admin_dsn) as conn:
            source = LiveExplainSource(conn)
            started = time.monotonic()
            with pytest.raises(EstimateError, match="busy|meşgul"):
                source.explain("UPDATE shop.notes SET id = id", generic=False)
            assert time.monotonic() - started < 2.0     # 3 x 100 ms + 2 x 200 ms, not the 1 s connection timeout x 3
            holder.rollback()
            # the connection is still usable once the table is free
            assert source.explain("UPDATE shop.notes SET id = id", generic=False)["Plan"]
