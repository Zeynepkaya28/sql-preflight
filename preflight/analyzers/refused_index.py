"""Indexes, keys, partition keys and storage parameters that PostgreSQL refuses: an access method that cannot do what the index
asks for, a type without an operator class for it, an unknown storage parameter or a value outside its limits.

Part of refused.py, with the same limits. PostgreSQL's operator classes come from catalog.py, those of extensions from
Snapshot.own_operator_classes; an older snapshot does not have them, and a type without a class is then only reported as
possible. Not covered: the options of operator classes, and the parameters that extensions add.
https://www.postgresql.org/docs/18/indexes-types.html, sql-createindex.html, sql-createtable.html#SQL-CREATETABLE-STORAGE-PARAMETERS
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums
from pglast.stream import RawStream

from preflight.analyzers import catalog, own_names, refused_queries, refused_shape
from preflight.i18n import msg
from preflight.parser.models import TableRef, cut

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_AT, _CONSTR, _OBJ = enums.AlterTableType, enums.ConstrType, enums.ObjectType
# what the methods can do (pg_indexam_has_property: can_order, can_unique, can_multi_col, can_include)
_METHODS = {"btree": {"order", "unique", "several", "include"}, "hash": set(), "gist": {"several", "include"}, "gin": {"several"},
            "spgist": {"include"}, "brin": {"several"}}
_BIG = 2147483647
_AUTOVACUUM: dict[str, Any] = {
    "autovacuum_enabled": bool, "vacuum_truncate": bool, "vacuum_index_cleanup": ("auto", "on", "off", "true", "false", "yes", "no", "1", "0"),
    "autovacuum_vacuum_threshold": (0, _BIG), "autovacuum_vacuum_max_threshold": (-1, _BIG), "autovacuum_vacuum_insert_threshold": (-1, _BIG),
    "autovacuum_vacuum_cost_limit": (1, 10000), "autovacuum_vacuum_cost_delay": (-1.0, 100.0),
    "autovacuum_vacuum_scale_factor": (0.0, 100.0), "autovacuum_vacuum_insert_scale_factor": (0.0, 100.0),
    "autovacuum_freeze_min_age": (0, 1000000000), "autovacuum_freeze_max_age": (100000, 2000000000), "autovacuum_freeze_table_age": (0, 2000000000),
    "autovacuum_multixact_freeze_min_age": (0, 1000000000), "autovacuum_multixact_freeze_max_age": (10000, 2000000000),
    "autovacuum_multixact_freeze_table_age": (0, 2000000000), "log_autovacuum_min_duration": (-1, _BIG),
    "vacuum_max_eager_freeze_failure_rate": (0.0, 1.0),
}
# src/backend/access/common/reloptions.c of PostgreSQL 18: bool, (lowest, highest) or the words that are allowed
_PARAMETERS: dict[str, dict[str, Any]] = {
    "table": {**_AUTOVACUUM, "fillfactor": (10, 100), "autovacuum_analyze_threshold": (0, _BIG), "autovacuum_analyze_scale_factor": (0.0, 100.0),
              "toast_tuple_target": (128, 8160), "parallel_workers": (0, 1024), "user_catalog_table": bool},
    "toast": _AUTOVACUUM,
    "view": {"security_barrier": bool, "security_invoker": bool, "check_option": ("local", "cascaded")},
    "column": {"n_distinct": (-1.0, 1e308), "n_distinct_inherited": (-1.0, 1e308)},
    "btree": {"fillfactor": (10, 100), "deduplicate_items": bool}, "hash": {"fillfactor": (10, 100)}, "spgist": {"fillfactor": (10, 100)},
    "gist": {"fillfactor": (10, 100), "buffering": ("on", "off", "auto")},
    "gin": {"fastupdate": bool, "gin_pending_list_limit": (64, _BIG)}, "brin": {"pages_per_range": (1, 131072), "autosummarize": bool},
}
_TRUTH = re.compile(r"t(r(u(e)?)?)?|f(a(l(s(e)?)?)?)?|y(e(s)?)?|n(o)?|on|of(f)?|1|0", re.IGNORECASE)
_SYSTEM = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
_COMPRESSIONS = {"pglz", "lz4", "default"}


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.CreateTableAsStmt) and node.into.accessMethod:
        table_method(c, node.into.accessMethod)
    if isinstance(node, ast.CreateStmt):
        _create_table(c, node)
    elif isinstance(node, ast.CreateTableAsStmt):
        if node.into.accessMethod in {None, "heap"}:
            parameters(c, "table", node.into.options)
    elif isinstance(node, ast.ViewStmt):
        parameters(c, "view", node.options)
    elif isinstance(node, ast.AlterTableStmt):
        _alter(c, node)


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _name(c: "_Check", relation: Any) -> str:
    return c.r.relation(TableRef(relation.relname, relation.schemaname))[0]


# ----------------------------------------------------------------- CREATE INDEX


def create_index(c: "_Check", node: Any, name: str, columns: "refused_queries.Columns | None") -> None:
    """``columns``: (name, type) of the table; None when they are not all known."""
    method = "gist" if node.accessMethod == "rtree" else node.accessMethod or "btree"
    keys, included = node.indexParams or (), node.indexIncludingParams or ()
    system = sorted(({e.name for e in (*keys, *included)} | _columns_used([*(e.expr for e in keys), node.whereClause])) & _SYSTEM - {n for n, _ in columns or ()})
    if system:
        _fails(c, "NOT_ALLOWED_HERE", f"Sistem kolonları ({system[0]}) indekslenemez", f"System columns ({system[0]}) cannot be indexed")
    if any(e.expr is not None for e in included):
        _fails(c, "NOT_ALLOWED_HERE", "INCLUDE yalnızca kolon alır, ifade alamaz", "INCLUDE only takes columns, not expressions")
    if columns is not None and any(e.name == cut(name)[2] and e.name not in dict(columns) for e in keys):
        c.missing(msg(f"{cut(name)[2]} kolonu", f"column {cut(name)[2]}"), name)      # not the whole row here
    can = _METHODS.get(method)
    if can is None:
        _unknown_method(c, method)
        return
    asked = [(node.unique, "unique", "unique indeksi", "unique indexes"), (len(keys) > 1, "several", "birden fazla kolonu", "more than one column"),
             (bool(included), "include", "INCLUDE kolonlarını", "INCLUDE columns"),
             (any(int(e.ordering or 0) or int(e.nulls_ordering or 0) for e in keys), "order", "ASC/DESC ve NULLS FIRST/LAST seçeneklerini", "ASC/DESC and NULLS FIRST/LAST")]
    for wanted, ability, tr, en in asked:
        if wanted and ability not in can:
            _fails(c, "NOT_SUPPORTED", f"{method} erişim yöntemi {tr} desteklemiyor", f"The access method {method} does not support {en}")
    parameters(c, method, node.options)
    operator_classes(c, method, keys, name, columns)


def _alter_constraint(c: "_Check", name: str, constraint: str, k: Any) -> None:
    """PostgreSQL 18 can change whether a foreign key is enforced, not whether a CHECK is."""
    found = c.o.table_constraints.get(name, {}).get(constraint)
    if found is not None and (found.kind == "c" or (found.kind == "n" and (k.alterDeferrability or k.alterEnforceability))):
        _fails(c, "WRONG_OBJECT_KIND", f"{constraint} bir FOREIGN KEY değil; ALTER CONSTRAINT onu değiştiremez", f"{constraint} is not a foreign key; ALTER CONSTRAINT cannot change it")


def _columns_used(expressions: Iterable[Any]) -> set[str]:
    return {n.fields[-1].sval for e in expressions for n in refused_shape.nodes(e)
            if isinstance(n, ast.ColumnRef) and isinstance(n.fields[-1], ast.String)}


def _own_classes(c: "_Check") -> list[list[Any]] | None:
    """[method, schema.name, type, whether it is the default] of those that are not PostgreSQL's."""
    return None if "extension" in c.o.operators_created or "class" in c.o.operators_created else getattr(c.r.snapshot, "own_operator_classes", None)


