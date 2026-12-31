"""Resolve table references from SQL text against a metadata snapshot."""

from __future__ import annotations

import re
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Callable, Iterator

from pglast import parse_sql
from pglast.parser import ParseError

from preflight.analyzers import functions, renames
from preflight.analyzers.dependents import ScriptObjects
from preflight.analyzers.session_state import Session
from preflight.analyzers.lock_catalog import Work, volatile_calls
from preflight.analyzers.renames import Now
from preflight.i18n import msg
from preflight.metadata.models import Column, Constraint, ForeignKey, Index, Snapshot, Table, UserType
from preflight.parser.models import ObjectName, TableRef, cut


# pg_catalog's types and their SQL names (first word); none of them is a domain
# https://www.postgresql.org/docs/18/datatype.html
_BUILTIN_TYPES = frozenset("""
    bigint bigserial bit bool boolean box bpchar bytea char character cidr circle date datemultirange daterange dec decimal
    double float float4 float8 inet int int2 int2vector int4 int4multirange int4range int8 int8multirange int8range integer
    interval json jsonb jsonpath line lseg macaddr macaddr8 money name national nchar nummultirange numeric numrange oid
    oidvector path pg_lsn pg_snapshot point polygon real refcursor regclass regcollation regconfig regdictionary regnamespace
    regoper regoperator regproc regprocedure regrole regtype serial serial2 serial4 serial8 smallint smallserial text tid
    time timestamp timestamptz timetz tsmultirange tsquery tsrange tstzmultirange tstzrange tsvector txid_snapshot uuid
    varbit varchar xid xid8 xml
""".split())
# types of common extensions, which the snapshot leaves out; none of them is a domain
_EXTENSION_TYPES = frozenset("""
    citext cube geography geometry halfvec hstore isbn issn lquery ltree ltxtquery raster seg sparsevec vector
""".split())


def parse_search_path(value: str | None, current_user: str | None) -> list[str]:
    schemas: list[str] = []
    for part in (value or "").split(","):
        name = part.strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        if name == "$user":
            name = current_user or ""
        if name and name not in schemas:
            schemas.append(name)
    return schemas


def _mentions(text: str, column: str) -> bool:
    """Whether SQL text written by PostgreSQL (pg_get_indexdef, pg_get_constraintdef) names the column. A word
    in a string constant matches too: the cautious side."""
    quoted = '"' + column.replace('"', '""') + '"'
    return quoted in text or re.search(rf'(?<![\w"]){re.escape(column)}(?![\w"])', text) is not None


def _collation_parts(name: str | None) -> list[str]:
    if not name:
        return ["pg_catalog", "default"]
    return [q.replace('""', '"') if q else bare for q, bare in re.findall(r'"((?:[^"]|"")*)"|([^".]+)', name)]


def _same_collation(old: str | None, new: str | None) -> bool:
    """``old``: Column.collation; ``new``: the statement's COLLATE. Without COLLATE the column gets the new type's
    default collation, whatever it had ("if omitted, the collation is the default for the new column type",
    https://www.postgresql.org/docs/18/sql-altertable.html). An unqualified name is only taken for one in
    pg_catalog, which search_path looks at first."""
    a, b = _collation_parts(old), _collation_parts(new)
    return a == (b if len(b) > 1 else ["pg_catalog", *b])


@dataclass
class TypeChange:
    """What ALTER COLUMN TYPE does besides the table's rows, when it keeps those."""

    column: Column
    new_collation: str | None
    collation_changes: bool
    rebuilt: list[Index] = field(default_factory=list)
    rechecked: list[Constraint] = field(default_factory=list)

    @property
    def work(self) -> Work:
        return Work.INDEX_BUILD if self.rebuilt else Work.SCAN if self.rechecked else Work.METADATA


class Resolver:
    """Maps unqualified names to snapshot tables following ``search_path``.

    Tables created earlier in the analyzed script are remembered so that later
    references to them are recognised instead of being reported as missing.
    """

    def __init__(self, snapshot: Snapshot, search_path: list[str] | None = None) -> None:
        self.snapshot = snapshot
        if search_path is None:
            setting = snapshot.settings.get("search_path", {}).get("setting")
            search_path = parse_search_path(setting or '"$user", public', snapshot.server.current_user)
            self.path_names = tuple(parse_search_path(setting or '"$user", public', "$user"))
        else:
            self.path_names = tuple(search_path)
        # kept up to date by ScriptSearchPath while the statements of a script are analyzed
        self.search_path = search_path
        self.start_path = tuple(search_path)
        self.start_user = getattr(snapshot.server, "current_user", None)
        self.other_paths: list[list[str]] = []          # the path may also be one of these
        self.unknown_path: int | None = None            # the statement that set a path that is not known
        self.uncovered: frozenset[str] = frozenset()    # schemas of the path that the snapshot does not describe
        self.schemas_in_script: set[str] = set()
        self.created_in_script: set[str] = set()
        # tables whose columns an earlier statement changed (type, add, drop, rename) or that it
        # dropped: the snapshot's column types no longer describe them
        self.reshaped_in_script: set[str] = set()
        # tables the script writes rows into; for one it also created, the size is not known
        self.filled_in_script: set[str] = set()
        self.indexes_in_script: set[str] = set()
        self.types_in_script: dict[str, UserType] = {}
        self.name_sets: dict[str, tuple[set[str], set[str]]] = {}      # see refused_names.py; only what the snapshot says
        self.functions_in_script: set[str] = set()      # bare names; the snapshot does not describe them
        self.dropped_constraints: set[tuple[str, str]] = set()      # (table, constraint)
        self.objects = ScriptObjects(snapshot)
        self._current: Now | None = None
        self._script: Resolver | None = None            # see for_stored
        # what a ROLLBACK takes back; LockAnalyzer adds its own. Changed in place: the files of one CI run share them
        self.tracked: list[Any] = []
        self.track()
        self._marks: list[tuple[str | None, list[Any], dict[str, Any]]] = []       # BEGIN (None) and the savepoints

    @property
    def current(self) -> Now:
        """The snapshot's tables, foreign keys and sequences with the names they have at this point of the script."""
        if self._current is None or self._current.names != self.objects.names or self._current.type_names != self.objects.type_names:
            self._current = Now(self.snapshot, self.objects.names, self.objects.type_names, self.start_path)
        return self._current

    @property
    def tables(self) -> list[Table]:
        return self.current.tables

    def on_production(self, name: str) -> str | None:
        """The name that production has for a relation; None for one that the script made under the name of another one."""
        if name in self.objects.fresh:
            return None if name in self.relation_kinds else name
        return self.objects.names.get(name, name)

    def kind(self, name: str) -> str | None:
        """pg_class.relkind of a relation of the snapshot, by the name it has now."""
        return self.relation_kinds.get(self.objects.names.get(name, name))

    def for_stored(self) -> "Resolver":
        """Resolves the names in the queries of views and in rules of the snapshot, which are those the relations had when it
        was taken (see ``stored``), to the ones they have now: a view follows a table that is renamed."""
        out = Resolver(self.snapshot, None)
        out._script = self
        return out

    def renamed(self, old: str, new: str) -> None:
        """What is kept by name goes along. Called by ScriptObjects."""
        renames.moved(self.tracked, old, new)

    def covers(self, schema: str) -> bool:
        """Whether the snapshot describes the schema. One without any object looks the same as one that was left out
        of the snapshot, and does not count."""
        return schema in self._schemas or schema in self.schemas_in_script

    @cached_property
    def _schemas(self) -> set[str]:
        snap = self.snapshot
        objects = (o for kind in ("tables", "views", "sequences", "functions", "types") for o in getattr(snap, kind, None) or ())
        return set(getattr(snap, "schemas", None) or ()) | {o.schema for o in objects}

    @cached_property
    def relation_names(self) -> frozenset[str]:
        return frozenset(getattr(self.snapshot, "relation_names", None) or ())

    @cached_property
    def functions_by_name(self) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for f in getattr(self.snapshot, "functions", None) or ():
            out.setdefault(f.name, []).append(f)
        return out

    @cached_property
    def function_overloads(self) -> dict[str, dict[int | None, str]] | None:
        """functions.volatility_index of the snapshot, worked out once."""
        return functions.volatility_index(self.snapshot)

    @cached_property
    def volatility_by_name(self) -> dict[str, dict[str, set[str]]] | None:
        """Function name -> {schema: the volatilities of its overloads}; None when the snapshot does not have them."""
        index = self.function_overloads
        if index is None:
            return None
        out: dict[str, dict[str, set[str]]] = {}
        for key, overloads in index.items():
            schema, _, name = cut(key)
            out.setdefault(name, {})[schema] = set(overloads.values())
        return out

    @cached_property
    def stored(self) -> "Resolver":
        """Resolves the names in what the snapshot has as text (defaults, constraints, view queries): pg_get_expr and the
        like leave out a schema that the search_path of the snapshot's session finds
        (https://www.postgresql.org/docs/18/functions-info.html)."""
        return Resolver(self.snapshot, None)

    def schema_of(self, name: str, exists: Callable[[str], bool]) -> str | None:
        """The schema an unqualified name is found in along search_path; ``exists`` gets "schema.name". None when it is
        in none of them, or when that cannot be told (see why_unsure)."""
        found = {self._first(path, name, exists) for path in (self.search_path, *self.other_paths)}
        return found.pop() if len(found) == 1 else None

    def _first(self, path: list[str], name: str, exists: Callable[[str], bool]) -> str | None:
        # a temporary table hides one of the same name, unless search_path names pg_temp after its schema
        # https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-SEARCH-PATH
        gone = None     # one that the script dropped is passed over, and still named when nothing else is found
        for schema in path if "pg_temp" in path else ["pg_temp", *path]:
            if exists(full := f"{schema}.{name}"):
                if full not in self.objects.dropped or full in self.objects.created:
                    return schema
                gone = gone or schema
            if schema in self.uncovered:
                return None
        return gone

    def new_name(self, ref: TableRef) -> str:
        """The name of a relation that a statement creates: in the first schema of search_path that is there."""
        if ref.name in self.objects.temporary and ref.schema in (None, "pg_temp"):
            return f"pg_temp.{ref.name}"
        if ref.schema:
            return ref.qualified
        if not self.search_path or self.other_paths:
            return ref.name
        first = next((s for s in self.search_path if s in self.uncovered or self.covers(s)), self.search_path[0])
        return f"{first}.{ref.name}"

    def _known(self, qualified: str) -> bool:
        return qualified in self._relations or qualified in self.objects.names or self._created(qualified)

    def _created(self, qualified: str) -> bool:
        if qualified.startswith("pg_temp."):
            return qualified.removeprefix("pg_temp.") in self.objects.temporary
        return qualified in self.created_in_script

    def why_unsure(self, ref: TableRef) -> str | None:
        """Why it cannot be told which relation an unqualified name means; None when it can."""
        if ref.schema or self.schema_of(ref.name, self._known) is not None or ref.name in self.created_in_script:
            return None
        if self.unknown_path is not None:
            return msg(f"{ref.name} şema adı olmadan yazılmış ve #{self.unknown_path}. ifadenin verdiği search_path bilinmiyor",
                       f"{ref.name} is written without a schema, and the search_path that statement #{self.unknown_path} sets is not known")
        if len({self._first(path, ref.name, self._known) for path in (self.search_path, *self.other_paths)}) > 1:
            return msg(f"{ref.name} şema adı olmadan yazılmış ve hangi tablo olduğu, transaction dışındaki SET LOCAL'in etkili olup "
                       "olmamasına bağlı (psql'de etkisizdir, dosyayı bir transaction içinde çalıştıran araçlarda etkilidir)",
                       f"{ref.name} is written without a schema, and which table it is depends on whether the SET LOCAL outside a "
                       "transaction works (not in psql, but in a tool that runs the file in a transaction)")
        missing = [s for path in (self.search_path, *self.other_paths) for s in path if s in self.uncovered]
        if missing:
            return msg(f"{ref.name} şema adı olmadan yazılmış ve betiğin search_path'e koyduğu {missing[0]} şeması snapshot'ta yok",
                       f"{ref.name} is written without a schema, and the schema {missing[0]}, which the script puts in "
                       "search_path, is not in the snapshot")
        return None

    def table(self, ref: TableRef | str) -> Table | None:
        """The snapshot's table, by the name it has now; None also for one that the script made under the name of a table that it dropped or renamed: the
        rows, indexes and foreign keys of the snapshot are not those of the new table."""
        if isinstance(ref, str):
            ref = TableRef.parse(ref)
        if self._script is not None:
            return self._script.table(self.relation(ref)[0])
        tables = self.current.by_name
        schema = ref.schema or self.schema_of(ref.name, lambda n: n in tables or self._created(n))
        name = f"{schema}.{ref.name}"
        return tables.get(name) if name not in self.objects.fresh else None

    def qualified(self, ref: TableRef) -> str:
        t = self.table(ref)
        if t is not None:
            return t.qualified
        if ref.schema:
            return ref.qualified
        schema = self.schema_of(ref.name, self._created)
        return f"{schema}.{ref.name}" if schema is not None else self.new_name(ref)

    @cached_property
    def relation_kinds(self) -> dict[str, str]:
        """Every relation of the snapshot with its pg_class.relkind: tables, indexes, views and sequences share one
        namespace."""
        snap = self.snapshot
        return {f"{s.schema}.{s.name}": "S" for s in snap.sequences} | {f"{u.schema}.{u.name}": "S" for u in snap.sequence_usage or []} \
            | {f"{v.schema}.{v.name}": "v" for v in snap.views} | {f"{t.schema}.{i.name}": "i" for t in snap.tables for i in t.indexes} \
            | {t.qualified: t.kind for t in snap.tables}

    @property
    def _relations(self) -> dict[str, str]:
        return self.relation_kinds

    def owned_sequences(self, table: str, column: str | None = None) -> list[str]:
        """The sequences of identity and serial columns: they are dropped with the table or the column."""
        return [name for name, own in self.objects.owned.items() if own.kind == "S" and own.table == table and (column is None or column in own.columns)]

    def type_name(self, name: str) -> str:
        """The qualified name of a type, along search_path."""
        ref = TableRef.parse(name if isinstance(name, ObjectName) else name.replace('"', ""))
        types = {f"{t.schema}.{t.name}" for t in self.snapshot.types} | {e.on for e in self.objects.edges if e.on_kind == "type"} \
            | self.objects.created_types
        return ref.qualified if ref.schema else f"{self.schema_of(ref.name, types.__contains__)}.{ref.name}"

    def relation(self, ref: TableRef | str) -> tuple[str, bool]:
        """The qualified name of a table, index, view or sequence, and whether the snapshot has it."""
        if isinstance(ref, str):
            ref = TableRef.parse(ref)
        schema = ref.schema or self.schema_of(ref.name, self._known)
        if (name := f"{schema}.{ref.name}") in self._relations or name in self.objects.names:
            return name if self._script is None else self._script.current.now(name), True
        return self.qualified(ref), False

    def domain(self, type_name: str) -> UserType | None:
        """The domain a column type names, from the script or the snapshot; None for any other type."""
        found = self._user_type(type_name)
        return found if found is not None and found.kind == "domain" else None

    def _user_type(self, type_name: str) -> UserType | None:
        name = re.sub(r"\(.*?\)", "", type_name).replace('"', "").strip()
        schema, _, bare = cut(name)
        for key in [name] if schema else [bare, *(f"{s}.{bare}" for s in self.search_path)]:
            if key in self.types_in_script:
                return self.types_in_script[key]
        types = {f"{t.schema}.{t.name}": t for t in self.current.types}
        return types.get(f"{schema or self.schema_of(bare, types.__contains__)}.{bare}")

    def domain_rewrites(self, type_name: str | None, has_default: bool) -> bool | None:
        """Whether ADD COLUMN of this type rewrites the table because it is a domain with a constraint, its own or one
        of the domain it is based on, or with a volatile DEFAULT that the column inherits. None: the type is not known.
        Measured on PostgreSQL 18 (tests/test_unknown_locks.py): a DEFAULT on the column does not help, an array of
        such a domain is not rewritten."""
        if not type_name or type_name.rstrip().endswith("]"):
            return False
        found = self._user_type(type_name)
        if found is None:
            ref = TableRef.parse(type_name.replace('"', ""))
            word = re.split(r"[ (]", ref.name.lower())[0]
            known = (ref.schema in (None, "pg_catalog") and word in _BUILTIN_TYPES) or word in _EXTENSION_TYPES
            return False if known or self.table(ref) is not None or self.is_created_in_script(ref) else None
        if found.kind != "domain":
            return False
        if found.domain_not_null or found.domain_constraints:
            return True
        unknown = False
        if found.domain_default and not has_default:
            volatile, other = self.default_calls(found.domain_default)
            if volatile:
                return True
            unknown = bool(other)
        base = self.domain_rewrites(found.base_type, has_default or bool(found.domain_default))
        return None if base is False and unknown else base

    def work_details(self, ref: TableRef | None, sub: Any) -> dict[str, Any]:
        """The details of an ALTER TABLE subcommand for alter_subcommand_work, with what the snapshot adds to them."""
        if sub.raw_type == "AT_AddColumn":
            default = sub.details.get("default")
            return {**sub.details, "domain_rewrites": self.domain_rewrites(sub.details.get("type"), bool(default)),
                    "default_calls": self.default_calls(default) if default else None}
        if sub.raw_type == "AT_SetExpression" and self.column_type(ref, sub.target) is not None:
            generated = next(c.generated for c in self.table(ref).columns if c.name == sub.target)
            return {**sub.details, "generated_kind": {"s": "STORED", "v": "VIRTUAL"}.get(generated or "")}
        if sub.raw_type in {"AT_SetLogged", "AT_SetUnLogged"} and (table := self.table(ref)) is not None \
                and self.qualified(ref) not in self.objects.persistence_changed:
            return {**sub.details, "unchanged": table.persistence == ("p" if sub.raw_type == "AT_SetLogged" else "u")}
        return sub.details

    @cached_property
    def _volatility(self) -> dict[str, dict[int | None, str]] | None:
        return functions.volatility_index(self.snapshot)

    def default_calls(self, expression: str) -> tuple[set[str], set[str]]:
        """volatile_calls with the volatility that the snapshot has for the functions it does not know by name."""
        volatile, unknown = volatile_calls(expression)
        if not unknown or self._volatility is None or self.unknown_path is not None:
            return volatile, unknown
        try:
            calls = functions.calls(expression)
        except ParseError:
            return volatile, unknown
        left = set()
        for qualified, nargs in calls:
            schema, name = functions.split_name(qualified)
            if name.lower() not in unknown:
                continue
            found = [None] if name in self.functions_in_script else [
                functions.lookup(self._volatility, path, schema, name, nargs) for path in functions.search_paths(self)]
            if None in found or len({f[1] == "v" for f in found}) > 1:
                left.add(name)
            elif found[0][1] == "v":
                volatile = volatile | {name}
        return volatile, left

    def is_created_in_script(self, ref: TableRef) -> bool:
        return self._created(self.qualified(ref)) or ref.qualified in self.created_in_script

    def column_type(self, ref: TableRef | None, column: str | None) -> str | None:
        """The column's type in the snapshot (format_type), or None when the snapshot may no longer
        describe it: the table is created, dropped or has its columns changed earlier in the script."""
        if ref is None or not column or self.is_created_in_script(ref):
            return None
        if self.qualified(ref) in self.reshaped_in_script or ref.qualified in self.reshaped_in_script:
            return None
        table = self.table(ref)
        col = next((c for c in table.columns if c.name == column), None) if table is not None else None
        return col.type if col is not None else None

    def type_change(self, ref: TableRef | None, sub: Any) -> TypeChange | None:
        """The indexes a row-keeping ALTER COLUMN TYPE rebuilds and the CHECK constraints it verifies again, all
        under its ACCESS EXCLUSIVE lock; None when the column is unknown (see column_type).

        "indexes will still be rebuilt unless the system can verify that the new index would be logically
        equivalent to the existing one. For example, if the collation for a column has been changed, an index
        rebuild is required" (https://www.postgresql.org/docs/18/sql-altertable.html, Notes). Measured on
        PostgreSQL 18 (tests/test_type_change_rules.py):

        - collation changed: every index with the column in its key, of any method, but not one that only
          INCLUDEs it. An index with a COLLATE of its own is not rebuilt; it is counted here, the cautious side.
        - collation kept: still every index with an expression or a predicate that uses the column, even only as
          a key, because PostgreSQL does not compare those (CheckIndexCompatible, src/backend/commands/indexcmds.c).
        - an index of a partitioned table that has the column anywhere, INCLUDE too: always, the parent's index has
          no storage to reuse and the partitions' are built again with it.
        - the column's CHECK constraints are added again: one more scan of the table for all of them.
        - a foreign key on the column, on either side, is not verified again.
        """
        if self.column_type(ref, sub.target) is None:
            return None
        table = self.table(ref)
        column = next(c for c in table.columns if c.name == sub.target)
        new = sub.details.get("collate")
        change = TypeChange(column, new, not _same_collation(column.collation, new))
        for t in [table, *(self.descendants(table) if table.kind == "p" else [])]:
            own = t is table
            for ix in t.indexes:
                if (own or not ix.is_inherited) and self._rebuilt(ix, column.name, change.collation_changes, t.kind == "p"):
                    change.rebuilt.append(ix)
            for con in t.constraints:
                if con.type == "c" and (own or con.is_local) and con.validated and con.enforced \
                        and (con.definition is None or _mentions(con.definition, column.name)):
                    change.rechecked.append(con)
        return change

    def type_changes(self, ddl: Any, rebuilt: set[str] | None = None) -> list[TypeChange | None]:
        """type_change for each subcommand of ``ddl``. ``rebuilt``: the indexes ("schema.name") the statement really
        rebuilt in the shadow; they replace the rules' list. Not on a partitioned table: there the shadow names the
        partitions' indexes, and the rules name the parent's, which PostgreSQL always rebuilds."""
        changes = [self.type_change(ddl.target_table, s) if s.raw_type == "AT_AlterColumnType" else None
                   for s in ddl.subcommands]
        table = self.table(ddl.target_table) if ddl.target_table is not None else None
        if rebuilt is None or table is None or table.kind == "p":
            return changes
        predicted = {ix.name for c in changes if c is not None for ix in c.rebuilt}
        for c in changes:
            if c is not None:
                c.rebuilt = [ix for ix in table.indexes if f"{table.schema}.{ix.name}" in rebuilt
                             and (ix in c.rebuilt or (ix.name not in predicted and self._reads(ix, c.column.name)))]
        return changes

    @staticmethod
    def _reads(ix: Index, column: str) -> bool:
        return column in ix.columns or ix.definition is None or _mentions(ix.definition.partition(" USING ")[2], column)

    @staticmethod
    def _rebuilt(ix: Index, column: str, collation_changes: bool, partitioned: bool) -> bool:
        compared = None not in ix.columns and not ix.is_partial and ix.is_valid
        if not compared and ix.definition is None:
            return True         # what the expression or predicate reads is not known
        body = (ix.definition or "").partition(" USING ")[2]
        if column not in ix.columns and (compared or not _mentions(body, column)):
            return False
        if not compared or partitioned:
            return True
        return collation_changes and (ix.key_columns is None or column in ix.key_columns)

    def track(self) -> None:
        self.tracked[:] = [self.created_in_script, self.reshaped_in_script, self.filled_in_script, self.indexes_in_script,
                           self.types_in_script, self.functions_in_script, self.dropped_constraints]

    @property
    def in_block(self) -> bool:
        """Whether the script opened a transaction block that is not closed yet."""
        return bool(self._marks)

    @property
    def began(self) -> bool:
        """Whether the script itself opened it with BEGIN, so that all of its savepoints are known."""
        return bool(self._marks) and self._marks[0][0] is None

    @property
    def savepoints(self) -> set[str]:
        return {name for name, _, _ in self._marks if name is not None}

    def transaction(self, stmt: Any) -> None:
        """Called for BEGIN, COMMIT, ROLLBACK and savepoints: what the script changed since is taken back with them. A
        savepoint needs a transaction block; without a BEGIN, the tool that runs the script has opened one."""
        kind = stmt.statement_type
        name = getattr(parse_sql(stmt.sql)[0].stmt, "savepoint_name", None)
        if kind in {"BEGIN", "START"} and not self._marks:
            self.objects.committed()        # what came before was not in a block
        if (kind in {"BEGIN", "START"} and not self._marks) or kind == "SAVEPOINT":
            self._marks.append((name if kind == "SAVEPOINT" else None, [copy(c) for c in self.tracked], self.objects.state()))
            session = self.objects.session
            self.objects.session = replace(session, savepoints=session.savepoints | {name}) if kind == "SAVEPOINT" else session.begun(parse_sql(stmt.sql)[0].stmt)
        elif kind in {"ROLLBACK", "ROLLBACK TO", "RELEASE"} and self._marks:
            at = 0 if kind == "ROLLBACK" else next((i for i in range(len(self._marks) - 1, -1, -1) if self._marks[i][0] == name), None)
            if at is None:
                return
            if kind == "RELEASE":       # READ ONLY ends with the savepoint after which it was set
                self.objects.session = replace(self.objects.session, read_only=self._marks[at][2]["session"].read_only)
            else:
                for current, before in zip(self.tracked, self._marks[at][1]):
                    current.clear()
                    current.update(before)
                self.objects.restore(self._marks[at][2])
            del self._marks[at + 1 if kind == "ROLLBACK TO" else at:]
        elif kind in {"COMMIT", "PREPARE"}:
            self._marks.clear()
            self.objects.committed()
        elif kind == "ROLLBACK":
            self.objects.session = Session().rolled_back(self.objects.session)

    @contextmanager
    def trial(self) -> Iterator[None]:
        """What is noted inside is forgotten afterwards: the statements of a function's body are followed in order, but the
        function runs somewhere in the middle of a statement, perhaps not at all."""
        kept, objects = [copy(c) for c in self.tracked], self.objects.state()
        try:
            yield
        finally:
            for current, before in zip(self.tracked, kept):
                current.clear()
                current.update(before)
            vars(self.objects).update(objects)

    def note_reshape(self, stmt: Any) -> None:
        """Called after every statement is analyzed: remember tables whose columns it changes or that it fills."""
        self.objects.note(stmt, self)
        if stmt.statement_type in {"INSERT", "COPY FROM", "MERGE", "SELECT INTO", "CREATE TABLE AS"}:
            self.filled_in_script |= {self.qualified(ref) for ref in stmt.tables_written}
        ddl = getattr(stmt, "ddl", None)
        if ddl is None:
            return
        self._note_type(ddl)
        refs = []
        if ddl.operation.startswith("ALTER") and ddl.target_table is not None and (
                (ddl.operation.endswith(" RENAME") and ddl.object_type == "COLUMN")
                or any(s.raw_type in {"AT_AlterColumnType", "AT_AddColumn", "AT_DropColumn"} for s in ddl.subcommands)):
            refs.append(ddl.target_table)
        if ddl.operation == "DROP TABLE":
            refs.extend(stmt.tables_written)
        for ref in refs:
            self.reshaped_in_script.add(self.qualified(ref))

    def _note_type(self, ddl: Any) -> None:
        o = ddl.options
        if ddl.operation == "CREATE DOMAIN" and ddl.object_name:
            schema, _, name = cut(ddl.object_name)
            self.types_in_script[ddl.object_name] = UserType(
                schema, name, "domain", base_type=o["base_type"], domain_not_null=o["not_null"], domain_default=o["default"],
                domain_constraints=["CHECK"] if o["check"] else [])
        elif ddl.operation == "CREATE TYPE" and ddl.object_name:
            schema, _, name = cut(ddl.object_name)
            self.types_in_script[ddl.object_name] = UserType(schema, name, "other")       # only that it is not a domain
        elif ddl.operation == "ALTER DOMAIN" and o.get("action") in {"T", "N"} and (known := self.domain(o["name"])) is not None:
            self.types_in_script[o["name"]] = replace(known, domain_default=o.get("default")) if o["action"] == "T" else replace(known, domain_not_null=False)
        elif ddl.operation == "ALTER DOMAIN" and o.get("action") in {"C", "O"} and (known := self.domain(o["name"])) is not None:
            # ADD CONSTRAINT or SET NOT NULL; a constraint the script drops is still counted, the cautious side
            self.types_in_script[o["name"]] = replace(known, domain_not_null=known.domain_not_null or o["action"] == "O",
                                                        domain_constraints=[*known.domain_constraints, "CHECK"])

    def index(self, ref: TableRef | str) -> tuple[Table, Index] | None:
        """Find an index by (optionally qualified) name; returns (owner table, index)."""
        if isinstance(ref, str):
            ref = TableRef.parse(ref)
        found = {f"{t.schema}.{i.name}": (t, i) for t in reversed(self.tables) for i in reversed(t.indexes)}
        return found.get(f"{ref.schema or self.schema_of(ref.name, found.__contains__)}.{ref.name}")

    def renamed_index(self, full: str) -> tuple[Table, Index] | None:
        """An index of the snapshot that the script gave this name."""
        own = self.objects.owned.get(full)
        table = self.table(own.table) if own is not None and own.first not in (None, full) else None
        found = next((ix for ix in table.indexes if ix.name == cut(own.first)[2]), None) if table is not None else None
        return (table, found) if found is not None else None

    def partitions(self, table: Table) -> list[Table]:
        """Direct partitions of a partitioned table, without those the script detached or dropped."""
        gone = self.objects.left_partitions | self.objects.gone
        return [t for t in self.tables if t.parent == table.qualified and t.qualified not in gone]

    def descendants(self, table: Table) -> list[Table]:
        """All partitions below a partitioned table, at every level (only those in the snapshot)."""
        out: list[Table] = []
        for child in self.partitions(table):
            out.append(child)
            if child.kind == "p":
                out.extend(self.descendants(child))
        return out

    def inheritance_children(self, table: Table, changes: dict[tuple[str, str], bool] | None = None) -> list[str]:
        """The tables that inherit from ``table`` directly, by name: one may be missing from the snapshot.
        ``changes``: (parent, child) -> True after INHERIT, False after NO INHERIT earlier in the script."""
        names = table.inheritance_children
        if names is None:
            names = [t.qualified for t in self.partitions(table) if not t.is_partition]
        own = {child: there for (parent, child), there in (changes or {}).items() if parent == table.qualified}
        return [n for n in dict.fromkeys([*names, *own]) if own.get(n, True) and n not in self.objects.gone]

    def all_inheritance_children(self, table: Table, changes: dict[tuple[str, str], bool] | None = None) -> list[str]:
        """The same at every level. A table can be reached by several ways; it is listed once."""
        out: list[str] = []
        todo = self.inheritance_children(table, changes)
        while todo:
            name = todo.pop(0)
            if name in out or name == table.qualified:
                continue
            out.append(name)
            if (child := self.table(name)) is not None:
                todo += self.inheritance_children(child, changes)
        return out

    def default_partition(self, table: Table | None) -> Table | None:
        if table is None:
            return None
        return next((t for t in self.partitions(table) if (t.partition_bound or "").strip().upper() == "DEFAULT"), None)

    def foreign_keys_referencing(self, table: Table) -> list[ForeignKey]:
        """FKs in other (or the same) tables that point at ``table``."""
        return [
            fk for fk in self.current.foreign_keys
            if fk.ref_schema == table.schema and fk.ref_table == table.name and not fk.is_inherited
        ]

    def remaining_foreign_keys_referencing(self, table: Table, above: bool = False) -> list[ForeignKey]:
        """The same with those that the script added, and without those that an earlier statement of the script dropped, or whose table it dropped. ``above``:
        also those that point at a partitioned table that this one is a partition of; they are checked for its rows too."""
        from preflight.analyzers.partitions import above as partitions_above
        from preflight.analyzers.partitions import referencing_foreign_keys

        o = self.objects
        there = [t.qualified for t in ([table, *partitions_above(self, table)] if above else [table])]
        made = [fk for fk in o.script_keys.values() if f"{fk.ref_schema}.{fk.ref_table}" in there]
        if table.qualified in o.fresh:          # another table that had the name
            return made
        return made + [fk for fk in (referencing_foreign_keys(self, table) if above else self.foreign_keys_referencing(table)) if not {(f"{fk.schema}.{fk.table}", fk.name), (f"{fk.schema}.{fk.table}", "")}
                & self.dropped_constraints and f"{fk.schema}.{fk.table}" not in o.gone and (f"{fk.schema}.{fk.table}", fk.name) not in o.script_keys]

    def foreign_keys_from(self, table: Table) -> list[ForeignKey]:
        """FKs declared on ``table``."""
        return [
            fk for fk in self.current.foreign_keys
            if fk.schema == table.schema and fk.table == table.name and not fk.is_inherited
        ]
