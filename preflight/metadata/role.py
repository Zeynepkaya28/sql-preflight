"""SQL for a least-privilege snapshot role (``preflight setup-role``).

``pg_stats`` only shows rows for columns the *current user* may SELECT
(https://www.postgresql.org/docs/18/view-pg-stats.html), so a plain snapshot role
needs SELECT on every table: it could read row data even though the tool never does.

Instead, a small ``SECURITY DEFINER`` function, owned by the administrator who runs the
generated script, returns the ``pg_stats`` rows. The snapshot role gets EXECUTE on that
function and nothing else: no SELECT on any table. Everything else a snapshot reads
(pg_class, pg_attribute, pg_index, pg_constraint, pg_proc, pg_stat_all_tables,
pg_settings, ...) is readable by every role.
See https://www.postgresql.org/docs/18/sql-createfunction.html#SQL-CREATEFUNCTION-SECURITY
for why ``search_path`` is pinned on the function.

The tool never runs this script itself (it never writes to production); an
administrator reviews and runs it.
"""

from __future__ import annotations

import re

STATS_SCHEMA = "preflight_stats"
STATS_FUNCTION = f"{STATS_SCHEMA}.pg_stats()"
SCHEMAS_FUNCTION = f"{STATS_SCHEMA}.visible_schemas()"
_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class RoleSqlError(ValueError):
    pass


def _check(name: str, what: str) -> str:
    if not _NAME.match(name):
        raise RoleSqlError(f"Geçersiz {what} adı: {name!r} (küçük harf, rakam ve '_' kullanın).")
    return name


def setup_role_sql(role: str = "preflight_ro", schemas: list[str] | None = None) -> str:
    """The script an administrator runs once in the production database."""
    role = _check(role, "rol")
    schemas = [_check(s, "şema") for s in schemas or []]
    allowed = "NULL::text[]" if not schemas else "ARRAY[" + ", ".join(f"'{s}'" for s in schemas) + "]::text[]"
    scope = "tüm şemalar" if not schemas else ", ".join(schemas)
    return f"""\
-- SQL PreFlight: en az yetkili snapshot rolü ({role}; istatistik kapsamı: {scope}).
--
-- Canlı veritabanında bir kez, superuser (veya pg_read_all_data üyesi) bir rolle çalıştırın:
--   psql -d <veritabanı> -v ON_ERROR_STOP=1 -f preflight-role.sql
-- Ardından parolayı ayrıca verin:  ALTER ROLE {role} PASSWORD '...';
--
-- {role} hiçbir tabloda SELECT yetkisi almaz; satır verisi okuyamaz. pg_stats satırlarını
-- yalnızca aşağıdaki SECURITY DEFINER fonksiyonu üzerinden görür. Not: pg_stats'taki
-- most_common_vals / histogram_bounds tablodan örneklenmiş değerlerdir; hassas kolonlar
-- için 'preflight snapshot --redact' kullanın.

BEGIN;

CREATE SCHEMA IF NOT EXISTS {STATS_SCHEMA};
REVOKE ALL ON SCHEMA {STATS_SCHEMA} FROM PUBLIC;

-- Hangi şemaların istatistikleri verilir (NULL = tümü).
CREATE OR REPLACE FUNCTION {SCHEMAS_FUNCTION} RETURNS text[]
    LANGUAGE sql IMMUTABLE
    SET search_path = pg_catalog, pg_temp
    AS $fn$ SELECT {allowed} $fn$;

CREATE OR REPLACE FUNCTION {STATS_FUNCTION} RETURNS SETOF pg_catalog.pg_stats
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $fn$
        SELECT s.*
        FROM pg_catalog.pg_stats s
        WHERE s.schemaname NOT IN ('pg_catalog', 'information_schema', '{STATS_SCHEMA}')
          AND s.schemaname NOT LIKE 'pg\\_toast%'
          AND s.schemaname NOT LIKE 'pg\\_temp\\_%'
          AND ({SCHEMAS_FUNCTION} IS NULL OR s.schemaname = ANY ({SCHEMAS_FUNCTION}))
    $fn$;

REVOKE ALL ON FUNCTION {STATS_FUNCTION}, {SCHEMAS_FUNCTION} FROM PUBLIC;

DO $do$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN
        CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO {role}', current_database());
END
$do$;

ALTER ROLE {role} SET default_transaction_read_only = on;
GRANT USAGE ON SCHEMA {STATS_SCHEMA} TO {role};
GRANT EXECUTE ON FUNCTION {STATS_FUNCTION}, {SCHEMAS_FUNCTION} TO {role};

COMMIT;
"""