def _unknown_method(c: "_Check", method: str) -> None:
    own = _own_classes(c)
    if own is not None and not any(o[0] == method for o in own):
        _fails(c, "DOES_NOT_EXIST", f"{method} diye bir erişim yöntemi yok", f"There is no access method {method}")


def table_method(c: "_Check", method: str | None) -> None:
    """USING of CREATE TABLE and the like. Which methods an extension has added is not in the snapshot."""
    if method in {None, "heap"}:
        return
    if method in _METHODS:
        _fails(c, "WRONG_OBJECT_KIND", f"{method} indeksler için bir erişim yöntemi, tablo için kullanılamaz", f"{method} is an access method for indexes, not for tables")
    elif "extension" not in c.o.operators_created:
        if getattr(c.r.snapshot, "other_names", None) is not None and ("access method", method) not in c.o.other_names:
            if method not in c.r.snapshot.other_names["access method"]:
                _fails(c, "DOES_NOT_EXIST", f"{method} diye bir erişim yöntemi yok", f"There is no access method {method}")
            return
        c.report.warn("DOES_NOT_EXIST", msg(f"{method}, PostgreSQL'in tablo erişim yöntemi (heap) değil; bir eklenti eklemediyse ifade hata verir.",
                                            f"{method} is not PostgreSQL's access method for tables (heap); unless an extension has added it, the statement fails."))


