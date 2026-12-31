"""Table-level lock modes, their conflicts, and which statements take which lock.

Sources:
* Lock modes and conflict matrix: PostgreSQL 18 docs, "Explicit Locking", Table 13.2
  https://www.postgresql.org/docs/18/explicit-locking.html#LOCKING-TABLES
* ALTER TABLE: "An ACCESS EXCLUSIVE lock is acquired unless explicitly noted"
  https://www.postgresql.org/docs/18/sql-altertable.html

Every rule carries a provenance:
* ``pg_locks`` - measured on PostgreSQL 18 by running the statement inside a
  transaction and reading pg_locks; re-verified continuously by
  tests/test_lock_catalog.py.
* ``docs``     - statement cannot run inside a transaction block (CONCURRENTLY,
  VACUUM) so it is taken from the documentation above.
* ``default``  - not listed explicitly; ALTER TABLE's documented default
  (ACCESS EXCLUSIVE) is assumed. Conservative by construction.
"""

from __future__ import annotations

from preflight.i18n import msg

import enum
import re
from dataclasses import dataclass
from typing import Any


class LockMode(enum.IntEnum):
    ACCESS_SHARE = 1
    ROW_SHARE = 2
    ROW_EXCLUSIVE = 3
    SHARE_UPDATE_EXCLUSIVE = 4
    SHARE = 5
    SHARE_ROW_EXCLUSIVE = 6
    EXCLUSIVE = 7
    ACCESS_EXCLUSIVE = 8

    @property
    def label(self) -> str:
        return self.name.replace("_", " ")


M = LockMode

# Table 13.2 "Conflicting Lock Modes"
CONFLICTS: dict[LockMode, frozenset[LockMode]] = {
    M.ACCESS_SHARE: frozenset({M.ACCESS_EXCLUSIVE}),
    M.ROW_SHARE: frozenset({M.EXCLUSIVE, M.ACCESS_EXCLUSIVE}),
    M.ROW_EXCLUSIVE: frozenset({M.SHARE, M.SHARE_ROW_EXCLUSIVE, M.EXCLUSIVE, M.ACCESS_EXCLUSIVE}),
    M.SHARE_UPDATE_EXCLUSIVE: frozenset(
        {M.SHARE_UPDATE_EXCLUSIVE, M.SHARE, M.SHARE_ROW_EXCLUSIVE, M.EXCLUSIVE, M.ACCESS_EXCLUSIVE}
    ),
    M.SHARE: frozenset(
        {M.ROW_EXCLUSIVE, M.SHARE_UPDATE_EXCLUSIVE, M.SHARE_ROW_EXCLUSIVE, M.EXCLUSIVE, M.ACCESS_EXCLUSIVE}
    ),
    M.SHARE_ROW_EXCLUSIVE: frozenset(
        {M.ROW_EXCLUSIVE, M.SHARE_UPDATE_EXCLUSIVE, M.SHARE, M.SHARE_ROW_EXCLUSIVE, M.EXCLUSIVE,
         M.ACCESS_EXCLUSIVE}
    ),
    M.EXCLUSIVE: frozenset(
        {M.ROW_SHARE, M.ROW_EXCLUSIVE, M.SHARE_UPDATE_EXCLUSIVE, M.SHARE, M.SHARE_ROW_EXCLUSIVE,
         M.EXCLUSIVE, M.ACCESS_EXCLUSIVE}
    ),
    M.ACCESS_EXCLUSIVE: frozenset(LockMode),
}

# Everyday operations that need each mode (Table 13.2 / section 13.3.1 examples).
def TYPICAL_OPERATIONS() -> dict[LockMode, str]:
    # a function, not a constant: messages follow the current language
    return {
    M.ACCESS_SHARE: "SELECT",
    M.ROW_SHARE: "SELECT ... FOR UPDATE/SHARE",
    M.ROW_EXCLUSIVE: "INSERT / UPDATE / DELETE / MERGE",
    M.SHARE_UPDATE_EXCLUSIVE: "VACUUM, ANALYZE, CREATE INDEX CONCURRENTLY",
    M.SHARE: "CREATE INDEX",
    M.SHARE_ROW_EXCLUSIVE: msg("CREATE TRIGGER, FOREIGN KEY ekleme", "CREATE TRIGGER, adding a FOREIGN KEY"),
    M.EXCLUSIVE: "REFRESH MATERIALIZED VIEW CONCURRENTLY",
    M.ACCESS_EXCLUSIVE: "ALTER TABLE / DROP / TRUNCATE / VACUUM FULL",
}


def conflicts(a: LockMode, b: LockMode) -> bool:
    return b in CONFLICTS[a]


