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
STATEMENTS_FUNCTION = f"{STATS_SCHEMA}.statements()"
ACTIVITY_FUNCTION = f"{STATS_SCHEMA}.activity()"
_STATEMENTS_SQL = r'''
-- pg_stat_statements'tan yalnızca DML girdileri (--workload). Sorgu metinleri araç tarafından
-- yalnızca bellekte, tablo adlarını bulmak için ayrıştırılır; snapshot'a yazılmaz. Sahibinin
-- diğer kullanıcıların sorgularını görebilmesi için superuser ya da pg_read_all_stats üyesi
-- olması gerekir.
CREATE OR REPLACE FUNCTION preflight_stats.statements()
    RETURNS TABLE (query text, calls bigint, total_exec_time double precision, age double precision)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $fn$
DECLARE
    ext_schema name;
BEGIN
    SELECT n.nspname INTO ext_schema
    FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
    WHERE e.extname = 'pg_stat_statements';
    IF ext_schema IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY EXECUTE format($q$
        SELECT s.query, s.calls, s.total_exec_time,
               extract(epoch FROM now() - s.stats_since)::float8
        FROM %I.pg_stat_statements s
        WHERE s.toplevel AND s.calls > 0
          AND s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND s.query ~* '^\s*(/\*.*?\*/\s*)*(select|insert|update|delete|merge|with|values|table)\M'
    $q$, ext_schema);
END
$fn$;
REVOKE ALL ON FUNCTION preflight_stats.statements() FROM PUBLIC;
'''
_ACTIVITY_SQL = r'''
-- Oturumların transaction yaşı ve durumu (--activity, 'preflight gate' için). Sorgu metni
-- döndürülmez. Sahibinin superuser ya da pg_read_all_stats üyesi olması gerekir.
CREATE OR REPLACE FUNCTION preflight_stats.activity()
    RETURNS TABLE (pid integer, usename name, application_name text, state text, backend_type text,
                   xact_age double precision)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $fn$
        SELECT a.pid, a.usename, a.application_name, a.state, a.backend_type,
               extract(epoch FROM now() - a.xact_start)::float8
        FROM pg_catalog.pg_stat_activity a
        WHERE a.datname = current_database() AND a.pid <> pg_catalog.pg_backend_pid()
    $fn$;
REVOKE ALL ON FUNCTION preflight_stats.activity() FROM PUBLIC;
'''
_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class RoleSqlError(ValueError):
    pass


def _check(name: str, what: str) -> str:
    if not _NAME.match(name):
        raise RoleSqlError(f"Geçersiz {what} adı: {name!r} (küçük harf, rakam ve '_' kullanın).")
    return name


def setup_role_sql(role: str = "preflight_ro", schemas: list[str] | None = None,
                   workload: bool = False, activity: bool = False) -> str:
    """The script an administrator runs once in the production database.

    ``workload``: also expose pg_stat_statements' DML entries (for lock impact estimates)
    through a SECURITY DEFINER function, instead of granting pg_read_all_stats, which would
    reveal every running query of every user (pg_stat_activity)."""
    role = _check(role, "rol")
    schemas = [_check(s, "şema") for s in schemas or []]
    allowed = "NULL::text[]" if not schemas else "ARRAY[" + ", ".join(f"'{s}'" for s in schemas) + "]::text[]"
    scope = "tüm şemalar" if not schemas else ", ".join(schemas)
    statements_sql = (_STATEMENTS_SQL if workload else "") + (_ACTIVITY_SQL if activity else "")
    statements_grant = (f", {STATEMENTS_FUNCTION}" if workload else "") + (f", {ACTIVITY_FUNCTION}" if activity else "")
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
{statements_sql}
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
GRANT EXECUTE ON FUNCTION {STATS_FUNCTION}, {SCHEMAS_FUNCTION}{statements_grant} TO {role};

COMMIT;
"""
