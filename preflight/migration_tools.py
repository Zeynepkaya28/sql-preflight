"""Forward ("up") part of migration files that also hold the rollback, for tools that keep both
in one .sql file. Only the up part runs when the migration is applied; analyzing the down part
would report its DROP statements as risks of the migration.

The result keeps the original line numbers: lines outside the up part become empty, and the
transaction the tool opens around the migration is written as ``BEGIN;`` on the first marker
line and ``COMMIT;`` after the last line, so the lock analysis sees locks held to the end.

* dbmate: ``-- migrate:up`` / ``-- migrate:down``; a file may hold several pairs; migrations run
  "atomically inside a transaction" unless a marker carries ``transaction:false``.
  https://github.com/amacneil/dbmate#creating-migrations
* goose: ``-- +goose Up`` / ``-- +goose Down``; "By default, all migrations are run within a
  transaction"; ``-- +goose NO TRANSACTION`` turns that off for the file.
  https://github.com/pressly/goose#sql-migrations
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class _Markers:
    up: re.Pattern[str]
    down: re.Pattern[str]
    no_transaction: re.Pattern[str]


SECTIONS: dict[str, _Markers] = {
    "dbmate": _Markers(
        up=re.compile(r"^\s*--\s*migrate:up\b(?P<opts>.*)$"),
        down=re.compile(r"^\s*--\s*migrate:down\b(?P<opts>.*)$"),
        no_transaction=re.compile(r"\btransaction:false\b"),
    ),
    "goose": _Markers(
        up=re.compile(r"^\s*--\s*\+goose\s+up\b(?P<opts>.*)$", re.IGNORECASE),
        down=re.compile(r"^\s*--\s*\+goose\s+down\b(?P<opts>.*)$", re.IGNORECASE),
        no_transaction=re.compile(r"^\s*--\s*\+goose\s+no\s+transaction\b", re.IGNORECASE | re.MULTILINE),
    ),
}


def up_section(text: str, tool: str) -> str | None:
    """The up part of ``text`` with line numbers preserved; None when the file has no up marker
    (then it is not a migration of this tool and is analyzed as plain SQL)."""
    markers = SECTIONS[tool]
    lines = text.splitlines()
    ups = [i for i, line in enumerate(lines) if markers.up.match(line)]
    if not ups:
        return None
    if tool == "dbmate":
        transactional = not any(
            markers.no_transaction.search(m.group("opts"))
            for line in lines for m in [markers.up.match(line) or markers.down.match(line)] if m
        )
    else:
        transactional = markers.no_transaction.search(text) is None

    out: list[str] = []
    in_up = False
    for i, line in enumerate(lines):
        if markers.up.match(line):
            in_up = True
            out.append("BEGIN;" if transactional and i == ups[0] else "")
        elif markers.down.match(line):
            in_up = False
            out.append("")
        else:
            out.append(line if in_up else "")
    if transactional:
        out.append("COMMIT;")
    return "\n".join(out) + "\n"
