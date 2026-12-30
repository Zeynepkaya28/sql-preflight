"""Which table an INSERT, UPDATE, DELETE or MERGE on a view writes to.

PostgreSQL turns the statement into one on the table under the view when the view is automatically updatable: one table
or view in FROM, no WITH, DISTINCT, GROUP BY, HAVING, LIMIT, OFFSET, set operation, aggregate, window or set-returning
function (https://www.postgresql.org/docs/18/sql-createview.html, "Updatable Views"). The snapshot has PostgreSQL's own
answer for each view (pg_relation_is_updatable), so those rules are not repeated here. An INSTEAD OF trigger or an
unconditional DO INSTEAD rule takes the place of that, at the first view on the way down that has one; other rules run
besides (https://www.postgresql.org/docs/18/rules-update.html). Measured on PostgreSQL 18 (tests/test_view_writes.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING

from pglast import ast, parse_sql
from pglast.parser import ParseError

from preflight.analyzers.refused_content import _rows as values_of
from preflight.i18n import msg
from preflight.metadata.models import Rule, View
from preflight.parser import parse
from preflight.parser.models import Modification, ParsedStatement, TableRef

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver


@dataclass
class ViewWrite:
    """One modification whose target is a view."""

    operation: str
    events: list[str]
    views: list[str]                                        # the one the statement names, then those under it
    table: TableRef | None = None                           # None: a trigger or rule writes instead, or it is not known
    columns: list[str] | None = None                        # of ``table``, or of the last view when there is none
    inserted: list[str] | None = None                       # INSERT without a column list: the columns the view has
    filtered: bool = False                                  # a view on the way has a WHERE
    reads: list[TableRef] = field(default_factory=list)     # what else the views' queries read
    calls: list[str] = field(default_factory=list)          # the functions they call
    ruled: list[View] = field(default_factory=list)         # views whose rules run, besides or instead
    triggered: View | None = None                           # its INSTEAD OF triggers write
    instead: View | None = None                             # its DO INSTEAD rule writes
    unknown: str | None = None
    refused: str | None = None


@dataclass(frozen=True)
class WritesThroughViews(ParsedStatement):
    """The statement as PostgreSQL runs it: on the tables under the views it names."""

    through: list[ViewWrite] = field(default_factory=list)


def expand(stmt: ParsedStatement, resolver: "Resolver") -> ParsedStatement:
    """``stmt`` itself when it writes to no view."""
    found = [resolve(resolver, m.table, m.operation, m.events, m.columns, _width(stmt) if m is stmt.modifications[0] else None)
             if m.operation != "TRUNCATE" else None for m in stmt.modifications]
    if not any(found):
        return stmt
    modifications: list[Modification] = []
    for m, w in zip(stmt.modifications, found):
        if w is not None and w.table is not None:
            m = replace(m, table=w.table, columns=w.columns, has_where=True if w.filtered and m.has_where is not None else m.has_where)
        modifications.append(m)
    values = {f.name: getattr(stmt, f.name) for f in fields(ParsedStatement)}
    values["modifications"] = modifications
    values["tables_written"] = list(dict.fromkeys([*stmt.tables_written, *(w.table for w in found if w is not None and w.table is not None)]))
    values["where"] = []            # it names the view's columns
    return WritesThroughViews(**values, through=[w for w in found if w is not None])


def through(stmt: ParsedStatement) -> list[ViewWrite]:
    return getattr(stmt, "through", [])


def _width(stmt: ParsedStatement) -> int | None:
    """How many values an INSERT without a column list gives: they go to the view's first columns."""
    if stmt.node_type != "InsertStmt" or len(stmt.modifications) != 1:
        return None
    rows = values_of(parse_sql(stmt.sql)[0].stmt.selectStmt)
    return max(map(len, rows)) if rows else None


