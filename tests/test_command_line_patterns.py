"""Arguments with wildcards reach the program as they were written, except for paths."""

from __future__ import annotations

import os
import sys

import pytest

from preflight import cli
from preflight.metadata.models import Column, ServerInfo, Snapshot, Table
from preflight.metadata.redact import unmatched_patterns


@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "a.sql").write_text("SELECT 1")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOME_VALUE", "changed")
    return tmp_path


@pytest.mark.parametrize("arguments", [
    ["snapshot", "-o", "s.json", "--redact", "*"],
    ["snapshot", "--redact=*", "--redact", "?.sql", "--redact", "*.*"],
    ["snapshot", "--dsn", "postgresql://u:$SOME_VALUE@h/d", "-s", "*", "--schema", "a*"],
])
def test_texts_stay_as_written(folder, arguments):
    assert cli._expand_arguments(arguments) == arguments


def test_paths_are_expanded(folder):
    (folder / "b.sql").write_text("SELECT 1")
    assert sorted(cli._expand_arguments(["ci", "*.sql", "nothing*.sql", "$SOME_VALUE.sql"])) == ["a.sql", "b.sql", "changed.sql", "ci", "nothing*.sql"]


@pytest.mark.skipif(os.name != "nt", reason="only a Windows shell leaves wildcards to the program")
def test_the_whole_program_on_windows(folder, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.typer.Typer, "__call__", lambda self, *args, **kwargs: seen.update(kwargs))
    monkeypatch.setattr(sys, "argv", ["preflight", "snapshot", "--redact", "*", "-o", "s.json"])
    cli.app()
    assert seen["args"] == ["snapshot", "--redact", "*", "-o", "s.json"]


def _snapshot() -> Snapshot:
    table = Table("shop", "users", "r", "p", 1, 1, 0, 0, None, None, False, False, False, None, "d", True,
                  columns=[Column("Email", 1, "text", False)])
    return Snapshot(2, "", "", ServerInfo("18", 180000, "d", False, 8192), ["shop"], {}, tables=[table])


@pytest.mark.parametrize("pattern, missed", [
    ("*", False), ("*.users.email", False), ("SHOP.*.*", False), ("a.sql", True), ("users.email", True), ("*.users.emial", True),
])
def test_a_pattern_that_matches_nothing(pattern, missed):
    assert unmatched_patterns(_snapshot(), [pattern]) == ([pattern] if missed else [])
