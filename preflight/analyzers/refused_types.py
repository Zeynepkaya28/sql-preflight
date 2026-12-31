"""Domains, composite types and materialized views: their constraints, attributes and what uses them, while a script runs.

Part of refused.py, with the same limits. PostgreSQL 18, measured (tests/test_against_postgres.py):

* a CHECK of a domain is called "domain_check" and a NOT NULL "domain_not_null", with a number when the name is taken
  (ChooseConstraintName in src/backend/catalog/pg_constraint.c).
* REFRESH MATERIALIZED VIEW CONCURRENTLY needs a unique index on plain columns, without a WHERE, and rows in the view
  (https://www.postgresql.org/docs/18/sql-refreshmaterializedview.html). One made WITH NO DATA cannot be read.
https://www.postgresql.org/docs/18/sql-alterdomain.html, sql-createdomain.html, sql-altertype.html

Not covered: functions of the script with an argument of a type that the script drops.
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import catalog, own_names, refused_clauses, refused_queries
from preflight.i18n import msg
from preflight.metadata.models import Dependency
from preflight.parser.models import ObjectName, TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

_AT, _C, _OBJ = enums.AlterTableType, enums.ConstrType, enums.ObjectType


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _written(names: Iterable[Any]) -> str:
    return ObjectName(p.sval for p in names)


def _relation(relation: Any) -> str:
    return f"{relation.schemaname}.{relation.relname}" if relation.schemaname else relation.relname


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.CreateDomainStmt):
        _create_domain(c, node)
    elif isinstance(node, ast.AlterDomainStmt):
        _alter_domain(c, node)
    elif isinstance(node, ast.CompositeTypeStmt):
        twice = [n for n, k in Counter(e.colname for e in node.coldeflist or ()).items() if k > 1]
        if twice:
            _fails(c, "NAMED_TWICE", f"{node.typevar.relname} tipinde {twice[0]} alanı birden fazla kez yazılmış", f"The type {node.typevar.relname} has the attribute {twice[0]} more than once")
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == _OBJ.OBJECT_TYPE:
        _alter_composite(c, node)
    elif isinstance(node, ast.RenameStmt) and node.renameType == _OBJ.OBJECT_DOMCONSTRAINT:
        name = c.r.type_name(_written(node.object))
        if not _is_not(c, name, "domain") and _constraint_there(c, name, node.subname) and node.newname in (c.o.domain_constraints.get(name) or ()):
            c.exists(msg(f"{name} üzerinde {node.newname} kısıtı", f"The constraint {node.newname} on {name}"))
    elif isinstance(node, ast.RenameStmt) and node.renameType == _OBJ.OBJECT_ATTRIBUTE:
        _rename_attribute(c, node)
    elif (isinstance(node, ast.RenameStmt) and node.renameType in {_OBJ.OBJECT_TYPE, _OBJ.OBJECT_DOMAIN}) or (
            isinstance(node, ast.AlterObjectSchemaStmt) and node.objectType in {_OBJ.OBJECT_TYPE, _OBJ.OBJECT_DOMAIN}):
        old = c.r.type_name(_written(node.object))
        new = f"{cut(old)[0]}.{node.newname}" if isinstance(node, ast.RenameStmt) else f"{node.newschema}.{cut(old)[2]}"
        there = new in c.o.created_types or (new not in c.o.dropped_types and any(f"{t.schema}.{t.name}" == new for t in c.r.snapshot.types))
        if (there and new != old) or (c.taken(new) and c.kind(new) in {"r", "p", "v", "m", "f"}):
            c.exists(msg(f"{new} tipi", f"The type {new}"))
    elif isinstance(node, ast.DropStmt) and node.removeType == _OBJ.OBJECT_DOMAIN:
        for o in node.objects:
            _is_not(c, c.r.type_name(_written(o.names)), "domain")
    elif isinstance(node, ast.RefreshMatViewStmt):
        _refresh(c, node)
    _unpopulated(c, node)


# --------------------------------------------------------------------------- domains


def _constraint_there(c: "_Check", domain: str, constraint: str | None) -> bool:
    known = c.o.domain_constraints.get(domain)
    if known is None or constraint in known:
        return True
    c.missing(msg(f"{constraint} kısıtı", f"constraint {constraint}"), domain)
    return False


def _kind(c: "_Check", name: str) -> str | None:
    """domain, composite, enum or range; None: not known, or not there."""
    if name in c.o.domain_constraints:
        return "domain"
    if name in c.o.composites:
        return "composite"
    if name in c.o.enum_labels:
        return "enum"
    return None if name in c.o.created_types | c.o.dropped_types else next((t.kind for t in c.r.snapshot.types if f"{t.schema}.{t.name}" == name), None)


def _is_not(c: "_Check", name: str, wanted: str) -> bool:
    found = _kind(c, name)
    if found in {None, "other", wanted}:
        return False
    tr, en = ("domain", "a domain") if wanted == "domain" else ("bileşik bir tip", "a composite type")
    _fails(c, "WRONG_OBJECT_KIND", f"{name} {tr} değil ({found})", f"{name} is not {en} but {'an' if found == 'enum' else 'a'} {found} type")
    return True


def _create_domain(c: "_Check", node: Any) -> None:
    name, base = _written(node.domainname), RawStream()(node.typeName)
    twice = [n for n, k in Counter(x.conname for x in node.constraints or () if x.conname).items() if k > 1]
    if twice:
        _fails(c, "ALREADY_EXISTS", f"{name}: {twice[0]} adı birden fazla kısıta verilmiş", f"{name}: the name {twice[0]} is given to more than one constraint")
    for x in node.constraints or ():
        if x.contype == _C.CONSTR_DEFAULT:
            refused_queries.default(c, name, base, x.raw_expr, stored_now=False)


def _alter_domain(c: "_Check", node: Any) -> None:
    name = c.r.type_name(_written(node.typeName))
    action = node.subtype if isinstance(node.subtype, str) else chr(node.subtype)
    domain = c.r.domain(_written(node.typeName))
    if _is_not(c, name, "domain"):
        return
    if action == "T" and node.def_ is not None and domain is not None:
        refused_queries.default(c, name, domain.base_type, node.def_, stored_now=False)
    elif (action == "X" and not node.missing_ok) or action == "V":
        _constraint_there(c, name, node.name)
    elif action == "C" and node.def_.conname and node.def_.conname in (c.o.domain_constraints.get(name) or ()):
        c.exists(msg(f"{name} üzerinde {node.def_.conname} kısıtı", f"The constraint {node.def_.conname} on {name}"))


# --------------------------------------------------------------------------- composite types


def _alter_composite(c: "_Check", node: Any) -> None:
    name = c.r.type_name(_relation(node.relation))
    fields = refused_clauses.attributes(_queries(c), name)
    if _is_not(c, name, "composite") or fields is None:
        return
    for k in node.cmds:
        if k.subtype == _AT.AT_AddColumn and k.def_.colname in fields:
            c.exists(f"{name}.{k.def_.colname}")
        elif k.subtype in {_AT.AT_DropColumn, _AT.AT_AlterColumnType} and k.name not in fields and not k.missing_ok:
            c.missing(msg(f"{k.name} alanı", f"attribute {k.name}"), name)


def _rename_attribute(c: "_Check", node: Any) -> None:
    from preflight.analyzers.dependents import Root, names

    name = c.r.type_name(_relation(node.relation))
    fields = refused_clauses.attributes(_queries(c), name)
    tables = [r for r in c.o.direct(Root("type", name)) if r.dependency.kind == "table"]
    if _is_not(c, name, "composite"):
        return
    if tables and node.behavior != enums.DropBehavior.DROP_CASCADE:
        _fails(c, "COLUMN_IN_USE", f"{name} tipinden oluşturulmuş tablolar var: {names(tables)}; CASCADE gerekir", f"There are tables of the type {name}: {names(tables)}; it needs CASCADE")
    elif fields is not None and node.subname not in fields:
        c.missing(msg(f"{node.subname} alanı", f"attribute {node.subname}"), name)
    elif fields is not None and node.newname in fields:
        c.exists(f"{name}.{node.newname}")


def _queries(c: "_Check") -> "refused_queries.Queries":
    return refused_queries.Queries(c.r, c.fails, c.report.warn)


# --------------------------------------------------------------------------- materialized views


def _refresh(c: "_Check", node: Any) -> None:
    if not node.concurrent:
        return
    if node.skipData:
        _fails(c, "WRONG_OPTION", "REFRESH ... CONCURRENTLY ile WITH NO DATA birlikte kullanılamaz", "REFRESH ... CONCURRENTLY and WITH NO DATA cannot be used together")
        return
    name = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    if c.kind(name) != "m":
        return
    if name in c.o.unpopulated:
        _fails(c, "NOT_POPULATED", f"{name} henüz doldurulmadı (WITH NO DATA); ilk REFRESH CONCURRENTLY olmadan yapılmalı", f"{name} has no data yet (WITH NO DATA); the first REFRESH has to be without CONCURRENTLY")
    elif _unique_index(c, name) is False:
        _fails(c, "NO_UNIQUE_KEY", f"{name} üzerinde, WHERE'i ve ifadesi olmayan bir unique indeks yok; REFRESH ... CONCURRENTLY bunu ister",
               f"{name} has no unique index on plain columns without a WHERE; REFRESH ... CONCURRENTLY needs one")


def _unique_index(c: "_Check", name: str) -> bool | None:
    """None: not known."""
    made = [n for full, n in c.o.new_indexes.items() if c.o.index_tables.get(full) == name and c.taken(full)]
    if any(n.unique and n.whereClause is None and all(e.name for e in n.indexParams) for n in made):
        return True
    keys = c.o.unique_keys.get(name, [])
    if keys is None:            # something was dropped since
        return None
    if keys:
        return True
    if name in c.o.new_matviews:
        return False
    table = c.table(name)
    if table is None or table.definitions_incomplete:
        return None
    there = {own.first for own in c.o.owned.values()}
    return any(ix.is_unique and not ix.is_partial and None not in ix.columns and ((full := f"{table.schema}.{ix.name}") in there or c.taken(full)) for ix in table.indexes)


def _unpopulated(c: "_Check", node: Any) -> None:
    if not c.o.unpopulated or isinstance(node, (ast.RefreshMatViewStmt, ast.PrepareStmt, ast.ViewStmt)):
        return
    if isinstance(node, ast.CreateTableAsStmt) and node.into.skipData or isinstance(node, ast.ExplainStmt) and c.stmt.statement_type != "EXPLAIN ANALYZE":
        return
    if not isinstance(node, (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt, ast.CreateTableAsStmt, ast.DeclareCursorStmt, ast.CopyStmt, ast.ExplainStmt)):
        return
    for ref in c.stmt.tables_read:
        name = c.r.relation(ref)[0]
        hit = name if name in c.o.unpopulated else next((x for x in under_views(c.o, name) if x in c.o.unpopulated), None)
        if hit is None:
            continue
        if hit == name and _always_reads(node):
            _fails(c, "NOT_POPULATED", f"{hit} WITH NO DATA ile oluşturuldu ve henüz doldurulmadı; okunamaz (önce REFRESH MATERIALIZED VIEW)",
                   f"{hit} was made WITH NO DATA and has not been filled yet; it cannot be read (REFRESH MATERIALIZED VIEW first)")
        else:
            c.report.warn("NOT_POPULATED", msg(f"{hit} WITH NO DATA ile oluşturuldu ve henüz doldurulmadı; sorgu onu okuyorsa ifade hata verir (önce REFRESH MATERIALIZED VIEW).",
                                               f"{hit} was made WITH NO DATA and has not been filled yet; if the query reads it, the statement fails (REFRESH MATERIALIZED VIEW first)."))
        return


def _always_reads(node: Any) -> bool:
    """Whether no part of the query can make the planner leave a table out."""
    from preflight.analyzers.refused_clauses import _all

    outer = {enums.JoinType.JOIN_LEFT, enums.JoinType.JOIN_RIGHT, enums.JoinType.JOIN_FULL}
    return not any(isinstance(n, (ast.WithClause, ast.SubLink)) or (isinstance(n, ast.JoinExpr) and n.jointype in outer)
                   or getattr(n, "whereClause", None) is not None or getattr(n, "havingClause", None) is not None for n in _all(node))


def under_views(o: "ScriptObjects", name: str) -> list[str]:
    """What a view reads, also through other views."""
    found, todo = [], [name]
    while todo:
        at = todo.pop()
        for e in o.edges:
            if e.kind == "view" and e.relation == at and e.on_kind == "relation" and e.on not in found:
                found.append(e.on)
                todo.append(e.on)
    return found


# --------------------------------------------------------------------------- following the script


def note(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    if isinstance(node, ast.CompositeTypeStmt):
        name = resolver.new_name(TableRef(node.typevar.relname, node.typevar.schemaname))
        o.composites[name] = {e.colname: RawStream()(e.typeName) for e in node.coldeflist or ()}
        _uses(o, resolver, "attribute", name, None, o.composites[name].values())
    elif isinstance(node, ast.CreateDomainStmt):
        name = resolver.new_name(TableRef.parse(_written(node.domainname)))
        o.domain_constraints[name] = {}
        for x in node.constraints or ():
            _add_constraint(o, resolver, name, x)
        _uses(o, resolver, "type", name, None, [RawStream()(node.typeName)])
    elif isinstance(node, ast.AlterDomainStmt):
        _note_domain(o, node, resolver)
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == _OBJ.OBJECT_TYPE:
        name = resolver.type_name(_relation(node.relation))
        fields = refused_clauses.attributes(refused_queries.Queries(resolver), name)
        if fields is not None:
            fields = dict(fields)
            for k in node.cmds:
                if k.subtype == _AT.AT_DropColumn:
                    fields.pop(k.name, None)
                elif k.subtype in {_AT.AT_AddColumn, _AT.AT_AlterColumnType}:
                    fields[k.name or k.def_.colname] = RawStream()(k.def_.typeName)
        o.composites[name] = fields
    elif isinstance(node, ast.RenameStmt):
        _note_rename(o, node, resolver)
    elif isinstance(node, ast.AlterObjectSchemaStmt) and node.objectType in {_OBJ.OBJECT_TYPE, _OBJ.OBJECT_DOMAIN}:
        old = resolver.type_name(_written(node.object))
        _renamed(o, resolver, old, f"{node.newschema}.{cut(old)[2]}")
    elif isinstance(node, ast.CreateTableAsStmt) and node.objtype == _OBJ.OBJECT_MATVIEW:
        name = resolver.new_name(TableRef(node.into.rel.relname, node.into.rel.schemaname))
        o.new_matviews.add(name)
        (o.unpopulated.add if node.into.skipData else o.unpopulated.discard)(name)
    elif isinstance(node, ast.RefreshMatViewStmt):
        name = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        (o.unpopulated.add if node.skipData else o.unpopulated.discard)(name)


def _note_domain(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    name = resolver.type_name(_written(node.typeName))
    action = node.subtype if isinstance(node.subtype, str) else chr(node.subtype)
    known = o.domain_constraints.get(name)
    if known is None:
        return
    if action == "X":
        o.domain_constraints[name] = {n: k for n, k in known.items() if n != node.name}
    elif action == "C":
        _add_constraint(o, resolver, name, node.def_)
    elif action == "N":
        o.domain_constraints[name] = {n: k for n, k in known.items() if k != "n"}
    elif action == "O" and "n" not in known.values():
        o.domain_constraints[name] = {**known, _free(o, resolver, name, "not_null"): "n"}


def _note_rename(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    if node.renameType == _OBJ.OBJECT_DOMCONSTRAINT:
        name = resolver.type_name(_written(node.object))
        if (known := o.domain_constraints.get(name)) is not None:
            o.domain_constraints[name] = {node.newname if n == node.subname else n: k for n, k in known.items()}
    elif node.renameType == _OBJ.OBJECT_ATTRIBUTE:
        name = resolver.type_name(_relation(node.relation))
        fields = refused_clauses.attributes(refused_queries.Queries(resolver), name)
        o.composites[name] = {node.newname if n == node.subname else n: t for n, t in fields.items()} if fields is not None else None
    elif node.renameType in {_OBJ.OBJECT_TYPE, _OBJ.OBJECT_DOMAIN}:
        old = resolver.type_name(_written(node.object))
        _renamed(o, resolver, old, f"{cut(old)[0]}.{node.newname}")
    elif node.renameType == _OBJ.OBJECT_MATVIEW or (node.renameType == _OBJ.OBJECT_TABLE and node.relation is not None):
        old = resolver.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        for names in (o.unpopulated, o.new_matviews):
            if old in names:
                names.discard(old)
                names.add(f"{cut(old)[0]}.{node.newname}")


def _renamed(o: "ScriptObjects", resolver: "Resolver", old: str, new: str) -> None:
    """Called before the edges get the new name."""
    if (fields := refused_clauses.attributes(refused_queries.Queries(resolver), old)) is not None or old in o.composites:
        o.composites[new] = fields
        o.composites.pop(old, None)
    if old in o.domain_constraints:
        o.domain_constraints[new] = o.domain_constraints.pop(old)


def _add_constraint(o: "ScriptObjects", resolver: "Resolver", domain: str, x: Any) -> None:
    label = {_C.CONSTR_CHECK: "check", _C.CONSTR_NOTNULL: "not_null"}.get(x.contype)
    known = o.domain_constraints[domain]
    if label is None or known is None:
        return
    if label != "not_null" or "n" not in known.values():
        o.domain_constraints[domain] = {**known, x.conname or _free(o, resolver, domain, label): "c" if label == "check" else "n"}


def _free(o: "ScriptObjects", resolver: "Resolver", domain: str, label: str) -> str:
    schema, _, bare = cut(domain)
    taken, n = own_names.constraints_in(o, resolver, schema) | {k for d, names in o.domain_constraints.items() if d.startswith(f"{schema}.") for k in names or ()}, 0
    while (name := own_names.object_name(bare, None, f"{label}{n or ''}")) in taken:
        n += 1
    return name


def _uses(o: "ScriptObjects", resolver: "Resolver", kind: str, name: str, relation: str | None, types: Iterable[str | None]) -> None:
    for wanted in dict.fromkeys(filter(None, (used_type(o, resolver, t) for t in types))):
        o.edges.append(Dependency(kind, name, relation, *wanted))


def used_type(o: "ScriptObjects", resolver: "Resolver", type_name: str | None) -> tuple[str, str] | None:
    """("type", name) or ("row type", table) for a type that is not PostgreSQL's."""
    if not type_name:
        return None
    text = type_name.split("[")[0].strip()
    if (catalog.type_of(text, resolver) or "enum:") in catalog.types() and resolver.domain(text) is None:
        return None
    name = resolver.type_name(text)
    if name in o.created_types or (any(f"{t.schema}.{t.name}" == name for t in resolver.snapshot.types) and name not in o.dropped_types):
        return "type", name
    relation = resolver.relation(TableRef.parse(text.replace('"', "")))[0]
    return ("row type", relation) if o.exists(relation, resolver) and o.kind_of(relation, resolver) in {"r", "p", "v", "m", "f"} else None