def resolve(resolver: "Resolver", target: TableRef | str, operation: str, events: list[str], columns: list[str] | None = None,
            width: int | None = None) -> ViewWrite | None:
    """None when ``target`` is not a view. ``width``: the number of values of an INSERT without a column list."""
    name = resolver.relation(target)[0]
    views = {v.qualified: v for v in resolver.current.views}
    objects = resolver.objects
    if name not in views and not (name in objects.created_views and name in objects.created):
        return None
    # INSERT ... ON CONFLICT DO UPDATE is an INSERT to the view's triggers and rules
    wanted = list(events) if operation == "MERGE" else [operation]
    out = ViewWrite(operation, list(events), [], columns=columns)
    inner = resolver.for_stored()       # pg_get_viewdef wrote the names for the snapshot's own search_path
    only = False
    while name in views or name in objects.created_views:
        out.views.append(name)
        view = views.get(name)
        why = _not_known(name, view, resolver)
        if why is not None:
            out.unknown = why
            return out
        rules = [r for r in view.rules if r.event in wanted]
        if rules and operation == "MERGE":
            out.refused = msg(f"{name} üzerinde rule var; MERGE rule'u olan bir ilişkide çalışmaz, ifade hata verir.",
                              f"{name} has rules; MERGE does not work on a relation with rules, the statement fails.")
            return out
        kinds = {_kind(r) for r in rules}
        if rules:
            out.ruled.append(view)
        if None in kinds:
            out.unknown = msg(f"{name} üzerindeki rule'ların tanımı bilinmiyor; {operation} işleminin hangi tablolara yazdığı belirlenemedi.",
                              f"The rules on {name} are not known; which tables the {operation} writes to could not be determined.")
            return out
        if "instead" in kinds:
            out.instead = view
            return out
        covered = {e for t in view.triggers if t.timing == "INSTEAD OF" for e in t.events}
        if set(wanted) <= covered:
            out.triggered = view
            return out
        if covered & set(wanted) or not set(wanted) <= set(view.updatable) or "conditional" in kinds:
            out.refused = _why_refused(name, operation, "conditional" in kinds)
            return out
        select = _query(view)
        source = select.fromClause[0] if select is not None and len(select.fromClause or ()) == 1 else None
        if not isinstance(source, ast.RangeVar):
            out.unknown = msg(f"{name} view'ının tanımı okunamadı; {operation} işleminin hangi tabloya yazdığı belirlenemedi.",
                              f"The definition of the view {name} could not be read; which table the {operation} writes to could not be determined.")
            return out
        under = output_columns(select)
        if len(out.views) == 1:         # the views above another one keep its old column names (pg_get_viewdef of the snapshot)
            now = objects.view_columns.get(name, {})
            under = {now.get(c, c): column for c, column in under.items()}
        if out.columns is None and operation == "INSERT" and width is not None and len(out.views) == 1 and len(under) == len(select.targetList):
            if width > len(under):
                out.refused = msg(f"INSERT {width} değer veriyor, {name} view'ında {len(under)} kolon var; ifade hata verir.",
                                  f"The INSERT gives {width} values, the view {name} has {len(under)} columns; the statement fails.")
                return out
            out.columns = list(under)[:width]
            out.inserted = out.columns
        if out.inserted is not None and out.columns is not None:
            out.inserted = [under[c] for c in out.inserted if under.get(c)]
        if out.columns is None and operation == "INSERT":
            out.inserted = [under[c] for c in (under if out.inserted is None else out.inserted) if under.get(c)]
        elif out.columns is not None:
            fixed = sorted({c for c in out.columns if c in under and under[c] is None})
            missing = sorted({c for c in out.columns if c not in under})
            if missing:
                out.refused = msg(f"{name} üzerinde {', '.join(missing)} kolonu yok; ifade hata verir.",
                                  f"{name} has no column {', '.join(missing)}; the statement fails.")
                return out
            if fixed:
                out.refused = msg(f"{name} view'ının {', '.join(fixed)} kolonu bir ifade; {operation} ona yazamaz, ifade hata verir.",
                                  f"The column {', '.join(fixed)} of the view {name} is an expression; {operation} cannot write to it, the statement fails.")
                return out
            twice = sorted({c for c in out.columns if [under[x] for x in set(out.columns)].count(under[c]) > 1})
            if twice:
                out.refused = msg(f"{name} view'ının {', '.join(twice)} kolonları aynı kolona yazar; {operation} hata verir.",
                                  f"The columns {', '.join(twice)} of the view {name} write to the same column; {operation} fails.")
                return out
            out.columns = [under[c] for c in out.columns]
        out.filtered = out.filtered or select.whereClause is not None
        only = only or source.inh is False
        name = inner.relation(TableRef(source.relname, source.schemaname))[0]
        body = parse(view.definition).statements[0]
        out.reads += [t for t in body.tables_read if inner.relation(t)[0] != name]
        out.calls += body.functions_called
        if not objects.exists(name, resolver):
            out.unknown = msg(f"{out.views[-1]} view'ının altındaki {name} betikte ad değiştirdi ya da snapshot'ta yok; hangi tabloya yazılacağı belirlenemedi.",
                              f"{name}, the table under the view {out.views[-1]}, was renamed in the script or is not in the snapshot; which table is "
                              "written to could not be determined.")
            return out
    table = resolver.table(name)
    now = objects.columns_of(table, name)
    if out.columns is not None and now is not None and not set(out.columns) <= set(now):
        out.columns = None          # the script renamed one of them
    out.table = TableRef(name.partition(".")[2], name.partition(".")[0], only) if table is None else TableRef(table.name, table.schema, only)
    return out