def blocked_operations(mode: LockMode) -> list[str]:
    """Typical operations that must wait while ``mode`` is held on a table."""
    return [TYPICAL_OPERATIONS()[m] for m in LockMode if m in CONFLICTS[mode]]


class Work(str, enum.Enum):
    """How much physical work a statement does while holding its lock."""

    NONE = "none"                # no work on the table itself
    METADATA = "metadata"        # catalog change only: instant once the lock is granted
    ROWS = "rows"                # proportional to affected rows (DML)
    SCAN = "scan"                # reads the whole table (e.g. validating a constraint)
    INDEX_BUILD = "index_build"  # sorts the table to build an index
    REWRITE = "rewrite"          # writes a new copy of the table (and its indexes)
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class LockRule:
    mode: LockMode
    provenance: str              # pg_locks | docs | default


# ----------------------------------------------------------------- statement rules

STATEMENT_LOCKS: dict[str, LockRule] = {
    "SELECT": LockRule(M.ACCESS_SHARE, "pg_locks"),
    "SELECT FOR": LockRule(M.ROW_SHARE, "pg_locks"),
    "DML_TARGET": LockRule(M.ROW_EXCLUSIVE, "pg_locks"),
    "FK_PARENT_CHECK": LockRule(M.ROW_SHARE, "pg_locks"),        # INSERT/UPDATE of child
    "FK_CHILD_ACTION": LockRule(M.ROW_EXCLUSIVE, "pg_locks"),    # CASCADE / SET NULL / SET DEFAULT
    "FK_CHILD_CHECK": LockRule(M.ROW_SHARE, "pg_locks"),         # NO ACTION / RESTRICT
    "TRUNCATE": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "CREATE INDEX": LockRule(M.SHARE, "pg_locks"),
    "CREATE INDEX CONCURRENTLY": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "docs"),
    "DROP INDEX": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "DROP INDEX CONCURRENTLY": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "docs"),
    "REINDEX": LockRule(M.SHARE, "pg_locks"),
    "REINDEX CONCURRENTLY": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "docs"),
    "VACUUM": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "docs"),
    "VACUUM FULL": LockRule(M.ACCESS_EXCLUSIVE, "docs"),
    "ANALYZE": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "CLUSTER": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "REFRESH MATERIALIZED VIEW": LockRule(M.ACCESS_EXCLUSIVE, "docs"),
    "REFRESH MATERIALIZED VIEW CONCURRENTLY": LockRule(M.EXCLUSIVE, "docs"),
    # the index itself. A query locks every index of the tables it reads, used or not, so even a session that only
    # read the table is waited for (sql-reindex.html, Notes; measured, tests/test_unknown_locks.py)
    "REINDEX (index)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "RENAME INDEX": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "CREATE TRIGGER": LockRule(M.SHARE_ROW_EXCLUSIVE, "pg_locks"),
    # DROP TRIGGER; CREATE, ALTER and DROP of rules and policies. Measured in pg_locks on PostgreSQL 18, as all the
    # rules up to "CREATE SEQUENCE" are (tests/test_unknown_locks.py)
    "TRIGGER RULE POLICY": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "DEPENDS ON EXTENSION": LockRule(M.ACCESS_SHARE, "pg_locks"),
    "DEPENDS ON EXTENSION (index)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "STATISTICS": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "PUBLICATION": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "DROP RELATION": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),               # view, materialized view, sequence
    "REPLACE VIEW": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "ATTACH INDEX (parent)": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "ATTACH INDEX (partition)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "CREATE TABLE LIKE": LockRule(M.ACCESS_SHARE, "pg_locks"),
    "ROW TYPE": LockRule(M.ACCESS_SHARE, "pg_locks"),       # a column whose type is the row type of a table or view
    "ALTER SEQUENCE": LockRule(M.SHARE_ROW_EXCLUSIVE, "pg_locks"),           # nextval() waits for it
    "ALTER DOMAIN": LockRule(M.SHARE, "pg_locks"),                          # on each table with a column of the domain
    "SEQUENCE": LockRule(M.ROW_EXCLUSIVE, "pg_locks"),                       # nextval(), setval(), a serial or identity column
    "OWNED SEQUENCE": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),              # dropped, or TRUNCATE ... RESTART IDENTITY
    "CREATE SEQUENCE": LockRule(M.ACCESS_SHARE, "pg_locks"),                 # the table of OWNED BY
    "COMMENT": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "COMMENT ON (table)": LockRule(M.ACCESS_SHARE, "pg_locks"),              # the table of a trigger, rule or policy
    "GRANT": LockRule(M.ACCESS_SHARE, "pg_locks"),
    "DROP TABLE": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    # Dropping a FK (DROP CONSTRAINT, DROP TABLE of the child) removes the RI triggers
    # on the referenced table, which takes ACCESS EXCLUSIVE on that table too.
    "FK_DROP_REFERENCED": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    # ALTER COLUMN TYPE drops the column's foreign keys and adds them again, whichever side the column is on
    # and even when nothing is rewritten: ACCESS EXCLUSIVE on the other table too.
    "FK_COLUMN_TYPE": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "CREATE TABLE REFERENCES": LockRule(M.SHARE_ROW_EXCLUSIVE, "pg_locks"),
    "CREATE TABLE PARTITION OF": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "RENAME": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "SET SCHEMA": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "ADD FOREIGN KEY": LockRule(M.SHARE_ROW_EXCLUSIVE, "pg_locks"),  # both tables
    "ATTACH PARTITION (parent)": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),
    "ATTACH PARTITION (partition)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "DETACH PARTITION": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),        # parent and partition
    "DETACH PARTITION CONCURRENTLY": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "docs"),
    # its second transaction takes ACCESS EXCLUSIVE on the partition (sql-altertable.html; measured: it waits for a
    # session that only reads the partition)
    "DETACH PARTITION CONCURRENTLY (partition)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    # DROP TABLE and DETACH PARTITION: the parent's DEFAULT partition, whose bound changes
    "DEFAULT PARTITION BOUND": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "DROP PARTITION (parent)": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    # a partition that joins or leaves takes the parent's foreign keys along: the tables on their other side
    "PARTITION FOREIGN KEY": LockRule(M.SHARE_ROW_EXCLUSIVE, "pg_locks"),
    "PARTITION FOREIGN KEY EXISTS": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),   # ATTACH uses the partition's own
    "DETACH REFERENCED PARTITION": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
    "INHERIT (parent)": LockRule(M.SHARE_UPDATE_EXCLUSIVE, "pg_locks"),      # CREATE TABLE ... INHERITS too
    "NO INHERIT (parent)": LockRule(M.ACCESS_SHARE, "pg_locks"),
    "ANALYZE ONLY (children)": LockRule(M.ACCESS_SHARE, "pg_locks"),
    # the DEFAULT partition is scanned for rows that belong to the new partition
    # (sql-createtable.html, ddl-partitioning.html 5.12.2.2; pg_locks on PostgreSQL 18.7)
    "DEFAULT PARTITION SCAN": LockRule(M.ACCESS_EXCLUSIVE, "pg_locks"),
}

