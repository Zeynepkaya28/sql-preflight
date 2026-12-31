"""Queries that a built-in function gets as a text, and sequences named by their column."""

from __future__ import annotations

import pytest

from preflight.analyzers.functions import queries_in_texts, serial_columns
from preflight.analyzers.triggers import analyze_function_body


@pytest.mark.parametrize("call, found", [
    ("query_to_xml('SELECT 1', true, false, '')", [("query_to_xml", "SELECT 1")]),
    ("pg_catalog.query_to_xml(tableforest => false, query => 'SELECT 1', nulls => true, targetns => '')", None),
    ("query_to_xml('not a query', true, false, '')", [("query_to_xml", None)]),
    ("query_to_xml(q, true, false, '')", [("query_to_xml", None)]),
    ("table_to_xml('g.t'::regclass, true, false, '')", [("table_to_xml", "SELECT * FROM g.t")]),
    ("schema_to_xml('g', true, false, '')", [("schema_to_xml", None)]),
    ("own.query_to_xml('SELECT 1')", []),
    ("upper('query_to_xml')", []),
])
def test_the_query_of_a_call(call, found):
    assert queries_in_texts(f"SELECT {call}") == (found if found is not None else [("query_to_xml", "SELECT 1")])


def test_a_body_that_runs_a_text_it_does_not_know():
    assert analyze_function_body("sql", "SELECT query_to_xml('SELECT a FROM t', true, false, '')").reads == ["t"]
    assert not analyze_function_body("sql", "SELECT query_to_xml($1, true, false, '')").analyzable


@pytest.mark.parametrize("sql, found", [
    ("SELECT setval(pg_get_serial_sequence('g.t', 'id'), 5)", [("g.t", "id")]),
    ("SELECT nextval(pg_get_serial_sequence('t', 'id')::regclass)", [("t", "id")]),
    ("""SELECT setval(pg_get_serial_sequence('"g"."T"', 'id'), 5)""", [("g.T", "id")]),
    ("SELECT setval(pg_get_serial_sequence('G.T', 'id'), 5)", [("g.t", "id")]),
    ("SELECT setval(pg_get_serial_sequence('not a name at all', 'id'), 5)", []),
    ("SELECT setval(pg_get_serial_sequence(x, 'id'), 5)", []),
    ("SELECT pg_get_serial_sequence('t', 'id')", []),
])
def test_the_sequence_of_a_column(sql, found):
    assert [(table.qualified, column) for table, column in serial_columns(sql)] == found
