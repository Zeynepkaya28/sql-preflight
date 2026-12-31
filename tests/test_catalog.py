"""catalog18.json against a real PostgreSQL 18. ``python tests/test_catalog.py <dsn>`` writes the file again."""

from __future__ import annotations

import json
import sys
from typing import Any

import psycopg
import pytest

from preflight.analyzers import catalog

_VOLATILITY = "(SELECT p.provolatile::text FROM pg_proc p WHERE p.oid = {})"
_OURS = "oid < 16384"           # FirstNormalObjectId, src/include/access/transam.h


def rows_of(conn: psycopg.Connection) -> dict[str, Any]:
    def fetch(sql: str) -> list[list[Any]]:
        return [list(r) for r in conn.execute(sql).fetchall()]

    types = fetch(f"""
        SELECT t.typname::text, format_type(t.oid, NULL), t.typcategory::text, t.typtype::text, e.typname::text, s.typname::text,
               {_VOLATILITY.format('t.typinput')}, {_VOLATILITY.format('t.typoutput')}, t.typstorage::text
        FROM pg_type t LEFT JOIN pg_type e ON e.oid = t.typelem AND e.typarray = t.oid
        LEFT JOIN pg_range r ON r.rngtypid = t.oid LEFT JOIN pg_type s ON s.oid = r.rngsubtype
        WHERE t.{_OURS} AND t.typnamespace = 'pg_catalog'::regnamespace AND t.typtype <> 'c'
          AND NOT EXISTS (SELECT 1 FROM pg_type x WHERE x.typarray = t.oid AND x.typtype = 'c') ORDER BY 1""")
    functions: dict[str, list[str]] = {}
    for name, *signature in fetch(f"""
            SELECT p.proname::text, ARRAY(SELECT t.typname::text FROM unnest(p.proargtypes) WITH ORDINALITY u(type, n) JOIN pg_type t ON t.oid = u.type ORDER BY n),
                   r.typname::text, CASE WHEN p.proretset THEN 's' ELSE p.prokind::text END, p.provariadic <> 0, p.pronargdefaults, p.provolatile::text,
                   -- without the OUT ones, which have no place in a call
                   coalesce((SELECT string_agg(n, ',' ORDER BY i) FROM unnest(p.proargnames, p.proargmodes) WITH ORDINALITY u(n, m, i)
                             WHERE coalesce(m, 'i') IN ('i', 'b', 'v')), '')
            FROM pg_proc p JOIN pg_type r ON r.oid = p.prorettype
            WHERE p.{_OURS} AND p.pronamespace = 'pg_catalog'::regnamespace AND p.prokind <> 'p' ORDER BY 1, 2, 3"""):
        arguments, result, kind, variadic, defaults, volatility, names = signature
        functions.setdefault(name, []).append(f"{' '.join(arguments)};{result};{kind};{'v' if variadic else ''};{defaults};{volatility}" + (f";{names}" if names.strip(',') else ""))
    operators: dict[str, list[str]] = {}
    for name, left, right, result in fetch(f"""
            SELECT o.oprname::text, coalesce(l.typname::text, '-'), r.typname::text, t.typname::text FROM pg_operator o
            LEFT JOIN pg_type l ON l.oid = o.oprleft JOIN pg_type r ON r.oid = o.oprright JOIN pg_type t ON t.oid = o.oprresult
            WHERE o.{_OURS} ORDER BY 1, 2, 3"""):
        operators.setdefault(name, []).append(f"{left} {right} {result}")
    casts = fetch(f"""
        SELECT s.typname || ' ' || t.typname || ' ' || c.castcontext::text || ' '
               || CASE c.castmethod WHEN 'b' THEN 'b' WHEN 'f' THEN {_VOLATILITY.format('c.castfunc')} ELSE '-' END
        FROM pg_cast c JOIN pg_type s ON s.oid = c.castsource JOIN pg_type t ON t.oid = c.casttarget WHERE c.{_OURS} ORDER BY 1""")
    classes: dict[str, list[str]] = {}
    for method, text in fetch(f"""
            SELECT a.amname::text, o.opcname || ' ' || t.typname || ' ' || CASE WHEN o.opcdefault THEN 'd' ELSE '-' END
            FROM pg_opclass o JOIN pg_am a ON a.oid = o.opcmethod JOIN pg_type t ON t.oid = o.opcintype WHERE o.{_OURS} ORDER BY 1, 2"""):
        classes.setdefault(method, []).append(text)
    # a function that only PostgreSQL itself can call says nothing about a call in a script
    functions = {n: f for n, f in functions.items() if not all("internal" in x.split(";")[0].split() + [x.split(";")[1]] for x in f)}
    settings = fetch("""SELECT name, vartype, unit, min_val, max_val, context, enumvals FROM pg_settings
                        WHERE name !~ '[.]' ORDER BY lower(name)""")
    return {"settings": settings, "types": types, "functions": functions, "operators": operators, "casts": [c for c, in casts], "operator_classes": classes}


def written(data: dict[str, Any]) -> str:
    lists = [f'"settings": [\n{",\n".join(json.dumps(s) for s in data["settings"])}\n]', f'"types": [\n{",\n".join(json.dumps(t) for t in data["types"])}\n]']
    for key in ("functions", "operators", "operator_classes"):
        lists.append(f'"{key}": {{\n' + ",\n".join(f"{json.dumps(n)}: {json.dumps(v)}" for n, v in data[key].items()) + "\n}")
    lists.append('"casts": ' + json.dumps(data["casts"]))
    return "{\n" + ",\n".join(lists) + "\n}\n"


@pytest.mark.postgres
def test_the_file_says_what_postgresql_18_has(admin_dsn):
    with psycopg.connect(admin_dsn) as conn:
        found = rows_of(conn)
    have = json.loads(catalog.FILE.read_text(encoding="utf-8"))
    for key, value in found.items():
        assert have[key] == value, key


if __name__ == "__main__":
    with psycopg.connect(sys.argv[1]) as connection:
        catalog.FILE.write_text(written(rows_of(connection)), encoding="utf-8", newline="\n")
