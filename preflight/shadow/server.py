"""A disposable PostgreSQL 18 server in Docker that hosts shadow databases.

The container is configured so restored statistics stay untouched:
``autovacuum=off`` (autovacuum/ANALYZE would overwrite them, see
https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADMIN-STATSMOD).
Durability settings are relaxed because the server holds no data worth keeping.

Sandbox: the shadow database executes SQL taken from the analyzed script (a pull request
in CI), so that SQL is treated as untrusted:

* It runs as ``preflight_runner``, a separate *login* role without superuser rights
  (no ``COPY ... PROGRAM``, no server file access, no untrusted languages; see
  https://www.postgresql.org/docs/18/predefined-roles.html). ``SET ROLE`` on a
  superuser session would not be enough: the analyzed SQL could simply ``RESET ROLE``.
* The container runs without Linux capabilities except the few the official image's
  entrypoint needs to hand the data directory to the ``postgres`` user and drop to it,
  with ``no-new-privileges`` and a process limit.
"""

from __future__ import annotations

from preflight.i18n import msg

import os
import secrets
import shutil
import subprocess
import time
import uuid
from urllib.parse import urlparse

import psycopg
from psycopg import sql

DEFAULT_IMAGE = "postgres:18"
RUNNER_ROLE = "preflight_runner"
# A role default is only a first line of defence: the analyzed SQL can change its own
# statement_timeout, so ShadowDatabase also cancels runaway statements from outside.
RUNNER_STATEMENT_TIMEOUT = "120s"
_SANDBOX_ARGS = [
    "--cap-drop", "ALL",
    # docker-entrypoint.sh: chown/chmod of PGDATA and /var/run/postgresql, then gosu postgres
    "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
    "--cap-add", "SETUID", "--cap-add", "SETGID",
    "--security-opt", "no-new-privileges",
    "--pids-limit", "512",
]
_SERVER_ARGS = [
    "-c", "autovacuum=off",
    "-c", "fsync=off",
    "-c", "synchronous_commit=off",
    "-c", "full_page_writes=off",
    "-c", "max_connections=50",
]


class ShadowServerError(RuntimeError):
    pass


def in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.environ.get("PREFLIGHT_IN_CONTAINER") == "1"


def docker_endpoint(docker_host: str | None = None, container: bool | None = None) -> tuple[str | None, str | None]:
    """(host to connect to, -p publish spec) for the Docker daemon in use.

    * Locally the port is published on loopback only.
    * With a remote daemon (``DOCKER_HOST=tcp://docker:2375``, e.g. GitLab's docker:dind
      service) the container's port lives on that host: published there, reached by that name.
    * Inside a container that talks to the host's daemon through its socket (the published
      SQL PreFlight image), the host's loopback is not reachable: nothing is published and the
      shadow container is reached directly by its IP on a shared network: (None, None).
    """
    docker_host = os.environ.get("DOCKER_HOST", "") if docker_host is None else docker_host
    container = in_container() if container is None else container
    if docker_host.startswith("tcp://"):
        host = urlparse(docker_host).hostname
        if host and host not in {"localhost", "127.0.0.1", "::1"}:
            return host, "5432"
    if container:
        return None, None
    return "127.0.0.1", "127.0.0.1::5432"


def _own_network() -> list[str]:
    """``--network <name>`` of the container we run in, so the shadow is reachable by IP.

    Docker sets a container's hostname to its short id; when that cannot be inspected the
    default bridge is used, which also works when this container is on it."""
    try:
        out = _docker("inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}",
                      os.environ.get("HOSTNAME", ""), timeout=10).stdout.split()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return []
    return ["--network", out[0]] if out else []