# ----------------------------------------------------------------- ALTER TABLE

_ALTER_SUE = {
    "AT_SetStatistics", "AT_SetOptions", "AT_ResetOptions", "AT_ValidateConstraint",
    "AT_ClusterOn", "AT_DropCluster",
}
_ALTER_SRE = {
    "AT_EnableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig", "AT_DisableTrig",
    "AT_EnableTrigAll", "AT_DisableTrigAll", "AT_EnableTrigUser", "AT_DisableTrigUser",
}
# Storage parameters that only need SHARE UPDATE EXCLUSIVE (ALTER TABLE docs, SET (...)):
# fillfactor, toast and autovacuum parameters, and the planner parameter parallel_workers.
# The vacuum parameters vacuum_truncate, vacuum_index_cleanup and log_autovacuum_min_duration take
# it too (measured in pg_locks on PostgreSQL 18.7; user_catalog_table: ACCESS EXCLUSIVE), and of the index
# parameters fillfactor and deduplicate_items (fastupdate: ACCESS EXCLUSIVE).
_SUE_RELOPTIONS = re.compile(
    r"^(fillfactor|parallel_workers|autovacuum_\w+|toast\.\w+|toast_tuple_target"
    r"|vacuum_truncate|vacuum_index_cleanup|log_autovacuum_min_duration|deduplicate_items)$")

_ALTER_VERIFIED = {
    # measured with pg_locks (tests/test_lock_catalog.py)
    "AT_AddColumn", "AT_DropColumn", "AT_AlterColumnType", "AT_ColumnDefault", "AT_SetNotNull",
    "AT_DropNotNull", "AT_SetStatistics", "AT_SetOptions", "AT_SetStorage", "AT_SetCompression",
    "AT_AddConstraint", "AT_ValidateConstraint", "AT_DropConstraint", "AT_DisableTrig",
    "AT_EnableTrig", "AT_SetRelOptions", "AT_SetUnLogged", "AT_ClusterOn", "AT_ChangeOwner",
    "AT_ReplicaIdentity", "AT_EnableRowSecurity", "AT_AlterConstraint", "AT_SetTableSpace",
    "AT_AttachPartition", "AT_DetachPartition",
}


