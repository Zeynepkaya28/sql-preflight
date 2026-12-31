"""Names of collations, languages, foreign servers and their wrappers, access methods, extended statistics and text search
configurations and dictionaries that nothing in the database has, or that something has already.

Part of refused.py, with the same limits. The snapshot has these names since 0.4.64 (Snapshot.other_names); with an older one nothing is
reported. A name without a schema counts as there when any schema has it. That a name is taken is only reported while the script has
not dropped anything: what a CASCADE takes along of these is not followed. Measured on PostgreSQL 18 (tests/test_against_postgres.py).
https://www.postgresql.org/docs/18/sql-createcollation.html, sql-createserver.html, sql-createstatistics.html, sql-createtsconfig.html
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator

from pglast import ast, enums, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.analyzers.functions import column_refs
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

_OBJ = enums.ObjectType
# the kind -> how it is called, in Turkish and in English
_LABELS = {
    "collation": ("{} collation'ı", "The collation {}"), "language": ("{} dili", "The language {}"),
    "server": ("{} yabancı sunucusu", "The foreign server {}"), "wrapper": ("{} foreign data wrapper'ı", "The foreign data wrapper {}"),
    "access method": ("{} erişim yöntemi", "The access method {}"), "statistics": ("{} istatistik nesnesi", "The statistics object {}"),
    "text search configuration": ("{} metin arama yapılandırması", "The text search configuration {}"),
    "text search dictionary": ("{} metin arama sözlüğü", "The text search dictionary {}"),
}
_OBJECTS = {
    _OBJ.OBJECT_COLLATION: "collation", _OBJ.OBJECT_LANGUAGE: "language", _OBJ.OBJECT_FOREIGN_SERVER: "server", _OBJ.OBJECT_FDW: "wrapper",
    _OBJ.OBJECT_ACCESS_METHOD: "access method", _OBJ.OBJECT_STATISTIC_EXT: "statistics", _OBJ.OBJECT_TSCONFIGURATION: "text search configuration",
    _OBJ.OBJECT_TSDICTIONARY: "text search dictionary",
}
_IN_SCHEMAS = {"collation", "statistics", "text search configuration", "text search dictionary"}
# functions whose first argument is a configuration when they are given this many
_CONFIGURED = {"to_tsvector": {2}, "to_tsquery": {2}, "plainto_tsquery": {2}, "phraseto_tsquery": {2}, "websearch_to_tsquery": {2}, "ts_headline": {4}}
_CASTS = {"regconfig": "text search configuration", "regdictionary": "text search dictionary", "regcollation": "collation"}
_PART = re.compile(r'\s*(?:"((?:[^"]|"")+)"|([^".\s]+))\s*(?:\.|$)')
Name = tuple[str, ...]


def check(c: "_Check", node: Any) -> None:
    known = getattr(c.r.snapshot, "other_names", None)
    if known is None:
        return
    for kind, name in dict.fromkeys(_wanted(c, node)):
        if kind in known and kind not in c.o.names_unsure and not _there(c, kind, name):
            tr, en = (label.format(".".join(name)) for label in _LABELS[kind])
            c.fails("DOES_NOT_EXIST", msg(f"{tr} snapshot'ta ve betikte yok; ifade hata verir.", f"{en} is neither in the snapshot nor in the script; the statement fails."))
    if c.o.dropped_any or getattr(node, "if_not_exists", False):
        return
    for kind, full in _made(node, c.r):
        if kind in known and _state(c, kind, full):
            tr, en = (label.format(full) for label in _LABELS[kind])
            c.exists(msg(tr, en))


def note(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """Follows what the script makes, drops, renames and moves. Called before the rest of the statement has been noted."""
    kind = _OBJECTS.get(node.removeType) if isinstance(node, ast.DropStmt) else None
    if isinstance(node, ast.DropStmt) or (isinstance(node, ast.AlterTableStmt) and any(s.subtype == enums.AlterTableType.AT_DropColumn for s in node.cmds)):
        o.dropped_any = True
    if kind is not None:
        o.other_names |= {(kind, _full(o, kind, _parts(x), resolver)): False for x in node.objects}
        if kind == "wrapper" and node.behavior == enums.DropBehavior.DROP_CASCADE:
            o.names_unsure.add("server")        # the wrapper's servers go with it; which they are is not in the snapshot
    elif isinstance(node, ast.DropStmt) and node.removeType == _OBJ.OBJECT_SCHEMA:
        for schema in (x.sval for x in node.objects):
            o.other_names |= {key: False for key in _in_schema(o, resolver, schema)}
    elif isinstance(node, ast.RenameStmt) and node.renameType == _OBJ.OBJECT_SCHEMA:
        inside = _in_schema(o, resolver, node.subname)
        renamed = {full: f"{node.newname}.{full.partition('.')[2]}" for _, full in inside}
        o.statistics_on |= {renamed[full]: on for kind, full in inside if kind == "statistics" and (on := _statistics_on(o, resolver, full)) is not None}
        o.other_names |= {(kind, renamed[full]): True for kind, full in inside} | {key: False for key in inside}
        _moved(o, resolver, lambda table: f"{node.newname}.{table.partition('.')[2]}" if table.partition(".")[0] == node.subname else table)
    elif isinstance(node, (ast.RenameStmt, ast.AlterObjectSchemaStmt)) and node.relation is not None:
        kind = node.renameType if isinstance(node, ast.RenameStmt) else node.objectType
        table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        if kind == _OBJ.OBJECT_COLUMN:
            for full in _all_statistics(o, resolver):
                if (on := _statistics_on(o, resolver, full)) is not None and on[0] == table:
                    o.statistics_on[full] = table, frozenset(node.newname if n == node.subname else n for n in on[1])
        elif kind == _OBJ.OBJECT_TABLE:
            schema, _, bare = table.rpartition(".")
            now = f"{schema}.{node.newname}" if isinstance(node, ast.RenameStmt) else f"{node.newschema}.{bare}"
            _moved(o, resolver, lambda name: now if name == table else name)
        return
    elif isinstance(node, ast.CreateStmt) and any(isinstance(e, ast.TableLikeClause) for e in node.tableElts or ()):
        o.names_unsure.add("statistics")        # INCLUDING STATISTICS makes some that PostgreSQL names
    elif isinstance(node, ast.AlterTableStmt) and node.relation is not None:
        # "If a column is dropped, multivariate statistics that contain it are dropped too" (sql-altertable.html)
        table = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        lost = {s.name for s in node.cmds if s.subtype == enums.AlterTableType.AT_DropColumn}
        for full in _all_statistics(o, resolver) if lost else ():
            if (on := _statistics_on(o, resolver, full)) is not None and on[0] == table and on[1] & lost:
                o.other_names["statistics", full] = False
    elif isinstance(node, ast.CreateStatsStmt):
        names = [resolver.relation(TableRef(r.relname, r.schemaname))[0] for r in node.relations or () if isinstance(r, ast.RangeVar)]
        for _, full in _made(node, resolver):
            if len(names) == 1 and not (node.if_not_exists and _statistics_on(o, resolver, full)):
                o.statistics_on[full] = names[0], _columns(RawStream()(node))
        if not node.defnames:
            o.names_unsure.add("statistics")    # PostgreSQL gives it a name
    o.other_names |= {made: True for made in _made(node, resolver)}
    moves = isinstance(node, ast.AlterObjectSchemaStmt)
    if moves or isinstance(node, ast.RenameStmt):
        kind = _OBJECTS.get(node.objectType if moves else node.renameType)
        # ALTER TABLE t RENAME TO u leaves renameType at a table's, so this is one of these objects
        if kind is not None and node.object is not None:
            old = _full(o, kind, _parts(node.object), resolver)
            schema, _, bare = old.rpartition(".")
            new = f"{node.newschema}.{bare}" if moves else f"{schema}.{node.newname}" if schema else node.newname
            if kind == "statistics" and (on := _statistics_on(o, resolver, old)) is not None:
                o.statistics_on[new] = on
            o.other_names |= {(kind, old): False, (kind, new): True}


def _in_schema(o: "ScriptObjects", resolver: "Resolver", schema: str) -> list[tuple[str, str]]:
    there = {(kind, n) for kind in _IN_SCHEMAS for n in _names(resolver, kind)} | {key for key in o.other_names if key[0] in _IN_SCHEMAS}
    return [key for key in there if key[1].partition(".")[0] == schema and o.other_names.get(key, True)]


def _all_statistics(o: "ScriptObjects", resolver: "Resolver") -> set[str]:
    return {*_names(resolver, "statistics"), *o.statistics_on}


def _moved(o: "ScriptObjects", resolver: "Resolver", now: Callable[[str], str]) -> None:
    """A table got another name or schema; its statistics objects stay on it, where they are."""
    for full in _all_statistics(o, resolver):
        if (on := _statistics_on(o, resolver, full)) is not None and now(on[0]) != on[0]:
            o.statistics_on[full] = now(on[0]), on[1]


def statistics_table(resolver: "Resolver", name: str) -> tuple[bool, str | None]:
    """(whether it is known if there is a statistics object of that name, the table it is on). None: there is none."""
    ref, o = TableRef.parse(name), resolver.objects
    if getattr(resolver.snapshot, "other_names", None) is None or "statistics" in o.names_unsure:
        on = _statistics_on(o, resolver, _full(o, "statistics", tuple(p for p in (ref.schema, ref.name) if p), resolver))
        return on is not None, on[0] if on is not None else None
    full = _full(o, "statistics", tuple(p for p in (ref.schema, ref.name) if p), resolver)
    on = _statistics_on(o, resolver, full)
    there = o.other_names.get(("statistics", full), full in _names(resolver, "statistics"))
    return on is not None or not there, on[0] if on is not None and there and on[0] not in o.dropped else None


def _statistics_on(o: "ScriptObjects", resolver: "Resolver", full: str) -> tuple[str, frozenset[str]] | None:
    if full in o.statistics_on:
        return o.statistics_on[full]
    found = next((s for s in resolver.snapshot.extended_statistics if f"{s.schema}.{s.name}" == full), None)
    return None if found is None else (found.table if "." in found.table else f"{found.schema}.{found.table}", _columns(found.definition))


def _columns(definition: str) -> frozenset[str]:
    """Those that CREATE STATISTICS names, also in an expression."""
    try:
        return frozenset(column_refs(parse_sql(definition)[0].stmt)) | {e.name for e in parse_sql(definition)[0].stmt.exprs or () if e.name}
    except (ParseError, IndexError, AttributeError):
        return frozenset()


# ----------------------------------------------------------------- what is there


def _names(resolver: "Resolver", kind: str) -> list[str]:
    return (getattr(resolver.snapshot, "other_names", None) or {}).get(kind, [])


def _state(c: "_Check", kind: str, full: str) -> bool:
    if kind == "statistics" and (on := _statistics_on(c.o, c.r, full)) is not None and on[0] in c.o.dropped:
        return False            # gone with its table
    if (kind, full) in c.o.other_names:
        return c.o.other_names[kind, full]
    return full in _names(c.r, kind)


def _there(c: "_Check", kind: str, name: Name) -> bool:
    if len(name) > 2:
        return True
    if kind not in _IN_SCHEMAS or len(name) == 2:
        return _state(c, kind, ".".join(name))
    every = {*_names(c.r, kind), *(n for k, n in c.o.other_names if k == kind)}
    return any(n.partition(".")[2] == name[0] and _state(c, kind, n) for n in every)


def _full(o: "ScriptObjects", kind: str, name: Name, resolver: "Resolver") -> str:
    """The object of the snapshot or the script that a name means."""
    if kind not in _IN_SCHEMAS or len(name) > 1:
        return ".".join(name)
    there = {*_names(resolver, kind), *(n for (k, n), made in o.other_names.items() if k == kind and made)}
    schema = resolver.schema_of(name[0], there.__contains__)
    return f"{schema}.{name[0]}" if schema else resolver.new_name(TableRef(name[0]))


def _parts(value: Any) -> Name:
    if isinstance(value, ast.String):
        return (value.sval,)
    return tuple(p.sval for p in value or () if isinstance(p, ast.String))


# ----------------------------------------------------------------- what a statement names


def _made(node: Any, resolver: "Resolver") -> Iterator[tuple[str, str]]:
    def new(name: Name) -> str:
        return resolver.new_name(TableRef(name[-1], name[-2] if len(name) > 1 else None))

    if isinstance(node, ast.DefineStmt) and (kind := _OBJECTS.get(node.kind)) in _IN_SCHEMAS:
        yield kind, new(_parts(node.defnames))
    elif isinstance(node, ast.CreateStatsStmt) and node.defnames:
        yield "statistics", new(_parts(node.defnames))
    elif isinstance(node, ast.CreateForeignServerStmt):
        yield "server", node.servername
    elif isinstance(node, ast.CreateFdwStmt):
        yield "wrapper", node.fdwname
    elif isinstance(node, ast.CreateAmStmt):
        yield "access method", node.amname
    elif isinstance(node, ast.CreatePLangStmt) and not node.replace:
        yield "language", node.plname


def _wanted(c: "_Check", node: Any) -> Iterator[tuple[str, Name]]:
    if getattr(node, "missing_ok", False):
        return
    yield from _altered(node)
    for n in _all(node):
        if isinstance(n, ast.CollateClause):
            yield "collation", _parts(n.collname)
        elif isinstance(n, (ast.IndexElem, ast.PartitionElem)) and n.collation:
            yield "collation", _parts(n.collation)
        elif isinstance(n, ast.TypeCast) and (kind := _CASTS.get(n.typeName.names[-1].sval)) and not n.typeName.arrayBounds:
            yield from ((kind, name) for _, name in _configuration(n.arg))
        elif isinstance(n, ast.FuncCall) and len(n.args or ()) in _CONFIGURED.get(n.funcname[-1].sval, ()) and not c.o.functions_created & {n.funcname[-1].sval}:
            yield from _configuration(n.args[0])
        elif isinstance(n, ast.FuncCall) and n.funcname[-1].sval == "ts_headline" and len(n.args or ()) == 3 and _is_tsquery(n.args[2]):
            yield from _configuration(n.args[0])        # with the query in second place it is ts_headline(text, query, options)
    if isinstance(node, ast.CreateRangeStmt):
        yield from (("collation", _parts(p.arg.names)) for p in node.params or () if p.defname == "collation" and isinstance(p.arg, ast.TypeName))
    elif isinstance(node, ast.DefineStmt):
        source = {_OBJ.OBJECT_COLLATION: "from", _OBJ.OBJECT_TSCONFIGURATION: "copy"}.get(node.kind)
        for d in node.definition or ():
            if d.defname == source and d.arg is not None:
                yield _OBJECTS[node.kind], _parts(getattr(d.arg, "names", d.arg))
    elif isinstance(node, (ast.CreateFunctionStmt, ast.DoStmt)):
        options = node.options if isinstance(node, ast.CreateFunctionStmt) else node.args
        yield from (("language", _parts(o.arg)) for o in options or () if o.defname == "language")
    elif isinstance(node, ast.CreateForeignServerStmt):
        yield "wrapper", (node.fdwname,)


def _altered(node: Any) -> Iterator[tuple[str, Name]]:
    if isinstance(node, ast.AlterCollationStmt):
        yield "collation", _parts(node.collname)
    elif isinstance(node, (ast.CreateForeignTableStmt, ast.CreateUserMappingStmt, ast.AlterUserMappingStmt, ast.DropUserMappingStmt, ast.AlterForeignServerStmt)):
        yield "server", (node.servername,)
    elif isinstance(node, ast.ImportForeignSchemaStmt):
        yield "server", (node.server_name,)
    elif isinstance(node, ast.AlterFdwStmt):
        yield "wrapper", (node.fdwname,)
    elif isinstance(node, ast.AlterStatsStmt):
        yield "statistics", _parts(node.defnames)
    elif isinstance(node, ast.AlterTSConfigurationStmt):
        yield "text search configuration", _parts(node.cfgname)
        yield from (("text search dictionary", _parts(d)) for d in node.dicts or ())
    elif isinstance(node, ast.AlterTSDictionaryStmt):
        yield "text search dictionary", _parts(node.dictname)
    elif isinstance(node, ast.DropStmt):
        if node.removeType in _OBJECTS:
            yield from ((_OBJECTS[node.removeType], _parts(o)) for o in node.objects)
    elif isinstance(node, ast.GrantStmt):
        if node.objtype in _OBJECTS and node.targtype == enums.GrantTargetType.ACL_TARGET_OBJECT:
            yield from ((_OBJECTS[node.objtype], _parts(o)) for o in node.objects or ())
    elif isinstance(node, (ast.CommentStmt, ast.RenameStmt, ast.AlterOwnerStmt, ast.AlterObjectSchemaStmt)):
        kind = node.objtype if isinstance(node, ast.CommentStmt) else node.renameType if isinstance(node, ast.RenameStmt) else node.objectType
        if kind in _OBJECTS and node.object is not None:
            yield _OBJECTS[kind], _parts(node.object)


def _is_tsquery(value: Any) -> bool:
    return (isinstance(value, ast.FuncCall) and value.funcname[-1].sval.endswith("to_tsquery")) or (
        isinstance(value, ast.TypeCast) and value.typeName.names[-1].sval == "tsquery")


def _configuration(value: Any) -> Iterator[tuple[str, Name]]:
    """The configuration that a constant names; a number is the OID of one."""
    text = getattr(getattr(value, "val", None), "sval", None)
    if text and not text.isdigit() and text != "-":
        yield "text search configuration", tuple(m[1].replace('""', '"') if m[1] else m[2].lower() for m in _PART.finditer(text))


def _all(node: Any) -> Iterable[Any]:
    if isinstance(node, (list, tuple)):
        for n in node:
            yield from _all(n)
    elif isinstance(node, ast.Node):
        yield node
        for attr in node:
            yield from _all(getattr(node, attr))


__all__ = ["check", "note", "statistics_table"]
