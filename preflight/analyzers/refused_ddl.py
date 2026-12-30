"""DDL that PostgreSQL refuses because of its options: a sequence whose limits contradict each other, a generated column that
uses another one or a function that is not IMMUTABLE, a key on a virtual column, INHERITS from something that cannot be a
parent, the labels of an enum.

Part of refused.py, with the same limits. Measured on PostgreSQL 18 (tests/test_against_postgres.py).
Indexes, keys and storage are in refused_index.py, GRANT, COMMENT and other objects in refused_options.py. Not covered: names of
collations and the value a sequence has reached.
https://www.postgresql.org/docs/18/sql-createsequence.html, sql-altersequence.html, ddl-generated-columns.html, ddl-inherit.html
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums, parse_sql
from pglast.stream import RawStream

from preflight.analyzers import functions, literals, refused_queries
from preflight.i18n import msg
from preflight.metadata.models import Dependency
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.refused import _Check
    from preflight.analyzers.resolver import Resolver

_AT, _CONSTR = enums.AlterTableType, enums.ConstrType
_VIRTUAL_KEYS = {_CONSTR.CONSTR_PRIMARY: "PRIMARY KEY", _CONSTR.CONSTR_UNIQUE: "UNIQUE", _CONSTR.CONSTR_FOREIGN: "FOREIGN KEY"}
_LIKE = enums.TableLikeOption
State = tuple[str | None, str | None]           # generated: s(tored), v(irtual); identity: a(lways), d (by default)


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, (ast.CreateSeqStmt, ast.AlterSeqStmt)):
        _sequence(c, node)
    elif isinstance(node, ast.CreateEnumStmt):
        _enum(c, node)
    elif isinstance(node, ast.CreateStmt):
        _create_table(c, node)
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        _alter_table(c, node)
    elif isinstance(node, ast.IndexStmt):
        name = _name(c.r, node.relation)
        parts = [*(node.indexParams or ()), *(node.indexIncludingParams or ())]
        _virtual(c, name, {p.name for p in parts if p.name} | functions.column_refs([node.whereClause, *(p.expr for p in parts)]),
                 msg("indeks", "an index"))
    elif isinstance(node, ast.InsertStmt):
        _no_partition(c, node)


def _name(resolver: "Resolver", relation: Any) -> str:
    return resolver.relation(TableRef(relation.relname, relation.schemaname))[0]


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


# ----------------------------------------------------------------- sequences


def _number(arg: Any) -> int | None:
    if isinstance(arg, ast.Integer):
        return arg.ival
    return int(arg.fval) if isinstance(arg, ast.Float) and arg.fval.lstrip("-").isdigit() else None


def _sequence(c: "_Check", node: Any) -> None:
    create = isinstance(node, ast.CreateSeqStmt)
    given = {o.defname: o.arg for o in node.options or ()}
    name = c.r.new_name(TableRef(node.sequence.relname, node.sequence.schemaname)) if create else _name(c.r, node.sequence)
    if create and node.if_not_exists and c.taken(name):
        return
    base = None
    if not create and name not in c.o.created | c.o.sequences_altered:
        found = next((s for s in c.r.snapshot.sequences or () if f"{s.schema}.{s.name}" == name), None)
        base = found and _Limits(found.data_type, found.increment, found.min_value, found.max_value, found.start)
    limits(c, name, given, base, create)
    owner = [p.sval for p in given.get("owned_by") or ()]
    if len(owner) == 1 and owner != ["none"]:
        _fails(c, "INVALID_OPTION", f"{name}: OWNED BY tablo.kolon biçiminde yazılır", f"{name}: OWNED BY takes table.column")
    elif len(owner) > 1:
        table = c.r.relation(TableRef(owner[-2], owner[-3] if len(owner) > 2 else None))[0]
        c._not_there(table)
        c._columns_exist(table, [owner[-1]])
        if c.kind(table) is not None and "pg_temp" not in name and table.rpartition(".")[0] != name.rpartition(".")[0] and (create or base is not None):
            _fails(c, "INVALID_OPTION", f"{name} ile {table} aynı şemada değil; OWNED BY bunu gerektirir", f"{name} and {table} are not in the same schema, which OWNED BY needs")


class _Limits:
    def __init__(self, data_type: str = "bigint", increment: int | None = None, low: int | None = None, high: int | None = None, start: int | None = None) -> None:
        self.type, self.increment, self.low, self.high, self.start = data_type, increment, low, high, start


def limits(c: "_Check", name: str, given: dict[str, Any], base: _Limits | None, create: bool, type_name: str = "bigint") -> None:
    """The checks of init_params (src/backend/commands/sequence.c). ``base``: the sequence as it is; None with ``create`` False:
    not known, and only what the statement itself says is compared."""
    now = _Limits(type_name) if create else base or _Limits(type_name)
    known = create or base is not None

    def bad(tr: str, en: str) -> None:
        _fails(c, "INVALID_OPTION", f"{name}: {tr}", f"{name}: {en}")

    if given.get("as") is not None:
        wanted = literals.describe(RawStream()(given["as"]), c.r)
        if wanted is None:
            return
        if wanted.name not in literals.INTEGERS:
            bad(f"sequence tipi smallint, integer ya da bigint olabilir, {wanted.name} olamaz", f"the type of a sequence is smallint, integer or bigint, not {wanted.name}")
            return
        old, new = literals.INTEGERS[now.type], literals.INTEGERS[wanted.name]
        # a limit that is the one of the old type becomes the one of the new type
        now = _Limits(wanted.name, now.increment, now.low if now.low != -(1 << old) else -(1 << new), now.high if now.high != (1 << old) - 1 else (1 << new) - 1, now.start)
    size = literals.INTEGERS.get(now.type)
    if size is None:
        return
    values = {k: _number(v) for k, v in given.items() if k in {"increment", "maxvalue", "minvalue", "start", "restart", "cache"}}
    if any(v is not None and values[k] is None for k, v in given.items() if k in values):
        return
    beyond = next((v for v in values.values() if v is not None and not -(1 << 63) <= v < 1 << 63), None)
    if beyond is not None:
        bad(f"{beyond} bigint aralığının dışında", f"{beyond} is out of range for bigint")
        return
    if values.get("increment") == 0:
        bad("INCREMENT sıfır olamaz", "INCREMENT cannot be zero")
        return
    if values.get("cache") is not None and values["cache"] <= 0:
        bad("CACHE sıfırdan büyük olmalı", "CACHE has to be greater than zero")
        return
    step = values.get("increment") or now.increment or (1 if create else None)
    low, high = now.low, now.high
    if "maxvalue" in given or (create and high is None):
        high = values.get("maxvalue")
        high = high if high is not None else None if step is None else (1 << size) - 1 if step > 0 else -1
    if "minvalue" in given or (create and low is None):
        low = values.get("minvalue")
        low = low if low is not None else None if step is None else 1 if step > 0 else -(1 << size)
    if known or "as" in given:
        for what, value in (("MAXVALUE", high), ("MINVALUE", low)):
            if value is not None and not -(1 << size) <= value < 1 << size:
                bad(f"{what} ({value}), {now.type} tipinin aralığı dışında", f"{what} ({value}) is out of range for the type {now.type}")
                return
    if low is not None and high is not None and low >= high:
        bad(f"MINVALUE ({low}), MAXVALUE değerinden ({high}) küçük olmalı", f"MINVALUE ({low}) has to be less than MAXVALUE ({high})")
        return
    start = values.get("start")
    start = start if start is not None else (low if step is not None and step > 0 else high) if create else now.start
    for what, value in (("START", start), ("RESTART", values.get("restart"))):
        if value is not None and low is not None and value < low:
            bad(f"{what} ({value}), MINVALUE değerinden ({low}) küçük olamaz", f"{what} ({value}) cannot be less than MINVALUE ({low})")
            return
        if value is not None and high is not None and value > high:
            bad(f"{what} ({value}), MAXVALUE değerinden ({high}) büyük olamaz", f"{what} ({value}) cannot be greater than MAXVALUE ({high})")
            return


# ----------------------------------------------------------------- enums


def _enum(c: "_Check", node: Any) -> None:
    labels = [v.sval for v in node.vals or ()]
    twice = [x for x, n in Counter(labels).items() if n > 1]
    if twice:
        _fails(c, "NAMED_TWICE", f"'{twice[0]}' etiketi birden fazla kez yazılmış", f"The label '{twice[0]}' is given more than once")
    too_long(c, labels)


def too_long(c: "_Check", labels: Iterable[str | None]) -> None:
    found = next((x for x in labels if x is not None and len(x.encode()) > 63), None)
    if found is not None:
        _fails(c, "INVALID_VALUE", f"'{found[:20]}...' etiketi 63 bayttan uzun", f"The label '{found[:20]}...' is longer than 63 bytes")


# ----------------------------------------------------------------- columns


def _create_table(c: "_Check", node: Any) -> None:
    name = c.r.new_name(TableRef(node.relation.relname, node.relation.schemaname))
    if node.if_not_exists and c.taken(name):
        return
    elements = node.tableElts or ()
    columns = [e for e in elements if isinstance(e, ast.ColumnDef) and e.typeName is not None]
    own = {e.colname: state(e) for e in columns}
    plain = not node.inhRelations and node.ofTypename is None and len([e for e in elements if isinstance(e, ast.TableLikeClause)]) == 0
    types = [(e.colname, RawStream()(e.typeName)) for e in columns] if plain else None
    for e in columns:
        _column(c, name, e, types, lambda x: own.get(x, (None, None)))
        for k in e.constraints or ():
            if k.contype in _VIRTUAL_KEYS and own[e.colname][0] == "v":
                _on_virtual(c, name, [e.colname], _VIRTUAL_KEYS[k.contype])
    for k in elements:
        if isinstance(k, ast.Constraint) and k.contype in _VIRTUAL_KEYS:
            _on_virtual(c, name, [x.sval for x in (*(k.keys or ()), *(k.fk_attrs or ())) if own.get(x.sval, (None, None))[0] == "v"], _VIRTUAL_KEYS[k.contype])
    keys = node.partspec.partParams if node.partspec is not None else ()
    generated = sorted(x for x in {p.name for p in keys if p.name} | functions.column_refs([p.expr for p in keys]) if own.get(x, (None, None))[0])
    if generated:
        _fails(c, "COLUMN_STATE", f"{name}.{generated[0]} üretilen bir kolon; bölümleme anahtarında olamaz",
               f"{name}.{generated[0]} is a generated column; it cannot be in the partition key")
    if node.partbound is None and node.inhRelations:
        _inherits(c, name, node.inhRelations, {e.colname: RawStream()(e.typeName) for e in columns},
                  [k for e in elements for k in ([e] if isinstance(e, ast.Constraint) else e.constraints or () if isinstance(e, ast.ColumnDef) else ())])


def _alter_table(c: "_Check", node: Any) -> None:
    name = _name(c.r, node.relation)
    if c.kind(name) not in {"r", "p", "f", None}:
        return
    added = {k.def_.colname: k.def_ for k in node.cmds if k.subtype == _AT.AT_AddColumn and k.def_.typeName is not None}

    def special(column: str) -> State:
        return state(added[column]) if column in added else c.o.state_of(c.r, name, column) or (None, None)

    here, have = c.o.types_of(c.r.table(name), name), c.columns(name)
    types = [*((x, here.get(x)) for x in have if x not in added), *((x, RawStream()(e.typeName)) for x, e in added.items())] if have is not None else None
    for k in node.cmds:
        if k.subtype == _AT.AT_AddColumn and k.def_.typeName is not None:
            if k.missing_ok and k.def_.colname in (have or ()):
                continue
            _column(c, name, k.def_, types, special)
            for x in k.def_.constraints or ():
                if x.contype in _VIRTUAL_KEYS and state(k.def_)[0] == "v":
                    _on_virtual(c, name, [k.def_.colname], _VIRTUAL_KEYS[x.contype])
        elif k.subtype == _AT.AT_AddConstraint and k.def_.contype in _VIRTUAL_KEYS:
            columns = [x.sval for x in (*(k.def_.keys or ()), *(k.def_.fk_attrs or ()))]
            _on_virtual(c, name, [x for x in columns if special(x)[0] == "v"], _VIRTUAL_KEYS[k.def_.contype])
        elif k.subtype == _AT.AT_SetExpression and special(k.name)[0]:
            _generation(c, name, k.name, here.get(k.name), k.def_, special(k.name)[0], types, special)
        elif k.subtype == _AT.AT_DropExpression and special(k.name)[0] == "v":
            _fails(c, "COLUMN_STATE", f"{name}.{k.name} VIRTUAL üretilen bir kolon; DROP EXPRESSION desteklenmiyor",
                   f"{name}.{k.name} is a virtual generated column; DROP EXPRESSION is not supported for it")
        elif k.subtype in {_AT.AT_AddIdentity, _AT.AT_SetIdentity}:
            add = k.subtype == _AT.AT_AddIdentity
            usage = next((u for u in c.r.snapshot.sequence_usage or () if u.identity and (f"{u.table_schema}.{u.table}", u.column) == (name, k.name)), None)
            base = _Limits(usage.data_type, usage.increment, usage.min_value, usage.max_value) if usage and (name, k.name) not in c.o.altered else None
            type_name = _integer(c, here.get(k.name))
            if type_name is not None:
                limits(c, f"{name}.{k.name}", {o.defname: o.arg for o in (k.def_.options if add else k.def_) or ()}, None if add else base, add, type_name)


def _integer(c: "_Check", type_name: str | None) -> str | None:
    t = literals.describe(type_name, c.r)
    return t.name if t is not None and t.name in literals.INTEGERS else None


def state(column: Any) -> State:
    """What ADD COLUMN or CREATE TABLE says about a column."""
    kinds = {k.contype: k for k in column.constraints or ()}
    generated, identity = kinds.get(_CONSTR.CONSTR_GENERATED), kinds.get(_CONSTR.CONSTR_IDENTITY)
    # "The default is VIRTUAL" (sql-createtable.html)
    return ("s" if generated.generated_kind == "s" else "v") if generated is not None else None, identity.generated_when if identity is not None else None


def _column(c: "_Check", table: str, e: Any, types: Any, special: Any) -> None:
    kinds = {k.contype: k for k in e.constraints or ()}
    where, type_name = f"{table}.{e.colname}", RawStream()(e.typeName)
    given = [text for kind, text in ((_CONSTR.CONSTR_DEFAULT, "DEFAULT"), (_CONSTR.CONSTR_IDENTITY, "IDENTITY"), (_CONSTR.CONSTR_GENERATED, "GENERATED ... AS (...)")) if kind in kinds]
    if len(given) > 1:
        _fails(c, "COLUMN_STATE", f"{where} için {given[0]} ile {given[1]} birlikte verilemez", f"{where} cannot have both {given[0]} and {given[1]}")
        return
    if e.collClause is not None:
        refused_queries.collate(c, type_name)
    identity, generated = kinds.get(_CONSTR.CONSTR_IDENTITY), kinds.get(_CONSTR.CONSTR_GENERATED)
    if identity is not None and (t := literals.describe(type_name, c.r)) is not None:
        if t.name not in literals.INTEGERS:
            _fails(c, "COLUMN_STATE", f"{where}: identity kolonunun tipi smallint, integer ya da bigint olabilir, {type_name} olamaz",
                   f"{where}: the type of an identity column is smallint, integer or bigint, not {type_name}")
        else:
            limits(c, where, {o.defname: o.arg for o in identity.options or ()}, None, True, t.name)
    if generated is not None:
        _generation(c, table, e.colname, type_name, generated.raw_expr, state(e)[0], types, special)


def _generation(c: "_Check", table: str, column: str, type_name: str | None, expression: Any, kind: str | None, types: Any, special: Any) -> None:
    where = f"{table}.{column}"
    if types is not None:
        c._columns_exist(table, functions.column_refs(expression), [x for x, _ in types])
    used = sorted(x for x in functions.column_refs(expression) if x == column or special(x)[0])
    if used:
        _fails(c, "COLUMN_STATE", f"{where} başka bir üretilen kolonu ({used[0]}) kullanamaz" if used[0] != column else f"{where} kendisini kullanamaz",
               f"{where} cannot use a generated column ({used[0]})" if used[0] != column else f"{where} cannot use itself")
        return
    c._immutable([expression], None, where, refused_queries.generated(c, where, table, type_name, expression, types))
    if kind == "v":
        if c.r._user_type(type_name or "") is not None:
            _fails(c, "COLUMN_STATE", f"{where}: VIRTUAL üretilen kolon, kullanıcı tanımlı bir tipte ({type_name}) olamaz; STORED yazın",
                   f"{where}: a virtual generated column cannot have a user-defined type ({type_name}); write STORED")
        own = [".".join(p.sval for p in n.funcname) for n in refused_queries.calls(expression) if _user_function(c, n)]
        if own:
            _fails(c, "COLUMN_STATE", f"{where}: VIRTUAL üretilen kolon, kullanıcı tanımlı bir fonksiyon ({own[0]}) kullanamaz; STORED yazın",
                   f"{where}: a virtual generated column cannot use a user-defined function ({own[0]}); write STORED")


def _user_function(c: "_Check", call: Any) -> bool:
    *schema, name = [p.sval for p in call.funcname]
    known = (c.r.volatility_by_name or {}).get(name, {})
    return bool(known) and (schema[0] in known and schema[0] != "pg_catalog" if schema else "pg_catalog" not in known)


def _virtual(c: "_Check", table: str, columns: Iterable[str], what: str) -> None:
    _on_virtual(c, table, sorted(x for x in columns if (c.o.state_of(c.r, table, x) or (None,))[0] == "v"), what)


def _on_virtual(c: "_Check", table: str, columns: list[str], what: str) -> None:
    if columns:
        _fails(c, "COLUMN_STATE", f"{table}.{columns[0]} VIRTUAL üretilen bir kolon; üzerinde {what} desteklenmiyor (STORED ile olur)",
               f"{table}.{columns[0]} is a virtual generated column; {what} is not supported on it (it is on a STORED one)")


# ----------------------------------------------------------------- parents and partitions


def _inherits(c: "_Check", name: str, parents: Any, own: dict[str, str], given: Any = ()) -> None:
    from preflight.analyzers.dependents import is_temporary

    names = [_name(c.r, p) for p in parents]
    temporary = next((p for p in names if p.startswith("pg_temp.")), None)
    if temporary is not None and not is_temporary(c.stmt):
        _fails(c, "NOT_ALLOWED_HERE", f"{temporary} geçici bir tablo; kalıcı bir tablo ondan INHERITS yapamaz", f"{temporary} is a temporary table; a permanent table cannot inherit from it")
        return
    twice = [x for x, n in Counter(names).items() if n > 1]
    if twice:
        _fails(c, "NAMED_TWICE", f"{twice[0]} INHERITS listesinde birden fazla kez var", f"{twice[0]} is in INHERITS more than once")
        return
    merged: dict[str, tuple[str, str]] = {}
    for parent in names:
        kind, table = c.kind(parent), c.table(parent)
        why = None
        if kind == "p" or parent in c.o.partition_keys:
            why = msg("bölümlenmiş bir tablo", "is a partitioned table")
        elif parent in c.o.bounds or (table is not None and table.is_partition and parent not in c.o.detached):
            why = msg("bir bölüm", "is a partition")
        elif kind in {"v", "m", "S", "i", "c"} or parent in c.o.created_views:
            why = msg("bir tablo değil", "is not a table")
        if why:
            _fails(c, "WRONG_OBJECT_KIND", f"{parent} {why}; ondan INHERITS yapılamaz", f"{parent} {why}; a table cannot inherit from it")
            return
        for column, type_name in c.o.types_of(c.r.table(parent), parent).items():
            if column in merged and differ(c, merged[column][1], type_name):
                _type_conflict(c, name, column, merged[column][1], f"{type_name} ({parent})")
                return
            merged.setdefault(column, (parent, type_name or ""))
    for column, type_name in own.items():
        if column in merged and differ(c, type_name, merged[column][1]):
            _type_conflict(c, name, column, type_name, f"{merged[column][1]} ({merged[column][0]})")
            return
    for k in given or ():
        if k.contype == _CONSTR.CONSTR_CHECK and k.conname:
            different_check(c, name, k.conname, RawStream()(k.raw_expr), names)


def different_check(c: "_Check", table: str, name: str, text: str, others: Iterable[str]) -> bool:
    """A CHECK of a child is merged with that of its parent when both have the same name and condition."""
    for other in others:
        found = c.o.table_constraints.get(other, {}).get(name)
        if found is not None and found.kind == "c" and not found.no_inherit and found.text is not None and found.text != text:
            _fails(c, "ALREADY_EXISTS", f"{table} ve {other} üzerinde {name} adlı CHECK kısıtının koşulları farklı ({text}; {found.text})",
                   f"The CHECK constraint {name} has different conditions on {table} and {other} ({text}; {found.text})")
            return True
    return False


def _type_conflict(c: "_Check", name: str, column: str, one: str, other: str) -> None:
    _fails(c, "COLUMNS_DIFFER", f"{name}.{column} kolonunun tipleri çelişiyor: {one} ve {other}", f"The types of {name}.{column} conflict: {one} and {other}")


def differ(c: "_Check", one: str | None, other: str | None) -> bool:
    """Whether two types are certainly not the same, with their length or precision."""
    a, b = literals.describe(one, c.r), literals.describe(other, c.r)
    if not one or not other or a is None or b is None or c.r._user_type(one) is not None or c.r._user_type(other) is not None:
        return False
    return _key(one, a.name) != _key(other, b.name)


def _key(text: str, name: str) -> tuple:
    node = parse_sql(f"SELECT NULL::{name if text.lower().endswith(('serial', 'serial2', 'serial4', 'serial8')) else text}")[0].stmt.targetList[0].val.typeName
    return node.names[-1].sval, len(node.arrayBounds or ()), tuple(RawStream()(m) for m in node.typmods or ())


def same_not_null(c: "_Check", child: str, parent: str, columns: list[str]) -> None:
    """"The new child must have NOT NULL for the columns that have it in the parent" (sql-altertable.html)."""
    unknown = c.o.not_null_unknown
    if child in unknown or parent in unknown or c.o.opaque:
        return
    for column in columns:
        types = [c.o.types_of(c.r.table(t), t).get(column) for t in (child, parent)]
        need, have = (c.o.emptiness_of(c.r, t, column) for t in (parent, child))
        if None in types or any(c.r.domain(t) is not None for t in types) or need is None or have is None or not need[0] or have[0]:
            continue
        table = c.table(parent)
        if table is None:           # the script made it
            if not any(n.kind == "n" and column in n.columns and not n.no_inherit for n in c.o.table_constraints.get(parent, {}).values()):
                continue
        elif any(k.type == "n" and "NO INHERIT" in (k.definition or "") for k in table.constraints) or (parent, column) in c.o.altered:
            continue
        _fails(c, "COLUMNS_DIFFER", f"{parent}.{column} NOT NULL ama {child}.{column} değil", f"{parent}.{column} is NOT NULL and {child}.{column} is not")
        return


def _no_partition(c: "_Check", node: Any) -> None:
    """A partitioned table that has no partition takes no row."""
    from preflight.analyzers.dependents import bounds_under

    name = _name(c.r, node.relation)
    if node.selectStmt is None or not node.selectStmt.valuesLists or name.startswith("pg_temp."):
        return
    if name in c.o.partition_keys and name in c.o.created and not bounds_under(c.o, c.r, name) and name not in {t.parent for t in c.r.snapshot.tables}:
        _fails(c, "NO_PARTITION", f"{name} tablosunun hiç bölümü yok; satır eklenemez", f"{name} has no partitions; it takes no rows")


# ----------------------------------------------------------------- following the script


def note(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """Called after a statement was analyzed: generated and identity columns, enum labels and sequences as it leaves them."""
    _note_keys(o, node, resolver)
    if isinstance(node, ast.CreateEnumStmt):
        o.enum_labels[resolver.new_name(TableRef.parse(".".join(p.sval for p in node.typeName)))] = tuple(v.sval for v in node.vals or ())
    elif isinstance(node, ast.AlterEnumStmt):
        _note_label(o, node, resolver)
    elif isinstance(node, ast.AlterSeqStmt):
        o.sequences_altered.add(_name(resolver, node.sequence))
    elif isinstance(node, ast.DefineStmt) and node.kind == enums.ObjectType.OBJECT_OPERATOR:
        o.operators_created.add(node.defnames[-1].sval)
    elif isinstance(node, ast.CreateCastStmt):
        o.operators_created.add("cast")
    elif isinstance(node, ast.CreateExtensionStmt):
        o.operators_created.add("extension")
    elif isinstance(node, ast.CreateOpClassStmt):
        o.operators_created.add("class")
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        _note_alter(o, node, resolver)


def _note_keys(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    """The unique constraints and indexes that the script makes."""
    keys = {_CONSTR.CONSTR_PRIMARY, _CONSTR.CONSTR_UNIQUE}

    def add(name: str, columns: Iterable[str] | None) -> None:
        if o.unique_keys.setdefault(name, []) is not None:
            o.unique_keys[name] = None if columns is None else [*o.unique_keys[name], frozenset(columns)]

    def of_column(name: str, e: Any) -> None:
        for k in e.constraints or ():
            if k.contype in keys:
                add(name, [e.colname])

    def of_table(name: str, k: Any) -> None:
        if k.contype in keys and not k.deferrable:
            add(name, [x.sval for x in k.keys or ()] if not k.indexname and not k.without_overlaps else None)

    if isinstance(node, ast.CreateStmt):
        name, elements = _name(resolver, node.relation), node.tableElts or ()
        closed = not node.inhRelations and node.ofTypename is None and not any(isinstance(e, ast.TableLikeClause) for e in elements)
        if node.if_not_exists and name not in o.created:
            return
        o.unique_keys[name] = [] if closed else None
        for e in elements:
            if isinstance(e, (ast.ColumnDef, ast.Constraint)):
                (of_column if isinstance(e, ast.ColumnDef) else of_table)(name, e)
    elif isinstance(node, ast.IndexStmt):
        name = _name(resolver, node.relation)
        if node.idxname:
            o.new_indexes[f"{name.rpartition('.')[0]}.{node.idxname}"] = node
        if node.unique and node.whereClause is None and all(e.name for e in node.indexParams):
            add(name, [e.name for e in node.indexParams])
    elif isinstance(node, ast.AlterTableStmt):
        name = _name(resolver, node.relation)
        for k in node.cmds:
            if k.subtype == _AT.AT_AddColumn:
                of_column(name, k.def_)
            elif k.subtype == _AT.AT_AddConstraint:
                of_table(name, k.def_)
            elif k.subtype in {_AT.AT_DropColumn, _AT.AT_DropConstraint, _AT.AT_AlterConstraint}:
                o.unique_keys[name] = None
    elif isinstance(node, ast.DropStmt) or (isinstance(node, ast.RenameStmt) and node.relation is not None):
        o.unique_keys = dict.fromkeys(o.unique_keys)        # what is left of them is not followed
        if isinstance(node, ast.RenameStmt) and node.renameType == enums.ObjectType.OBJECT_TABLE:
            o.unique_keys[f"{_name(resolver, node.relation).rpartition('.')[0]}.{node.newname}"] = None


def _note_label(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    name = resolver.type_name(".".join(p.sval for p in node.typeName))
    labels = labels_of(o, resolver, name)
    if node.oldVal is None and (labels is None or node.newVal not in labels) and name not in o.created_types:
        # "... the new value cannot be used until after the transaction has been committed" (sql-altertype.html)
        o.new_labels = {**o.new_labels, (name, node.newVal): resolver.in_block}
    elif node.oldVal is not None and (name, node.oldVal) in o.new_labels:
        o.new_labels = {(name, node.newVal) if k == (name, node.oldVal) else k: v for k, v in o.new_labels.items()}
    if labels is not None:
        o.enum_labels[name] = tuple(node.newVal if x == node.oldVal else x for x in labels) if node.oldVal is not None else (
            labels if node.newVal in labels else (*labels, node.newVal))


def labels_of(o: "ScriptObjects", resolver: "Resolver", name: str) -> tuple[str, ...] | None:
    """The labels of an enum at this point of the script; None: not known."""
    if name in o.enum_labels:
        return o.enum_labels[name]
    if name in o.dropped_types or name in o.created_types or name in o.altered_enums:
        return None
    return next((tuple(t.enum_labels) for t in resolver.snapshot.types if f"{t.schema}.{t.name}" == name and t.kind == "enum"), None)


def note_columns(o: "ScriptObjects", name: str, node: Any, resolver: "Resolver") -> None:
    """The columns of a new table."""
    listed: list[str] | None = None if node.inhRelations or node.ofTypename is not None else []
    for e in node.tableElts or ():
        if isinstance(e, ast.ColumnDef):
            o.special[name, e.colname] = state(e)
            _reads(o, name, e.colname, next((k.raw_expr for k in e.constraints or () if k.contype == _CONSTR.CONSTR_GENERATED), None))
            for k in e.constraints or ():
                if k.contype == _CONSTR.CONSTR_DEFAULT:
                    o.edges += [Dependency("default", e.colname, name, "relation", resolver.relation(s)[0])
                                for s in functions.named_sequences(f"SELECT {RawStream()(k.raw_expr)}")]
            listed = [*listed, e.colname] if listed is not None else None
        elif isinstance(e, ast.TableLikeClause):
            source = _name(resolver, e.relation)
            columns = o.columns_of(resolver.table(source), source)
            listed = [*listed, *columns] if listed is not None and columns is not None else None
            if e.options & _LIKE.CREATE_TABLE_LIKE_DEFAULTS:        # the copied nextval() is that of the same sequence
                o.edges += [replace(d, relation=name) for d in o.edges if d.kind == "default" and d.relation == source]
            for column in columns or ():
                old = o.state_of(resolver, source, column)
                if old is not None:
                    o.special[name, column] = (old[0] if e.options & _LIKE.CREATE_TABLE_LIKE_GENERATED else None,
                                               old[1] if e.options & _LIKE.CREATE_TABLE_LIKE_IDENTITY else None)
                _like(o, name, source, column, old, e.options, resolver)
            if e.options & _LIKE.CREATE_TABLE_LIKE_GENERATED:
                o.edges += [replace(d, relation=name, on=name) for d in o.edges if d.kind == "generated column" and d.relation == source and d.on == source]
    if o.columns.get(name) is None and listed is not None:
        o.columns[name] = listed
    if node.inhRelations and node.partbound is None and not any(isinstance(e, ast.TableLikeClause) for e in node.tableElts or ()):
        _from_parents(o, name, node, resolver)


def note_partition(o: "ScriptObjects", name: str, parent: str, node: Any, resolver: "Resolver") -> None:
    """CREATE TABLE ... PARTITION OF: the columns are those of the parent, also their identity; the statement can give them other
    defaults and more constraints."""
    table = resolver.table(parent)
    columns = o.columns_of(table, parent)
    o.columns[name] = list(columns) if columns is not None else None
    o.types[name] = dict(o.types_of(table, parent))
    given = {e.colname: {k.contype for k in e.constraints or ()} for e in node.tableElts or () if isinstance(e, ast.ColumnDef)}
    for column in columns or ():
        kinds = given.get(column, set())
        if (state_there := o.state_of(resolver, parent, column)) is not None:
            o.special[name, column] = state_there
        if (empty := o.emptiness_of(resolver, parent, column)) is not None:
            o.empties[name, column] = empty[0] or bool(kinds & {_CONSTR.CONSTR_NOTNULL, _CONSTR.CONSTR_PRIMARY}), empty[1] or _CONSTR.CONSTR_DEFAULT in kinds
    o.edges += [replace(d, relation=name, on=name if d.on == parent else d.on) for d in o.edges if d.relation == parent and (
        d.kind == "default" or (d.kind == "generated column" and d.on == parent))]


def note_attached(o: "ScriptObjects", child: str, parent: str, attached: bool, resolver: "Resolver") -> None:
    """A partition has the identity columns of its parent, and loses them when it leaves."""
    for column in o.columns_of(resolver.table(child), child) or ():
        mine, theirs = o.state_of(resolver, child, column), o.state_of(resolver, parent, column)
        if mine is None or theirs is None or not theirs[1]:
            continue
        empty = o.emptiness_of(resolver, child, column)
        o.special[child, column] = (mine[0], theirs[1] if attached else None)
        if empty is not None:
            o.empties[child, column] = empty[0], attached
        o.altered.add((child, column))


def _from_parents(o: "ScriptObjects", name: str, node: Any, resolver: "Resolver") -> None:
    """The columns of the parents come first, with their types, defaults, NOT NULL and expressions; an identity is not
    inherited (https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARMS-INHERITS)."""
    own = [e.colname for e in node.tableElts or () if isinstance(e, ast.ColumnDef)]
    o.local_columns[name] = set(own)
    given, types, sure = {e.colname: e for e in node.tableElts or () if isinstance(e, ast.ColumnDef)}, dict(o.types.get(name, {})), True
    listed: list[str] = []
    for parent in (_name(resolver, p) for p in node.inhRelations):
        table = resolver.table(parent)
        columns = o.columns_of(table, parent)
        sure = sure and columns is not None
        for column in columns or ():
            type_name = o.types_of(table, parent).get(column)
            types.setdefault(column, type_name)
            state_there = o.state_of(resolver, parent, column) or (None, None)
            empty = o.emptiness_of(resolver, parent, column)
            if column not in given:
                o.special.setdefault((name, column), (state_there[0], None))
            if empty is not None:
                before = o.empties.get((name, column), (False, False))
                o.empties[name, column] = before[0] or empty[0], before[1] or (empty[1] and not state_there[1])
            if column not in listed:
                listed.append(column)
            o.edges += [replace(d, relation=name, on=name) for d in o.edges if d.kind == "generated column" and (d.relation, d.name, d.on) == (parent, column, parent) and column not in given]
            o.edges += [replace(d, relation=name) for d in o.edges if d.kind == "default" and (d.relation, d.name) == (parent, column) and column not in given]
    o.columns[name] = [*listed, *(c for c in own if c not in listed)] if sure else None
    o.types[name] = types


def _reads(o: "ScriptObjects", table: str, column: str, expression: Any) -> None:
    """The columns that a generated column is computed from."""
    if expression is None:
        return
    o.edges = [e for e in o.edges if (e.kind, e.relation, e.name) != ("generated column", table, column)]
    o.edges += [Dependency("generated column", column, table, "relation", table, x) for x in sorted(functions.column_refs(expression))]


def _like(o: "ScriptObjects", name: str, source: str, column: str, old: State | None, options: int, resolver: "Resolver") -> None:
    """LIKE copies names, types and NOT NULL, the rest with INCLUDING."""
    type_name = o.types_of(resolver.table(source), source).get(column)
    empty = o.emptiness_of(resolver, source, column)
    if type_name is None or column in o.types.get(name, {}):
        return
    o.types[name] = {**o.types.get(name, {}), column: type_name}
    if empty is None or old is None or resolver.domain(type_name) is not None:
        return
    bit = _LIKE.CREATE_TABLE_LIKE_GENERATED if old[0] else _LIKE.CREATE_TABLE_LIKE_IDENTITY if old[1] else _LIKE.CREATE_TABLE_LIKE_DEFAULTS
    o.empties[name, column] = empty[0], empty[1] and bool(options & bit)


def _note_alter(o: "ScriptObjects", node: Any, resolver: "Resolver") -> None:
    from preflight.analyzers.dependents import family

    name = _name(resolver, node.relation)
    every = family(resolver, name) if node.relation.inh else [name]
    for k in node.cmds:
        if k.subtype == _AT.AT_AddColumn:
            for t in every:
                there = o.columns_of(resolver.table(t), t)
                if there is None or k.def_.colname not in there:
                    o.special[t, k.def_.colname] = state(k.def_)
                    _reads(o, t, k.def_.colname, next((x.raw_expr for x in k.def_.constraints or () if x.contype == _CONSTR.CONSTR_GENERATED), None))
            continue
        if k.subtype == _AT.AT_DropColumn:
            for t in o.losing(every, k.name):
                o.special.pop((t, k.name), None)
            continue
        if k.subtype == _AT.AT_AddConstraint and k.def_.contype in {_CONSTR.CONSTR_PRIMARY, _CONSTR.CONSTR_NOTNULL}:
            columns = [x.sval for x in k.def_.keys or ()]
            if not columns:             # USING INDEX
                o.not_null_unknown.add(name)
            for t in every:
                for column in columns:
                    before = o.emptiness_of(resolver, t, column)
                    if before is not None:
                        o.empties[t, column] = True, before[1]
            continue
        if k.subtype == _AT.AT_SetExpression:
            for t in every:
                _reads(o, t, k.name, k.def_)
            continue
        if k.subtype not in {_AT.AT_AddIdentity, _AT.AT_SetIdentity, _AT.AT_DropIdentity, _AT.AT_DropExpression}:
            continue
        for t in every:
            old = o.state_of(resolver, t, k.name) or (None, None)
            if k.subtype == _AT.AT_DropExpression:
                o.special[t, k.name] = (None, old[1])
            elif k.subtype == _AT.AT_SetIdentity:
                when = next((x.arg.ival for x in k.def_ if x.defname == "generated"), None)
                o.special[t, k.name] = (old[0], chr(when) if when else old[1])
            else:
                o.special[t, k.name] = (old[0], k.def_.generated_when if k.subtype == _AT.AT_AddIdentity else None)


__all__ = ["check", "differ", "labels_of", "note", "note_attached", "note_columns", "note_partition", "same_not_null", "state", "too_long"]