def alter_subcommand_lock(raw_type: str, details: dict[str, Any]) -> LockRule:
    """Lock taken on the altered table by one ALTER TABLE subcommand."""
    provenance = "pg_locks" if raw_type in _ALTER_VERIFIED else "default"
    if raw_type in _ALTER_SUE:
        return LockRule(M.SHARE_UPDATE_EXCLUSIVE, provenance)
    if raw_type in _ALTER_SRE:
        return LockRule(M.SHARE_ROW_EXCLUSIVE, provenance)
    if raw_type in {"AT_SetRelOptions", "AT_ResetRelOptions"}:
        options = details.get("options") or []
        if options and all(_SUE_RELOPTIONS.match(o) for o in options):
            return LockRule(M.SHARE_UPDATE_EXCLUSIVE, provenance)
        return LockRule(M.ACCESS_EXCLUSIVE, provenance)
    if raw_type == "AT_AddConstraint" and details.get("constraint_type") == "FOREIGN":
        return LockRule(M.SHARE_ROW_EXCLUSIVE, provenance)
    if raw_type == "AT_AttachPartition":
        return STATEMENT_LOCKS["ATTACH PARTITION (parent)"]
    if raw_type == "AT_DetachPartition":
        key = "DETACH PARTITION CONCURRENTLY" if details.get("concurrent") else "DETACH PARTITION"
        return STATEMENT_LOCKS[key]
    return LockRule(M.ACCESS_EXCLUSIVE, provenance)


# Functions whose result differs per row: a DEFAULT using them forces a table rewrite
# when adding a column. now()/current_timestamp are STABLE and do not.
_VOLATILE_DEFAULT_FUNCS = {
    "random", "clock_timestamp", "timeofday", "gen_random_uuid", "uuidv4", "uuidv7",
    "nextval", "txid_current", "random_normal",
}
_KNOWN_NONVOLATILE_FUNCS = {
    "now", "current_timestamp", "current_date", "localtimestamp", "transaction_timestamp",
    "statement_timestamp", "lower", "upper", "length", "coalesce", "make_interval",
    "to_timestamp", "to_date", "jsonb_build_object", "json_build_object",
}
_SERIAL_TYPES = {"serial", "bigserial", "smallserial", "serial4", "serial8", "serial2"}


def volatile_calls(expression: str) -> tuple[set[str], set[str]]:
    """The functions an expression calls: those known to be volatile, and those whose volatility is not known."""
    calls = {c.lower().split(".")[-1] for c in re.findall(r"([A-Za-z_][\w.]*)\s*\(", expression)}
    return calls & _VOLATILE_DEFAULT_FUNCS, calls - _VOLATILE_DEFAULT_FUNCS - _KNOWN_NONVOLATILE_FUNCS


# ALTER COLUMN TYPE without a rewrite. PostgreSQL 18 docs: "if the USING clause does not change the
# column contents and the old type is either binary coercible to the new type or an unconstrained
# domain over the new type, a table rewrite is not needed"; length / precision coercions that cannot
# change a value are skipped too (https://www.postgresql.org/docs/18/sql-altertable.html, Notes).
# Measured on PostgreSQL 18.7 (relfilenode of the table and of an index on the column, before and
# after): no rewrite and no index rebuild for varchar(n) -> varchar(m >= n) / varchar / text,
# varchar <-> text, numeric(p,s) -> numeric(q >= p, s) / numeric, and timestamp / timestamptz / time /
# timetz / interval / bit varying to a precision or length that is not smaller (or none). A rewrite
# for a smaller length or precision, another numeric scale, a limit on an unlimited type
# (text -> varchar(n), numeric -> numeric(p,s)), char(n), int -> bigint, a USING expression that
# changes the value, and timestamp -> timestamptz unless TimeZone is UTC.
# Keeping the rows does not keep everything built on them: see Resolver.type_change.
_TYPE_ALIASES = {
    "varchar": "character varying", "character varying": "character varying", "text": "text",
    "numeric": "numeric", "decimal": "numeric",
    "timestamp": "timestamp without time zone", "timestamp without time zone": "timestamp without time zone",
    "timestamptz": "timestamp with time zone", "timestamp with time zone": "timestamp with time zone",
    "time": "time without time zone", "time without time zone": "time without time zone",
    "timetz": "time with time zone", "time with time zone": "time with time zone",
    "interval": "interval", "varbit": "bit varying", "bit varying": "bit varying",
    "int": "integer", "int4": "integer", "integer": "integer", "int8": "bigint", "bigint": "bigint",
    "int2": "smallint", "smallint": "smallint", "bool": "boolean", "boolean": "boolean",
}
_PRECISION_TYPES = {"timestamp without time zone", "timestamp with time zone", "time without time zone",
                    "time with time zone", "interval", "bit varying"}
