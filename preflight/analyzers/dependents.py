"""What depends on the objects a script drops or changes, and what the script itself has changed about them so far.

PostgreSQL refuses to drop an object that others depend on; with CASCADE it drops those too, each under ACCESS EXCLUSIVE
on its table or view (https://www.postgresql.org/docs/18/ddl-depend.html). ``Snapshot.dependencies`` has them from
pg_depend. ScriptObjects keeps the list as the script leaves it: "drop the view, change the column, create the view
again" is the usual way around a refused ALTER COLUMN TYPE, and nothing is wrong with it.

Not known here: the tables that a function body given as a string names. PostgreSQL does not record them either, such a
function breaks only when it is called (same page, "Dependencies for functions").
"""

from __future__ import annotations

import copy
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple

from pglast import ast, enums, parse_sql
from pglast.stream import RawStream

from preflight.analyzers import constraint_names, functions, own_names, renames, rows_now, type_names
from preflight.analyzers.session_state import Session
from preflight.i18n import msg
from preflight.metadata.models import Dependency, EventTrigger, ForeignKey, Rule, Snapshot, Table, Trigger, View
from preflight.parser.models import ObjectName, TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver

VIEWS = {"view", "materialized view"}
# what makes ALTER COLUMN TYPE fail when it uses the column. Measured on PostgreSQL 18 (tests/test_against_postgres.py)
USES_COLUMN_TYPE = VIEWS | {"rule", "policy", "trigger", "generated column", "publication", "function"}
# statements after which the snapshot may no longer describe what is there: their code is not read
_OPAQUE = {"DO", "CALL", "EXECUTE", "CREATE EXTENSION", "ALTER EXTENSION", "DROP EXTENSION", "IMPORT FOREIGN SCHEMA"}
_KIND_MADE = {"CREATE SEQUENCE": "S", "CREATE VIEW": "v", "CREATE OR REPLACE VIEW": "v", "CREATE MATERIALIZED VIEW": "m", "CREATE FOREIGN TABLE": "f"}
_ANY = "*"          # a dependency of a view the script creates: which columns it uses is only known by their names
_EVERY = "**"       # the same for a view on one table only: a column with that name is certainly that table's


class Root(NamedTuple):
    """An object that is dropped."""

    kind: str                   # relation | column | constraint | function | type
    name: str
    part: str | None = None


class Reached(NamedTuple):
    dependency: Dependency
    sure: bool


def describe(dep: Dependency) -> str:
    kind = {
        "view": msg("view", "view"), "materialized view": msg("materialized view", "materialized view"), "rule": msg("rule", "rule"),
        "policy": msg("policy", "policy"), "trigger": msg("trigger", "trigger"), "default": msg("varsayılan değer", "default of"),
        "generated column": msg("üretilen kolon", "generated column"), "constraint": msg("kısıt", "constraint"),
        "column": msg("kolon", "column"), "table": msg("tablo", "table"), "index": msg("indeks", "index"),
        "function": msg("fonksiyon", "function"), "type": msg("tip", "type"), "attribute": msg("alanı olan tip", "attribute of the type"),
        "publication": msg("publication", "publication"),
    }.get(dep.kind)
    if kind is None:
        return dep.name
    if dep.kind in VIEWS | {"table", "index"}:
        return f"{kind} {dep.relation}"
    if dep.kind in {"default", "generated column", "column"}:
        return f"{kind} {dep.relation}.{dep.name}"
    return f"{kind} {dep.name}" + (f" ({dep.relation})" if dep.relation else "")


def names(reached: Iterable[Reached], limit: int = 6) -> str:
    texts = list(dict.fromkeys(describe(r.dependency) for r in reached))
    return ", ".join(texts[:limit]) + (msg(f" ve {len(texts) - limit} nesne daha", f" and {len(texts) - limit} more") if len(texts) > limit else "")