def operator_classes(c: "_Check", method: str, keys: Iterable[Any], name: str, columns: "refused_queries.Columns | None") -> None:
    queries = refused_queries.Queries(c.r)
    known = dict(columns or ())
    for e in keys:
        if e.name is not None:
            type_name, what = catalog.type_of(known.get(e.name), c.r), f"{name}.{e.name}"
        else:
            type_name, what = queries.typed(queries.table_expression(name, columns, e.expr)), RawStream()(e.expr)
        if type_name == catalog.QUOTED:
            type_name = "text"
        if e.opclass:
            _named_class(c, method, [p.sval for p in e.opclass], type_name, what)
        else:
            has_class(c, method, type_name, what)


def has_class(c: "_Check", method: str, type_name: str | None, what: str) -> None:
    """Every key needs an operator class; without a name PostgreSQL takes the default one of the type."""
    if type_name is None or any(default and catalog.takes(t, type_name) for t, default in catalog.operator_classes(method).values()):
        return
    own = _own_classes(c)
    if own is not None and any(o[0] == method and o[3] and _own_takes(c, o[2], type_name) for o in own):
        return
    tr = f"{what} kolonunun tipi ({catalog.shown(type_name)}) için {method} erişim yönteminin varsayılan bir operatör sınıfı yok"
    en = f"The type of {what} ({catalog.shown(type_name)}) has no default operator class for the access method {method}"
    if own is not None:
        _fails(c, "NO_OPERATOR_CLASS", tr, en)
    else:
        c.report.warn("NO_OPERATOR_CLASS", msg(f"{tr}; bir eklenti (ör. btree_gist, btree_gin) eklememişse ifade hata verir.",
                                               f"{en}; the statement fails unless an extension (such as btree_gist or btree_gin) adds one."))


def _own_takes(c: "_Check", class_type: str, column: str) -> bool:
    resolved = class_type if class_type in catalog.types() else catalog.type_of(class_type, c.r)
    return resolved is not None and catalog.takes(resolved, column)


