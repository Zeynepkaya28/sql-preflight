"""Shared fixtures. Database tests run against a real PostgreSQL 18 in Docker."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# the tests read Turkish messages, whatever the computer's language is; set before preflight builds the --help texts
os.environ["PREFLIGHT_DEFAULT_LANG"] = "tr"

FIXTURES = Path(__file__).parent / "fixtures"
PG_IMAGE = "postgres:18"


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def pg_container():
    if not _docker_available():
        pytest.skip("Docker erişilemiyor: PostgreSQL 18 testleri atlandı.")
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError:  # older testcontainers releases
        from testcontainers.postgres import PostgresContainer

    with PostgresContainer(PG_IMAGE, username="admin", password="admin", dbname="prod") as container:
        yield container


@pytest.fixture(scope="session")
def admin_dsn(pg_container) -> str:
    """Superuser DSN with the test schema loaded (plays the role of 'production')."""
    import psycopg

    dsn = pg_container.get_connection_url(driver=None)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "schema.sql").read_text(encoding="utf-8"))
        conn.execute("SELECT pg_stat_force_next_flush()")
        conn.execute("SELECT 1")
        conn.execute("ANALYZE shop.users, shop.orders, shop.order_items, shop.audit_log, shop.notes, shop.shipments, shop.reviews, shop.meas")
    return dsn


@pytest.fixture(scope="session")
def ro_role_dsn(pg_container, admin_dsn) -> str:
    """DSN of a role that may read shop.users only."""
    host = pg_container.get_container_host_ip()
    port = pg_container.get_exposed_port(5432)
    return f"postgresql://preflight_ro:preflight_ro@{host}:{port}/prod"


@pytest.fixture(scope="session")
def snapshot(admin_dsn):
    from preflight.metadata import take_snapshot

    return take_snapshot(admin_dsn, schemas=["shop"])


PROTOTYPES = Path(__file__).parent.parent / "prototypes"


@pytest.fixture(scope="session")
def app_dsn(admin_dsn) -> str:
    """'Production' with the larger prototype schema (app.*): 400k orders, skewed data."""
    import psycopg

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute((PROTOTYPES / "schema.sql").read_text(encoding="utf-8"))
        conn.execute((PROTOTYPES / "data.sql").read_text(encoding="utf-8"))
        conn.execute((FIXTURES / "app_extras.sql").read_text(encoding="utf-8"))
        conn.execute("REFRESH MATERIALIZED VIEW app.mv_country_totals")
        # ANALYZE samples 300 x (largest statistics target) rows at random; with a target that
        # covers every row the statistics are the same in every run. A random sample once made
        # a near-tie join flip in the shadow (B-tree height, see README "Shadow database").
        for table, rows in (("customers", 50_000), ("orders", 400_000), ("events", 50_000)):
            conn.execute(f"ALTER TABLE app.{table} ALTER COLUMN id SET STATISTICS {rows // 300 + 1}")
        for table in ("customers", "orders", "invoices", "audit", "events", "events_2025", "events_2026",
                      "mv_country_totals"):
            conn.execute(f"VACUUM ANALYZE app.{table}")
    return admin_dsn


@pytest.fixture(scope="session")
def app_snapshot(app_dsn):
    from preflight.metadata import take_snapshot

    return take_snapshot(app_dsn, schemas=["app"])


@pytest.fixture(scope="session")
def shadow_server(pg_container):
    from preflight.shadow import ShadowServer

    with ShadowServer() as server:
        yield server


@pytest.fixture
def app_shadow(shadow_server, app_snapshot):
    """A freshly built shadow database of the app schema (dropped after the test)."""
    from preflight.shadow import ShadowDatabase

    db = ShadowDatabase(shadow_server, app_snapshot).build()
    yield db
    db.drop()
