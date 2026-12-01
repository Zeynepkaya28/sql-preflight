"""Read-only connections to the production database.

Guarantees (each one verified after connecting, the connection is refused otherwise):

* ``default_transaction_read_only = on`` is set both as a startup option and with
  ``SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY``. In a read-only
  transaction PostgreSQL rejects INSERT/UPDATE/DELETE/MERGE, COPY FROM, all
  CREATE/ALTER/DROP, COMMENT, GRANT/REVOKE, TRUNCATE and EXPLAIN ANALYZE of those:
  https://www.postgresql.org/docs/18/sql-set-transaction.html
  https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-DEFAULT-TRANSACTION-READ-ONLY
* The connection runs in autocommit mode, so every catalog query is its own short
  read-only transaction. Locks taken by size functions (``pg_relation_size`` opens
  the relation with AccessShareLock) are released immediately instead of being held
  for the whole snapshot, where they could queue behind and block a production DDL.
* ``lock_timeout`` and ``statement_timeout`` bound how long we can wait on production.

``default_transaction_read_only`` is a safety net against bugs in this tool, not a
security boundary: a session could turn it off. Use a database role without write
privileges for real isolation (see README).
"""

from __future__ import annotations

from preflight.i18n import msg

import psycopg
from psycopg import conninfo as pg_conninfo

APPLICATION_NAME = "sql-preflight"
DEFAULT_LOCK_TIMEOUT = "1s"
DEFAULT_STATEMENT_TIMEOUT = "30s"


class ReadOnlyViolation(RuntimeError):
    """Raised when a connection could not be verified as read-only."""


def _build_conninfo(dsn: str, lock_timeout: str, statement_timeout: str, connect_timeout: int) -> str:
    params = pg_conninfo.conninfo_to_dict(dsn)
    ours = (
        "-c default_transaction_read_only=on"
        f" -c lock_timeout={lock_timeout}"
        f" -c statement_timeout={statement_timeout}"
    )
    existing = params.get("options")
    params["options"] = f"{existing} {ours}" if existing else ours
    params.setdefault("application_name", APPLICATION_NAME)
    params.setdefault("connect_timeout", str(connect_timeout))
    return pg_conninfo.make_conninfo(**params)


def connect_readonly(
    dsn: str,
    *,
    lock_timeout: str = DEFAULT_LOCK_TIMEOUT,
    statement_timeout: str = DEFAULT_STATEMENT_TIMEOUT,
    connect_timeout: int = 10,
) -> psycopg.Connection:
    """Open a connection that is verified to be read-only before it is returned."""
    conn = psycopg.connect(
        _build_conninfo(dsn, lock_timeout, statement_timeout, connect_timeout),
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            # Repeat at session level: some poolers drop startup ``options``.
            cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            cur.execute(
                "SELECT current_setting('default_transaction_read_only'),"
                "       current_setting('transaction_read_only')"
            )
            default_ro, tx_ro = cur.fetchone()
        if default_ro != "on" or tx_ro != "on":
            raise ReadOnlyViolation(
                msg("Bağlantı salt-okunur hale getirilemedi "
                f"(default_transaction_read_only={default_ro}, transaction_read_only={tx_ro}).", "Could not make the connection read-only "
f"(default_transaction_read_only={default_ro}, transaction_read_only={tx_ro}).")
            )
    except BaseException:
        conn.close()
        raise
    return conn