def _named_class(c: "_Check", method: str, parts: list[str], type_name: str | None, what: str) -> None:
    label = ".".join(parts)
    builtin = catalog.operator_classes(method).get(parts[-1]) if len(parts) == 1 or parts[0] == "pg_catalog" else None
    own = _own_classes(c)
    if own is None and builtin is None:
        return
    same = [o for o in own or () if o[0] == method and (o[1] == label if len(parts) > 1 else o[1].rpartition(".")[2] == label)]
    if builtin is None and not same:
        _fails(c, "DOES_NOT_EXIST", f"{method} erişim yönteminin {label} diye bir operatör sınıfı yok", f"The access method {method} has no operator class {label}")
    elif type_name is not None and not (builtin is not None and catalog.takes(builtin[0], type_name)) and not any(_own_takes(c, o[2], type_name) for o in same):
        _fails(c, "NO_OPERATOR_CLASS", f"{label} operatör sınıfı {catalog.shown(type_name)} tipini ({what}) almaz",
               f"The operator class {label} does not take the type {catalog.shown(type_name)} ({what})")


# ----------------------------------------------------------------- storage parameters


def parameters(c: "_Check", kind: str, options: Iterable[Any] | None, reset: bool = False) -> None:
    for o in options or () if not reset else ():
        space, name = o.defnamespace, o.defname
        full = f"{space}.{name}" if space else name
        if space is None and name == "oids" and kind == "table":
            continue
        if space not in {None, "toast"} or (space == "toast" and kind != "table"):
            tr, en = f"{space} diye bir parametre grubu yok ({full})", f"There is no group of parameters {space} ({full})"
            if c.r.snapshot.extensions or "extension" in c.o.operators_created:     # timescaledb.compress, columnar.compression, ...
                c.report.warn("WRONG_OPTION", msg(f"PostgreSQL'in {tr}; bir eklentinin değilse ifade hata verir.",
                                                  f"PostgreSQL has no group of parameters {space} ({full}); the statement fails unless it belongs to an extension."))
            else:
                _fails(c, "WRONG_OPTION", tr, en)
            continue
        allowed = _PARAMETERS[space or kind].get(name)
        if allowed is None:
            what = {"table": msg("tabloların", "tables"), "view": msg("view'ların", "views"), "column": msg("kolonların", "columns"),
                    "toast": msg("TOAST tablolarının", "TOAST tables")}.get(space or kind, msg(f"{kind} indekslerinin", f"{kind} indexes"))
            _fails(c, "WRONG_OPTION", f"{what} {full} diye bir parametresi yok", f"{what[:1].upper() + what[1:]} have no parameter {full}")
            continue
        value = _value(o.arg)
        if value is not None and (why := _wrong(value, allowed)) is not None:
            _fails(c, "WRONG_OPTION", f"{full} = {value} geçersiz ({why})", f"{full} = {value} is not valid ({why})")


def _value(arg: Any) -> str | None:
    """None: not understood. "WITH (name)" means true."""
    if arg is None:
        return "true"
    if isinstance(arg, (ast.String, ast.Integer, ast.Float, ast.Boolean)):
        return str(getattr(arg, {ast.String: "sval", ast.Integer: "ival", ast.Float: "fval", ast.Boolean: "boolval"}[type(arg)]))
    return ".".join(p.sval for p in arg.names) if isinstance(arg, ast.TypeName) else None


def _wrong(value: str, allowed: Any) -> str | None:
    if allowed is bool:
        return None if _TRUTH.fullmatch(value.strip()) else msg("true ya da false olmalı", "it has to be true or false")
    if isinstance(allowed[0], str):
        return None if value.lower() in allowed else msg(f"olabilecekler: {', '.join(allowed[:3])}", f"allowed: {', '.join(allowed[:3])}")
    try:
        number = float(value)
    except ValueError:
        return None if re.match(r"\s*0[xXoObB]", value) else msg("bir sayı olmalı", "it has to be a number")
    low, high = allowed
    number = number if isinstance(low, float) else round(number)
    return None if low <= number <= high else msg(f"en az {low:g}" + (f", en çok {high:g}" if high < _BIG else ""), f"at least {low:g}" + (f", at most {high:g}" if high < _BIG else ""))


