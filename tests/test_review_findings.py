"""Fixes from a static review: snapshot trust, redaction of expression statistics, file modes."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import psycopg
import pytest

from preflight.shadow.database import ShadowDatabase
from preflight.shadow.ddl import DdlStep


# ----------------------------------------------------------------- snapshot trust

class _Admin:
    """Records statements; the step SQL fails while the runner role is set."""

    def __init__(self) -> None:
        self.role_set = False
        self.ran_as_superuser: list[str] = []

    def execute(self, sql: str, *args):
        if sql.startswith("SET ROLE"):
            self.role_set = True
        elif sql == "RESET ROLE":
            self.role_set = False
        elif self.role_set:
            raise psycopg.errors.InsufficientPrivilege("permission denied")
        else:
            self.ran_as_superuser.append(sql)


def _db(fallback: bool) -> tuple[ShadowDatabase, _Admin]:
    db = ShadowDatabase.__new__(ShadowDatabase)
    db.server = SimpleNamespace(runner_role="runner", superuser_fallback=fallback)
    db.admin = _Admin()
    return db, db.admin


STEP = DdlStep("function", "public.f", "CREATE FUNCTION public.f() RETURNS int LEAKPROOF LANGUAGE sql AS 'SELECT 1'")


def test_docker_shadow_retries_as_superuser():
    db, admin = _db(fallback=True)
    db._create(STEP)
    assert admin.ran_as_superuser == [STEP.sql]


def test_external_shadow_never_runs_snapshot_sql_as_superuser():
    db, admin = _db(fallback=False)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        db._create(STEP)
    assert admin.ran_as_superuser == [] and admin.role_set is False


def test_server_defaults():
    from preflight.shadow import ExternalShadowServer

    assert ExternalShadowServer("postgresql://u@h/postgres").superuser_fallback is False
    assert ExternalShadowServer("postgresql://u@h/postgres").allowed_extensions == frozenset()
    assert ExternalShadowServer("postgresql://u@h/postgres",
                                allowed_extensions=["PostGIS", " "]).allowed_extensions == {"postgis"}


# ----------------------------------------------------------------- redaction

@pytest.mark.postgres
def test_redact_strips_expression_index_stats_of_a_matching_column(snapshot):
    from preflight.metadata.redact import redact_snapshot

    snap = copy.deepcopy(snapshot)
    users = next(t for t in snap.tables if t.qualified == "shop.users")
    idx = next(i for i in users.indexes if i.name == "users_email_lower")
    assert any(s.most_common_vals or s.histogram_bounds for s in idx.stats), "fixture needs expression stats"
    redact_snapshot(snap, ["shop.users.email"])
    assert all(s.most_common_vals is None and s.histogram_bounds is None for s in idx.stats)
    # an index on other columns keeps its values
    others = [i for i in users.indexes if i.definition and "email" not in i.definition and i.stats]
    for i in others:
        assert i.stats == next(x for x in next(t for t in snapshot.tables if t.qualified == "shop.users").indexes
                               if x.name == i.name).stats


# ----------------------------------------------------------------- lock levels of storage parameters

@pytest.mark.parametrize("option, mode", [
    ("vacuum_truncate = false", "SHARE UPDATE EXCLUSIVE"),
    ("vacuum_index_cleanup = off", "SHARE UPDATE EXCLUSIVE"),
    ("log_autovacuum_min_duration = 10", "SHARE UPDATE EXCLUSIVE"),
    ("user_catalog_table = true", "ACCESS EXCLUSIVE"),
])
def test_storage_parameter_locks(option, mode):
    """As measured in pg_locks on PostgreSQL 18.7."""
    from preflight.analyzers.lock_catalog import alter_subcommand_lock
    from preflight.parser import parse

    sub = parse(f"ALTER TABLE t SET ({option});").statements[0].ddl.subcommands[0]
    assert alter_subcommand_lock(sub.raw_type, sub.details).mode.label == mode


# ----------------------------------------------------------------- private files

def test_write_private_creates_owner_only_files(tmp_path):
    import os
    import stat
    import sys

    from preflight.common import write_private

    path = tmp_path / "snap.json"
    path.write_text("old", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(path, 0o700)   # broader than 0600 (but private): write_private must narrow it
    write_private(path, "yeni ğ")
    assert path.read_text(encoding="utf-8") == "yeni ğ"
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ----------------------------------------------------------------- CLI error mapping

def test_only_input_errors_exit_with_2(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from preflight import cli
    from preflight.cli import EXIT_INPUT_ERROR, app

    bad = tmp_path / "snap.json"
    bad.write_text('{"format_version": -1}', encoding="utf-8")
    sql = tmp_path / "m.sql"
    sql.write_text("SELECT 1;", encoding="utf-8")
    result = CliRunner().invoke(app, ["check", str(sql), "--snapshot", str(bad)])
    assert result.exit_code == EXIT_INPUT_ERROR

    def broken(*a, **k):
        raise ValueError("a bug, not bad input")

    monkeypatch.setattr("preflight.analyzers.analyze_script", broken)
    result = CliRunner().invoke(app, ["check", str(sql)])
    assert result.exit_code != EXIT_INPUT_ERROR and isinstance(result.exception, ValueError)


def test_verify_data_without_dsn_fails_before_any_snapshot(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from preflight import cli
    from preflight.cli import EXIT_INPUT_ERROR, app

    called = []
    monkeypatch.setattr(cli, "_snapshot", lambda *a, **k: called.append(1))
    sql = tmp_path / "m.sql"
    sql.write_text("SELECT 1;", encoding="utf-8")
    result = CliRunner().invoke(app, ["check", str(sql), "--verify-data", "--snapshot", str(sql)])
    assert result.exit_code == EXIT_INPUT_ERROR and called == []


@pytest.mark.postgres
def test_external_shadow_creates_only_trusted_extensions(shadow_server):
    """Without the superuser fallback an extension is created as the runner role (owner of the
    database): trusted ones work, dblink (not trusted) is refused."""
    import uuid

    from preflight.shadow.ddl import qi

    name = f"shadow_ext_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(shadow_server.dsn("postgres"), autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {qi(name)} OWNER {qi(shadow_server.runner_role)} TEMPLATE template0")
    try:
        with psycopg.connect(shadow_server.dsn(name), autocommit=True) as admin:
            db = ShadowDatabase.__new__(ShadowDatabase)
            db.server = SimpleNamespace(runner_role=shadow_server.runner_role, superuser_fallback=False)
            db.admin = admin
            db._create(DdlStep("extension", "pg_trgm", "CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db._create(DdlStep("extension", "dblink", "CREATE EXTENSION IF NOT EXISTS dblink"))
            installed = {r[0] for r in admin.execute("SELECT extname FROM pg_extension")}
            assert "pg_trgm" in installed and "dblink" not in installed
            # --shadow-allow-extension dblink: the user names it, so it is created as superuser
            db.server = SimpleNamespace(runner_role=shadow_server.runner_role, superuser_fallback=False,
                                        allowed_extensions=frozenset({"dblink"}))
            db._create(DdlStep("extension", "dblink", "CREATE EXTENSION IF NOT EXISTS dblink"))
            installed = {r[0] for r in admin.execute("SELECT extname FROM pg_extension")}
            assert "dblink" in installed
    finally:
        with psycopg.connect(shadow_server.dsn("postgres"), autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {qi(name)} WITH (FORCE)")


def test_verify_data_does_not_count_a_table_of_unknown_size_under_a_budget():
    """A partitioned table whose size could not be measured must not pass the --verify-max-mb
    check as 0 MB."""
    from preflight.analyzers.verify_data import DataVerifier, _Check

    class _NoQueries:
        def __getattr__(self, name):
            raise AssertionError(f"production was queried ({name})")

    table = SimpleNamespace(qualified="app.ev", kind="p", size_bytes=None, total_size_bytes=None, relpages=0)
    check = _Check("nulls", table, ["at"], "SET NOT NULL")
    verifier = DataVerifier(_NoQueries(), budget_mb=100)
    note = verifier._run(None, check)
    assert note.code == "DATA_NOT_VERIFIED" and "--verify-max-mb" in note.message
    assert verifier.read_mb == 0.0
    # a plain table without a measured size still falls back to relpages
    assert DataVerifier(_NoQueries())._size_mb(_Check("nulls", SimpleNamespace(
        qualified="app.t", kind="r", size_bytes=None, total_size_bytes=None, relpages=128), ["a"], "x")) == 1.0


@pytest.mark.postgres
def test_snapshot_captures_function_volatility_of_extension_and_c_functions(admin_dsn):
    from preflight.metadata import take_snapshot

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp" SCHEMA public')
        conn.execute("CREATE SCHEMA IF NOT EXISTS volx")
        conn.execute("CREATE OR REPLACE FUNCTION volx.f(int) RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT $1'")
        conn.execute("CREATE OR REPLACE FUNCTION volx.f(text) RETURNS int LANGUAGE sql STABLE AS 'SELECT 1'")
    try:
        snap = take_snapshot(admin_dsn, schemas=["volx"])
        vol = snap.function_volatility
        assert vol["public.uuid_generate_v4/0"] == "v"        # C function of an extension
        assert vol["volx.f/1"] == "s"                         # the most volatile of same-arity overloads
        assert vol["pg_catalog.age/1"] == "s"                 # age(x) uses current_date
        assert vol["pg_catalog.age/2"] == "i"
        assert vol["pg_catalog.random/0"] == "v" and vol["pg_catalog.lower/1"] == "i"
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS volx CASCADE")
            conn.execute('DROP EXTENSION IF EXISTS "uuid-ossp"')


def test_write_private_refuses_a_symlink(tmp_path):
    import os

    from preflight.common import InputError, write_private

    target = tmp_path / "elsewhere.json"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "backup.json"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be created here")
    with pytest.raises(InputError):
        write_private(link, "production rows")
    assert target.read_text(encoding="utf-8") == "keep"
