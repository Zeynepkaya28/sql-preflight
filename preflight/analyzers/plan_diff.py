"""Compare a baseline plan with a new plan and explain regressions.

Two workflows produce plan pairs (both run on a shadow database, never on production):
* migration: plan the queries, apply the migration's DDL, plan them again;
* query rewrite: plan the old and the new version of a query.

Costs are the planner's abstract units, comparable between two plans of the same
server/settings only. The differ looks at per-table access paths, join strategies,
sorts, parallelism, row estimates and total cost, and names the migration statement
that caused a change when it can (dropped/created index, lost column statistics).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from preflight.common import Note, Severity

COST_REGRESSION_RATIO = 1.5
COST_IMPROVEMENT_RATIO = 1 / 1.5
MIN_COST_DELTA = 100.0
ESTIMATE_CHANGE_RATIO = 10.0
_INDEX_NODES = {"Index Scan", "Index Only Scan", "Bitmap Heap Scan"}
_JOIN_NODES = {"Nested Loop", "Hash Join", "Merge Join"}


@dataclass
class Access:
    node_type: str
    indexes: tuple[str, ...]
    rows: float

    @property
    def label(self) -> str:
        return self.node_type + (f" ({', '.join(self.indexes)})" if self.indexes else "")


@dataclass
class PlanShape:
    total_cost: float
    rows: float
    accesses: dict[str, list[Access]] = field(default_factory=dict)
    joins: list[str] = field(default_factory=list)
    sorts: int = 0
    parallel: bool = False


@dataclass
class PlanChange:
    kind: str
    impact: str              # regression | improvement | neutral
    relation: str | None
    before: str | None
    after: str | None
    message: str


@dataclass
class DiffContext:
    """What the migration did, used to name the cause of a change."""

    dropped_indexes: dict[str, int] = field(default_factory=dict)   # index name -> statement #
    created_indexes: dict[str, int] = field(default_factory=dict)
    stats_lost: dict[str, list[str]] = field(default_factory=dict)  # table -> columns


@dataclass
class PlanDiff:
    label: str
    verdict: str             # regression | improvement | unchanged | changed | broken
    before_cost: float | None
    after_cost: float | None
    cost_ratio: float | None
    before_rows: float | None
    after_rows: float | None
    same_shape: bool
    changes: list[PlanChange] = field(default_factory=list)
    before_plan: dict[str, Any] | None = None
    after_plan: dict[str, Any] | None = None
    notes: list[Note] = field(default_factory=list)


def _relation(node: dict[str, Any]) -> str | None:
    name = node.get("Relation Name")
    if name is None:
        return None
    schema = node.get("Schema")
    return f"{schema}.{name}" if schema else name


def _bitmap_indexes(node: dict[str, Any]) -> list[str]:
    out = []
    for child in node.get("Plans", []) or []:
        if child.get("Node Type") == "Bitmap Index Scan" and child.get("Index Name"):
            out.append(child["Index Name"])
        out.extend(_bitmap_indexes(child))
    return out


def plan_shape(explain_json: dict[str, Any]) -> PlanShape:
    plan = explain_json["Plan"]
    shape = PlanShape(total_cost=float(plan.get("Total Cost", 0.0)), rows=float(plan.get("Plan Rows", 0.0)))

    def walk(node: dict[str, Any]) -> None:
        ntype = node.get("Node Type", "")
        rel = _relation(node)
        if rel and ntype != "ModifyTable":
            if ntype == "Bitmap Heap Scan":
                indexes = tuple(sorted(_bitmap_indexes(node)))
            else:
                indexes = (node["Index Name"],) if node.get("Index Name") else ()
            shape.accesses.setdefault(rel, []).append(Access(ntype, indexes, float(node.get("Plan Rows", 0))))
        if ntype in _JOIN_NODES:
            shape.joins.append(f"{ntype}" + (f" ({node['Join Type']})" if node.get("Join Type") else ""))
        if ntype in {"Sort", "Incremental Sort"}:
            shape.sorts += 1
        if ntype in {"Gather", "Gather Merge"}:
            shape.parallel = True
        for child in node.get("Plans", []) or []:
            walk(child)

    walk(plan)
    return shape


def _signature(node: dict[str, Any]) -> tuple:
    keys = ("Node Type", "Join Type", "Relation Name", "Index Name", "Strategy", "Parent Relationship")
    return (tuple(node.get(k) for k in keys), tuple(_signature(c) for c in node.get("Plans", []) or []))


def same_shape(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return _signature(a["Plan"]) == _signature(b["Plan"])


def _uses_index(accesses: list[Access]) -> bool:
    return any(a.node_type in _INDEX_NODES for a in accesses)


def _only_seq(accesses: list[Access]) -> bool:
    return bool(accesses) and all(a.node_type == "Seq Scan" for a in accesses)


def diff_plans(label: str, before: dict[str, Any], after: dict[str, Any],
               context: DiffContext | None = None) -> PlanDiff:
    context = context or DiffContext()
    b, a = plan_shape(before), plan_shape(after)
    changes: list[PlanChange] = []

    for rel in sorted(set(b.accesses) | set(a.accesses)):
        ba, aa = b.accesses.get(rel, []), a.accesses.get(rel, [])
        b_labels = sorted(x.label for x in ba)
        a_labels = sorted(x.label for x in aa)
        before_idx = {i for x in ba for i in x.indexes}
        after_idx = {i for x in aa for i in x.indexes}
        if b_labels != a_labels:
            if _uses_index(ba) and _only_seq(aa):
                lost = sorted(before_idx)
                causes = [f"#{context.dropped_indexes[i]} {i} indeksini kaldırıyor" for i in lost
                          if i in context.dropped_indexes]
                msg = (f"{rel}: {', '.join(b_labels)} yerine tam tablo taraması (Seq Scan) yapılacak"
                       + (f"; sebep: {'; '.join(causes)}" if causes else "") + ".")
                changes.append(PlanChange("INDEX_SCAN_LOST", "regression", rel, ", ".join(b_labels), ", ".join(a_labels), msg))
            elif _only_seq(ba) and _uses_index(aa):
                made = [f"#{context.created_indexes[i]} ile eklenen {i}" for i in sorted(after_idx)
                        if i in context.created_indexes]
                msg = (f"{rel}: tam tablo taraması yerine {', '.join(a_labels)} kullanılacak"
                       + (f" ({'; '.join(made)})" if made else "") + ".")
                changes.append(PlanChange("INDEX_NOW_USED", "improvement", rel, ", ".join(b_labels), ", ".join(a_labels), msg))
            else:
                gone = sorted(before_idx - after_idx)
                causes = [f"#{context.dropped_indexes[i]} {i} indeksini kaldırıyor" for i in gone
                          if i in context.dropped_indexes]
                msg = (f"{rel}: erişim yolu değişti: {', '.join(b_labels) or '—'} → {', '.join(a_labels) or '—'}"
                       + (f"; sebep: {'; '.join(causes)}" if causes else "") + ".")
                changes.append(PlanChange("ACCESS_PATH_CHANGED", "neutral", rel, ", ".join(b_labels), ", ".join(a_labels), msg))
        b_rows, a_rows = sum(x.rows for x in ba), sum(x.rows for x in aa)
        if ba and aa and max(b_rows, a_rows) >= 100:
            ratio = max(b_rows, a_rows) / max(min(b_rows, a_rows), 1.0)
            if ratio >= ESTIMATE_CHANGE_RATIO:
                lost = context.stats_lost.get(rel)
                cause = (f"; migration sonrası {', '.join(lost)} kolon(lar)ının istatistiği yok (ANALYZE çalışana kadar)"
                         if lost else "")
                changes.append(PlanChange(
                    "ESTIMATE_CHANGED", "neutral", rel, f"{b_rows:,.0f}", f"{a_rows:,.0f}",
                    f"{rel}: satır tahmini {b_rows:,.0f} → {a_rows:,.0f}{cause}."))

    if b.joins != a.joins:
        changes.append(PlanChange("JOIN_STRATEGY_CHANGED", "neutral", None, ", ".join(b.joins) or "—",
                                  ", ".join(a.joins) or "—",
                                  f"Join stratejisi değişti: {', '.join(b.joins) or '—'} → {', '.join(a.joins) or '—'}."))
    if a.sorts > b.sorts:
        changes.append(PlanChange("SORT_ADDED", "regression", None, str(b.sorts), str(a.sorts),
                                  "Plana ek sıralama (Sort) adımı geldi; sıralamayı sağlayan bir indeks artık kullanılmıyor olabilir."))
    elif a.sorts < b.sorts:
        changes.append(PlanChange("SORT_REMOVED", "improvement", None, str(b.sorts), str(a.sorts),
                                  "Sıralama adımı kalktı; sıralı veri artık bir indeksten geliyor."))
    if a.parallel != b.parallel:
        changes.append(PlanChange("PARALLELISM_CHANGED", "neutral", None, str(b.parallel), str(a.parallel),
                                  "Paralel plan " + ("kullanılmaya başlandı." if a.parallel else "artık kullanılmıyor.")))

    ratio = a.total_cost / b.total_cost if b.total_cost > 0 else None
    delta = a.total_cost - b.total_cost
    if ratio is not None and ratio >= COST_REGRESSION_RATIO and delta >= MIN_COST_DELTA:
        changes.append(PlanChange("COST_REGRESSION", "regression", None, f"{b.total_cost:,.0f}", f"{a.total_cost:,.0f}",
                                  f"Tahmini maliyet {ratio:.1f} kat arttı ({b.total_cost:,.0f} → {a.total_cost:,.0f})."))
    elif ratio is not None and ratio <= COST_IMPROVEMENT_RATIO and -delta >= MIN_COST_DELTA:
        changes.append(PlanChange("COST_IMPROVEMENT", "improvement", None, f"{b.total_cost:,.0f}", f"{a.total_cost:,.0f}",
                                  f"Tahmini maliyet {1 / ratio:.1f} kat azaldı ({b.total_cost:,.0f} → {a.total_cost:,.0f})."))

    shape_equal = same_shape(before, after)
    impacts = {c.impact for c in changes}
    if "regression" in impacts:
        verdict = "regression"
    elif "improvement" in impacts:
        verdict = "improvement"
    elif shape_equal and (ratio is None or abs(ratio - 1) < 0.05):
        verdict = "unchanged"
    else:
        verdict = "changed"
    return PlanDiff(
        label=label, verdict=verdict, before_cost=b.total_cost, after_cost=a.total_cost, cost_ratio=ratio,
        before_rows=b.rows, after_rows=a.rows, same_shape=shape_equal, changes=changes,
        before_plan=before, after_plan=after,
    )


def broken_diff(label: str, before: dict[str, Any] | None, error: str, *, before_error: str | None = None) -> PlanDiff:
    """The query plans before but fails after (or fails in both)."""
    diff = PlanDiff(label=label, verdict="broken", before_cost=None, after_cost=None, cost_ratio=None,
                    before_rows=None, after_rows=None, same_shape=False, before_plan=before)
    if before_error:
        diff.notes.append(Note("QUERY_FAILS_BEFORE", f"Sorgu migration öncesinde de planlanamadı: {before_error}",
                               Severity.WARNING))
    else:
        diff.changes.append(PlanChange("QUERY_BREAKS", "regression", None, None, None,
                                       f"Sorgu migration sonrasında hata veriyor: {error}"))
    return diff


def text_plan(explain_json: dict[str, Any]) -> list[str]:
    """Compact indented text rendering of a JSON plan (for reports)."""
    lines: list[str] = []

    def walk(node: dict[str, Any], depth: int) -> None:
        rel = _relation(node)
        label = node.get("Node Type", "?")
        if node.get("Join Type") and label in _JOIN_NODES:
            label = f"{label} ({node['Join Type']})"
        if node.get("Index Name"):
            label += f" using {node['Index Name']}"
        if rel:
            label += f" on {rel}"
        lines.append(f"{'  ' * depth}{'-> ' if depth else ''}{label}  "
                     f"(cost={node.get('Total Cost', 0):,.0f} rows={node.get('Plan Rows', 0):,.0f})")
        for child in node.get("Plans", []) or []:
            walk(child, depth + 1)

    walk(explain_json["Plan"], 0)
    return lines