# ----------------------------------------------------------------- CREATE TABLE and ALTER TABLE


def _create_table(c: "_Check", node: Any) -> None:
    name = c.r.new_name(TableRef(node.relation.relname, node.relation.schemaname))
    if node.if_not_exists and c.taken(name):
        return
    table_method(c, node.accessMethod)
    if node.partspec is not None and node.options:
        _partitioned(c, name)
    elif node.accessMethod in {None, "heap"}:       # an extension's access method has its own
        parameters(c, "table", node.options)
    elements = node.tableElts or ()
    columns = [(e.colname, RawStream()(e.typeName)) for e in elements if isinstance(e, ast.ColumnDef) and e.typeName is not None]
    closed = not node.inhRelations and node.ofTypename is None and not any(isinstance(e, ast.TableLikeClause) for e in elements)
    for e in elements:
        if isinstance(e, ast.ColumnDef):
            _column(c, name, e)
        elif isinstance(e, ast.Constraint):
            _key(c, name, e, columns, closed)
    if node.partspec is not None:
        _partition_key(c, name, node.partspec, columns, closed)


def _column(c: "_Check", table: str, e: Any) -> None:
    where, type_name = f"{table}.{e.colname}", RawStream()(e.typeName) if e.typeName is not None else None
    if e.compression:
        compression(c, where, type_name, e.compression)
    if e.storage_name:
        storage(c, where, type_name, e.storage_name)
    for k in e.constraints or ():
        if k.contype in {_CONSTR.CONSTR_PRIMARY, _CONSTR.CONSTR_UNIQUE}:
            has_class(c, "btree", catalog.type_of(type_name, c.r), where)
            parameters(c, "btree", k.options)


def _key(c: "_Check", name: str, k: Any, columns: "refused_queries.Columns", closed: bool) -> None:
    """The index of a PRIMARY KEY, UNIQUE or EXCLUDE constraint."""
    if k.contype == _CONSTR.CONSTR_EXCLUSION:
        method = k.access_method or "btree"
        if method in _METHODS:
            parameters(c, method, k.options)
            operator_classes(c, method, [e for e, _ in k.exclusions or ()], name, columns if closed else None)
            if method in {"gin", "brin"}:
                _fails(c, "NOT_SUPPORTED", f"{method} erişim yöntemi EXCLUDE kısıtlarını desteklemiyor", f"The access method {method} does not support EXCLUDE constraints")
        else:
            _unknown_method(c, method)
    elif k.contype in {_CONSTR.CONSTR_PRIMARY, _CONSTR.CONSTR_UNIQUE} and not k.indexname:
        known, keys = dict(columns), [x.sval for x in k.keys or ()]
        parameters(c, "gist" if k.without_overlaps else "btree", k.options)
        if k.without_overlaps:
            last = catalog.type_of(known.get(keys[-1]), c.r)
            if len(keys) < 2:
                _fails(c, "NOT_SUPPORTED", "WITHOUT OVERLAPS en az iki kolon ister", "WITHOUT OVERLAPS needs at least two columns")
            elif last is not None and (last not in catalog.types() or catalog.types()[last].kind not in {"r", "m"}):
                _fails(c, "TYPE_MISMATCH", f"WITHOUT OVERLAPS kolonu {name}.{keys[-1]} bir range ya da multirange tipinde olmalı, tipi {catalog.shown(last)}",
                       f"The WITHOUT OVERLAPS column {name}.{keys[-1]} has to be a range or multirange and is {catalog.shown(last)}")
                return
        for x in keys:
            has_class(c, "gist" if k.without_overlaps else "btree", catalog.type_of(known.get(x), c.r), f"{name}.{x}")