_TYPE_RE = re.compile(r"^(?:pg_catalog\.)?([a-z][a-z0-9 ]*?)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?"
                      r"((?:\s+with(?:out)?\s+time\s+zone)?)$")


def _type_parts(text: str | None) -> tuple[str, tuple[int, ...] | None] | None:
    """('character varying', (20,)) for 'varchar(20)' or 'character varying(20)' (format_type);
    None for anything this rule does not know (arrays, domains, quoted or qualified names)."""
    m = _TYPE_RE.match((text or "").strip().lower())
    if m is None:
        return None
    name = " ".join((m.group(1) + m.group(4)).split())
    base = _TYPE_ALIASES.get(name)
    if base is None:
        return None
    mods = tuple(int(g) for g in m.group(2, 3) if g is not None) or None
    return base, mods


def type_change_keeps_rows(old_type: str | None, new_type: str | None) -> bool:
    """True when ALTER COLUMN TYPE from ``old_type`` (pg format_type) to ``new_type`` rewrites
    neither the table nor a plain index on the column on PostgreSQL 18, as long as the collation stays
    (measured, see above). False whenever unsure: a rewrite predicted too often is a cautious answer, a missing one is not."""
    old, new = _type_parts(old_type), _type_parts(new_type)
    if old is None or new is None:
        return False
    if old == new:
        return True
    (ob, om), (nb, nm) = old, new
    if {ob, nb} <= {"character varying", "text"}:
        if nb == "text" or nm is None:      # to text or unlimited varchar
            return True
        return ob == "character varying" and om is not None and nm[0] >= om[0]
    if ob != nb:
        return False
    if nm is None:                          # dropping the limit
        return True
    if om is None:                          # adding a limit to an unlimited type
        return False
    if ob == "numeric":
        (op, os_), (np_, ns) = (om + (0,))[:2], (nm + (0,))[:2]
        return ns == os_ and np_ >= op
    return ob in _PRECISION_TYPES and nm[0] >= om[0]