class ScriptObjects:
    """The snapshot's dependencies, relations and columns, as the statements analyzed so far leave them."""

    def __init__(self, snapshot: Snapshot) -> None:
        captured = getattr(snapshot, "dependencies", None)
        self.known = captured is not None
        self.edges: list[Dependency] = list(captured or [])
        self.columns: dict[str, list[str] | None] = {}      # tables whose columns the script changed; None: unknown
        self.kept_columns: dict[str, list[str]] = {}        # those of a renamed table, as long as only its name is another one
        self.created: set[str] = set()                      # relations: tables, views, indexes, sequences
        self.dropped: set[str] = set()                      # relations, also those that were renamed or moved
        self.gone: set[str] = set()                         # those of them that were really dropped
        self.left_partitions: set[str] = set()              # DETACH PARTITION, and not attached again
        self.detached: set[str] = set()                     # tables that left their parent, or joined another
        self.made: dict[str, str] = {}                      # pg_class.relkind of what the script created or renamed
        self.created_views: set[str] = set()                # views the script creates or renames
        self.index_tables: dict[str, str] = {}              # the script's indexes -> their tables
        self.checks: dict[tuple[str, str], frozenset[str]] = {}            # the script's named CHECKs: (table, name) -> columns
        self.foreign_keys: dict[tuple[str, str], tuple[str, ...]] = {}      # the script's: (table, name) -> columns
        self.script_keys: dict[tuple[str, str], ForeignKey] = {}            # the same, with what they reference and do
        self.names: dict[str, str] = {}                     # relations with another name or schema -> their name in the snapshot
        self.fresh: set[str] = set()                        # tables that the script made: what the snapshot has under the name is another one
        self.not_enforced: set[tuple[str, str]] = set()
        self.enforced: dict[tuple[str, str], bool] = {}     # foreign keys after ALTER CONSTRAINT ... [NOT] ENFORCED
        self.constraints: dict[str, set[str]] = {}          # the named ones the script added
        self.renamed_constraints: dict[tuple[str, str], str] = {}           # (table, name now) -> its name in the snapshot
        self.unnamed_constraints: set[str] = set()          # tables that have constraints whose names are not known
        self.table_constraints = constraint_names.of_snapshot(snapshot)     # table -> name -> what it is; not those with an index
        self.local_columns: dict[str, set[str]] = {}        # child table -> the columns it has of its own, for those that inherit in the script
        self.session = Session()                            # cursors, prepared statements, the mode of the transaction
        self.truncated: set[str] = set()
        self.rows_now: dict[str, str] = {}                  # see rows_now.py; what the script did to the rows of a table
        self.values_changed: set[str] = set()
        self.not_null_now: set[tuple[str, str]] = set()     # (table, column) that the script filled
        self.keys_added: set[str] = set()                   # tables that got a primary key, unique constraint or index
        self.unique_keys: dict[str, list[frozenset[str]] | None] = {}      # the script's: table -> the columns of each; None: not certain
        self.new_indexes: dict[str, Any] = {}               # the script's: name -> its CREATE INDEX
        self.owned = own_names.of_snapshot(snapshot)        # the indexes and sequences that belong to a table, at this point of the script
        self.unsure: set[str] = set()                       # of these, those that may be gone
        # a snapshot without sequence_usage does not say which table a sequence goes with
        self._unowned = frozenset(f"{s.schema}.{s.name}" for s in snapshot.sequences) if snapshot.sequence_usage is None else frozenset()
        self.unnamed_in: set[str] = set()                   # schemas in which the script made some whose names are not known
        self.persistence_changed: set[str] = set()          # SET LOGGED / UNLOGGED
        self.altered: set[tuple[str, str]] = set()          # columns whose default, NOT NULL or identity changed
        self.named: dict[tuple[str, str, str], bool] = {}   # triggers and rules: (kind, table, name) -> created / dropped
        self.triggers: dict[tuple[str, str], Trigger] = {}  # the script's: (table, name)
        self.rules: dict[tuple[str, str], Rule] = {}
        self.bodies: dict[str, tuple[str, str]] = {}        # functions the script creates or replaces -> (language, source)
        self.calls: dict[str, tuple[str, ...]] = {}         # functions in what the script puts on a table or domain
        self.event_triggers: dict[str, EventTrigger] = {t.name: t for t in getattr(snapshot, "event_triggers", None) or ()}
        self.created_types: set[str] = set()
        self.dropped_types: set[str] = set()
        self.type_names: dict[str, str] = {}                # types of the snapshot that have another name now -> the one they have there
        self.composites: dict[str, dict[str, str | None] | None] = {}       # those the script made or changed: attribute -> type; None: not known
        self.domain_constraints: dict[str, dict[str, str] | None] = {f"{t.schema}.{t.name}": {n: k for n, k in t.domain_constraint_names} for t in snapshot.types
                                                                 if t.kind == "domain" and t.domain_constraint_names is not None}
        self.typed: dict[str, dict[str, str | None]] = {}   # the entries of ``types`` whose types are in ``edges``
        self.unpopulated: set[str] = {t.qualified for t in snapshot.tables if t.kind == "m" and t.populated is False}      # materialized views without data
        self.new_matviews: set[str] = set()
        self.altered_enums: set[str] = set()
        self.enum_labels: dict[str, tuple[str, ...]] = {}   # of the enums the script creates or changes
        self.new_labels: dict[tuple[str, str], bool] = {}   # (enum, label) of ADD VALUE -> in a transaction block that is still open
        self.special: dict[tuple[str, str], tuple[str | None, str | None]] = {}     # (table, column) -> generated, identity: see state_of
        self.sequences_altered: set[str] = set()
        self.operators_created: set[str] = set()            # names of operators; "cast", "extension"
        self.dropped_schemas: set[str] = set()              # also renamed ones
        self.publications_changed: set[str] = set()
        self.publications_renamed: set[str] = set()     # the names they have now
        self.schemas_made: set[str] = set()
        self.explained: set[str] = set()            # EXPLAIN ANALYZE CREATE TABLE ... AS makes the table: that is not followed
        self.schemas_filled: set[str] = set()       # made together with what is in them
        self.functions_created: set[str] = set()            # bare names
        self.function_paths: dict[str, tuple[str, ...] | None] = {}     # their SET search_path
        self.new_functions: list[tuple[str, Any]] = []      # "schema.name" and the CREATE FUNCTION of each
        self.other_functions_created: set[str] = set()      # bare names of aggregates, and of functions that got another name or schema
        self.functions_gone: set[str] = set()               # of the snapshot; not one of several with the same name
        self.functions_moved: set[str] = set()              # the same, renamed or in another schema now
        self.made_functions: dict[str, Any] = {}            # the script's: "schema.name(types)" -> its CREATE FUNCTION
        self.aggregates_made: dict[str, int] = {}           # bare name -> how many
        self.functions_absent: set[str] = set()             # bare names that the script had or the snapshot has, and none is left
        self.publications: dict[str, tuple[bool, frozenset[str]]] = {}      # the script's: (FOR ALL TABLES, the tables it names)
        self.functions_changed = False                      # functions were dropped or altered: which ones is not followed
        self.view_columns: dict[str, dict[str, str]] = {}   # view of the snapshot -> {column: its name now}
        self.temporary: dict[str, bool] = {}                # temporary relations -> ON COMMIT DROP
        self.views = {v.qualified: v for v in getattr(snapshot, "views", None) or ()}
        self.types: dict[str, dict[str, str | None]] = {}   # {column: type} of the tables and views the script created or changed
        self.empties: dict[tuple[str, str], tuple[bool, bool]] = {}     # (table, column) the script created or changed -> (NOT NULL, has a default)
        self.not_null_unknown: set[str] = set()             # tables that lost a constraint that may have been a NOT NULL
        self.partition_keys: dict[str, str] = {}            # PARTITION BY ... of the partitioned tables the script created
        self.partition_of: dict[str, str] = {t.qualified: t.parent for t in snapshot.tables if t.is_partition and t.parent}     # at this point
        self.bounds: dict[str, tuple[str, str]] = {}        # partition -> (parent, FOR VALUES ...), as the script left them
        self.roles_changed: dict[str, bool] = {}            # created / dropped
        self.tablespaces_changed: dict[str, bool] = {}
        self.other_names: dict[tuple[str, str], bool] = {}  # (kind, name) of refused_other_names.py -> created / dropped
        self.dropped_any = False
        self.statistics_on: dict[str, tuple[str, frozenset[str]]] = {}     # those the script made or renamed: table and columns
        self.names_unsure: set[str] = set()     # the kinds of other_names of which something may have come or gone unseen
        self.opaque = False
        self._mentions: dict[str, frozenset[str] | None] = {}

    # ----------------------------------------------------------------- questions

    def reach(self, roots: Iterable[Root], going: set[str] | frozenset[str] = frozenset()) -> list[Reached]:
        """Everything a CASCADE from ``roots`` drops along with them. ``going``: relations that are dropped anyway, with
        all that belongs to them."""
        out: list[Reached] = []
        seen: set[tuple] = set()
        todo = [(root, True) for root in roots]
        while todo:
            root, sure = todo.pop(0)
            for dep, certain in self.direct(root):
                key = (dep.kind, dep.relation, dep.name)
                if dep.relation in going or key in seen:
                    continue
                seen.add(key)
                out.append(Reached(dep, sure and certain))
                if (after := _dropped_with(dep)) is not None:
                    todo.append((after, sure and certain))
        return out

    def direct(self, root: Root) -> list[Reached]:
        found = []
        for e in self.edges:
            if e.on != root.name:
                continue
            if root.kind == "relation":
                hit = e.on_kind in {"relation", "constraint", "row type"}
            elif root.kind == "column":
                hit = e.on_kind == "relation" and (e.on_part == root.part or (
                    e.on_part in {_ANY, _EVERY} and (self._mentions.get(e.relation or "") is None or root.part in self._mentions[e.relation])))
            else:
                hit = e.on_kind == root.kind and e.on_part == root.part
            if hit:
                found.append(Reached(e, root.kind != "column" or e.on_part != _ANY))
        return found

    def holding_types(self, name: str) -> list[str]:
        """The composite types with an attribute of the type, of a domain over it, or of such a composite type."""
        out: list[str] = []
        todo = [name]
        while todo:
            for r in self.reach([Root("type", todo.pop())]):
                if r.dependency.kind == "attribute" and r.dependency.name not in out:
                    out.append(r.dependency.name)
                    todo.append(r.dependency.name)
        return out

    def type_users(self, name: str) -> list[str]:
        """The tables and materialized views with a column of the type, or of a domain over it."""
        out: dict[str, None] = {}
        for r in self.reach([Root("type", t) for t in [name, *self.holding_types(name)]]):
            if r.dependency.kind in {"column", "generated column", "materialized view"} and r.dependency.relation:
                out[r.dependency.relation] = None
        return list(out)

    def columns_of(self, table: Table | None, name: str) -> list[str] | None:
        """The table's columns at this point of the script; None when they are not known. After a statement with an
        unknown effect (``opaque``) they are what is known, and a refusal based on them is only a possible one."""
        if name in self.columns:
            return self.columns[name]
        if name in self.dropped or name in self.created:
            return None
        if table is None:
            view = self.views.get(name)
            return [c for c, _ in view.columns] if view is not None and view.columns is not None else None
        return [c.name for c in table.columns]

    def columns_changed(self, name: str) -> bool:
        """Whether the script changed the columns of the table, and not only its name."""
        return name in self.columns and (name not in self.kept_columns or self.columns[name] is not self.kept_columns[name])

    def types_of(self, table: Table | None, name: str) -> dict[str, str | None]:
        """The type of each column whose type is known at this point of the script."""
        if name in self.types:
            return self.types[name]
        if name in self.dropped or name in self.created:
            return {}
        if table is None:
            view = self.views.get(name)
            return {c: t for c, t in view.columns or ()} if view is not None else {}
        return {c.name: c.type for c in table.columns}

    def has_named(self, kind: str, table: str, name: str, snapshot: set[str]) -> bool:
        """Whether a table has the trigger or rule at this point of the script."""
        return self.named.get((kind, table, name), name in snapshot)

    def triggers_of(self, table: Table | View) -> list[Trigger]:
        """The table's triggers at this point of the script, with the function bodies they have then."""
        name = table.qualified
        there = [t for t in table.triggers or () if (name, t.name) not in self.triggers and self.has_named("TRIGGER", name, t.name, {t.name})]
        there += [t for (on, _), t in self.triggers.items() if on == name]
        return [replace(t, function_language=self.bodies[t.function][0], function_source=self.bodies[t.function][1])
                if t.function in self.bodies else t for t in there]

    def functions_made(self, name: str, resolver: "Resolver") -> dict[str, dict[str, Any]]:
        """The functions of the script with the bare name: schema.name -> the arguments, as in a signature -> CREATE FUNCTION."""
        from preflight.analyzers.own_functions import signature

        found: dict[str, dict[str, Any]] = {}
        for full, node in self.new_functions:
            if cut(full)[2] == name:
                found.setdefault(full, {})[signature(node, resolver, full).partition("(")[2]] = node
        return found

    def rules_of(self, table: Table | View) -> list[Rule]:
        name = table.qualified
        there = [r for r in table.rules or () if (name, r.name) not in self.rules and self.has_named("RULE", name, r.name, {r.name})]
        return there + [r for (on, _), r in self.rules.items() if on == name]

    # ----------------------------------------------------------------- following the script

    def note(self, stmt: Any, resolver: "Resolver") -> None:
        """Called after a statement was analyzed."""
        from preflight.analyzers import own_functions, refused_options, refused_other_names, refused_types

        node = parse_sql(stmt.sql)[0].stmt
        if getattr(node, "if_not_exists", False) and isinstance(node, (ast.CreateStmt, ast.IndexStmt, ast.CreateSeqStmt)):
            ref = getattr(node, "relation", None) or node.sequence
            name = resolver.new_name(TableRef(ref.relname, ref.schemaname))
            if isinstance(node, ast.IndexStmt):
                name = f"{resolver.relation(TableRef(ref.relname, ref.schemaname))[0].rpartition('.')[0]}.{node.idxname}"
            if ref.relpersistence != "t" and self.exists(name, resolver):
                return                  # it does nothing
        before = None
        if isinstance(node, ast.AlterTableStmt):
            table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
            before = self.columns_of(resolver.table(table), table)
        refused_other_names.note(self, node, resolver)
        self._note(stmt, node, resolver)
        own_names.note(self, node, resolver, before)
        constraint_names.note(self, node, resolver, before)
        refused_types.sync(self, node, resolver)
        own_functions.note(self, node, resolver)
        refused_options.note(self, node, resolver)
        self.session = self.session.after(node, stmt, resolver)

    def _note(self, stmt: Any, node: Any, resolver: "Resolver") -> None:
        from preflight.analyzers import own_functions, refused_ddl, refused_types

        ddl = stmt.ddl
        refused_types.note(self, node, resolver)
        self._note_names(node, resolver)
        self._note_event_trigger(node, resolver)
        refused_ddl.note(self, node, resolver)
        self.truncated |= {resolver.relation(m.table)[0] for m in stmt.modifications if m.operation == "TRUNCATE"}
        rows_now.note(self, stmt, node, resolver)
        if stmt.statement_type in _OPAQUE or (own_functions.runs(node, stmt) and functions.may_write(
                own_functions.not_quiet(self, stmt.functions_called), resolver, resolver.functions_in_script)):
            self.opaque = True
        self._note_calls(stmt, resolver)
        if ddl is None:
            if stmt.statement_type == "SELECT INTO":
                self._create(stmt, resolver)
            elif stmt.statement_type == "ALTER TYPE":       # ADD VALUE, RENAME VALUE
                self.altered_enums.add(resolver.type_name(ObjectName(p.sval for p in parse_sql(stmt.sql)[0].stmt.typeName)))
            return
        op = ddl.operation
        if op.startswith("DROP "):
            self._drop(stmt, resolver)
        elif op.startswith("CREATE ") or op == "RULE":
            self._create(stmt, resolver)
        elif op.endswith(" RENAME") or op.endswith(" SET SCHEMA"):
            self._rename(ddl, resolver)
        elif op == "ALTER TABLE" and ddl.target_table is not None:
            self._alter(ddl, resolver)

    def _note_event_trigger(self, node: Any, resolver: "Resolver") -> None:
        from preflight.analyzers import event_triggers

        known = self.event_triggers
        if isinstance(node, ast.CreateEventTrigStmt):
            known[node.trigname] = event_triggers.created(node, resolver)
        elif isinstance(node, ast.AlterEventTrigStmt) and node.trigname in known:
            enabled = node.tgenabled if isinstance(node.tgenabled, str) else chr(node.tgenabled)
            known[node.trigname] = replace(known[node.trigname], enabled=enabled)
        elif isinstance(node, ast.DropStmt) and node.removeType == enums.ObjectType.OBJECT_EVENT_TRIGGER:
            for o in node.objects:
                known.pop(o.sval, None)
        elif isinstance(node, ast.RenameStmt) and node.renameType == enums.ObjectType.OBJECT_EVENT_TRIGGER and node.object.sval in known:
            known[node.newname] = replace(known.pop(node.object.sval), name=node.newname)

    def _note_calls(self, stmt: Any, resolver: "Resolver") -> None:
        """The defaults, constraints, generated columns and indexes that the script adds run their functions later on."""
        ddl = stmt.ddl
        if ddl is None or not stmt.functions_called:
            return
        if ddl.operation in {"CREATE TABLE", "CREATE FOREIGN TABLE", "CREATE INDEX", "ALTER TABLE"} and ddl.target_table is not None:
            if ddl.subcommands and all(s.raw_type == "AT_AlterColumnType" for s in ddl.subcommands):
                return      # USING runs once
            name = resolver.new_name(ddl.target_table) if ddl.operation in {"CREATE TABLE", "CREATE FOREIGN TABLE"} else resolver.relation(ddl.target_table)[0]
        elif ddl.operation in {"CREATE DOMAIN", "ALTER DOMAIN"}:
            name = "domain " + (ddl.options.get("name") or ddl.object_name).rpartition(".")[2]
        else:
            return
        self.calls[name] = tuple(dict.fromkeys([*self.calls.get(name, ()), *stmt.functions_called]))

    @staticmethod
    def _only(names: Iterable[str], resolver: "Resolver") -> set[str]:
        """Those that one function of the snapshot has: of several, which one goes is not told apart."""
        known = [f"{f.schema}.{f.name}" for f in resolver.snapshot.functions or ()]
        full = (n if "." in n else f"{resolver.schema_of(n, set(known).__contains__)}.{n}" for n in names)
        return {n for n in full if known.count(n) == 1}

    def _note_names(self, node: Any, resolver: "Resolver") -> None:
        """Schemas, types, functions and publications that change their name or go away."""
        from preflight.analyzers import own_functions

        kinds = enums.ObjectType
        for written, into in ((node.objects if isinstance(node, ast.DropStmt) else (), self.functions_gone),
                              ([node.object] if isinstance(node, (ast.RenameStmt, ast.AlterObjectSchemaStmt)) else (), self.functions_moved)):
            into |= self._only([ObjectName(p.sval for p in o.objname) for o in written or () if isinstance(o, ast.ObjectWithArgs)
                                and not own_functions.another(self, o, resolver)], resolver)
        for made, dropped, into in ((ast.CreateRoleStmt, ast.DropRoleStmt, self.roles_changed),
                                    (ast.CreateTableSpaceStmt, ast.DropTableSpaceStmt, self.tablespaces_changed)):
            if isinstance(node, made):
                into[getattr(node, "role", None) or node.tablespacename] = True
            elif isinstance(node, dropped):
                into |= {r.rolename: False for r in node.roles if r.rolename} if dropped is ast.DropRoleStmt else {node.tablespacename: False}
        if isinstance(node, ast.DropStmt):
            if node.removeType == kinds.OBJECT_PUBLICATION:
                gone = {o.sval for o in node.objects}
                self.publications_changed |= gone
                self.publications_renamed -= gone
                self.edges = [e for e in self.edges if e.kind != "publication" or e.name not in gone]
            if node.removeType == kinds.OBJECT_SCHEMA:
                self.dropped_schemas |= {o.sval for o in node.objects}
                self.schemas_made -= {o.sval for o in node.objects}
            of_functions = node.removeType in {kinds.OBJECT_FUNCTION, kinds.OBJECT_PROCEDURE, kinds.OBJECT_ROUTINE}
            if (of_functions and not own_functions.follows(self, node, resolver)) or node.removeType == kinds.OBJECT_AGGREGATE or (
                    node.behavior == enums.DropBehavior.DROP_CASCADE and not of_functions):
                self.functions_changed = True
        elif isinstance(node, ast.CreateFunctionStmt):
            self.functions_created.add(node.funcname[-1].sval)
            name = resolver.new_name(TableRef.parse(ObjectName(p.sval for p in node.funcname)))
            self.new_functions.append((name, node))
            self.bodies[name] = functions.written_body(node)
            self.function_paths[name] = functions.path_of(node)
        elif isinstance(node, ast.DefineStmt) and node.kind == kinds.OBJECT_AGGREGATE:
            self.functions_created.add(node.defnames[-1].sval)
            self.other_functions_created.add(node.defnames[-1].sval)
        elif isinstance(node, ast.CreateRangeStmt):         # its constructor functions have the name of the type and of its multirange
            named = [p.arg.names[-1].sval for p in node.params or () if p.defname == "multirange_type_name" and isinstance(p.arg, ast.TypeName)]
            self.functions_created |= {node.typeName[-1].sval, *named}
            self.other_functions_created |= {node.typeName[-1].sval, *named}
        elif isinstance(node, ast.CreatePolicyStmt):
            self.named["POLICY", resolver.relation(TableRef(node.table.relname, node.table.schemaname))[0], node.policy_name] = True
        elif isinstance(node, ast.ExplainStmt) and isinstance(node.query, ast.CreateTableAsStmt):
            self.explained.add(node.query.into.rel.relname)
        elif isinstance(node, ast.CreateSchemaStmt):
            self.dropped_schemas.discard(node.schemaname)
            self.schemas_made.add(made := node.schemaname or node.authrole.rolename)
            if node.schemaElts:
                self.schemas_filled.add(made)
        elif isinstance(node, (ast.RenameStmt, ast.AlterObjectSchemaStmt)):
            renamed = isinstance(node, ast.RenameStmt)
            kind = node.renameType if renamed else node.objectType
            if kind in {kinds.OBJECT_TYPE, kinds.OBJECT_DOMAIN}:
                old = resolver.type_name(ObjectName(p.sval for p in node.object))
                schema, _, bare = cut(old)
                new = f"{schema}.{node.newname}" if renamed else f"{node.newschema}.{bare}"
                type_names.rename(self, resolver, old, new)
            elif kind == kinds.OBJECT_PUBLICATION:
                self.publications_changed |= {node.object.sval, node.newname}
                self.publications_renamed = self.publications_renamed - {node.object.sval} | {node.newname}
                self.edges = [replace(e, name=node.newname) if (e.kind, e.name) == ("publication", node.object.sval) else e for e in self.edges]
            elif kind in {kinds.OBJECT_FUNCTION, kinds.OBJECT_PROCEDURE, kinds.OBJECT_ROUTINE, kinds.OBJECT_AGGREGATE}:
                self.functions_changed = self.functions_changed or not own_functions.follows(self, node, resolver)
                self.functions_created.add(node.newname if renamed else node.object.objname[-1].sval)
                self.other_functions_created.add(node.newname if renamed else node.object.objname[-1].sval)
            elif kind in {kinds.OBJECT_ROLE, kinds.OBJECT_TABLESPACE}:
                into = self.roles_changed if kind == kinds.OBJECT_ROLE else self.tablespaces_changed
                into |= {node.subname: False, node.newname: True}
            elif kind == kinds.OBJECT_POLICY:
                on = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
                self.named |= {("POLICY", on, node.subname): False, ("POLICY", on, node.newname): True}
            elif kind in {kinds.OBJECT_TRIGGER, kinds.OBJECT_RULE}:
                self._rename_named("TRIGGER" if kind == kinds.OBJECT_TRIGGER else "RULE", node, resolver)
            elif kind == kinds.OBJECT_SCHEMA:
                self._rename_schema(node.subname, node.newname, resolver)

    def _rename_named(self, kind: str, node: Any, resolver: "Resolver") -> None:
        """A trigger or rule that gets another name."""
        on, old, new = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0], node.subname, node.newname
        own = self.triggers if kind == "TRIGGER" else self.rules
        source = (resolver.table(on) if on not in self.created else None) or self.views.get(on)
        listed = getattr(source, "triggers" if kind == "TRIGGER" else "rules", None) or ()
        known = own.pop((on, old), None) or next((x for x in listed if x.name == old and self.has_named(kind, on, old, {old})), None)
        if known is not None:
            own[on, new] = replace(known, name=new)
        self.named |= {(kind, on, old): False, (kind, on, new): True}
        self.edges = [replace(e, name=new) if (e.kind, e.relation, e.name) == (kind.lower(), on, old) else e for e in self.edges]

    def _rename_schema(self, old: str, new: str, resolver: "Resolver") -> None:
        from preflight.analyzers import refused_types

        self.dropped_schemas.add(old)
        self.schemas_made = self.schemas_made - {old} | {new}
        self.dropped_schemas.discard(new)
        self.functions_changed = True
        self.functions_moved |= {f"{f.schema}.{f.name}" for f in resolver.snapshot.functions or () if f.schema == old}
        for name in sorted(n for n in {*resolver.relation_kinds, *self.created} if n.startswith(f"{old}.") and self.exists(n, resolver)):
            self._move(name, f"{new}.{name.partition('.')[2]}", resolver)
        for name in sorted(({f"{t.schema}.{t.name}" for t in resolver.snapshot.types} - self.dropped_types) | self.created_types):
            if name.startswith(f"{old}."):
                refused_types._renamed(self, resolver, name, moved := f"{new}.{name.partition('.')[2]}")
                type_names.rename(self, resolver, name, moved)

    def state(self) -> dict[str, Any]:
        return {name: copy.copy(value) for name, value in vars(self).items()}

    def restore(self, state: dict[str, Any]) -> None:
        now = self.session
        vars(self).update({name: copy.copy(value) for name, value in state.items()})
        self.session = self.session.rolled_back(now)

    def committed(self) -> None:
        self.session = self.session.committed()
        self.new_labels = {}
        self.temporary = {name: False for name, on_commit_drop in self.temporary.items() if not on_commit_drop}

    def _forget(self, reached: Iterable[Reached], resolver: "Resolver") -> None:
        from preflight.analyzers import own_functions, refused_clauses, refused_queries, refused_types

        gone = {(r.dependency.kind, r.dependency.relation, r.dependency.name) for r in reached}
        relations = {rel for kind, rel, _ in gone if kind in VIEWS | {"table"}}
        for kind, relation, name in gone:
            if kind == "constraint":
                resolver.dropped_constraints.add((relation, name))
                self._drop_constraint(relation, name)
        lost: dict[str, set[str]] = {}
        for r in reached:
            if r.dependency.kind == "attribute":
                lost.setdefault(r.dependency.name, set()).add(r.dependency.on)
        for name, types in lost.items():            # the attributes of those types go, the composite type stays
            fields = refused_clauses.attributes(refused_queries.Queries(resolver), name)
            self.composites[name] = {n: t for n, t in fields.items() if (refused_types.used_type(self, resolver, t) or ("", ""))[1] not in types} if fields is not None else None
        self._remove(relations, gone)
        self._types_gone({name for kind, _, name in gone if kind == "type"})
        for name in {name for kind, _, name in gone if kind == "function"} & set(self.made_functions):
            own_functions.gone(self, name)
            own_functions._look(self, own_functions._bare(name), resolver)
        self.functions_gone |= self._only([name.partition("(")[0] for kind, _, name in gone if kind == "function"], resolver)
        for r in reached:
            if r.dependency.kind == "default" and (known := self.emptiness_of(resolver, r.dependency.relation, r.dependency.name)) is not None:
                self.empties[r.dependency.relation, r.dependency.name] = known[0], False
            if r.dependency.kind in {"column", "generated column"}:
                name = r.dependency.relation
                self.columns.setdefault(name, self.columns_of(resolver.table(name), name))
                self._drop_column(name, r.dependency.name)

    def _types_gone(self, types: set[str]) -> None:
        self.dropped_types |= types
        self.created_types -= types
        self.edges = [e for e in self.edges if not (e.kind in {"type", "attribute"} and e.name in types)]
        for name in types:
            self.composites.pop(name, None)
            self.domain_constraints.pop(name, None)

    def _remove(self, relations: set[str], objects: set[tuple] = frozenset()) -> None:
        relations = relations | {name for name, own in self.owned.items() if own.table in relations}
        for name in relations & set(self.owned):
            del self.owned[name]
            self.index_tables.pop(name, None)
        self.unsure |= self._unowned - self.created
        self.dropped |= relations
        self.gone |= relations
        self.created -= relations
        self.fresh -= relations
        self.script_keys = {k: fk for k, fk in self.script_keys.items() if k[0] not in relations and f"{fk.ref_schema}.{fk.ref_table}" not in relations}
        self.edges = [e for e in self.edges if e.relation not in relations and e.on not in relations
                      and (e.kind, e.relation, e.name) not in objects]
        for name in relations:
            self.partition_of.pop(name, None)
            self.columns.pop(name, None)
            self.table_constraints.pop(name, None)
            self.unnamed_constraints.discard(name)
            for own in (self.triggers, self.rules):
                for key in [k for k in own if k[0] == name]:
                    del own[key]

    def _drop_column(self, table: str, column: str) -> None:
        going = own_names.with_column(self, table, column)
        for name in {c for n in going if (c := self.owned[n].constraint)}:
            self._drop_constraint(table, name)
        self._remove(going)
        for key in [k for found in (self.foreign_keys, self.checks) for k, columns in found.items() if k[0] == table and column in columns]:
            self._drop_constraint(*key)
        constraint_names.column_dropped(self, table, column)
        if (left := self.columns.get(table)) is not None:
            self.columns[table] = [c for c in left if c != column]
        self.edges = [e for e in self.edges if not (e.relation == table and e.name == column and e.kind in {
            "column", "generated column", "default"}) and not (e.on == table and e.on_part == column)]

    def _add_foreign_key(self, resolver: "Resolver", child: str, name: str | None, columns: Iterable[str], parent: str, referenced: Iterable[str]) -> None:
        on = resolver.relation(parent)[0]
        if on == child:
            return
        columns = tuple(c for c in columns if c)
        # the name PostgreSQL gives: https://www.postgresql.org/docs/18/sql-createtable.html
        name = name or constraint_names.free(self, resolver, *child.rsplit(".", 1), own_names.joined(columns), "fkey",
                                             {e.name for e in self.edges if e.kind == "constraint" and e.relation == child})
        table = resolver.table(on)
        key = next((ix for ix in table.indexes if ix.is_primary), None) if table is not None else None
        referenced = list(referenced) or list((key.key_columns or key.columns) if key is not None else [])
        self.foreign_keys[child, name] = columns
        self.edges += [Dependency("constraint", name, child, "relation", on, c) for c in referenced or [None]]

    def _drop_constraint(self, table: str, name: str) -> None:
        self._drop_foreign_key(table, name)
        self.script_keys.pop((table, name), None)
        self.checks.pop((table, name), None)
        if name in self.table_constraints.get(table, ()):
            self.table_constraints[table] = {n: c for n, c in self.table_constraints[table].items() if n != name}
        if name in self.constraints.get(table, ()):
            self.constraints[table] = self.constraints[table] - {name}

    def foreign_keys_gone(self, keys: Iterable[tuple[str, str]], resolver: "Resolver", sure: bool = True) -> None:
        """Foreign keys of the snapshot that go with the table or the key they reference: their names are free again."""
        for table, name in keys:
            now = next((new for (on, new), was in self.renamed_constraints.items() if (on, was) == (table, name)), name)
            resolver.dropped_constraints |= {(table, name), (table, now)}
            self._drop_constraint(table, now)
            if not sure:
                self.unnamed_constraints.add(table)

    def _drop_foreign_key(self, child: str, name: str) -> None:
        self.foreign_keys.pop((child, name), None)
        self.edges = [e for e in self.edges if (e.kind, e.relation, e.name) != ("constraint", child, name)]

    def script_keys_on(self, table: str) -> list[Dependency]:
        """The foreign keys the script added that reference a table, without NOT ENFORCED ones: they do not stop a TRUNCATE."""
        return [e for e in self.edges if e.kind == "constraint" and e.on == table and (e.relation, e.name) in self.foreign_keys
                and not {(e.relation, e.name), (e.relation, "")} & self.not_enforced]

    def _drop(self, stmt: Any, resolver: "Resolver") -> None:
        ddl = stmt.ddl
        roots, going = drop_roots(stmt, resolver)
        if roots:
            if ddl.options.get("cascade"):
                # those that reference a partitioned table go as a whole with any of its partitions
                referenced = list(going)
                for name in referenced:         # it grows
                    referenced += [p for t, p in self.partition_of.items() if t == name and p not in referenced]
                self.foreign_keys_gone([(f"{fk.schema}.{fk.table}", fk.name) for fk in resolver.current.foreign_keys
                                        if f"{fk.ref_schema}.{fk.ref_table}" in set(referenced) - self.fresh], resolver)
                self.foreign_keys_gone([k for k, fk in self.script_keys.items() if f"{fk.ref_schema}.{fk.ref_table}" in referenced], resolver)
                self._forget(self.reach(roots, going), resolver)
            self._remove(going)
            self.temporary = {name: v for name, v in self.temporary.items() if f"pg_temp.{name}" not in going}
            gone = {(r.kind, r.name) for r in roots}
            self.edges = [e for e in self.edges if (e.on_kind, e.on) not in gone]
            types = {r.name for r in roots if r.kind == "type"}
            self._types_gone(types)
        elif ddl.object_type in {"TRIGGER", "RULE", "POLICY"}:
            for table, full in zip(ddl.options["on_table"], ddl.options["objects"]):
                key = (ddl.object_type.lower(), resolver.relation(table)[0], cut(full)[2])
                for on in [key[1], *(constraint_names.partitions_below(self, key[1]) if ddl.object_type == "TRIGGER" else ())]:
                    self.named[ddl.object_type, on, key[2]] = False
                    self.triggers.pop((on, key[2]), None) if ddl.object_type == "TRIGGER" else self.rules.pop((on, key[2]), None)
                self.edges = [e for e in self.edges if (e.kind, e.relation, e.name) != key]
        elif ddl.object_type == "INDEX":
            going = {resolver.relation(name)[0] for name in ddl.options["objects"]}
            self._remove(going | own_names.below(self, [t for name in going if name in self.owned for t in family(resolver, self.owned[name].table)[1:]], going))

    def _create(self, stmt: Any, resolver: "Resolver") -> None:
        ddl = stmt.ddl
        op = ddl.operation if ddl is not None else stmt.statement_type
        options = ddl.options if ddl is not None else {}
        temporary = is_temporary(stmt)
        if op == "CREATE INDEX":
            self.keys_added.add(resolver.relation(ddl.target_table)[0])
        if op in {"CREATE TRIGGER", "CREATE CONSTRAINT TRIGGER", "RULE"}:
            node = parse_sql(stmt.sql)[0].stmt
            name = getattr(node, "trigname", None) or getattr(node, "rulename", None)
            on = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
            self.named["RULE" if op == "RULE" else "TRIGGER", on, name] = True
            if op == "RULE":
                self.rules[on, name] = Rule(name, enums.CmdType(node.event).name.removeprefix("CMD_"), stmt.sql)
            else:
                made = self._trigger(node, stmt.sql, resolver)
                self.triggers[on, name] = made
                for below in constraint_names.partitions_below(self, on) if node.row else ():       # they get a copy
                    self.named["TRIGGER", below, name] = True
                    self.triggers[below, name] = made
        if op in {"CREATE TYPE", "CREATE DOMAIN"} and ddl.object_name:
            name = resolver.new_name(TableRef.parse(ddl.object_name))
            self.created_types.add(name)
            self.dropped_types.discard(name)
        for ref in _created_relations(stmt):
            name = f"pg_temp.{ref.name}" if temporary or ref.schema == "pg_temp" else resolver.new_name(ref)
            if op == "CREATE INDEX":
                name = f"{cut(resolver.qualified(ddl.target_table))[0]}.{ref.name}"
            if options.get("if_not_exists") and self.exists(name, resolver):
                continue
            if name.startswith("pg_temp."):
                self.temporary[ref.name] = options.get("temporary") == "ON COMMIT DROP"
            if op == "CREATE OR REPLACE VIEW":
                self.edges = [e for e in self.edges if e.relation != name]
            self.created.add(name)
            self.fresh.add(name)
            self.dropped.discard(name)
            self.unsure.discard(name)
            self.made[name] = _KIND_MADE.get(op, "r")
            self.columns[name] = options.get("columns") if op != "CREATE SEQUENCE" else ["last_value", "log_cnt", "is_called"]
            node = parse_sql(stmt.sql)[0].stmt
            if isinstance(node, ast.CreateStmt) and node.partbound is None:
                for p in node.inhRelations or ():
                    self._link(name, resolver.relation(TableRef(p.relname, p.schemaname))[0])
                if node.ofTypename is not None:
                    self.edges.append(Dependency("table", ref.name, name, "type", resolver.type_name(".".join(x.sval for x in node.ofTypename.names))))
            self._describe(stmt, name, resolver)
            for key, columns, parent, referenced in options.get("foreign_keys") or []:
                self._add_foreign_key(resolver, name, key, columns, parent, referenced)
            if op in {"CREATE VIEW", "CREATE OR REPLACE VIEW"}:
                self.created_views.add(name)
            if "VIEW" in op:
                kind = "materialized view" if "MATERIALIZED" in op else "view"
                self._mentions[name] = _mentioned(stmt.sql)
                under = list(dict.fromkeys(resolver.relation(t)[0] for t in stmt.tables_read))
                self.edges += [Dependency(kind, ref.name, name, "relation", t, _EVERY if len(under) == 1 else _ANY) for t in under]

    def _describe(self, stmt: Any, name: str, resolver: "Resolver") -> None:
        """The columns of a new table or view with their types, and the key and bound of a partitioned table."""
        from preflight.analyzers import refused_ddl, refused_queries

        self.types.pop(name, None)
        self.special = {k: v for k, v in self.special.items() if k[0] != name}
        self.not_null_unknown.discard(name)
        self.bounds.pop(name, None)
        self.partition_keys.pop(name, None)
        self.empties = {k: v for k, v in self.empties.items() if k[0] != name}
        node = parse_sql(stmt.sql)[0].stmt
        if isinstance(node, (ast.ViewStmt, ast.CreateTableAsStmt, ast.SelectStmt)):
            output = refused_queries.output(node, resolver)
            if output is not None and None not in (named := [c for c, _ in output]):
                self.columns[name] = named
                self.types[name] = dict(output)
                if isinstance(node, ast.SelectStmt) or getattr(node, "objtype", None) == enums.ObjectType.OBJECT_TABLE:
                    self.empties |= {(name, c): (False, False) for c in named}
                    self.special |= {(name, c): (None, None) for c in named}
        elif isinstance(node, ast.CreateStmt):
            if node.partspec is not None:
                self.partition_keys[name] = stored(node.partspec).removeprefix("PARTITION BY ")
            if node.partbound is not None:
                parent = resolver.relation(TableRef(node.inhRelations[0].relname, node.inhRelations[0].schemaname))[0]
                self.bounds[name] = (parent, stored(node.partbound))
                self._partition(name, parent, resolver)
                refused_ddl.note_partition(self, name, parent, node, resolver)
                return
            columns = [e for e in node.tableElts or () if isinstance(e, ast.ColumnDef) and e.typeName is not None]
            self.types[name] = {c.colname: stored(c.typeName) for c in columns}
            keys = {k.sval for e in node.tableElts or () if isinstance(e, ast.Constraint) and e.contype == enums.ConstrType.CONSTR_PRIMARY
                    for k in e.keys or ()}
            keys |= {k.sval for e in node.tableElts or () if isinstance(e, ast.Constraint) and e.contype == enums.ConstrType.CONSTR_NOTNULL for k in e.keys or ()}
            self.empties |= {(name, c.colname): emptiness(c, resolver, c.colname in keys) for c in columns}
            refused_ddl.note_columns(self, name, node, resolver)

    def _trigger(self, node: ast.CreateTrigStmt, sql: str, resolver: "Resolver") -> Trigger:
        known = {f"{f.schema}.{f.name}": f for f in resolver.snapshot.functions or ()}
        function = ObjectName(p.sval for p in node.funcname)
        if len(node.funcname) == 1:
            schema = resolver.schema_of(function, lambda q: q in known or q in self.bodies)
            function = f"{schema}.{function}" if schema else function
        language, source = self.bodies.get(function) or (functions.body_of(known[function]) if function in known else ("?", None))
        # src/include/catalog/pg_trigger.h: INSERT 4, DELETE 8, UPDATE 16, TRUNCATE 32; BEFORE 2, INSTEAD OF 64
        events = [e for bit, e in ((4, "INSERT"), (8, "DELETE"), (16, "UPDATE"), (32, "TRUNCATE")) if node.events & bit]
        return Trigger(node.trigname, "BEFORE" if node.timing & 2 else "INSTEAD OF" if node.timing & 64 else "AFTER", events,
                       "ROW" if node.row else "STATEMENT", "O", bool(node.isconstraint), sql, function, language, source)

    def _rename(self, ddl: Any, resolver: "Resolver") -> None:
        if ddl.target_table is None:
            return
        old = resolver.relation(ddl.target_table)[0]
        schema, _, bare = cut(old)
        if ddl.operation.endswith(" SET SCHEMA"):
            new = f"{ddl.options['new_schema']}.{bare}"
        elif ddl.object_type == "COLUMN":
            column, to = ddl.options["subname"], ddl.options["new_name"]
            if resolver.relation_kinds.get(old) == "v" and old not in self.created:
                names = self.view_columns.get(old, {})
                was = next((k for k, now in names.items() if now == column), column)
                self.view_columns = {**self.view_columns, old: {**names, was: to}}
            for name in family(resolver, old):
                own_names.column_renamed(self, name, column, to)
                constraint_names.column_renamed(self, name, column, to)
                for found in (self.foreign_keys, self.checks):
                    for key in [k for k, columns in found.items() if k[0] == name and column in columns]:
                        found[key] = type(found[key])(to if c == column else c for c in found[key])
                current = self.columns_of(resolver.table(name), name)
                if column in self.local_columns.get(name, ()):
                    self.local_columns[name] = self.local_columns[name] - {column} | {to}
                self.types[name] = {to if c == column else c: t for c, t in self.types_of(resolver.table(name), name).items()}
                state = self.state_of(resolver, name, column)
                self.special = {k: v for k, v in self.special.items() if k != (name, column)} | ({(name, to): state} if state is not None else {})
                self.empties = {(t, to) if (t, c) == (name, column) else (t, c): v for (t, c), v in self.empties.items()}
                if (name, column) not in self.empties and (known := self.emptiness_of(resolver, name, column)) is not None:
                    self.empties[name, to] = known
                if current is not None or name in self.columns:
                    self.columns[name] = [to if c == column else c for c in current] if current is not None else None
                self.edges = [_renamed(e, name, column, to) for e in self.edges]
            return
        elif ddl.object_type in {"TABLE", "VIEW", "MATERIALIZED VIEW", "INDEX", "SEQUENCE", "FOREIGN TABLE"}:
            new = f"{schema}.{ddl.options['new_name']}"
        else:
            if ddl.object_type == "TABCONSTRAINT":
                was, now = ddl.options["subname"], ddl.options["new_name"]
                if index := own_names.with_constraint(self, old, was):          # its index gets the name too
                    own_names.moved(self, resolver, min(index), f"{schema}.{now}")
                else:
                    self.constraint_renamed(old, was, now)
                    constraint_names.renamed(self, old, was, now)
            return
        self._move(old, new, resolver)

    def kind_of(self, name: str, resolver: "Resolver") -> str | None:
        """pg_class.relkind at this point of the script; None when it is not there or not known."""
        if name in self.created:
            return self.owned[name].kind if name in self.owned else "p" if name in self.partition_keys else self.made.get(name)
        return None if name in self.dropped else resolver.relation_kinds.get(name)

    def constraint_renamed(self, table: str, was: str, now: str) -> None:
        self.constraints[table] = self.constraints.get(table, set()) - {was} | {now}
        if was in self.table_constraints.get(table, ()):
            self.table_constraints[table] = {now if n == was else n: c for n, c in self.table_constraints[table].items()}
        self.renamed_constraints[table, now] = self.renamed_constraints.pop((table, was), was)
        if (table, was) in self.script_keys:
            self.script_keys[table, now] = replace(self.script_keys.pop((table, was)), name=now)
        if (table, was) in self.foreign_keys:
            self.foreign_keys[table, now] = self.foreign_keys.pop((table, was))
        if (table, was) in self.checks:
            self.checks[table, now] = self.checks.pop((table, was))
        self.edges = [replace(e, name=now) if (e.kind, e.relation, e.name) == ("constraint", table, was)
                      else replace(e, on_part=now) if (e.on_kind, e.on, e.on_part) == ("constraint", table, was) else e for e in self.edges]

    def _move(self, old: str, new: str, resolver: "Resolver") -> None:
        if old == new:          # SET SCHEMA to the one it is in
            return
        mine = old in self.created and old not in self.names
        current, types = self.columns_of(resolver.table(old), old), self.types_of(resolver.table(old), old)
        for partition, (parent, bound) in bounds_under(self, resolver, old).items():
            self.bounds[partition] = (new, bound)
        if (own := bound_of(self, resolver, old)) is not None:
            self.bounds.pop(old, None)
            self.bounds[new] = own
        if (key := self.partition_keys.pop(old, None) or getattr(resolver.table(old), "partition_key", None)) is not None:
            self.partition_keys[new] = key
        self.partition_of = {new if t == old else t: new if p == old else p for t, p in self.partition_of.items()}
        table = resolver.table(old)
        for c in table.columns if table is not None and old not in self.created else ():
            self.empties.setdefault((old, c.name), self.emptiness_of(resolver, old, c.name) or (False, False))
        states = {c: self.state_of(resolver, old, c) for c in current or ()}
        self.special = {k: v for k, v in self.special.items() if k[0] not in {old, new}} | {(new, c): v for c, v in states.items() if v is not None}
        self.empties = {(new if t == old else t, c): v for (t, c), v in self.empties.items()}
        self.not_null_unknown = {new if t == old else t for t in self.not_null_unknown}
        self.types = {**{t: v for t, v in self.types.items() if t != old}, new: types}
        self.edges = [_moved(e, old, new) for e in self.edges]
        self.session = self.session.renamed(old, new)
        self.fresh = self.fresh - {old, new} | ({new} if old in self.fresh else set())
        self.dropped.add(old)
        for own in (self.triggers, self.rules):
            for on, name in [k for k in own if k[0] == old]:
                own[new, name] = own.pop((on, name))
        policies = (getattr(resolver.snapshot, "policies", None) or {}).get(old, ()) if old not in self.created else ()
        self.named |= {("POLICY", new, n): self.has_named("POLICY", old, n, set(policies))
                       for n in {*policies, *(n for kind, on, n in self.named if (kind, on) == ("POLICY", old))}}
        if (kind := self.made.pop(old, None) if old in self.created else resolver.relation_kinds.get(old)) is not None:
            self.made[new] = kind
        self.created.discard(old)
        self.created.add(new)
        if old in self.created_views or resolver.relation_kinds.get(old) == "v":
            self.created_views.add(new)
        self.dropped.discard(new)
        if table is not None and current is not None and not mine and not self.columns_changed(old):
            self.kept_columns[new] = current
        self.kept_columns.pop(old, None)
        self.columns.pop(old, None)
        self.columns[new] = current
        if old in self.local_columns:
            self.local_columns[new] = self.local_columns.pop(old)
        self.gone.discard(new)
        renames.moved((self.left_partitions, self.detached, self.not_enforced, self.enforced, self.truncated, self.rows_now, self.values_changed, self.not_null_now, self.keys_added,
                       self.unique_keys, self.persistence_changed, self.altered, self.renamed_constraints, self.calls), old, new)
        self.named |= {(kind, new, n): there for (kind, on, n), there in self.named.items() if on == old and kind != "POLICY"}
        constraint_names.moved(self, old, new)
        own_names.moved(self, resolver, old, new)
        self.note_name(old, new, mine)
        resolver.renamed(old, new)

    def note_name(self, old: str, new: str, mine: bool) -> None:
        """``old`` is called ``new`` now. ``mine``: the script made it, so the snapshot does not have it under any name."""
        names = {now: was for now, was in self.names.items() if now not in {old, new}}
        if not mine:
            names[new] = self.names.get(old, old)       # also when it has its first name again
        self.names = names

    def _alter(self, ddl: Any, resolver: "Resolver") -> None:
        from preflight.analyzers import refused_ddl

        target = resolver.relation(ddl.target_table)[0]
        only = ddl.target_table.only
        every = [target] if only else family(resolver, target)
        # "ALTER a SET DEFAULT 1, ALTER a DROP DEFAULT": PostgreSQL drops first, whatever the order (AT_PASS_DROP in
        # src/backend/commands/tablecmds.c; measured)
        for sub in sorted(ddl.subcommands, key=lambda s: s.raw_type == "AT_ColumnDefault" and "default" in s.details):
            self._note_column(sub, every, resolver)
        for sub in sorted(ddl.subcommands, key=lambda s: s.raw_type != "AT_DropConstraint"):       # the same way
            if sub.raw_type == "AT_AddConstraint" and sub.details["constraint_type"] in {"PRIMARY", "UNIQUE"} or sub.details.get("constraints"):
                self.keys_added.add(target)
            if sub.raw_type == "AT_AddColumn" and sub.details.get("references"):
                self._add_foreign_key(resolver, target, None, [sub.target], sub.details["references"], sub.details.get("referenced_columns") or [])
            if sub.raw_type == "AT_AddConstraint" and sub.details["constraint_type"] == "FOREIGN":
                self._add_foreign_key(resolver, target, sub.target, sub.details.get("columns") or [], sub.details["references"],
                                      sub.details.get("referenced_columns") or [])
                if sub.details.get("enforced") is False:
                    self.not_enforced.add((target, sub.target or ""))
            if sub.raw_type == "AT_DropConstraint":
                if (was := self.table_constraints.get(target, {}).get(sub.target)) is not None:
                    constraint_names.leave(self, target, {sub.target: was}, only)
                self._drop_constraint(target, sub.target)
                going = own_names.with_constraint(self, target, sub.target)
                if going:
                    self._remove(going | own_names.below(self, every[1:], going))
            if sub.raw_type == "AT_DropIdentity":
                self._remove({n for n in own_names.with_column(self, target, sub.target) if self.owned[n].identity})
            if sub.raw_type == "AT_AlterConstraint" and sub.details.get("enforced") is not None:
                self.enforced[target, sub.details["constraint"]] = sub.details["enforced"]
            if sub.raw_type in {"AT_SetLogged", "AT_SetUnLogged"}:
                self.persistence_changed.add(target)
            self.altered |= {(name, sub.target) for name in every}
            if sub.raw_type == "AT_ColumnDefault":
                self.edges = [e for e in self.edges if (e.kind, e.relation, e.name) != ("default", target, sub.target)]
            if sub.raw_type in {"AT_ColumnDefault", "AT_AddColumn"} and sub.details.get("default"):
                self.edges += [Dependency("default", sub.target, target, "relation", resolver.relation(s)[0])
                               for s in functions.named_sequences(f"SELECT {sub.details['default']}", depended=True)]
            if sub.raw_type in {"AT_AddColumn", "AT_DropColumn"}:
                if sub.raw_type == "AT_DropColumn" and only:
                    for child in constraint_names.children_of(self, target):
                        self._keep(child, sub.target)
                for name in every if sub.raw_type == "AT_AddColumn" else self.losing(every, sub.target):
                    current = self.columns_of(resolver.table(name), name)
                    if current is None:
                        self.columns[name] = None
                    elif sub.raw_type == "AT_AddColumn":
                        self.columns[name] = current if sub.target in current else [*current, sub.target]
                    else:
                        self.columns[name] = current
                        if sub.details.get("cascade"):
                            if name not in self.created:
                                self.foreign_keys_gone([(f"{fk.schema}.{fk.table}", fk.name) for fk in resolver.current.foreign_keys
                                                        if f"{fk.ref_schema}.{fk.ref_table}" == name and sub.target in fk.ref_columns
                                                        and self.table_constraints.get(f"{fk.schema}.{fk.table}", {}).get(fk.name)], resolver)
                            self._forget(self.reach(column_roots(resolver, name, sub.target)), resolver)
                        self._drop_column(name, sub.target)
            elif sub.raw_type == "AT_DropConstraint" and sub.details.get("cascade"):
                self._forget(self.reach([Root("constraint", target, sub.target)]), resolver)
            elif sub.raw_type == "AT_AddConstraint" and sub.target:
                self.constraints[target] = self.constraints.get(target, set()) | {sub.target}
                resolver.dropped_constraints.discard((target, sub.target))
                if sub.details.get("constraint_type") == "CHECK" and sub.details.get("expression"):
                    self.checks[target, sub.target] = frozenset(functions.column_refs(parse_sql(f"SELECT {sub.details['expression']}")[0].stmt))
            elif sub.raw_type == "AT_DropExpression":
                self.edges = [e for e in self.edges if (e.kind, e.relation, e.name) != ("generated column", target, sub.target)]
            elif sub.raw_type in {"AT_DropInherit", "AT_AddInherit"}:
                self.detached.add(target)
                parent = resolver.relation(sub.details["parent"])[0]
                self.edges = [e for e in self.edges if (e.kind, e.relation, e.on) != ("table", target, parent)]
                if sub.raw_type == "AT_DropInherit" or target not in self.local_columns:
                    self.local_columns[target] = set(self.columns_of(resolver.table(target), target) or ())
                if sub.raw_type == "AT_AddInherit":
                    self._link(target, parent)
            elif sub.raw_type in {"AT_DetachPartition", "AT_AttachPartition"} and sub.target:
                child = resolver.relation(sub.target)[0]
                self.detached.add(child)
                self.bounds.pop(child, None)
                self.partition_of.pop(child, None)
                if sub.raw_type == "AT_AttachPartition":
                    self._partition(child, target, resolver)
                refused_ddl.note_attached(self, child, target, sub.raw_type == "AT_AttachPartition", resolver)
                if sub.raw_type == "AT_AttachPartition" and (bound := attached_bound(ddl)) is not None:
                    self.bounds[child] = (target, bound)
                if sub.raw_type == "AT_DetachPartition":
                    self.left_partitions.add(child)
                elif child not in self.gone:
                    table = resolver.table(child)
                    if table is not None and table.parent == target:
                        self.left_partitions.discard(child)

    def losing(self, tables: list[str], column: str) -> list[str]:
        """Those of a table and its children that lose a column when the first one drops it: a child keeps one that it has
        of its own, or from another parent."""
        out = tables[:1]
        for name in tables[1:]:
            parents = constraint_names.parents_of(self, name)
            if parents and (column in self.local_columns.get(name, ()) or not any(p in out for p in parents)
                            or any(column in (self.columns.get(p) or ()) for p in parents if p not in out)):
                self._keep(name, column)
            else:
                out.append(name)
        return out

    def _partition(self, child: str, parent: str, resolver: "Resolver") -> None:
        if parent != child and parent not in constraint_names.partitions_below(self, child):
            self.partition_of[child] = parent
            table = resolver.table(parent)
            own = self.triggers_of(table) if table is not None else [t for (on, _), t in self.triggers.items() if on == parent]
            for trigger in own:         # it gets a copy of each row trigger
                if trigger.level == "ROW":
                    for name in (child, *constraint_names.partitions_below(self, child)):
                        self.named["TRIGGER", name, trigger.name] = True
                        self.triggers[name, trigger.name] = trigger

    def _link(self, child: str, parent: str) -> None:
        """INHERITS. PostgreSQL refuses a circle; the statements after it are still looked at."""
        if parent not in constraint_names.below(self, child) and parent not in constraint_names.parents_of(self, child):
            self.edges.append(Dependency("table", cut(child)[2], child, "relation", parent))

    def _keep(self, child: str, column: str) -> None:
        self.local_columns[child] = self.local_columns.get(child, set()) | {column}
        have = self.table_constraints.get(child, {})
        if have:
            self.table_constraints[child] = {n: replace(c, inherited=False, local=True) if column in c.columns else c for n, c in have.items()}

    def emptiness_of(self, resolver: "Resolver", name: str, column: str) -> tuple[bool, bool] | None:
        """(NOT NULL, has a default) of a column at this point of the script; None: not known."""
        if (name, column) in self.empties:
            return self.empties[name, column]
        table = resolver.table(name)
        found = next((c for c in table.columns if c.name == column), None) if table is not None and name not in self.created else None
        if found is None:
            return None
        domain = resolver.domain(found.type)
        return found.not_null or (domain is not None and domain.domain_not_null), bool(found.has_default or found.default or found.identity or found.generated
                                    or (domain is not None and domain.domain_default))

    def state_of(self, resolver: "Resolver", name: str, column: str) -> tuple[str | None, str | None] | None:
        """(generated, identity) of a column at this point of the script, as pg_attribute has them; None: not known."""
        if (name, column) in self.special:
            return self.special[name, column]
        table = resolver.table(name) if name not in self.created and name not in self.dropped else None
        found = next((c for c in table.columns if c.name == column), None) if table is not None else None
        return (found.generated or None, found.identity or None) if found is not None else None

    def _note_column(self, sub: Any, tables: list[str], resolver: "Resolver") -> None:
        raw, column, d = sub.raw_type, sub.target, sub.details
        for name in self.losing(tables, column) if raw == "AT_DropColumn" else tables:
            table = resolver.table(name)
            types, before = self.types_of(table, name), self.emptiness_of(resolver, name, column)
            if raw == "AT_AddColumn" and column not in types:
                self.types[name] = {**types, column: d.get("type")}
                node = parse_sql(f"CREATE TABLE x (c {d['type']})")[0].stmt.tableElts[0] if d.get("type") else None
                not_null, default = emptiness(node, resolver, False) if node is not None else (False, True)
                kinds_ = set(d.get("constraints") or ())
                self.empties[name, column] = not_null or bool(kinds_ & {"NOTNULL", "PRIMARY"}), default or bool(kinds_ & {"DEFAULT", "IDENTITY", "GENERATED"})
            elif raw == "AT_DropColumn":
                self.types[name] = {c: t for c, t in types.items() if c != column}
                self.empties.pop((name, column), None)
            elif raw == "AT_AlterColumnType":
                self.types[name] = {**types, column: d.get("type")}
                if before is not None:
                    domain = resolver.domain(d.get("type") or "")
                    self.empties[name, column] = before[0], before[1] or domain is not None
            elif raw == "AT_DropConstraint":
                known = table.constraints if table is not None and name not in self.created else ()
                if not any(c.name == column and c.type != "n" for c in known):
                    self.not_null_unknown.add(name)
            elif before is not None and raw in {"AT_ColumnDefault", "AT_SetNotNull", "AT_DropNotNull", "AT_AddIdentity", "AT_DropIdentity"}:
                not_null, default = before
                if raw == "AT_ColumnDefault":
                    domain = resolver.domain(self.types_of(table, name).get(column) or "")
                    default = "default" in d or domain is not None
                elif raw in {"AT_AddIdentity", "AT_DropIdentity"}:
                    default = raw == "AT_AddIdentity"
                else:
                    not_null = raw == "AT_SetNotNull"
                self.empties[name, column] = not_null, default

    def exists(self, name: str, resolver: "Resolver") -> bool:
        """Whether a relation of that name is there at this point of the script."""
        return name in self.created or (name in resolver.relation_kinds and name not in self.dropped)


# ----------------------------------------------------------------- what a statement drops


def stored(node: Any) -> str:
    return RawStream()(node)


def serial(type_name: str | None) -> bool:
    return (type_name or "").lower() in {"serial", "bigserial", "smallserial", "serial4", "serial8", "serial2"}


def emptiness(column: Any, resolver: "Resolver", in_key: bool) -> tuple[bool, bool]:
    """(NOT NULL, has a default) of a column of CREATE TABLE. A domain can bring a default."""
    kinds = {k.contype for k in column.constraints or ()}
    given = {enums.ConstrType.CONSTR_DEFAULT, enums.ConstrType.CONSTR_IDENTITY, enums.ConstrType.CONSTR_GENERATED}
    domain = resolver.domain(stored(column.typeName))
    return in_key or (domain is not None and domain.domain_not_null) or bool(kinds & {enums.ConstrType.CONSTR_NOTNULL, enums.ConstrType.CONSTR_PRIMARY}), \
        bool(kinds & given) or serial(column.typeName.names[-1].sval) or (domain is not None and domain.domain_default is not None)


def bound_of(o: "ScriptObjects", resolver: "Resolver", name: str) -> tuple[str, str] | None:
    """(parent, FOR VALUES ...) of a partition at this point of the script."""
    if name in o.bounds:
        return o.bounds[name]
    table = resolver.table(name)
    if table is None or not table.is_partition or not table.parent or not table.partition_bound or name in o.created | o.dropped | o.detached:
        return None
    return table.parent, table.partition_bound


