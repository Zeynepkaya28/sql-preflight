"""Result types produced by the SQL parser."""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from preflight.common import Note


class StatementCategory(str, enum.Enum):
    QUERY = "query"            # SELECT without side effects
    DML = "dml"                # INSERT / UPDATE / DELETE / MERGE (and SELECT INTO)
    DDL = "ddl"                # CREATE / ALTER / DROP / TRUNCATE / ...
    UTILITY = "utility"        # VACUUM, ANALYZE, EXPLAIN, LOCK, SET, COPY, DO ...
    TRANSACTION = "transaction"  # BEGIN / COMMIT / ROLLBACK / SAVEPOINT
    OTHER = "other"            # parsed, but not classified by this version


class ObjectName(str):
    """The name of an object as "schema.name" or "name", which still knows where the name begins: in DROP INDEX "users.idx" the
    dot is a part of it."""

    parts: tuple[str, ...]

    def __new__(cls, parts: Iterable[str]) -> "ObjectName":
        parts = tuple(parts)
        out = super().__new__(cls, ".".join(parts))
        out.parts = parts
        return out

    def __getnewargs__(self) -> tuple:
        return (self.parts,)


def cut(name: str) -> tuple[str, str, str]:
    """("schema", ".", "name") of a name, or ("", "", "name") without a schema. A further dot belongs to the name: one in the name of an
    index is common ("users.email_unique"), one in the name of a schema is not."""
    if isinstance(name, ObjectName):
        return ".".join(name.parts[:-1]), "." if len(name.parts) > 1 else "", name.parts[-1]
    return name.partition(".") if "." in name else ("", "", name)


@dataclass(frozen=True)
class TableRef:
    """A table referenced by a statement.

    ``schema`` is ``None`` when the statement does not qualify the name; it is
    resolved against ``search_path`` only once a metadata snapshot is available.
    """

    name: str
    schema: str | None = None
    only: bool = False  # ``ONLY tbl`` -> inheritance children / partitions excluded

    @property
    def qualified(self) -> str:
        return ObjectName((self.schema, self.name) if self.schema else (self.name,))

    @classmethod
    def parse(cls, text: str) -> "TableRef":
        """``"schema.name"`` or ``"name"`` -> TableRef."""
        schema, _, name = cut(text)
        return cls(name=name, schema=schema or None)


@dataclass(frozen=True)
class Condition:
    """One top-level ``AND`` conjunct of a WHERE / ON / join condition."""

    expression: str
    columns: list[str] = field(default_factory=list)
    # equality: column = constant / column IN (constants); range: column <, >, <=, >= constant or
    # BETWEEN constants; column_comparison: one column compared with another; other: anything else
    kind: str = "other"
    # equality: the constants the column is compared with (deparsed), e.g. ["1"] or ["1", "2"]
    values: list[str] | None = None


@dataclass(frozen=True)
class Modification:
    """One row-modifying operation of a statement (top level or inside a CTE).

    ``events`` are the trigger events it can fire, e.g. ``INSERT ... ON CONFLICT DO
    UPDATE`` -> ["INSERT", "UPDATE"]; MERGE lists the actions of its WHEN clauses.
    ``columns`` are the columns written by UPDATE/INSERT; ``None`` means "all/unknown".
    """

    table: TableRef
    operation: str                  # INSERT | UPDATE | DELETE | MERGE | TRUNCATE
    events: list[str]
    columns: list[str] | None = None
    has_where: bool | None = None
    nested: bool = False            # inside a WITH clause
    cascade: bool = False           # TRUNCATE ... CASCADE: also empties every referencing table


@dataclass(frozen=True)
class DdlSubcommand:
    """One action of an ``ALTER TABLE`` (which may contain many, comma separated)."""

    action: str                      # e.g. "ADD COLUMN", "ALTER COLUMN TYPE"
    raw_type: str                    # libpg_query enum name, e.g. "AT_AddColumn"
    target: str | None = None        # column / constraint name when applicable
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DdlInfo:
    operation: str                   # e.g. "ALTER TABLE", "CREATE INDEX", "DROP TABLE"
    object_type: str | None = None   # e.g. "TABLE", "INDEX"
    object_name: str | None = None   # created / dropped / altered object
    target_table: TableRef | None = None
    subcommands: list[DdlSubcommand] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedStatement:
    index: int                       # 1-based position in the file
    sql: str                         # source text of the statement
    line: int                        # 1-based line where the statement starts
    statement_type: str              # e.g. "UPDATE", "ALTER TABLE"
    category: StatementCategory
    node_type: str                   # libpg_query node name, e.g. "UpdateStmt"
    tables_read: list[TableRef] = field(default_factory=list)
    tables_written: list[TableRef] = field(default_factory=list)
    where: list[Condition] = field(default_factory=list)
    has_where: bool | None = None    # None: not applicable to this statement type
    row_locking: list[str] = field(default_factory=list)  # e.g. ["FOR UPDATE"]
    modifications: list[Modification] = field(default_factory=list)
    functions_called: list[str] = field(default_factory=list)
    ctes: list[str] = field(default_factory=list)
    ddl: DdlInfo | None = None
    leading_comments: str = ""      # comment lines right before the statement (e.g. preflight-ignore)
    notes: list[Note] = field(default_factory=list)


@dataclass(frozen=True)
class ParseErrorInfo:
    message: str
    line: int | None = None
    column: int | None = None


@dataclass(frozen=True)
class ParseResult:
    statements: list[ParsedStatement] = field(default_factory=list)
    errors: list[ParseErrorInfo] = field(default_factory=list)
    parser_postgres_version: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors
