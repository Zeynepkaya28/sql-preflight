"""PostgreSQL 18's own functions, operators, casts and operator classes, and which of them a call can reach.

catalog18.json holds the rows of pg_type, pg_proc, pg_operator, pg_cast, pg_opclass and pg_settings that every PostgreSQL 18 database has.
tests/test_catalog.py writes it from a server and checks that it still says the same.

Only one question is answered: is there any function (operator, operator class) that takes these types? "No" is certain.
A type that is not known here (an extension's, a composite type) fits everywhere, so it never makes a call wrong.
https://www.postgresql.org/docs/18/typeconv-func.html, https://www.postgresql.org/docs/18/extend-type-system.html
"""

from __future__ import annotations

import json
from difflib import get_close_matches
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver

FILE = Path(__file__).with_name("catalog18.json")
QUOTED = "unknown"              # the type of a quoted constant or NULL whose type is not decided yet
_RANK = {"i": 0, "s": 1, "v": 2}
_FAMILIES = ("any", "anycompatible")


class TypeRow(NamedTuple):
    name: str                   # pg_type.typname; "enum:schema.name" for a type of the user
    shown: str                  # as format_type writes it
    category: str
    kind: str                   # typtype
    element: str | None         # of a true array type
    subtype: str | None         # of a range
    read: str                   # provolatile of the input and the output function
    written: str
    storage: str                # typstorage: p(lain) for a type of fixed length


class Signature(NamedTuple):
    arguments: tuple[str, ...]
    result: str
    kind: str                   # prokind: f, a(ggregate), w(indow); s: a function that returns a set
    variadic: bool
    defaults: int
    volatility: str
    names: tuple[str, ...] = ()     # of the arguments; "": without one


class Setting(NamedTuple):
    kind: str                   # pg_settings.vartype: bool, enum, integer, real, string
    unit: str | None
    low: float
    high: float
    context: str
    values: tuple[str, ...]


@cache
def _settings() -> dict[str, Setting]:
    return {name.lower(): Setting(kind, unit, float(low or 0), float(high or 0), context, tuple(values or ()))
            for name, kind, unit, low, high, context, values in _data()["settings"]}


def setting(name: str) -> Setting | None:
    """Names of settings are not case-sensitive (https://www.postgresql.org/docs/18/config-setting.html)."""
    return _settings().get(name.lower())


def settings_like(name: str) -> str | None:
    return next(iter(get_close_matches(name.lower(), _settings(), 1, 0.8)), None)


@cache
def _data() -> dict[str, Any]:
    return json.loads(FILE.read_text(encoding="utf-8"))


@cache
def types() -> dict[str, TypeRow]:
    return {row[0]: TypeRow(*row) for row in _data()["types"]}


@cache
def _by_shown() -> dict[str, str]:
    return {t.shown: name for name, t in types().items()}


@cache
def _arrays() -> dict[str, str]:
    return {t.element: name for name, t in types().items() if t.element}


@cache
def functions(name: str) -> tuple[Signature, ...]:
    return tuple(_signature(text) for text in _data()["functions"].get(name, ()))


def _signature(text: str) -> Signature:
    arguments, result, kind, variadic, defaults, volatility, *names = text.split(";")
    return Signature(tuple(arguments.split()), result, kind, variadic == "v", int(defaults), volatility, tuple(names[0].split(",")) if names else ())


@cache
def operators(name: str) -> tuple[Signature, ...]:
    """Prefix operators have one argument."""
    return tuple(Signature(tuple(a for a in (left, right) if a != "-"), result, "f", False, 0, "i")
                 for left, right, result in (text.split() for text in _data()["operators"].get(name, ())))


@cache
def _casts() -> dict[tuple[str, str], tuple[str, str]]:
    return {(source, target): (context, volatility) for source, target, context, volatility in (text.split() for text in _data()["casts"])}


@cache
def operator_classes(method: str) -> dict[str, tuple[str, bool]]:
    """Name -> (type, whether it is the default for that type)."""
    return {name: (type_name, default == "d") for name, type_name, default in (text.split() for text in _data()["operator_classes"].get(method, ()))}


# ----------------------------------------------------------------- types


