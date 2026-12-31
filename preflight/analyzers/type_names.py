"""Types that the script renames or moves to another schema.

A column keeps its type under the new name: "ALTER TYPE ... RENAME TO" changes only the name
(https://www.postgresql.org/docs/18/sql-altertype.html). ALTER TYPE st RENAME TO st_old; CREATE TYPE st ...; ALTER TABLE ...
ALTER COLUMN ... TYPE st; DROP TYPE st_old is the usual way to take a label out of an enum, and between these statements "st"
means another type than the one in the snapshot. A type in a text such as ``app.st[]`` is what is followed here.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pglast import ast, parse_sql
from pglast.stream import RawStream

from preflight.parser.models import cut

if TYPE_CHECKING:
    from preflight.analyzers.dependents import ScriptObjects
    from preflight.analyzers.resolver import Resolver

_PLAIN = re.compile(r"[a-z_][a-z0-9_$]*")
_TEXT = re.compile(r'((?:"[^"]*"|[^"\[(])+)(.*)', re.S)       # the name, and what follows: [] or a length


def _parts(name: str) -> list[str]:
    return [p[1:-1] if p.startswith('"') else p.lower() for p in re.findall(r'"[^"]*"|[^."]+', name.strip())]


def _quoted(name: str) -> str:
    return name if _PLAIN.fullmatch(name) else f'"{name}"'


def renamed(text: str | None, now: Callable[[str], str | None], full: Callable[[str], str]) -> str | None:
    """``text`` with the name its type has now. ``full``: the qualified name of an unqualified one; ``now``: None when that type
    keeps its name. A schema is written when it was before, or when the type is in another one."""
    if not text or (found := _TEXT.fullmatch(text)) is None:
        return text
    parts = _parts(found[1])
    if len(parts) > 2 or not parts:
        return text
    was = ".".join(parts) if len(parts) == 2 else full(parts[0])
    if (new := now(was)) is None:
        return text
    schema, _, bare = new.partition(".")
    space = found[1][len(found[1].rstrip()):]
    return (f"{_quoted(schema)}." if len(parts) == 2 or schema != was.partition(".")[0] else "") + _quoted(bare) + space + found[2]


def in_path(path: Iterable[str], names: set[str]) -> Callable[[str], str]:
    """What an unqualified name in a text of the snapshot means."""
    return lambda bare: next((f"{s}.{bare}" for s in path if f"{s}.{bare}" in names), bare)


def definition(node: Any, resolver: "Resolver") -> Any:
    """A CREATE FUNCTION of the snapshot, just parsed, with the names that its types have at this point of the script."""
    return _retype(node, resolver.current.type_text) if resolver.objects.type_names else node


def _retype(node: Any, follow: Callable[[str | None], str | None]) -> Any:
    for t in [*(p.argType for p in node.parameters or ()), node.returnType]:
        if t is not None and t.names and len(t.names) < 3:
            was = ".".join(f'"{n.sval}"' for n in t.names)
            if (now := follow(was)) != was:
                t.names = tuple(ast.String(sval=p) for p in _parts(now))
    return node


def rename(o: "ScriptObjects", resolver: "Resolver", old: str, new: str) -> None:
    """ALTER TYPE old RENAME or SET SCHEMA, before the names in ``o`` have changed."""
    from preflight.analyzers import refused_ddl

    labels = refused_ddl.labels_of(o, resolver, old)

    def follow(text: str | None) -> str | None:
        if not text or cut(old)[2].lower() not in text.lower():
            return text
        return renamed(text, lambda name: new if name == old else None, resolver.type_name)

    for table, types in list(o.types.items()):
        after = {c: follow(t) for c, t in types.items()}
        if after != types:
            if o.typed.get(table) is types:
                o.typed = {**o.typed, table: after}
            o.types[table] = after
    for name, fields in list(o.composites.items()):
        if fields is not None:
            o.composites[name] = {n: follow(t) for n, t in fields.items()}
    for name, view in list(o.views.items()):
        if view.columns is not None and (after := [[c, follow(t)] for c, t in view.columns]) != view.columns:
            o.views[name] = replace(view, columns=after)
    if any(cut(old)[2] in RawStream()(node) for node in o.made_functions.values()):
        after = {id(node): _retype(parse_sql(RawStream()(node))[0].stmt, follow) for node in o.made_functions.values()}
        o.new_functions = [(name, after.get(id(node), node)) for name, node in o.new_functions]
        made, moved = {}, {}
        for identity, node in o.made_functions.items():
            head, _, args = identity.partition("(")
            now = f"{head}({', '.join(new if a == old else a for a in args.removesuffix(')').split(', '))})"
            made[now], moved[identity] = after[id(node)], now
        o.made_functions = made
        o.edges = [replace(e, on=moved.get(e.on, e.on)) if e.on_kind == "function" else e for e in o.edges]
        o.edges = [replace(e, name=moved.get(e.name, e.name)) if e.kind == "function" else e for e in o.edges]
    scripted = resolver.types_in_script
    for key, made in list(scripted.items()):
        if made.base_type:
            scripted[key] = made = replace(made, base_type=follow(made.base_type))
        if resolver.type_name(key) == old:
            del scripted[key]
            scripted[new] = replace(made, schema=new.partition(".")[0], name=new.partition(".")[2])
    if labels is not None:
        o.enum_labels = {**{n: k for n, k in o.enum_labels.items() if n != old}, new: labels}
    o.altered_enums = {new if n == old else n for n in o.altered_enums}
    o.new_labels = {(new if n == old else n, label): v for (n, label), v in o.new_labels.items()}
    in_snapshot = any(f"{t.schema}.{t.name}" == old for t in resolver.snapshot.types)
    if old in o.type_names or (in_snapshot and old not in o.created_types | o.dropped_types):
        o.type_names = {**{n: was for n, was in o.type_names.items() if n != old}, new: o.type_names.get(old, old)}
    o.edges = [replace(e, on=new) if e.on_kind == "type" and e.on == old else
               replace(e, name=new) if e.kind in {"type", "attribute"} and e.name == old else e for e in o.edges]
    o.dropped_types.add(old)
    o.created_types.discard(old)
    o.created_types.add(new)
    o.dropped_types.discard(new)


__all__ = ["definition", "in_path", "rename", "renamed"]