def sync(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """Called when a statement has been noted: which types the columns and views of the script use now."""
    for table, types in o.types.items():
        before = o.typed.get(table)
        if types is before:
            continue
        o.typed = {**o.typed, table: types}
        if table not in o.created and before is None:       # one of the snapshot: only what is new
            found = resolver.table(table)
            before = {c.name: c.type for c in found.columns} if found is not None else {}
        changed = [c for c, t in types.items() if (before or {}).get(c) != t]
        o.edges = [e for e in o.edges if not (e.kind == "column" and e.relation == table and e.on_kind in {"type", "row type"} and e.name in changed)]
        if o.kind_of(table, resolver) in {"r", "p", "f"}:
            for column in changed:
                _uses(o, resolver, "column", column, table, [types[column]])
    if isinstance(node, ast.ViewStmt) or (isinstance(node, ast.CreateTableAsStmt) and node.objtype == _OBJ.OBJECT_MATVIEW):
        ref = node.view if isinstance(node, ast.ViewStmt) else node.into.rel
        if ref.relpersistence != "t":
            name = resolver.new_name(TableRef(ref.relname, ref.schemaname))
            named = [RawStream()(n) for n in refused_clauses._all(node.query) if isinstance(n, ast.TypeName)]
            _uses(o, resolver, "view" if isinstance(node, ast.ViewStmt) else "materialized view", ref.relname, name, [*named, *(o.types.get(name) or {}).values()])


__all__ = ["check", "note", "sync", "under_views", "used_type"]