def alter_subcommand_work(raw_type: str, details: dict[str, Any],
                          old_type: str | None = None, kept_work: Work | None = None) -> tuple[Work, str | None]:
    """Physical work done by an ALTER TABLE subcommand, with an optional caveat.

    This is a first approximation used for lock-duration estimates; phase 4's
    migration analyzer refines it (binary-coercible type changes, existing CHECK
    constraints that make SET NOT NULL skip the scan, ...). ``old_type`` is the column's
    type in the snapshot, for ALTER COLUMN TYPE; None when unknown or changed earlier in the script.
    ``kept_work``: what such a type change still does when it keeps the rows (Resolver.type_change).
    ``details`` come from Resolver.work_details, which adds what only the snapshot knows: whether the type of a new
    column is a domain that forces a rewrite, the volatility of the functions in its DEFAULT, and whether a generated
    column is STORED.
    """
    if raw_type == "AT_AddColumn":
        ctype = (details.get("type") or "").lower()
        if details.get("generated_kind") == "STORED" or details.get("identity") or ctype in _SERIAL_TYPES:
            return Work.REWRITE, msg("Stored generated / identity / serial kolon tüm satırları yazar.", "A stored generated / identity / serial column writes every row.")
        # "Adding a column with a volatile DEFAULT [...], a stored generated column, an identity column, or a column
        # of a domain data type that has constraints will cause the entire table and its indexes to be rewritten"
        # (https://www.postgresql.org/docs/18/sql-altertable.html, Notes)
        if details.get("domain_rewrites"):
            return Work.REWRITE, msg("Kısıtı (CHECK / NOT NULL) ya da volatile DEFAULT'u olan bir domain tipinde kolon, tabloyu ve "
                                     "indekslerini baştan yazdırır.", "A column of a domain that has a constraint (CHECK / NOT NULL) "
                                     "or a volatile DEFAULT rewrites the table and its indexes.")
        if details.get("domain_rewrites", False) is None:
            return Work.UNKNOWN, msg(f"{details.get('type')} tipi snapshot'ta yok; kısıtlı bir domain ise tablo yeniden yazılır.",
                                     f"The type {details.get('type')} is not in the snapshot; if it is a domain with a constraint, "
                                     "the table is rewritten.")
        constraints = details.get("constraints") or []
        if {"PRIMARY", "UNIQUE"} & set(constraints):
            return Work.INDEX_BUILD, None
        default = details.get("default")
        if default:
            volatile, unknown = details.get("default_calls") or volatile_calls(default)
            if volatile:
                return Work.REWRITE, msg("Volatile DEFAULT ifadesi her satıra ayrı değer yazar (tablo yeniden yazılır).", "A volatile DEFAULT expression writes a separate value to each row (the table is rewritten).")
            if unknown:
                return Work.UNKNOWN, (
                    msg(f"DEFAULT içindeki fonksiyonların ({', '.join(sorted(unknown))}) volatility'si "
                    "bilinmiyor; VOLATILE ise tablo yeniden yazılır.", f"The volatility of the functions in DEFAULT ({', '.join(sorted(unknown))}) is unknown; "
"if VOLATILE, the table is rewritten.")
                )
        # A foreign key on a new column of NULLs is not verified (no scan on PostgreSQL 18,
        # tests/test_fk_duration.py).
        if "CHECK" in constraints or ("FOREIGN" in constraints and default):
            return Work.SCAN, None
        if details.get("not_null") and not default:
            return Work.SCAN, msg("DEFAULT olmadan NOT NULL kolon, tablo boş değilse hata verir.", "A NOT NULL column without DEFAULT fails if the table is not empty.")
        return Work.METADATA, None
    if raw_type == "AT_AlterColumnType":
        if kept_work is not None and not details.get("using") \
                and type_change_keeps_rows(old_type, details.get("type")):
            return kept_work, None
        return Work.REWRITE, (
            msg("Tip değişikliği genellikle tabloyu ve indeksleri yeniden yazar; bazı değişiklikler "
            "(ör. varchar(n) büyütme, varchar → text) yazmaz. Kesin sonuç için --shadow ile ölçün.", "A type change usually rewrites the table and its indexes; some changes do not "
"(e.g. growing varchar(n), varchar → text). Measure with --shadow for a definite answer.")
        )
    if raw_type == "AT_SetExpression":
        # "Existing data in stored generated columns is rewritten" (sql-altertable.html); a VIRTUAL column has none
        kind = details.get("generated_kind")
        if kind is None:
            return Work.UNKNOWN, msg("Kolonun STORED mu VIRTUAL mı olduğu bilinmiyor; STORED ise tablo yeniden yazılır.",
                                     "Whether the column is STORED or VIRTUAL is not known; if STORED, the table is rewritten.")
        return (Work.REWRITE if kind == "STORED" else Work.METADATA), None
    if raw_type == "AT_SetNotNull":
        return Work.SCAN, msg("Geçerli bir CHECK (kolon IS NOT NULL) kısıtı varsa tarama atlanır.", "The scan is skipped if a valid CHECK (column IS NOT NULL) constraint exists.")
    if raw_type == "AT_AddConstraint":
        ctype = details.get("constraint_type")
        if ctype in {"FOREIGN", "CHECK", "NOTNULL"}:
            return (Work.METADATA, None) if details.get("not_valid") else (Work.SCAN, None)
        if ctype in {"PRIMARY", "UNIQUE"}:
            return (Work.SCAN, None) if details.get("using_index") else (Work.INDEX_BUILD, None)
        if ctype == "EXCLUSION":
            return Work.INDEX_BUILD, None
        return Work.UNKNOWN, None
    if raw_type == "AT_ValidateConstraint":
        return Work.SCAN, None
    if raw_type in {"AT_SetLogged", "AT_SetUnLogged", "AT_SetTableSpace", "AT_SetAccessMethod"}:
        return (Work.METADATA, None) if details.get("unchanged") else (Work.REWRITE, None)
    if raw_type == "AT_AttachPartition":
        return Work.SCAN, msg("Bölümleme kısıtını doğrulayan uygun bir CHECK yoksa eklenen bölüm taranır.", "The attached partition is scanned unless a suitable CHECK constraint proves the partition constraint.")
    return Work.METADATA, None


# ----------------------------------------------------------------- duration model

# One B-tree index entry beyond its key: the 8-byte IndexTupleData header and the 4-byte line pointer
# (https://www.postgresql.org/docs/18/storage-page-layout.html), rounded up for alignment.
INDEX_TUPLE_OVERHEAD = 16
# pg_stats.avg_width is the stored size, compressed for long text: StackSample's question bodies averaged
# 865 bytes there and 1,412 bytes as text (octet_length) on PostgreSQL 18. GIN builds parse the text
# itself, so the stored width is doubled.
GIN_VALUE_FACTOR = 2.0
# key width when pg_stats has none (statistics not readable, or the column never analyzed)
DEFAULT_KEY_WIDTH = 32
# Sorting is most of a B-tree build, and some types compare slower than their width says: numeric calls a
# function, text in a linguistic collation the C library's strcoll. Counted as extra key bytes per column, so
# one speed fits all types. Measured on PostgreSQL 18 (8M rows, 512 MB maintenance_work_mem, two runs):
# integer, bigint and timestamp 1.2-1.4 s; numeric 2.5-3.3 s, two repeating numerics 5.5-5.6 s; 12-character
# text 6.4-6.6 s in en_US.utf8 and 1.7 s with COLLATE "C"; 8-character repeating text 3.6-3.8 s and 2.0 s.
# At the integers' speed that is 19-34 bytes per numeric and 39-83 per text column.
NUMERIC_KEY_EXTRA = 32
TEXT_KEY_EXTRA = 64


