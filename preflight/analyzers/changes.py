"""Which tables a statement changes the rows of, FK cascades and TRUNCATE ... CASCADE included.

Shared by the rollback builder (does an earlier statement change what this backup reads?) and
``--verify-data`` (does an earlier statement change the data a count describes?).
"""

from __future__ import annotations

from preflight.parser.models import ParsedStatement, TableRef

TRUNCATE_CASCADE = "TRUNCATE CASCADE"


def tables_changed(stmt: ParsedStatement, resolver) -> dict[str, set[str]]:
    """Tables whose rows the statement changes -> the events that reach them.

    Its DML / TRUNCATE targets, their partitions, and what FKs reach from them. DML follows the
    FK actions, each with the event it makes in the child table: ON DELETE CASCADE deletes there,
    ON DELETE SET NULL / SET DEFAULT and every ON UPDATE action update there, and that update
    follows the ON UPDATE actions of the FKs that reference the child (the RI actions are
    ordinary triggers; DELETE -> SET NULL -> ON UPDATE CASCADE measured on PostgreSQL 18).
    https://www.postgresql.org/docs/18/ddl-constraints.html#DDL-CONSTRAINTS-FK
    TRUNCATE ignores them: TRUNCATE ... CASCADE empties every table that references a truncated
    one, whatever its FK action, and plain TRUNCATE touches no other table (it fails if one
    references it). https://www.postgresql.org/docs/18/sql-truncate.html

    ALTER TABLE is not included: callers decide which of its subcommands change data."""
    out: dict[str, set[str]] = {}
    todo: list[tuple[str, frozenset[str]]] = []

    def reach(name: str, events: set[str] | frozenset[str]) -> None:
        new = set(events) - out.setdefault(name, set())
        if new:
            out[name] |= new
            todo.append((name, frozenset(new)))

    for m in stmt.modifications:
        if m.operation == "TRUNCATE":
            reach(resolver.qualified(m.table), {TRUNCATE_CASCADE} if m.cascade else {"TRUNCATE"})
            continue
        # MERGE carries the events of its WHEN clauses; INSERT ... ON CONFLICT DO UPDATE adds UPDATE
        reach(resolver.qualified(m.table), {e.upper() for e in (m.events or [m.operation])})
    while todo:
        name, events = todo.pop()
        table = resolver.table(name)
        if table is None:
            continue
        for part in resolver.descendants(table):
            reach(part.qualified, events)
        for fk in resolver.foreign_keys_referencing(table):
            child = resolver.qualified(TableRef(fk.table, fk.schema))
            if TRUNCATE_CASCADE in events:
                reach(child, {TRUNCATE_CASCADE})
            if not fk.enforced:
                continue
            child_events: set[str] = set()
            if "DELETE" in events:
                if fk.on_delete == "CASCADE":
                    child_events.add("DELETE")
                elif fk.on_delete in {"SET NULL", "SET DEFAULT"}:
                    child_events.add("UPDATE")
            if "UPDATE" in events and fk.on_update in {"CASCADE", "SET NULL", "SET DEFAULT"}:
                child_events.add("UPDATE")
            if child_events:
                reach(child, child_events)
    return out


__all__ = ["TRUNCATE_CASCADE", "tables_changed"]
