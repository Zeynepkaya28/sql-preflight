"""Row estimates from the PostgreSQL planner (EXPLAIN without ANALYZE).

An :class:`EstimateSource` turns a statement into a planner estimate. Phase 2 ships
:class:`LiveExplainSource`, which runs plain ``EXPLAIN`` over the read-only production
connection; phase 3 adds a shadow-database source so CI does not need production.

What plain EXPLAIN does on the server (verified on PostgreSQL 18, see
tests/test_impact.py):
* It does not execute the statement and is allowed in a read-only transaction
  (the executor skips the read-only check for EXPLAIN-only plans).
* It still takes the statement's table locks while planning, e.g. ROW EXCLUSIVE on
  the target of an UPDATE (and its indexes). Each EXPLAIN runs in its own short
  transaction, so these locks are released at once.
* While it waits for such a lock, later conflicting lock requests queue behind it (checked on
  PostgreSQL 18.7, see tests/test_safe_defaults.py). So EXPLAIN gets a
  ``lock_timeout`` of 100 ms (SET LOCAL), much shorter than the connection's: on a busy table
  it gives up quickly - retried a few times - instead of holding up production's queries.
  https://www.postgresql.org/docs/18/runtime-config-client.html#GUC-LOCK-TIMEOUT
* The planner may evaluate IMMUTABLE functions with constant arguments and may read
  index endpoints (get_actual_variable_range) to refine estimates. No row is returned.
https://www.postgresql.org/docs/18/sql-explain.html
"""

from __future__ import annotations

from preflight.analyzers import renames
from preflight.i18n import msg

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import psycopg
from pglast import ast, parse_sql

# Only these statements are ever sent to EXPLAIN.
_EXPLAINABLE = (ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)


class EstimateError(RuntimeError):
    pass


class EstimateSource(Protocol):
    name: str

    def explain(self, sql: str, *, generic: bool) -> dict[str, Any]:
        """Return the JSON plan (the object holding "Plan") or raise EstimateError."""
        ...


def check_explainable(sql: str) -> None:
    """Refuse anything that is not exactly one plain query / DML statement."""
    try:
        stmts = parse_sql(sql)
    except Exception as exc:  # noqa: BLE001 - any parse failure means "do not send"
        raise EstimateError(msg(f"ifade ayrıştırılamadı: {exc}", f"could not parse the statement: {exc}")) from exc
    if len(stmts) != 1:
        raise EstimateError(msg("EXPLAIN'e yalnızca tek bir ifade gönderilir.", "Only a single statement is sent to EXPLAIN."))
    stmt = stmts[0].stmt
    if not isinstance(stmt, _EXPLAINABLE):
        raise EstimateError(msg(f"{type(stmt).__name__} için EXPLAIN tahmini yapılmaz.", f"No EXPLAIN estimate for {type(stmt).__name__}."))
    if isinstance(stmt, ast.SelectStmt) and stmt.intoClause is not None:
        raise EstimateError(msg("SELECT INTO için EXPLAIN tahmini yapılmaz.", "No EXPLAIN estimate for SELECT INTO."))


EXPLAIN_LOCK_TIMEOUT = "100ms"
EXPLAIN_LOCK_ATTEMPTS = 3
EXPLAIN_LOCK_RETRY_DELAY = 0.2   # seconds