# A hash index puts equal keys in one bucket; an insert walks that bucket's overflow chain from its primary page
# until a page has room (_hash_doinsert, src/backend/access/hash/hashinsert.c), so n equal keys cost ~n^2 page
# visits. The documentation calls hash indexes "most suitable for unique, nearly unique data or data with a low
# number of rows per hash bucket" (https://www.postgresql.org/docs/18/hash-index.html). Measured on PostgreSQL 18
# (one int column, 6 values): 160k rows 0.94 s, 320k 2.8 s, 640k 12.2 s - about this many seconds per
# (rows of one value)^2, summed over the values; 1,000 values took 0.7 s for 640k rows. On the NYC taxi trips
# (benchmarks/RESULTS.md) a hash index on ratecode_id (97% one value, 22M rows) had done 9% after 2.5 hours,
# slower than this constant says (~26 hours in all): its 430 MB bucket chain did not fit in shared buffers. So
# the figure is a lower bound.
HASH_DUPLICATE_SECONDS = 2.0e-10


@dataclass(frozen=True)
class IndexSpec:
    """An index a statement builds: its method and key columns (a plain column name, an expression's
    text, or None for an expression the snapshot does not spell out; then ``definition`` is searched)."""

    method: str
    columns: tuple[str | None, ...]
    definition: str | None = None
    byte_order: tuple[bool, ...] = ()     # per column: its text is compared byte by byte (COLLATE "C")
    n_key_columns: int | None = None      # the columns after these are INCLUDE columns: stored, not sorted


@dataclass(frozen=True)
class CacheStats:
    """How production's cache has behaved, from its cumulative statistics (``Snapshot.throughput["cache"]``).

    ``hit_ratio``: per table and index ("schema.name"), the share of block requests served from shared
    buffers: ``*_blks_hit / (*_blks_hit + *_blks_read)`` in pg_statio_all_tables / pg_statio_all_indexes.
    A "read" there may have come from the kernel's page cache - the views do not tell them apart
    (https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-STATS-VIEWS) - so the share of
    disk reads is at most 1 - hit_ratio.

    ``read_ms``: mean wait per read operation of client backends on relations in the normal context,
    ``read_time / reads`` in pg_stat_io; only with track_io_timing on
    (https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-IO-VIEW). Kernel-cache
    reads and sequential reads helped by read-ahead are in the mean too, so it is lower than a random disk
    read: on the benchmark machine 0.14 ms against 0.53 ms measured for D8's index searches. It is therefore
    used only when it is slower than ``random_read_ms`` (locks.LockAnalyzer._cold). If track_io_timing was
    turned on after the last statistics reset, reads before it count with no time and the mean is lower
    still - again on the side the rule ignores."""

    hit_ratio: tuple[tuple[str, float], ...] = ()
    read_ms: float | None = None

    def hit_for(self, name: str) -> float | None:
        return dict(self.hit_ratio).get(name)

    @classmethod
    def from_snapshot(cls, measured: dict | None) -> "CacheStats | None":
        cache = (measured or {}).get("cache") or {}
        hits = cache.get("hit_ratio") or {}
        hits = tuple(sorted((k, float(v)) for k, v in hits.items()
                            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1))
        read_ms = cache.get("read_ms")
        read_ms = float(read_ms) if isinstance(read_ms, (int, float)) and not isinstance(read_ms, bool) \
            and read_ms > 0 else None
        return cls(hits, read_ms) if hits or read_ms else None


