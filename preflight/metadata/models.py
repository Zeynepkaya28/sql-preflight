"""Metadata snapshot model: schema + statistics of a production database.

The snapshot never contains row data. It holds catalog information only
(pg_class, pg_attribute, pg_index, pg_constraint, pg_trigger, pg_stats,
pg_settings) and is serialized to JSON so later phases (shadow DB, analyzers)
and CI runs can work without a live production connection.
"""

from __future__ import annotations

from preflight.i18n import msg

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from preflight.common import InputError, Note, from_dict, to_jsonable, write_private

SNAPSHOT_FORMAT_VERSION = 2


@lru_cache(maxsize=4096)
def _key_count_from_definition(definition: str) -> int | None:
    """Number of key columns in a pg_get_indexdef() text, or None if it does not parse."""
    from pglast import ast, parse_sql

    try:
        stmt = parse_sql(definition)[0].stmt
    except Exception:   # noqa: BLE001 - an unparsable definition leaves the split unknown
        return None
    if not isinstance(stmt, ast.IndexStmt) or not stmt.indexParams:
        return None
    return len(stmt.indexParams)


@dataclass
class ServerInfo:
    version: str
    version_num: int
    database: str
    in_recovery: bool
    block_size: int
    current_user: str | None = None
    # transaction ID / multixact age of the database (age(datfrozenxid), mxid_age(datminmxid))
    xid_age: int | None = None
    mxid_age: int | None = None


@dataclass
class Column:
    name: str
    attnum: int
    type: str
    not_null: bool
    default: str | None = None     # None also when has_default but the text was unavailable
    has_default: bool = False
    generated: str | None = None   # "s" stored, "v" virtual (PG18), None
    identity: str | None = None    # "a" always, "d" by default, None
    stats_target: int | None = None  # NULL in PG17+ means "use default_statistics_target"
    collation: str | None = None   # only when different from the type's default collation


@dataclass
class ColumnStats:
    """One row of pg_stats. Array-valued fields are kept in their PostgreSQL text
    form (e.g. ``{1,2,3}``) because that is what the stats import functions accept."""

    attname: str
    inherited: bool
    null_frac: float | None = None
    avg_width: int | None = None
    n_distinct: float | None = None
    most_common_vals: str | None = None
    most_common_freqs: list[float] | None = None
    histogram_bounds: str | None = None
    correlation: float | None = None
    most_common_elems: str | None = None
    most_common_elem_freqs: list[float] | None = None
    elem_count_histogram: list[float] | None = None
    range_length_histogram: str | None = None
    range_empty_frac: float | None = None
    range_bounds_histogram: str | None = None


@dataclass
class Index:
    name: str
    definition: str | None         # None: table was locked during the snapshot
    method: str
    columns: list[str | None]      # None = expression column
    is_unique: bool
    is_primary: bool
    is_valid: bool
    is_ready: bool
    is_partial: bool
    reltuples: float
    relpages: int
    size_bytes: int | None = None
    constraint: str | None = None  # owning PRIMARY KEY / UNIQUE / EXCLUDE constraint
    is_inherited: bool = False     # partition index attached to a parent index
    is_replica_identity: bool = False  # REPLICA IDENTITY USING INDEX this index
    stats: list[ColumnStats] = field(default_factory=list)  # expression indexes only
    # pg_index.indnkeyatts: the first n entries of `columns` are key columns, the rest are
    # INCLUDE (non-key) columns (https://www.postgresql.org/docs/18/catalog-pg-index.html).
    # None in snapshots taken before this field existed; see `key_columns`.
    n_key_columns: int | None = None

    @property
    def key_columns(self) -> list[str | None] | None:
        """The index's key columns, without INCLUDE columns. None when they are unknown:
        callers must then not treat the index as a key (no optimistic guess)."""
        n = self._key_count()
        return None if n is None else list(self.columns[:n])

    @property
    def include_columns(self) -> list[str | None] | None:
        """The INCLUDE (non-key) columns, or None when the split is unknown."""
        n = self._key_count()
        return None if n is None else list(self.columns[n:])

    def _key_count(self) -> int | None:
        # The one place that decides the key / INCLUDE split. Snapshot field first; for older
        # snapshots the definition's key list (IndexStmt.indexParams, INCLUDE is
        # indexIncludingParams); without either the split is unknown.
        n = self.n_key_columns
        if n is None and self.definition:
            n = _key_count_from_definition(self.definition)
        if n is None or not 0 < n <= len(self.columns):
            return None
        return n


