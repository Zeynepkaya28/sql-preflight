"""Capture a schema + statistics snapshot from a (production) database.

Only system catalogs and statistics views are queried; no user table is ever
scanned. References (PostgreSQL 18 docs):

* pg_class:        https://www.postgresql.org/docs/18/catalog-pg-class.html
  (``reltuples = -1`` means the table has never been vacuumed/analyzed;
  ``relallfrozen`` is new in PostgreSQL 18)
* pg_stats:        https://www.postgresql.org/docs/18/view-pg-stats.html
  (only rows for columns the current user may read are visible; a least-privilege
  role reads them through the SECURITY DEFINER function of ``preflight setup-role``,
  see role.py)
* pg_trigger:      https://www.postgresql.org/docs/18/catalog-pg-trigger.html
  (``tgtype`` bit layout: src/include/catalog/pg_trigger.h, TRIGGER_TYPE_*)
* pg_constraint:   https://www.postgresql.org/docs/18/catalog-pg-constraint.html
  (``conenforced`` is new in PostgreSQL 18)
"""

from __future__ import annotations

from preflight.i18n import msg

import datetime as dt
from typing import Any, Callable, Iterable

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from preflight import __version__
from preflight.common import FK_ACTIONS, Note, Severity
from preflight.metadata.connection import connect_readonly
from preflight.metadata.role import SCHEMAS_FUNCTION, SEQUENCES_FUNCTION, STATS_FUNCTION, STATS_SCHEMA
from preflight.metadata.workload import capture_workload
from preflight.metadata.models import (
    SNAPSHOT_FORMAT_VERSION,
    Column,
    ColumnStats,
    Constraint,
    Dependency,
    EventTrigger,
    ExtendedStatistic,
    Extension,
    ForeignKey,
    Function,
    Index,
    Publication,
    Rule,
    Sequence,
    SequenceUsage,
    ServerInfo,
    Snapshot,
    Table,
    Trigger,
    UserType,
    View,
)

MIN_SUPPORTED_VERSION_NUM = 180000

# pg_trigger.tgtype bits, src/include/catalog/pg_trigger.h
_TRIGGER_TYPE_ROW = 1 << 0
_TRIGGER_TYPE_BEFORE = 1 << 1
_TRIGGER_TYPE_INSERT = 1 << 2
_TRIGGER_TYPE_DELETE = 1 << 3
_TRIGGER_TYPE_UPDATE = 1 << 4
_TRIGGER_TYPE_TRUNCATE = 1 << 5
_TRIGGER_TYPE_INSTEAD = 1 << 6


# pg_rewrite.ev_type codes
_RULE_EVENTS = {"1": "SELECT", "2": "UPDATE", "3": "INSERT", "4": "DELETE"}
_UPDATABLE = {8: "INSERT", 4: "UPDATE", 16: "DELETE"}       # pg_relation_is_updatable

# Planner-relevant settings outside the "Query Tuning" categories.
_EXTRA_SETTINGS = [
    "work_mem",
    "maintenance_work_mem",
    "max_parallel_workers",
    "max_parallel_workers_per_gather",
    "max_parallel_maintenance_workers",
    "block_size",
    "lock_timeout",
    "statement_timeout",
    "deadlock_timeout",
    "max_locks_per_transaction",
    "search_path",
    # not planner inputs: disk / WAL estimates (resources.py)
    "wal_level",
    # transaction ID wraparound (wraparound.py)
    "autovacuum_freeze_max_age",
    "autovacuum_multixact_freeze_max_age",
    "vacuum_failsafe_age",
    "vacuum_multixact_failsafe_age",
    "max_wal_size",
]

_SYSTEM_SCHEMA_FILTER = """
    n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND n.nspname NOT LIKE 'pg\\_toast%%'
    AND n.nspname NOT LIKE 'pg\\_temp\\_%%'
    AND n.nspname <> 'preflight_stats'
    AND (%(schemas)s::text[] IS NULL OR n.nspname = ANY(%(schemas)s::text[]))
"""


def decode_trigger_type(tgtype: int) -> tuple[str, list[str], str]:
    """Return (timing, events, level) from pg_trigger.tgtype."""
    if tgtype & _TRIGGER_TYPE_INSTEAD:
        timing = "INSTEAD OF"
    elif tgtype & _TRIGGER_TYPE_BEFORE:
        timing = "BEFORE"
    else:
        timing = "AFTER"
    events = [
        name
        for bit, name in (
            (_TRIGGER_TYPE_INSERT, "INSERT"),
            (_TRIGGER_TYPE_UPDATE, "UPDATE"),
            (_TRIGGER_TYPE_DELETE, "DELETE"),
            (_TRIGGER_TYPE_TRUNCATE, "TRUNCATE"),
        )
        if tgtype & bit
    ]
    level = "ROW" if tgtype & _TRIGGER_TYPE_ROW else "STATEMENT"
    return timing, events, level


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, (dt.datetime, dt.date)) else value


def _fetch(conn: psycopg.Connection, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params or {})
        return cur.fetchall()


# --------------------------------------------------------------------------- queries


def _server_info(conn: psycopg.Connection) -> ServerInfo:
    row = _fetch(
        conn,
        """
        SELECT current_setting('server_version')          AS version,
               current_setting('server_version_num')::int AS version_num,
               current_database()                          AS database,
               pg_is_in_recovery()                         AS in_recovery,
               current_setting('block_size')::int          AS block_size,
               current_user::text                          AS current_user,
               (SELECT age(d.datfrozenxid) FROM pg_database d WHERE d.datname = current_database()) AS xid_age,
               (SELECT mxid_age(d.datminmxid) FROM pg_database d WHERE d.datname = current_database()) AS mxid_age
        """,
    )[0]
    return ServerInfo(**row)


def _settings(conn: psycopg.Connection) -> dict[str, dict[str, Any]]:
    rows = _fetch(
        conn,
        """
        SELECT name, setting, unit, category, context
        FROM pg_settings
        WHERE category LIKE 'Query Tuning%%' OR name = ANY(%(extra)s)
        ORDER BY name
        """,
        {"extra": _EXTRA_SETTINGS},
    )
    return {r["name"]: {"setting": r["setting"], "unit": r["unit"], "context": r["context"]} for r in rows}


