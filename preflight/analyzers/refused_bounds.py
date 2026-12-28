"""Partition bounds that PostgreSQL refuses: overlapping ones, empty ranges, a second default partition, the wrong kind.

Part of refused.py. The bounds of the other partitions come from the snapshot (pg_get_expr of relpartbound) and from the
script. Values are compared only when their order is certain: numbers, dates and timestamps in ISO form, booleans, uuid; text
only for equality. A timestamp with time zone that is written without an offset means another moment in each time zone, so an
overlap is reported only when there is one in every time zone. Measured on PostgreSQL 18 (tests/test_refused_bounds.py).
https://www.postgresql.org/docs/18/sql-createtable.html#SQL-CREATETABLE-PARTITION
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal, InvalidOperation
from math import gcd
from typing import TYPE_CHECKING, Any

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.analyzers import literals
from preflight.analyzers.dependents import bounds_under
from preflight.i18n import msg

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

_STRATEGIES = {"r": "RANGE", "l": "LIST", "h": "HASH"}
_LOW, _HIGH = -1, 1
_TIMESTAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,6}))?)?)?(?:\s*(Z|[+-]\d\d(?::?\d\d)?))?")


def _key(c: "_Check", parent: str) -> tuple[str, list[str | None]] | None:
    """The strategy, and the type of each key column (None: an expression, or not known)."""
    table = c.r.table(parent)
    text = c.o.partition_keys.get(parent) or (table.partition_key if table is not None and parent not in c.o.created else None)
    if not text:
        return None
    try:
        spec = parse_sql(f"CREATE TABLE x () PARTITION BY {text}")[0].stmt.partspec
    except ParseError:
        return None
    types = c.o.types_of(table, parent)
    strategy = getattr(spec.strategy, "value", spec.strategy)
    return str(strategy)[0], [types.get(p.name) if p.name else None for p in spec.partParams]


def _parse(bound: str) -> Any:
    try:
        return parse_sql(f"CREATE TABLE x PARTITION OF y {bound}")[0].stmt.partbound
    except ParseError:
        return None


def check(c: "_Check", child: str, parent: str, bound: Any) -> None:
    key = _key(c, parent)
    if key is None:
        return
    strategy, types = key
    others = {n: b for n, (_, text) in bounds_under(c.o, c.r, parent).items() if n != child and (b := _parse(text)) is not None}
    if bound.is_default:
        if strategy == "h":
            c.fails("PARTITION_BOUND", msg(f"{parent} HASH ile bölümlenmiş; DEFAULT bölümü olamaz, ifade hata verir.",
                                           f"{parent} is partitioned by HASH; it cannot have a DEFAULT partition, the statement fails."))
        elif (there := next((n for n, b in others.items() if b.is_default), None)) is not None:
            c.fails("PARTITION_BOUND", msg(f"{parent} tablosunun zaten bir DEFAULT bölümü var ({there}); ifade hata verir.",
                                           f"{parent} already has a DEFAULT partition ({there}); the statement fails."))
        return
    given = str(bound.strategy)
    if given != strategy:
        c.fails("PARTITION_BOUND", msg(f"{parent} {_STRATEGIES.get(strategy)} ile bölümlenmiş, verilen sınır {_STRATEGIES.get(given)} için; ifade hata verir.",
                                       f"{parent} is partitioned by {_STRATEGIES.get(strategy)} and the bound is one for {_STRATEGIES.get(given)}; the statement fails."))
        return
    others = {n: b for n, b in others.items() if not b.is_default}
    if strategy == "h":
        _hash(c, bound, others)
        return
    for side in (bound.lowerdatums, bound.upperdatums) if strategy == "r" else ():
        if len(side) != len(types):
            c.fails("PARTITION_BOUND", msg(f"{parent} tablosunun bölümleme anahtarında {len(types)} kolon var, sınırda {len(side)} değer; ifade hata verir.",
                                           f"The partition key of {parent} has {len(types)} columns and the bound has {len(side)} values; the statement fails."))
            return
    if not _readable(c, bound, types, strategy):
        return
    if strategy == "l":
        mine = {v for d in bound.listdatums if (v := _value(d, types[0], 0)) is not None}
        for name, other in others.items():
            if common := mine & {_value(d, types[0], 0) for d in other.listdatums}:
                _overlap(c, name, ", ".join(sorted(str(v[1]) if v[0] != "null" else "NULL" for v in common)))
                return
        return
    ranges = [_range(bound, types, shift) for shift in (-15, 0, 15)]
    if all(r is not None and _compare(r[0], r[1]) >= 0 for r in ranges):
        c.fails("PARTITION_BOUND", msg("FROM, TO'dan küçük değil: aralık boş; ifade hata verir.", "FROM is not less than TO: the range is empty; the statement fails."))
        return
    for name, other in others.items():
        theirs = [_range(other, types, shift) for shift in (-15, 0, 15)]
        mine_text, other_text = ([[_text(d) for d in side] for side in (b.lowerdatums, b.upperdatums)] for b in (bound, other))
        same_edge = mine_text[0] == other_text[0] or mine_text[1] == other_text[1]
        if same_edge or all(r is not None and t is not None and _meet(r, t) for r, t in zip(ranges, theirs)):
            _overlap(c, name, RawStream()(other).removeprefix("FOR VALUES "))
            return


def _overlap(c: "_Check", name: str, what: str) -> None:
    c.fails("PARTITION_BOUND", msg(f"Sınır, {name} bölümününkiyle çakışıyor ({what}); ifade hata verir.",
                                   f"The bound overlaps the one of the partition {name} ({what}); the statement fails."))


def _hash(c: "_Check", bound: Any, others: dict[str, Any]) -> None:
    """"… no two partitions … overlap", and "every modulus must be a factor of the next larger modulus"."""
    modulus, remainder = bound.modulus, bound.remainder
    if modulus <= 0 or not 0 <= remainder < modulus:
        c.fails("PARTITION_BOUND", msg(f"MODULUS {modulus}, REMAINDER {remainder}: kalan, moddan küçük olmalı; ifade hata verir.",
                                       f"MODULUS {modulus}, REMAINDER {remainder}: the remainder has to be less than the modulus; the statement fails."))
        return
    for name, other in others.items():
        if other.modulus % modulus and modulus % other.modulus:
            c.fails("PARTITION_BOUND", msg(f"MODULUS {modulus}, {name} bölümünün MODULUS {other.modulus} değeriyle uyuşmuyor (biri öbürünün katı olmalı); ifade hata verir.",
                                           f"MODULUS {modulus} does not go with MODULUS {other.modulus} of the partition {name} (one has to be a multiple of the other); the statement fails."))
            return
        if (remainder - other.remainder) % gcd(modulus, other.modulus) == 0:
            _overlap(c, name, f"MODULUS {other.modulus}, REMAINDER {other.remainder}")
            return


def _readable(c: "_Check", bound: Any, types: list[str | None], strategy: str) -> bool:
    sides = [zip(bound.lowerdatums, types), zip(bound.upperdatums, types)] if strategy == "r" else [((d, types[0]) for d in bound.listdatums)]
    for datum, type_name in (pair for side in sides for pair in side):
        t = literals.describe(type_name, c.r)
        if t is not None and isinstance(datum, ast.A_Const) and isinstance(datum.val, ast.String) and literals.unreadable(datum.val.sval, t):
            c.fails("INVALID_VALUE", msg(f"'{datum.val.sval}', {type_name} tipinde bir değer değil; ifade hata verir.",
                                         f"'{datum.val.sval}' is not a value of the type {type_name}; the statement fails."))
            return False
    return True


# ----------------------------------------------------------------- values


def _text(datum: Any) -> str:
    return RawStream()(datum).lower() if isinstance(datum, ast.ColumnRef) else RawStream()(datum)


def _value(datum: Any, type_name: str | None, shift: int) -> tuple[str, Any] | None:
    """A value that can be compared with others of the same column: (its kind, the value). None: not certain. ``shift``:
    hours to add to a timestamp with time zone that has no offset."""
    if isinstance(datum, ast.TypeCast) and isinstance(datum.arg, ast.A_Const):
        inner = RawStream()(datum.typeName).lower()
        if literals._GROUPS.get(inner) != literals._GROUPS.get((type_name or "").partition("(")[0].strip().lower()) or inner not in {
                "date", "text", "uuid", "integer", "bigint", "boolean", (type_name or "").lower()}:
            return None
        datum = datum.arg
    if not isinstance(datum, ast.A_Const):
        return None
    if datum.isnull:
        return "null", None
    v = datum.val
    if isinstance(v, ast.Boolean):
        return "boolean", v.boolval
    raw = str(v.ival) if isinstance(v, ast.Integer) else v.fval if isinstance(v, ast.Float) else v.sval if isinstance(v, ast.String) else None
    if raw is None:
        return None
    plain = (type_name or "").lower()
    if type_name is None:
        return ("number", Decimal(raw)) if not isinstance(v, ast.String) else None
    group = literals._GROUPS.get(re.sub(r"\s*\(.*?\)", "", plain))
    if group == "number":
        if plain.startswith(("real", "float", "double")):
            return None
        try:
            number = Decimal(raw.strip())
        except InvalidOperation:
            return None
        return ("number", number) if number.is_finite() and (number == int(number) or plain.startswith(("numeric", "decimal"))) else None
    if group == "boolean":
        return ("boolean", raw.strip().lower() in {"t", "true", "1", "on", "yes", "y"}) if raw.strip().lower() in {
            "t", "true", "1", "on", "yes", "y", "f", "false", "0", "off", "no", "n"} else None
    if group == "uuid":
        return "uuid", re.sub(r"[{}-]", "", raw).lower()
    if group == "date":
        return _moment(raw.strip(), plain, shift)
    if group == "string":
        return "text", raw.rstrip(" ") if plain.startswith(("char(", "character(", "bpchar")) else raw
    return "other", raw         # enums and the like: equal texts are equal values


def _moment(raw: str, plain: str, shift: int) -> tuple[str, Any] | None:
    found = _TIMESTAMP.fullmatch(raw)
    if found is None:
        return None
    y, m, d, hh, mm, ss, fraction, zone = found.groups()
    try:
        at = dt.datetime(int(y), int(m), int(d), int(hh or 0), int(mm or 0), int(ss or 0), int((fraction or "0").ljust(6, "0")))
        if plain == "date":
            return "date", at.replace(hour=0, minute=0, second=0, microsecond=0)
        if "without" in plain or not ("with time zone" in plain or plain.startswith("timestamptz")):
            return "date", at
        if zone is None:
            return "date", at + dt.timedelta(hours=shift)
        digits = zone.replace(":", "")
        offset = 0 if zone == "Z" else (int(digits[1:3]) * 60 + int(digits[3:5] or 0)) * (-1 if digits[0] == "-" else 1)
        return "date", at - dt.timedelta(minutes=offset)
    except (ValueError, OverflowError):
        return None


def _range(bound: Any, types: list[str | None], shift: int) -> tuple[list, list] | None:
    """(lower, upper); each value is (-1 MINVALUE / 0 / 1 MAXVALUE, value)."""
    out = []
    for side in (bound.lowerdatums, bound.upperdatums):
        values: list[tuple[int, Any]] = []
        for datum, type_name in zip(side, types):
            if isinstance(datum, ast.ColumnRef):
                word = datum.fields[0].sval.lower()
                if word not in {"minvalue", "maxvalue"}:
                    return None
                values.append((_LOW if word == "minvalue" else _HIGH, None))
                continue
            found = _value(datum, type_name, shift)
            if found is None or found[0] not in {"number", "date", "boolean", "uuid"}:
                return None
            values.append((0, found[1]))
        out.append(values)
    return out[0], out[1]


def _compare(a: list, b: list) -> int:
    """partition_rbound_cmp in src/backend/partitioning/partbounds.c: what follows a MINVALUE or MAXVALUE does not count."""
    for (kind_a, value_a), (kind_b, value_b) in zip(a, b):
        if kind_a != kind_b:
            return -1 if kind_a < kind_b else 1
        if kind_a != 0:
            return 0
        if value_a != value_b:
            return -1 if value_a < value_b else 1
    return 0


def _meet(a: tuple[list, list], b: tuple[list, list]) -> bool:
    return _compare(a[0], b[1]) < 0 and _compare(b[0], a[1]) < 0


__all__ = ["check"]
