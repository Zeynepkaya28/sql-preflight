"""Statements that name something that is not there, or that is of another kind: tables, schemas, procedures, publications, event
triggers, extensions and the sequences of nextval(); and CREATE TRIGGER, POLICY and ALTER SEQUENCE whose parts do not go together.

Part of refused.py, with the same limits. A table, view or schema is only called missing when the snapshot has the names of all of
them (Snapshot.relation_names and schema_names, since 0.4.63). Measured on PostgreSQL 18 (tests/test_against_postgres.py).
https://www.postgresql.org/docs/18/sql-createtrigger.html, sql-createeventtrigger.html, sql-createpolicy.html, sql-altersequence.html,
sql-call.html, functions-sequence.html, logical-replication-publication.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable, Iterator

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError

from preflight.analyzers import dependents, functions
from preflight.i18n import msg
from preflight.parser.models import TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_OBJ = enums.ObjectType
_SYSTEM = {"pg_catalog", "information_schema", "pg_toast", "pg_temp"}
_EVENTS = {"ddl_command_start", "ddl_command_end", "sql_drop", "table_rewrite", "login"}
# the statements, other than DDL, whose relations have to be there
_READING = (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt, ast.CopyStmt, ast.ExplainStmt, ast.DeclareCursorStmt, ast.PrepareStmt,
            ast.LockStmt, ast.TruncateStmt, ast.VacuumStmt, ast.RefreshMatViewStmt, ast.GrantStmt, ast.CommentStmt, ast.RuleStmt, ast.CreatePolicyStmt,
            ast.AlterPolicyStmt, ast.AlterSeqStmt, ast.CreateStatsStmt, ast.CreatePublicationStmt, ast.AlterPublicationStmt, ast.CreateTableAsStmt)


def check(c: "_Check", node: Any) -> None:
    _schemas(c, node)
    _procedures(c, node)
    _sequences(c, node)
    _foreign_table(c, node)
    if isinstance(node, ast.CreateTrigStmt):
        _returns(c, node.funcname, "trigger")
    elif isinstance(node, ast.CreateEventTrigStmt):
        _event_trigger(c, node)
    elif isinstance(node, ast.CreatePolicyStmt):
        _policy(c, node)
    elif isinstance(node, ast.AlterPublicationStmt):
        _publication(c, node)
    elif isinstance(node, (ast.AlterSeqStmt, ast.AlterObjectSchemaStmt)):
        _owned_sequence(c, node)
    elif isinstance(node, ast.DropStmt) and not node.missing_ok:
        _dropped(c, node)
    elif isinstance(node, ast.CommentStmt) and node.objtype == _OBJ.OBJECT_EXTENSION:
        _extension(c, node.object.sval)
    if isinstance(node, (ast.CommentStmt, ast.GrantStmt)) and node.objtype == _OBJ.OBJECT_DOMAIN:
        _domains(c, node)


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _absent(c: "_Check", tr: str, en: str) -> None:
    _fails(c, "DOES_NOT_EXIST", f"{tr} snapshot'ta ve betikte yok", f"{en} is neither in the snapshot nor in the script")


# ----------------------------------------------------------------- tables, views and schemas


def missing_relation(c: "_Check", ref: TableRef) -> bool:
    """Whether no relation has the name, in any schema that it can mean."""
    known = getattr(c.r.snapshot, "relation_names", None)
    if known is None or ref.schema in _SYSTEM or (not ref.schema and ref.name.startswith("pg_")):
        return False
    if (c.ddl is None and not isinstance(c.node, _READING)) or isinstance(c.node, (ast.CreateSchemaStmt, ast.CompositeTypeStmt)):
        return False
    if ref.name in c.o.explained or any(cut(t)[2] == ref.name for t in c.o.created_types):
        return False
    if c.o.schemas_filled & ({ref.schema} if ref.schema else {s for path in (c.r.search_path, *c.r.other_paths) for s in path}):
        return False            # CREATE SCHEMA ... CREATE TABLE: what it makes is not followed
    name, there = c.r.relation(ref)
    if cut(name)[0] in c.o.unnamed_in:      # as in refused._not_there
        return False
    if there or c.o.exists(name, c.r) or name in c.o.dropped or c.r.is_created_in_script(ref) or c.r.why_unsure(ref) is not None:
        return False
    if _made_or_locked(c, ref):
        return False
    if ref.schema:
        return ref.schema not in missing_schemas(c, [ref.schema]) and f"{ref.schema}.{ref.name}" not in _names(c)
    return not any(f"{schema}.{ref.name}" in _names(c) for path in (c.r.search_path, *c.r.other_paths) for schema in path)


def _made_or_locked(c: "_Check", ref: TableRef) -> bool:
    """The table that the statement makes (CREATE TABLE AS under EXPLAIN, SELECT INTO), and the alias of FOR UPDATE OF."""
    found = [n for n in _all(c.node) if isinstance(n, (ast.IntoClause, ast.LockingClause))]
    names = [r for n in found for r in ([n.rel] if isinstance(n, ast.IntoClause) else n.lockedRels or ()) if r is not None]
    return any((r.schemaname, r.relname) == (ref.schema, ref.name) for r in names)


def _all(node: Any) -> Iterator[Any]:
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from _all(n)
    elif isinstance(node, ast.Node):
        yield node
        for attr in node:
            yield from _all(getattr(node, attr))


def _names(c: "_Check") -> frozenset[str]:
    return c.r.relation_names


def missing_schemas(c: "_Check", names: Iterable[str | None]) -> list[str]:
    known = getattr(c.r.snapshot, "schema_names", None)
    if known is None:
        return []
    return [n for n in dict.fromkeys(names) if n and not n.startswith("pg_") and n not in _SYSTEM and n not in c.o.schemas_made
            and (n not in known or n in c.o.dropped_schemas)]


def _schemas(c: "_Check", node: Any) -> None:
    """The schemas that the statement names."""
    given: list[str | None] = []
    if isinstance(node, ast.DropStmt) and node.removeType == _OBJ.OBJECT_SCHEMA and not node.missing_ok:
        given = [o.sval for o in node.objects]
    elif isinstance(node, ast.RenameStmt) and node.renameType == _OBJ.OBJECT_SCHEMA:
        given = [node.subname]
    elif isinstance(node, ast.AlterObjectSchemaStmt) and not node.missing_ok:
        given = [node.newschema]
    elif isinstance(node, ast.AlterOwnerStmt) and node.objectType == _OBJ.OBJECT_SCHEMA:
        given = [node.object.sval]
    elif isinstance(node, ast.CommentStmt) and node.objtype == _OBJ.OBJECT_SCHEMA:
        given = [node.object.sval]
    elif isinstance(node, ast.GrantStmt) and (node.objtype == _OBJ.OBJECT_SCHEMA or node.targtype == enums.GrantTargetType.ACL_TARGET_ALL_IN_SCHEMA):
        given = [o.sval for o in node.objects]
    elif isinstance(node, ast.AlterDefaultPrivilegesStmt):
        given = [s.sval for o in node.options or () if o.defname == "schemas" for s in o.arg]
    elif isinstance(node, (ast.CreatePublicationStmt, ast.AlterPublicationStmt)):
        given = [o.name for o in node.pubobjects or () if o.pubobjtype == enums.PublicationObjSpecType.PUBLICATIONOBJ_TABLES_IN_SCHEMA]
    elif isinstance(node, (ast.CreateFunctionStmt, ast.CreateEnumStmt, ast.CreateDomainStmt)):
        name = getattr(node, "funcname", None) or getattr(node, "domainname", None) or node.typeName
        given = [name[-2].sval] if len(name) > 1 else []
    elif c.ddl is not None and c.ddl.operation.startswith("CREATE ") and c.ddl.operation != "CREATE INDEX":
        given = [ref.schema for ref in dependents.new_relations(c.stmt)]
    given += [ref.schema for ref in (*c.stmt.tables_read, *c.stmt.tables_written, *([c.ddl.target_table] if c.ddl is not None and c.ddl.target_table else []))
              if not (c.ddl is not None and c.ddl.options.get("if_exists"))]
    for name in missing_schemas(c, given):
        _absent(c, f"{name} şeması", f"The schema {name}")


# ----------------------------------------------------------------- functions and procedures


def _procedures(c: "_Check", node: Any) -> None:
    """A procedure is not a function, and an aggregate is neither."""
    given: list[tuple[Any, str]] = []
    if isinstance(node, ast.CallStmt):
        given = [(node.funccall.funcname, "p")]
    elif isinstance(node, ast.DropStmt) and not node.missing_ok:
        given = [(o.objname, _WANTED[node.removeType]) for o in node.objects if node.removeType in _WANTED]
    elif isinstance(node, (ast.RenameStmt, ast.CommentStmt, ast.AlterObjectSchemaStmt, ast.AlterOwnerStmt)):
        kind = node.renameType if isinstance(node, ast.RenameStmt) else node.objtype if isinstance(node, ast.CommentStmt) else node.objectType
        if kind in _WANTED:
            given = [(node.object.objname, _WANTED[kind])]
    elif isinstance(node, ast.AlterFunctionStmt) and node.objtype in _WANTED:
        given = [(node.func.objname, _WANTED[node.objtype])]
    for name, wanted in given:
        parts = [p.sval for p in name]
        kinds = _kinds(c, parts)
        if kinds is None or wanted in kinds:
            continue
        shown = ".".join(parts)
        if kinds:
            tr, en = {"p": ("bir prosedür", "a procedure"), "f": ("bir fonksiyon", "a function"), "a": ("bir aggregate", "an aggregate")}[wanted]
            _fails(c, "WRONG_OBJECT_KIND", f"{shown} {tr} değil", f"{shown} is not {en}")
        elif wanted != "f":         # refused._functions_there and refused_names.py say it of functions
            _absent(c, shown, shown)


_WANTED = {_OBJ.OBJECT_PROCEDURE: "p", _OBJ.OBJECT_AGGREGATE: "a", _OBJ.OBJECT_FUNCTION: "f"}


def _kinds(c: "_Check", parts: list[str]) -> set[str] | None:
    """What the functions of that name are: f, and p or a. None when it is not known. Aggregates and procedures of the snapshot
    are not told apart: both are given."""
    volatility, others = c.r.snapshot.function_volatility, c.r.snapshot.other_functions
    if volatility is None or others is None or c.o.functions_changed or c.o.opaque or parts[-1] in c.o.functions_absent \
            or parts[-1] in {n.rpartition(".")[2] for n in c.o.functions_gone | c.o.functions_moved}:
        return None

    def named(full: str) -> bool:
        return full == ".".join(parts) if len(parts) > 1 else full.partition(".")[2] == parts[-1]

    listed = {k.rpartition("/")[0] for k in volatility if named(k.rpartition("/")[0])}
    # function_volatility has every kind; other_functions says which are not plain functions
    beside = {n for n in others if named(n)}
    kinds = {"f"} if listed - beside else set()
    if beside:
        kinds |= {"p", "a", "f"} if listed & beside else {"p", "a"}
    made = [node for full, node in c.o.new_functions if named(full) or cut(full)[2] == parts[-1]]
    kinds |= {"p" if node.is_procedure else "f" for node in made}
    if parts[-1] in c.o.other_functions_created or (parts[-1] in c.o.functions_created and not made):
        return None
    return kinds


def _result(c: "_Check", parts: list[str]) -> set[str] | None:
    """The result types of the functions with the name and no argument."""
    if c.o.functions_changed or c.o.opaque or parts[-1] in c.o.other_functions_created:
        return None
    found = {full: node for full, node in c.o.new_functions if cut(full)[2] == parts[-1]}
    for f in c.r.functions_by_name.get(parts[-1], ()):
        try:
            found.setdefault(f"{f.schema}.{f.name}", parse_sql(f.definition)[0].stmt)
        except ParseError:
            return None
    name = ".".join(parts) if len(parts) > 1 else None if (schema := c.r.schema_of(parts[-1], found.__contains__)) is None else f"{schema}.{parts[-1]}"
    node = found.get(name) if name else None
    if node is None or node.parameters or node.returnType is None:
        return None
    return {node.returnType.names[-1].sval}


def _returns(c: "_Check", name: Any, wanted: str) -> None:
    parts = [p.sval for p in name]
    if (results := _result(c, parts)) is not None and wanted not in results:
        shown = ".".join(parts)
        _fails(c, "WRONG_RESULT_TYPE", f"{shown}() fonksiyonunun dönüş tipi {wanted} değil", f"The function {shown}() does not return {wanted}")


def _event_trigger(c: "_Check", node: ast.CreateEventTrigStmt) -> None:
    if node.eventname not in _EVENTS:
        _fails(c, "WRONG_OPTION", f"{node.eventname} diye bir olay yok (olanlar: {', '.join(sorted(_EVENTS))})",
               f"There is no event {node.eventname} (there are: {', '.join(sorted(_EVENTS))})")
        return
    _returns(c, node.funcname, "event_trigger")


# ----------------------------------------------------------------- policies, publications, domains, extensions


def _policy(c: "_Check", node: ast.CreatePolicyStmt) -> None:
    if node.cmd_name == "insert" and node.qual is not None:
        _fails(c, "NOT_ALLOWED_HERE", "FOR INSERT policy'sinde USING olamaz, yalnızca WITH CHECK olur", "A FOR INSERT policy cannot have USING, only WITH CHECK")
    elif node.cmd_name in {"select", "delete"} and node.with_check is not None:
        _fails(c, "NOT_ALLOWED_HERE", f"FOR {node.cmd_name.upper()} policy'sinde WITH CHECK olamaz", f"A FOR {node.cmd_name.upper()} policy cannot have WITH CHECK")


def _publication_known(c: "_Check", name: str) -> bool | None:
    """Whether it is there; None when the snapshot does not say."""
    if name in c.o.publications or name in c.o.publications_renamed:
        return True
    if c.r.snapshot.publications is None or c.o.opaque:
        return None
    return name not in c.o.publications_changed and any(p.name == name for p in c.r.snapshot.publications)


def _publication(c: "_Check", node: ast.AlterPublicationStmt) -> None:
    if _publication_known(c, node.pubname) is False:
        _absent(c, f"{node.pubname} publication'ı", f"The publication {node.pubname}")


def _dropped(c: "_Check", node: ast.DropStmt) -> None:
    if node.removeType == _OBJ.OBJECT_PUBLICATION:
        for o in node.objects:
            if _publication_known(c, o.sval) is False:
                _absent(c, f"{o.sval} publication'ı", f"The publication {o.sval}")
    elif node.removeType == _OBJ.OBJECT_EVENT_TRIGGER and c.r.snapshot.event_triggers is not None and not c.o.opaque:
        for o in node.objects:
            if o.sval not in c.o.event_triggers:
                _absent(c, f"{o.sval} event trigger'ı", f"The event trigger {o.sval}")
    elif node.removeType == _OBJ.OBJECT_EXTENSION:
        for o in node.objects:
            _extension(c, o.sval)
    elif node.removeType == _OBJ.OBJECT_FOREIGN_TABLE:
        for o in node.objects:
            name = c.r.relation(TableRef(o[-1].sval, o[-2].sval if len(o) > 1 else None))[0]
            if c.kind(name) not in {"f", None}:
                _fails(c, "WRONG_OBJECT_KIND", f"{name} bir foreign table değil", f"{name} is not a foreign table")


_K = enums.ConstrType
_NOT_FOREIGN = {_K.CONSTR_PRIMARY: "PRIMARY KEY", _K.CONSTR_UNIQUE: "UNIQUE", _K.CONSTR_EXCLUSION: "EXCLUDE", _K.CONSTR_FOREIGN: "FOREIGN KEY"}


def _new_foreign_table(c: "_Check", node: Any) -> None:
    """https://www.postgresql.org/docs/18/sql-createforeigntable.html"""
    name = node.base.relation.relname
    for k in _all(node.base.tableElts):
        if isinstance(k, ast.Constraint) and k.contype in _NOT_FOREIGN:
            _fails(c, "NOT_SUPPORTED", f"Yabancı tabloda ({name}) {_NOT_FOREIGN[k.contype]} olamaz", f"The foreign table {name} cannot have a {_NOT_FOREIGN[k.contype]}")
    for parent in node.base.inhRelations or () if node.base.partbound is not None else ():
        table = c.table(on := c.r.relation(TableRef(parent.relname, parent.schemaname))[0])
        if table is not None and any(i.is_unique and c.taken(f"{table.schema}.{i.name}") for i in table.indexes):
            _fails(c, "NOT_SUPPORTED", f"{on} üzerinde unique bir indeks var; bölümü yabancı bir tablo olamaz", f"{on} has a unique index; a foreign table cannot be a partition of it")


