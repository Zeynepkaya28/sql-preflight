"""Statements that PostgreSQL refuses because of what is in the schema: whatever the data, they fail.

Each rule was measured on PostgreSQL 18 (tests/test_against_postgres.py). A rule reports only what the snapshot and the
script itself settle: the script's own changes are followed (dependents.ScriptObjects), and after a statement whose effect
is not known (a DO block, a volatile function, CREATE EXTENSION) a refusal is reported as possible, not certain.

The names in a statement are in refused_names.py, queries and types in refused_queries.py, how the parts of a query go
together in refused_shape.py, sequences, generated columns, enums and parents in refused_ddl.py, partition bounds in
refused_bounds.py. Not covered: function bodies (the shadow database finds those) and privileges.
https://www.postgresql.org/docs/18/sql-altertable.html, https://www.postgresql.org/docs/18/ddl-depend.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.analyzers import catalog, constraint_names, functions, own_functions, own_names, refused_bounds, refused_clauses, refused_content, refused_ddl, refused_index, refused_names, refused_objects, refused_options, refused_other_names, refused_queries, refused_rules, refused_session, refused_types, refused_utility, type_names, view_writes
from preflight.analyzers.dependents import USES_COLUMN_TYPE, Reached, Root, column_roots, drop_roots, family, is_temporary, names
from preflight.analyzers.lock_catalog import Work
from preflight.i18n import msg
from preflight.metadata.models import Table, View
from preflight.parser.models import ObjectName, ParsedStatement, TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.locks import LockAnalyzer, LockReport

_KINDS = {"TABLE": "rp", "VIEW": "v", "MATERIALIZED VIEW": "m", "SEQUENCE": "S", "INDEX": "i", "FOREIGN TABLE": "f"}
_KIND_NAMES = {"r": ("bir tablo", "a table"), "p": ("bölümlenmiş bir tablo", "a partitioned table"), "v": ("bir view", "a view"),
               "m": ("bir materialized view", "a materialized view"), "S": ("bir sequence", "a sequence"), "i": ("bir indeks", "an index"),
               "f": ("bir foreign table", "a foreign table")}
_SYSTEM_COLUMNS = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
# ALTER TABLE subcommands that a view or materialized view does not take
_TABLES_ONLY = {"AT_AddColumn", "AT_DropColumn", "AT_AlterColumnType", "AT_SetNotNull", "AT_DropNotNull", "AT_AddConstraint",
                "AT_DropConstraint", "AT_ValidateConstraint", "AT_AddIdentity", "AT_EnableRowSecurity", "AT_DisableRowSecurity",
                "AT_ForceRowSecurity", "AT_NoForceRowSecurity", "AT_AttachPartition", "AT_AddInherit", "AT_DropInherit", "AT_AddOf", "AT_DropOf",
                "AT_SetLogged", "AT_SetUnLogged", "AT_DropExpression", "AT_EnableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig",
                "AT_DisableTrig", "AT_EnableTrigAll", "AT_DisableTrigAll", "AT_EnableTrigUser", "AT_DisableTrigUser", "AT_EnableRule",
                "AT_EnableAlwaysRule", "AT_EnableReplicaRule", "AT_DisableRule"}
# and those that a foreign table does not take (measured on PostgreSQL 18)
_NOT_FOREIGN = {"AT_EnableRowSecurity", "AT_DisableRowSecurity", "AT_ForceRowSecurity", "AT_NoForceRowSecurity", "AT_SetLogged", "AT_SetUnLogged", "AT_ClusterOn",
                "AT_DropCluster", "AT_SetAccessMethod", "AT_SetTableSpace", "AT_SetRelOptions", "AT_ResetRelOptions", "AT_ReplicaIdentity", "AT_EnableRule",
                "AT_EnableAlwaysRule", "AT_EnableReplicaRule", "AT_DisableRule", "AT_SetCompression", "AT_AddOf", "AT_DropOf", "AT_AttachPartition", "AT_DetachPartition"}
_KEYS = {"PRIMARY": "PRIMARY KEY", "UNIQUE": "UNIQUE", "EXCLUSION": "EXCLUDE", "FOREIGN": "FOREIGN KEY"}
# those that a materialized view takes and a view does not
_NOT_A_VIEW = {"AT_SetStatistics", "AT_SetStorage", "AT_SetCompression", "AT_SetOptions", "AT_ResetOptions", "AT_SetTableSpace",
               "AT_ClusterOn", "AT_DropCluster", "AT_ReplicaIdentity", "AT_SetAccessMethod"}
# subcommands that name an existing column
_NAMES_COLUMN = {"AT_ColumnDefault", "AT_SetNotNull", "AT_DropNotNull", "AT_SetStatistics", "AT_SetStorage", "AT_SetCompression",
                 "AT_AddIdentity", "AT_SetIdentity", "AT_DropIdentity", "AT_SetExpression", "AT_DropExpression", "AT_SetOptions",
                 "AT_ResetOptions"}
_ADDS_NAMED_CONSTRAINT = {"PRIMARY", "UNIQUE", "EXCLUSION"}

# Type names as they are written -> the group that decides whether an ALTER COLUMN TYPE without USING, or the comparison of a
# foreign key, exists. Only types whose pg_cast rows were checked; any other type is not judged.
_GROUPS = {
    **dict.fromkeys(["text", "varchar", "character varying", "char", "character", "bpchar"], "string"),
    **dict.fromkeys(["smallint", "int2", "integer", "int", "int4", "bigint", "int8", "numeric", "decimal", "real", "float4",
                     "double precision", "float8"], "number"),
    **dict.fromkeys(["boolean", "bool"], "boolean"), "uuid": "uuid", "bytea": "bytea",
    **dict.fromkeys(["json", "jsonb"], "json"), "date": "date",
    **dict.fromkeys(["timestamp", "timestamp without time zone", "timestamptz", "timestamp with time zone"], "date"),
}
# functions of PostgreSQL 18 none of whose overloads is IMMUTABLE (pg_proc.provolatile), those that fit an expression
_NEVER_IMMUTABLE = set("""
    array_to_json array_to_string clock_timestamp concat concat_ws convert convert_from convert_to current_setting currval enum_first
    enum_last enum_range format format_type gen_random_uuid json_build_array json_build_object jsonb_build_array jsonb_build_object
    lastval make_timestamptz nextval now random random_normal row_to_json setval statement_timestamp timeofday to_char to_date to_json
    to_jsonb to_number transaction_timestamp uuidv4 uuidv7 version""".split())
_NOT_IMMUTABLE_WITH = {("age", 1), ("to_tsvector", 1), ("to_tsquery", 1), ("plainto_tsquery", 1), ("phraseto_tsquery", 1), ("websearch_to_tsquery", 1)}
# numbers convert to a later one of these implicitly, not back: a numeric column cannot reference an integer key
_RANK = {"numeric": 1, "decimal": 1, "real": 2, "float4": 2, "double precision": 2, "float8": 2}


def check_setting(a: "LockAnalyzer", stmt: ParsedStatement, report: "LockReport") -> None:
    """SET, RESET and SHOW, and the statements about the transaction."""
    c, node = _Check(a, stmt, report, frozenset()), parse_sql(stmt.sql)[0].stmt
    if isinstance(node, ast.TransactionStmt):
        refused_session.savepoint(c, node)
        return
    refused_names.check(c, node)
    refused_rules.setting(c, node)
    refused_session.setting(c, node)


def check(a: "LockAnalyzer", stmt: ParsedStatement, report: "LockReport", work: Work, gone: frozenset[tuple[str, str]]) -> None:
    """``gone``: (table, constraint) for each constraint that earlier statements dropped."""
    c = _Check(a, stmt, report, gone)
    ddl = stmt.ddl
    c.node = node = parse_sql(stmt.sql)[0].stmt
    refused_queries.check(c, node)
    refused_names.check(c, node)
    refused_other_names.check(c, node)
    refused_session.check(c, node)
    refused_utility.check(c, node)
    refused_types.check(c, node)
    own_functions.check(c, node)
    c.gone_relations(node)
    if stmt.statement_type == "EXPLAIN" and not stmt.modifications:
        return
    table = node.base if isinstance(node, ast.CreateForeignTableStmt) else node
    refused_content.check(c, table)
    refused_ddl.check(c, table)
    refused_index.check(c, node)
    refused_options.check(c, node)
    refused_objects.check(c, node)
    refused_rules.check(c, node)
    c.named_objects(node)
    if ddl is None:
        c.modifications()
        if stmt.statement_type == "ALTER TYPE":
            c.alter_enum()
        if stmt.statement_type == "SELECT INTO":
            c.creates_relation()
        return
    op = ddl.operation
    if op.startswith("DROP "):
        c.drop()
    elif op == "CREATE INDEX":
        c.creates_index()
    elif op.startswith("CREATE "):
        c.creates_relation()
        if op == "CREATE OR REPLACE VIEW":
            c.replaces_view()
        elif op == "CREATE TRIGGER":
            c.creates_trigger()
        elif op in {"CREATE TYPE", "CREATE DOMAIN"}:
            c.creates_type()
    elif op.endswith(" RENAME"):
        c.rename()
    elif op.endswith(" SET SCHEMA") and ddl.target_table is not None:
        name = c.r.relation(ddl.target_table)[0]
        to = f"{ddl.options['new_schema']}.{cut(name)[2]}"
        if to != name and c.taken(to):
            c.exists(to)
    elif op.startswith("ALTER ") and ddl.target_table is not None:
        c.alter(work)
    elif op == "ALTER TYPE":
        c.alter_composite()
    elif op == "ALTER DOMAIN":
        c.alter_domain()
    elif op == "CLUSTER":
        c.cluster()
    elif op == "TRUNCATE":
        c.modifications()


class _Check:
    def __init__(self, a: "LockAnalyzer", stmt: ParsedStatement, report: "LockReport", gone: frozenset[tuple[str, str]]) -> None:
        self.a, self.stmt, self.report, self.gone = a, stmt, report, gone
        self.r, self.o, self.ddl = a.resolver, a.resolver.objects, stmt.ddl
        self.node: Any = None

    # ----------------------------------------------------------------- reporting

    def fails(self, code: str, text: str) -> None:
        if self.o.opaque:
            self.report.warn(code, text + msg(" Betikte daha önce etkisi bilinmeyen bir ifade var; o bunu değiştirmiş olabilir.",
                                              " An earlier statement of the script has an unknown effect; it may have changed this."))
        else:
            self.report.error(code, text)

    def missing(self, what: str, table: str) -> None:
        self.fails("DOES_NOT_EXIST", msg(f"{table} üzerinde {what} yok; ifade hata verir.", f"{table} has no {what}; the statement fails."))

    def exists(self, what: str) -> None:
        self.fails("ALREADY_EXISTS", msg(f"{what} zaten var; ifade hata verir.", f"{what} already exists; the statement fails."))

    # ----------------------------------------------------------------- what is there

    def table(self, name: str) -> Table | None:
        """The snapshot's description of a table that the script neither created nor dropped; also under a new name."""
        if name in self.o.names and name not in self.o.dropped:
            return self.r.table(name)
        return None if name in self.o.created or name in self.o.dropped or name.startswith("pg_temp.") else self.r.table(name)

    def kind(self, name: str) -> str | None:
        return self.o.kind_of(name, self.r)

    def columns(self, name: str) -> list[str] | None:
        table = self.r.table(name)
        if not self.o.columns_changed(name) and table is not None and (table.definitions_incomplete or not table.columns):
            return None
        return self.o.columns_of(table, name)

    def taken(self, name: str) -> bool:
        return self.o.exists(name, self.r) and name not in self.o.unsure

    def gone_relations(self, node: Any) -> None:
        """A table or view that an earlier statement dropped or renamed."""
        ddl = self.ddl
        query = node.query if isinstance(node, ast.ExplainStmt) else node
        into = query.into if isinstance(query, ast.CreateTableAsStmt) else query.intoClause if isinstance(query, ast.SelectStmt) else None
        made = self.r.new_name(TableRef(into.rel.relname, into.rel.schemaname)) if into is not None else None      # what it makes
        if ddl is not None and (ddl.operation.startswith("CREATE ") or ddl.options.get("if_exists")):
            refs = [ref for ref in self.stmt.tables_read if ddl.operation != "CREATE SEQUENCE" or ref.qualified != ddl.object_name]
            if ddl.operation in {"CREATE INDEX", "CREATE TRIGGER", "CREATE POLICY", "CREATE RULE"} and ddl.target_table is not None:
                refs.append(ddl.target_table)       # what they are made on has to be there
        else:
            refs = [*self.stmt.tables_read, *self.stmt.tables_written, *([ddl.target_table] if ddl is not None and ddl.target_table else [])]
        for ref in dict.fromkeys(refs):
            if not getattr(node, "missing_ok", False) and refused_objects.missing_relation(self, ref):
                self.fails("DOES_NOT_EXIST", msg(f"{ref.qualified} snapshot'ta ve betikte yok; ifade hata verir.",
                                                 f"{ref.qualified} is neither in the snapshot nor in the script; the statement fails."))
        for name in dict.fromkeys(self.r.relation(ref)[0] for ref in refs):
            if name in self.o.dropped and name not in self.o.created and name != made:
                self.fails("DOES_NOT_EXIST", msg(f"{name} betiğin bu noktasında yok (düşürüldü ya da adı değişti); ifade hata verir.",
                                                 f"{name} is not there at this point of the script (dropped or renamed); the statement fails."))

    # ----------------------------------------------------------------- objects that are not relations, by name

    def named_objects(self, node: Any) -> None:
        o, snapshot = self.o, self.r.snapshot
        if isinstance(node, ast.CreateSchemaStmt):
            if node.schemaname in snapshot.schemas and node.schemaname not in o.dropped_schemas and not node.if_not_exists:
                self.exists(msg(f"{node.schemaname} şeması", f"The schema {node.schemaname}"))
        elif isinstance(node, ast.CreatePublicationStmt):
            if node.pubname not in o.publications_changed and any(p.name == node.pubname for p in snapshot.publications or []):
                self.exists(msg(f"{node.pubname} publication'ı", f"The publication {node.pubname}"))
        elif isinstance(node, ast.CreateExtensionStmt):
            if not node.if_not_exists and any(e.name == node.extname for e in snapshot.extensions):
                self.exists(msg(f"{node.extname} eklentisi", f"The extension {node.extname}"))
        elif isinstance(node, ast.CreateFunctionStmt):
            self._function_exists(node)
        elif isinstance(node, ast.CreatePolicyStmt):
            self._not_a_table(node.table, "CREATE POLICY")
        elif isinstance(node, ast.RuleStmt) and not node.replace:
            name = self.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
            found = self.table(name)
            if found is not None and o.has_named("RULE", name, node.rulename, {r.name for r in found.rules}):
                self.exists(msg(f"{name} üzerinde {node.rulename} rule'u", f"The rule {node.rulename} on {name}"))
        elif isinstance(node, ast.RefreshMatViewStmt):
            name = self.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
            if (kind := self.kind(name)) not in {"m", None}:
                tr, en = _KIND_NAMES.get(kind, ("başka bir nesne", "something else"))
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; REFRESH MATERIALIZED VIEW hata verir.", f"{name} is {en}; REFRESH MATERIALIZED VIEW fails."))
        elif isinstance(node, ast.LockStmt):
            for relation in node.relations:
                name = self.r.relation(TableRef(relation.relname, relation.schemaname))[0]
                if (kind := self.kind(name)) in {"m", "S", "i"}:
                    tr, en = _KIND_NAMES[kind]
                    self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; LOCK TABLE hata verir.", f"{name} is {en}; LOCK TABLE fails."))
        elif isinstance(node, ast.AlterSeqStmt) and not node.missing_ok:
            name = self.r.relation(TableRef(node.sequence.relname, node.sequence.schemaname))[0]
            self._not_there(name)
            if (kind := self.kind(name)) not in {"S", None}:
                tr, en = _KIND_NAMES.get(kind, ("başka bir nesne", "something else"))
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; ALTER SEQUENCE hata verir.", f"{name} is {en}; ALTER SEQUENCE fails."))
        elif isinstance(node, ast.AlterFunctionStmt) or (isinstance(node, (ast.RenameStmt, ast.DropStmt)) and not node.missing_ok):
            self._functions_there(node)

    def _not_there(self, name: str) -> None:
        if self.taken(name) or not self._captured(name):
            return
        text = msg(f"{name} snapshot'ta ve betikte yok; ifade hata verir.", f"{name} is neither in the snapshot nor in the script; the statement fails.")
        if self.o.exists(name, self.r):
            self.report.warn("DOES_NOT_EXIST", msg(f"{name}, betikte daha önce düşürülen bir nesneyle birlikte gitmiş olabilir; o durumda ifade hata verir.",
                                                   f"{name} may have gone together with something the script dropped earlier; if so, the statement fails."))
        elif cut(name)[0] in self.o.unnamed_in:
            self.report.warn("DOES_NOT_EXIST", text + msg(" Ancak betik bu şemada adını PostgreSQL'in verdiği indeksler ya da sequence'ler oluşturuyor; biri bu ada sahip olabilir.",
                                                          " The script makes indexes or sequences in this schema that PostgreSQL names, though; one of them may have this name."))
        else:
            self.fails("DOES_NOT_EXIST", text)

    def _not_a_table(self, relation: Any, operation: str) -> None:
        name = self.r.relation(TableRef(relation.relname, relation.schemaname))[0]
        if (kind := self.kind(name)) in {"v", "m", "S", "i"}:
            tr, en = _KIND_NAMES[kind]
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {operation} hata verir.", f"{name} is {en}; {operation} fails."))

    def _functions_there(self, node: Any) -> None:
        """A function of that name; the argument types are not compared."""
        kind = enums.ObjectType.OBJECT_FUNCTION
        if isinstance(node, ast.DropStmt):
            objects = node.objects if node.removeType == kind else ()
        elif isinstance(node, ast.RenameStmt):
            objects = [node.object] if node.renameType == kind else ()
        else:
            objects = [node.func] if node.objtype == kind else ()
        volatility = self.r.snapshot.function_volatility
        for obj in objects:
            parts = [p.sval for p in obj.objname]
            if volatility is None or parts[-1] in self.o.functions_created or self.o.functions_changed:
                continue
            known = {k.rpartition("/")[0] for k in volatility}
            if not any(k == ".".join(parts) if len(parts) > 1 else k.partition(".")[2] == parts[0] for k in known):
                self.fails("DOES_NOT_EXIST", msg(f"{'.'.join(parts)} fonksiyonu snapshot'ta ve betikte yok; ifade hata verir.",
                                                 f"The function {'.'.join(parts)} is neither in the snapshot nor in the script; the statement fails."))

    def _function_exists(self, node: Any) -> None:
        """"To change the return type of a function, you must drop and recreate it", and without OR REPLACE there may be no
        function with the same argument types (https://www.postgresql.org/docs/18/sql-createfunction.html)."""
        *schema, name = [p.sval for p in node.funcname]
        full = f"{schema[0]}.{name}" if schema else self.r.new_name(TableRef(name))
        if name in self.o.other_functions_created or self.o.functions_changed:
            return
        there = {}          # argument types -> the last CREATE FUNCTION
        for text in (f.definition for f in self.r.snapshot.functions or [] if f"{f.schema}.{f.name}" == full):
            try:
                old = type_names.definition(parse_sql(text)[0].stmt, self.r)
            except (ParseError, IndexError):
                continue
            there[tuple(_inputs(old))] = old
        there |= {tuple(_inputs(old)): old for made, old in self.o.new_functions if made == full}
        for old in there.values():
            if _inputs(old) != _inputs(node) or (self.o.type_names and own_functions.signature(old, self.r, full) != own_functions.signature(node, self.r, full)):
                continue
            if not node.replace:
                self.exists(msg(f"Aynı argümanlarla {full} fonksiyonu", f"The function {full} with the same arguments"))
            elif not old.is_procedure and not node.is_procedure and old.returnType is not None and node.returnType is not None \
                    and _type_key(old.returnType) != _type_key(node.returnType):
                self.fails("RETURN_TYPE_CHANGE", msg(f"CREATE OR REPLACE, {full} fonksiyonunun dönüş tipini değiştiremez; ifade hata verir. Önce DROP FUNCTION gerekir.",
                                                     f"CREATE OR REPLACE cannot change the return type of {full}; the statement fails. DROP FUNCTION is needed first."))
            elif any(a.defexpr is not None and b.defexpr is None for a, b in zip(_input_parameters(old), _input_parameters(node))):
                self.fails("PARAMETER_DEFAULT_REMOVED", msg(f"CREATE OR REPLACE, {full} fonksiyonunun bir parametresinin DEFAULT'unu kaldıramaz; ifade hata verir. Önce DROP gerekir.",
                                                            f"CREATE OR REPLACE cannot remove the DEFAULT of a parameter of {full}; the statement fails. DROP is needed first."))
            elif any(a and a != b for a, b in zip(_input_names(old), _input_names(node))):
                self.fails("PARAMETER_NAME_CHANGE", msg(f"CREATE OR REPLACE, {full} fonksiyonunun parametre adını değiştiremez; ifade hata verir. Önce DROP FUNCTION gerekir.",
                                                        f"CREATE OR REPLACE cannot change the name of a parameter of {full}; the statement fails. DROP FUNCTION is needed first."))

    # ----------------------------------------------------------------- DROP

    def drop(self) -> None:
        ddl = self.ddl
        kind, cascade, if_exists = ddl.object_type, ddl.options["cascade"], ddl.options["if_exists"]
        if kind in {"TRIGGER", "RULE", "POLICY"}:
            for on, full in zip(ddl.options["on_table"], ddl.options["objects"]):
                self._drop_named(kind, self.r.relation(on)[0], cut(full)[2], if_exists)
            return
        if kind in _KINDS:
            for obj in ddl.options["objects"]:
                name = self.r.relation(obj)[0]
                found = self.kind(name)
                if found is not None and found not in _KINDS[kind]:
                    tr, en = _KIND_NAMES.get(found, ("başka bir nesne", "something else"))
                    self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {ddl.operation} hata verir.", f"{name} is {en}; {ddl.operation} fails."))
                elif kind in {"INDEX", "SEQUENCE", "VIEW", "MATERIALIZED VIEW"} and not if_exists:
                    self._not_there(name)
                own = self.o.owned.get(name)
                if kind == "SEQUENCE" and own is not None and own.identity and name not in self.o.unsure:
                    self.fails("DEPENDENTS_EXIST", msg(f"{name}, {own.table} tablosundaki bir identity kolonunun sequence'i; tek başına düşürülemez (CASCADE ile de), ifade hata verir.",
                                                       f"{name} is the sequence of an identity column of {own.table}; it cannot be dropped on its own, not even with CASCADE, the statement fails."))
        if kind in {"TYPE", "DOMAIN"}:
            for obj in ddl.options["objects"]:
                self._row_type(self.r.relation(obj)[0], ddl.operation)
        if kind in {"TYPE", "DOMAIN"} and not if_exists:
            for obj in ddl.options["objects"]:
                ref = TableRef.parse(obj)
                name = self.r.type_name(obj) if ref.schema else self.r.new_name(ref)
                if name in self.o.dropped_types:
                    self.fails("DOES_NOT_EXIST", msg(f"{name} tipi betiğin bu noktasında yok (düşürüldü ya da adı değişti); ifade hata verir.",
                                                     f"The type {name} is not there at this point of the script (dropped or renamed); the statement fails."))
        if kind == "TABLE" and not cascade:
            for obj in ddl.options["objects"]:
                self._referenced_partition("DROP TABLE", self.r.relation(obj)[0])
        if kind == "INDEX":
            self._drop_index()
        elif not cascade:
            self._dependents(ddl.operation, *drop_roots(self.stmt, self.r))

    def _row_type(self, name: str, operation: str) -> None:
        """Every table and view has a type of the same name, which only changes with it."""
        kind = self.kind(name)
        if kind in {"r", "p", "v", "m", "f"} and not any(f"{t.schema}.{t.name}" == name for t in self.r.snapshot.types):
            tr, en = _KIND_NAMES[kind]
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {operation} onun satır tipine uygulanamaz, ifade hata verir.",
                                                f"{name} is {en}; {operation} cannot be used on its row type, the statement fails."))

    def _captured(self, name: str) -> bool:
        """Whether a name that is not in the snapshot is really missing: its schema was read."""
        return cut(name)[0] in self.r.snapshot.schemas and not name.startswith("pg_temp.")

    def _dependents(self, operation: str, roots: list[Root], going: set[str]) -> None:
        ddl = self.ddl
        if ddl.object_type == "SCHEMA":
            for schema in ddl.options["objects"]:
                inside = sorted(n for n in {*self.r.relation_kinds, *self.o.created} if n.startswith(f"{schema}.") and self.taken(n))
                inside += [f"{t.schema}.{t.name}" for t in self.r.snapshot.types if t.schema == schema]
                inside += [f"{f.schema}.{f.name}()" for f in self.r.snapshot.functions or [] if f.schema == schema]
                if inside and not self._gone_since(inside):
                    more = "" if len(inside) < 6 else msg(f" ve {len(inside) - 5} nesne daha", f" and {len(inside) - 5} more")
                    self.fails("DEPENDENTS_EXIST",
                               msg(f"{schema} şeması boş değil ({', '.join(inside[:5])}{more}); CASCADE olmadan DROP SCHEMA hata verir.",
                                   f"Schema {schema} is not empty ({', '.join(inside[:5])}{more}); without CASCADE, DROP SCHEMA fails."))
            return
        self._report_dependents(operation, self._direct(roots, going))

    def _referenced_partition(self, operation: str, name: str) -> None:
        """A foreign key to a partitioned table also holds its partitions."""
        table = self.table(name)
        seen = {name}
        while table is not None and table.is_partition and table.parent and table.qualified not in self.o.detached and table.parent not in seen:
            seen.add(table.parent)
            table = self.table(table.parent)
            fks = [fk for fk in (self.r.foreign_keys_referencing(table) if table is not None else [])
                   if not self._constraint_gone(f"{fk.schema}.{fk.table}", fk.name)]
            if fks:
                listed = ", ".join(f"{fk.name} ({fk.schema}.{fk.table})" for fk in fks)
                self.fails("CONSTRAINT_REFERENCED",
                           msg(f"{name} bölümüne üst tablo üzerinden şu FK'ler başvuruyor: {listed}. {operation} hata verir; önce DETACH PARTITION yapın.",
                               f"These foreign keys reference the partition {name} through its parent: {listed}. {operation} fails; run DETACH PARTITION first."))
                return

    def _gone_since(self, inside: list[str]) -> bool:
        """Types and functions the script dropped are not followed by name: with only those left, say nothing."""
        return all(n not in self.r.relation_kinds and n not in self.o.created for n in inside) and bool(self.o.dropped_types)

    def _direct(self, roots: Iterable[Root], going: set[str] = frozenset()) -> list[Reached]:
        found: list[Reached] = []
        gone = {(root.kind, root.name) for root in roots}
        for root in roots:
            found += [r for r in self.o.direct(root) if r.dependency.relation not in going
                      and (r.dependency.kind, r.dependency.name) not in gone]
        return found

    def _report_dependents(self, what: str, found: list[Reached]) -> None:
        if not found:
            return
        sure = [r for r in found if r.sure]
        if sure:
            self.fails("DEPENDENTS_EXIST",
                       msg(f"Buna bağlı nesneler var: {names(sure)}. CASCADE olmadan {what} hata verir.",
                           f"Other objects depend on it: {names(sure)}. Without CASCADE, {what} fails."))
        else:
            self.report.warn("DEPENDENTS_MAY_EXIST",
                             msg(f"Betiğin oluşturduğu nesneler buna bağlı olabilir: {names(found)}. Öyleyse CASCADE olmadan {what} hata verir.",
                                 f"Objects the script created may depend on it: {names(found)}. If so, {what} fails without CASCADE."))

    def _drop_index(self) -> None:
        for obj in self.ddl.options["objects"]:
            full = self.r.relation(obj)[0]
            own = self.o.owned.get(full)
            if own is not None and own.constraint and full in self.o.created:
                self.fails("INDEX_REQUIRED",
                           msg(f"{full} indeksini {own.table} tablosunun {own.constraint} kısıtı kullanıyor; DROP INDEX hata verir. "
                               f"Yerine: ALTER TABLE ... DROP CONSTRAINT {own.constraint}.",
                               f"The constraint {own.constraint} on {own.table} uses the index {full}; DROP INDEX fails. "
                               f"Use ALTER TABLE ... DROP CONSTRAINT {own.constraint} instead."))
            elif own is not None and own.inherited and full in self.o.created and full not in self.o.unsure:
                self.fails("INDEX_REQUIRED",
                           msg(f"{full}, üst tablodaki indeksin bir bölümüdür; DROP INDEX hata verir. Üst indeksi düşürün.",
                               f"{full} is a partition of the index on the parent table; DROP INDEX fails. Drop the parent index."))
            found = self.r.index(obj)
            if found is None or full in self.o.created or not self.taken(f"{found[0].schema}.{found[1].name}"):
                if (was := self.r.renamed_index(full)) is not None and not (own is not None and (own.constraint or own.inherited)):
                    self._index_referenced(*was, full)
                continue
            table, index = found
            name = f"{table.schema}.{index.name}"
            if index.constraint and not self._constraint_gone(table.qualified, index.constraint):
                self.fails("INDEX_REQUIRED",
                           msg(f"{name} indeksini {table.qualified} tablosunun {index.constraint} kısıtı kullanıyor; DROP INDEX hata verir. "
                               f"Yerine: ALTER TABLE ... DROP CONSTRAINT {index.constraint}.",
                               f"The constraint {index.constraint} on {table.qualified} uses the index {name}; DROP INDEX fails. "
                               f"Use ALTER TABLE ... DROP CONSTRAINT {index.constraint} instead."))
            elif index.is_inherited and table.qualified not in self.o.detached:
                self.fails("INDEX_REQUIRED",
                           msg(f"{name}, üst tablodaki indeksin bir bölümüdür; DROP INDEX hata verir. Üst indeksi düşürün.",
                               f"{name} is a partition of the index on the parent table; DROP INDEX fails. Drop the parent index."))
            else:
                self._index_referenced(table, index, name)

    def _index_referenced(self, table: Table, index: Any, name: str) -> None:
        if self.ddl.options["cascade"] or not index.is_unique:
            return
        fks = [fk for fk in self.r.foreign_keys_referencing(table) if set(fk.ref_columns) == {c for c in index.key_columns or [] if c}
               and not self._constraint_gone(f"{fk.schema}.{fk.table}", fk.name)]
        others = [ix for ix in table.indexes if ix is not index and ix.is_unique and not ix.is_partial
                  and set(ix.key_columns or []) == set(index.key_columns or [])]
        sure = [fk for fk in fks if (fk.ref_index == index.name if fk.ref_index is not None else not others)]
        maybe, fks = [fk for fk in fks if fk.ref_index is None and others], sure
        if maybe and not sure:
            self.report.warn("CONSTRAINT_MAY_BE_REFERENCED",
                             msg(f"{name} indeksine şu FK'ler dayanıyor olabilir: {', '.join(fk.name for fk in maybe)}. Öyleyse CASCADE olmadan DROP INDEX hata "
                                 "verir. Aynı kolonlarda başka bir unique indeks de var ve bu snapshot hangisi olduğunu söylemiyor.",
                                 f"These foreign keys may depend on the index {name}: {', '.join(fk.name for fk in maybe)}. If so, DROP INDEX fails without "
                                 "CASCADE. There is another unique index on the same columns, and this snapshot does not say which one it is."))
        if fks:
            self.fails("INDEX_REQUIRED",
                       msg(f"{name} indeksine FK'ler dayanıyor: {', '.join(fk.name for fk in fks)}. CASCADE olmadan DROP INDEX hata verir.",
                           f"Foreign keys depend on the index {name}: {', '.join(fk.name for fk in fks)}. Without CASCADE, DROP INDEX fails."))

    def _drop_named(self, kind: str, table: str, name: str, if_exists: bool) -> None:
        found = self.table(table)
        if found is None or if_exists or kind == "POLICY" or found.definitions_incomplete:
            return          # the snapshot has no list of all policies
        there = {t.name for t in found.triggers} if kind == "TRIGGER" else {r.name for r in found.rules}
        if not self.o.has_named(kind, table, name, there):
            self.missing(f"{name} {'trigger' if kind == 'TRIGGER' else 'rule'}", table)
        elif kind == "TRIGGER" and found.is_partition and table not in self.o.detached and found.parent and any(
                t.name == name for t in getattr(self.r.table(found.parent), "triggers", ())):
            self.fails("INHERITED", msg(f"{name} trigger'ı {found.parent} tablosundan geliyor; bölümden düşürülemez.",
                                        f"The trigger {name} comes from {found.parent}; it cannot be dropped from the partition."))

    # ----------------------------------------------------------------- CREATE

    def creates_relation(self) -> None:
        from preflight.analyzers.dependents import _created_relations

        op = self.ddl.operation if self.ddl is not None else "SELECT INTO"
        options = self.ddl.options if self.ddl is not None else {}
        if is_temporary(self.stmt):
            return
        for ref in _created_relations(self.stmt):
            name = self.r.new_name(ref)
            if self.taken(name):
                if op == "CREATE OR REPLACE VIEW":
                    if self.kind(name) not in (None, "v"):
                        self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir view değil; CREATE OR REPLACE VIEW hata verir.",
                                                            f"{name} is not a view; CREATE OR REPLACE VIEW fails."))
                elif not options.get("if_not_exists"):
                    self.exists(name)
            elif op != "CREATE SEQUENCE" and any(f"{t.schema}.{t.name}" == name for t in self.r.snapshot.types) and name not in self.o.dropped_types:
                self.exists(msg(f"{name} tipi", f"The type {name}"))

    def creates_type(self) -> None:
        ref = TableRef.parse(self.ddl.object_name)
        name = self.r.new_name(ref)
        if name in self.o.dropped_types:
            return
        if any(f"{t.schema}.{t.name}" == name for t in self.r.snapshot.types) or name in self.o.created_types or (
                self.taken(name) and self.kind(name) in {"r", "p", "v", "m", "f"}):
            self.exists(name)

    def creates_index(self) -> None:
        o, name = self.ddl.options, self.r.relation(self.ddl.target_table)[0]
        kind = self.kind(name)
        if kind in {"v", "f", "S", "i"}:
            tr, en = _KIND_NAMES[kind]
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; üzerinde indeks oluşturulamaz.", f"{name} is {en}; it cannot have an index."))
            return
        index = f"{cut(name)[0]}.{self.ddl.object_name}" if self.ddl.object_name else None
        if index is not None and self.taken(index):
            if not o.get("if_not_exists"):
                self.exists(index)
            return
        node = parse_sql(self.stmt.sql)[0].stmt
        self._columns_exist(name, functions.column_refs([node.whereClause, *(e.expr for e in node.indexParams or ())])
                            | {e.name for e in (*(node.indexParams or ()), *(node.indexIncludingParams or ())) if e.name})
        columns = self.columns(name)
        types = self.o.types_of(self.r.table(name), name)
        typed = [(x, types.get(x)) for x in columns] if columns is not None else None
        lost = refused_queries.table_expressions(self, name, typed, [e.expr for e in node.indexParams or ()], msg("indeks ifadesi", "an index expression"))
        lost += refused_queries.table_expressions(self, name, typed, [node.whereClause], msg("indeksin WHERE'i", "the WHERE of an index"), condition=True)
        self._immutable([e.expr for e in node.indexParams or () if e.expr is not None], node.whereClause, extra=lost)
        refused_index.create_index(self, node, name, typed)
        if o["unique"]:
            self._covers_partition_key(name, [c for c in o["columns"]], "UNIQUE INDEX")

    def _immutable(self, expressions: list[Any], predicate: Any, column: str | None = None, extra: Iterable[str] = (), partition: bool = False) -> None:
        """``column``: the generated column (or ``partition`` key) the expression is for; without it, an index. ``extra``: what
        refused_queries.py found.
        "All functions and operators used in an index definition must be “immutable”"
        (https://www.postgresql.org/docs/18/sql-createindex.html)."""
        found: list[str] = []

        def walk(n: Any) -> None:
            if isinstance(n, ast.FuncCall):
                parts = [p.sval for p in n.funcname]
                schema, name = (parts[-2] if len(parts) > 1 else None), parts[-1]
                if (name in _NEVER_IMMUTABLE or (name, len(n.args or ())) in _NOT_IMMUTABLE_WITH) and schema in (None, "pg_catalog"):
                    found.append(name)
                elif name not in self.a.redefined:
                    same = [f for f in self.r.snapshot.functions or [] if f.name == name and schema in (None, f.schema)]
                    if same and all(functions.declared_volatility(f.definition) != "i" for f in same):
                        found.append(name)
            if isinstance(n, ast.SQLValueFunction):
                found.append(msg("oturuma bağlı bir değer (CURRENT_...)", "a session value (CURRENT_...)"))
            if isinstance(n, (list, tuple)):
                for x in n:
                    walk(x)
            elif isinstance(n, ast.Node):
                for attr in n:
                    walk(getattr(n, attr))

        walk([*expressions, predicate])
        found += extra
        if found and partition:
            self.fails("NOT_IMMUTABLE", msg(f"{column} IMMUTABLE olmayan bir şey kullanıyor ({', '.join(dict.fromkeys(found))}); ifade hata verir.",
                                            f"The {column} uses something that is not IMMUTABLE ({', '.join(dict.fromkeys(found))}); the statement fails."))
        elif found and column is not None:
            self.fails("NOT_IMMUTABLE", msg(f"Üretilen kolon {column}, IMMUTABLE olmayan fonksiyon kullanıyor ({', '.join(dict.fromkeys(found))}); ifade hata verir.",
                                            f"The generated column {column} uses functions that are not IMMUTABLE ({', '.join(dict.fromkeys(found))}); the statement fails."))
        elif found:
            self.fails("NOT_IMMUTABLE", msg(f"İndeks IMMUTABLE olmayan fonksiyon kullanıyor ({', '.join(dict.fromkeys(found))}); CREATE INDEX hata verir.",
                                            f"The index uses functions that are not IMMUTABLE ({', '.join(dict.fromkeys(found))}); CREATE INDEX fails."))

    def _columns_exist(self, table: str, wanted: Iterable[str], extra: Iterable[str] = ()) -> bool:
        have = self.columns(table)
        if have is None:
            return True
        lost = sorted({c for c in wanted if c} - {*have, *extra} - _SYSTEM_COLUMNS - {cut(table)[2]})
        if lost:
            self.missing(msg(f"{', '.join(lost)} kolonu", f"column {', '.join(lost)}"), table)
        return not lost

    def _covers_partition_key(self, name: str, columns: list[str], what: str) -> None:
        table = self.table(name)
        if name in self.o.created and (own := self.o.partition_keys.get(name)):
            self._covers(name, own, columns, what)
        if table is None or table.kind != "p":
            return
        for t in [table, *(d for d in self.r.descendants(table) if d.kind == "p" and d.qualified not in self.o.detached)]:
            if self._covers(t.qualified, t.partition_key, columns, what):
                return

    def _covers(self, name: str, partition_key: str | None, columns: list[str], what: str) -> bool:
        """Whether a missing column was reported."""
        key = _key_columns(partition_key)
        if key is None:
            return False
        plain, expressions = key
        if expressions or not plain <= set(columns):
            why = msg("bölümleme anahtarı bir ifade içeriyor", "the partition key has an expression") if expressions else msg(
                f"bölümleme kolonları eksik: {', '.join(sorted(plain - set(columns)))}", f"it lacks the partition columns {', '.join(sorted(plain - set(columns)))}")
            self.fails("PARTITION_KEY_NOT_COVERED",
                       msg(f"{name} üzerindeki {what} tüm bölümleme kolonlarını içermek zorunda; {why}. İfade hata verir.",
                           f"The {what} on {name} must include every partition column; {why}. The statement fails."))
            return True
        return False

    def replaces_view(self) -> None:
        """"CREATE OR REPLACE VIEW … must generate the same columns that were generated by the existing view query (that is,
        the same column names in the same order and with the same data types)"; new ones may only be added at the end
        (https://www.postgresql.org/docs/18/sql-createview.html)."""
        name = self.r.new_name(TableRef.parse(self.ddl.object_name))
        if self.kind(name) != "v" or name in self.a.views_in_script - {name}:
            return
        view = next((v for v in self.r.snapshot.views if f"{v.schema}.{v.name}" == name), None) if name not in self.o.columns else None
        if view is None:
            old = self.o.columns.get(name)          # as the script left it
        elif view.definition is None:
            return
        else:
            try:
                old = _output_names(parse_sql(view.definition)[0].stmt)
            except (ParseError, IndexError):
                return
        node = parse_sql(self.stmt.sql)[0].stmt
        new = [a.sval for a in node.aliases] if node.aliases else _output_names(node.query) or [n for n, _ in refused_queries.output(node, self.r) or [(None, None)]]
        new = None if new is None or None in new else new
        if old is None or new is None:
            return
        if new[:len(old)] == old:
            if view is not None:
                self._view_types(name, view, node)
            return
        at = next(i for i, c in enumerate(old) if i >= len(new) or new[i] != c)
        what = msg(f"{old[at]} kolonu kayboluyor", f"the column {old[at]} goes away") if old[at] not in new else msg(
            f"{old[at]} kolonunun yeri değişiyor", f"the column {old[at]} moves")
        self.fails("VIEW_COLUMNS_CHANGE",
                   msg(f"CREATE OR REPLACE VIEW {name}: {what}. PostgreSQL yalnızca sona kolon eklemeye izin verir; ifade hata verir. "
                       "DROP VIEW ve CREATE VIEW kullanın.",
                       f"CREATE OR REPLACE VIEW {name}: {what}. PostgreSQL only allows adding columns at the end; the statement fails. "
                       "Use DROP VIEW and CREATE VIEW."))

    def _view_types(self, name: str, view: Any, node: Any) -> None:
        for (column, old), (_, new) in zip(view.columns or (), refused_queries.output(node, self.r) or ()):
            one, other = catalog.type_of(old, self.r), catalog.type_of(new, self.r)
            if one is not None and other is not None and one != other:
                self.fails("VIEW_COLUMNS_CHANGE",
                           msg(f"CREATE OR REPLACE VIEW {name}: {column} kolonunun tipi değişiyor ({old}, yenisi {new}). PostgreSQL buna izin vermez; ifade hata verir. "
                               "DROP VIEW ve CREATE VIEW kullanın.",
                               f"CREATE OR REPLACE VIEW {name}: the type of the column {column} changes (from {old} to {new}). PostgreSQL does not allow it; the statement fails. "
                               "Use DROP VIEW and CREATE VIEW."))
                return

    def creates_trigger(self) -> None:
        node = parse_sql(self.stmt.sql)[0].stmt
        if not isinstance(node, ast.CreateTrigStmt):
            return
        name = self.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        row, instead, truncate = node.row, node.timing == 64, bool(node.events & 32)      # TRIGGER_TYPE_INSTEAD, TRIGGER_TYPE_TRUNCATE
        if truncate and row:
            self.fails("WRONG_OBJECT_KIND", msg("TRUNCATE trigger'ı FOR EACH ROW olamaz; ifade hata verir.", "A TRUNCATE trigger cannot be FOR EACH ROW; the statement fails."))
        if (kind := self.kind(name)) in {"m", "S", "i"}:
            tr, en = _KIND_NAMES[kind]
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; trigger'ı olamaz.", f"{name} is {en}; it cannot have triggers."))
        if kind == "v":
            view = next((v for v in self.r.snapshot.views if v.qualified == name), None)
            if view is not None and not node.replace and self.o.has_named("TRIGGER", name, node.trigname, {t.name for t in view.triggers or ()}):
                self.exists(msg(f"{name} üzerinde {node.trigname} trigger'ı", f"The trigger {node.trigname} on {name}"))
            if not instead and (row or truncate):
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir view; satır düzeyinde BEFORE/AFTER ya da TRUNCATE trigger'ı olamaz.",
                                                    f"{name} is a view; it cannot have a row-level BEFORE or AFTER trigger, or a TRUNCATE trigger."))
            if instead and (not row or node.columns or node.whenClause is not None):
                self.fails("WRONG_OBJECT_KIND", msg("INSTEAD OF trigger FOR EACH ROW olmalıdır; kolon listesi ve WHEN koşulu alamaz. İfade hata verir.",
                                                    "An INSTEAD OF trigger has to be FOR EACH ROW, without a column list or a WHEN condition; the statement fails."))
        found = self.table(name)
        if found is None:
            if instead and kind in {"r", "p"}:
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir tablo; INSTEAD OF trigger yalnızca view'larda olur.",
                                                    f"{name} is a table; only views can have INSTEAD OF triggers."))
            return
        if not node.replace and self.o.has_named("TRIGGER", name, node.trigname, {t.name for t in found.triggers}):
            self.exists(msg(f"{name} üzerinde {node.trigname} trigger'ı", f"The trigger {node.trigname} on {name}"))
        if instead and found.kind in "rp":
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir tablo; INSTEAD OF trigger yalnızca view'larda olur.",
                                                f"{name} is a table; only views can have INSTEAD OF triggers."))
        self._columns_exist(name, [c.sval for c in node.columns or ()])

    # ----------------------------------------------------------------- ALTER

    def rename(self) -> None:
        ddl, o = self.ddl, self.ddl.options
        if ddl.target_table is None:
            return
        name = self.r.relation(ddl.target_table)[0]
        new, kind = o["new_name"], ddl.object_type
        if kind == "COLUMN":
            have = self.columns(name)
            if have is not None and self._columns_exist(name, [o["subname"]]) and new in have:
                self.exists(f"{name}.{new}")
            self._inherited_column(name, o["subname"], msg("yeniden adlandırılamaz", "cannot be renamed"))
            self._typed_table(name, "RENAME COLUMN")
            if not ddl.target_table.only:
                for child in self._children(name):
                    if new in (self.columns(child) or []) and new not in (have or [new]):
                        self.exists(f"{child}.{new}")
            if ddl.target_table.only and self._children(name):
                self._only(name)
        elif kind == "TABCONSTRAINT":
            if self._constraint_exists(name, o["subname"]):
                schema = cut(name)[0]
                if (known := self.o.table_constraints.get(name, {}).get(o["subname"])) is not None and known.inherited:
                    self._from_parent(name, o["subname"], msg("yeniden adlandırılamaz", "cannot be renamed"))
                elif own_names.with_constraint(self.o, name, o["subname"]) and self.taken(f"{schema}.{new}"):
                    self.exists(f"{schema}.{new}")          # its index gets the name too
                elif new in self._constraint_names(name):
                    self.exists(msg(f"{name} üzerinde {new} kısıtı", f"The constraint {new} on {name}"))
        elif kind in _KINDS:
            found = self.kind(name)
            # ALTER TABLE and ALTER INDEX rename any relation (RenameRelation in src/backend/commands/tablecmds.c; measured)
            if found is not None and found not in _KINDS[kind] and kind not in {"TABLE", "INDEX"}:
                tr, en = _KIND_NAMES.get(found, ("başka bir nesne", "something else"))
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {ddl.operation} hata verir.", f"{name} is {en}; {ddl.operation} fails."))
            if kind in {"INDEX", "SEQUENCE", "VIEW", "MATERIALIZED VIEW"} and not o.get("if_exists"):
                self._not_there(name)
            if self.taken(to := f"{cut(name)[0]}.{new}"):       # also its own name
                self.exists(to)
        elif kind == "TRIGGER" and (found := self.table(name)) is not None and not self.o.has_named(
                "TRIGGER", name, o["subname"], {t.name for t in found.triggers}):
            self.missing(f"{o['subname']} trigger", name)

    def alter(self, work: Work) -> None:
        ddl = self.ddl
        name = self.r.relation(ddl.target_table)[0]
        subs, kind = ddl.subcommands, self.kind(name)
        if kind in {"v", "m", "S", "i"}:
            other = _NOT_A_VIEW if kind == "v" else {"AT_ColumnDefault"} if kind in "mi" else {"AT_ColumnDefault", *_NOT_A_VIEW} - {"AT_SetOptions", "AT_ResetOptions"}
            wrong = [s.action for s in subs if s.raw_type in (_TABLES_ONLY - ({"AT_SetLogged", "AT_SetUnLogged"} if kind == "S" else set())) or s.raw_type in other]
            if wrong:
                tr, en = _KIND_NAMES[kind]
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {wrong[0]} hata verir.", f"{name} is {en}; {wrong[0]} fails."))
            return
        if kind == "f":
            self._foreign_table(name, subs)
        have = self.columns(name)
        dropped = {s.target for s in subs if s.raw_type == "AT_DropColumn"}
        added = [s.target for s in subs if s.raw_type == "AT_AddColumn"]
        only = ddl.target_table.only
        # a type changes before a default is set, whatever the order (AT_PASS_ALTER_TYPE in src/backend/commands/tablecmds.c; measured)
        types = self.o.types_of(self.table(name), name) | {s.target: s.details.get("type") for s in subs if s.raw_type == "AT_AlterColumnType"}
        rewritten = False
        for sub in subs:
            raw, d, column = sub.raw_type, sub.details, sub.target
            if raw in {"AT_AddColumn", "AT_DropColumn", "AT_AlterColumnType"}:
                self._typed_table(name, sub.action)
            if raw == "AT_DropColumn":
                if have is not None and column not in have:
                    if not d.get("if_exists"):
                        self._columns_exist(name, [column])
                    continue
                self._drop_column(name, column, bool(d.get("cascade")), only)
            elif raw == "AT_AddColumn":
                if d.get("default"):
                    refused_queries.default(self, f"{name}.{column}", d.get("type"), _expression(d["default"]), stored_now=True)
                if not d.get("if_exists"):
                    self._add_column(name, column, have, dropped, added, only)
                self._differs_in_child(name, column, d.get("type"))
                nothing = d.get("if_exists") and column in (have or ()) and column not in dropped
                rewritten = rewritten or (not nothing and (work is Work.REWRITE or self._new_value(d)))
                if d.get("references"):
                    self.foreign_key(d["references"], d.get("referenced_columns") or [], [d.get("type")], name)
                if "PRIMARY" in d["constraints"]:
                    self._second_primary_key(name, subs)
            elif raw == "AT_AlterColumnType":
                if have is not None and column in dropped or not self._columns_exist(name, [column]):
                    continue
                self._change_type(name, column, sub, only)
            elif raw in _NAMES_COLUMN:
                if raw == "AT_ColumnDefault" and d.get("default"):
                    refused_queries.default(self, f"{name}.{column}", types.get(column), _expression(d["default"]), stored_now=False)
                if self._columns_exist(name, [column] if not str(column).isdigit() else [], added):
                    self._column_state(name, column, sub, subs, only)
            elif raw == "AT_AddConstraint":
                self._add_constraint(name, sub, added, subs, only)
            elif raw in {"AT_DropConstraint", "AT_ValidateConstraint", "AT_AlterConstraint"}:
                constraint = d.get("constraint") or column
                if raw == "AT_ValidateConstraint" and (known := self.o.table_constraints.get(name, {}).get(constraint)) is not None and not known.enforced:
                    self.fails("COLUMN_STATE", msg(f"{name} üzerindeki {constraint} kısıtı NOT ENFORCED; doğrulanamaz, ifade hata verir.",
                                                   f"The constraint {constraint} on {name} is NOT ENFORCED; it cannot be validated, the statement fails."))
                if not d.get("if_exists") and self._constraint_exists(name, constraint) and raw == "AT_DropConstraint":
                    self._inherited_constraint(name, constraint)
                    self._not_null_needed(name, constraint, subs)
            elif raw in {"AT_SetUnLogged", "AT_SetLogged"}:
                self._persistence(name, raw == "AT_SetLogged")
            elif raw == "AT_ClusterOn":
                self._own_index(name, column)
            elif raw == "AT_ReplicaIdentity":
                self._replica_identity(name, d.get("definition") or "")
            elif raw in {"AT_EnableRule", "AT_DisableRule", "AT_EnableAlwaysRule", "AT_EnableReplicaRule"} and column:
                found = self.table(name)
                if found is not None and not found.definitions_incomplete and not self.o.has_named("RULE", name, column, {r.name for r in found.rules}):
                    self.missing(f"{column} rule", name)
            elif raw in {"AT_AttachPartition", "AT_DetachPartition", "AT_AddInherit", "AT_DropInherit"}:
                if raw == "AT_AttachPartition" and d.get("bound"):
                    bound = parse_sql(f"CREATE TABLE x PARTITION OF y {d['bound']}")[0].stmt.partbound
                    refused_bounds.check(self, self.r.relation(column)[0], name, bound)
                self._parentage(name, raw, column if "Partition" in raw else d.get("parent"))
            elif raw in {"AT_EnableTrig", "AT_DisableTrig", "AT_EnableAlwaysTrig", "AT_EnableReplicaTrig"} and column:
                found = self.table(name)
                if found is not None and not self.o.has_named("TRIGGER", name, column, {t.name for t in found.triggers}):
                    self.missing(f"{column} trigger", name)
        if rewritten:
            self._row_type_used(name)

    def _foreign_table(self, name: str, subs: list[Any]) -> None:
        """https://www.postgresql.org/docs/18/sql-alterforeigntable.html; ALTER TABLE takes the same."""
        for s in subs:
            keys = [_KEYS[k] for k in (*s.details.get("constraints", ()), s.details.get("constraint_type")) if k in _KEYS]
            if s.raw_type in _NOT_FOREIGN or (s.raw_type == "AT_AlterColumnType" and s.details.get("using")):
                action = f"{s.action} ... USING" if s.raw_type == "AT_AlterColumnType" else s.action
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} bir foreign table; {action} hata verir.", f"{name} is a foreign table; {action} fails."))
            elif keys:
                self.fails("NOT_SUPPORTED", msg(f"Yabancı tabloda ({name}) {keys[0]} olamaz; ifade hata verir.",
                                                f"The foreign table {name} cannot have a {keys[0]}; the statement fails."))

    def _typed_table(self, name: str, action: str) -> None:
        """A table made with CREATE TABLE ... OF type: its columns are those of the type."""
        of = next((e.on for e in self.o.edges if (e.kind, e.relation, e.on_kind) == ("table", name, "type")), None)
        if of is not None and name not in self.o.created and name not in self.o.detached:
            self.fails("TYPED_TABLE", msg(f"{name}, {of} tipinden oluşturulmuş bir tablo; {action} hata verir. ALTER TYPE {of} ... CASCADE kullanın.",
                                          f"{name} is a table of the type {of}; {action} fails. Use ALTER TYPE {of} ... CASCADE."))

    def _differs_in_child(self, name: str, column: str, type_name: str | None) -> None:
        """A child that has the column already keeps it, if the type is the same."""
        for child in self._children(name):
            old = self.o.types_of(self.table(child), child).get(column)
            if refused_ddl.differ(self, old, type_name):
                self.fails("ALREADY_EXISTS", msg(f"Alt tablo {child} üzerinde {column} kolonu zaten var ve tipi farklı ({old}); ifade hata verir.",
                                                 f"The child table {child} already has the column {column} with another type ({old}); the statement fails."))

    def _not_null_needed(self, name: str, constraint: str, subs: list[Any]) -> None:
        found = self.o.table_constraints.get(name, {}).get(constraint)
        if found is None or found.kind != "n" or len(found.columns) != 1:
            return
        column = next(iter(found.columns))
        drops = {s.target for s in subs if s.raw_type in {"AT_DropConstraint", "AT_DropColumn", "AT_DropIdentity"}}
        key, identity = own_names.primary_key(self.o, name), bool((self.o.state_of(self.r, name, column) or (None, None))[1])
        if column not in drops and (identity or (key is not None and column in key.primary and key.constraint not in drops)):
            why = msg("identity kolonu", "is an identity column") if identity else msg("primary key'in parçası", "is in the primary key")
            self.fails("COLUMN_STATE", msg(f"{name}.{column} {why}; NOT NULL kısıtı düşürülemez, ifade hata verir.",
                                           f"{name}.{column} {why}; its NOT NULL constraint cannot be dropped, the statement fails."))

    def _parentage(self, name: str, raw: str, other: str | None) -> None:
        """ATTACH / DETACH PARTITION and INHERIT / NO INHERIT against who the parent is now."""
        if not other or self.o.opaque:
            return
        other = self.r.relation(other)[0]
        child, parent = (other, name) if "Partition" in raw else (name, other)
        if "Partition" in raw and self.kind(name) not in {"p", None}:
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} bölümlenmiş bir tablo değil; ifade hata verir.", f"{name} is not a partitioned table; the statement fails."))
            return
        if "Partition" in raw and self.kind(child) is not None:
            now = self.o.partition_of.get(child)
            if raw == "AT_AttachPartition" and now is not None:
                self.fails("ALREADY_EXISTS", msg(f"{child} zaten {now} tablosunun bölümü; ifade hata verir.", f"{child} is already a partition of {now}; the statement fails."))
                return
            if raw != "AT_AttachPartition":
                if now != parent:
                    self.fails("NOT_A_CHILD", msg(f"{child}, {parent} tablosunun bölümü değil; ifade hata verir.", f"{child} is not a partition of {parent}; the statement fails."))
                return
        table, above = self.table(child), self.table(parent)
        if raw == "AT_AddInherit" and (child == parent or parent in self._children(child)):
            self.fails("NOT_ALLOWED_HERE", msg(f"{parent} zaten {child} tablosunun altında; miras döngü oluşturamaz, ifade hata verir.",
                                               f"{parent} is already below {child}; inheritance cannot be circular, the statement fails."))
            return
        if raw == "AT_AddInherit" and (why := self._not_a_parent(parent) or self._not_a_child(child)):
            self.fails("WRONG_OBJECT_KIND", why)
            return
        linked = constraint_names.parents_of(self.o, child)
        if raw == "AT_DropInherit" and child in self.o.partition_of:
            self.fails("WRONG_OBJECT_KIND", msg(f"{child} bir bölüm; NO INHERIT yerine DETACH PARTITION gerekir, ifade hata verir.",
                                                f"{child} is a partition; it needs DETACH PARTITION instead of NO INHERIT, the statement fails."))
            return
        if raw == "AT_AddInherit" and parent in linked:
            self.fails("ALREADY_EXISTS", msg(f"{child} zaten {parent} tablosunun alt tablosu; ifade hata verir.", f"{child} is already a child of {parent}; the statement fails."))
            return
        if raw == "AT_DropInherit" and parent not in linked and (child in self.o.created or (self.o.known and child in self.o.detached)):
            self.fails("NOT_A_CHILD", msg(f"{child}, {parent} tablosunun alt tablosu değil; ifade hata verir.", f"{child} is not a child of {parent}; the statement fails."))
            return
        if child in self.o.created | self.o.detached and raw in {"AT_AttachPartition", "AT_AddInherit"}:
            self._same_columns(child, parent, "Partition" in raw)
        if raw == "AT_AddInherit" and table is not None and above is None and child not in self.o.detached:
            self._same_columns(child, parent, False)
        if table is None or above is None or child in self.o.detached:
            return
        under = table.parent == parent if "Partition" in raw else child in (above.inheritance_children or [])
        if raw in {"AT_DetachPartition", "AT_DropInherit"}:
            if not under and (table.parent is not None or "Partition" in raw or above.inheritance_children is not None):
                self.fails("NOT_A_CHILD", msg(f"{child}, {parent} tablosunun bölümü ya da alt tablosu değil; ifade hata verir.",
                                              f"{child} is not a partition or child of {parent}; the statement fails."))
            return
        if under or (table.is_partition and "Partition" in raw):
            self.fails("ALREADY_EXISTS", msg(f"{child} zaten {table.parent if table.is_partition else parent} tablosunun bölümü ya da alt tablosu; ifade hata verir.",
                                             f"{child} is already a partition or child of {table.parent if table.is_partition else parent}; the statement fails."))
            return
        self._same_columns(child, parent, "Partition" in raw)

    def _not_a_parent(self, name: str) -> str | None:
        table = self.table(name)
        if self.kind(name) == "p":
            return msg(f"{name} bölümlenmiş bir tablo; ondan INHERIT yapılamaz, ifade hata verir.", f"{name} is a partitioned table; a table cannot inherit from it, the statement fails.")
        if name in self.o.bounds or (table is not None and table.is_partition and name not in self.o.detached):
            return msg(f"{name} bir bölüm; ondan INHERIT yapılamaz, ifade hata verir.", f"{name} is a partition; a table cannot inherit from it, the statement fails.")
        return None

    def _not_a_child(self, name: str) -> str | None:
        table = self.table(name)
        if self.kind(name) == "p":
            return msg(f"{name} bölümlenmiş bir tablo; başka bir tablodan INHERIT yapamaz, ifade hata verir.", f"{name} is a partitioned table; it cannot inherit from another table, the statement fails.")
        if name in self.o.bounds or (table is not None and table.is_partition and name not in self.o.detached):
            return msg(f"{name} bir bölüm; başka bir tablodan INHERIT yapamaz, ifade hata verir.", f"{name} is a partition; it cannot inherit from another table, the statement fails.")
        return None

    def _same_columns(self, child: str, parent: str, partition: bool) -> None:
        have, need = self.columns(child), self.columns(parent)
        if have is None or need is None:
            return
        lost, extra = [c for c in need if c not in have], [c for c in have if c not in need] if partition else []
        if lost or extra:
            listed = ", ".join([*lost, *extra])
            self.fails("COLUMNS_DIFFER", msg(f"{child} ile {parent} tablolarının kolonları farklı ({listed}); ifade hata verir.",
                                             f"{child} and {parent} have different columns ({listed}); the statement fails."))
            return
        ours, theirs = (self.o.types_of(self.r.table(t), t) for t in (child, parent))
        for column in need:
            if refused_ddl.differ(self, ours.get(column), theirs.get(column)):
                self.fails("COLUMNS_DIFFER", msg(f"{column} kolonunun tipi {child} üzerinde {ours[column]}, {parent} üzerinde {theirs[column]}; ifade hata verir.",
                                                 f"The column {column} is {ours[column]} in {child} and {theirs[column]} in {parent}; the statement fails."))
                return
        for column in need:
            mine, given = (self.o.state_of(self.r, t, column) for t in (child, parent))
            if mine is None or given is None:
                continue
            if partition and mine[1]:
                self.fails("COLUMNS_DIFFER", msg(f"{child}.{column} bir identity kolonu; identity kolonu olan bir tablo bölüm yapılamaz, ifade hata verir.",
                                                 f"{child}.{column} is an identity column; a table with one cannot become a partition, the statement fails."))
                return
            if (mine[0] or "") != (given[0] or ""):
                tr, en = (("üretilen bir kolon", "a generated column") if given[0] else ("düz bir kolon", "a plain column")) if not (mine[0] and given[0]) else (
                    ("STORED", "STORED") if given[0] == "s" else ("VIRTUAL", "VIRTUAL"))
                self.fails("COLUMNS_DIFFER", msg(f"{parent}.{column} {tr}, {child}.{column} değil; ifade hata verir.", f"{parent}.{column} is {en} and {child}.{column} is not; the statement fails."))
                return
        refused_ddl.same_not_null(self, child, parent, need)
        self._parent_checks(child, parent)

    def _parent_checks(self, child: str, parent: str) -> None:
        """The child has to have the parent's CHECK constraints, with the same names and conditions."""
        if constraint_names.known(self.o, child) and constraint_names.known(self.o, parent):
            have = self.o.table_constraints[child]
            needed = {n: c for n, c in self.o.table_constraints[parent].items() if c.kind == "c" and not c.no_inherit}
            lost = sorted(n for n in needed if n not in have or have[n].kind != "c")
            if lost:
                self.fails("COLUMNS_DIFFER", msg(f"{child} üzerinde {parent} tablosunun {', '.join(lost)} CHECK kısıtı yok; ifade hata verir.",
                                                 f"{child} does not have the CHECK constraint {', '.join(lost)} of {parent}; the statement fails."))
                return
            for n, c in needed.items():
                if have[n].no_inherit:
                    self.fails("COLUMNS_DIFFER", msg(f"{child} üzerindeki {n} kısıtı NO INHERIT; {parent} tablosununkiyle birleşemez, ifade hata verir.",
                                                     f"The constraint {n} on {child} is NO INHERIT; it cannot be merged with that of {parent}, the statement fails."))
                elif have[n].text is not None and refused_ddl.different_check(self, child, n, have[n].text, [parent]):
                    return
            return
        ours, theirs = self.table(child), self.table(parent)
        if ours is None or theirs is None or ours.definitions_incomplete or theirs.definitions_incomplete or self.o.opaque \
                or {child, parent} & {*self.o.constraints, *self.o.unnamed_constraints} or any(t in {child, parent} for t, _ in self.gone):
            return
        here = {c.name for c in ours.constraints if c.type == "c"}
        lost = [c.name for c in theirs.constraints if c.type == "c" and c.name not in here and "NO INHERIT" not in (c.definition or "")]
        if lost:
            self.fails("COLUMNS_DIFFER", msg(f"{child} üzerinde {parent} tablosunun {', '.join(lost)} CHECK kısıtı yok; ifade hata verir.",
                                             f"{child} does not have the CHECK constraint {', '.join(lost)} of {parent}; the statement fails."))

    def _children(self, name: str) -> list[str]:
        linked = constraint_names.below(self.o, name)       # by INHERITS, as the script left it
        return [n for n in family(self.r, name)[1:] if n not in self.o.dropped and (n not in self.o.detached or n in linked)]

    def _parents(self, name: str) -> list[str]:
        """The tables it inherits from, or is a partition of."""
        found, linked = self.table(name), constraint_names.parents_of(self.o, name)
        if found is None or name in self.o.detached:
            return linked
        return linked + [t.qualified for t in self.r.snapshot.tables if t.qualified not in self.o.dropped and t.qualified not in linked and (
            (found.is_partition and found.parent == t.qualified) or name in (t.inheritance_children or []))]

    def _inherited_column(self, name: str, column: str, what: str) -> bool:
        parent = next((p for p in self._parents(name) if column in (self.columns(p) or [])), None)
        if parent is None:
            return False
        self.fails("INHERITED", msg(f"{name}.{column} kolonu {parent} tablosundan miras; tek başına {what}. İfade hata verir.",
                                    f"The column {name}.{column} is inherited from {parent}; it {what} on its own. The statement fails."))
        return True

    def _only(self, name: str) -> None:
        self.fails("ONLY_WITH_CHILDREN",
                   msg(f"{name} tablosunun alt tabloları var; bu değişiklik ONLY ile yapılamaz, ifade hata verir.",
                       f"{name} has child tables; this change cannot be made with ONLY, the statement fails."))

    def _in_partition_key(self, name: str, column: str, what: str) -> bool:
        for n in [name, *self._children(name)]:
            t = self.table(n)
            key = _key_columns(self.o.partition_keys.get(n)) if n in self.o.created else _partition_columns(t) if t is not None and t.kind == "p" else None
            if key is not None and column in key[0] | key[1]:
                self.fails("PARTITION_KEY_COLUMN",
                           msg(f"{column} kolonu {n} tablosunun bölümleme anahtarında; {what}. İfade hata verir.",
                               f"The column {column} is in the partition key of {n}; it {what}. The statement fails."))
                return True
        return False

    def _drop_column(self, name: str, column: str, cascade: bool, only: bool) -> None:
        if self._inherited_column(name, column, msg("düşürülemez", "cannot be dropped")) or self._in_partition_key(
                name, column, msg("düşürülemez", "cannot be dropped")):
            return
        table = self.table(name)
        if only and self.kind(name) == "p" and self._children(name):
            self._only(name)
            return
        if cascade:
            return
        tables = [name] if only else self.o.losing(family(self.r, name), column)
        roots = [r for n in tables for r in column_roots(self.r, n, column)]
        # the column's own indexes, constraints and statistics go with it
        found = [r for r in self._direct(roots) if not (r.dependency.kind == "constraint" and r.dependency.relation in tables)
                 and not (r.dependency.relation in tables and r.dependency.kind == "default" and r.dependency.name == column)]
        self._report_dependents("DROP COLUMN", found)
        if table is None:
            return
        fks = [fk for fk in self.r.foreign_keys_referencing(table) if column in fk.ref_columns
               and not self._constraint_gone(f"{fk.schema}.{fk.table}", fk.name) and not (f"{fk.schema}.{fk.table}" == name and column in fk.columns)]
        if fks:
            listed = ", ".join(f"{fk.name} ({fk.schema}.{fk.table})" for fk in fks)
            self.fails("CONSTRAINT_REFERENCED",
                       msg(f"Kolona şu FK'ler başvuruyor: {listed}. CASCADE olmadan DROP COLUMN hata verir.",
                           f"These foreign keys reference the column: {listed}. Without CASCADE, DROP COLUMN fails."))

    def _add_column(self, name: str, column: str, have: list[str] | None, dropped: set[str], added: list[str], only: bool) -> None:
        table = self.table(name)
        if name in self.o.partition_of:
            above = self.o.partition_of[name]
            self.fails("INHERITED", msg(f"{name} bir bölüm; bölüme kolon eklenemez. Kolonu {above} tablosuna ekleyin.",
                                        f"{name} is a partition; a column cannot be added to it. Add it to {above}."))
            return
        if only and self._children(name):
            self._only(name)
        if have is not None and (column in have and column not in dropped or added.count(column) > 1):
            self.exists(f"{name}.{column}")
        elif column in _SYSTEM_COLUMNS:
            self.fails("ALREADY_EXISTS", msg(f"{column} bir sistem kolonunun adıdır; ifade hata verir.", f"{column} is the name of a system column; the statement fails."))

    def _change_type(self, name: str, column: str, sub: Any, only: bool) -> None:
        cannot = msg("tipi değiştirilemez", "cannot change its type")
        if self._inherited_column(name, column, cannot) or self._in_partition_key(name, column, cannot):
            return
        if only and self._children(name):
            self._only(name)
            return
        used = [r for n in family(self.r, name) for r in self.o.direct(Root("column", n, column)) if r.dependency.kind in USES_COLUMN_TYPE]
        sure = [r for r in used if r.sure]
        if sure:
            self.fails("COLUMN_IN_USE",
                       msg(f"{name}.{column} kolonunu şunlar kullanıyor: {names(sure)}. PostgreSQL tipini değiştirmez; ifade hata verir. "
                           "Önce onları düşürün, sonra yeniden oluşturun.",
                           f"The column {name}.{column} is used by: {names(sure)}. PostgreSQL does not change its type; the statement fails. "
                           "Drop them first and create them again afterwards."))
        elif used:
            self.report.warn("COLUMN_MAY_BE_IN_USE",
                             msg(f"Betiğin oluşturduğu {names(used)} {name}.{column} kolonunu kullanıyor olabilir; öyleyse ifade hata verir.",
                                 f"{names(used)}, created by the script, may use the column {name}.{column}; if so, the statement fails."))
        self._row_type_used(name)
        table = self.table(name)
        found = next((c for c in table.columns if c.name == column), None) if table is not None else None
        if found is None or found.generated or self.o.columns_changed(name) or self.r.column_type(self.ddl.target_table, column) != found.type:
            return
        old, new = _group(found.type), _group(sub.details.get("type"))
        if old and new and not _assignable(old, new) and (not sub.details.get("using") or (found.default and not found.identity)):
            what = msg(f"{column} kolonu", f"The column {column}") if not sub.details.get("using") else msg(
                f"{column} kolonunun varsayılan değeri", f"The default of the column {column}")
            fix = msg("USING ile dönüşümü yazın", "write the conversion with USING") if not sub.details.get("using") else msg(
                "önce DROP DEFAULT yapın", "run DROP DEFAULT first")
            dropped = any(s.raw_type == "AT_ColumnDefault" and s.target == column and "default" not in s.details for s in self.ddl.subcommands)
            if not (sub.details.get("using") and dropped):
                self.fails("NO_AUTOMATIC_CAST",
                           msg(f"{what} {found.type} tipinden {sub.details['type']} tipine kendiliğinden dönüşmez; ifade hata verir ({fix}).",
                               f"{what} is not converted from {found.type} to {sub.details['type']} automatically; the statement fails ({fix})."))

    def _new_value(self, d: dict[str, Any]) -> bool:
        """Whether ADD COLUMN gives the rows a value: PostgreSQL then treats the row type as if the table was rewritten, also
        when it only notes the value in the catalog (measured)."""
        if d.get("generated") or d.get("identity"):
            return True
        domain = self.r.domain(d.get("type") or "")
        if domain is not None and domain.domain_default not in (None, "NULL"):
            return True
        value = _expression(d["default"]) if d.get("default") else None
        while isinstance(value, ast.TypeCast):
            value = value.arg
        return value is not None and not (isinstance(value, ast.A_Const) and value.isnull)

    def _row_type_used(self, name: str) -> None:
        """A table is not rewritten while a column of another table has its row type."""
        users = [r for r in (Reached(e, True) for e in self.o.edges if e.on == name and e.on_kind == "row type") if r.dependency.kind == "column"]
        if users:
            self.fails("COLUMN_IN_USE", msg(f"{name} tablosunun satır tipi kullanımda: {names(users)}. İfade hata verir.",
                                            f"The row type of {name} is used by: {names(users)}. The statement fails."))

    def _column_state(self, name: str, column: str, sub: Any, subs: list[Any], only: bool) -> None:
        raw, table = sub.raw_type, self.table(name)
        inherited = next((n for n, k in self.o.table_constraints.get(name, {}).items() if raw == "AT_DropNotNull" and k.kind == "n" and k.inherited and column in k.columns), None)
        if inherited is not None:
            self._from_parent(name, inherited, msg("tek başına düşürülemez", "cannot be dropped on its own"))
            return
        if raw in {"AT_AddIdentity", "AT_SetIdentity", "AT_DropIdentity"} and name in self.o.partition_of:
            above = self.o.partition_of[name]
            self.fails("INHERITED", msg(f"{name} bir bölüm; identity yalnızca {above} tablosunda eklenip değiştirilebilir, ifade hata verir.",
                                        f"{name} is a partition; an identity can only be added or changed on {above}, the statement fails."))
            return
        if raw == "AT_SetNotNull" and only and self.kind(name) == "p" and self._children(name) and not (self.o.emptiness_of(self.r, name, column) or (True,))[0]:
            self._only(name)
        found = next((c for c in table.columns if c.name == column), None) if table is not None else None
        if found is None or name in self.o.columns or (name, column) in self.o.altered or self.o.opaque:
            self._state_now(name, column, sub, subs)
            return
        others = {s.raw_type for s in subs if s.target == column and s is not sub}
        bad = None
        if raw in {"AT_DropNotNull", "AT_ColumnDefault", "AT_AddIdentity"} and found.identity and "AT_DropIdentity" not in others:
            bad = msg("bir identity kolonu", "is an identity column")
        elif raw == "AT_ColumnDefault" and found.generated and "AT_DropExpression" not in others:
            bad = msg("üretilen bir kolon", "is a generated column")
        elif raw == "AT_AddIdentity" and not found.not_null and "AT_SetNotNull" not in others and not any(
                k.kind == "n" and column in k.columns for k in self.o.table_constraints.get(name, {}).values()) and not (
                (key := own_names.primary_key(self.o, name)) is not None and column in key.primary):
            bad = msg("NOT NULL değil", "is not declared NOT NULL")
        elif raw == "AT_AddIdentity" and found.has_default and "AT_ColumnDefault" not in others:
            bad = msg("zaten bir varsayılan değere sahip", "already has a default value")
        elif raw in {"AT_DropIdentity", "AT_SetIdentity"} and not found.identity and not sub.details.get("if_exists") and "AT_AddIdentity" not in others:
            bad = msg("bir identity kolonu değil", "is not an identity column")
        elif raw in {"AT_DropExpression", "AT_SetExpression"} and not found.generated and not sub.details.get("if_exists"):
            bad = msg("üretilen bir kolon değil", "is not a generated column")
        elif raw == "AT_DropNotNull" and found.not_null:
            key = next((ix for ix in table.indexes if ix.is_primary and column in (ix.key_columns or ix.columns)), None)
            drops = {s.target for s in subs if s.raw_type == "AT_DropConstraint"}
            if key is not None and key.constraint not in drops and not self._constraint_gone(name, key.constraint or key.name):
                bad = msg("primary key'in parçası", "is in the primary key")
            elif any(ix.is_replica_identity and not ix.is_primary and column in ix.columns for ix in table.indexes):
                bad = msg("replica identity indeksinin parçası", "is in the index used as replica identity")
        if bad:
            self.fails("COLUMN_STATE", msg(f"{name}.{column} {bad}; {sub.action} hata verir.", f"{name}.{column} {bad}; {sub.action} fails."))

    def _state_now(self, name: str, column: str, sub: Any, subs: list[Any]) -> None:
        """The same for a column that the script made or changed: only what it is known to be at this point."""
        raw, others = sub.raw_type, {s.raw_type for s in subs if s.target == column and s is not sub}
        generated, identity = self.o.state_of(self.r, name, column) or (None, None)
        key, bad = own_names.primary_key(self.o, name), None
        if identity and raw in {"AT_DropNotNull", "AT_ColumnDefault", "AT_AddIdentity"} and "AT_DropIdentity" not in others:
            bad = msg("bir identity kolonu", "is an identity column")
        elif generated and raw == "AT_ColumnDefault" and "AT_DropExpression" not in others:
            bad = msg("üretilen bir kolon", "is a generated column")
        elif (known := self.o.state_of(self.r, name, column)) is not None and raw in {"AT_DropIdentity", "AT_SetIdentity"} and not identity \
                and not sub.details.get("if_exists") and "AT_AddIdentity" not in others:
            bad = msg("bir identity kolonu değil", "is not an identity column")
        elif known is not None and raw in {"AT_DropExpression", "AT_SetExpression"} and not generated and not sub.details.get("if_exists"):
            bad = msg("üretilen bir kolon değil", "is not a generated column")
        elif raw == "AT_AddIdentity" and name not in self.o.not_null_unknown and (empty := self.o.emptiness_of(self.r, name, column)) is not None \
                and self.r.domain(self.o.types_of(self.r.table(name), name).get(column) or "") is None and (
                    (not empty[0] and "AT_SetNotNull" not in others) or (empty[1] and "AT_ColumnDefault" not in others)):
            bad = msg("NOT NULL değil", "is not declared NOT NULL") if not empty[0] else msg("zaten bir varsayılan değere sahip", "already has a default value")
        elif raw == "AT_DropNotNull" and key is not None and column in key.primary and key.constraint not in {s.target for s in subs if s.raw_type == "AT_DropConstraint"}:
            bad = msg("primary key'in parçası", "is in the primary key")
        if bad:
            self.fails("COLUMN_STATE", msg(f"{name}.{column} {bad}; {sub.action} hata verir.", f"{name}.{column} {bad}; {sub.action} fails."))

    # ----------------------------------------------------------------- constraints

    def _constraint_gone(self, table: str, name: str) -> bool:
        return (table, name) in self.gone or (table, "") in self.gone

    def _constraint_names(self, table: str) -> set[str]:
        """The names that are known at this point of the script."""
        return constraint_names.names(self.o, table)

    def _constraint_exists(self, table: str, name: str | None) -> bool:
        if name is None or not constraint_names.known(self.o, table) or name in self._constraint_names(table):
            return True
        self.missing(msg(f"{name} kısıtı", f"constraint {name}"), table)
        return False

    def _inherited_constraint(self, table: str, name: str) -> None:
        if (own := self.o.table_constraints.get(table, {}).get(name)) is not None and own.inherited:
            self._from_parent(table, name, msg("tek başına düşürülemez", "cannot be dropped on its own"))
            return
        if any(self.o.owned[n].inherited and n not in self.o.unsure for n in own_names.with_constraint(self.o, table, name)) and table in self.o.partition_of:
            self._from_parent(table, name, msg("tek başına düşürülemez", "cannot be dropped on its own"))
            return
        parent = next((p for p in self._parents(table) for t in [self.r.table(p)] if t is not None and (
            any(c.name == name and c.type in "cn" for c in t.constraints)
            or any(ix.constraint == name and ix.is_inherited for ix in getattr(self.table(table), "indexes", ()))
            or any(fk.name == name for fk in self.r.foreign_keys_from(t))) and not self._constraint_gone(p, name)), None)
        if parent is not None:
            found = self.table(table)
            own = next((c for c in found.constraints if c.name == name), None)
            if own is None or not own.is_local or found.is_partition:
                self.fails("INHERITED", msg(f"{table} üzerindeki {name} kısıtı {parent} tablosundan miras; tek başına düşürülemez, ifade hata verir.",
                                            f"The constraint {name} on {table} is inherited from {parent}; it cannot be dropped on its own, the statement fails."))

    def _from_parent(self, table: str, constraint: str, what: str) -> None:
        parent = ", ".join(constraint_names.parents_of(self.o, table)) or "?"
        self.fails("INHERITED", msg(f"{table} üzerindeki {constraint} kısıtı {parent} tablosundan miras; {what}, ifade hata verir.",
                                    f"The constraint {constraint} on {table} is inherited from {parent}; it {what}, the statement fails."))

    def _second_primary_key(self, name: str, subs: list[Any]) -> None:
        key = own_names.primary_key(self.o, name)
        drops = {s.target for s in subs if s.raw_type in {"AT_DropConstraint", "AT_DropColumn"}}
        if key is None or key.constraint in drops or key.primary & drops:
            return
        self.fails("ALREADY_EXISTS", msg(f"{name} tablosunun zaten bir primary key'i var ({key.constraint}); ifade hata verir.",
                                         f"{name} already has a primary key ({key.constraint}); the statement fails."))

    def _add_constraint(self, name: str, sub: Any, added: list[str], subs: list[Any], only: bool) -> None:
        d, table = sub.details, self.table(name)
        kind = d["constraint_type"]
        drops = {s.target for s in subs if s.raw_type == "AT_DropConstraint"}
        if sub.target and sub.target not in drops:
            have = self.o.table_constraints.get(name, {}).get(sub.target)
            same = kind == "NOTNULL" and have is not None and have.kind == "n" and set(d.get("columns") or ()) == have.columns     # nothing to do
            if kind == "CHECK" and have is not None and have.kind == "c" and have.inherited and not have.local and name not in self.o.partition_of and have.text is not None and d.get("expression"):
                # merged with the one that comes from the parent, when the condition is the same
                same = have.text == RawStream()(parse_sql(f"SELECT {d['expression']}")[0].stmt.targetList[0].val)
            if not same and sub.target in self._constraint_names(name):
                self.exists(msg(f"{name} üzerinde {sub.target} kısıtı", f"The constraint {sub.target} on {name}"))
                return
            schema = cut(name)[0]
            if kind in _ADDS_NAMED_CONSTRAINT and d.get("using_index") != sub.target and self.taken(f"{schema}.{sub.target}"):
                self.exists(f"{schema}.{sub.target}")
                return
        expression = parse_sql(f"SELECT {d['expression']}")[0].stmt if d.get("expression") else None
        self._columns_exist(name, [*(d.get("columns") or []), *functions.column_refs(expression)], added)
        if expression is not None:
            types = self.o.types_of(table, name)
            refused_queries.table_expressions(self, name, [(x, types.get(x)) for x in self.columns(name) or ()], [t.val for t in expression.targetList],
                                              kind, condition=kind == "CHECK")
        if kind == "PRIMARY":
            self._second_primary_key(name, subs)
        if kind == "NOTNULL" and sub.target:
            column = (d.get("columns") or [None])[0]
            old = next((n for n, c in self.o.table_constraints.get(name, {}).items() if c.kind == "n" and column in c.columns), None)
            if old not in {None, sub.target} and old not in drops and "AT_DropNotNull" not in {s.raw_type for s in subs if s.target == column}:
                self.exists(msg(f"{name}.{column} üzerinde başka adla bir NOT NULL kısıtı ({old})", f"A NOT NULL constraint with another name ({old}) on {name}.{column}"))
        if kind in {"PRIMARY", "UNIQUE"}:
            refused_content._twice(self, d.get("columns") or [], name)
            if d.get("using_index"):
                self._new_index(name, d["using_index"])
                index = self._own_index(name, d["using_index"])
                if index is not None and (not index.is_unique or index.is_partial or None in index.columns):
                    self.fails("INDEX_NOT_SUITABLE", msg(f"{index.name} indeksi düz bir unique indeks değil; ifade hata verir.",
                                                         f"The index {index.name} is not a plain unique index; the statement fails."))
                if table is not None and table.kind == "p":
                    self.fails("INDEX_NOT_SUITABLE", msg(f"{name} bölümlenmiş; ADD CONSTRAINT USING INDEX desteklenmiyor, ifade hata verir.",
                                                         f"{name} is partitioned; ADD CONSTRAINT USING INDEX is not supported, the statement fails."))
            else:
                self._covers_partition_key(name, d.get("columns") or [], kind)
        if kind == "CHECK" and sub.target and d.get("expression") and not only and not d.get("no_inherit"):
            text = RawStream()(parse_sql(f"SELECT {d['expression']}")[0].stmt.targetList[0].val)
            if any(refused_ddl.different_check(self, name, sub.target, text, [child]) for child in self._children(name)):
                return
        if kind == "PRIMARY":
            unproven = [x for x in d.get("columns") or () if any(k.kind == "n" and x in k.columns and not k.valid for k in self.o.table_constraints.get(name, {}).values())]
            if unproven:
                self.fails("COLUMN_STATE", msg(f"{name}.{unproven[0]} NOT NULL kısıtı NOT VALID; önce VALIDATE CONSTRAINT gerekir, primary key oluşturulamaz, ifade hata verir.",
                                               f"The NOT NULL constraint of {name}.{unproven[0]} is NOT VALID; it needs VALIDATE CONSTRAINT before the primary key, the statement fails."))
        if kind == "CHECK" and only and not d.get("no_inherit") and self._children(name):
            self._only(name)
        if kind == "FOREIGN":
            types = [next((c.type for c in table.columns if c.name == x), None) if table is not None else None for x in d.get("columns") or []]
            self.foreign_key(d["references"], d.get("referenced_columns") or [], types, name)

    def foreign_key(self, parent: str, columns: list[str], types: list[str | None] | None, child: str) -> None:
        """"The referenced columns must be the columns of a non-deferrable unique or primary key constraint in the
        referenced table, or be the columns of a non-partial unique index" (sql-createtable.html, REFERENCES)."""
        name = self.r.relation(parent)[0]
        kind = self.kind(name)
        if kind in {"v", "m", "S", "i", "f"}:
            tr, en = _KIND_NAMES[kind]
            self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; FK ona başvuramaz.", f"{name} is {en}; a foreign key cannot reference it."))
            return
        table = self.table(name)
        keys = self.o.unique_keys.get(name)
        if table is None and name in self.o.created and name != child and columns and keys is not None and frozenset(columns) not in keys:
            if self._columns_exist(name, columns):
                self.fails("NO_UNIQUE_KEY",
                           msg(f"{name} ({', '.join(columns)}) üzerinde (DEFERRABLE olmayan) unique kısıt ya da indeks yok; FK oluşturulamaz, ifade hata verir.",
                               f"{name} ({', '.join(columns)}) has no unique constraint (that is not DEFERRABLE) or index; the foreign key cannot be created, the statement fails."))
            return
        if table is None or table.definitions_incomplete or name in self.o.keys_added or self.o.columns_changed(name):
            return
        if columns and not self._columns_exist(name, columns):
            return
        there = {own.first for own in self.o.owned.values()}        # also under a new name
        unique = [ix for ix in table.indexes if ix.is_unique and not ix.is_partial and None not in ix.columns
                  and ((full := f"{table.schema}.{ix.name}") in there or self.taken(full)) and not self._constraint_gone(name, ix.constraint or ix.name)]
        if not columns:
            key = next((ix for ix in unique if ix.is_primary), None)
            if key is None:
                self.fails("NO_UNIQUE_KEY", msg(f"{name} tablosunun primary key'i yok; FK oluşturulamaz, ifade hata verir.",
                                                f"{name} has no primary key; the foreign key cannot be created, the statement fails."))
                return
            columns = list(key.key_columns or key.columns)
        elif (own_keys := [ix for ix in unique if sorted(ix.key_columns or ix.columns) == sorted(columns)]) and all(
                self._deferrable(table, ix.constraint) for ix in own_keys):
            self.fails("NO_UNIQUE_KEY", msg(f"{name} ({', '.join(columns)}) üzerindeki unique kısıt DEFERRABLE; FK ona başvuramaz, ifade hata verir.",
                                            f"The unique constraint on {name} ({', '.join(columns)}) is DEFERRABLE; a foreign key cannot reference it, the statement fails."))
            return
        elif not own_keys:
            self.fails("NO_UNIQUE_KEY",
                       msg(f"{name} ({', '.join(columns)}) üzerinde unique kısıt ya da indeks yok; FK oluşturulamaz, ifade hata verir.",
                           f"{name} ({', '.join(columns)}) has no unique constraint or index; the foreign key cannot be created, the statement fails."))
            return
        if types is None:
            return
        if len(types) != len(columns):
            self.fails("NO_UNIQUE_KEY", msg(f"FK {len(types)} kolondan {len(columns)} kolona başvuruyor; ifade hata verir.",
                                            f"The foreign key goes from {len(types)} columns to {len(columns)}; the statement fails."))
            return
        by_name = {c.name: c.type for c in table.columns}
        for own, column in zip(types, columns):
            old, new = _group(own), _group(by_name.get(column))
            if old and new and (old != new or _RANK.get(_plain(own), 0) > _RANK.get(_plain(by_name[column]), 0)):
                self.fails("NO_UNIQUE_KEY", msg(f"FK kolonu {own}, başvurduğu {name}.{column} ise {by_name[column]}; tipler karşılaştırılamaz, ifade hata verir.",
                                                f"The foreign key column is {own} and {name}.{column} is {by_name[column]}; they cannot be compared, the statement fails."))
                return
        here = self.table(child)
        if here is not None and here.persistence == "p" and table.persistence == "u" and name not in self.o.persistence_changed \
                and child not in self.o.persistence_changed:
            self.fails("PERSISTENCE", msg(f"Kalıcı {child} tablosu UNLOGGED {name} tablosuna başvuramaz; ifade hata verir.",
                                          f"The permanent table {child} cannot reference the UNLOGGED table {name}; the statement fails."))

    def _deferrable(self, table: Table, constraint: str | None) -> bool:
        return any(c.name == constraint and "DEFERRABLE" in (c.definition or "") for c in table.constraints)

    def _persistence(self, name: str, logged: bool) -> None:
        table = self.table(name)
        if name in self.o.partition_keys and name in self.o.created:
            self.fails("PERSISTENCE", msg(f"{name} bölümlenmiş; SET LOGGED / UNLOGGED yapılamaz, ifade hata verir.",
                                          f"{name} is partitioned; SET LOGGED / UNLOGGED is not possible, the statement fails."))
        if table is None or name in self.o.persistence_changed:
            return
        if table.kind == "p":
            self.fails("PERSISTENCE", msg(f"{name} bölümlenmiş; SET LOGGED / UNLOGGED yapılamaz, ifade hata verir.",
                                          f"{name} is partitioned; SET LOGGED / UNLOGGED is not possible, the statement fails."))
            return
        if (table.persistence == "p") == logged:
            return              # nothing to do, nothing to refuse
        fks = self.r.foreign_keys_from(table) if logged else self.r.foreign_keys_referencing(table)
        other = [(fk, self.table(f"{fk.ref_schema}.{fk.ref_table}" if logged else f"{fk.schema}.{fk.table}")) for fk in fks
                 if not self._constraint_gone(f"{fk.schema}.{fk.table}", fk.name)]
        wrong = [t.qualified for _, t in other if t is not None and t.qualified != name and t.persistence == ("u" if logged else "p")
                 and t.qualified not in self.o.persistence_changed]
        if wrong:
            self.fails("PERSISTENCE", msg(f"{name} ile {', '.join(wrong)} arasında FK var; kalıcı bir tablo UNLOGGED bir tabloya başvuramaz, ifade hata verir.",
                                          f"There is a foreign key between {name} and {', '.join(wrong)}; a permanent table cannot reference an UNLOGGED one, the statement fails."))

    # ----------------------------------------------------------------- indexes

    def _own_index(self, name: str, index: str | None) -> Any:
        table = self.table(name)
        if table is None or index is None or table.definitions_incomplete:
            return None
        bare = index.strip('"')         # USING INDEX, CLUSTER USING: always a name without a schema
        full = f"{table.schema}.{bare}"
        found = next((ix for ix in table.indexes if ix.name == bare), None)
        if found is not None and full not in self.o.dropped:
            return found
        if full not in self.o.created and name not in self.o.unnamed_constraints:
            self.missing(msg(f"{bare} indeksi", f"index {bare}"), name)
        return None

    def _new_index(self, table: str, index: str) -> None:
        """ADD CONSTRAINT ... USING INDEX with an index that the script creates
        (https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-DESC-ADD-TABLE-CONSTRAINT-USING-INDEX)."""
        full = f"{cut(table)[0]}.{index}"
        node = self.o.new_indexes.get(full)
        if node is None or full not in self.o.created or full in self.o.dropped:
            return
        on = self.o.index_tables.get(full)
        why = (msg(f"{on} tablosunun", f"belongs to {on}") if on not in {None, table} else msg("unique değil", "is not unique") if not node.unique else
               msg("kısmi", "is partial") if node.whereClause is not None else
               msg("bir ifade içeriyor", "has an expression") if any(e.expr is not None for e in node.indexParams) else
               msg("varsayılan sıralamayı kullanmıyor", "does not have the default sort order") if any(int(e.ordering or 0) == 2 or int(e.nulls_ordering or 0) == 1 for e in node.indexParams)
               else None)
        if why is not None:
            self.fails("INDEX_NOT_SUITABLE", msg(f"{full} indeksi {why}; kısıt için kullanılamaz, ifade hata verir.", f"The index {full} {why}; it cannot be used for the constraint, the statement fails."))

    def _replica_identity(self, name: str, definition: str) -> None:
        if "USING INDEX" not in definition.upper():
            return
        index = self._own_index(name, definition.split()[-1])
        table = self.table(name)
        if index is None or table is None:
            return
        nullable = {c.name for c in table.columns if not c.not_null and (name, c.name) not in self.o.altered}
        why = (msg("unique değil", "is not unique") if not index.is_unique else
               msg("kısmi", "is partial") if index.is_partial else
               msg("ifade içeriyor", "has an expression") if None in index.columns else
               msg("NULL alabilen kolon içeriyor", "has a nullable column") if nullable & set(index.key_columns or index.columns) else None)
        if why:
            self.fails("INDEX_NOT_SUITABLE", msg(f"{index.name} indeksi {why}; replica identity olamaz, ifade hata verir.",
                                                 f"The index {index.name} {why}; it cannot be the replica identity, the statement fails."))

    def cluster(self) -> None:
        index = self.ddl.options.get("index")
        if index and self.ddl.target_table is not None:
            self._own_index(self.r.relation(self.ddl.target_table)[0], index)

    def alter_enum(self) -> None:
        node = parse_sql(self.stmt.sql)[0].stmt
        if not isinstance(node, ast.AlterEnumStmt):
            return
        name = self.r.type_name(ObjectName(p.sval for p in node.typeName))
        refused_ddl.too_long(self, [node.newVal])
        labels = refused_ddl.labels_of(self.o, self.r, name)
        if labels is None:
            return
        for label in (node.oldVal, node.newValNeighbor):
            if label is not None and label not in labels:
                self.missing(msg(f"'{label}' etiketi", f"label '{label}'"), name)
        if node.newVal in labels and not node.skipIfNewValExists:
            self.exists(f"{name} '{node.newVal}'")

    def alter_composite(self) -> None:
        self._row_type(self.r.relation(self.ddl.object_name)[0], "ALTER TYPE")
        for sub in self.ddl.subcommands:
            users = self._direct([Root("type", self.r.type_name(self.ddl.object_name))])
            if sub.raw_type == "AT_AlterColumnType":
                users = [r for r in users if r.dependency.kind == "column"]
            else:
                users = [r for r in users if r.dependency.kind == "table" and not sub.details.get("cascade")]
            if users:
                self.fails("COLUMN_IN_USE", msg(f"{self.ddl.object_name} tipini şunlar kullanıyor: {names(users)}. {sub.action} hata verir.",
                                                f"The type {self.ddl.object_name} is used by: {names(users)}. {sub.action} fails."))

    def alter_domain(self) -> None:
        """A constraint is checked in columns of the domain itself, not inside arrays and rows: PostgreSQL refuses then."""
        o = self.ddl.options
        if o["action"] not in {"C", "O", "V"} or o["not_valid"]:
            return
        name = self.r.type_name(o["name"])
        if o["action"] == "V" and parse_sql(self.stmt.sql)[0].stmt.name not in (self.o.domain_constraints.get(name) or ()):
            return
        reached = self.o.reach([Root("type", t) for t in [name, *self.o.holding_types(name)]])
        held = {r.dependency.name for r in reached if r.dependency.kind in {"type", "attribute"}}
        held |= {r.dependency.relation for r in reached if r.dependency.kind == "column"}
        domains = {f"{t.schema}.{t.name}" for t in self.r.current.types if t.kind == "domain"}
        users = [Reached(e, True) for e in self.o.edges if e.kind == "column" and e.on in held and (
            e.on_kind == "row type" or (e.on_kind == "type" and e.on not in domains))]
        family = {self.o.type_names.get(name, name)}
        while more := {f"{t.schema}.{t.name}" for t in self.r.snapshot.types if t.base_type and self.r.stored.type_name(t.base_type) in family} - family:
            family |= more
        arrays = [f"{t.qualified}.{c.name}" for t in self.r.snapshot.tables if t.qualified not in self.o.dropped for c in t.columns
                  if c.type.endswith("[]") and self.r.stored.type_name(c.type.removesuffix("[]")) in family
                  and c.name in (self.o.columns_of(t, t.qualified) or ())]
        if arrays and not users:
            self.fails("COLUMN_IN_USE", msg(f"{o['name']} domain'i bir dizi kolonunda kullanılıyor: {', '.join(arrays)}. İfade hata verir.",
                                            f"The domain {o['name']} is used in an array column: {', '.join(arrays)}. The statement fails."))
        if users:
            self.fails("COLUMN_IN_USE", msg(f"{o['name']} domain'i bir satır ya da bileşik tip içinde kullanılıyor: {names(users)}. İfade hata verir.",
                                            f"The domain {o['name']} is used inside a row or composite type: {names(users)}. The statement fails."))

    # ----------------------------------------------------------------- DML

    def _rules_in_with(self) -> None:
        """A statement in WITH or COPY can only be rewritten into one other, and so can one that has a WITH itself: RewriteQuery in
        src/backend/rewrite/rewriteHandler.c, BeginCopyTo in src/backend/commands/copyto.c."""
        kinds = {ast.InsertStmt: "INSERT", ast.UpdateStmt: "UPDATE", ast.DeleteStmt: "DELETE"}
        node = parse_sql(self.stmt.sql)[0].stmt
        queries = [(n.ctequery, "WITH") for n in refused_clauses._all(node) if isinstance(n, ast.CommonTableExpr)]
        queries += [(node.query, "COPY")] if isinstance(node, ast.CopyStmt) else [(node, None)] if getattr(node, "withClause", None) is not None else []
        for query, place in queries:
            if type(query) not in kinds:
                continue
            name = self.r.relation(TableRef(query.relation.relname, query.relation.schemaname))[0]
            schema, _, bare = cut(name)
            on = self.r.table(name) if name not in self.o.created else None
            for rule in self.o.rules_of(on or View(schema, bare, None)):
                if rule.event != kinds[type(query)]:
                    continue
                made = parse_sql(rule.definition)[0].stmt
                what = "DO ALSO" if not made.instead else msg("koşullu", "conditional") if made.whereClause is not None else "DO INSTEAD NOTHING" if not made.actions else msg(
                    "birden fazla ifadeli", "multi-statement") if len(made.actions) > 1 else None
                if what is None or (place is None and what == "DO INSTEAD NOTHING"):
                    continue
                where = (f"{place} içindeki bir {rule.event}", f"{'an' if rule.event[0] in 'IU' else 'a'} {rule.event} in {place}") if place else (
                    f"WITH'i olan bir {rule.event}", f"{'an' if rule.event[0] in 'IU' else 'a'} {rule.event} that has a WITH")
                self.fails("NOT_SUPPORTED", msg(f"{name} üzerindeki {rule.name} rule'u {what}; {where[0]} bununla çalışmaz, ifade hata verir.",
                                                f"The rule {rule.name} on {name} is {what}; {where[1]} does not work with it, the statement fails."))
                return

    def modifications(self) -> None:
        for w in view_writes.through(self.stmt):
            if w.refused is not None:
                self.fails("VIEW_NOT_UPDATABLE", w.refused)
        self._rules_in_with()
        for m in self.stmt.modifications:
            name = self.r.relation(m.table)[0]
            kind = self.kind(name)
            table = self.table(name)
            if m.operation == "MERGE" and table is not None and any(self.o.has_named("RULE", name, r.name, {r.name}) for r in table.rules):
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} üzerinde rule var; MERGE rule'u olan bir tabloda çalışmaz, ifade hata verir.",
                                                    f"{name} has rules; MERGE does not work on a table with rules, the statement fails."))
            if kind in {"m", "S"} or (m.operation == "TRUNCATE" and kind in {"v", "i"}):
                tr, en = _KIND_NAMES[kind]
                self.fails("WRONG_OBJECT_KIND", msg(f"{name} {tr}; {m.operation} hata verir.", f"{name} is {en}; {m.operation} fails."))
            elif m.operation == "TRUNCATE":
                if not (self.ddl is not None and self.ddl.options.get("cascade")):
                    self._referenced_partition("TRUNCATE", name)
                    truncated = {self.r.relation(other.table)[0] for other in self.stmt.modifications}
                    keys = [Reached(e, True) for e in self.o.script_keys_on(name) if e.relation not in truncated]
                    if keys:
                        self.fails("CONSTRAINT_REFERENCED",
                                   msg(f"{name} tablosuna betiğin eklediği şu FK'ler başvuruyor: {names(keys)}. CASCADE olmadan TRUNCATE hata verir.",
                                       f"These foreign keys, added by the script, reference {name}: {names(keys)}. Without CASCADE, TRUNCATE fails."))
            elif m.columns and kind in {"r", "p", None}:
                self._columns_exist(name, m.columns)