@dataclass
class Constraint:
    name: str
    type: str            # p, u, c, f, x, n (PG18: NOT NULL constraints are cataloged)
    definition: str | None  # None: table was locked during the snapshot
    validated: bool
    enforced: bool = True  # PG18: constraints can be NOT ENFORCED
    is_local: bool = True  # False: inherited from a partitioned parent


@dataclass
class Trigger:
    name: str
    timing: str          # BEFORE | AFTER | INSTEAD OF
    events: list[str]    # INSERT, UPDATE, DELETE, TRUNCATE
    level: str           # ROW | STATEMENT
    enabled: str         # O (origin), D (disabled), R (replica), A (always)
    is_constraint_trigger: bool
    definition: str
    function: str
    function_language: str
    function_source: str | None = None


@dataclass
class Rule:
    name: str
    event: str
    definition: str | None


@dataclass
class TableWorkload:
    """Average query rates on a table, aggregated from pg_stat_statements.

    Only numbers are kept: query texts are parsed in memory to find the tables they touch
    and are never stored (they may contain sensitive literals or comments)."""

    reads_per_s: float           # statements that read the table and do not write it
    writes_per_s: float          # INSERT / UPDATE / DELETE / MERGE on the table
    read_mean_ms: float | None
    write_mean_ms: float | None
    observed_seconds: float      # shortest observation window among the contributing entries
    statements: int              # distinct pg_stat_statements entries


@dataclass
class Table:
    schema: str
    name: str
    kind: str            # r table, p partitioned, m matview, f foreign
    persistence: str     # p permanent, u unlogged, t temp
    reltuples: float     # -1: never vacuumed/analyzed
    relpages: int
    relallvisible: int
    relallfrozen: int | None
    size_bytes: int | None
    total_size_bytes: int | None
    size_is_estimate: bool
    definitions_incomplete: bool
    is_partition: bool
    parent: str | None
    replica_identity: str
    can_read_stats: bool
    reloptions: list[str] = field(default_factory=list)
    partition_key: str | None = None     # PARTITION BY ... (partitioned tables)
    partition_bound: str | None = None   # FOR VALUES ... (partitions)
    view_definition: str | None = None   # materialized views
    populated: bool | None = None        # materialized views: False after WITH NO DATA. None: not captured
    last_analyze: str | None = None
    last_autoanalyze: str | None = None
    n_live_tup: int | None = None
    n_dead_tup: int | None = None
    n_mod_since_analyze: int | None = None
    xid_age: int | None = None    # age(relfrozenxid); None for relations without storage
    mxid_age: int | None = None   # mxid_age(relminmxid)
    columns: list[Column] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    constraints: list[Constraint] = field(default_factory=list)
    triggers: list[Trigger] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    stats: list[ColumnStats] = field(default_factory=list)
    workload: TableWorkload | None = None
    # Tables that inherit from this one directly (CREATE TABLE ... INHERITS), of every schema; not partitions.
    # None: not captured (older snapshot), then ``parent`` of the other tables is all there is.
    inheritance_children: list[str] | None = None

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass
class ForeignKey:
    name: str
    schema: str
    table: str
    columns: list[str]
    ref_schema: str
    ref_table: str
    ref_columns: list[str]
    on_delete: str       # NO ACTION | RESTRICT | CASCADE | SET NULL | SET DEFAULT
    on_update: str
    deferrable: bool
    initially_deferred: bool
    validated: bool
    enforced: bool
    is_inherited: bool   # partition-level clone of a parent's FK (conparentid <> 0)
    definition: str
    # ON DELETE SET NULL / SET DEFAULT (col, ...) (PG15+, pg_constraint.confdelsetcols): the only
    # columns the action changes. None: all FK columns (no column list, or an older snapshot).
    delete_set_columns: list[str] | None = None
    # Whether the internal trigger on the referenced table that carries out ON DELETE fires in a
    # normal session (tgenabled O or A; ALTER TABLE ... DISABLE TRIGGER ALL sets D). None: not
    # captured (older snapshot).
    delete_trigger_enabled: bool | None = None
    # The unique index of the referenced table that it depends on (pg_constraint.conindid): of two on the same columns only this one
    # cannot be dropped. None: not captured (older snapshot).
    ref_index: str | None = None


