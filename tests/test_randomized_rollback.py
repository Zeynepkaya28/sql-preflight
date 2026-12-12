"""Randomized round trip of the IDE rollback script against PostgreSQL 18.

Each seed builds a parent / child (/ grandchild) schema with random FK actions (CASCADE, SET NULL,
SET DEFAULT, NO ACTION, RESTRICT for ON DELETE; CASCADE or NO ACTION for ON UPDATE), random rows with
NULLs, and a random script of one to three UPDATE / DELETE statements. The rollback script is built
from the live data, then - in a transaction that is rolled back - the script runs, the rollback
script runs, and every table must hold exactly the rows it held before.

The claim checked is the tool's own: a script whose every plan is supported and carries no warning
restores the data exactly. A plan that is not supported, or that warns (an earlier statement of the
script changes the same rows, a trigger, ...), must explain itself with a note; it is not round-tripped.
A script PostgreSQL itself rejects (a RESTRICT violation, say) is skipped.

Seeds are fixed; the test id names the seed and the message prints the schema and the script.
PREFLIGHT_FUZZ_SEEDS raises the number of seeds.
"""

from __future__ import annotations

import os
import random

import psycopg
import pytest

from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.common import Severity
from preflight.metadata import connect_readonly, take_snapshot
from preflight.parser import parse

SEEDS = range(int(os.environ.get("PREFLIGHT_FUZZ_SEEDS", "60")))


def make_case(seed: int) -> tuple[str, list[str], list[str], list[str]]:
    """(schema, setup, tables, script statements)"""
    rng = random.Random(seed)
    s = f"rz{seed}"
    on_delete = rng.choice(["CASCADE", "SET NULL", "SET DEFAULT", "NO ACTION", "RESTRICT"])
    on_update = rng.choice(["CASCADE", "NO ACTION"])
    grandchild = rng.random() < 0.5
    setup = [f"DROP SCHEMA IF EXISTS {s} CASCADE", f"CREATE SCHEMA {s}",
             f"CREATE TABLE {s}.p (id int PRIMARY KEY, a int, b text, g int GENERATED ALWAYS AS (a * 2) STORED)",
             f"CREATE TABLE {s}.c (id int PRIMARY KEY, p_id int DEFAULT 0 REFERENCES {s}.p (id) "
             f"ON DELETE {on_delete} ON UPDATE {on_update}, v int)"]
    tables = ["p", "c"]
    if grandchild:
        setup.append(f"CREATE TABLE {s}.gc (id int PRIMARY KEY, c_id int REFERENCES {s}.c (id) "
                     f"ON DELETE {rng.choice(['CASCADE', 'SET NULL'])}, w text)")
        tables.append("gc")
    n = rng.randint(1, 15)
    parents = list(range(0, n))
    setup.append(f"INSERT INTO {s}.p (id, a, b) VALUES " + ", ".join(
        f"({i}, {'NULL' if rng.random() < 0.2 else rng.randint(0, 9)}, "
        f"{'NULL' if rng.random() < 0.2 else repr(rng.choice(['x', 'y', 'it''s', 'z z']))})" for i in parents))
    kids = rng.randint(0, 20)
    if kids:
        setup.append(f"INSERT INTO {s}.c VALUES " + ", ".join(
            f"({i}, {'NULL' if rng.random() < 0.15 else rng.choice(parents)}, {rng.randint(0, 9)})"
            for i in range(kids)))
        grandkids = rng.randint(0, 15)
        if grandchild and grandkids:
            setup.append(f"INSERT INTO {s}.gc VALUES " + ", ".join(
                f"({i}, {rng.randrange(kids)}, 'w{i}')" for i in range(grandkids)))

    def where(col: str) -> str:
        return rng.choice([f"{col} < {rng.randint(0, 9)}", f"{col} IS NULL", f"{col} = {rng.randint(0, 9)}",
                           f"id IN ({rng.randint(0, 14)}, {rng.randint(0, 14)})", "true"])

    choices = [   # (weight, statement); a key update is refused (ROLLBACK_KEY_UPDATE), so it is rarer
        (3, lambda: f"DELETE FROM {s}.p WHERE {where('a')}"),
        (3, lambda: f"UPDATE {s}.p SET a = coalesce(a, 0) + 1, b = 'u' WHERE {where('a')}"),
        (1, lambda: f"UPDATE {s}.p SET id = id + 100 WHERE {where('a')}"),
        (3, lambda: f"DELETE FROM {s}.c WHERE {where('v')}"),
        (3, lambda: f"UPDATE {s}.c SET p_id = NULL, v = v + 1 WHERE {where('v')}"),
    ]
    length = rng.choices([1, 2, 3], weights=[6, 3, 1])[0]
    script = [rng.choices([f for _, f in choices], weights=[w for w, _ in choices])[0]() for _ in range(length)]
    return s, setup, tables, script


def _state(conn, schema: str, tables: list[str]) -> dict[str, list[str]]:
    return {t: sorted(r[0] for r in conn.execute(f"SELECT x::text FROM {schema}.{t} x")) for t in tables}


def _body(script: str) -> str:
    return "\n".join(l for l in script.splitlines() if l.strip() not in {"BEGIN;", "COMMIT;"})


@pytest.mark.postgres
@pytest.mark.parametrize("seed", SEEDS)
def test_rollback_round_trip(admin_dsn, seed):
    schema, setup, tables, script = make_case(seed)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for sql in setup:
            conn.execute(sql)
    where = "\n".join([*(f"{x};" for x in setup), "-- script:", *(f"{x};" for x in script)])
    try:
        snapshot = take_snapshot(admin_dsn, schemas=[schema], measure_throughput=False)
        with connect_readonly(admin_dsn) as conn:
            package = RollbackBuilder(conn, snapshot, Resolver(snapshot), 10_000).build(
                parse(";\n".join(script) + ";").statements)
        for plan in package.plans:
            if not plan.supported:
                assert plan.notes, f"unsupported without a reason\n{where}"
        exact = all(p.supported for p in package.plans) and not any(
            n.severity in (Severity.WARNING, Severity.ERROR) for p in package.plans for n in p.notes) \
            and not any(n.severity in (Severity.WARNING, Severity.ERROR) for n in package.notes
                        if n.code != "BACKUP_POINT_IN_TIME")   # every package: the backup is of one moment
        with psycopg.connect(admin_dsn) as conn:
            before = _state(conn, schema, tables)
            try:
                for sql in script:
                    conn.execute(sql)
            except psycopg.Error as exc:
                conn.rollback()
                pytest.skip(f"PostgreSQL rejects the script: {exc.sqlstate}")
            if not exact:
                conn.rollback()
                pytest.skip("not claimed exact: " + ", ".join(sorted({n.code for p in package.plans for n in p.notes})))
            try:
                conn.execute(_body(package.script))
            except psycopg.Error as exc:
                conn.rollback()
                pytest.fail(f"the rollback script failed: {exc}\n{where}\n-- rollback:\n{package.script}")
            after = _state(conn, schema, tables)
            conn.rollback()
        assert after == before, f"not restored\n{where}\n-- rollback:\n{package.script}"
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
