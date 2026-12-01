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
  autocommit transaction with ``lock_timeout``, so these locks are released at once.
* The planner may evaluate IMMUTABLE functions with constant arguments and may read
  index endpoints (get_actual_variable_range) to refine estimates. No row is returned.
https://www.postgresql.org/docs/18/sql-explain.html
"""

from __future__ import annotations

from preflight.i18n import msg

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


class LiveExplainSource:
    """Plain EXPLAIN over a connection created by ``connect_readonly``."""

    name = "explain"

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn

    def explain(self, sql: str, *, generic: bool) -> dict[str, Any]:
        check_explainable(sql)
        options = "FORMAT JSON, VERBOSE" + (", GENERIC_PLAN" if generic else "")
        try:
            row = self.conn.execute(f"EXPLAIN ({options}) {sql}").fetchone()
        except psycopg.Error as exc:
            raise EstimateError(str(exc).splitlines()[0]) from exc
        return row[0][0]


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

    def walk(node: dict[str, Any]) -> None:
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
                ScanInfo(ntype, _relation(node) or "?", float(node.get("Plan Rows", 0)), node.get("Index Name"))
            )
        for child in children:
            walk(child)

    walk(plan)
    return summary