@dataclass
class Extension:
    name: str
    version: str
    schema: str


@dataclass
class UserType:
    schema: str
    name: str
    kind: str                          # enum | domain | composite | range | other
    enum_labels: list[str] = field(default_factory=list)
    base_type: str | None = None       # domain
    domain_not_null: bool = False
    domain_default: str | None = None
    domain_constraints: list[str] = field(default_factory=list)
    domain_constraint_names: list[list[str]] | None = None  # [name, c(heck) or n(ot null)]. None: not captured
    attributes: list[list[str]] = field(default_factory=list)  # composite: [name, type]


@dataclass
class Sequence:
    schema: str
    name: str
    data_type: str
    start: int
    increment: int
    min_value: int
    max_value: int
    cache: int
    cycle: bool


@dataclass
class SequenceUsage:
    """A sequence that feeds a column (serial, identity or OWNED BY) and how far it has come.

    ``last_value`` is the sequence counter, not row data: "The last sequence value written to
    disk" (https://www.postgresql.org/docs/18/view-pg-sequences.html). It is None when the
    sequence was never used or the snapshot role may not see it."""

    schema: str
    name: str
    table_schema: str
    table: str
    column: str
    column_type: str
    data_type: str
    increment: int
    min_value: int
    max_value: int
    cycle: bool
    identity: bool
    last_value: int | None = None
    # it belongs to the column (identity, serial, OWNED BY) and is dropped with it. None: not captured
    owned: bool | None = None

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass
class Publication:
    """A logical replication publication and the tables it publishes (pg_publication_tables,
    which already expands FOR ALL TABLES / FOR TABLES IN SCHEMA)."""

    name: str
    all_tables: bool
    insert: bool
    update: bool
    delete: bool
    truncate: bool
    via_root: bool
    tables: list[str] = field(default_factory=list)   # schema.table


@dataclass
class Function:
    schema: str
    name: str
    signature: str
    definition: str                    # pg_get_functiondef output


@dataclass
class EventTrigger:
    """pg_event_trigger, https://www.postgresql.org/docs/18/catalog-pg-event-trigger.html"""

    name: str
    event: str                         # ddl_command_start | ddl_command_end | sql_drop | table_rewrite | login
    tags: list[str] | None             # WHEN TAG IN (...); None: every command
    enabled: str                       # O (origin), D (disabled), R (replica), A (always)
    function: str                      # schema.name
    function_language: str
    function_definition: str | None    # None: written in C
    extension: str | None = None       # the extension it belongs to


@dataclass
class View:
    schema: str
    name: str
    definition: str | None             # None: locked during the snapshot
    # None: not captured (older snapshot), or locked
    triggers: list[Trigger] | None = None
    rules: list[Rule] | None = None            # without the one that is the view's query
    updatable: list[str] | None = None         # INSERT, UPDATE, DELETE: what works on it (pg_relation_is_updatable)
    columns: list[list[str]] | None = None     # [name, type]

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass
class Dependency:
    """An object that needs another one: dropping that one fails, or with CASCADE drops this one too (pg_depend,
    deptype 'n'). Foreign keys are not listed, ``Snapshot.foreign_keys`` has them."""

    kind: str                  # view | materialized view | rule | policy | trigger | default | generated column |
                               # constraint | column | table | index | function | type | attribute | publication | other
    name: str                  # for a column, default or generated column: the column's name; for an attribute: its type
    relation: str | None       # "schema.name" of the table or view it belongs to, which is locked when it is dropped
    on_kind: str               # relation | constraint | function | type | row type
    on: str                    # "schema.name"; a function with its argument types, a constraint's table
    on_part: str | None = None     # a column of ``on``, or the constraint's name


@dataclass
class ExtendedStatistic:
    schema: str
    name: str
    table: str
    definition: str
    kinds: list[str]


