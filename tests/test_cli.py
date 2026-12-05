"""CLI tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from preflight.cli import EXIT_INPUT_ERROR, app

FIXTURES = Path(__file__).parent / "fixtures"
runner = CliRunner()


def test_check_json_output():
    result = runner.invoke(app, ["check", str(FIXTURES / "sample.sql"), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["analysis_scope"] == ["parse", "risk"]
    assert report["parser_postgres_version"].startswith("18.")
    types = [s["statement_type"] for s in report["statements"]]
    assert types[:3] == ["INSERT", "UPDATE", "DELETE"]
    delete = report["statements"][2]
    assert delete["notes"][0]["code"] == "NO_WHERE_CLAUSE"
    assert delete["notes"][0]["severity"] == "warning"
    assert delete["tables_written"] == [{"name": "sessions", "schema": None, "only": False}]


def test_check_human_output():
    result = runner.invoke(app, ["check", str(FIXTURES / "sample.sql")])
    assert result.exit_code == 0, result.output
    text = " ".join(result.output.split())  # undo rich's line wrapping
    assert "WHERE koşulu yok" in text
    assert "güvenlik onayı değildir" in text


def test_check_syntax_error_exit_code(tmp_path):
    bad = tmp_path / "bad.sql"
    bad.write_text("SELECT 1;\nUPDATE SET x = 1;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(bad), "--json"])
    assert result.exit_code == EXIT_INPUT_ERROR
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["errors"][0]["line"] == 2


def test_check_missing_file():
    result = runner.invoke(app, ["check", "does-not-exist.sql"])
    assert result.exit_code == EXIT_INPUT_ERROR
    assert "Dosya okunamadı" in result.output


def test_check_stdin():
    result = runner.invoke(app, ["check", "-", "--json"], input="SELECT * FROM t;")
    assert result.exit_code == 0
    assert json.loads(result.stdout)["source"] == "<stdin>"


def test_snapshot_requires_dsn(monkeypatch, tmp_path):
    monkeypatch.delenv("PREFLIGHT_DSN", raising=False)
    result = runner.invoke(app, ["snapshot", "-o", str(tmp_path / "s.json")])
    assert result.exit_code == EXIT_INPUT_ERROR


@pytest.mark.postgres
def test_snapshot_command(admin_dsn, tmp_path):
    out = tmp_path / "snap.json"
    result = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(out)])
    assert result.exit_code == 0, result.output
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["format_version"] == 2
    assert {t["name"] for t in data["tables"]} >= {"users", "orders"}
    assert "shop.orders" in result.output


@pytest.mark.postgres
def test_check_with_snapshot_file(admin_dsn, tmp_path):
    snap = tmp_path / "snap.json"
    assert runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(snap)]).exit_code == 0
    sql = tmp_path / "q.sql"
    sql.write_text("DELETE FROM orders WHERE id = 1;", encoding="utf-8")
    result = runner.invoke(
        app, ["check", str(sql), "--snapshot", str(snap), "--search-path", "shop", "--json"]
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["analysis_scope"] == ["parse", "impact", "locks", "migration", "risk"]
    assert report["estimate_source"] is None
    assert report["search_path"] == ["shop"]
    stmt = report["statements"][0]
    assert stmt["impact"]["modifications"][0]["table"] == "shop.orders"
    assert stmt["impact"]["modifications"][0]["estimate"]["confidence"] == "unknown"
    assert {c["table"] for c in stmt["impact"]["cascade"]} >= {"shop.order_items", "shop.shipments"}
    assert stmt["locks"]["strongest"] == "ROW EXCLUSIVE"


@pytest.mark.postgres
def test_check_with_live_dsn(admin_dsn, tmp_path):
    sql = tmp_path / "q.sql"
    sql.write_text("UPDATE shop.users SET status = 'x' WHERE status = 'passive';", encoding="utf-8")
    result = runner.invoke(app, ["check", str(sql), "--dsn", admin_dsn, "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["estimate_source"] == "explain"
    est = report["statements"][0]["impact"]["modifications"][0]["estimate"]
    assert est["source"] == "explain" and est["rows"] == pytest.approx(100, rel=0.1)
    human = runner.invoke(app, ["check", str(sql), "--dsn", admin_dsn])
    assert human.exit_code == 0
    assert "Tablo kilitleri" in human.output


def test_check_bad_snapshot_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"format_version": 99}', encoding="utf-8")
    sql = tmp_path / "q.sql"
    sql.write_text("SELECT 1;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(sql), "--snapshot", str(bad)])
    assert result.exit_code == EXIT_INPUT_ERROR
    assert "Snapshot okunamadı" in result.output


@pytest.mark.postgres
def test_snapshot_connection_error(tmp_path):
    result = runner.invoke(
        app,
        ["snapshot", "--dsn", "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=2", "-o", str(tmp_path / "s.json")],
    )
    assert result.exit_code == 3
    assert "Veritabanı hatası" in result.output


@pytest.mark.postgres
def test_plan_diff_command(app_dsn, app_snapshot, tmp_path):
    snap = tmp_path / "app.json"
    app_snapshot.save(snap)
    queries = tmp_path / "q.sql"
    queries.write_text("SELECT * FROM app.orders WHERE customer_id = 7;", encoding="utf-8")
    migration = tmp_path / "m.sql"
    migration.write_text("DROP INDEX app.orders_customer;", encoding="utf-8")
    result = runner.invoke(app, ["plan-diff", str(queries), "--migration", str(migration),
                                 "--snapshot", str(snap), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["mode"] == "migration" and report["regression_count"] == 1
    assert report["diffs"][0]["verdict"] == "regression"
    assert report["shadow"]["objects_failed"] == []

    human = runner.invoke(app, ["plan-diff", str(queries), "--migration", str(migration), "--snapshot", str(snap)])
    assert human.exit_code == 0
    assert "INDEX_SCAN_LOST" in human.output and "Gerileme: 1 / 1" in human.output


def test_plan_diff_requires_exactly_one_mode(tmp_path):
    q = tmp_path / "q.sql"
    q.write_text("SELECT 1;", encoding="utf-8")
    result = runner.invoke(app, ["plan-diff", str(q)])
    assert result.exit_code == EXIT_INPUT_ERROR


@pytest.mark.postgres
def test_shadow_verify_command(app_dsn, tmp_path):
    queries = tmp_path / "q.sql"
    queries.write_text(
        "SELECT * FROM app.orders WHERE status = 'open'; SELECT * FROM app.orders WHERE created_at > '2023-06-01';",
        encoding="utf-8")
    result = runner.invoke(app, ["shadow-verify", str(queries), "--dsn", app_dsn, "-s", "app", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert [d["verdict"] for d in report["diffs"]] == ["same", "same"]
    assert any(n["code"] == "SHADOW_FIDELITY" for n in report["notes"])


@pytest.mark.postgres
def test_check_with_shadow_flag(app_dsn, app_snapshot, tmp_path):
    snap = tmp_path / "app.json"
    app_snapshot.save(snap)
    sql = tmp_path / "q.sql"
    sql.write_text("DELETE FROM app.orders WHERE status = 'cancelled';", encoding="utf-8")
    result = runner.invoke(app, ["check", str(sql), "--snapshot", str(snap), "--shadow", "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["estimate_source"] == "shadow"
    est = report["statements"][0]["impact"]["modifications"][0]["estimate"]
    assert est["rows"] == pytest.approx(40000, rel=0.1)


@pytest.mark.postgres
def test_check_reports_migration_and_risk(app_snapshot, tmp_path):
    snap = tmp_path / "app.json"
    app_snapshot.save(snap)
    migration = tmp_path / "m.sql"
    migration.write_text("CREATE INDEX orders_amount ON app.orders (amount);", encoding="utf-8")
    queries = tmp_path / "q.sql"
    queries.write_text("SELECT * FROM app.orders WHERE amount = 3;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(migration), "--snapshot", str(snap), "--shadow",
                                 "--queries", str(queries), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["report_version"] == 3
    assert report["analysis_scope"] == ["parse", "impact", "locks", "migration", "risk", "plan_diff"]
    stmt = report["statements"][0]
    assert stmt["migration"]["work"] == "index_build" and stmt["migration"]["work_source"] == "shadow"
    alt = next(f for f in stmt["migration"]["findings"] if f["code"] == "INDEX_NOT_CONCURRENT")["alternative"]
    assert alt["steps"] == ["CREATE INDEX CONCURRENTLY orders_amount ON app.orders (amount);"]
    assert stmt["risk"]["level"] == "yellow"
    assert report["plan_diffs"][0]["verdict"] == "improvement"
    assert report["risk"]["level"] in {"yellow", "red"}

    human = runner.invoke(app, ["check", str(migration), "--snapshot", str(snap), "--shadow"])
    assert "Güvenli alternatif" in human.output and "Genel risk" in human.output


def test_queries_require_shadow(tmp_path):
    q = tmp_path / "q.sql"
    q.write_text("SELECT 1;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(q), "--queries", str(q)])
    assert result.exit_code == EXIT_INPUT_ERROR


def test_setup_role_prints_reviewable_sql(tmp_path):
    result = runner.invoke(app, ["setup-role", "--role", "pf_ro", "-s", "app", "-s", "shop"])
    assert result.exit_code == 0, result.output
    sql = result.stdout
    assert "SECURITY DEFINER" in sql and "SET search_path = pg_catalog, pg_temp" in sql
    assert "ARRAY['app', 'shop']" in sql and "GRANT SELECT" not in sql
    assert "REVOKE ALL ON FUNCTION" in sql and "default_transaction_read_only = on" in sql
    out = tmp_path / "role.sql"
    assert runner.invoke(app, ["setup-role", "-o", str(out)]).exit_code == 0
    assert "NULL::text[]" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("args", [["--role", "x; DROP TABLE t"], ["--schema", "Shop"], ["--role", "a'b"]])
def test_setup_role_rejects_unsafe_names(args):
    assert runner.invoke(app, ["setup-role", *args]).exit_code == EXIT_INPUT_ERROR


@pytest.mark.postgres
def test_snapshot_json_warns_about_sampled_values_on_stderr(admin_dsn, tmp_path):
    out = tmp_path / "snap.json"
    result = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(out), "--json"])
    assert result.exit_code == 0, result.output
    json.loads(result.stdout)                       # stdout stays pure JSON
    assert "most_common_vals" in result.stderr
    redacted = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "shop", "-o", str(out), "--json",
                                   "--redact", "*"])
    assert "most_common_vals" not in redacted.stderr