def bounds_under(o: "ScriptObjects", resolver: "Resolver", parent: str) -> dict[str, tuple[str, str]]:
    names_ = [*o.bounds, *(t.qualified for t in resolver.snapshot.tables if t.is_partition and t.parent == parent)]
    found = {n: bound_of(o, resolver, n) for n in dict.fromkeys(names_) if n not in o.dropped}
    return {n: b for n, b in found.items() if b is not None and b[0] == parent}


def attached_bound(ddl: Any) -> str | None:
    """The bound of ALTER TABLE ... ATTACH PARTITION."""
    return next((s.details["bound"] for s in ddl.subcommands if s.raw_type == "AT_AttachPartition" and s.details.get("bound")), None)


def drop_roots(stmt: Any, resolver: "Resolver") -> tuple[list[Root], set[str]]:
    """(the objects a DROP names, the relations that go with them). Empty for what is not followed."""
    ddl = stmt.ddl
    kind, objects = ddl.object_type, ddl.options.get("objects") or []
    if kind in {"TABLE", "FOREIGN TABLE", "VIEW", "MATERIALIZED VIEW", "SEQUENCE"}:
        going = set()
        for name in objects:
            relation = resolver.relation(name)[0]
            going |= {relation}
            table = resolver.table(relation)
            if table is not None:
                going |= {t.qualified for t in resolver.descendants(table) if t.is_partition}
            going |= constraint_names.partitions_below(resolver.objects, relation)
        going |= {s for name in list(going) for s in resolver.owned_sequences(name)}
        return [Root("relation", name) for name in sorted(going)], going
    if kind in {"FUNCTION", "PROCEDURE", "ROUTINE", "AGGREGATE"}:
        return [Root("function", f) for name in objects for f in _function_names(name, resolver)], set()
    if kind in {"TYPE", "DOMAIN"}:
        return [Root("type", resolver.type_name(name)) for name in objects], set()
    if kind == "SCHEMA":
        inside = tuple(f"{name}." for name in objects)
        going = {name for name in (*resolver.relation_kinds, *resolver.objects.created) if name.startswith(inside)}
        others = {(e.on_kind, e.on) for e in resolver.objects.edges if e.on.startswith(inside) and e.on_kind in {"function", "type"}}
        return [*(Root("relation", name) for name in sorted(going)), *(Root(k, name) for k, name in sorted(others))], going
    return [], set()


