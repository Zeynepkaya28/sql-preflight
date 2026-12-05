"""Closing the documented gaps: personal data recognized by content, secrets in definitions."""

from __future__ import annotations

import json

import psycopg
import pytest
from typer.testing import CliRunner

from preflight.cli import app
from preflight.metadata.pii import classify, kind_of, parse_pg_array, secret_kinds

runner = CliRunner()


# ----------------------------------------------------------------- content recognition

@pytest.mark.parametrize("value, kind", [
    ("ali@example.com", "email"),
    ("TR330006100519786457841326", "iban"),
    ("10000000146", "tc_kimlik"),
    ("4111 1111 1111 1111", "card"),
    ("+90 532 123 45 67", "phone"),
    ("05321234567", "phone"),
    ("192.168.1.10", "ip"),
    ("2001:db8::1", "ip"),
])
def test_recognized_values(value, kind):
    assert kind_of(value) == kind


@pytest.mark.parametrize("value", ["12345", "10000000147", "4111111111111112", "2024-01-01", "12:30:00",
                                   "TR330006100519786457841327", "hello world", "1.2.3", "5321234567"])
def test_ordinary_values(value):
    assert kind_of(value) is None


def test_classify_needs_most_values_to_match():
    assert classify(["a@b.co", "c@d.org", "x", "y"]) == "email"          # half
    assert classify(["a@b.co", "x", "y", "z"]) is None                   # one of four
    assert classify([str(n) for n in range(10_000_000_000, 10_000_000_100)]) is None   # numeric keys


def test_parse_pg_array():
    assert parse_pg_array('{a,"b c",NULL,"x\\"y"}') == ["a", "b c", 'x"y']
    assert parse_pg_array(None) == [] and parse_pg_array("{}") == []


def test_secret_kinds():
    assert secret_kinds("SELECT dblink('host=x password=hunter22', 'q')") == ["password"]
    assert secret_kinds("url := 'postgresql://app:s3cret@db/prod'") == ["connection string"]
    assert secret_kinds("api_key := 'abcd1234efgh'") == ["api key"]
    assert secret_kinds("SELECT 1") == []


CONTENT_SETUP = """
DROP SCHEMA IF EXISTS gaps CASCADE;
CREATE SCHEMA gaps;
CREATE TABLE gaps.contacts (id int, ref text, note text);
INSERT INTO gaps.contacts
SELECT g, 'user' || (g % 40) || '@example.com', 'n' || (g % 7) FROM generate_series(1, 2000) g;
ANALYZE gaps.contacts;
CREATE FUNCTION gaps.sync() RETURNS void LANGUAGE sql AS
$$ SELECT 1 /* dblink('host=10.0.0.5 user=sync password=hunter22') */ $$;
"""


@pytest.mark.postgres
def test_snapshot_redacts_by_content_and_flags_secrets(admin_dsn, tmp_path):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(CONTENT_SETUP)
    try:
        out = tmp_path / "snap.json"
        result = runner.invoke(app, ["snapshot", "--dsn", admin_dsn, "-s", "gaps", "-o", str(out)])
        assert result.exit_code == 0, result.output
        data = json.loads(out.read_text(encoding="utf-8"))
        table = next(t for t in data["tables"] if t["name"] == "contacts")
        stats = {s["attname"]: s for s in table["stats"]}
        assert stats["ref"]["most_common_vals"] is None                # 'ref' holds e-mails
        assert stats["note"]["most_common_vals"]                        # ordinary values stay
        codes = {n["code"] for n in data["notes"]}
        assert {"PII_BY_CONTENT", "SECRETS_IN_DEFINITIONS"} <= codes
        assert "hunter22" not in result.output                         # reported by name, not echoed
        assert "gaps.sync" in result.output
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA gaps CASCADE")


# ----------------------------------------------------------------- shadow without Docker

@pytest.mark.postgres
def test_external_shadow_refuses_a_server_with_data(admin_dsn):
    from preflight.shadow import ExternalShadowServer, ShadowServerError

    with pytest.raises(ShadowServerError, match="not empty|boş değil"):
        ExternalShadowServer(admin_dsn).start()


@pytest.mark.postgres
def test_external_shadow_plans_like_the_docker_shadow(app_shadow, app_snapshot):
    """A user-provided empty PG18 server (here: a plain container reached only by its DSN)
    builds the same shadow and produces the same plans as the managed Docker shadow."""
    from preflight.shadow import ExternalShadowServer, ShadowDatabase, ShadowServer

    queries = ["SELECT * FROM app.invoices WHERE no = 1005",
               "SELECT * FROM app.events WHERE at = '2025-03-01' AND kind = 'k3'",
               "SELECT o.id FROM app.orders o JOIN app.invoices i ON i.order_id = o.id WHERE i.total > 400"]
    with ShadowServer(name_prefix="preflight-test-external") as plain:
        with ExternalShadowServer(plain.dsn("postgres")) as server:
            db = ShadowDatabase(server, app_snapshot).build()
            try:
                assert db.report.failed == []
                for q in queries:
                    assert db.explain(q)["Plan"] == app_shadow.explain(q)["Plan"], q
            finally:
                db.close()
            role = server.runner_role
        with psycopg.connect(plain.dsn("postgres"), autocommit=True) as conn:   # cleaned up
            assert conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (role,)).fetchone()[0] == 0
            assert conn.execute(r"SELECT count(*) FROM pg_database WHERE datname LIKE 'shadow\_%'").fetchone()[0] == 0