def type_of(text: str | None, resolver: "Resolver") -> str | None:
    """The type a text such as "character varying(20)", "int8" or "app.status" names; None: not known here."""
    from preflight.analyzers import literals

    if not text:
        return None
    text = text.strip()
    if text.endswith("]"):
        element = type_of(text[:text.index("[")], resolver)
        return _arrays().get(element, f"array:{element}" if element.startswith("enum:") else None) if element is not None else None
    plain = text.replace("pg_catalog.", "", 1)
    plain = plain if '"' in plain else plain.lower()
    if "(" in plain:
        head, _, rest = plain.partition("(")
        plain = f"{head.strip()} {rest.partition(')')[2].strip()}".strip()
    if plain.startswith("interval"):
        plain = "interval"
    plain = literals.SERIAL.get(plain, plain)
    if '"' not in plain or plain == '"char"':
        known = {"decimal": "numeric", "int": "int4", "char": "bpchar"}.get(plain) or _by_shown().get(plain) or (plain if plain in types() else None)
        if known is not None:
            return known if types()[known].kind != "p" else None
    found = literals.describe(text, resolver)
    if found is None:
        return None
    return found.group if found.group.startswith("enum:") else type_of(found.name, resolver)


def shown(name: str | None) -> str:
    if name is None:
        return "?"
    row = types().get(name)
    return row.shown if row is not None else name.replace("array:", "").removeprefix("enum:") + ("[]" if name.startswith("array:") else "")


def element_of(name: str) -> str | None:
    if name.startswith("array:"):
        return name.removeprefix("array:")
    row = types().get(name)
    return row.element if row is not None else None


def category(name: str) -> str:
    return "E" if name.startswith("enum:") else "A" if name.startswith("array:") else types()[name].category


def implicit(source: str, target: str) -> bool:
    """Whether PostgreSQL converts the value by itself (can_coerce_type with COERCION_IMPLICIT, src/backend/parser/parse_coerce.c)."""
    if source in (target, QUOTED) or target == "any":
        return True
    if (found := _casts().get((source, target))) is not None:
        return found[0] == "i"
    a, b = element_of(source), element_of(target)
    return a is not None and b is not None and implicit(a, b)


# ----------------------------------------------------------------- calls


def matching(signatures: tuple[Signature, ...], given: list[str | None], names: tuple[str, ...] = ()) -> list[Signature]:
    return [s for s in signatures if fits(s, given, names)]


def fits(signature: Signature, given: list[str | None], names: tuple[str, ...] = ()) -> bool:
    wanted = arguments(signature, len(given), names)
    if wanted is None:
        return False
    pairs = [(g, w) for g, w in zip(given, wanted) if g is not None]
    return all(implicit(g, w) for g, w in pairs if not _polymorphic(w)) and _consistent([p for p in pairs if _polymorphic(p[1])])


def arguments(signature: Signature, count: int, names: tuple[str, ...] = ()) -> list[str] | None:
    """The argument types for a call with ``count`` values: defaults may be left out, VARIADIC takes one or more. ``names``: the
    last values are given by name (https://www.postgresql.org/docs/18/sql-syntax-calling-funcs.html); they cannot stand for one
    that has a value already, nor go to a VARIADIC function (FuncnameGetCandidates, src/backend/catalog/namespace.c)."""
    wanted = list(signature.arguments)
    if names:
        plain, own = count - len(names), signature.names
        if signature.variadic or len(own) != len(wanted) or len(set(names)) != len(names) or not set(names) <= {n for n in own[plain:] if n}:
            return None
        if any(n not in names for n in own[plain:len(wanted) - signature.defaults]):
            return None
        return [*wanted[:plain], *(wanted[own.index(n, plain)] for n in names)]
    if signature.variadic and count >= len(wanted):
        last = {"any": "any", "anyarray": "anyelement", "anycompatiblearray": "anycompatible"}.get(wanted[-1]) or element_of(wanted[-1])
        return None if last is None else [*wanted[:-1], *[last] * (count - len(wanted) + 1)]
    return wanted[:count] if len(wanted) - signature.defaults <= count <= len(wanted) else None


def _polymorphic(name: str) -> bool:
    return name != "any" and name.startswith("any")


