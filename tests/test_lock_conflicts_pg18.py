"""The lock conflict table (lock_catalog.CONFLICTS) measured on a real PostgreSQL 18 server.

The table is copied from the docs, "Explicit Locking", Table 13.2 "Conflicting Lock Modes":
https://www.postgresql.org/docs/18/explicit-locking.html#TABLE-LOCK-COMPATIBILITY
These tests take every pair of modes in two sessions, so a typo in the copy shows up as a failure:
one session holds mode A with LOCK TABLE, the other asks for mode B with NOWAIT, which fails at
once with lock_not_available (55P03) when B conflicts with A (sql-lock.html: "NOWAIT: Specifies
that LOCK TABLE should not wait for any conflicting locks to be released"). Locks of one session
never conflict with each other, hence the two sessions.

They also check the names pg_locks uses for each mode, which preflight gate maps back to modes.
"""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors

from preflight.analyzers.lock_catalog import CONFLICTS, LockMode
from preflight.gate import _PG_LOCK_MODES

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def table(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.lock_matrix")
        conn.execute("CREATE TABLE public.lock_matrix (id int)")
    yield "public.lock_matrix"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE public.lock_matrix")


def _measured(admin_dsn: str, table: str) -> dict[LockMode, set[LockMode]]:
    out: dict[LockMode, set[LockMode]] = {}
    with psycopg.connect(admin_dsn) as holder, psycopg.connect(admin_dsn) as asker:
        for held in LockMode:
            holder.execute(f"LOCK TABLE {table} IN {held.label} MODE")
            out[held] = set()
            for wanted in LockMode:
                try:
                    asker.execute(f"LOCK TABLE {table} IN {wanted.label} MODE NOWAIT")
                except errors.LockNotAvailable:
                    out[held].add(wanted)
                asker.rollback()
            holder.rollback()
    return out


def test_every_pair_of_modes_conflicts_as_the_table_says(admin_dsn, table):
    measured = _measured(admin_dsn, table)
    wrong = [f"{held.label} held, {wanted.label} asked: table says "
             f"{'conflict' if wanted in CONFLICTS[held] else 'no conflict'}, PostgreSQL 18 "
             f"{'conflicts' if wanted in measured[held] else 'does not'}"
             for held in LockMode for wanted in LockMode
             if (wanted in CONFLICTS[held]) != (wanted in measured[held])]
    assert not wrong, "\n".join(wrong)


def test_pg_locks_names_map_back_to_the_same_mode(admin_dsn, table):
    with psycopg.connect(admin_dsn) as holder, psycopg.connect(admin_dsn, autocommit=True) as observer:
        pid = holder.info.backend_pid
        for mode in LockMode:
            holder.execute(f"LOCK TABLE {table} IN {mode.label} MODE")
            names = [r[0] for r in observer.execute(
                "SELECT mode FROM pg_locks WHERE pid = %s AND locktype = 'relation' "
                "AND relation = %s::regclass", (pid, table)).fetchall()]
            holder.rollback()
            assert len(names) == 1, (mode, names)
            assert _PG_LOCK_MODES[names[0]] is mode, (mode, names[0])
