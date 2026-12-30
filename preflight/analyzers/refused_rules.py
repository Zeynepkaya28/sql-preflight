"""Statements that contradict themselves: a column that is both NULL and NOT NULL, two constraints with one name, ON COMMIT on
a table that is not temporary, a setting with a value it cannot have.

Part of refused.py. Nearly everything here can be read from the statement alone, so the snapshot does not matter. Each rule
was measured on PostgreSQL 18 (tests/test_against_postgres.py).
https://www.postgresql.org/docs/18/sql-createtable.html, https://www.postgresql.org/docs/18/config-setting.html

Not checked: the values of settings that are texts (search_path, DateStyle, TimeZone), and settings with a dot in their name,
which belong to extensions.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums

from preflight.analyzers import catalog
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_C, _AT = enums.ConstrType, enums.AlterTableType
# https://www.postgresql.org/docs/18/ddl-system-columns.html
_SYSTEM = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
# units are case-sensitive (config-setting.html), in bytes and in microseconds
_MEMORY = {"B": 1, "kB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
_TIME = {"us": 1, "ms": 1000, "s": 10**6, "min": 60 * 10**6, "h": 3600 * 10**6, "d": 86400 * 10**6}
_NUMBER = re.compile(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z]*)\s*")
_BOOLEANS = ("true", "false", "yes", "no", "on", "off")
# values that work and that pg_settings.enumvals does not list (src/backend/utils/misc/guc_tables.c, "hidden")
# settings that pg_settings does not show (GUC_NO_SHOW_ALL there)
_NOT_LISTED = {"role", "seed", "session_authorization", "is_superuser", "default_with_oids", "ssl_renegotiation_limit",
               "sort_mem", "vacuum_mem"}        # the last two: old names that still work
_HIDDEN = {*_BOOLEANS, "1", "0", "debug", "info"}


def check(c: "_Check", node: Any) -> None:
    if isinstance(node, ast.CreateStmt):
        _create_table(c, node)
    elif isinstance(node, ast.CreateTableAsStmt):
        _temporary(c, node.into.rel, node.into.onCommit)
    elif isinstance(node, ast.ViewStmt):
        _temporary(c, node.view, None)
    elif isinstance(node, ast.CreateSeqStmt):
        _temporary(c, node.sequence, None)
    elif isinstance(node, ast.AlterTableStmt) and node.objtype == enums.ObjectType.OBJECT_TABLE:
        name = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
        for k in node.cmds:
            if k.subtype == _AT.AT_AddColumn:
                _column(c, name, k.def_)
                _constraints(c, name, [(x, k.def_.colname) for x in k.def_.constraints or ()], name.startswith("pg_temp."))
            elif k.subtype == _AT.AT_AddConstraint:
                _constraints(c, name, [(k.def_, None)], name.startswith("pg_temp."))
    elif isinstance(node, ast.RenameStmt) and node.renameType == enums.ObjectType.OBJECT_COLUMN and node.relationType == enums.ObjectType.OBJECT_TABLE:
        _system(c, node.newname)


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _create_table(c: "_Check", node: Any) -> None:
    relation = node.relation
    name = c.r.new_name(TableRef(relation.relname, relation.schemaname))
    temporary = relation.relpersistence == "t" or relation.schemaname == "pg_temp"
    if node.if_not_exists and not temporary and c.taken(name):
        return
    _temporary(c, relation, node.oncommit)
    elements = node.tableElts or ()
    columns = [e for e in elements if isinstance(e, ast.ColumnDef)]
    for e in columns:
        _column(c, name, e)
    constraints = [(k, e.colname) for e in columns for k in e.constraints or ()] + [(e, None) for e in elements if isinstance(e, ast.Constraint)]
    for e in columns:
        _misplaced(c, name, e)
    _constraints(c, name, constraints, temporary)
    _names(c, name, constraints)
    if node.partspec is not None:
        if relation.relpersistence == "u":
            _fails(c, "NOT_ALLOWED_HERE", f"{name}: bölümlenmiş bir tablo UNLOGGED olamaz", f"{name}: a partitioned table cannot be UNLOGGED")
        if any(k.is_no_inherit and k.contype in {_C.CONSTR_NOTNULL, _C.CONSTR_CHECK} for k, _ in constraints):
            _fails(c, "NOT_ALLOWED_HERE", f"{name}: bölümlenmiş bir tablonun kısıtı NO INHERIT olamaz", f"{name}: a constraint of a partitioned table cannot be NO INHERIT")
    if any(o.defname == "oids" and (o.arg is None or str(getattr(o.arg, "sval", getattr(o.arg, "boolval", ""))).lower() in {"true", "on", "yes", "1"})
           for o in node.options or ()):
        _fails(c, "NOT_ALLOWED_HERE", f"{name}: PostgreSQL 12'den beri WITH (oids) yok", f"{name}: PostgreSQL has had no WITH (oids) since version 12")


def _temporary(c: "_Check", relation: Any, on_commit: Any) -> None:
    if relation.relpersistence == "t":
        if relation.schemaname not in {None, "pg_temp"}:
            _fails(c, "NOT_ALLOWED_HERE", f"Geçici {relation.relname}, {relation.schemaname} şemasında oluşturulamaz",
                   f"The temporary {relation.relname} cannot be created in the schema {relation.schemaname}")
    elif relation.schemaname != "pg_temp" and on_commit not in {None, enums.OnCommitAction.ONCOMMIT_NOOP}:
        _fails(c, "NOT_ALLOWED_HERE", f"ON COMMIT yalnızca geçici tablolarda kullanılabilir; {relation.relname} geçici değil",
               f"ON COMMIT can only be used on temporary tables; {relation.relname} is not one")


def _system(c: "_Check", column: str) -> None:
    if column in _SYSTEM:
        _fails(c, "NOT_ALLOWED_HERE", f"{column} bir sistem kolonunun adı; başka bir kolona verilemez", f"{column} is the name of a system column; no other column can have it")


def _column(c: "_Check", table: str, e: Any) -> None:
    _system(c, e.colname)
    kinds = {k.contype for k in e.constraints or ()}
    serial = e.typeName is not None and e.typeName.names[-1].sval in {"serial", "bigserial", "smallserial", "serial2", "serial4", "serial8"}
    if _C.CONSTR_NULL in kinds and (serial or kinds & {_C.CONSTR_NOTNULL, _C.CONSTR_PRIMARY, _C.CONSTR_IDENTITY}):
        _fails(c, "COLUMN_STATE", f"{table}.{e.colname} hem NULL hem NOT NULL olarak tanımlanmış", f"{table}.{e.colname} is declared both NULL and NOT NULL")


def _constraints(c: "_Check", table: str, constraints: Iterable[tuple[Any, str | None]], temporary: bool) -> None:
    for k, column in constraints:
        if k.contype in {_C.CONSTR_FOREIGN, _C.CONSTR_PRIMARY, _C.CONSTR_UNIQUE, _C.CONSTR_EXCLUSION} and k.initdeferred and not k.deferrable:
            _fails(c, "NOT_ALLOWED_HERE", f"{table}: INITIALLY DEFERRED bir kısıt NOT DEFERRABLE olamaz", f"{table}: a constraint that is INITIALLY DEFERRED cannot be NOT DEFERRABLE")
        if k.contype != _C.CONSTR_FOREIGN:
            continue
        _period(c, table, k)
        own = [column] if column else [x.sval for x in k.fk_attrs or ()]
        lost = [x.sval for x in k.fk_del_set_cols or () if x.sval not in own]
        if lost:
            _fails(c, "DOES_NOT_EXIST", f"{table}: ON DELETE SET ... ({', '.join(lost)}) FK'nin kolonlarından biri değil",
                   f"{table}: ON DELETE SET ... ({', '.join(lost)}) is not a column of the foreign key")
        parent = c.r.relation(TableRef(k.pktable.relname, k.pktable.schemaname))[0]
        if parent.startswith("pg_temp.") != temporary and (parent.startswith("pg_temp.") or c.taken(parent)) and parent != table:
            _fails(c, "NOT_ALLOWED_HERE", f"{table} -> {parent}: geçici bir tablo ile kalıcı bir tablo arasında FK olamaz",
                   f"{table} -> {parent}: there can be no foreign key between a temporary and a permanent table")


def _period(c: "_Check", table: str, k: Any) -> None:
    """FOREIGN KEY (a, PERIOD b): https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARMS-REFERENCES"""
    if bool(k.fk_with_period) != bool(k.pk_with_period) and k.pk_attrs:
        _fails(c, "NOT_ALLOWED_HERE", f"{table}: PERIOD, FK'nin iki tarafında da yazılmalı", f"{table}: PERIOD has to be written on both sides of the foreign key")
        return
    if k.fk_with_period:
        for clause, action in (("ON DELETE", k.fk_del_action), ("ON UPDATE", k.fk_upd_action)):
            text = action if isinstance(action, str) else chr(action or 97)
            if text not in {"a", "\x00"}:
                _fails(c, "NOT_SUPPORTED", f"{table}: PERIOD içeren bir FK'de {clause} yalnızca NO ACTION olabilir", f"{table}: {clause} of a foreign key with PERIOD can only be NO ACTION")
                return
    parent = c.r.relation(TableRef(k.pktable.relname, k.pktable.schemaname))[0]
    wanted = {x.sval for x in k.pk_attrs or ()}
    keys = [own for n, own in c.o.owned.items() if own.table == parent and own.constraint and n not in c.o.unsure and (own.columns == wanted if wanted else own.primary)]
    if len(keys) == 1 and keys[0].overlaps is not None and keys[0].overlaps != bool(k.fk_with_period):
        if keys[0].overlaps:
            _fails(c, "NOT_ALLOWED_HERE", f"{parent} üzerindeki {keys[0].constraint} WITHOUT OVERLAPS; FK'de son kolon PERIOD ile yazılmalı",
                   f"{keys[0].constraint} on {parent} is WITHOUT OVERLAPS; the last column of the foreign key needs PERIOD")
        else:
            _fails(c, "NO_UNIQUE_KEY", f"{parent} üzerindeki {keys[0].constraint} WITHOUT OVERLAPS değil; PERIOD içeren bir FK ona başvuramaz",
                   f"{keys[0].constraint} on {parent} is not WITHOUT OVERLAPS; a foreign key with PERIOD cannot reference it")


def _misplaced(c: "_Check", table: str, e: Any) -> None:
    """[NOT] ENFORCED belongs to the constraint before it, and only CHECK and REFERENCES take it."""
    before = None
    for k in e.constraints or ():
        if k.contype in {_C.CONSTR_ATTR_ENFORCED, _C.CONSTR_ATTR_NOT_ENFORCED}:
            if before not in {_C.CONSTR_CHECK, _C.CONSTR_FOREIGN}:
                _fails(c, "NOT_ALLOWED_HERE", f"{table}.{e.colname}: [NOT] ENFORCED yalnızca CHECK ve REFERENCES'tan sonra yazılabilir", f"{table}.{e.colname}: [NOT] ENFORCED can only follow CHECK and REFERENCES")
                return
        elif not k.contype.name.startswith("CONSTR_ATTR"):
            before = k.contype


def _names(c: "_Check", table: str, constraints: list[tuple[Any, str | None]]) -> None:
    """Two constraints of one table cannot share a name; the same one given twice is merged."""
    named = {(k.conname, k.contype == _C.CONSTR_NOTNULL, column or tuple(x.sval for x in k.keys or ())) if k.contype in {_C.CONSTR_NOTNULL, _C.CONSTR_UNIQUE, _C.CONSTR_PRIMARY}
             else (k.conname, i) for i, (k, column) in enumerate(constraints) if k.conname}
    twice = sorted(name for name, n in Counter(x[0] for x in named).items() if n > 1)
    if twice:
        _fails(c, "ALREADY_EXISTS", f"{table}: {', '.join(twice)} adı birden fazla kısıta verilmiş", f"{table}: the name {', '.join(twice)} is given to more than one constraint")


# ----------------------------------------------------------------- settings


def setting(c: "_Check", node: Any) -> None:
    """SET name = value, RESET name and SHOW name."""
    if not isinstance(node, (ast.VariableSetStmt, ast.VariableShowStmt)) or not node.name or "." in node.name:
        return
    known = catalog.setting(node.name)
    kinds = enums.VariableSetKind
    if isinstance(node, ast.VariableShowStmt):
        if known is not None or node.name.lower() == "all":
            return
    elif node.kind not in {kinds.VAR_SET_VALUE, kinds.VAR_SET_DEFAULT, kinds.VAR_RESET, kinds.VAR_SET_CURRENT}:
        return
    if known is None and node.name.lower() in _NOT_LISTED:
        return
    if known is None:
        near = catalog.settings_like(node.name)
        hint = msg(f" Şunu mu demek istediniz: {near}?", f" Did you mean {near}?") if near else ""
        c.report.warn("DOES_NOT_EXIST", msg(f"PostgreSQL 18'de {node.name} adlı bir ayar yok; sunucuya özel bir ayar değilse ifade hata verir.",
                                            f"PostgreSQL 18 has no setting {node.name}; unless the server adds one of that name, the statement fails.") + hint)
        return
    if known.context in {"internal", "postmaster", "sighup", "backend", "superuser-backend"}:
        why = {"internal": msg("değiştirilemez", "cannot be changed"), "postmaster": msg("sunucu yeniden başlatılmadan değişmez", "only changes when the server restarts"),
               "sighup": msg("yalnızca sunucunun ayar dosyasından ya da ALTER SYSTEM ile değişir", "only changes in the server's configuration, for example with ALTER SYSTEM")}.get(
                   known.context, msg("yalnızca bağlantı kurulurken verilebilir", "can only be given when the connection starts"))
        _fails(c, "NOT_ALLOWED_HERE", f"{node.name} ayarı {why}", f"The setting {node.name} {why}")
        return
    if node.kind != kinds.VAR_SET_VALUE:
        return
    values = [_text(a) for a in node.args or ()]
    if known.kind == "string" or None in values:
        return
    if len(values) > 1:
        _fails(c, "INVALID_VALUE", f"{node.name} tek bir değer alır", f"{node.name} takes a single value")
        return
    if (wrong := _wrong(known, values[0])) is not None:
        _fails(c, "INVALID_VALUE", f"'{values[0]}', {node.name} için geçerli bir değer değil ({wrong})", f"'{values[0]}' is not a value for {node.name} ({wrong})")


def _text(node: Any) -> str | None:
    value = node.val if isinstance(node, ast.A_Const) else None
    if isinstance(value, ast.Integer):
        return str(value.ival or 0)
    return value.fval if isinstance(value, ast.Float) else value.sval if isinstance(value, ast.String) else None


def _wrong(known: "catalog.Setting", value: str) -> str | None:
    """What a setting takes instead of this value; None when the value is fine or cannot be judged."""
    if known.kind == "bool":
        text = value.lower()
        fine = text in {"1", "0"} or (len(text) > 0 and any(b.startswith(text) for b in _BOOLEANS) and text != "o")
        return None if fine else "on, off"
    if known.kind == "enum":
        return None if value.lower() in {*known.values, *_HIDDEN} else ", ".join(known.values)
    if re.match(r"\s*[+-]?0[xX]?[0-9a-fA-F]+", value):         # hexadecimal and octal
        return None
    units = _MEMORY if known.unit and known.unit.endswith("B") else _TIME if known.unit else {}
    allowed = msg(f"birimler: {', '.join(units)}", f"units: {', '.join(units)}") if units else msg("birimsiz bir sayı", "a number without a unit")
    found = _NUMBER.fullmatch(value)
    if found is None or (found[2] and found[2] not in units):
        return allowed
    number = float(found[1])
    if units:
        base = float(re.match(r"\d*", known.unit)[0] or 1) * units[known.unit.lstrip("0123456789")]
        number = number * units[found[2]] / base if found[2] else number
    # a value in another unit is rounded in steps: next to the limit it is not judged
    margin = 0 if known.kind != "integer" else 1 if found[2] else 0
    number = round(number) if known.kind == "integer" else number
    if number < known.low - margin or number > known.high + margin:
        return msg(f"{known.low:.15g} ile {known.high:.15g} arasında", f"from {known.low:.15g} to {known.high:.15g}") + (f" {known.unit}" if known.unit else "")
    return None


__all__ = ["check", "setting"]