def _partition_key(c: "_Check", name: str, spec: Any, columns: "refused_queries.Columns", closed: bool) -> None:
    """https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARMS-PARTITION-BY"""
    keys = spec.partParams or ()
    strategy = spec.strategy.name.removeprefix("PARTITION_STRATEGY_")
    if strategy == "LIST" and len(keys) > 1:
        _fails(c, "NOT_SUPPORTED", "PARTITION BY LIST tek kolon alır", "PARTITION BY LIST takes only one column")
        return
    system = sorted({k.name for k in keys} & _SYSTEM)
    if system:
        _fails(c, "NOT_ALLOWED_HERE", f"Bölümleme anahtarında sistem kolonu ({system[0]}) olamaz", f"A partition key cannot have a system column ({system[0]})")
        return
    expressions = [k.expr for k in keys if k.expr is not None]
    if expressions:
        lost = refused_queries.table_expressions(c, name, columns if closed else None, expressions, msg("bölümleme anahtarı", "a partition key"))
        c._immutable(expressions, None, msg(f"{name} bölümleme anahtarı", f"partition key of {name}"), lost, partition=True)
        if any(not _columns_used([e]) for e in expressions):
            _fails(c, "NOT_ALLOWED_HERE", "Bölümleme anahtarı sabit bir ifade olamaz", "A partition key cannot be a constant expression")
    operator_classes(c, "hash" if strategy == "HASH" else "btree", keys, name, columns if closed else None)


def _partitioned(c: "_Check", name: str) -> None:
    _fails(c, "WRONG_OBJECT_KIND", f"{name} bölümlenmiş bir tablo; depolama parametreleri bölümlerine verilir", f"{name} is a partitioned table; storage parameters are given to its partitions")


def _alter(c: "_Check", node: Any) -> None:
    name = _name(c, node.relation)
    if node.objtype == _OBJ.OBJECT_INDEX:
        _alter_index(c, name, node)
        return
    kind = "view" if node.objtype == _OBJ.OBJECT_VIEW or c.kind(name) == "v" else "table"
    if c.kind(name) in {"S", "i", "f"}:
        return
    partitioned = c.kind(name) == "p" or name in c.o.partition_keys
    added = {k.def_.colname: RawStream()(k.def_.typeName) for k in node.cmds if k.subtype == _AT.AT_AddColumn and k.def_.typeName is not None}
    columns = [*c.o.types_of(c.r.table(name), name).items(), *added.items()]
    types = dict(columns)
    for k in node.cmds:
        if k.subtype == _AT.AT_SetRelOptions:
            if partitioned and k.def_:
                _partitioned(c, name)
            else:
                parameters(c, kind, k.def_)
        elif k.subtype == _AT.AT_SetOptions:
            parameters(c, "column", k.def_)
        elif k.subtype == _AT.AT_SetAccessMethod:
            table_method(c, k.name)
        elif k.subtype == _AT.AT_SetCompression:
            compression(c, f"{name}.{k.name}", types.get(k.name), k.def_.sval)
        elif k.subtype == _AT.AT_SetStorage:
            storage(c, f"{name}.{k.name}", types.get(k.name), k.def_.sval)
        elif k.subtype == _AT.AT_ClusterOn and partitioned:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} bölümlenmiş bir tablo; CLUSTER ON kullanılamaz", f"{name} is a partitioned table; CLUSTER ON cannot be used")
        elif k.subtype == _AT.AT_AddColumn and k.def_.typeName is not None:
            _column(c, name, k.def_)
        elif k.subtype == _AT.AT_AddConstraint:
            _key(c, name, k.def_, columns, True)
        elif k.subtype in {_AT.AT_AlterConstraint, _AT.AT_ValidateConstraint}:
            _of_index(c, name, k)
            if k.subtype == _AT.AT_AlterConstraint:
                _alter_constraint(c, name, k.def_.conname, k.def_)