@dataclass(frozen=True)
class Throughput:
    """How fast the production server does each kind of work; drives lock-duration estimates.

    The defaults are deliberately conservative. The phase 7 benchmark measured 5-12x higher
    speeds on a 16-core NVMe machine with a warm cache (benchmarks/RESULTS.md), but real
    production servers have cold caches, concurrent load and replication. Teams calibrate
    them for their own hardware with ``[throughput]`` in .preflight.toml; the benchmark
    (benchmarks/run_benchmark.py) prints a suggested section.
    """

    scan_mb_per_s: float = 150.0
    # index methods other than B-tree and GIN (hash, GiST, SP-GiST, BRIN): table MB per second. Their build
    # time is not modelled further; the report says so.
    index_build_mb_per_s: float = 50.0
    # B-tree build after the table scan: MB of index entries (rows x (key width + INDEX_TUPLE_OVERHEAD), plus
    # NUMERIC_KEY_EXTRA / TEXT_KEY_EXTRA) sorted and written per second. About 110-170 MB/s on the benchmark
    # machine; the default is about 8x slower, as for a table scan.
    index_key_mb_per_s: float = 15.0
    # GIN build after the table scan: MB of indexed values (rows x avg_width x GIN_VALUE_FACTOR) turned into
    # entries per second; to_tsvector's parsing is most of it. StackSample: 30-36 MB/s; the default is
    # about 6x slower.
    gin_mb_per_s: float = 5.0
    rewrite_mb_per_s: float = 40.0
    dml_rows_per_s: float = 20_000.0
    # one random 8 kB page read from disk (cold cache), ms. Measured 0.53 ms on the benchmark machine
    # (local NVMe through Docker Desktop, benchmarks/RESULTS.md); cloud block storage is typically
    # around 1 ms. Used only for the cold-cache figure, which says it is an assumption.
    random_read_ms: float = 1.0
    source: str = "varsayılan"   # where the values came from, shown in reports ("varsayılan" = built-in)
    measured: tuple[str, ...] = ()  # with source "ölçüldü": the fields measured on production
    # with source "ölçüldü": the median of the past runs, without the margins (key, MB/s or rows/s)
    typical: tuple[tuple[str, float], ...] = ()
    # production's cache statistics (CacheStats); set from the snapshot whatever the speeds' source
    cache: CacheStats | None = None

    def typical_for(self, key: str) -> float | None:
        """The median speed measured on production for ``key``; None if not measured."""
        return dict(self.typical).get(key)

    @property
    def label(self) -> str:
        """``source`` for display, in the current language."""
        return msg("varsayılan", "default") if self.source == "varsayılan" else self.source

    def usual_for(self, key: str) -> float | None:
        """The speed without a margin: production's median if measured, FAST_SERVER's for a built-in speed, the value
        itself if set in .preflight.toml. None for a measured speed without a median (older snapshots)."""
        if self.is_default(key):
            return FAST_SERVER.get(key)
        return self.typical_for(key) if self.source == "ölçüldü" else getattr(self, key)

    def is_default(self, key: str) -> bool:
        """Whether ``key`` is the built-in conservative speed: not measured on production and not set
        in .preflight.toml (a [throughput] section may set only some of the values)."""
        if self.source == "varsayılan":
            return True
        if self.source == "ölçüldü":
            return key not in self.measured
        return getattr(self, key) == getattr(DEFAULT_THROUGHPUT, key)

    def label_for(self, key: str) -> str:
        """Where one value came from: a measured snapshot may measure only some of them."""
        if self.source == "ölçüldü":
            return (msg("canlıdan ölçüldü", "measured on production") if key in self.measured
                    else msg("varsayılan", "default"))
        return self.label

    @classmethod
    def from_snapshot(cls, measured: dict | None) -> "Throughput | None":
        """The speeds a snapshot measured from production's history (``Snapshot.throughput``)."""
        values = (measured or {}).get("values") or {}
        known = {f for f in cls.__dataclass_fields__ if f not in ("source", "measured", "typical", "cache")}
        values = {k: float(v) for k, v in values.items() if k in known and isinstance(v, (int, float)) and v > 0}
        if not values:
            return None
        typical = (measured or {}).get("typical") or {}
        typical = tuple(sorted((k, float(v)) for k, v in typical.items()
                               if k in values and isinstance(v, (int, float)) and v > 0))
        return cls(**values, source="ölçüldü", measured=tuple(sorted(values)), typical=typical)

    def mb_per_s(self, work: Work) -> float:
        return {Work.SCAN: self.scan_mb_per_s, Work.INDEX_BUILD: self.index_build_mb_per_s,
                Work.REWRITE: self.rewrite_mb_per_s}[work]


# What the built-in speeds are on a fast server: from the seven quiet benchmark runs on one machine (16 CPUs, NVMe, data mostly
# in memory). About the medians, except GIN (the lower of two) and DML (the best fit) (benchmarks/RESULTS.md, fast-server figure).
# About half of the statements took longer than the figure these give, so it is a typical value and no lower bound.
FAST_SERVER = {"scan_mb_per_s": 1_500.0, "index_key_mb_per_s": 75.0, "gin_mb_per_s": 30.0, "index_build_mb_per_s": 250.0,
               "rewrite_mb_per_s": 140.0, "dml_rows_per_s": 70_000.0}

DEFAULT_THROUGHPUT = Throughput()
# Kept for callers that only need the defaults (e.g. the benchmark's calibration table).
THROUGHPUT_MB_PER_S = {w: DEFAULT_THROUGHPUT.mb_per_s(w) for w in (Work.SCAN, Work.INDEX_BUILD, Work.REWRITE)}
DML_ROWS_PER_S = DEFAULT_THROUGHPUT.dml_rows_per_s