def column_roots(resolver: "Resolver", table: str, column: str) -> list[Root]:
    """A column, the keys it is part of and the sequence that belongs to it."""
    found = resolver.table(table)
    keys = [ix.constraint for ix in found.indexes if ix.constraint and column in ix.columns] if found is not None else []
    return [Root("column", table, column), *(Root("constraint", table, k) for k in keys),
            *(Root("relation", s) for s in resolver.owned_sequences(table, column))]


def _function_names(name: str, resolver: "Resolver") -> list[str]:
    """The functions of the dependency list that DROP FUNCTION name(args) means."""
    qualified, _, args = name.partition("(")
    known = {e.on for e in resolver.objects.edges if e.on_kind == "function"}
    by_name = {k.partition("(")[0] for k in known}
    ref = TableRef.parse(qualified.strip())
    schema = ref.schema or resolver.schema_of(ref.name, by_name.__contains__)
    found = sorted(k for k in known if k.partition("(")[0] == f"{schema}.{ref.name}")
    if args:
        try:        # integer and int, varchar and character varying: let the parser spell both the same way
            wanted = _type_list(args.rstrip(")"))
            found = [k for k in found if _type_list(k.partition("(")[2].rstrip(")")) == wanted]
        except Exception:  # noqa: BLE001 - an unusual argument list: every overload counts
            pass
    return found


