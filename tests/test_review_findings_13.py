"""Thirteenth review (on v0.4.22): VALIDATE CONSTRAINT of a NOT VALID NOT NULL constraint is counted;
[[generate]] commands do not get the libpq password variables, nor the production DSN written
another way.

Measured on PostgreSQL 18: VALIDATE of NOT NULL fails on a NULL, the inheritance children's
included; with ONLY it fails while a child's copy of the constraint is not valid."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.verify_data import DataVerifier
from preflight.ci import _generate_env
from preflight.metadata import connect_readonly, take_snapshot

SETUP = """
DROP SCHEMA IF EXISTS r13 CASCADE;
CREATE SCHEMA r13;
CREATE TABLE r13.t ("Odd col" int, b int, c int);
INSERT INTO r13.t VALUES (NULL, 1, 1), (2, 2, NULL);
ALTER TABLE r13.t ADD CONSTRAINT nn_odd NOT NULL "Odd col" NOT VALID;
ALTER TABLE r13.t ADD CONSTRAINT nn_b NOT NULL b NOT VALID;
CREATE TABLE r13.p (a int);
CREATE TABLE r13.c () INHERITS (r13.p);
INSERT INTO r13.p VALUES (1);
INSERT INTO r13.c VALUES (NULL);
ALTER TABLE r13.p ADD CONSTRAINT nn_a NOT NULL a NOT VALID;
"""


@pytest.fixture
def r13(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield take_snapshot(admin_dsn, schemas=["r13"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA r13 CASCADE")


def _verify(dsn, snap, sql: str) -> list[dict[str, str]]:
    with connect_readonly(dsn) as conn:
        analysis = analyze_script(sql, snap, data_verifier=DataVerifier(conn))
    return [{n.code: n.message for n in sa.notes if n.code.startswith("DATA_")} for sa in analysis.statements]


def _fails(dsn, sql: str) -> bool:
    with psycopg.connect(dsn) as conn:
        try:
            conn.execute(sql)
            return False
        except psycopg.Error:
            return True
        finally:
            conn.rollback()


@pytest.mark.postgres
def test_validate_not_null_is_counted(admin_dsn, r13):
    bad = "ALTER TABLE r13.t VALIDATE CONSTRAINT nn_odd"      # quoted column with a NULL
    good = "ALTER TABLE r13.t VALIDATE CONSTRAINT nn_b"
    notes = _verify(admin_dsn, r13, f"{bad};\n{good};")
    assert "DATA_VIOLATES" in notes[0] and "Odd col" in notes[0]["DATA_VIOLATES"] and _fails(admin_dsn, bad)
    assert "DATA_VERIFIED" in notes[1] and not _fails(admin_dsn, good)


@pytest.mark.postgres
def test_validate_not_null_counts_the_inheritance_children(admin_dsn, r13):
    sql = "ALTER TABLE r13.p VALIDATE CONSTRAINT nn_a"
    notes = _verify(admin_dsn, r13, sql + ";")[0]
    assert "DATA_VIOLATES" in notes and _fails(admin_dsn, sql)


# ----------------------------------------------------------------- [[generate]] environment

@pytest.mark.parametrize("name", ["PGPASSWORD", "PGPASSFILE", "PGSERVICEFILE", "PGSSLKEY", "PGSSLPASSWORD"])
def test_libpq_secrets_are_hidden(monkeypatch, name):
    monkeypatch.setenv(name, "secret")
    assert name not in _generate_env()


@pytest.mark.parametrize("other", [
    "postgres://app:pw@db.example:5432/prod",                       # postgres:// instead of postgresql://
    "postgresql://app@db.example/prod?sslmode=require",              # no password, extra parameter
    "host=db.example port=5432 dbname=prod user=app password=pw",   # key=value form
])
def test_same_server_written_another_way_is_hidden(monkeypatch, other):
    monkeypatch.setenv("DATABASE_URL", other)
    monkeypatch.setenv("OTHER_DB", "postgresql://app@db.example/staging")   # another database: kept
    env = _generate_env(hidden_values=["postgresql://app:pw@db.example/prod"])
    assert "DATABASE_URL" not in env
    assert env["OTHER_DB"] == "postgresql://app@db.example/staging"
