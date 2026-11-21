"""A disposable PostgreSQL 18 server in Docker that hosts shadow databases.

The container is configured so restored statistics stay untouched:
``autovacuum=off`` (autovacuum/ANALYZE would overwrite them, see
https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADMIN-STATSMOD).
Durability settings are relaxed because the server holds no data worth keeping.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
import time
import uuid

import psycopg

DEFAULT_IMAGE = "postgres:18"
_SERVER_ARGS = [
    "-c", "autovacuum=off",
    "-c", "fsync=off",
    "-c", "synchronous_commit=off",
    "-c", "full_page_writes=off",
    "-c", "max_connections=50",
]


class ShadowServerError(RuntimeError):
    pass


def _docker(*args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    if shutil.which("docker") is None:
        raise ShadowServerError("Docker bulunamadı: gölge veritabanı için Docker gerekir.")
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


class ShadowServer:
    """``with ShadowServer() as server: ...`` starts a container and removes it afterwards."""

    def __init__(self, image: str = DEFAULT_IMAGE, server_args: list[str] | None = None,
                 name_prefix: str = "preflight-shadow") -> None:
        self.image = image
        self.server_args = _SERVER_ARGS if server_args is None else server_args
        self.name = f"{name_prefix}-{uuid.uuid4().hex[:12]}"
        self.password = secrets.token_hex(16)
        self.port: int | None = None
        self.data_directory: str | None = None

    # -- lifecycle

    def start(self, timeout: float = 60) -> "ShadowServer":
        try:
            _docker(
                "run", "-d", "--rm", "--name", self.name,
                "-e", f"POSTGRES_PASSWORD={self.password}",
                "-p", "127.0.0.1::5432",
                "--label", "sql-preflight=shadow",
                self.image, *self.server_args,
            )
            mapping = _docker("port", self.name, "5432/tcp").stdout.strip().splitlines()[0]
            self.port = int(mapping.rsplit(":", 1)[1])
        except subprocess.CalledProcessError as exc:
            self.stop()
            raise ShadowServerError(f"Gölge container başlatılamadı: {exc.stderr.strip()}") from exc
        except subprocess.TimeoutExpired as exc:
            self.stop()  # the container may have been created even though the CLI timed out
            raise ShadowServerError(
                f"Docker {exc.timeout:.0f} sn içinde yanıt vermedi; Docker Desktop çalışıyor mu?") from exc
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
                return self
            except psycopg.OperationalError as exc:
                last_error = exc
                time.sleep(0.5)
        self.stop()
        raise ShadowServerError(f"Gölge sunucu {timeout:.0f} sn içinde hazır olmadı: {last_error}")

    def stop(self) -> None:
        _docker("rm", "-f", self.name, check=False)

    def __enter__(self) -> "ShadowServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- access

    def dsn(self, dbname: str) -> str:
        return f"postgresql://postgres:{self.password}@127.0.0.1:{self.port}/{dbname}"

    def set_file_size(self, relative_path: str, size: int) -> None:
        """Set the size of a relation data file inside the container (sparse when growing)."""
        path = f"{self.data_directory}/{relative_path}"
        try:
            _docker("exec", "-u", "postgres", self.name, "truncate", "-s", str(size), path)
        except subprocess.CalledProcessError as exc:
            raise ShadowServerError(f"{path} boyutlandırılamadı: {exc.stderr.strip()}") from exc

    def shrink_relation(self, relative_path: str) -> None:
        """Empty a heap file and all its segment files (``path``, ``path.1``, ...)."""
        path = f"{self.data_directory}/{relative_path}"
        script = f'for f in "{path}" "{path}".*; do [ -e "$f" ] && truncate -s 0 "$f"; done; true'
        _docker("exec", "-u", "postgres", self.name, "sh", "-c", script)