class LiveExplainSource:
    """Plain EXPLAIN over a connection created by ``connect_readonly``."""

    name = "explain"
    # these are set for each statement by search_path.point_source
    resolver: Any = None                # what the script has renamed so far
    search_path: str | None = None      # None: the connection's own
    names_unsure: str | None = None     # why no estimate is possible

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def explain(self, sql: str, *, generic: bool) -> dict[str, Any]:
        """Tables that the script has renamed by now have another name on production: the statement is explained with that
        one, and the plan has the names of the script."""
        check_explainable(sql)
        if self.names_unsure is not None:
            raise EstimateError(self.names_unsure)
        if self.resolver is not None:
            sql, other = renames.for_production(sql, self.resolver)
            if other is not None:
                raise EstimateError(msg(
                    f"{other} betikte yeniden oluşturuldu ya da ad değiştirdi; canlıda bu adla başka bir tablo var",
                    f"the script made {other} again or renamed it; production has another table of that name"))
        options = "FORMAT JSON, VERBOSE" + (", GENERIC_PLAN" if generic else "")
        for attempt in range(EXPLAIN_LOCK_ATTEMPTS):
            if attempt:
                time.sleep(EXPLAIN_LOCK_RETRY_DELAY)
            try:
                with self.conn.transaction():
                    self.conn.execute(f"SET LOCAL lock_timeout = '{EXPLAIN_LOCK_TIMEOUT}'")
                    if self.search_path is not None:
                        self.conn.execute(f"SET LOCAL search_path = {self.search_path}")
                    row = self.conn.execute(f"EXPLAIN ({options}) {sql}").fetchone()
                if self.resolver is not None:
                    renames.from_production(row[0][0]["Plan"], self.resolver)
                return row[0][0]
            except psycopg.errors.LockNotAvailable:
                continue
            except psycopg.Error as exc:
                raise EstimateError(str(exc).splitlines()[0]) from exc
        raise EstimateError(msg(
            f"tablo meşgul: kilit {EXPLAIN_LOCK_ATTEMPTS} denemede {EXPLAIN_LOCK_TIMEOUT} içinde alınamadı; canlıdaki "
            "sorguları bekletmemek için vazgeçildi",
            f"the table is busy: the lock was not granted within {EXPLAIN_LOCK_TIMEOUT} in {EXPLAIN_LOCK_ATTEMPTS} "
            "attempts; gave up so as not to hold up production's queries"))


# ----------------------------------------------------------------- plan reading


@dataclass
class ModifyEstimate:
    operation: str            # Insert | Update | Delete | Merge
    relation: str             # schema.name (schema present with VERBOSE)
    rows: float               # rows fed into ModifyTable = rows the planner expects to touch


@dataclass
class ScanInfo:
    node_type: str
    relation: str
    rows: float
    index: str | None = None
    # how many times the node runs: the inner side of a Nested Loop runs once per outer row
    loops: float = 1.0


@dataclass
class PlanSummary:
    top_rows: float
    total_cost: float
    modifies: list[ModifyEstimate] = field(default_factory=list)
    scans: list[ScanInfo] = field(default_factory=list)


def _relation(node: dict[str, Any]) -> str | None:
    name = node.get("Relation Name")
    if name is None:
        return None
    schema = node.get("Schema")
    return f"{schema}.{name}" if schema else name


def summarize_plan(explain_json: dict[str, Any]) -> PlanSummary:
    plan = explain_json["Plan"]
    summary = PlanSummary(top_rows=float(plan.get("Plan Rows", 0)), total_cost=float(plan.get("Total Cost", 0)))

    def walk(node: dict[str, Any], loops: float = 1.0) -> None:
        children = node.get("Plans") or []
        ntype = node.get("Node Type", "")
        if ntype == "ModifyTable":
            outer = [c for c in children if c.get("Parent Relationship") in (None, "Outer", "Member")]
            source = outer[0] if outer else (children[0] if children else {})
            relation = _relation(node)
            if relation is None and node.get("Target Tables"):
                relation = _relation(node["Target Tables"][0])
            summary.modifies.append(
                ModifyEstimate(
                    operation=node.get("Operation", "?"),
                    relation=relation or "?",
                    rows=float(source.get("Plan Rows", 0)),
                )
            )
        elif "Relation Name" in node and "Scan" in ntype:
            summary.scans.append(
                ScanInfo(ntype, _relation(node) or "?", float(node.get("Plan Rows", 0)), node.get("Index Name"),
                         loops)
            )
        outer_rows = next((float(c.get("Plan Rows", 0)) for c in children if c.get("Parent Relationship") == "Outer"),
                          1.0)
        for child in children:
            # EXPLAIN gives Plan Rows per execution; a Nested Loop runs its inner side once per outer row
            inner = ntype == "Nested Loop" and child.get("Parent Relationship") == "Inner"
            walk(child, loops * max(outer_rows, 1.0) if inner else loops)

    walk(plan)
    return summary
