"""Randomized check of --verify-data against PostgreSQL 18.

Each seed builds a small schema (a plain table, a table with an inheritance child, or a partitioned
table, plus a referenced table), fills it with random rows (NULLs, repeated values, keys without a
parent) and picks one data-dependent statement. The verifier's answer is then compared with what
PostgreSQL 18 does when the statement really runs (in a transaction that is rolled back):

* DATA_VERIFIED for every count -> the statement must not fail on data (SQLSTATE class 23);
* DATA_VIOLATES  -> it must fail on data;
* and the verifier must say something (never a silent pass).

A statement that fails for a structural reason (SQLSTATE outside class 23, e.g. a unique constraint on
a partitioned table without the partition key) says nothing about the data and is skipped.

The seeds are fixed, so a failure is reproducible: the test id names the seed, and the assertion
message prints the schema, the data and the statement. PREFLIGHT_FUZZ_SEEDS raises the number of seeds.
"""

from __future__ import annotations

import os
import random
from dataclasses import dataclass

import psycopg
import pytest

from preflight.analyzers.pipeline import analyze_script
from preflight.analyzers.verify_data import DataVerifier
from preflight.metadata import connect_readonly, take_snapshot

SEEDS = range(int(os.environ.get("PREFLIGHT_FUZZ_SEEDS", "60")))
ANSWERS = {"DATA_VERIFIED", "DATA_VIOLATES", "DATA_NOT_VERIFIED", "DATA_NO_CHECK", "DATA_VIOLATES_NOW"}


@dataclass
class Case:
    schema: str
    shape: str
    setup: list[str]
    optional: list[str]      # setup statements PostgreSQL may refuse for this shape (they are just left out)
    statement: str

    def describe(self, applied: list[str]) -> str:
        return "\n".join([f"-- shape: {self.shape}", *applied, f"-- statement:\n{self.statement};"])


def _value(rng: random.Random, low: int, high: int, null: float) -> str:
    return "NULL" if rng.random() < null else str(rng.randint(low, high))


def make_case(seed: int) -> Case:
    rng = random.Random(seed)
    s = f"fz{seed}"
    shape = rng.choice(["plain", "inherit", "partitioned"])
    null, span = rng.choice([0.0, 0.1, 0.4]), rng.choice([3, 8, 40])
    setup = [f"DROP SCHEMA IF EXISTS {s} CASCADE", f"CREATE SCHEMA {s}",
             f"CREATE TABLE {s}.r (k int, k2 int)",
             f"CREATE UNIQUE INDEX r_k ON {s}.r (k)", f"CREATE UNIQUE INDEX r_kk ON {s}.r (k, k2)"]
    if shape == "partitioned":
        setup += [f"CREATE TABLE {s}.t (id int NOT NULL, a int, b int, c text) PARTITION BY RANGE (id)",
                  f"CREATE TABLE {s}.t_lo PARTITION OF {s}.t FOR VALUES FROM (MINVALUE) TO (50)",
                  f"CREATE TABLE {s}.t_hi PARTITION OF {s}.t FOR VALUES FROM (50) TO (MAXVALUE)"]
    else:
        setup.append(f"CREATE TABLE {s}.t (id int NOT NULL, a int, b int, c text)")
        if shape == "inherit":
            setup.append(f"CREATE TABLE {s}.t_child () INHERITS ({s}.t)")
    refs = sorted({rng.randint(0, span) for _ in range(rng.randint(0, span))})
    if refs:
        setup.append(f"INSERT INTO {s}.r VALUES " + ", ".join(f"({k}, {k % 3})" for k in refs))
    rows = []
    for i in range(rng.randint(0, 30)):
        rid = rng.randint(0, 99) if rng.random() < 0.2 else i * 3   # some repeated ids
        rows.append(f"({rid}, {_value(rng, 0, span, null)}, {_value(rng, 0, 2, null)}, "
                    f"{'NULL' if rng.random() < null else repr(rng.choice('xyz'))})")
    if rows:
        cut = rng.randint(0, len(rows))
        setup.append(f"INSERT INTO {s}.t VALUES " + ", ".join(rows[:cut] or rows))
        if shape == "inherit" and rows[cut:]:
            setup.append(f"INSERT INTO {s}.t_child VALUES " + ", ".join(rows[cut:]))
    optional = [f"ALTER TABLE {s}.t ADD CONSTRAINT fk_nv FOREIGN KEY (a) REFERENCES {s}.r (k) NOT VALID",
                f"ALTER TABLE {s}.t ADD CONSTRAINT nn_nv NOT NULL b NOT VALID"]

    only = "ONLY " if shape != "partitioned" and rng.random() < 0.3 else ""
    nnd = " NULLS NOT DISTINCT" if rng.random() < 0.3 else ""
    cols = rng.choice([["a"], ["a", "b"], ["id"], ["id", "a"], ["b", "c"]])
    if shape == "partitioned" and "id" not in cols and rng.random() < 0.7:
        cols = ["id", *cols]
    col_list = ", ".join(cols)
    statement = rng.choice([
        f"ALTER TABLE {only}{s}.t ALTER COLUMN {rng.choice(['a', 'b', 'c'])} SET NOT NULL",
        f"ALTER TABLE {s}.t ADD CONSTRAINT u UNIQUE{nnd} ({col_list})",
        f"ALTER TABLE {s}.t ADD PRIMARY KEY ({col_list})",
        f"CREATE UNIQUE INDEX t_u ON {only}{s}.t ({col_list}){nnd}",
        f"ALTER TABLE {s}.t ADD CONSTRAINT f FOREIGN KEY (a) REFERENCES {s}.r (k)",
        f"ALTER TABLE {s}.t ADD CONSTRAINT f FOREIGN KEY (a, b) REFERENCES {s}.r (k, k2) "
        f"{rng.choice(['', 'MATCH FULL', 'MATCH SIMPLE'])}",
        f"ALTER TABLE {s}.t ADD CONSTRAINT nn NOT NULL {rng.choice(['a', 'b', 'c'])}",
        f"ALTER TABLE {s}.t VALIDATE CONSTRAINT fk_nv",
        f"ALTER TABLE {s}.t VALIDATE CONSTRAINT nn_nv",
    ])
    if shape == "partitioned" and statement.startswith(f"CREATE UNIQUE INDEX t_u ON {s}"):
        if rng.random() < 0.3:
            statement = statement.replace(f" ON {s}.t", f" ON ONLY {s}.t")
    return Case(s, shape, setup, optional, statement)