# --------------------------------------------------------------------------- helpers


def _partition_columns(table: Table) -> tuple[set[str], set[str]] | None:
    """(the plain columns of the partition key, the columns its expressions use)."""
    return _key_columns(table.partition_key)


def _key_columns(partition_key: str | None) -> tuple[set[str], set[str]] | None:
    if not partition_key:
        return None
    try:
        spec = parse_sql(f"CREATE TABLE x () PARTITION BY {partition_key}")[0].stmt.partspec
    except ParseError:
        return None
    return {p.name for p in spec.partParams if p.name}, functions.column_refs([p.expr for p in spec.partParams if p.expr is not None])


def _expression(text: str) -> Any:
    return parse_sql(f"SELECT {text}")[0].stmt.targetList[0].val


def _output_names(query: Any) -> list[str] | None:
    """The column names of a query; None when one of them is not certain (a *, an expression without a name)."""
    while getattr(query, "larg", None) is not None:
        query = query.larg
    out = []
    for target in getattr(query, "targetList", None) or ():
        if target.name:
            out.append(target.name)
        elif isinstance(target.val, ast.ColumnRef) and isinstance(target.val.fields[-1], ast.String):
            out.append(target.val.fields[-1].sval)
        else:
            return None
    return out or None


def _type_key(type_name: Any) -> tuple:
    return type_name.names[-1].sval, len(type_name.arrayBounds or ()), bool(type_name.setof)