def _consistent(pairs: list[tuple[str, str]]) -> bool:
    """https://www.postgresql.org/docs/18/extend-type-system.html#EXTEND-TYPES-POLYMORPHIC. In the "anyelement" family the
    types have to be the same, in the "anycompatible" family they need a common one."""
    for family in _FAMILIES:
        elements: list[str] = []
        for given, wanted in pairs:
            if given == QUOTED or wanted.startswith("anycompatible") != (family == "anycompatible"):
                continue
            what = wanted.removeprefix(family)
            row = types().get(given)
            if what == "array":
                if (element := element_of(given)) is None:
                    if row is not None and row.category == "A":         # int2vector and the like
                        continue
                    return False
                elements.append(element)
            elif what == "range":
                if row is None or row.kind != "r":
                    return False
                elements.append(row.subtype)
            elif what == "multirange":
                if row is None or row.kind != "m":
                    return False
            elif what == "enum" and not given.startswith("enum:"):
                return False
            elif what == "nonarray" and element_of(given) is not None:
                return False
            else:
                elements.append(given)
        same = len(set(elements)) <= 1
        if not same and (family == "any" or len({category(e) for e in elements}) > 1):
            return False
    return True


def best(found: list[Signature], given: list[str | None], names: tuple[str, ...] = ()) -> list[Signature]:
    """"Run through all candidates and keep those with the most exact matches on input types" (typeconv-func.html, step 4.b)."""
    if None in given or len(found) < 2:
        return found
    exact = [sum(g == w for g, w in zip(given, arguments(s, len(given), names) or ())) for s in found]
    return [s for s, n in zip(found, exact) if n == max(exact)]


def result_of(found: list[Signature], given: list[str | None], names: tuple[str, ...] = ()) -> str | None:
    """The type a call returns when that is certain: all functions that may be meant return the same."""
    found = best(found, given, names)
    results = {s.result for s in found}
    only = results.pop() if len(results) == 1 else None
    return only if only in types() and types()[only].kind != "p" else None


# ----------------------------------------------------------------- casts and operator classes


def assignable(source: str, target: str) -> bool:
    """Whether a column of one type takes a value of another without a cast being written (COERCION_ASSIGNMENT)."""
    if source in (target, QUOTED):
        return True
    if (found := _casts().get((source, target))) is not None:
        return found[0] in {"i", "a"}
    a, b = element_of(source), element_of(target)
    if a is None or b is None:
        return category(target) == "S" or any(e is None and category(t) == "A" for t, e in ((source, a), (target, b)))
    return assignable(a, b)


def castable(source: str, target: str) -> bool:
    """Whether x::type exists: a cast in pg_cast, the elements of an array, or through text, to and from the string types
    (find_coercion_pathway, src/backend/parser/parse_coerce.c)."""
    if source in (target, QUOTED) or (source, target) in _casts() or "S" in (category(source), category(target)):
        return True
    a, b = element_of(source), element_of(target)
    if a is None or b is None:      # int2vector and oidvector are arrays too, and are not judged
        return any(e is None and category(t) == "A" for t, e in ((source, a), (target, b)))
    return castable(a, b)


def cast_volatility(source: str, target: str) -> str:
    """provolatile of an explicit cast; one without a function of its own goes through the text form of the value."""
    if source == target:
        return "i"
    found = _casts().get((source, target))
    if found is not None and found[1] != "-":
        return "i" if found[1] == "b" else found[1]
    a, b = element_of(source), element_of(target)
    if a is not None and b is not None:
        return cast_volatility(a, b)
    written = "s" if source.startswith(("enum:", "array:")) else types()[source].written
    read = "s" if target.startswith(("enum:", "array:")) else types()[target].read
    return max(written, read, key=_RANK.__getitem__)


def takes(class_type: str, column: str) -> bool:
    """Whether an operator class for one type can index a column of another: "binary coercible" (GetDefaultOpClass and
    ResolveOpClass, src/backend/commands/indexcmds.c)."""
    if class_type == column or class_type == "any":
        return True
    if class_type.startswith("any"):
        return _consistent([(column, class_type)])
    context, volatility = _casts().get((column, class_type), ("", ""))
    return context == "i" and volatility == "b"


__all__ = ["arguments", "assignable", "best", "matching", "result_of", "type_of", "implicit", "castable", "cast_volatility", "operator_classes", "takes"]