def _docker(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    if shutil.which("docker") is None:
        raise ShadowServerError(msg("Docker bulunamadı: gölge veritabanı için Docker gerekir.", "Docker not found: the shadow database needs Docker."))
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


class ShadowServer:
    """``with ShadowServer() as server: ...`` starts a container and removes it afterwards."""

    def __init__(self, image: str = DEFAULT_IMAGE, server_args: list[str] | None = None,
                 name_prefix: str = "preflight-shadow") -> None:
        self.image = image
        self.server_args = _SERVER_ARGS if server_args is None else server_args
        self.name = f"{name_prefix}-{uuid.uuid4().hex[:12]}"
        self.password = secrets.token_hex(16)
        self.runner_password = secrets.token_hex(16)
        self.port: int | None = None
        self.host, self._publish = docker_endpoint()
        self.data_directory: str | None = None
        self.runner_role = RUNNER_ROLE
        self.notes: list = []
        # a throwaway container: an object the runner role cannot create may be retried as superuser
        self.superuser_fallback = True

    # -- lifecycle

    def start(self, timeout: float = 60) -> "ShadowServer":
        try:
            placement = ["-p", self._publish] if self._publish else _own_network()
            _docker(
                "run", "-d", "--rm", "--name", self.name,
                "-e", f"POSTGRES_PASSWORD={self.password}",
                *placement,
                "--label", "sql-preflight=shadow",
                *_SANDBOX_ARGS,
                self.image, *self.server_args,
            )
            if self._publish:
                mapping = _docker("port", self.name, "5432/tcp").stdout.strip().splitlines()[0]
                self.port = int(mapping.rsplit(":", 1)[1])
            else:
                fmt = "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}"
                self.host = _docker("inspect", "-f", fmt, self.name).stdout.split()[0]
                self.port = 5432
        except subprocess.CalledProcessError as exc:
            self.stop()
            raise ShadowServerError(msg(f"Gölge container başlatılamadı: {exc.stderr.strip()}", f"Could not start the shadow container: {exc.stderr.strip()}")) from exc
        except subprocess.TimeoutExpired as exc:
            self.stop()  # the container may have been created even though the CLI timed out
            raise ShadowServerError(
                msg(f"Docker {exc.timeout:.0f} sn içinde yanıt vermedi; Docker Desktop çalışıyor mu?", f"Docker did not respond within {exc.timeout:.0f} s; is Docker Desktop running?")) from exc
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with psycopg.connect(self.dsn("postgres"), connect_timeout=2, autocommit=True) as conn:
                    self.data_directory = conn.execute("SHOW data_directory").fetchone()[0]
                # the entrypoint restarts the server once after initdb; make sure we are past it
                time.sleep(0.5)
                with psycopg.connect(self.dsn("postgres"), connect_timeout=2, autocommit=True) as conn:
                    conn.execute("SELECT 1")
                    self._create_runner_role(conn)
                return self
            except psycopg.OperationalError as exc:
                last_error = exc
                time.sleep(0.5)
        self.stop()
        raise ShadowServerError(msg(f"Gölge sunucu {timeout:.0f} sn içinde hazır olmadı: {last_error}", f"The shadow server was not ready within {timeout:.0f} s: {last_error}"))

    def _create_runner_role(self, conn: psycopg.Connection) -> None:
        conn.execute(sql.SQL(
            "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
        ).format(sql.Identifier(RUNNER_ROLE), sql.Literal(self.runner_password)))
        conn.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
            sql.Identifier(RUNNER_ROLE), sql.Literal(RUNNER_STATEMENT_TIMEOUT)))

    def stop(self) -> None:
        _docker("rm", "-f", self.name, check=False)

    def __enter__(self) -> "ShadowServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- access

    def dsn(self, dbname: str) -> str:
        """Superuser connection: only for building the shadow database, never for analyzed SQL."""
        return f"postgresql://postgres:{self.password}@{self.host}:{self.port}/{dbname}"

    def runner_dsn(self, dbname: str) -> str:
        """Unprivileged connection that runs the analyzed (untrusted) SQL."""
        return f"postgresql://{self.runner_role}:{self.runner_password}@{self.host}:{self.port}/{dbname}"

    def set_file_size(self, relative_path: str, size: int) -> None:
        """Set the size of a relation data file inside the container (sparse when growing)."""
        path = f"{self.data_directory}/{relative_path}"
        try:
            _docker("exec", "-u", "postgres", self.name, "truncate", "-s", str(size), path)
        except subprocess.CalledProcessError as exc:
            raise ShadowServerError(msg(f"{path} boyutlandırılamadı: {exc.stderr.strip()}", f"Could not resize {path}: {exc.stderr.strip()}")) from exc

    def shrink_relation(self, relative_path: str) -> None:
        """Empty a heap file and all its segment files (``path``, ``path.1``, ...)."""
        path = f"{self.data_directory}/{relative_path}"
        script = f'for f in "{path}" "{path}".*; do [ -e "$f" ] && truncate -s 0 "$f"; done; true'
        _docker("exec", "-u", "postgres", self.name, "sh", "-c", script)