_OUTPUTS = {enums.FunctionParameterMode.FUNC_PARAM_OUT, enums.FunctionParameterMode.FUNC_PARAM_TABLE}


def _inputs(node: Any) -> list[tuple]:
    return [_type_key(p.argType) for p in node.parameters or () if p.mode not in _OUTPUTS]


def _input_parameters(node: Any) -> list[Any]:
    return [p for p in node.parameters or () if p.mode not in _OUTPUTS]


def _input_names(node: Any) -> list[str | None]:
    return [p.name for p in _input_parameters(node)]


def _type_text(text: str) -> tuple:
    node = parse_sql(f"SELECT NULL::{text}")[0].stmt.targetList[0].val.typeName
    return (*_type_key(node), tuple(m.val.ival for m in node.typmods or () if isinstance(m, ast.A_Const) and isinstance(m.val, ast.Integer)))


def _plain(type_name: str) -> str:
    text = type_name.lower().replace("pg_catalog.", "")
    if "(" in text:
        head, _, rest = text.partition("(")
        text = f"{head.strip()} {rest.partition(')')[2].strip()}".strip()
    return text


def _group(type_name: str | None) -> str | None:
    return None if not type_name or "[" in type_name else _GROUPS.get(_plain(type_name))


def _assignable(old: str, new: str) -> bool:
    """Whether an assignment cast exists (pg_cast, and the text form that every type can be assigned to a string as)."""
    return old == new or new == "string"


__all__ = ["check"]