def _of_index(c: "_Check", name: str, k: Any) -> None:
    """ALTER CONSTRAINT and VALIDATE CONSTRAINT on a primary key, unique or exclusion constraint."""
    validate = k.subtype == _AT.AT_ValidateConstraint
    constraint = k.name if validate else k.def_.conname
    if not own_names.with_constraint(c.o, name, constraint) - c.o.unsure:
        return
    if validate:
        _fails(c, "WRONG_OBJECT_KIND", f"{constraint} bir indeks kısıtı; VALIDATE CONSTRAINT yalnızca FOREIGN KEY, CHECK ve NOT NULL içindir",
               f"{constraint} is the constraint of an index; VALIDATE CONSTRAINT is for FOREIGN KEY, CHECK and NOT NULL")
    else:
        _fails(c, "WRONG_OBJECT_KIND", f"{constraint} bir FOREIGN KEY değil; ALTER CONSTRAINT onu değiştiremez", f"{constraint} is not a foreign key; ALTER CONSTRAINT cannot change it")


def _alter_index(c: "_Check", name: str, node: Any) -> None:
    found = next(((t, ix) for t in c.r.snapshot.tables for ix in t.indexes if f"{t.schema}.{ix.name}" == name), None) if name not in c.o.dropped | c.o.created else None
    if found is None:
        return
    table, index = found
    for k in node.cmds:
        if k.subtype == _AT.AT_SetRelOptions and index.method in _PARAMETERS:
            parameters(c, index.method, k.def_)
        elif k.subtype == _AT.AT_SetStatistics and k.num:
            columns = index.key_columns or index.columns
            if k.num > len(index.columns):
                _fails(c, "DOES_NOT_EXIST", f"{name} indeksinin {k.num}. kolonu yok", f"The index {name} has no column number {k.num}")
            elif k.num <= len(columns) and columns[k.num - 1] is not None:
                _fails(c, "NOT_ALLOWED_HERE", f"{name} indeksinin {k.num}. kolonu bir ifade değil; istatistik hedefi yalnızca ifadelere verilir",
                       f"Column {k.num} of the index {name} is not an expression; only expressions can be given a statistics target")
        elif k.subtype == _AT.AT_AttachPartition:
            other = c.r.relation(TableRef(k.def_.name.relname, k.def_.name.schemaname))[0]
            child = next((t for t in c.r.snapshot.tables for ix in t.indexes if f"{t.schema}.{ix.name}" == other), None)
            if child is None or other in c.o.dropped | c.o.created or {child.qualified, table.qualified} & (c.o.detached | c.o.dropped | c.o.created):
                continue
            if child.parent != table.qualified:
                _fails(c, "NOT_A_CHILD", f"{other}, {table.qualified} tablosunun bir bölümündeki indeks değil", f"{other} is not an index on a partition of {table.qualified}")


def compression(c: "_Check", where: str, type_name: str | None, method: str) -> None:
    if method.lower() not in _COMPRESSIONS:
        _fails(c, "WRONG_OPTION", f"{method} diye bir sıkıştırma yöntemi yok (olanlar: pglz, lz4)", f"There is no compression method {method} (there are: pglz, lz4)")
    elif method != "default" and _plain(c, type_name):
        _fails(c, "WRONG_OPTION", f"{where} kolonunun tipi ({type_name}) sıkıştırılamaz", f"The type of {where} ({type_name}) cannot be compressed")


def storage(c: "_Check", where: str, type_name: str | None, name: str) -> None:
    if name.lower() not in {"plain", "external", "extended", "main", "default"}:
        _fails(c, "WRONG_OPTION", f"{name} diye bir STORAGE yok", f"There is no STORAGE {name}")
    elif name.lower() not in {"plain", "default"} and _plain(c, type_name):
        _fails(c, "WRONG_OPTION", f"{where} kolonunun tipi ({type_name}) yalnızca STORAGE PLAIN olabilir", f"The type of {where} ({type_name}) can only have STORAGE PLAIN")


def _plain(c: "_Check", type_name: str | None) -> bool:
    """A type of fixed length is never compressed or moved to the TOAST table."""
    found = catalog.type_of(type_name, c.r)
    return found is not None and (found.startswith("enum:") or (found in catalog.types() and catalog.types()[found].storage == "p"))


__all__ = ["check", "create_index", "parameters"]
