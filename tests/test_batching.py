"""Batched UPDATE / DELETE: same end state as the original statement, in many transactions."""

from __future__ import annotations

import psycopg
import pytest

from preflight.analyzers import LiveExplainSource
from preflight.analyzers.batching import batched_alternative
from preflight.analyzers.pipeline import analyze_script
from preflight.metadata import connect_readonly, take_snapshot

pytestmark = pytest.mark.postgres
ROWS = 25_000


@pytest.fixture
def twins(admin_dsn):
    """Two identical tables: the original statement runs on one, the batched one on the other."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS bt CASCADE")
        conn.execute("CREATE SCHEMA bt")
        for name in ("a", "b"):
            conn.execute(f"CREATE TABLE bt.{name} (id bigint PRIMARY KEY, v int NOT NULL, s text)")
            conn.execute(f"INSERT INTO bt.{name} SELECT g, g % 7, CASE WHEN g % 3 = 0 THEN 'x' ELSE 'y' END "
                         f"FROM generate_series(1, {ROWS}) g")
            conn.execute(f"ANALYZE bt.{name}")
    yield take_snapshot(admin_dsn, schemas=["bt"])
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA bt CASCADE")


def _state(conn, table):
    return conn.execute(f"SELECT id, v, s FROM bt.{table} ORDER BY id").fetchall()


@pytest.mark.parametrize("statement", [
    "UPDATE bt.{t} SET v = v + 1 WHERE s = 'x'",                 # rows keep matching: no endless loop
    "UPDATE bt.{t} AS q SET s = 'z' WHERE q.v = 3 OR q.s = 'x'",  # alias + OR precedence
    "UPDATE bt.{t} SET v = v * 2",                               # no WHERE: every row exactly once
    "DELETE FROM bt.{t} WHERE v IN (1, 2) AND s = 'y'",
])
def test_batched_statement_has_the_same_effect(admin_dsn, twins, statement):
    alt = batched_alternative(statement.format(t="b"), twins.table("b", "bt"), ROWS, batch_size=1000)
    assert alt is not None
    notices: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.add_notice_handler(lambda d: notices.append(d.message_primary))
        conn.execute(statement.format(t="a"))
        conn.execute(alt.steps[0])
        assert _state(conn, "a") == _state(conn, "b")
    assert len(notices) >= 2   # committed in several turns, each one reported


def test_unsafe_statements_get_no_alternative(twins):
    table = twins.table("b", "bt")
    for sql in ["UPDATE bt.b SET id = id + 1", "DELETE FROM bt.b USING bt.a WHERE a.id = b.id",
                "UPDATE bt.b SET v = 1 WHERE id = 1 RETURNING id", "WITH x AS (SELECT 1) DELETE FROM bt.b"]:
        assert batched_alternative(sql, table, ROWS) is None, sql


def test_batched_block_refuses_to_run_inside_a_transaction(admin_dsn, twins):
    alt = batched_alternative("DELETE FROM bt.b WHERE s = 'x'", twins.table("b", "bt"), ROWS, batch_size=1000)
    with psycopg.connect(admin_dsn) as conn:   # not autocommit: an explicit transaction is open
        with pytest.raises(psycopg.errors.InvalidTransactionTermination):
            conn.execute(alt.steps[0])


def test_pipeline_offers_the_batch_for_large_dml(admin_dsn, twins):
    with connect_readonly(admin_dsn) as conn:
        sa = analyze_script("DELETE FROM bt.b WHERE s = 'y';", twins, LiveExplainSource(conn)).statements[0]
    finding = next(f for f in sa.migration.findings if f.code == "BATCH_ALTERNATIVE")
    assert finding.alternative.steps[0].startswith("-- DELETE")
    with connect_readonly(admin_dsn) as conn:
        small = analyze_script("DELETE FROM bt.b WHERE id = 5;", twins, LiveExplainSource(conn)).statements[0]
    assert small.migration is None or not any(f.code == "BATCH_ALTERNATIVE" for f in small.migration.findings)