@dataclass
class Snapshot:
    format_version: int
    captured_at: str
    tool_version: str
    server: ServerInfo
    schemas: list[str]
    settings: dict[str, dict[str, Any]]
    tables: list[Table] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    extended_statistics: list[ExtendedStatistic] = field(default_factory=list)
    extensions: list[Extension] = field(default_factory=list)
    types: list[UserType] = field(default_factory=list)
    sequences: list[Sequence] = field(default_factory=list)
    functions: list[Function] = field(default_factory=list)
    views: list[View] = field(default_factory=list)
    # None: not captured (snapshot taken by an older version) -> the analyses say so
    sequence_usage: list[SequenceUsage] | None = None
    publications: list[Publication] | None = None
    # pg_proc.provolatile of every function except information_schema (pg_catalog, extension and
    # C functions included): "schema.name/N" (N = argument count) -> "i" | "s" | "v", the most
    # volatile of the overloads with that argument count. Snapshots of 0.4.11 used "schema.name"
    # keys without pg_catalog. None: not captured (snapshot taken by an older version).
    function_volatility: dict[str, str] | None = None
    # speeds measured from production's own pg_stat_statements history when the snapshot was
    # taken: {"values": {"scan_mb_per_s": ...}, "samples": {"scan_mb_per_s": 4, ...}}; None when
    # not measured (older snapshot, pg_stat_statements missing, or too few samples). Since 0.4.32
    # also "typical": the median speeds without the margins, for the expected duration.
    throughput: dict[str, Any] | None = None
    # session_replication_role given with ALTER ROLE / ALTER DATABASE ... SET (pg_db_role_setting) for
    # this database: {"role": name or None (all roles), "all_databases": bool, "value": ...}. A
    # session of such a role starts with it. None: not captured (older snapshot).
    replication_role_settings: list[dict[str, Any]] | None = None
    # whether the database's default collation compares text byte by byte (the C locale, or the builtin
    # provider): sorting text for an index is then ~4x faster. None: not captured (older snapshot).
    byte_order_collation: bool | None = None
    # what depends on the relations, functions and types of ``schemas``, and on what is dropped along with them; the
    # dependent objects can be in any schema. None: not captured (older snapshot).
    dependencies: list[Dependency] | None = None
    event_triggers: list[EventTrigger] | None = None        # None: not captured (older snapshot)
    # Names only, to tell a name that does not exist from one that was not captured. None: older snapshot
    roles: list[str] | None = None
    tablespaces: list[str] | None = None
    type_names: list[str] | None = None        # "schema.name" of every type in every schema, without the array types
    other_functions: list[str] | None = None   # "schema.name" of aggregates and procedures: function_volatility has the rest
    policies: dict[str, list[str]] | None = None    # "schema.table" -> the names of its policies
    relation_names: list[str] | None = None    # "schema.name" of every relation in every schema, composite types included
    schema_names: list[str] | None = None
    # since 0.4.64: collation, language, server, wrapper, access method, statistics, text search configuration and dictionary -> the
    # names, "schema.name" for those that are in schemas; procedure -> one entry for each, also of the same name
    other_names: dict[str, list[str]] | None = None
    own_operators: bool | None = None          # a comparison or cast between built-in types or enums was added to PostgreSQL's
    own_arithmetic: bool | None = None         # the same for + - * / % ||
    # operator classes that are not PostgreSQL's own: [access method, "schema.name", type, whether it is the default for the type]
    own_operator_classes: list[list[Any]] | None = None
    notes: list[Note] = field(default_factory=list)

    def table(self, name: str, schema: str | None = None) -> Table | None:
        for t in self.tables:
            if t.name == name and (schema is None or t.schema == schema):
                return t
        return None

    def to_dict(self) -> dict[str, Any]:
        return to_jsonable(self)

    def save(self, path: str | Path) -> None:
        """Owner-only (0600): a snapshot holds sampled values and definitions from production."""
        write_private(path, json.dumps(self.to_dict(), ensure_ascii=False, indent=2))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Snapshot":
        version = data.get("format_version")
        if version != SNAPSHOT_FORMAT_VERSION:
            raise InputError(
                msg(f"Desteklenmeyen snapshot biçimi: {version} (beklenen {SNAPSHOT_FORMAT_VERSION}). "
                "Snapshot'ı bu sürümle yeniden alın.", f"Unsupported snapshot format: {version} (expected {SNAPSHOT_FORMAT_VERSION}). "
"Take the snapshot again with this version.")
            )
        return from_dict(cls, data)

    @classmethod
    def load(cls, path: str | Path) -> "Snapshot":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
