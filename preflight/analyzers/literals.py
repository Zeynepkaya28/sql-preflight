"""Types and constants: whether PostgreSQL can compare two of them, assign one to the other, or read a quoted constant as a
value of a type. All of it was measured on PostgreSQL 18 (tests/test_refused_queries.py).

Only types whose casts and operators were checked are judged; for any other the answer is "nothing to report". A cast or
comparison that somebody added to the database (Snapshot.own_operators) can make a refused statement work, so those are
reported as possible then.
https://www.postgresql.org/docs/18/typeconv.html, https://www.postgresql.org/docs/18/datatype.html
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver

INTEGERS = {"smallint": 15, "int2": 15, "integer": 31, "int": 31, "int4": 31, "bigint": 63, "int8": 63}
_GROUPS = {
    **dict.fromkeys(["text", "varchar", "character varying", "char", "character", "bpchar"], "string"),
    **dict.fromkeys([*INTEGERS, "numeric", "decimal", "real", "float4", "double precision", "float8"], "number"),
    **dict.fromkeys(["serial", "bigserial", "smallserial", "serial4", "serial8", "serial2"], "number"),
    **dict.fromkeys(["boolean", "bool"], "boolean"), "uuid": "uuid", "bytea": "bytea", "json": "json", "jsonb": "jsonb",
    **dict.fromkeys(["date", "timestamp", "timestamp without time zone", "timestamptz", "timestamp with time zone"], "date"),
}
_SERIAL = {"serial": "integer", "serial4": "integer", "bigserial": "bigint", "serial8": "bigint", "smallserial": "smallint", "serial2": "smallint"}
COMPARISONS = {"=", "<>", "<", ">", "<=", ">="}
PATTERNS = {"~~", "!~~", "~~*", "!~~*", "~", "!~", "~*", "!~*"}
_DATE_WORDS = {"now", "today", "tomorrow", "yesterday", "epoch", "infinity", "-infinity", "+infinity"}
_DIGITS = r"\d(_?\d)*"
_INTEGER = re.compile(rf"[+-]?({_DIGITS}|0[xX](_?[0-9a-fA-F])+|0[oO](_?[0-7])+|0[bB](_?[01])+)")
_NUMERIC = re.compile(rf"[+-]?({_DIGITS}(\.({_DIGITS})?)?|\.{_DIGITS})([eE][+-]?{_DIGITS})?")
_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)(?:[ T](\d{1,2}):(\d\d))?")
_SPACE = " \t\n\r\v\f"


class Constant(NamedTuple):
    """A constant in a statement. kind: string (quoted, its type is not decided yet), integer, number, boolean, null."""

    kind: str
    value: Any


class Type(NamedTuple):
    group: str                      # one of _GROUPS, "enum:schema.name", or "array"
    name: str                       # the plain name, without schema pg_catalog and modifiers
    length: int | None = None       # of varchar(n)
    labels: tuple[str, ...] | None = None


def describe(text: str | None, resolver: "Resolver") -> Type | None:
    """The type a text such as "character varying(20)" or "app.status" names; None when it is not one that is judged."""
    if not text:
        return None
    if text.rstrip().endswith("]"):
        return Type("array", text)
    plain, length = text.replace("pg_catalog.", ""), None
    if "(" in plain:
        head, _, rest = plain.partition("(")
        inside, _, tail = rest.partition(")")
        length = int(inside) if inside.strip().isdigit() else None
        plain = f"{head.strip()} {tail.strip()}".strip()
    if (group := _GROUPS.get(plain.lower())) is not None and '"' not in plain:
        name = _SERIAL.get(plain.lower(), plain.lower())
        return Type(group, name, length if name in {"varchar", "character varying"} else None)
    found = resolver._user_type(text)
    if found is None:
        return None
    name = f"{found.schema}.{found.name}"
    if name in resolver.objects.dropped_types:
        return None
    if found.kind == "enum":
        changed = name in resolver.objects.altered_enums or name in resolver.objects.created_types
        return Type(f"enum:{name}", name, labels=None if changed else tuple(found.enum_labels))
    return describe(found.base_type, resolver) if found.kind == "domain" else None


def of_constant(c: Constant) -> Type | None:
    return {"integer": Type("number", "integer"), "number": Type("number", "numeric"), "boolean": Type("boolean", "boolean")}.get(c.kind)


def comparable(left: Type, right: Type) -> bool:
    if "array" in (left.group, right.group):
        return True         # not judged
    return left.group == right.group and left.group != "json"


def assignable(source: Type, target: Type) -> bool:
    """Whether an assignment cast exists (pg_cast; every type can be assigned to a string as its text form)."""
    if source.group == target.group or target.group == "string":
        return True
    return {source.group, target.group} == {"json", "jsonb"}


def matches_patterns(t: Type) -> bool:
    """Whether LIKE and the regular expression operators exist for it."""
    return t.group in {"string", "bytea", "array"}


def unreadable(value: str, t: Type) -> bool:
    """Whether the input function of the type refuses the text of a quoted constant."""
    text = value.strip(_SPACE)
    if t.group == "array":
        return not text.startswith(("{", "["))
    if t.group.startswith("enum:"):
        return t.labels is not None and value not in t.labels
    if t.name in INTEGERS:
        return not _INTEGER.fullmatch(text) or out_of_range(value, t)
    if t.group == "number":
        if text.lower() in {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
            return False
        return not (_NUMERIC.fullmatch(text) or re.match(r"[+-]?0[xXoObB]", text))
    if t.group == "boolean":
        low = text.lower()
        return not (low and (any(w.startswith(low) for w in ("true", "false", "yes", "no")) or low in {"on", "of", "off", "1", "0"}))
    if t.group == "uuid":
        bare = value[1:-1] if value.startswith("{") and value.endswith("}") else value
        return not re.fullmatch(r"([0-9a-fA-F]{4}-?){7}[0-9a-fA-F]{4}", bare)
    if t.group in {"json", "jsonb"}:
        try:
            json.loads(value, parse_constant=_no_constant)
        except (ValueError, RecursionError) as error:
            return not isinstance(error, RecursionError)
        return False
    return t.group == "date" and _bad_date(text)


def _no_constant(name: str) -> None:
    raise ValueError(name)          # NaN and Infinity: Python reads them, JSON does not have them


def _bad_date(text: str) -> bool:
    """Sure cases only: no digit and not a special word, or an ISO date that is not in the calendar."""
    if not any(ch.isdigit() for ch in text):
        return not any(word in _DATE_WORDS for word in text.lower().split())
    found = _ISO_DATE.match(text)
    if found is None:
        return False
    year, month, day, hour, minute = (int(x) if x else 0 for x in found.groups())
    try:
        dt.date(year or 4, month, day)
    except ValueError:
        return True
    return hour > 24 or minute > 59


def out_of_range(value: str, t: Type) -> bool:
    """Whether a whole number does not fit into the integer type."""
    bits = INTEGERS.get(t.name)
    text = value.strip(_SPACE).replace("_", "")
    if bits is None or not re.fullmatch(r"[+-]?\d+", text):
        return False
    return not -(1 << bits) <= int(text) < 1 << bits


def too_long(value: str, t: Type) -> bool:
    """https://www.postgresql.org/docs/18/datatype-character.html: only spaces beyond the length are cut off."""
    return t.length is not None and len(value.rstrip(" ")) > t.length