def _foreign_table(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.CreateForeignTableStmt):
        _new_foreign_table(c, node)
        return
    kind = getattr(node, "renameType", None) or getattr(node, "objectType", None) or getattr(node, "objtype", None)
    relation = getattr(node, "relation", None)
    if isinstance(node, (ast.AlterTableStmt, ast.RenameStmt, ast.AlterObjectSchemaStmt)) and kind == _OBJ.OBJECT_FOREIGN_TABLE and relation is not None:
        name = c.r.relation(TableRef(relation.relname, relation.schemaname))[0]
        if c.kind(name) not in {"f", None}:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} bir foreign table değil", f"{name} is not a foreign table")


def _extension(c: "_Check", name: str) -> None:
    # CREATE EXTENSION is not followed: after it nothing is certain
    if not c.o.opaque and all(e.name != name for e in c.r.snapshot.extensions):
        _absent(c, f"{name} eklentisi", f"The extension {name}")


def _domains(c: "_Check", node: Any) -> None:
    names = [node.object.names] if isinstance(node, ast.CommentStmt) else node.objects or ()
    for parts in names:
        text = ".".join(p.sval for p in parts)
        name = c.r.type_name(text)
        known = next((t for t in c.r.snapshot.types if f"{t.schema}.{t.name}" == name), None)
        if known is not None and known.kind != "domain" and name not in c.o.created_types | c.o.dropped_types:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} bir domain değil", f"{name} is not a domain")


# ----------------------------------------------------------------- sequences


def _owned_sequence(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.AlterSeqStmt):
        name = c.r.relation(TableRef(node.sequence.relname, node.sequence.schemaname))[0]
        own = c.o.owned.get(name)
        if own is not None and own.identity and name not in c.o.unsure and any(o.defname == "owned_by" for o in node.options or ()):
            _fails(c, "DEPENDENTS_EXIST", f"{name}, {own.table} tablosundaki bir identity kolonunun sequence'i; OWNED BY ile sahibi değiştirilemez",
                   f"{name} is the sequence of an identity column of {own.table}; OWNED BY cannot change that")
    elif node.relation is not None:
        name = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        own = c.o.owned.get(name)
        if own is not None and own.kind == "S" and own.table and name not in c.o.unsure:
            _fails(c, "DEPENDENTS_EXIST", f"{name}, {own.table} tablosunun bir kolonuna ait; başka bir şemaya yalnız tabloyla birlikte taşınır",
                   f"{name} belongs to a column of {own.table}; it moves to another schema only with the table")


def _sequences(c: "_Check", node: Any) -> None:
    """nextval('name') of something that is not a sequence or is not there: the name is looked up when the statement is read,
    or, written as text, when it runs."""
    for written in dict.fromkeys(functions.named_sequences(c.stmt.sql)):
        ref = TableRef.parse(written)
        if missing_relation(c, ref):
            _absent(c, written, written)
            continue
        name = c.r.relation(ref)[0]
        if (kind := c.kind(name)) in {"r", "p", "v", "m", "i", "f"}:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} bir sequence değil", f"{name} is not a sequence")


__all__ = ["check", "missing_relation", "missing_schemas"]