def _type_list(text: str) -> list[str]:
    if not text.strip():
        return []
    columns = parse_sql("SELECT " + ", ".join(f"NULL::{t}" for t in re.split(r",\s*(?![^()]*\))", text)))[0].stmt.targetList
    return [c.val.typeName.names[-1].sval for c in columns]


def is_temporary(stmt: Any) -> bool:
    """Whether the statement creates a temporary relation, which only its own session has."""
    if stmt.ddl is not None:
        return bool(stmt.ddl.options.get("temporary"))
    into = getattr(parse_sql(stmt.sql)[0].stmt, "intoClause", None) if stmt.statement_type == "SELECT INTO" else None
    return into is not None and (into.rel.relpersistence == "t" or into.rel.schemaname == "pg_temp")


def _dropped_with(dep: Dependency) -> Root | None:
    if dep.kind in VIEWS | {"table"}:
        return Root("relation", dep.relation)
    if dep.kind in {"column", "generated column"}:
        return Root("column", dep.relation, dep.name)
    return Root(dep.kind, dep.name) if dep.kind in {"function", "type"} else None


def new_relations(stmt: Any) -> list[TableRef]:
    """What CREATE VIEW, CREATE TABLE AS and SELECT INTO make, without the tables that their WITH changes."""
    node = parse_sql(stmt.sql)[0].stmt
    made = node.view if isinstance(node, ast.ViewStmt) else getattr(getattr(node, "into", None) or getattr(node, "intoClause", None), "rel", None)
    return [ref for ref in stmt.tables_written if made is None or (ref.schema, ref.name) == (made.schemaname, made.relname)]