# ----------------------------------------------------------------- scan speed from pg_stat_io

class _FakeIoConn:
    def __init__(self, timing, read_bytes, read_ms):
        self.answers = {"SHOW": (timing,), "SELECT": (read_bytes, read_ms)}

    def execute(self, query, *args):
        answer = self.answers[query.split()[0]]
        return type("Cur", (), {"fetchone": lambda _self: answer})()


def _io(timing, read_bytes, read_ms):
    from preflight.metadata.models import Snapshot
    from preflight.metadata.snapshot import _scan_speed_from_io

    snap = Snapshot.__new__(Snapshot)
    snap.notes = []
    values, samples = {}, {}
    _scan_speed_from_io(_FakeIoConn(timing, read_bytes, read_ms), snap, values, samples)
    return values, {n.code for n in snap.notes}


def test_slow_reads_lower_the_scan_speed():
    gb = float(1 << 30)
    values, codes = _io("on", 20 * gb, 400_000.0)          # 20 GB in 400 s = 51 MB/s, x 0.5
    assert values == {"scan_mb_per_s": 25.6} and codes == {"THROUGHPUT_FROM_IO"}


def test_fast_or_unknown_reads_keep_the_default():
    gb = float(1 << 30)
    assert _io("on", 20 * gb, 10_000.0) == ({}, {"THROUGHPUT_IO_FAST"})   # page-cache speed
    assert _io("off", 20 * gb, 0.0) == ({}, set())                         # no track_io_timing
    assert _io("on", 0.1 * gb, 5_000.0) == ({}, set())                     # too little read


@pytest.mark.postgres
def test_pg_stat_io_query_runs_on_pg18(admin_dsn):
    """The columns used (read_bytes, read_time) exist in PostgreSQL 18's pg_stat_io."""
    from preflight.metadata.models import Snapshot
    from preflight.metadata.snapshot import _scan_speed_from_io

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("SET track_io_timing = on")
        snap = Snapshot.__new__(Snapshot)
        snap.notes = []
        _scan_speed_from_io(conn, snap, {}, {})          # little I/O in the test server: no value, no error
        assert conn.execute("SELECT read_bytes, read_time FROM pg_stat_io LIMIT 1").fetchone() is not None


# ----------------------------------------------------------------- --verify-data

VERIFY_SETUP = """
DROP SCHEMA IF EXISTS vd CASCADE;
CREATE SCHEMA vd;
CREATE TABLE vd.parents (id int PRIMARY KEY);
INSERT INTO vd.parents SELECT g FROM generate_series(1, 100) g;
CREATE TABLE vd.items (id int, code text, parent_id int, clean int);
INSERT INTO vd.items SELECT g, 'c' || (g % 90), CASE WHEN g <= 103 THEN g ELSE NULL END, g
FROM generate_series(1, 200) g;
UPDATE vd.items SET id = NULL WHERE id IN (7, 8);
ANALYZE vd.parents, vd.items;
"""

VERIFY_SQL = """
ALTER TABLE vd.items ALTER COLUMN id SET NOT NULL;
ALTER TABLE vd.items ALTER COLUMN clean SET NOT NULL;
CREATE UNIQUE INDEX CONCURRENTLY items_code ON vd.items (code);
ALTER TABLE vd.items ADD CONSTRAINT items_parent FOREIGN KEY (parent_id) REFERENCES vd.parents;
"""


@pytest.mark.postgres
def test_verify_data_counts_on_production(admin_dsn, tmp_path):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(VERIFY_SETUP)
    try:
        script = tmp_path / "m.sql"
        script.write_text(VERIFY_SQL, encoding="utf-8")
        result = runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"])
        assert result.exit_code == 0, result.output
        report = json.loads(result.stdout)
        notes = {s["index"]: {n["code"]: n["message"] for n in s["notes"]} for s in report["statements"]}
        assert "2 " in notes[1]["DATA_VIOLATES"]                       # two NULL ids
        assert "DATA_VERIFIED" in notes[2]                              # clean column
        assert "110" in notes[3]["DATA_VIOLATES"] or "90" in notes[3]["DATA_VIOLATES"]   # duplicated codes
        assert "3 " in notes[4]["DATA_VIOLATES"]                        # parent_id 101..103 missing
        assert report["risk"]["level"] == "red"
        # without the flag nothing is counted
        plain = json.loads(runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--json"]).stdout)
        assert not any(n["code"].startswith("DATA_") for s in plain["statements"] for n in s["notes"])
        # the script fills the NULLs itself first: the count is only a warning
        script.write_text("UPDATE vd.items SET id = 0 WHERE id IS NULL;\n"
                          "ALTER TABLE vd.items ALTER COLUMN id SET NOT NULL;\n", encoding="utf-8")
        fixed = json.loads(runner.invoke(app, ["check", str(script), "--dsn", admin_dsn, "--verify-data", "--json"]).stdout)
        codes = {n["code"] for n in fixed["statements"][1]["notes"]}
        assert "DATA_VIOLATES_NOW" in codes and "DATA_VIOLATES" not in codes
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA vd CASCADE")


def test_verify_data_needs_dsn(tmp_path):
    script = tmp_path / "m.sql"
    script.write_text("SELECT 1;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(script), "--verify-data"])
    assert result.exit_code != 0 and "--dsn" in result.output