# ----------------------------------------------------------------- without Docker

_SYSTEM_DATABASES = ("postgres", "template0", "template1")


class ExternalShadowServer:
    """A PostgreSQL 18 server the user provides instead of a Docker container (``--shadow-dsn``).

    It must be a dedicated, empty server: the shadow executes SQL from the analyzed script and
    resizes data files, so ``start`` refuses a server that holds any user table or any database
    other than the system ones (and leftover ``shadow_*`` databases of earlier runs), a standby,
    a server that is not PostgreSQL 18, and a connection that is not a superuser. Shadow databases
    are created from ``template0``, so objects added to ``template1`` never reach the shadow.

    Data files are sized with ``COPY ... TO PROGRAM 'truncate -s ...'``: the command runs on the
    server host as the operating-system user that runs PostgreSQL, which owns the data
    directory; it needs superuser rights (or pg_execute_server_program).
    https://www.postgresql.org/docs/18/sql-copy.html
    So the server must run on a host that has ``truncate`` (Linux, macOS, WSL).

    A per-run runner role (``preflight_runner_<random>``) is created, and on ``stop`` the
    shadow databases it owns and the role itself are dropped.
    """

    def __init__(self, dsn: str, allowed_extensions=()) -> None:
        from psycopg.conninfo import conninfo_to_dict

        self._dsn = dsn
        self._params = conninfo_to_dict(dsn)
        self.runner_role = f"{RUNNER_ROLE}_{uuid.uuid4().hex[:10]}"
        self.runner_password = secrets.token_hex(16)
        self.host = self._params.get("host")
        self.port = int(self._params.get("port") or 5432)
        self.data_directory: str | None = None
        self.notes: list = []
        # never on a server the user runs: a tampered snapshot could otherwise run superuser-only SQL
        # (COPY ... TO PROGRAM) on that host. Objects the runner role cannot create are reported.
        self.superuser_fallback = False
        # The one exception the user asks for by name (--shadow-allow-extension postgis): CREATE EXTENSION
        # runs the extension's own script from the server's files, as superuser, for these names only.
        self.allowed_extensions = frozenset(e.strip().lower() for e in allowed_extensions if e.strip())
        self._started = False

    def start(self) -> "ExternalShadowServer":
        try:
            with psycopg.connect(self.dsn(self._params.get("dbname") or "postgres"), autocommit=True,
                                 connect_timeout=10) as conn:
                self._check(conn)
                self.data_directory = conn.execute("SHOW data_directory").fetchone()[0]
                self._probe(conn)
                conn.execute(sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(self.runner_role), sql.Literal(self.runner_password)))
                conn.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                    sql.Identifier(self.runner_role), sql.Literal(RUNNER_STATEMENT_TIMEOUT)))
                self._started = True
                if conn.execute("SHOW autovacuum").fetchone()[0] == "on":
                    from preflight.common import Note, Severity

                    self.notes.append(Note("SHADOW_AUTOVACUUM_ON", msg(
                        "Gölge sunucuda autovacuum açık: geri yüklenen istatistikleri ANALYZE ile ezebilir. "
                        "Gölge sunucuyu autovacuum=off ile çalıştırın.",
                        "autovacuum is on in the shadow server: ANALYZE may overwrite the restored statistics. "
                        "Run the shadow server with autovacuum=off."), Severity.WARNING))
        except psycopg.Error as exc:
            raise ShadowServerError(msg(f"Gölge sunucuya bağlanılamadı: {str(exc).splitlines()[0]}",
                                        f"Could not use the shadow server: {str(exc).splitlines()[0]}")) from exc
        return self

    def _check(self, conn: psycopg.Connection) -> None:
        def refuse(tr: str, en: str) -> None:
            raise ShadowServerError(msg(f"--shadow-dsn reddedildi: {tr}", f"--shadow-dsn refused: {en}"))

        version = int(conn.execute("SHOW server_version_num").fetchone()[0])
        if version // 10000 != 18:
            refuse(f"sunucu PostgreSQL 18 değil (server_version_num={version}).",
                   f"the server is not PostgreSQL 18 (server_version_num={version}).")
        if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            refuse("bağlantı süper kullanıcı değil; gölgeyi kurmak (rol, veritabanı, dosya boyutları) için gerekir.",
                   "the connection is not a superuser; building the shadow (role, database, file sizes) needs one.")
        if conn.execute("SELECT pg_is_in_recovery()").fetchone()[0]:
            refuse("sunucu bir yedek (standby).", "the server is a standby.")
        others = [r[0] for r in conn.execute(
            "SELECT datname FROM pg_database WHERE NOT (datname = ANY(%s)) AND datname NOT LIKE 'shadow\\_%%' "
            "ORDER BY datname", (list(_SYSTEM_DATABASES),)).fetchall()]
        tables = conn.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p', 'm', 'f') AND n.nspname <> 'information_schema' "
            "AND n.nspname NOT LIKE 'pg\\_%%'").fetchone()[0]
        if others or tables:
            what_tr = f"başka veritabanları var ({', '.join(others)})" if others else f"{tables} kullanıcı tablosu var"
            what_en = f"it has other databases ({', '.join(others)})" if others else f"it has {tables} user table(s)"
            refuse(f"sunucu boş değil: {what_tr}. Gölge, analiz edilen SQL'i çalıştırır ve veri dosyalarını "
                   "boyutlandırır; yalnızca bu iş için ayrılmış boş bir PostgreSQL 18 sunucusu verin.",
                   f"the server is not empty: {what_en}. The shadow runs the analyzed SQL and resizes data "
                   "files; give it an empty PostgreSQL 18 server set aside for this.")

    def _program(self, conn: psycopg.Connection, command: str) -> None:
        conn.execute(sql.SQL("COPY (SELECT 1 WHERE false) TO PROGRAM {}").format(sql.Literal(command)))

    def _probe(self, conn: psycopg.Connection) -> None:
        import shlex

        probe = shlex.quote(f"{self.data_directory}/preflight_probe_{uuid.uuid4().hex[:8]}")
        try:
            self._program(conn, f"truncate -s 8192 {probe} && rm -f {probe}")
        except psycopg.Error as exc:
            raise ShadowServerError(msg(
                f"Gölge sunucuda 'truncate' çalıştırılamadı ({str(exc).splitlines()[0]}); sunucu Linux/macOS üzerinde olmalı.",
                f"Could not run 'truncate' on the shadow server ({str(exc).splitlines()[0]}); the server must run on Linux/macOS.")) from exc

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            with psycopg.connect(self.dsn("postgres"), autocommit=True, connect_timeout=10) as conn:
                owned = [r[0] for r in conn.execute(
                    "SELECT datname FROM pg_database WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = %s)",
                    (self.runner_role,)).fetchall()]
                for name in owned:
                    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
                conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(self.runner_role)))
        except psycopg.Error:
            pass

    def __enter__(self) -> "ExternalShadowServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def dsn(self, dbname: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(self._dsn, dbname=dbname)

    def runner_dsn(self, dbname: str) -> str:
        from psycopg.conninfo import make_conninfo

        return make_conninfo(self._dsn, dbname=dbname, user=self.runner_role, password=self.runner_password)

    def set_file_size(self, relative_path: str, size: int) -> None:
        import shlex

        path = shlex.quote(f"{self.data_directory}/{relative_path}")
        try:
            with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
                self._program(conn, f"truncate -s {int(size)} {path}")
        except psycopg.Error as exc:
            raise ShadowServerError(msg(f"{relative_path} boyutlandırılamadı: {exc}", f"Could not resize {relative_path}: {exc}")) from exc

    def shrink_relation(self, relative_path: str) -> None:
        import shlex

        path = shlex.quote(f"{self.data_directory}/{relative_path}")
        with psycopg.connect(self.dsn("postgres"), autocommit=True) as conn:
            self._program(conn, f'for f in {path} {path}.*; do [ -e "$f" ] && truncate -s 0 "$f"; done; true')