def _not_known(name: str, view: View | None, resolver: "Resolver") -> str | None:
    objects = resolver.objects
    changed = (name in objects.created and name not in objects.names) or any(on == name for _, on, _ in objects.named)
    if view is None or changed:
        return msg(f"{name} view'ı betikte oluşturuluyor ya da değişiyor; hangi tablolara yazıldığı belirlenemedi.",
                   f"The view {name} is created or changed in the script; which tables are written to could not be determined.")
    if view.triggers is None or view.rules is None or view.updatable is None or view.definition is None:
        return msg(f"Snapshot {name} view'ının trigger'larını ve rule'larını içermiyor (eski bir sürümle alınmış ya da view o anda kilitliydi); "
                   "hangi tablolara yazıldığı belirlenemedi. Snapshot'ı yeniden alın.",
                   f"The snapshot does not have the triggers and rules of the view {name} (taken by an older version, or the view was locked at the "
                   "time); which tables are written to could not be determined. Take the snapshot again.")
    return None


def _why_refused(name: str, operation: str, conditional: bool) -> str:
    if conditional:
        return msg(f"{name} üzerinde koşullu bir DO INSTEAD rule var, koşulsuz bir tane yok; {operation} hata verir.",
                   f"{name} has a conditional DO INSTEAD rule and no unconditional one; {operation} fails.")
    return msg(f"{name} güncellenebilir bir view değil; {operation} hata verir. INSTEAD OF trigger'ı olmayan bir view tek bir tablodan, DISTINCT, GROUP BY, "
               "LIMIT, küme işlemi ve benzeri olmadan seçmelidir.",
               f"{name} is not an updatable view; {operation} fails. A view without an INSTEAD OF trigger has to select from one table, without "
               "DISTINCT, GROUP BY, LIMIT, a set operation and the like.")


def _kind(rule: Rule) -> str | None:
    """instead | conditional (DO INSTEAD with a condition) | also; None when the definition is not known."""
    try:
        node = parse_sql(rule.definition or "")[0].stmt
    except (ParseError, IndexError):
        return None
    if not isinstance(node, ast.RuleStmt):
        return None
    if not node.instead:
        return "also"
    return "instead" if node.whereClause is None else "conditional"


def _query(view: View) -> ast.SelectStmt | None:
    try:
        node = parse_sql(view.definition)[0].stmt
    except (ParseError, IndexError):
        return None
    return node if isinstance(node, ast.SelectStmt) else None


def output_columns(select: ast.SelectStmt) -> dict[str, str | None]:
    """The view's columns -> the column of the table under it, None for an expression or a system column."""
    out: dict[str, str | None] = {}
    for target in select.targetList or ():
        last = target.val.fields[-1] if isinstance(target.val, ast.ColumnRef) else None
        column = last.sval if isinstance(last, ast.String) else None
        name = target.name or column
        if name is not None:
            out[name] = None if column in _SYSTEM_COLUMNS else column
    return out


_SYSTEM_COLUMNS = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}

__all__ = ["ViewWrite", "WritesThroughViews", "expand", "output_columns", "resolve", "through"]
