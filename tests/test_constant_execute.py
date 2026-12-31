"""EXECUTE in PL/pgSQL: a text that is known beforehand is read like any other statement, everything else stays unknown."""

from __future__ import annotations

import pytest

from preflight.analyzers.triggers import constant_text, embedded_sql


@pytest.mark.parametrize("expression, text", [
    ("'SELECT 1'", "SELECT 1"),
    ("'TRUNCATE ' || 'g.t'", "TRUNCATE g.t"),
    ("'TRUNCATE ' || quote_ident('My t')", 'TRUNCATE "My t"'),
    ("concat('LIMIT ', 5)", "LIMIT 5"),
    ("format('LOCK TABLE %I.%I', 'g', 'T')", 'LOCK TABLE "g"."T"'),
    ("format('SELECT %L, 100 %%', 'it''s')", "SELECT 'it''s', 100 %"),
    ("format('LOCK TABLE %2$I.%1$I', 't', 'g')", 'LOCK TABLE "g"."t"'),
    ("format('%2$s %s', 'a', 'b', 'c')", "b c"),            # one without a position takes the value after the last one used
])
def test_the_text_of_constants(expression, text):
    assert constant_text(expression) == text


@pytest.mark.parametrize("expression", ["s", "'TRUNCATE ' || s", "format('LOCK TABLE %I', s)", "format('LOCK TABLE %I')", "format('%10s', 'a')", "format('%0$s', 'a')",
                                        "'a' || NULL", "concat('a', NULL)", "upper('a')", "g.format('a')", "(SELECT 'a')", "'a' FROM t"])
def test_what_is_not_known_beforehand(expression):
    assert constant_text(expression) is None


@pytest.mark.parametrize("statement", ["EXECUTE {}", "RETURN QUERY EXECUTE {}", "FOR r IN EXECUTE {} LOOP NULL; END LOOP", "OPEN c FOR EXECUTE {}"])
def test_every_statement_that_runs_a_text(statement):
    def body(runs: str) -> tuple[list[str], bool]:
        queries, _, complete = embedded_sql("plpgsql", f"/*preflight: () RETURNS SETOF int*/\nDECLARE r record; c refcursor; s text; BEGIN {statement.format(runs)}; END")
        return queries, complete

    queries, complete = body("'SELECT id FROM t'")
    assert complete and "SELECT id FROM t" in queries
    assert not body("s")[1]