def _run(dsn: str, sql: str) -> str | None:
    """None when the statement succeeds, else its SQLSTATE (the transaction is rolled back)."""
    with psycopg.connect(dsn) as conn:
        try:
            conn.execute(sql)
            return None
        except psycopg.Error as exc:
            return exc.sqlstate or "?"
        finally:
            conn.rollback()


@pytest.mark.postgres
@pytest.mark.parametrize("seed", SEEDS)
def test_verify_data_matches_postgres18(admin_dsn, seed):
    case = make_case(seed)
    applied: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for sql in case.setup:
            conn.execute(sql)
            applied.append(sql + ";")
        for sql in case.optional:
            try:
                conn.execute(sql)
                applied.append(sql + ";")
            except psycopg.Error:
                pass
    try:
        if "VALIDATE CONSTRAINT" in case.statement and not any(
                case.statement.split()[-1] in a for a in applied):
            pytest.skip("the NOT VALID constraint could not be created for this shape")
        snapshot = take_snapshot(admin_dsn, schemas=[case.schema], measure_throughput=False)
        with connect_readonly(admin_dsn) as conn:
            sa = analyze_script(case.statement + ";", snapshot, data_verifier=DataVerifier(conn)).statements[0]
        codes = {n.code for n in sa.notes if n.code.startswith("DATA_")}
        state = _run(admin_dsn, case.statement)
        where = case.describe(applied) + f"\n-- verifier: {sorted(codes)}  postgres: {state or 'ok'}"
        if state is not None and not state.startswith("23"):
            pytest.skip(f"structural failure {state}")
        assert codes & ANSWERS, "silent pass\n" + where
        # a statement can get several counts (a primary key: NULLs and duplicates); it is verified only
        # when every count is clean
        if codes & ANSWERS == {"DATA_VERIFIED"}:
            assert state is None, "verified, but PostgreSQL 18 failed on data\n" + where
        if "DATA_VIOLATES" in codes:
            assert state is not None, "violation reported, but PostgreSQL 18 succeeded\n" + where
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {case.schema} CASCADE")