def _created_relations(stmt: Any) -> list[TableRef]:
    ddl = stmt.ddl
    if ddl is None:
        return new_relations(stmt)
    if ddl.operation == "CREATE INDEX":
        return [TableRef(ddl.object_name)] if ddl.object_name else []
    if ddl.operation in {"CREATE TABLE", "CREATE TABLE AS", "CREATE MATERIALIZED VIEW", "CREATE VIEW", "CREATE OR REPLACE VIEW", "CREATE SEQUENCE",
                         "CREATE FOREIGN TABLE"}:
        return [TableRef.parse(ddl.object_name)]
    return []


def family(resolver: "Resolver", name: str) -> list[str]:
    """The table with its partitions, or with the tables that inherit from it, also those that the script added."""
    table = resolver.table(name)
    found = [name]
    if table is not None:
        found += [t.qualified for t in resolver.descendants(table)] if table.kind == "p" else resolver.all_inheritance_children(table)
    for n in found:         # it grows
        found += [child for child in constraint_names.children_of(resolver.objects, n) if child not in found]
    return list(dict.fromkeys(found))


def _mentioned(sql: str) -> frozenset[str] | None:
    """The column names a query uses; None when it has a * and may use any."""
    node = parse_sql(sql)[0].stmt.query
    return None if _has_star(node) else frozenset(functions.column_refs(node))


def _has_star(node: Any) -> bool:
    if isinstance(node, ast.A_Star):
        return True
    if isinstance(node, (list, tuple)):
        return any(map(_has_star, node))
    return isinstance(node, ast.Node) and any(_has_star(getattr(node, attr)) for attr in node)


def _renamed(e: Dependency, table: str, column: str, to: str) -> Dependency:
    if e.on == table and e.on_part == column and e.on_kind == "relation":
        e = replace(e, on_part=to)
    if e.relation == table and e.name == column and e.kind in {"column", "generated column", "default"}:
        e = replace(e, name=to)
    return e


def _moved(e: Dependency, old: str, new: str) -> Dependency:
    return replace(e, relation=new if e.relation == old else e.relation, on=new if e.on == old else e.on)


__all__ = ["Reached", "Root", "ScriptObjects", "USES_COLUMN_TYPE", "VIEWS", "column_roots", "describe", "drop_roots", "family", "is_temporary", "names"]
