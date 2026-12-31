"""Statements about other objects that PostgreSQL refuses: GRANT of a privilege the object does not have, COMMENT ON something
that is not there or is of another kind, CREATE STATISTICS, RULE, TRIGGER, FUNCTION and PUBLICATION whose parts do not go together.

Part of refused.py, with the same limits. Measured on PostgreSQL 18 (tests/test_against_postgres.py).
Not covered: the bodies of functions (the shadow database finds those) and who may do it.
https://www.postgresql.org/docs/18/ddl-priv.html, sql-comment.html, sql-createstatistics.html, sql-createrule.html,
sql-createtrigger.html, sql-createfunction.html, sql-createpublication.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import catalog, refused_calls, refused_index, refused_queries, refused_shape
from preflight.i18n import msg
from preflight.metadata.models import Dependency
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

_OBJ, _MODE, _PUB = enums.ObjectType, enums.FunctionParameterMode, enums.PublicationObjSpecType
_KINDS = {"r": ("bir tablo", "a table"), "p": ("bir tablo", "a table"), "v": ("bir view", "a view"), "m": ("bir materialized view", "a materialized view"),
          "f": ("bir foreign table", "a foreign table"), "S": ("bir sequence", "a sequence"), "i": ("bir indeks", "an index")}
_COMMENTS = {_OBJ.OBJECT_TABLE: "rp", _OBJ.OBJECT_VIEW: "v", _OBJ.OBJECT_MATVIEW: "m", _OBJ.OBJECT_INDEX: "i", _OBJ.OBJECT_SEQUENCE: "S", _OBJ.OBJECT_FOREIGN_TABLE: "f"}
_TABLE = {"select", "insert", "update", "delete", "truncate", "references", "trigger", "maintain"}
_PRIVILEGES = {
    _OBJ.OBJECT_TABLE: _TABLE | {"usage"}, _OBJ.OBJECT_SEQUENCE: {"select", "update", "usage"}, _OBJ.OBJECT_SCHEMA: {"create", "usage"},
    _OBJ.OBJECT_DATABASE: {"create", "temporary", "temp", "connect"}, _OBJ.OBJECT_TABLESPACE: {"create"}, _OBJ.OBJECT_LARGEOBJECT: {"select", "update"},
    **dict.fromkeys([_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE, _OBJ.OBJECT_ROUTINE], {"execute"}),
    **dict.fromkeys([_OBJ.OBJECT_LANGUAGE, _OBJ.OBJECT_TYPE, _OBJ.OBJECT_DOMAIN, _OBJ.OBJECT_FDW, _OBJ.OBJECT_FOREIGN_SERVER], {"usage"}),
}
_COLUMN = {"select", "insert", "update", "references"}
_INSERT, _DELETE, _UPDATE, _TRUNCATE, _BEFORE, _INSTEAD = 4, 8, 16, 32, 2, 64      # src/include/catalog/pg_trigger.h
_COMMANDS = enums.CmdType
_ROUTINES = {_OBJ.OBJECT_FUNCTION, _OBJ.OBJECT_PROCEDURE}


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.GrantStmt):
        _grant(c, node)
    elif isinstance(node, ast.CommentStmt):
        _comment(c, node)
    elif isinstance(node, ast.CreateStatsStmt):
        _statistics(c, node)
    elif isinstance(node, ast.RuleStmt):
        _rule(c, node)
    elif isinstance(node, ast.CreateTrigStmt):
        _trigger(c, node)
    elif isinstance(node, ast.CreateFunctionStmt):
        _function(c, node)
    elif isinstance(node, (ast.CreatePublicationStmt, ast.AlterPublicationStmt)):
        _publication(c, node)
    elif isinstance(node, (ast.CreateSchemaStmt, ast.CreateRoleStmt, ast.CreateTableSpaceStmt)):
        name = getattr(node, {ast.CreateSchemaStmt: "schemaname", ast.CreateRoleStmt: "role", ast.CreateTableSpaceStmt: "tablespacename"}[type(node)])
        if name and name.startswith("pg_"):
            _fails(c, "NOT_ALLOWED_HERE", f"pg_ ile başlayan adlar ({name}) PostgreSQL'e ayrılmıştır", f"Names that begin with pg_ ({name}) are reserved for PostgreSQL")
    elif isinstance(node, (ast.DropStmt, ast.AlterFunctionStmt, ast.RenameStmt, ast.AlterOwnerStmt)):
        kind = getattr(node, "removeType", None) or getattr(node, "renameType", None) or getattr(node, "objectType", None) or getattr(node, "objtype", None)
        if kind in _ROUTINES and not getattr(node, "missing_ok", False):
            objects = node.objects if isinstance(node, ast.DropStmt) else [node.func if isinstance(node, ast.AlterFunctionStmt) else node.object]
            _functions_there(c, objects, kind == _OBJ.OBJECT_PROCEDURE)


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _name(c: "_Check", relation: Any) -> str:
    return c.r.relation(TableRef(relation.relname, relation.schemaname))[0]


def _is_not(c: "_Check", name: str, wanted: str, operation: str) -> bool:
    """Whether a relation is certainly of another kind than ``wanted``."""
    kind = c.kind(name)
    if kind not in _KINDS or kind in wanted:
        return False
    tr, en = _KINDS[kind]
    _fails(c, "WRONG_OBJECT_KIND", f"{name} {tr}; {operation} ona uygulanamaz", f"{name} is {en}; {operation} cannot be used on it")
    return True


def _functions_there(c: "_Check", objects: Iterable[Any], procedure: bool = False) -> None:
    queries = refused_queries.Queries(c.r)
    for o in objects or ():
        if not isinstance(o, ast.ObjectWithArgs) or (wrong := refused_calls.named(queries, o, procedure)) is None:
            continue
        name = ".".join(p.sval for p in o.objname)
        if procedure:
            label = f"{name}({', '.join(RawStream()(t) for t in o.objargs or ())})"
            tr, en = (("adında birden fazla prosedür var; argüman tiplerini yazın", f"There are several procedures named {name}; write the argument types") if wrong == "several"
                      else ("prosedürü yok (aynı adla başka argümanlı olanı var)", f"There is no procedure {label} (there is one with that name and other arguments)"))
            _fails(c, "NOT_UNIQUE" if wrong == "several" else "DOES_NOT_EXIST", f"{name if wrong == 'several' else label} {tr}", en)
        elif wrong == "several":
            _fails(c, "NOT_UNIQUE", f"{name} adında birden fazla fonksiyon var; argüman tiplerini yazın", f"There are several functions named {name}; write the argument types")
        else:
            label = f"{name}({', '.join(RawStream()(t) for t in o.objargs or ())})"
            _fails(c, "DOES_NOT_EXIST", f"{label} fonksiyonu yok (aynı adla başka argümanlı olanı var)", f"There is no function {label} (there is one with that name and other arguments)")


# ----------------------------------------------------------------- GRANT and COMMENT


def _grant(c: "_Check", node: Any) -> None:
    allowed = _PRIVILEGES.get(node.objtype)
    if node.targtype != enums.GrantTargetType.ACL_TARGET_OBJECT or allowed is None:
        return
    word = "GRANT" if node.is_grant else "REVOKE"
    relations = [o for o in node.objects or () if isinstance(o, ast.RangeVar)]
    sequence = node.objtype == _OBJ.OBJECT_SEQUENCE
    if sequence and any([_is_not(c, _name(c, r), "S", f"{word} ... ON SEQUENCE") for r in relations]):
        return
    for p in node.privileges or ():
        if p.priv_name is None:
            continue
        what = p.priv_name.upper()
        wrong = p.priv_name not in allowed or (p.cols and p.priv_name not in _COLUMN)
        if not wrong and p.priv_name == "usage" and node.objtype == _OBJ.OBJECT_TABLE:         # may be a sequence
            wrong = any(c.kind(_name(c, r)) in {"r", "p", "v", "m", "f"} for r in relations)
        if wrong:
            kind = msg("bir kolona", "a column") if p.cols else {_OBJ.OBJECT_TABLE: msg("bir tabloya", "a table"), _OBJ.OBJECT_SEQUENCE: msg("bir sequence'e", "a sequence"),
                                                                _OBJ.OBJECT_SCHEMA: msg("bir şemaya", "a schema")}.get(node.objtype, msg("bu tür bir nesneye", "an object of this kind"))
            _fails(c, "WRONG_OPTION", f"{what} yetkisi {kind} verilemez", f"The privilege {what} cannot be given on {kind}")
    _functions_there(c, node.objects, node.objtype == _OBJ.OBJECT_PROCEDURE)


def _comment(c: "_Check", node: Any) -> None:
    kind, target = node.objtype, node.object
    if isinstance(target, ast.ObjectWithArgs):
        if kind in _ROUTINES:
            _functions_there(c, [target], kind == _OBJ.OBJECT_PROCEDURE)
        return
    parts = [p.sval for p in target if isinstance(p, ast.String)] if isinstance(target, (list, tuple)) else []
    if not parts:
        return
    if kind in _COMMENTS:
        _is_not(c, c.r.relation(TableRef(parts[-1], parts[-2] if len(parts) > 1 else None))[0], _COMMENTS[kind], f"COMMENT ON {kind.name.removeprefix('OBJECT_').replace('MATVIEW', 'MATERIALIZED VIEW')}")
        return
    if kind not in {_OBJ.OBJECT_TABCONSTRAINT, _OBJ.OBJECT_TRIGGER, _OBJ.OBJECT_RULE} or len(parts) < 2:
        return
    name, last = c.r.relation(TableRef(parts[-2], parts[-3] if len(parts) > 2 else None))[0], parts[-1]
    table = c.table(name)
    if kind == _OBJ.OBJECT_TABCONSTRAINT:
        c._constraint_exists(name, last)
    elif table is not None and not table.definitions_incomplete:
        word, there = ("TRIGGER", table.triggers) if kind == _OBJ.OBJECT_TRIGGER else ("RULE", table.rules)
        if not c.o.has_named(word, name, last, {x.name for x in there}):
            c.missing(f"{last} {word.lower()}", name)


# ----------------------------------------------------------------- CREATE STATISTICS


def _statistics(c: "_Check", node: Any) -> None:
    relation = node.relations[0] if node.relations and isinstance(node.relations[0], ast.RangeVar) else None
    if relation is None:
        return
    name, elements = _name(c, relation), node.exprs or ()
    if _is_not(c, name, "rpmf", "CREATE STATISTICS"):
        return
    columns = [e.name for e in elements if e.name]
    if not c._columns_exist(name, columns):
        return
    virtual = [x for x in columns if (c.o.state_of(c.r, name, x) or (None,))[0] == "v"]
    if virtual:
        _fails(c, "COLUMN_STATE", f"{name}.{virtual[0]} VIRTUAL üretilen bir kolon; üzerinde istatistik desteklenmiyor", f"{name}.{virtual[0]} is a virtual generated column; statistics on it are not supported")
    unknown = [k.sval for k in node.stat_types or () if k.sval not in {"ndistinct", "dependencies", "mcv"}]
    if unknown:
        _fails(c, "WRONG_OPTION", f"{unknown[0]} diye bir istatistik türü yok (olanlar: ndistinct, dependencies, mcv)",
               f"There is no kind of statistics {unknown[0]} (there are: ndistinct, dependencies, mcv)")
    if len(elements) == 1 and columns:
        _fails(c, "TOO_FEW_VALUES", "CREATE STATISTICS en az iki kolon ya da bir ifade ister", "CREATE STATISTICS needs at least two columns or an expression")
    elif len(elements) == 1 and node.stat_types:
        _fails(c, "WRONG_OPTION", "Tek bir ifade üzerindeki istatistiklere tür verilemez", "Statistics on a single expression cannot be given a kind")
    elif len(elements) > 8:
        _fails(c, "TOO_MANY_VALUES", f"CREATE STATISTICS en çok 8 kolon alır, verilen {len(elements)}", f"CREATE STATISTICS takes at most 8 columns and is given {len(elements)}")
    twice = sorted({x for x in columns if columns.count(x) > 1})
    if twice:
        _fails(c, "NAMED_TWICE", f"CREATE STATISTICS: {twice[0]} kolonu birden fazla kez yazılmış", f"CREATE STATISTICS: the column {twice[0]} is named more than once")
    types = c.o.types_of(c.r.table(name), name)
    if len(elements) > 1:
        for x in columns:
            refused_index.has_class(c, "btree", catalog.type_of(types.get(x), c.r), f"{name}.{x}")


# ----------------------------------------------------------------- rules and triggers


def _of_rows(node: Any) -> list[tuple[str, str | None]]:
    """The columns written as new.x and old.x; None: the whole row."""
    if isinstance(node, (list, tuple)):
        return [x for n in node for x in _of_rows(n)]
    if isinstance(node, ast.ColumnRef):
        first, *rest = node.fields
        if isinstance(first, ast.String) and first.sval in {"new", "old"}:
            return [(first.sval, rest[0].sval if rest and isinstance(rest[0], ast.String) else None)]
        return []
    return [x for attr in node for x in _of_rows(getattr(node, attr))] if isinstance(node, ast.Node) else []


def _rule(c: "_Check", node: Any) -> None:
    name, event = _name(c, node.relation), node.event
    if event == _COMMANDS.CMD_SELECT:
        if c.kind(name) in {"r", "p", "m", "f"}:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} bir view değil; ON SELECT kuralı olamaz", f"{name} is not a view; it cannot have an ON SELECT rule")
        return
    if c.kind(name) in {"m", "S", "i", "f"}:
        _is_not(c, name, "rpv", "CREATE RULE")
        return
    used = _of_rows([node.whereClause, node.actions])
    without = {_COMMANDS.CMD_INSERT: "old", _COMMANDS.CMD_DELETE: "new"}.get(event)
    if any(row == without for row, _ in used):
        word = event.name.removeprefix("CMD_")
        _fails(c, "NOT_ALLOWED_HERE", f"ON {word} kuralı {without.upper()} kullanamaz", f"An ON {word} rule cannot use {without.upper()}")
        return
    c._columns_exist(name, [x for _, x in used if x])


def _trigger(c: "_Check", node: Any) -> None:
    name, events, table = _name(c, node.relation), node.events, c.table(_name(c, node.relation))
    if node.whenClause is not None:
        used = _of_rows(node.whenClause)
        if not node.row and used:
            _fails(c, "NOT_ALLOWED_HERE", "FOR EACH STATEMENT trigger'ının WHEN koşulu kolon kullanamaz", "The WHEN of a FOR EACH STATEMENT trigger cannot use columns")
            return
        for row, event, word in (("old", _INSERT, "INSERT"), ("new", _DELETE, "DELETE")):
            if events & event and any(r == row for r, _ in used):
                _fails(c, "NOT_ALLOWED_HERE", f"{word} trigger'ının WHEN koşulu {row.upper()} kullanamaz", f"The WHEN of {'an' if word[0] in 'IU' else 'a'} {word} trigger cannot use {row.upper()}")
                return
        if c._columns_exist(name, [x for _, x in used if x]):
            refused_queries.trigger_condition(c, name, node.whenClause)
    tables = node.transitionRels or ()
    if not tables:
        return
    word = "REFERENCING ... TABLE"
    if node.timing & (_BEFORE | _INSTEAD):
        _fails(c, "NOT_ALLOWED_HERE", f"{word} yalnızca AFTER trigger'larında olur", f"{word} is only for AFTER triggers")
    elif events & _TRUNCATE:
        _fails(c, "NOT_ALLOWED_HERE", f"TRUNCATE trigger'ında {word} olamaz", f"A TRUNCATE trigger cannot have {word}")
    elif (events & (_INSERT | _DELETE | _UPDATE)).bit_count() > 1:
        _fails(c, "NOT_ALLOWED_HERE", f"Birden fazla olaylı bir trigger'da {word} olamaz", f"A trigger for more than one event cannot have {word}")
    elif node.columns:
        _fails(c, "NOT_ALLOWED_HERE", f"Kolon listeli bir trigger'da {word} olamaz", f"A trigger with a column list cannot have {word}")
    elif any(t.isNew for t in tables) and not events & (_INSERT | _UPDATE):
        _fails(c, "NOT_ALLOWED_HERE", "NEW TABLE yalnızca INSERT ve UPDATE trigger'larında olur", "NEW TABLE is only for INSERT and UPDATE triggers")
    elif any(not t.isNew for t in tables) and not events & (_DELETE | _UPDATE):
        _fails(c, "NOT_ALLOWED_HERE", "OLD TABLE yalnızca DELETE ve UPDATE trigger'larında olur", "OLD TABLE is only for DELETE and UPDATE triggers")
    elif node.row and table is not None and name not in c.o.detached and (table.kind == "p" or table.parent):
        _fails(c, "NOT_ALLOWED_HERE", f"{name} bölümlenmiş bir tablo, bir bölüm ya da alt tablo; FOR EACH ROW trigger'ında {word} olamaz",
               f"{name} is a partitioned table, a partition or a child table; its FOR EACH ROW trigger cannot have {word}")


# ----------------------------------------------------------------- functions and publications


def _function(c: "_Check", node: Any) -> None:
    given = {o.defname for o in node.options or ()}
    what = msg("Prosedür", "The procedure") if node.is_procedure else msg("Fonksiyon", "The function")
    name = f"{what} {'.'.join(p.sval for p in node.funcname)}"
    if "language" not in given and node.sql_body is None:
        _fails(c, "WRONG_OPTION", f"{name}: LANGUAGE verilmemiş", f"{name} is given no LANGUAGE")
    if "as" not in given and node.sql_body is None:
        _fails(c, "WRONG_OPTION", f"{name}: gövdesi verilmemiş", f"{name} is given no body")
    parameters = node.parameters or ()
    if not node.is_procedure and node.returnType is None and not any(p.mode in {_MODE.FUNC_PARAM_OUT, _MODE.FUNC_PARAM_INOUT} for p in parameters):
        _fails(c, "WRONG_OPTION", f"{name}: dönüş tipi (RETURNS) verilmemiş", f"{name} is given no result type (RETURNS)")
    inputs = [p for p in parameters if p.mode not in {_MODE.FUNC_PARAM_OUT, _MODE.FUNC_PARAM_TABLE}]
    defaults = [p.defexpr is not None for p in inputs if p.mode != _MODE.FUNC_PARAM_VARIADIC]
    if sorted(defaults) != defaults:
        _fails(c, "WRONG_OPTION", f"{name}: varsayılan değeri olan bir parametreden sonrakilerin de olmalı", f"{name}: the parameters after one with a default need defaults too")
    for group in (inputs, [p for p in parameters if p.mode not in {_MODE.FUNC_PARAM_IN, _MODE.FUNC_PARAM_VARIADIC, _MODE.FUNC_PARAM_DEFAULT}]):
        names = [p.name for p in group if p.name]
        if len(names) > len(set(names)):
            twice = next(x for x in names if names.count(x) > 1)
            _fails(c, "NAMED_TWICE", f"{name}: {twice} parametresi birden fazla kez yazılmış", f"{name}: the parameter {twice} is named more than once")
            return


def _publication(c: "_Check", node: Any) -> None:
    for o in node.options or ():
        value = getattr(o.arg, "sval", None)
        if o.defname not in {"publish", "publish_via_partition_root", "publish_generated_columns"}:
            _fails(c, "WRONG_OPTION", f"Publication'ların {o.defname} diye bir parametresi yok", f"Publications have no parameter {o.defname}")
        elif o.defname == "publish" and value is not None:
            wrong = [x.strip() for x in value.split(",") if x.strip() and x.strip().lower() not in {"insert", "update", "delete", "truncate"}]
            if wrong:
                _fails(c, "WRONG_OPTION", f"publish = '{wrong[0]}' geçersiz (olabilecekler: insert, update, delete, truncate)",
                       f"publish = '{wrong[0]}' is not valid (allowed: insert, update, delete, truncate)")
    if isinstance(node, ast.AlterPublicationStmt) and node.pubname in c.o.publications and node.pubobjects:
        every, tables = c.o.publications[node.pubname]
        named = [_name(c, x.pubtable.relation) for x in node.pubobjects if x.pubtable is not None]
        if every:
            _fails(c, "NOT_ALLOWED_HERE", f"{node.pubname} FOR ALL TABLES; ona tablo eklenemez ve çıkarılamaz", f"{node.pubname} is FOR ALL TABLES; tables cannot be added to it or dropped from it")
            return
        if node.action == enums.AlterPublicationAction.AP_AddObjects and (twice := [n for n in named if n in tables]):
            c.exists(msg(f"{node.pubname} publication'ında {twice[0]}", f"{twice[0]} in the publication {node.pubname}"))
        if node.action == enums.AlterPublicationAction.AP_DropObjects and (lost := [n for n in named if n not in tables]):
            c.missing(msg(f"{lost[0]} tablosu", f"table {lost[0]}"), node.pubname)
    if isinstance(node, ast.AlterPublicationStmt) and node.action == enums.AlterPublicationAction.AP_DropObjects:
        return
    objects = node.pubobjects or ()
    schemas = any(o.pubobjtype in {_PUB.PUBLICATIONOBJ_TABLES_IN_SCHEMA, _PUB.PUBLICATIONOBJ_TABLES_IN_CUR_SCHEMA} for o in objects)
    for table in (o.pubtable for o in objects if o.pubtable is not None):
        name = _name(c, table.relation)
        if _is_not(c, name, "rp", "CREATE PUBLICATION"):
            continue
        found = c.table(name)
        if found is not None and found.persistence == "u" and name not in c.o.persistence_changed:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} UNLOGGED bir tablo; publication'a eklenemez", f"{name} is an unlogged table; it cannot be in a publication")
        columns = [x.sval for x in table.columns or ()]
        used = {n.fields[-1].sval for n in refused_shape.nodes(table.whereClause) if isinstance(n, ast.ColumnRef) and isinstance(n.fields[-1], ast.String)}
        c._columns_exist(name, [*columns, *used])
        virtual = [x for x in columns if (c.o.state_of(c.r, name, x) or (None,))[0] == "v"]
        if virtual:
            _fails(c, "COLUMN_STATE", f"{name}.{virtual[0]} VIRTUAL üretilen bir kolon; publication'ın kolon listesinde olamaz",
                   f"{name}.{virtual[0]} is a virtual generated column; it cannot be in the column list of a publication")
        if columns and schemas:
            _fails(c, "NOT_ALLOWED_HERE", f"{name} için kolon listesi, TABLES IN SCHEMA olan bir publication'da verilemez", f"{name} cannot have a column list in a publication with TABLES IN SCHEMA")


def _note_columns(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """A publication depends on the columns of its column lists and of its WHERE conditions."""
    kinds, given = enums.AlterPublicationAction, node.pubobjects or ()
    named = {_table_of(resolver, x.pubtable): x.pubtable for x in given if x.pubtable is not None}
    if isinstance(node, ast.AlterPublicationStmt) and given and node.action != kinds.AP_AddObjects:
        every = node.action == kinds.AP_SetObjects
        o.edges = [e for e in o.edges if (e.kind, e.name) != ("publication", node.pubname) or not (every or e.relation in named)]
        if not every:
            return
    for table, written in named.items():
        used = [n.fields[-1].sval for n in refused_shape.nodes(written.whereClause) if isinstance(n, ast.ColumnRef) and isinstance(n.fields[-1], ast.String)]
        o.edges += [Dependency("publication", node.pubname, table, "relation", table, column)
                    for column in dict.fromkeys([*(x.sval for x in written.columns or ()), *used])]


def _table_of(resolver: "Resolver", written: Any) -> str:
    return resolver.relation(TableRef(written.relation.relname, written.relation.schemaname))[0]


def note(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """The tables that a publication of the script names."""
    if o.publications and o.dropped:
        o.publications = {n: (every, tables - (o.dropped - o.created)) for n, (every, tables) in o.publications.items()}
    if isinstance(node, (ast.CreatePublicationStmt, ast.AlterPublicationStmt)):
        _note_columns(o, node, resolver)
        named = frozenset(resolver.relation(TableRef(x.pubtable.relation.relname, x.pubtable.relation.schemaname))[0] for x in node.pubobjects or () if x.pubtable is not None)
        if isinstance(node, ast.CreatePublicationStmt):
            o.publications[node.pubname] = bool(node.for_all_tables), named
        elif node.pubname in o.publications and node.pubobjects:
            every, tables = o.publications[node.pubname]
            kinds = enums.AlterPublicationAction
            o.publications[node.pubname] = every, tables | named if node.action == kinds.AP_AddObjects else tables - named if node.action == kinds.AP_DropObjects else named
    elif isinstance(node, ast.DropStmt) and node.removeType == _OBJ.OBJECT_PUBLICATION:
        for x in node.objects:
            o.publications.pop(x.sval, None)
    elif isinstance(node, ast.RenameStmt) and node.renameType == _OBJ.OBJECT_PUBLICATION and node.object.sval in o.publications:
        o.publications[node.newname] = o.publications.pop(node.object.sval)


__all__ = ["check", "note"]