def _stats_function_available(conn: psycopg.Connection) -> bool:
    """Whether ``preflight setup-role``'s SECURITY DEFINER stats function can be used."""
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s AND p.proname IN ('pg_stats', 'visible_schemas') AND p.pronargs = 0
            GROUP BY n.oid HAVING count(*) = 2
               AND bool_and(has_function_privilege(p.oid, 'EXECUTE'))
               AND has_schema_privilege(n.oid, 'USAGE'))
        """, (STATS_SCHEMA,)).fetchone()
    return bool(row[0])


def _tables(conn: psycopg.Connection, schemas: list[str] | None, version_num: int,
            stats_via_function: bool = False) -> list[dict[str, Any]]:
    relallfrozen = "c.relallfrozen" if version_num >= 180000 else "NULL::int"
    can_read_stats = "has_table_privilege(c.oid, 'SELECT')"
    if stats_via_function:
        can_read_stats = (f"({can_read_stats} OR {SCHEMAS_FUNCTION} IS NULL "
                          f"OR n.nspname = ANY({SCHEMAS_FUNCTION}))")
    return _fetch(
        conn,
        f"""
        SELECT c.oid,
               n.nspname AS schema,
               c.relname AS name,
               c.relkind AS kind,
               c.relpersistence AS persistence,
               CASE WHEN c.relkind = 'm' THEN c.relispopulated END AS populated,
               c.reltuples,
               c.relpages,
               c.relallvisible,
               {relallfrozen} AS relallfrozen,
               CASE WHEN c.relkind IN ('r', 'm') THEN age(c.relfrozenxid) END AS xid_age,
               CASE WHEN c.relkind IN ('r', 'm') THEN mxid_age(c.relminmxid) END AS mxid_age,
               c.relispartition AS is_partition,
               c.relreplident AS replica_identity,
               coalesce(c.reloptions, '{{}}') AS reloptions,
               (SELECT pn.nspname || '.' || pc.relname
                  FROM pg_inherits i
                  JOIN pg_class pc ON pc.oid = i.inhparent
                  JOIN pg_namespace pn ON pn.oid = pc.relnamespace
                 WHERE i.inhrelid = c.oid
                 LIMIT 1) AS parent,
               ARRAY(SELECT cn.nspname || '.' || cc.relname
                       FROM pg_inherits i
                       JOIN pg_class cc ON cc.oid = i.inhrelid
                       JOIN pg_namespace cn ON cn.oid = cc.relnamespace
                      WHERE i.inhparent = c.oid AND NOT cc.relispartition AND cc.relpersistence <> 't'
                      ORDER BY 1) AS inheritance_children,
               {can_read_stats} AS can_read_stats,
               s.last_analyze, s.last_autoanalyze,
               s.n_live_tup, s.n_dead_tup, s.n_mod_since_analyze
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
        WHERE c.relkind IN ('r', 'p', 'm', 'f') AND {_SYSTEM_SCHEMA_FILTER}
        ORDER BY n.nspname, c.relname
        """,
        {"schemas": schemas},
    )


# Several catalog functions take AccessShareLock on the relation they describe, so
# they wait while a DDL holds ACCESS EXCLUSIVE on it. Verified on PostgreSQL 18
# (tests/test_metadata.py::test_locked_table_does_not_block_snapshot):
#   lock:     pg_relation_size, pg_total_relation_size, pg_get_indexdef,
#             pg_get_expr (column defaults), pg_get_constraintdef (CHECK)
#   no lock:  pg_get_constraintdef (PK/FK/NOT NULL), pg_get_triggerdef,
#             pg_get_statisticsobjdef, format_type, has_table_privilege,
#             pg_stats, pg_stat_all_tables
# Queries that use the locking functions go through _fetch_lock_tolerant(): with a
# short lock_timeout a locked relation fails fast, is retried alone, and if it is
# still locked it is described with a lock-free query (deparsed text = NULL).


def _fetch_lock_tolerant(
    conn: psycopg.Connection,
    query: Callable[..., list[dict[str, Any]]],
    oids: list[int],
    *args: Any,
) -> tuple[list[dict[str, Any]], set[int]]:
    """Run ``query(conn, oids, *args, safe=False)``; returns (rows, locked oids)."""
    if not oids:
        return [], set()
    try:
        return query(conn, oids, *args, safe=False), set()
    except pg_errors.LockNotAvailable:
        pass
    rows: list[dict[str, Any]] = []
    locked: set[int] = set()
    for oid in oids:
        try:
            rows.extend(query(conn, [oid], *args, safe=False))
        except pg_errors.LockNotAvailable:
            locked.add(oid)
            rows.extend(query(conn, [oid], *args, safe=True))
    return rows, locked


def _sizes(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    """Exact on-disk sizes; in safe mode NULL (caller estimates from relpages).

    A partitioned table or index has no storage of its own (pg_relation_size is 0), so its size is
    the sum over the leaf partitions of its whole tree, in any schema (pg_partition_tree,
    https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-INFO-PARTITION).
    """
    if safe:
        return [{"oid": oid, "size": None, "total": None} for oid in oids]
    return _fetch(
        conn,
        """
        SELECT c.oid,
               CASE WHEN c.relkind IN ('p', 'I') THEN
                    (SELECT coalesce(sum(pg_relation_size(t.relid)), 0)::bigint
                     FROM pg_partition_tree(c.oid) t WHERE t.isleaf)
                    ELSE pg_relation_size(c.oid) END AS size,
               CASE WHEN c.relkind IN ('p', 'I') THEN
                    (SELECT coalesce(sum(pg_total_relation_size(t.relid)), 0)::bigint
                     FROM pg_partition_tree(c.oid) t WHERE t.isleaf)
                    ELSE pg_total_relation_size(c.oid) END AS total
        FROM pg_class c WHERE c.oid = ANY(%(oids)s)
        """,
        {"oids": oids},
    )


def _columns(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    default = "NULL::text" if safe else "pg_get_expr(d.adbin, d.adrelid)"
    return _fetch(
        conn,
        f"""
        SELECT a.attrelid AS oid, a.attname AS name, a.attnum,
               format_type(a.atttypid, a.atttypmod) AS type,
               a.attnotnull AS not_null,
               {default} AS default,
               d.adbin IS NOT NULL AS has_default,
               NULLIF(a.attgenerated, '') AS generated,
               NULLIF(a.attidentity, '') AS identity,
               a.attstattarget::int AS stats_target,
               CASE WHEN a.attcollation <> 0 AND a.attcollation <> t.typcollation
                    THEN quote_ident(cn.nspname) || '.' || quote_ident(co.collname) END AS collation
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_collation co ON co.oid = a.attcollation
        LEFT JOIN pg_namespace cn ON cn.oid = co.collnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = ANY(%(oids)s) AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attrelid, a.attnum
        """,
        {"oids": oids},
    )


def _indexes(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    definition = "NULL::text" if safe else "pg_get_indexdef(i.indexrelid)"
    return _fetch(
        conn,
        f"""
        SELECT i.indrelid AS table_oid,
               i.indexrelid AS index_oid,
               (SELECT con.conname FROM pg_constraint con
                 WHERE con.conindid = i.indexrelid AND con.conrelid = i.indrelid
                   AND con.contype IN ('p', 'u', 'x') LIMIT 1) AS constraint,
               ic.relname AS name,
               n.nspname AS schema,
               {definition} AS definition,
               am.amname AS method,
               ARRAY(
                   SELECT a.attname
                   FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                   LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                   ORDER BY k.ord
               ) AS columns,
               i.indnkeyatts AS n_key_columns,
               i.indisunique AS is_unique,
               i.indisprimary AS is_primary,
               i.indisvalid AS is_valid,
               i.indisready AS is_ready,
               i.indpred IS NOT NULL AS is_partial,
               EXISTS (SELECT 1 FROM pg_inherits ih WHERE ih.inhrelid = i.indexrelid) AS is_inherited,
               i.indisreplident AS is_replica_identity,
               ic.reltuples, ic.relpages
        FROM pg_index i
        JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = ic.relnamespace
        JOIN pg_am am ON am.oid = ic.relam
        WHERE i.indrelid = ANY(%(oids)s)
        ORDER BY i.indrelid, ic.relname
        """,
        {"oids": oids},
    )


def _constraints(
    conn: psycopg.Connection, oids: list[int], version_num: int, safe: bool = False
) -> list[dict[str, Any]]:
    enforced = "con.conenforced" if version_num >= 180000 else "true"
    definition = "NULL::text" if safe else "pg_get_constraintdef(con.oid)"
    return _fetch(
        conn,
        f"""
        SELECT con.conrelid AS oid, con.conname AS name, con.contype AS type,
               {definition} AS definition,
               con.convalidated AS validated, {enforced} AS enforced, con.conislocal AS is_local
        FROM pg_constraint con
        WHERE con.conrelid = ANY(%(oids)s)
        ORDER BY con.conrelid, con.conname
        """,
        {"oids": oids},
    )


def _foreign_keys(conn: psycopg.Connection, oids: list[int], version_num: int) -> list[dict[str, Any]]:
    enforced = "con.conenforced" if version_num >= 180000 else "true"
    # ON DELETE SET NULL / SET DEFAULT (col, ...): PG15+
    # https://www.postgresql.org/docs/18/catalog-pg-constraint.html
    delete_set = """CASE WHEN cardinality(con.confdelsetcols) > 0 THEN
               ARRAY(SELECT a.attname
                       FROM unnest(con.confdelsetcols) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                      ORDER BY k.ord) END""" if version_num >= 150000 else "NULL::text[]"
    return _fetch(
        conn,
        f"""
        SELECT con.conname AS name,
               n.nspname AS schema, c.relname AS table,
               ARRAY(SELECT a.attname
                       FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                      ORDER BY k.ord) AS columns,
               rn.nspname AS ref_schema, rc.relname AS ref_table,
               ARRAY(SELECT a.attname
                       FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
                       JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
                      ORDER BY k.ord) AS ref_columns,
               con.confdeltype, con.confupdtype,
               con.condeferrable AS deferrable, con.condeferred AS initially_deferred,
               con.convalidated AS validated, {enforced} AS enforced,
               con.conparentid <> 0 AS is_inherited,
               pg_get_constraintdef(con.oid) AS definition,
               {delete_set} AS delete_set_columns,
               -- the FK's internal ON DELETE trigger on the referenced table (tgtype bit 8 =
               -- DELETE); DISABLE TRIGGER ALL on that table sets it to D, and it does not fire
               (SELECT bool_and(t.tgenabled IN ('O', 'A'))
                  FROM pg_trigger t
                 WHERE t.tgconstraint = con.oid AND t.tgrelid = con.confrelid AND t.tgisinternal
                   AND (t.tgtype::int & 8) <> 0) AS delete_trigger_enabled,
               (SELECT ic.relname FROM pg_class ic WHERE ic.oid = con.conindid) AS ref_index
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class rc ON rc.oid = con.confrelid
        JOIN pg_namespace rn ON rn.oid = rc.relnamespace
        WHERE con.contype = 'f'
          AND (con.conrelid = ANY(%(oids)s) OR con.confrelid = ANY(%(oids)s))
        ORDER BY n.nspname, c.relname, con.conname
        """,
        {"oids": oids},
    )


def _triggers(conn: psycopg.Connection, oids: list[int]) -> list[dict[str, Any]]:
    # Internal triggers (FK enforcement) are excluded; FKs are captured separately.
    return _fetch(
        conn,
        """
        SELECT t.tgrelid AS oid, t.tgname AS name, t.tgtype::int AS tgtype,
               t.tgenabled AS enabled, t.tgconstraint <> 0 AS is_constraint_trigger,
               pg_get_triggerdef(t.oid) AS definition,
               pn.nspname || '.' || p.proname AS function,
               l.lanname AS function_language,
               p.prosrc AS function_source
        FROM pg_trigger t
        JOIN pg_proc p ON p.oid = t.tgfoid
        JOIN pg_namespace pn ON pn.oid = p.pronamespace
        JOIN pg_language l ON l.oid = p.prolang
        WHERE t.tgrelid = ANY(%(oids)s) AND NOT t.tgisinternal
        ORDER BY t.tgrelid, t.tgname
        """,
        {"oids": oids},
    )


def _trigger(row: dict[str, Any]) -> Trigger:
    timing, events, level = decode_trigger_type(row["tgtype"])
    return Trigger(name=row["name"], timing=timing, events=events, level=level, enabled=row["enabled"],
                   is_constraint_trigger=row["is_constraint_trigger"], definition=row["definition"], function=row["function"],
                   function_language=row["function_language"], function_source=row["function_source"])


def _rule(row: dict[str, Any]) -> Rule:
    return Rule(name=row["name"], event=_RULE_EVENTS.get(row["event"], row["event"]), definition=row["definition"])


def _rules(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    definition = "NULL::text" if safe else "pg_get_ruledef(r.oid)"
    return _fetch(
        conn,
        f"""
        SELECT r.ev_class AS oid, r.rulename AS name, r.ev_type AS event,
               {definition} AS definition
        FROM pg_rewrite r
        WHERE r.ev_class = ANY(%(oids)s) AND r.rulename <> '_RETURN'
        ORDER BY r.ev_class, r.rulename
        """,
        {"oids": oids},
    )


def _stats(conn: psycopg.Connection, schemas: list[str] | None,
           via_function: bool = False) -> list[dict[str, Any]]:
    # Array columns are cast to text: their element type varies per column
    # (anyarray) and the text form is what the stats import functions accept.
    source = STATS_FUNCTION if via_function else "pg_stats"
    return _fetch(
        conn,
        f"""
        SELECT s.schemaname, s.tablename, s.attname, s.inherited,
               s.null_frac, s.avg_width, s.n_distinct,
               s.most_common_vals::text       AS most_common_vals,
               s.most_common_freqs,
               s.histogram_bounds::text       AS histogram_bounds,
               s.correlation,
               s.most_common_elems::text      AS most_common_elems,
               s.most_common_elem_freqs,
               s.elem_count_histogram,
               s.range_length_histogram::text AS range_length_histogram,
               s.range_empty_frac,
               s.range_bounds_histogram::text AS range_bounds_histogram
        FROM {source} s
        JOIN pg_namespace n ON n.nspname = s.schemaname
        WHERE {_SYSTEM_SCHEMA_FILTER}
        ORDER BY s.schemaname, s.tablename, s.attname, s.inherited
        """,
        {"schemas": schemas},
    )


def _relation_defs(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    """Partition key / bound and materialized view query (these deparse functions lock)."""
    if safe:
        key = bound = view = "NULL::text"
    else:
        key = "CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END"
        bound = "CASE WHEN c.relispartition THEN pg_get_expr(c.relpartbound, c.oid) END"
        view = "CASE WHEN c.relkind = 'm' THEN pg_get_viewdef(c.oid) END"
    return _fetch(
        conn,
        f"""
        SELECT c.oid, {key} AS partition_key, {bound} AS partition_bound, {view} AS view_definition
        FROM pg_class c
        WHERE c.oid = ANY(%(oids)s) AND (c.relkind IN ('p', 'm') OR c.relispartition)
        """,
        {"oids": oids},
    )


def _views(conn: psycopg.Connection, oids: list[int], safe: bool = False) -> list[dict[str, Any]]:
    """pg_relation_is_updatable is what information_schema.views reads is_updatable and is_insertable_into from
    (https://www.postgresql.org/docs/18/infoschema-views.html), INSTEAD OF triggers included here. Its bits are
    1 << CmdType: UPDATE 2, INSERT 3, DELETE 4 (src/include/nodes/nodes.h)."""
    definition = "NULL::text" if safe else "pg_get_viewdef(c.oid)"
    updatable = "NULL::int" if safe else "pg_relation_is_updatable(c.oid, true)"
    return _fetch(
        conn,
        f"""
        SELECT c.oid, n.nspname AS schema, c.relname AS name, {definition} AS definition, {updatable} AS updatable
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = ANY(%(oids)s)
        ORDER BY c.oid
        """,
        {"oids": oids},
    )


def _names(conn: psycopg.Connection, schemas: list[str] | None) -> dict[str, Any]:
    """The names a statement can refer to. pg_roles, pg_tablespace and pg_policy can be read by every role
    (https://www.postgresql.org/docs/18/view-pg-roles.html). Objects with an OID below 16384 are PostgreSQL's own
    (FirstNormalObjectId, src/include/access/transam.h)."""
    system = r"('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_toast%%' AND n.nspname NOT LIKE 'pg\_temp\_%%'"
    # the types whose operators and casts are judged (literals.py): PostgreSQL's and enums
    ours = "({0} < 16384 OR EXISTS (SELECT 1 FROM pg_type e WHERE e.oid = {0} AND e.typtype = 'e'))"
    policies = _fetch(conn, f"""
        SELECT n.nspname || '.' || c.relname AS relation, array_agg(p.polname::text ORDER BY p.polname) AS names
        FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {_SYSTEM_SCHEMA_FILTER}
        GROUP BY 1 ORDER BY 1
        """, {"schemas": schemas})
    row = _fetch(conn, rf"""
        SELECT ARRAY(SELECT rolname::text FROM pg_roles ORDER BY 1) AS roles,
               ARRAY(SELECT spcname::text FROM pg_tablespace ORDER BY 1) AS tablespaces,
               ARRAY(SELECT n.nspname || '.' || t.typname FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
                     WHERE NOT EXISTS (SELECT 1 FROM pg_type e WHERE e.typarray = t.oid)
                       AND (t.typtype <> 'c' OR n.nspname NOT IN {system}) ORDER BY 1) AS type_names,
               ARRAY(SELECT DISTINCT n.nspname || '.' || p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                     WHERE p.prokind IN ('a', 'p') ORDER BY 1) AS other_functions,
               ARRAY(SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE n.nspname NOT IN {system} ORDER BY 1) AS relation_names,
               ARRAY(SELECT n.nspname::text FROM pg_namespace n WHERE n.nspname NOT IN {system} ORDER BY 1) AS schema_names,
               EXISTS (SELECT 1 FROM pg_operator o WHERE o.oid >= 16384 AND {ours.format('o.oprleft')} AND {ours.format('o.oprright')}
                       AND oprname IN ('=', '<>', '<', '>', '<=', '>=', '~~', '!~~', '~~*', '!~~*', '~', '!~', '~*', '!~*'))
                 OR EXISTS (SELECT 1 FROM pg_cast c WHERE c.oid >= 16384 AND {ours.format('c.castsource')} AND {ours.format('c.casttarget')}) AS own_operators,
               EXISTS (SELECT 1 FROM pg_operator o WHERE o.oid >= 16384 AND {ours.format('o.oprleft')} AND {ours.format('o.oprright')}
                       AND oprname IN ('+', '-', '*', '/', '%%', '||')
                       AND NOT (oprname = '%%' AND oprleft = 'text'::regtype)) AS own_arithmetic   -- pg_trgm: never judged
        """, {})[0]
    row["own_operator_classes"] = [[o["method"], o["name"], o["type"], o["is_default"]] for o in _fetch(conn, """
        SELECT a.amname::text AS method, n.nspname || '.' || o.opcname AS name, format_type(o.opcintype, NULL) AS type, o.opcdefault AS is_default
        FROM pg_opclass o JOIN pg_am a ON a.oid = o.opcmethod JOIN pg_namespace n ON n.oid = o.opcnamespace
        WHERE o.oid >= 16384 ORDER BY 1, 2
        """, {})]
    named = "SELECT n.nspname || '.' || {0} FROM {1} o JOIN pg_namespace n ON n.oid = o.{2}"
    # a collation of another encoding cannot be used: https://www.postgresql.org/docs/18/catalog-pg-collation.html
    encoding = "(SELECT encoding FROM pg_database WHERE datname = current_database())"
    others = _fetch(conn, f"""
        SELECT ARRAY({named.format("collname", "pg_collation", "collnamespace")} WHERE collencoding IN (-1, {encoding}) ORDER BY 1) AS collation,
               ARRAY({named.format("stxname", "pg_statistic_ext", "stxnamespace")} ORDER BY 1) AS statistics,
               ARRAY({named.format("cfgname", "pg_ts_config", "cfgnamespace")} ORDER BY 1) AS "text search configuration",
               ARRAY({named.format("dictname", "pg_ts_dict", "dictnamespace")} ORDER BY 1) AS "text search dictionary",
               ARRAY({named.format("proname", "pg_proc", "pronamespace")} WHERE prokind = 'p' ORDER BY 1) AS procedure,
               ARRAY(SELECT lanname::text FROM pg_language ORDER BY 1) AS language,
               ARRAY(SELECT srvname::text FROM pg_foreign_server ORDER BY 1) AS server,
               ARRAY(SELECT fdwname::text FROM pg_foreign_data_wrapper ORDER BY 1) AS wrapper,
               ARRAY(SELECT amname::text FROM pg_am ORDER BY 1) AS "access method"
        """, {})[0]
    return {**row, "policies": {p["relation"]: p["names"] for p in policies}, "other_names": dict(others)}


def _view_columns(conn: psycopg.Connection, oids: list[int]) -> dict[int, list[list[str]]]:
    rows = _fetch(conn, """
        SELECT a.attrelid AS oid, a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type FROM pg_attribute a
        WHERE a.attrelid = ANY(%(oids)s) AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attrelid, a.attnum
        """, {"oids": oids})
    return {oid: [[r["name"], r["type"]] for r in found] for oid, found in _group(rows, "oid").items()}


def _view_oids(conn: psycopg.Connection, schemas: list[str] | None) -> list[int]:
    rows = _fetch(
        conn,
        f"""
        SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'v' AND {_SYSTEM_SCHEMA_FILTER}
        """,
        {"schemas": schemas},
    )
    return [r["oid"] for r in rows]


def _not_extension_member(oid_expr: str) -> str:
    return (
        "NOT EXISTS (SELECT 1 FROM pg_depend dep WHERE dep.classid = %(catalog)s::regclass "
        f"AND dep.objid = {oid_expr} AND dep.deptype = 'e')"
    )


def _extensions(conn: psycopg.Connection) -> list[dict[str, Any]]:
    return _fetch(
        conn,
        """
        SELECT e.extname AS name, e.extversion AS version, n.nspname AS schema
        FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname <> 'plpgsql'
        ORDER BY e.oid
        """,
    )


def _types(conn: psycopg.Connection, schemas: list[str] | None) -> list[dict[str, Any]]:
    return _fetch(
        conn,
        f"""
        SELECT n.nspname AS schema, t.typname AS name,
               CASE t.typtype WHEN 'e' THEN 'enum' WHEN 'd' THEN 'domain'
                              WHEN 'c' THEN 'composite' WHEN 'r' THEN 'range' ELSE 'other' END AS kind,
               ARRAY(SELECT e.enumlabel::text FROM pg_enum e WHERE e.enumtypid = t.oid
                     ORDER BY e.enumsortorder) AS enum_labels,
               CASE WHEN t.typtype = 'd' THEN format_type(t.typbasetype, t.typtypmod) END AS base_type,
               t.typnotnull AS domain_not_null,
               t.typdefault AS domain_default,
               ARRAY(SELECT pg_get_constraintdef(con.oid) FROM pg_constraint con
                     WHERE con.contypid = t.oid AND con.contype = 'c' ORDER BY con.oid) AS domain_constraints,
               CASE WHEN t.typtype = 'd' THEN ARRAY(SELECT ARRAY[con.conname::text, con.contype::text] FROM pg_constraint con
                     WHERE con.contypid = t.oid ORDER BY con.oid) END AS domain_constraint_names,
               ARRAY(SELECT ARRAY[a.attname::text, format_type(a.atttypid, a.atttypmod)]
                     FROM pg_attribute a WHERE a.attrelid = t.typrelid AND a.attnum > 0
                       AND NOT a.attisdropped ORDER BY a.attnum) AS attributes
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE t.typtype IN ('e', 'd', 'c', 'r')
          AND (t.typtype <> 'c' OR (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c')
          AND {_SYSTEM_SCHEMA_FILTER}
          AND {_not_extension_member("t.oid")}
        ORDER BY t.oid
        """,
        {"schemas": schemas, "catalog": "pg_type"},
    )


def _sequences(conn: psycopg.Connection, schemas: list[str] | None) -> list[dict[str, Any]]:
    # pg_sequence holds the definition only; pg_sequences.last_value would expose sequence
    # state. Identity sequences are skipped: the identity column recreates them.
    return _fetch(
        conn,
        f"""
        SELECT n.nspname AS schema, c.relname AS name, format_type(s.seqtypid, NULL) AS data_type,
               s.seqstart AS start, s.seqincrement AS increment, s.seqmin AS min_value,
               s.seqmax AS max_value, s.seqcache AS cache, s.seqcycle AS cycle
        FROM pg_sequence s
        JOIN pg_class c ON c.oid = s.seqrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE {_SYSTEM_SCHEMA_FILTER}
          AND NOT EXISTS (SELECT 1 FROM pg_depend d
                          WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'i')
          AND {_not_extension_member("c.oid")}
        ORDER BY c.oid
        """,
        {"schemas": schemas, "catalog": "pg_class"},
    )


def _sequences_function_available(conn: psycopg.Connection) -> bool:
    """Whether ``preflight setup-role``'s SECURITY DEFINER sequence counter function can be used."""
    row = conn.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = %s AND p.proname = 'sequences' AND p.pronargs = 0
              AND has_function_privilege(p.oid, 'EXECUTE') AND has_schema_privilege(n.oid, 'USAGE'))
        """, (STATS_SCHEMA,)).fetchone()
    return bool(row[0])


def _sequence_usage(conn: psycopg.Connection, schemas: list[str] | None, via_function: bool) -> list[dict[str, Any]]:
    """Sequences that feed a table column: identity (pg_depend deptype 'i'), serial / OWNED BY
    (deptype 'a') and plain ``DEFAULT nextval(...)`` (a normal dependency of the column default,
    https://www.postgresql.org/docs/18/catalog-pg-depend.html).

    last_value is the counter from pg_sequences, not row data. pg_sequences shows it as null
    unless the role has USAGE or SELECT on the sequence
    (https://www.postgresql.org/docs/18/view-pg-sequences.html); the setup-role function reads
    it as its owner instead."""
    source = SEQUENCES_FUNCTION if via_function else "pg_catalog.pg_sequences"
    return _fetch(
        conn,
        f"""
        WITH links AS (
            SELECT d.objid AS seq, d.refobjid AS rel, d.refobjsubid AS attnum, d.deptype = 'i' AS identity, true AS owned
            FROM pg_depend d
            WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
              AND d.deptype IN ('a', 'i') AND d.refobjsubid > 0
            UNION
            SELECT d.refobjid, ad.adrelid, ad.adnum, false, false
            FROM pg_depend d
            JOIN pg_attrdef ad ON ad.oid = d.objid
            WHERE d.classid = 'pg_attrdef'::regclass AND d.refclassid = 'pg_class'::regclass
              AND d.deptype = 'n'
        )
        SELECT DISTINCT ON (sc.oid, t.oid, a.attnum)
               sn.nspname AS schema, sc.relname AS name, n.nspname AS table_schema, t.relname AS table,
               a.attname AS column, format_type(a.atttypid, a.atttypmod) AS column_type,
               format_type(q.seqtypid, NULL) AS data_type, q.seqincrement AS increment,
               q.seqmin AS min_value, q.seqmax AS max_value, q.seqcycle AS cycle,
               l.identity, v.last_value, l.owned,
               has_sequence_privilege(sc.oid, 'SELECT') OR has_sequence_privilege(sc.oid, 'USAGE') AS visible
        FROM links l
        JOIN pg_class sc ON sc.oid = l.seq AND sc.relkind = 'S'
        JOIN pg_sequence q ON q.seqrelid = sc.oid
        JOIN pg_namespace sn ON sn.oid = sc.relnamespace
        JOIN pg_class t ON t.oid = l.rel
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = l.attnum AND NOT a.attisdropped
        LEFT JOIN {source} v ON v.schemaname = sn.nspname AND v.sequencename = sc.relname
        WHERE {_SYSTEM_SCHEMA_FILTER}
        ORDER BY sc.oid, t.oid, a.attnum, l.identity DESC, l.owned DESC
        """,
        {"schemas": schemas},
    )


def _dependencies(conn: psycopg.Connection, schemas: list[str]) -> list[Dependency]:
    """Read from pg_depend, https://www.postgresql.org/docs/18/catalog-pg-depend.html. Only names: none of the functions
    used here locks a table. A dependency that PostgreSQL also has as automatic does not stop a DROP and is left out."""
    rows = _fetch(
        conn,
        """
        WITH edges AS (
            SELECT d.* FROM pg_depend d
            WHERE d.deptype = 'n' AND d.objid >= 16384 AND d.refobjid >= 16384
              AND d.refclassid IN ('pg_class'::regclass, 'pg_constraint'::regclass, 'pg_proc'::regclass, 'pg_type'::regclass)
              AND NOT EXISTS (SELECT 1 FROM pg_depend a WHERE a.classid = d.classid AND a.objid = d.objid AND a.objsubid = d.objsubid
                              AND a.refclassid = d.refclassid AND a.refobjid = d.refobjid AND a.refobjsubid = d.refobjsubid
                              AND a.deptype IN ('a', 'i'))
        ), dependents AS (
            SELECT e.refclassid, e.refobjid, e.refobjsubid,
                   CASE WHEN rw.oid IS NOT NULL THEN CASE WHEN rw.rulename <> '_RETURN' THEN 'rule'
                                                          WHEN rc.relkind = 'm' THEN 'materialized view' ELSE 'view' END
                        WHEN po.oid IS NOT NULL THEN 'policy' WHEN tg.oid IS NOT NULL THEN 'trigger'
                        WHEN ad.oid IS NOT NULL THEN CASE WHEN ac.attgenerated <> '' THEN 'generated column' ELSE 'default' END
                        WHEN pp.oid IS NOT NULL THEN 'publication' WHEN co.oid IS NOT NULL THEN 'constraint' WHEN pr.oid IS NOT NULL THEN 'function'
                        WHEN rc.relkind = 'c' AND e.objsubid > 0 THEN 'attribute'
                        WHEN ty.oid IS NOT NULL OR rc.relkind = 'c' THEN 'type' WHEN rc.relkind IN ('i', 'I') THEN 'index'
                        WHEN rc.oid IS NOT NULL AND e.objsubid > 0 THEN 'column' WHEN rc.oid IS NOT NULL THEN 'table' ELSE 'other' END AS kind,
                   CASE WHEN rw.rulename = '_RETURN' OR rc.relkind = 'c' THEN rc.relname
                        ELSE coalesce(rw.rulename, po.polname, tg.tgname, ac.attname, co.conname, pb.pubname,
                                      pr.proname || '(' || oidvectortypes(pr.proargtypes) || ')', ty.typname, rc.relname,
                                      pg_describe_object(e.classid, e.objid, e.objsubid)) END AS name,
                   rc.relkind AS relkind, coalesce(rn.nspname, pn.nspname, tn.nspname) AS schema, rc.relname AS relation
            FROM edges e
            LEFT JOIN pg_rewrite rw ON e.classid = 'pg_rewrite'::regclass AND rw.oid = e.objid
            LEFT JOIN pg_policy po ON e.classid = 'pg_policy'::regclass AND po.oid = e.objid
            LEFT JOIN pg_trigger tg ON e.classid = 'pg_trigger'::regclass AND tg.oid = e.objid
            LEFT JOIN pg_attrdef ad ON e.classid = 'pg_attrdef'::regclass AND ad.oid = e.objid
            LEFT JOIN pg_constraint co ON e.classid = 'pg_constraint'::regclass AND co.oid = e.objid
            LEFT JOIN pg_proc pr ON e.classid = 'pg_proc'::regclass AND pr.oid = e.objid
            LEFT JOIN pg_type ty ON e.classid = 'pg_type'::regclass AND ty.oid = e.objid
            LEFT JOIN pg_publication_rel pp ON e.classid = 'pg_publication_rel'::regclass AND pp.oid = e.objid
            LEFT JOIN pg_publication pb ON pb.oid = pp.prpubid
            LEFT JOIN pg_class rc ON rc.oid = coalesce(rw.ev_class, po.polrelid, tg.tgrelid, ad.adrelid, nullif(co.conrelid, 0),
                                                       pp.prrelid, CASE WHEN e.classid = 'pg_class'::regclass THEN e.objid END)
            LEFT JOIN pg_attribute ac ON ac.attrelid = rc.oid
                 AND ac.attnum = coalesce(ad.adnum, CASE WHEN e.classid = 'pg_class'::regclass THEN nullif(e.objsubid, 0) END)
            LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
            LEFT JOIN pg_namespace pn ON pn.oid = pr.pronamespace
            LEFT JOIN pg_namespace tn ON tn.oid = coalesce(ty.typnamespace, CASE WHEN co.contypid <> 0 THEN co.connamespace END)
            WHERE co.contype IS DISTINCT FROM 'f' AND tg.tgisinternal IS NOT TRUE
              -- the column of a view: the view itself depends on the type as well
              AND NOT (e.classid = 'pg_class'::regclass AND rc.relkind IN ('v', 'm') AND e.objsubid > 0)
        )
        SELECT DISTINCT d.kind, d.name, d.schema, d.relation, d.relkind,
               CASE WHEN pr.oid IS NOT NULL THEN 'function' WHEN co.oid IS NOT NULL THEN 'constraint'
                    WHEN tr.relkind <> 'c' THEN 'row type' WHEN ty.oid IS NOT NULL THEN 'type' ELSE 'relation' END AS on_kind,
               coalesce(rn.nspname, trn.nspname, pn.nspname, tn.nspname) AS on_schema,
               coalesce(rc.relname, CASE WHEN tr.relkind <> 'c' THEN tr.relname END,
                        pr.proname || '(' || oidvectortypes(pr.proargtypes) || ')', ty.typname) AS on_name,
               coalesce(at.attname, co.conname) AS on_part
        FROM dependents d
        LEFT JOIN pg_constraint co ON d.refclassid = 'pg_constraint'::regclass AND co.oid = d.refobjid
        LEFT JOIN pg_proc pr ON d.refclassid = 'pg_proc'::regclass AND pr.oid = d.refobjid
        LEFT JOIN pg_type gi ON d.refclassid = 'pg_type'::regclass AND gi.oid = d.refobjid
        -- an array type is dropped with its element type
        LEFT JOIN pg_type ty ON ty.oid = CASE WHEN gi.typcategory = 'A' AND gi.typelem <> 0 THEN gi.typelem ELSE gi.oid END
        LEFT JOIN pg_class tr ON tr.oid = nullif(ty.typrelid, 0)
        LEFT JOIN pg_class rc ON rc.oid = CASE WHEN d.refclassid = 'pg_class'::regclass THEN d.refobjid ELSE nullif(co.conrelid, 0) END
        LEFT JOIN pg_attribute at ON d.refclassid = 'pg_class'::regclass AND at.attrelid = d.refobjid AND at.attnum = nullif(d.refobjsubid, 0)
        LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
        LEFT JOIN pg_namespace trn ON trn.oid = tr.relnamespace AND tr.relkind <> 'c'
        LEFT JOIN pg_namespace pn ON pn.oid = pr.pronamespace
        LEFT JOIN pg_namespace tn ON tn.oid = ty.typnamespace
        ORDER BY 7, 8, 9, 3, 4, 2, 1
        """,
    )
    found: dict[str, list[Dependency]] = {}
    for r in rows:
        if r["on_schema"] is None or r["on_name"] is None:
            continue
        plain = r["relation"] is None or r["relkind"] == "c"
        name = f"{r['schema']}.{r['name']}" if plain and r["schema"] else r["name"]
        on = f"{r['on_schema']}.{r['on_name']}"
        found.setdefault(on, []).append(Dependency(
            kind=r["kind"], name=name, relation=None if plain else f"{r['schema']}.{r['relation']}",
            on_kind=r["on_kind"], on=on, on_part=r["on_part"]))
    # those of the captured schemas, and what a CASCADE goes on to from there
    todo = [on for on in found if on.partition(".")[0] in schemas or any(on.startswith(f"{s}.") for s in schemas)]
    out: list[Dependency] = []
    while todo:
        for dep in found.pop(todo.pop(), []):
            out.append(dep)
            todo += [n for n in (dep.relation, dep.name) if n in found]
    return sorted(out, key=lambda d: (d.on, d.on_part or "", d.relation or "", d.name, d.kind))


def _publications(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Publications and their tables. pg_publication_tables already expands FOR ALL TABLES and
    FOR TABLES IN SCHEMA; with publish_via_partition_root it lists the root, not the partitions
    (https://www.postgresql.org/docs/18/view-pg-publication-tables.html)."""
    return _fetch(
        conn,
        """
        SELECT p.pubname AS name, p.puballtables AS all_tables, p.pubinsert AS insert,
               p.pubupdate AS update, p.pubdelete AS delete, p.pubtruncate AS truncate,
               p.pubviaroot AS via_root,
               ARRAY(SELECT pt.schemaname || '.' || pt.tablename FROM pg_publication_tables pt
                     WHERE pt.pubname = p.pubname ORDER BY 1) AS tables
        FROM pg_publication p
        ORDER BY p.pubname
        """,
    )


def _event_triggers(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """https://www.postgresql.org/docs/18/catalog-pg-event-trigger.html"""
    return _fetch(
        conn,
        """
        SELECT e.evtname AS name, e.evtevent::text AS event, e.evttags AS tags, e.evtenabled::text AS enabled,
               n.nspname || '.' || p.proname AS function, l.lanname AS function_language,
               CASE WHEN l.lanname NOT IN ('c', 'internal') THEN pg_get_functiondef(p.oid) END AS function_definition,
               (SELECT x.extname::text FROM pg_depend d JOIN pg_extension x ON x.oid = d.refobjid
                 WHERE d.classid = 'pg_event_trigger'::regclass AND d.objid = e.oid AND d.deptype = 'e'
                   AND d.refclassid = 'pg_extension'::regclass) AS extension
        FROM pg_event_trigger e
        JOIN pg_proc p ON p.oid = e.evtfoid
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_language l ON l.oid = p.prolang
        ORDER BY e.evtname
        """,
        {},
    )


def _functions(conn: psycopg.Connection, schemas: list[str] | None) -> list[dict[str, Any]]:
    # C-language functions cannot be recreated without their shared library.
    return _fetch(
        conn,
        f"""
        SELECT n.nspname AS schema, p.proname AS name,
               pg_get_function_identity_arguments(p.oid) AS signature,
               pg_get_functiondef(p.oid) AS definition
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        JOIN pg_language l ON l.oid = p.prolang
        WHERE p.prokind IN ('f', 'p', 'w') AND l.lanname NOT IN ('c', 'internal')
          AND {_SYSTEM_SCHEMA_FILTER}
          AND {_not_extension_member("p.oid")}
        ORDER BY p.oid
        """,
        {"schemas": schemas, "catalog": "pg_proc"},
    )


def _byte_order_collation(conn: psycopg.Connection) -> bool:
    """The builtin provider's locales sort by code point, like C
    (https://www.postgresql.org/docs/18/locale.html#LOCALE-PROVIDERS)."""
    return conn.execute(
        "SELECT datlocprovider = 'b' OR (datlocprovider = 'c' AND datcollate IN ('C', 'POSIX')) "
        "FROM pg_database WHERE datname = current_database()").fetchone()[0]


def _replication_role_settings(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """session_replication_role set per role / database (ALTER ROLE ... [IN DATABASE] SET,
    ALTER DATABASE ... SET) for the current database. pg_db_role_setting is readable without
    special rights (measured on PG18 with a plain role).
    https://www.postgresql.org/docs/18/catalog-pg-db-role-setting.html"""
    return _fetch(
        conn,
        """
        SELECT r.rolname AS role, s.setdatabase = 0 AS all_databases,
               split_part(c, '=', 2) AS value
        FROM pg_db_role_setting s
        LEFT JOIN pg_roles r ON r.oid = s.setrole
        CROSS JOIN LATERAL unnest(s.setconfig) AS c
        WHERE s.setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
          AND lower(split_part(c, '=', 1)) = 'session_replication_role'
        ORDER BY r.rolname NULLS FIRST
        """,
    )


def _function_volatility(conn: psycopg.Connection) -> dict[str, str]:
    """provolatile of every function, pg_catalog included, extension members and C-language
    functions too (``_functions`` leaves those out; e.g. uuid_generate_v4 is VOLATILE, one-argument
    age() is STABLE because it uses current_date). Key "schema.name/N", N = pronargs; overloads
    with the same argument count keep the most volatile one.
    https://www.postgresql.org/docs/18/catalog-pg-proc.html"""
    rows = _fetch(
        conn,
        r"""
        SELECT n.nspname || '.' || p.proname || '/' || p.pronargs AS name, p.provolatile::text AS volatility
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.prokind IN ('f', 'w')
          AND n.nspname <> 'information_schema'
          AND n.nspname NOT LIKE 'pg\_toast%%'
          AND n.nspname NOT LIKE 'pg\_temp\_%%'
        """,
        {},
    )
    rank = {"i": 0, "s": 1, "v": 2}
    out: dict[str, str] = {}
    for r in rows:
        name, vol = r["name"], r["volatility"]
        if name not in out or rank.get(vol, 2) > rank.get(out[name], 2):
            out[name] = vol
    return out


def _extended_stats(conn: psycopg.Connection, oids: list[int]) -> list[dict[str, Any]]:
    return _fetch(
        conn,
        """
        SELECT n.nspname AS schema, s.stxname AS name,
               cn.nspname || '.' || c.relname AS table,
               pg_get_statisticsobjdef(s.oid) AS definition,
               s.stxkind::text[] AS kinds
        FROM pg_statistic_ext s
        JOIN pg_namespace n ON n.oid = s.stxnamespace
        JOIN pg_class c ON c.oid = s.stxrelid
        JOIN pg_namespace cn ON cn.oid = c.relnamespace
        WHERE s.stxrelid = ANY(%(oids)s)
        ORDER BY 1, 2
        """,
        {"oids": oids},
    )


# --------------------------------------------------------------------------- assembly


def _group(rows: Iterable[dict[str, Any]], key: str) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


def _column_stats(row: dict[str, Any]) -> ColumnStats:
    return ColumnStats(**{k: v for k, v in row.items() if k not in {"schemaname", "tablename"}})


def capture(conn: psycopg.Connection, schemas: list[str] | None = None) -> Snapshot:
    """Build a :class:`Snapshot` using an already open (read-only) connection."""
    notes: list[Note] = []
    server = _server_info(conn)
    if server.version_num < MIN_SUPPORTED_VERSION_NUM:
        notes.append(
            Note(
                "UNSUPPORTED_SERVER_VERSION",
                msg(f"Sunucu sürümü {server.version}; SQL PreFlight PostgreSQL 18 için tasarlandı. "
                "Sonuçlar eksik veya hatalı olabilir.", f"Server version {server.version}; SQL PreFlight is designed for PostgreSQL 18. "
"Results may be incomplete or wrong."),
                Severity.WARNING,
            )
        )

    stats_via_function = _stats_function_available(conn)
    if stats_via_function:
        notes.append(Note(
            "STATS_VIA_FUNCTION",
            msg(f"İstatistikler {STATS_FUNCTION} (SECURITY DEFINER) üzerinden okundu; bağlanan rolün "
            "tablolarda SELECT yetkisi gerekmez.", f"Statistics were read through {STATS_FUNCTION} (SECURITY DEFINER); the connecting role needs no "
"SELECT privilege on the tables."), Severity.INFO))
    table_rows = _tables(conn, schemas, server.version_num, stats_via_function)
    oids = [r["oid"] for r in table_rows]

    size_rows, size_locked = _fetch_lock_tolerant(conn, _sizes, oids)
    sizes = {r["oid"]: (r["size"], r["total"]) for r in size_rows if r["size"] is not None}
    column_rows, col_locked = _fetch_lock_tolerant(conn, _columns, oids)
    index_rows, idx_locked = _fetch_lock_tolerant(conn, _indexes, oids)
    constraint_rows, con_locked = _fetch_lock_tolerant(conn, _constraints, oids, server.version_num)
    rule_rows, rule_locked = _fetch_lock_tolerant(conn, _rules, oids)
    reldef_rows, reldef_locked = _fetch_lock_tolerant(conn, _relation_defs, oids)
    definitions_locked = col_locked | idx_locked | con_locked | rule_locked | reldef_locked
    reldefs = {r["oid"]: r for r in reldef_rows}
    index_oids = [i["index_oid"] for i in index_rows]
    index_size_rows, _ = _fetch_lock_tolerant(conn, _sizes, index_oids)
    index_sizes = {r["oid"]: r["size"] for r in index_size_rows}

    columns = _group(column_rows, "oid")
    indexes = _group(index_rows, "table_oid")
    constraints = _group(constraint_rows, "oid")
    rules = _group(rule_rows, "oid")
    triggers = _group(_triggers(conn, oids), "oid") if oids else {}
    stats_by_rel = {}
    for row in _stats(conn, schemas, stats_via_function):
        stats_by_rel.setdefault((row["schemaname"], row["tablename"]), []).append(_column_stats(row))

    tables: list[Table] = []
    size_estimated: list[str] = []
    size_unknown: list[str] = []
    incomplete: list[str] = []
    for r in table_rows:
        oid = r["oid"]
        qualified = f"{r['schema']}.{r['name']}"
        size = sizes.get(oid)
        if size is None and r["kind"] == "p":
            # no storage of its own (relpages 0): a partition was locked, so the size is unknown
            size_unknown.append(qualified)
            size = (None, None)
        elif size is None:
            size_estimated.append(qualified)
            size = (r["relpages"] * server.block_size, None)
        if oid in definitions_locked:
            incomplete.append(qualified)

        table_indexes = [
            Index(
                name=i["name"],
                definition=i["definition"],
                method=i["method"],
                columns=list(i["columns"]),
                n_key_columns=i["n_key_columns"],
                is_unique=i["is_unique"],
                is_primary=i["is_primary"],
                is_valid=i["is_valid"],
                is_ready=i["is_ready"],
                is_partial=i["is_partial"],
                is_inherited=i["is_inherited"],
                is_replica_identity=i["is_replica_identity"],
                reltuples=i["reltuples"],
                relpages=i["relpages"],
                size_bytes=index_sizes.get(i["index_oid"]),
                constraint=i["constraint"],
                stats=stats_by_rel.get((i["schema"], i["name"]), []),
            )
            for i in indexes.get(oid, [])
        ]
        table = Table(
            schema=r["schema"],
            name=r["name"],
            kind=r["kind"],
            persistence=r["persistence"],
            reltuples=r["reltuples"],
            relpages=r["relpages"],
            relallvisible=r["relallvisible"],
            relallfrozen=r["relallfrozen"],
            xid_age=r["xid_age"],
            mxid_age=r["mxid_age"],
            size_bytes=size[0],
            total_size_bytes=size[1],
            size_is_estimate=oid not in sizes,
            definitions_incomplete=oid in definitions_locked,
            is_partition=r["is_partition"],
            parent=r["parent"],
            inheritance_children=list(r["inheritance_children"]),
            replica_identity=r["replica_identity"],
            can_read_stats=r["can_read_stats"],
            reloptions=list(r["reloptions"] or []),
            partition_key=reldefs.get(oid, {}).get("partition_key"),
            partition_bound=reldefs.get(oid, {}).get("partition_bound"),
            view_definition=reldefs.get(oid, {}).get("view_definition"),
            populated=r["populated"],
            last_analyze=_iso(r["last_analyze"]),
            last_autoanalyze=_iso(r["last_autoanalyze"]),
            n_live_tup=r["n_live_tup"],
            n_dead_tup=r["n_dead_tup"],
            n_mod_since_analyze=r["n_mod_since_analyze"],
            columns=[Column(**{k: v for k, v in c.items() if k != "oid"}) for c in columns.get(oid, [])],
            indexes=table_indexes,
            constraints=[
                Constraint(**{k: v for k, v in c.items() if k != "oid"}) for c in constraints.get(oid, [])
            ],
            triggers=[_trigger(t) for t in triggers.get(oid, [])],
            rules=[_rule(x) for x in rules.get(oid, [])],
            stats=stats_by_rel.get((r["schema"], r["name"]), []),
        )
        tables.append(table)
        notes.extend(_table_notes(table))

    if size_estimated:
        notes.append(
            Note(
                "SIZE_ESTIMATED",
                msg("Şu tablolar o anda kilitli olduğu için boyutları ölçülemedi; relpages × block_size "
                "ile tahmin edildi: ", "These tables were locked at the time, so their size could not be measured; it was estimated "
"as relpages × block_size: ") + ", ".join(size_estimated),
                Severity.WARNING,
            )
        )
    if size_unknown:
        notes.append(Note(
            "SIZE_UNKNOWN",
            msg("Şu bölümlü tabloların bir bölümü o anda kilitli olduğu için boyutları ölçülemedi; süre ve kaynak "
                "tahmini yapılmaz: ", "A partition of these partitioned tables was locked at the time, so their "
                "size could not be measured; no duration or resource estimate is made: ") + ", ".join(size_unknown),
            Severity.WARNING,
        ))
    if incomplete:
        notes.append(
            Note(
                "DEFINITIONS_INCOMPLETE",
                msg("Şu tablolar o anda kilitli olduğu için indeks / CHECK kısıtı / varsayılan değer "
                "tanımlarının metni alınamadı (definition = null): ", "These tables were locked at the time, so the text of their index / CHECK constraint / default value "
"definitions could not be read (definition = null): ") + ", ".join(incomplete)
                + msg(". Kilit kalktıktan sonra snapshot'ı yenileyin.", ". Take the snapshot again once the lock is gone."),
                Severity.WARNING,
            )
        )

    fks = []
    for f in _foreign_keys(conn, oids, server.version_num) if oids else []:
        on_delete = FK_ACTIONS.get(f.pop("confdeltype"), "?")
        on_update = FK_ACTIONS.get(f.pop("confupdtype"), "?")
        fks.append(ForeignKey(on_delete=on_delete, on_update=on_update, **f))

    ext = [ExtendedStatistic(**e) for e in (_extended_stats(conn, oids) if oids else [])]
    if ext:
        notes.append(
            Note(
                "EXTENDED_STATS_VALUES_NOT_CAPTURED",
                msg(f"{len(ext)} genişletilmiş istatistik nesnesinin yalnızca tanımı alındı, değerleri "
                "alınmadı. Bu nesnelerin etkilediği sorgularda gölge veritabanı planı canlıdan "
                "farklı olabilir.", f"Only the definition of {len(ext)} extended statistics objects was read, not their values. "
"For queries affected by these objects the shadow database plan may differ from production."),
                Severity.WARNING,
            )
        )

    view_oids = _view_oids(conn, schemas)
    view_rows, views_locked = _fetch_lock_tolerant(conn, _views, view_oids)
    view_rules = _group(_fetch_lock_tolerant(conn, _rules, view_oids)[0], "oid")
    view_triggers = _group(_triggers(conn, view_oids), "oid") if view_oids else {}
    view_columns = _view_columns(conn, view_oids)
    views = [View(schema=v["schema"], name=v["name"], definition=v["definition"], columns=view_columns.get(v["oid"], []), triggers=[_trigger(t) for t in view_triggers.get(v["oid"], [])],
                  rules=[_rule(x) for x in view_rules.get(v["oid"], [])],
                  updatable=None if v["updatable"] is None else [e for bit, e in _UPDATABLE.items() if v["updatable"] & bit]) for v in view_rows]
    if views_locked:
        notes.append(
            Note(
                "VIEW_DEFINITIONS_INCOMPLETE",
                msg(f"{len(views_locked)} view o anda kilitli olduğu için tanımı alınamadı.", f"{len(views_locked)} views were locked at the time, so their definitions could not be read."),
                Severity.WARNING,
            )
        )
    notes.extend(capture_workload(conn, tables))
    sequences_via_function = _sequences_function_available(conn)
    usage_rows = _sequence_usage(conn, schemas, sequences_via_function)
    # null also means "never used"; only a missing privilege makes the value unknown
    hidden = [f"{u['schema']}.{u['name']}" for u in usage_rows if not u["visible"]]
    usage = [SequenceUsage(**{k: v for k, v in u.items() if k != "visible"}) for u in usage_rows]
    if hidden and not sequences_via_function:
        notes.append(Note(
            "SEQUENCE_VALUES_NOT_VISIBLE",
            msg(f"{len(hidden)} sequence'in son değeri okunamadı (rolün sequence üzerinde USAGE/SELECT "
                f"yetkisi yok ve {SEQUENCES_FUNCTION} kurulu değil); bu sequence'ler için taşma "
                "(overflow) analizi yapılamaz. 'preflight setup-role' betiğini yeniden çalıştırın.",
                f"The last value of {len(hidden)} sequences could not be read (the role has no USAGE/SELECT "
                f"on them and {SEQUENCES_FUNCTION} is not installed); overflow analysis is not possible for "
                "these sequences. Run the 'preflight setup-role' script again."),
            Severity.WARNING))
    publications = [Publication(**{**p, "tables": list(p["tables"])}) for p in _publications(conn)]
    types = []
    for t in _types(conn, schemas):
        t["attributes"] = [list(a) for a in t["attributes"]]
        types.append(UserType(**t))

    user_schemas = _fetch(conn, f"SELECT n.nspname AS name FROM pg_namespace n WHERE {_SYSTEM_SCHEMA_FILTER}", {"schemas": schemas})
    covered = sorted({t.schema for t in tables} | {s["name"] for s in user_schemas})
    return Snapshot(
        format_version=SNAPSHOT_FORMAT_VERSION,
        captured_at=dt.datetime.now(dt.timezone.utc).isoformat(),
        tool_version=__version__,
        server=server,
        schemas=sorted({t.schema for t in tables}),
        settings=_settings(conn),
        tables=tables,
        foreign_keys=fks,
        extended_statistics=ext,
        extensions=[Extension(**e) for e in _extensions(conn)],
        types=types,
        sequences=[Sequence(**q) for q in _sequences(conn, schemas)],
        functions=[Function(**f) for f in _functions(conn, schemas)],
        function_volatility=_function_volatility(conn),
        replication_role_settings=_replication_role_settings(conn),
        byte_order_collation=_byte_order_collation(conn),
        views=views,
        sequence_usage=usage,
        publications=publications,
        dependencies=_dependencies(conn, covered),
        event_triggers=[EventTrigger(**e) for e in _event_triggers(conn)],
        **_names(conn, schemas),
        notes=notes,
    )


def _table_notes(table: Table) -> list[Note]:
    notes: list[Note] = []
    if not table.can_read_stats:
        notes.append(
            Note(
                "STATS_NOT_VISIBLE",
                msg(f"{table.qualified}: kullanıcının SELECT yetkisi olmadığı için pg_stats satırları "
                "görünmüyor; bu tablo için seçicilik tahminleri varsayılan değerlerle yapılacak.", f"{table.qualified}: pg_stats rows are not visible because the user has no SELECT privilege; "
"selectivity estimates for this table will use defaults."),
                Severity.WARNING,
            )
        )
    elif table.kind in {"r", "m", "p"} and table.reltuples < 0:
        notes.append(
            Note(
                "NEVER_ANALYZED",
                msg(f"{table.qualified}: tablo hiç ANALYZE/VACUUM edilmemiş (reltuples = -1); "
                "satır tahminleri güvenilmez.", f"{table.qualified}: the table was never ANALYZEd/VACUUMed (reltuples = -1); "
"row estimates are unreliable."),
                Severity.WARNING,
            )
        )
    elif table.kind in {"r", "m"} and not table.stats and table.reltuples > 0:
        notes.append(
            Note(
                "NO_COLUMN_STATS",
                msg(f"{table.qualified}: kolon istatistiği bulunamadı; seçicilik tahminleri "
                "varsayılan değerlerle yapılacak.", f"{table.qualified}: no column statistics found; selectivity estimates "
"will use defaults."),
                Severity.WARNING,
            )
        )
    for trig in table.triggers:
        if trig.enabled == "D":
            continue
        src = (trig.function_source or "").upper()
        if trig.function_language not in {"plpgsql", "sql"} or "EXECUTE" in src:
            notes.append(
                Note(
                    "TRIGGER_NOT_STATICALLY_ANALYZABLE",
                    msg(f"{table.qualified}.{trig.name}: trigger fonksiyonu ({trig.function}, "
                    f"{trig.function_language}) dinamik SQL veya statik olarak incelenemeyen kod "
                    "içeriyor; etkisi tam analiz edilemez.", f"{table.qualified}.{trig.name}: the trigger function ({trig.function}, "
f"{trig.function_language}) contains dynamic SQL or code that cannot be inspected statically; "
"its effect cannot be fully analyzed."),
                    Severity.WARNING,
                )
            )
    if table.rules:
        notes.append(
            Note(
                "RULES_PRESENT",
                msg(f"{table.qualified}: tabloda RULE tanımlı ({', '.join(r.name for r in table.rules)}); "
                "DML ifadeleri yeniden yazılabilir.", f"{table.qualified}: RULEs are defined on the table ({', '.join(r.name for r in table.rules)}); "
"DML statements may be rewritten."),
                Severity.WARNING,
            )
        )
    return notes


def take_snapshot(dsn: str, schemas: list[str] | None = None, *, measure_throughput: bool = True,
                  **connect_kwargs: Any) -> Snapshot:
    """Connect read-only to ``dsn`` and capture a snapshot.

    With ``measure_throughput`` the duration model's speeds are also measured from production's
    own history (see ``preflight.calibrate``), so estimates do not depend on hand-tuned settings."""
    with connect_readonly(dsn, **connect_kwargs) as conn:
        snapshot = capture(conn, schemas)
        if measure_throughput:
            _measure_throughput(conn, snapshot)
            _measure_cache(conn, snapshot)
        return snapshot


def _measure_cache(conn: psycopg.Connection, snapshot: Snapshot) -> None:
    """Production's cache statistics, for the cold-cache figure (lock_catalog.CacheStats).

    Per table and index: ``*_blks_hit / (*_blks_hit + *_blks_read)`` from pg_statio_all_tables and
    pg_statio_all_indexes
    (https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STATIO-ALL-TABLES-VIEW,
    #MONITORING-PG-STATIO-ALL-INDEXES-VIEW). The counters are cumulative since the last statistics reset; a
    relation with fewer than CACHE_MIN_BLOCKS requests gets no ratio. Mean read wait: ``read_time / reads``
    of client backends' relation reads in the normal context of pg_stat_io, only with track_io_timing on
    (#MONITORING-PG-STAT-IO-VIEW). An unprivileged role can read all three views (checked on PostgreSQL 18)."""
    wanted = {f"{t.schema}.{t.name}" for t in snapshot.tables}
    indexes = {f"{t.schema}.{i.name}" for t in snapshot.tables for i in t.indexes}
    hit: dict[str, float] = {}
    cache: dict[str, Any] = {}
    try:
        for name, hits, reads in conn.execute(
                "SELECT schemaname || '.' || relname, coalesce(heap_blks_hit, 0)::float8, "
                "coalesce(heap_blks_read, 0)::float8 FROM pg_statio_all_tables"):
            if name in wanted and hits + reads >= CACHE_MIN_BLOCKS:
                hit[name] = round(hits / (hits + reads), 3)
        for name, hits, reads in conn.execute(
                "SELECT schemaname || '.' || indexrelname, coalesce(idx_blks_hit, 0)::float8, "
                "coalesce(idx_blks_read, 0)::float8 FROM pg_statio_all_indexes"):
            if name in indexes and hits + reads >= CACHE_MIN_BLOCKS:
                hit[name] = round(hits / (hits + reads), 3)
        timing = conn.execute("SHOW track_io_timing").fetchone()[0] == "on"
        if timing:
            reads, read_ms = conn.execute(
                "SELECT coalesce(sum(reads), 0)::float8, coalesce(sum(read_time), 0)::float8 FROM pg_stat_io "
                "WHERE backend_type = 'client backend' AND object = 'relation' AND context = 'normal'").fetchone()
            if reads >= CACHE_MIN_READS and read_ms > 0:
                cache["read_ms"] = round(read_ms / reads, 3)
    except psycopg.Error as exc:
        conn.rollback()
        snapshot.notes.append(Note(
            "CACHE_NOT_MEASURED",
            msg(f"Canlının önbellek istatistikleri okunamadı ({str(exc).splitlines()[0]}); soğuk önbellek değeri "
                "her sayfayı diskten okunmuş sayar.",
                f"Production's cache statistics could not be read ({str(exc).splitlines()[0]}); the cold-cache "
                "figure counts every page as read from disk."),
            Severity.INFO))
        return
    if hit:
        cache["hit_ratio"] = hit
    if cache:
        snapshot.throughput = snapshot.throughput or {}
        snapshot.throughput["cache"] = cache
    if not timing:
        snapshot.notes.append(Note(
            "READ_TIME_NOT_MEASURED",
            msg("track_io_timing kapalı: canlının okuma süresi ölçülemedi, soğuk önbellek değeri okuma başına "
                "[throughput] random_read_ms (varsayılan 1 ms) kullanır.",
                "track_io_timing is off: production's read time could not be measured; the cold-cache figure "
                "uses [throughput] random_read_ms (default 1 ms) per read."),
            Severity.INFO))


def _measure_throughput(conn: psycopg.Connection, snapshot: Snapshot) -> None:
    from preflight.calibrate import MIN_AUTO_SAMPLES, calibrate   # calibrate imports the analyzers

    try:
        report = calibrate(conn, snapshot)
    except Exception as exc:  # noqa: BLE001 - measuring is optional; the snapshot itself is fine
        snapshot.notes.append(Note(
            "THROUGHPUT_NOT_MEASURED",
            msg(f"Canlının hızları ölçülemedi ({str(exc).splitlines()[0] if str(exc) else type(exc).__name__}); "
                "süre tahminleri varsayılan (temkinli) hızlarla yapılır.",
                f"Production's speeds could not be measured ({str(exc).splitlines()[0] if str(exc) else type(exc).__name__}); "
                "duration estimates use the default (conservative) speeds."),
            Severity.INFO))
        return
    samples = {key: sum(1 for s in report.samples if s.field == key) for key in report.suggested}
    # Three or more past runs: 50% of the median. One or two (DDL history is usually short): a further
    # 50% margin. Leave-one-out on the benchmark (benchmarks/RESULTS.md, calibration) put the
    # one-or-two-sample estimates at 0.83-3.6x the real duration; with the extra margin none is below it.
    values = {key: round(v if samples[key] >= MIN_AUTO_SAMPLES else v * FEW_SAMPLES_FACTOR, 1)
              for key, v in report.suggested.items() if samples[key] >= 1}
    few = [key for key in values if samples[key] < MIN_AUTO_SAMPLES]
    if "scan_mb_per_s" not in values:
        _scan_speed_from_io(conn, snapshot, values, samples)
    if values:
        snapshot.throughput = {"values": values, "samples": {k: samples[k] for k in values}}
        # the medians themselves give the expected duration next to the cautious one; pg_stat_io's
        # read rate is an upper bound on the speed, so it gives none
        typical = {k: round(report.medians[k], 1) for k in values if k in report.medians}
        if typical:
            snapshot.throughput["typical"] = typical
        snapshot.notes.append(Note(
            "THROUGHPUT_MEASURED",
            msg(f"Süre tahminleri için canlının geçmişinden ölçülen hızlar kullanılacak: "
                f"{', '.join(f'{k}={v:g}' for k, v in values.items())} (medyanın %50'si"
                + (f"; {', '.join(few)} için 1-2 örnek olduğundan bir %50 pay daha" if few else "") + ").",
                f"Duration estimates will use speeds measured from production's history: "
                f"{', '.join(f'{k}={v:g}' for k, v in values.items())} (50% of the median"
                + (f"; {', '.join(few)} from only 1-2 samples, so with a further 50% margin" if few else "") + ")."),
            Severity.INFO))
    else:
        reason = next((n.message for n in report.notes if n.code.startswith("WORKLOAD_")),
                      msg("geçmişte uygun bir ölçüm bulunamadı",
                          "no suitable past measurement was found"))
        snapshot.notes.append(Note(
            "THROUGHPUT_NOT_MEASURED",
            msg(f"Canlının hızları ölçülemedi ({reason}); süre tahminleri varsayılan (temkinli) hızlarla yapılır.",
                f"Production's speeds could not be measured ({reason}); duration estimates use the default "
                "(conservative) speeds."),
            Severity.INFO))


FEW_SAMPLES_FACTOR = 0.5      # extra margin for a speed measured from only one or two past runs
IO_MIN_BYTES = 1 << 30        # at least 1 GB read ...
IO_MIN_READ_MS = 1000.0       # ... and 1 s of read wait before pg_stat_io says anything
CACHE_MIN_BLOCKS = 1000      # block requests before a relation's hit ratio says anything
CACHE_MIN_READS = 1000       # read operations before pg_stat_io's mean read time says anything
IO_SAFETY_FACTOR = 0.5        # same margin as the measured speeds (50% of the median)


def _scan_speed_from_io(conn: psycopg.Connection, snapshot: Snapshot, values: dict, samples: dict) -> None:
    """Scan speed from pg_stat_io when pg_stat_statements has too few samples.

    PostgreSQL 18's pg_stat_io gives, per backend type / object / context, ``read_bytes`` and
    ``read_time`` (milliseconds, non-zero only with track_io_timing):
    https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-IO-VIEW
    Client backends' relation reads in the normal and bulkread contexts are used.

    The rate is bytes per second of *read wait*: it leaves out CPU time, and reads served from
    the kernel page cache count as reads too (the view does not tell them apart), so it is an
    upper bound on the scan speed. It is therefore only used when, after the usual 50% margin,
    it is slower than the default, i.e. it can only make duration estimates more cautious."""
    from preflight.analyzers.lock_catalog import Throughput

    try:
        if conn.execute("SHOW track_io_timing").fetchone()[0] != "on":
            return
        row = conn.execute(
            "SELECT coalesce(sum(read_bytes), 0)::float8, coalesce(sum(read_time), 0)::float8 FROM pg_stat_io "
            "WHERE backend_type = 'client backend' AND object = 'relation' AND context IN ('normal', 'bulkread')"
        ).fetchone()
    except psycopg.Error:
        return
    read_bytes, read_ms = row
    if read_bytes < IO_MIN_BYTES or read_ms < IO_MIN_READ_MS:
        return
    rate = read_bytes / (1 << 20) / (read_ms / 1000.0) * IO_SAFETY_FACTOR
    default = Throughput().scan_mb_per_s
    if rate >= default:
        snapshot.notes.append(Note(
            "THROUGHPUT_IO_FAST",
            msg(f"pg_stat_io okuma hızı (%50 payla {rate:,.0f} MB/sn) varsayılan tarama hızından ({default:g} MB/sn) "
                "yüksek; CPU süresini içermediği için varsayılan korundu.",
                f"pg_stat_io's read rate ({rate:,.0f} MB/s with the 50% margin) is above the default scan speed "
                f"({default:g} MB/s); it leaves out CPU time, so the default is kept."),
            Severity.INFO))
        return
    values["scan_mb_per_s"] = round(rate, 1)
    samples["scan_mb_per_s"] = 0
    snapshot.notes.append(Note(
        "THROUGHPUT_FROM_IO",
        msg(f"Tarama hızı pg_stat_io'dan ölçüldü: {rate:,.1f} MB/sn ({read_bytes / (1 << 30):,.1f} GB okuma, "
            "%50 payla). Yalnızca okuma beklemesini kapsar; varsayılandan yavaş olduğu için kullanıldı.",
            f"Scan speed measured from pg_stat_io: {rate:,.1f} MB/s ({read_bytes / (1 << 30):,.1f} GB read, "
            "50% margin). It covers read wait only; used because it is slower than the default."),
        Severity.INFO))
