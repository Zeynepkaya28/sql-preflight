"""Impact analysis: how many rows a statement touches and what else it sets off.

* Row estimates come from the planner (see estimates.py). Without an estimate source
  only "no WHERE clause -> all rows" can be answered; everything else is reported as
  unknown, never as zero.
* The cascade tree is derived from the FK graph in the snapshot. Child row counts
  assume referencing rows are spread uniformly over parent keys, as the planner's join
  estimate does: child rows / max(child n_distinct, parent rows). The PostgreSQL 18 docs
  show this division by the larger side for unique columns
  (https://www.postgresql.org/docs/18/row-estimation-examples.html, the join example);
  we measured the same on PostgreSQL 18 for a non-unique FK column (34M-row Instacart
  order_products: the planner estimated 191,698 child rows for 20,000 orders, real 198,113).
  Dividing by the child's n_distinct alone fails on large tables: ANALYZE estimates
  n_distinct from a sample and undercounts it (3.35M real, 374k-394k at the default
  target, 2.57M at target 10000), which made the estimate 9x too high. When the two
  differ by more than 2x, the higher figure is kept as ``upper_rows``: it is right when
  only parents that have children are affected. When the statement names the parent keys
  (``WHERE id = 1``, ``WHERE id IN (1, 2)``), the direct children are estimated by the planner
  for exactly those keys instead, so the child's most-common-values list counts: with skewed
  data one parent can have thousands of times the average (benchmarks/RESULTS.md, skewed data).
* Triggers are matched by event / ``UPDATE OF`` columns and their bodies are analyzed
  statically (triggers.py); writes done by triggers are followed a few levels deep.
"""

from __future__ import annotations

from preflight.i18n import msg

from dataclasses import dataclass, field, replace
from typing import Iterable

from pglast import parse_sql

from preflight.analyzers.estimates import EstimateError, EstimateSource, PlanSummary, summarize_plan
from preflight.analyzers.resolver import Resolver
from preflight.analyzers import functions, hidden_calls, view_writes
from preflight.analyzers.triggers import FunctionBodyAnalysis, TableWrite, analyze_function_body, trigger_spec
from preflight.common import Note, Severity
from preflight.metadata.models import ForeignKey, Table, Trigger, View
from preflight.parser.models import Modification, ParsedStatement, StatementCategory, TableRef, cut

MAX_CASCADE_DEPTH = 10
MAX_TRIGGER_DEPTH = 3
STALE_STATS_RATIO = 0.2
FK_SCAN_WARNING_ROWS = 10_000

_CONFIDENCE_ORDER = {"unknown": 0, "low": 1, "medium": 2, "high": 3}


def _min_conf(*levels: str) -> str:
    return min(levels, key=lambda c: _CONFIDENCE_ORDER[c])


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class RowEstimate:
    rows: float | None
    table_rows: float | None
    percent: float | None
    source: str              # explain | explain_generic | no_where | truncate | none
    confidence: str          # high | medium | low | unknown
    reasons: list[str] = field(default_factory=list)


@dataclass
class ModificationImpact:
    table: str
    operation: str
    events: list[str]
    columns: list[str] | None
    nested: bool
    in_snapshot: bool
    estimate: RowEstimate
    access_paths: list[str] = field(default_factory=list)


@dataclass
class CascadeNode:
    table: str
    action: str              # DELETE | UPDATE | CHECK | TRUNCATE | DROP CONSTRAINT | NONE
    fk: str
    fk_columns: list[str]
    rule: str                # e.g. "ON DELETE CASCADE"
    estimated_rows: float | None
    confidence: str
    reasons: list[str] = field(default_factory=list)
    fk_indexed: bool | None = None
    may_fail: bool = False
    children: list["CascadeNode"] = field(default_factory=list)
    # Higher estimate when the child's n_distinct is far below the parent's row count
    # (None: no such range here or above); see _child_rows.
    upper_rows: float | None = None


@dataclass
class TriggerImpact:
    table: str
    trigger: str
    timing: str
    level: str
    events: list[str]
    function: str
    fires: float | None
    conditional: bool
    condition: str | None
    origin: str              # what makes it fire: the statement, a cascade, another trigger
    depth: int
    body: FunctionBodyAnalysis


@dataclass(frozen=True)
class HiddenCall:
    """Functions that writing to a table runs although the statement does not name them (hidden_calls.py)."""

    table: str
    where: str
    origin: str
    depth: int
    effects: functions.Effects


@dataclass
class ImpactReport:
    modifications: list[ModificationImpact] = field(default_factory=list)
    read_estimate: RowEstimate | None = None
    cascade: list[CascadeNode] = field(default_factory=list)
    triggers: list[TriggerImpact] = field(default_factory=list)
    hidden_calls: list[HiddenCall] = field(default_factory=list)
    estimate_source: str | None = None
    notes: list[Note] = field(default_factory=list)
    # the row estimate can be up to this many times too low (correlated conditions, column
    # comparisons; correlation.py); None: no such note
    rows_may_be_low_by: float | None = None
    complete: bool = True
    # tables the plan reads with a sequential scan (relation names as EXPLAIN gives them): finding
    # the rows costs a full read of each, on top of changing them (locks._duration)
    seq_scanned: list[str] = field(default_factory=list)
    # index scans in the plan: (node type, table, index, searches, rows per search) - each search reads pages one by
    # one, which a cold cache makes slow (locks.py, cold-cache figure)
    index_searches: list[tuple[str, str, str, float, float]] = field(default_factory=list)

    def warn(self, code: str, message: str, *, incomplete: bool = True) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.WARNING))
        if incomplete:
            self.complete = False

    def info(self, code: str, message: str) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.INFO))

    def total_cascade_rows(self, upper: bool = False) -> float | None:
        """Rows the cascades delete / update; ``upper``: with each node's higher estimate."""
        total = 0.0

        def walk(nodes: list[CascadeNode]) -> bool:
            nonlocal total
            for n in nodes:
                if n.action in {"DELETE", "UPDATE"}:
                    if n.estimated_rows is None:
                        return False
                    total += n.upper_rows if upper and n.upper_rows is not None else n.estimated_rows
                if not walk(n.children):
                    return False
            return True

        return total if walk(self.cascade) else None


# ----------------------------------------------------------------- confidence


def _strip_qualifier(col: str) -> str:
    return col.rsplit(".", 1)[-1]


def table_confidence(table: Table, where_columns: list[str] | None = None) -> tuple[str, list[str]]:
    """How far the planner statistics of ``table`` can be trusted."""
    level, reasons = "high", []
    if not table.can_read_stats:
        level = "low"
        reasons.append(msg(f"{table.qualified}: istatistikler görünmüyor (SELECT yetkisi yok).", f"{table.qualified}: statistics are not visible (no SELECT privilege)."))
    if table.reltuples < 0:
        level = "low"
        reasons.append(msg(f"{table.qualified}: tablo hiç ANALYZE edilmemiş.", f"{table.qualified}: the table was never ANALYZEd."))
    elif table.n_mod_since_analyze is not None and table.reltuples >= 0:
        ratio = table.n_mod_since_analyze / max(table.reltuples, 1.0)
        if ratio > STALE_STATS_RATIO:
            level = _min_conf(level, "medium")
            reasons.append(
                msg(f"{table.qualified}: istatistikler eski; son ANALYZE'dan beri ~%{ratio * 100:.0f} "
                "satır değişmiş.", f"{table.qualified}: statistics are stale; ~{ratio * 100:.0f}% of the rows changed since the "
"last ANALYZE.")
            )
    if where_columns:
        have = {s.attname for s in table.stats}
        table_cols = {c.name for c in table.columns}
        missing = sorted(
            {_strip_qualifier(c) for c in where_columns} & table_cols - have
        )
        if missing and table.can_read_stats and table.reltuples >= 0:
            level = _min_conf(level, "medium")
            reasons.append(msg(f"{table.qualified}: {', '.join(missing)} kolon(lar)ı için istatistik yok.", f"{table.qualified}: no statistics for column(s) {', '.join(missing)}."))
    return level, reasons


# ----------------------------------------------------------------- analyzer


class ImpactAnalyzer:
    def __init__(self, resolver: Resolver, source: EstimateSource | None = None) -> None:
        self.resolver = resolver
        self.source = source

    # -- entry point

    def analyze(self, stmt: ParsedStatement) -> ImpactReport | None:
        is_drop_table = stmt.ddl is not None and stmt.ddl.operation == "DROP TABLE"
        if stmt.statement_type == "COPY FROM":
            return self._copied_into(stmt)
        if not stmt.modifications and stmt.category is not StatementCategory.QUERY and not is_drop_table:
            return None
        report = ImpactReport(estimate_source=self.source.name if self.source else None)

        for code in ("FUNCTION_BODIES_NOT_ANALYZED", "DYNAMIC_CODE"):
            note = next((n for n in stmt.notes if n.code == code), None)
            if note is not None:
                report.warn(code, note.message)

        plan, generic = self._plan(stmt, report)
        where_cols = [c for cond in stmt.where for c in cond.columns]
        if plan is not None:
            for s in plan.scans:
                if s.node_type.endswith("Seq Scan") and s.relation not in report.seq_scanned:
                    report.seq_scanned.append(s.relation)
                elif s.node_type in ("Index Scan", "Index Only Scan") and s.index:
                    report.index_searches.append((s.node_type, s.relation, s.index, s.loops, s.rows))

        if stmt.category is StatementCategory.QUERY and not stmt.modifications:
            report.read_estimate = self._read_estimate(stmt, plan, generic, where_cols)

        remaining = list(plan.modifies) if plan else []
        for mod in stmt.modifications:
            report.modifications.append(self._modification(mod, stmt, plan, remaining, generic, where_cols, report))

        for w in view_writes.through(stmt):
            self._through_view(w, report)
        for mod, mi in zip(stmt.modifications, report.modifications):
            table = self.resolver.table(mod.table)
            if table is None:
                name = self.resolver.relation(mod.table)[0]
                if name in self.resolver.objects.created - self.resolver.objects.created_views:     # what the script put on it
                    made = View(cut(name)[0], cut(name)[2], None)
                    self._rules(made, mod.events, report)
                    self._triggers(made, mod.events, mi.estimate.rows, mod.columns, msg("ifadenin kendisi", "the statement itself"), 0, report, set())
                continue
            rows = mi.estimate.rows
            truncate_cascade = bool(stmt.ddl and stmt.ddl.options.get("cascade"))
            keys = self._key_values(stmt, mod, table)
            for event in self._cascade_events(mod):
                report.cascade.extend(
                    self._cascade(table, event, rows, mod.columns, frozenset(), 0, report,
                                  truncate_cascade=truncate_cascade,
                                  truncated={self.resolver.qualified(m.table) for m in stmt.modifications},
                                  key_values=keys)
                )
            self._rules(table, mod.events, report)
            defaults = {c.name for c in table.columns} if mod.operation == "MERGE" and "INSERT" in mod.events else hidden_calls.defaulted(stmt, table)
            self._triggers(table, mod.events, rows, mod.columns, msg("ifadenin kendisi", "the statement itself"), 0, report, set(), defaults)

        def follow(nodes: list[CascadeNode]) -> None:
            for node in nodes:
                child = self.resolver.table(node.table)
                if child is not None and node.action in {"DELETE", "UPDATE", "TRUNCATE"}:
                    cols = node.fk_columns if node.action == "UPDATE" else None
                    self._triggers(child, [node.action], node.estimated_rows, cols,
                                   f"cascade ({node.fk})", 1, report, set(),
                                   set(cols or ()) if node.rule.endswith("SET DEFAULT") else set())
                follow(node.children)

        follow(report.cascade)

        if is_drop_table:
            self._drop_table(stmt, report)
        return report

    # -- planner estimates

    def _plan(self, stmt: ParsedStatement, report: ImpactReport) -> tuple[PlanSummary | None, bool]:
        generic = any(n.code == "PARAMETERS_PRESENT" for n in stmt.notes)
        if stmt.category not in (StatementCategory.QUERY, StatementCategory.DML) or stmt.node_type not in {
            "SelectStmt", "InsertStmt", "UpdateStmt", "DeleteStmt", "MergeStmt"
        }:
            return None, generic
        if stmt.statement_type == "SELECT INTO":
            return None, generic
        if self.source is None:
            return None, generic
        if any(w.triggered or w.ruled for w in view_writes.through(stmt)) and hasattr(self.source, "apply_ddl"):
            report.warn("ESTIMATE_FAILED", msg("Gölge veritabanında view'ların trigger ve rule'ları yoktur; planlayıcı tahmini alınmadı.",
                                               "The shadow database does not have the triggers and rules of views; no planner estimate was taken."))
            return None, generic
        try:
            return summarize_plan(self.source.explain(stmt.sql, generic=generic)), generic
        except EstimateError as exc:
            report.warn("ESTIMATE_FAILED", msg(f"Planlayıcı tahmini alınamadı: {exc}", f"Could not get a planner estimate: {exc}"))
            return None, generic

    def _read_estimate(
        self, stmt: ParsedStatement, plan: PlanSummary | None, generic: bool, where_cols: list[str]
    ) -> RowEstimate:
        if plan is None:
            return RowEstimate(None, None, None, "none", "unknown",
                               [msg("Planlayıcı tahmini yok (--dsn verilmedi).", "No planner estimate (--dsn not given).")])
        level, reasons = "high", []
        for ref in stmt.tables_read:
            t = self.resolver.table(ref)
            if t is not None:
                lv, rs = table_confidence(t, where_cols)
                level = _min_conf(level, lv)
                reasons += rs
        if generic:
            level = _min_conf(level, "medium")
            reasons.append(msg("Parametre değerleri bilinmiyor; genel (generic) plan kullanıldı.", "Parameter values are unknown; a generic plan was used."))
        return RowEstimate(plan.top_rows, None, None, "explain_generic" if generic else "explain", level, reasons)

    def _modification(
        self,
        mod: Modification,
        stmt: ParsedStatement,
        plan: PlanSummary | None,
        remaining: list,
        generic: bool,
        where_cols: list[str],
        report: ImpactReport,
    ) -> ModificationImpact:
        table = self.resolver.table(mod.table)
        qualified = self.resolver.qualified(mod.table)
        if table is None:
            if (w := next((w for w in view_writes.through(stmt) if w.views[0] == self.resolver.relation(mod.table)[0]), None)) is not None:
                return self._view_modification(w, mod, plan, remaining, generic, report)
            if self.resolver.is_created_in_script(mod.table):
                report.info("TABLE_CREATED_IN_SCRIPT", msg(f"{qualified} bu script içinde oluşturuluyor; istatistiği yok.", f"{qualified} is created in this script; it has no statistics."))
            else:
                report.warn("TABLE_NOT_IN_SNAPSHOT", msg(f"{qualified} snapshot'ta bulunamadı; etkisi analiz edilemedi.", f"{qualified} was not found in the snapshot; its effect could not be analyzed."))
            estimate = RowEstimate(None, None, None, "none", "unknown", [msg("Tablo snapshot'ta yok.", "The table is not in the snapshot.")])
            return ModificationImpact(qualified, mod.operation, mod.events, mod.columns, mod.nested, False, estimate)

        table_rows = table.reltuples if table.reltuples >= 0 else None
        level, reasons = table_confidence(table, where_cols if not mod.nested else None)
        rows: float | None = None
        source = "none"
        access: list[str] = []

        if mod.operation == "TRUNCATE":
            rows, source = table_rows, "truncate"
        elif plan is not None:
            match = None
            for est in remaining:
                if est.operation.upper() == mod.operation and (
                    est.relation == qualified or est.relation.rsplit(".", 1)[-1] == table.name
                ):
                    match = est
                    break
            if match is not None:
                remaining.remove(match)
                rows = match.rows
                source = "explain_generic" if generic else "explain"
                if generic:
                    level = _min_conf(level, "medium")
                    reasons.append(msg("Parametre değerleri bilinmiyor; genel (generic) plan kullanıldı.", "Parameter values are unknown; a generic plan was used."))
                if mod.operation == "MERGE":
                    level = _min_conf(level, "medium")
                    reasons.append(msg("MERGE için tahmin, eşleşen + eşleşmeyen satırların üst sınırıdır.", "For MERGE the estimate is an upper bound: matched + unmatched rows."))
            access = [
                f"{s.node_type}" + (f" ({s.index})" if s.index else "")
                for s in plan.scans
                if s.relation == qualified or s.relation.rsplit(".", 1)[-1] == table.name
            ]
            if "Seq Scan" in access and mod.has_where and table_rows and table_rows > FK_SCAN_WARNING_ROWS:
                report.info("TARGET_SEQ_SCAN", msg(f"{qualified}: hedef satırlar tam tablo taramasıyla bulunacak.", f"{qualified}: the target rows will be found with a full table scan."))
        if rows is None and mod.has_where is False:
            rows, source = table_rows, "no_where"
        if rows is None and source == "none":
            level = "unknown"
            if mod.operation == "INSERT":
                reasons.append(msg("Eklenecek satır sayısı için planlayıcı tahmini yok.", "No planner estimate for the number of rows to insert."))
            else:
                reasons.append(msg("WHERE koşulu var ama planlayıcı tahmini yok (--dsn verilmedi).", "There is a WHERE clause but no planner estimate (--dsn not given)."))
            report.warn(
                "ESTIMATE_UNAVAILABLE",
                msg(f"{qualified}: etkilenecek satır sayısı tahmin edilemedi. Canlıya salt-okunur "
                "bağlantı (--dsn) ile EXPLAIN tahmini alınabilir.", f"{qualified}: the number of affected rows could not be estimated. A read-only production "
"connection (--dsn) provides an EXPLAIN estimate."),
            )
        if table.reltuples < 0 and rows is not None and source in {"no_where", "truncate"}:
            rows, level = None, "unknown"
        percent = (rows / table_rows * 100.0) if rows is not None and table_rows else None
        return ModificationImpact(
            qualified, mod.operation, mod.events, mod.columns, mod.nested, True,
            RowEstimate(rows, table_rows, percent, source, level, reasons), access,
        )

    def _view_modification(self, w: view_writes.ViewWrite, mod: Modification, plan: PlanSummary | None, remaining: list, generic: bool,
                           report: ImpactReport) -> ModificationImpact:
        """A view whose trigger or rule writes instead, or whose table is not known: the rows of the view that are written."""
        name = w.views[0]
        match = next((e for e in remaining if e.operation.upper() == mod.operation and e.relation.rsplit(".", 1)[-1] in {
            v.rsplit(".", 1)[-1] for v in w.views}), None)
        if match is None:
            if w.refused is None:
                report.warn("ESTIMATE_UNAVAILABLE", msg(f"{name}: view üzerinden etkilenecek satır sayısı tahmin edilemedi.",
                                                        f"{name}: the number of rows affected through the view could not be estimated."))
            estimate = RowEstimate(None, None, None, "none", "unknown", [msg("View'ın kendi satırı yoktur.", "A view has no rows of its own.")])
        else:
            remaining.remove(match)
            estimate = RowEstimate(match.rows, None, None, "explain_generic" if generic else "explain", "medium",
                                   [msg("View'ın yazılacak satırları.", "The rows of the view to be written.")])
        return ModificationImpact(name, mod.operation, mod.events, mod.columns, mod.nested, True, estimate)

    def _through_view(self, w: view_writes.ViewWrite, report: ImpactReport) -> None:
        chain = " → ".join(w.views)
        if w.table is not None:
            report.info("WRITES_THROUGH_VIEW", msg(f"{chain} bir view; {w.operation} {w.table.qualified} tablosuna yazar.",
                                                   f"{chain} is a view; the {w.operation} writes to the table {w.table.qualified}."))
        elif w.unknown is not None:
            report.warn("VIEW_TARGET_UNKNOWN", w.unknown)
        for view in w.ruled:
            names = ", ".join(r.name for r in view.rules or ())
            report.warn("RULE_REWRITES", msg(f"{view.qualified} üzerindeki RULE ({names}) ifadeyi yeniden yazar; onun etkilediği satırlar analiz edilmedi.",
                                             f"A RULE on {view.qualified} ({names}) rewrites the statement; the rows it affects were not analyzed."))
        if w.triggered is not None:
            report.info("INSTEAD_OF_TRIGGER", msg(f"{w.triggered.qualified} üzerindeki INSTEAD OF trigger {w.operation} yerine çalışır.",
                                                  f"The INSTEAD OF trigger on {w.triggered.qualified} runs in place of the {w.operation}."))
            rows = next((m.estimate.rows for m in report.modifications if m.table == w.views[0]), None)
            self._triggers(w.triggered, w.events, rows, w.columns, msg("ifadenin kendisi", "the statement itself"), 0, report, set())

    def _copied_into(self, stmt: ParsedStatement) -> ImpactReport | None:
        """COPY FROM fires the triggers of an INSERT (https://www.postgresql.org/docs/18/sql-copy.html). How many rows the file
        has is not known."""
        report = ImpactReport(estimate_source=None)
        objects = self.resolver.objects
        columns = [c.sval for c in parse_sql(stmt.sql)[0].stmt.attlist or ()] or None
        for ref in stmt.tables_written:
            name = self.resolver.relation(ref)[0]
            target = self.resolver.table(ref) or next((v for v in self.resolver.current.views if v.qualified == name and name not in objects.gone), None)
            if target is None and name in objects.created - objects.created_views:
                target = View(cut(name)[0], cut(name)[2], None)
            if target is not None:
                self._triggers(target, ["INSERT"], None, columns, msg("ifadenin kendisi", "the statement itself"), 0, report, set(),
                               set() if columns is None else None)      # without a list the file has every column
        return report if report.triggers or report.hidden_calls or report.notes else None

    # -- FK cascade

    @staticmethod
    def _cascade_events(mod: Modification) -> list[str]:
        events = []
        if "DELETE" in mod.events:
            events.append("DELETE")
        if "UPDATE" in mod.events:
            events.append("UPDATE")
        if mod.operation == "TRUNCATE":
            events.append("TRUNCATE")
        return events

    @staticmethod
    def _key_values(stmt: ParsedStatement, mod: Modification, table: Table) -> dict[str, list[str]]:
        """Columns of the statement's own target that WHERE compares with constants (= / IN)."""
        if mod.nested or len(stmt.modifications) != 1 or stmt.tables_read:
            return {}
        names = {c.name for c in table.columns}
        out: dict[str, list[str]] = {}
        for cond in stmt.where:
            if cond.kind != "equality" or not cond.values or len(cond.columns) != 1:
                continue
            col = cond.columns[0].rsplit(".", 1)[-1]
            # a parameter has no value to estimate with; a subquery is not a constant
            if col in names and not any("$" in v or "SELECT" in v.upper() for v in cond.values):
                out.setdefault(col, cond.values)
        return out

    def _child_rows_for_keys(self, child: Table, fk: ForeignKey,
                             key_values: dict[str, list[str]]) -> tuple[float, list[str]] | None:
        """The planner's estimate of the child rows that reference exactly these parent keys."""
        if self.source is None or len(fk.columns) != 1 or fk.ref_columns[0] not in key_values:
            return None
        values = key_values[fk.ref_columns[0]]
        col = fk.columns[0]
        sql = (f"SELECT 1 FROM {_ident(child.schema)}.{_ident(child.name)} "
               f"WHERE {_ident(col)} IN ({', '.join(values)})")
        try:
            rows = summarize_plan(self.source.explain(sql, generic=False)).top_rows
        except EstimateError:
            return None
        return rows, [msg(f"Planlayıcının {child.qualified}.{col} istatistikleriyle, bu üst anahtarlar için tahmini "
                          f"({', '.join(values)}).",
                          f"The planner's estimate from {child.qualified}.{col} statistics for these parent keys "
                          f"({', '.join(values)}).")]

    def _child_rows(
        self, parent: Table, child: Table | None, fk: ForeignKey, parent_rows: float | None,
        key_values: dict[str, list[str]] | None = None, report: ImpactReport | None = None,
        parent_upper: float | None = None,
    ) -> tuple[float | None, str, list[str], float | None]:
        if child is None:
            return None, "unknown", [msg("Alt tablo snapshot'ta yok.", "The child table is not in the snapshot.")], None
        if parent_rows is None:
            return None, "unknown", [msg("Üst tablodaki etkilenen satır sayısı bilinmiyor.", "The number of affected rows in the parent table is unknown.")], None
        if child.reltuples < 0:
            return None, "unknown", [msg(f"{child.qualified} hiç ANALYZE edilmemiş.", f"{child.qualified} was never ANALYZEd.")], None
        if child.reltuples == 0 or parent_rows == 0:
            return 0.0, "medium", [], None
        if key_values:
            keyed = self._child_rows_for_keys(child, fk, key_values)
            if keyed is not None:
                lv, rs = table_confidence(child)
                return min(keyed[0], child.reltuples), _min_conf("medium", lv), keyed[1] + rs, None
        stats = [s for s in child.stats if s.attname == fk.columns[0]]
        stats.sort(key=lambda s: s.inherited)  # prefer the table's own statistics
        upper_per_key = None
        if stats and stats[0].n_distinct:
            s = stats[0]
            distinct = s.n_distinct if s.n_distinct > 0 else -s.n_distinct * child.reltuples
            non_null = child.reltuples * (1.0 - (s.null_frac or 0.0))
            # As the planner's join estimate: divide by the larger of the two sides' distinct
            # counts; the parent side is a unique key, so its distinct count is its row count.
            parent_keys = parent.reltuples if parent.reltuples > 0 else 0.0
            per_key = non_null / max(distinct, parent_keys, 1.0)
            level = "medium"
            col = f"{child.qualified}.{fk.columns[0]}"
            reasons = [
                msg(f"Her üst satıra ortalama {per_key:.1f} alt satır düştüğü varsayıldı ({col}: "
                    f"{non_null:,.0f} satır / en büyüğü: n_distinct {distinct:,.0f}, {parent.qualified} "
                    f"{parent_keys:,.0f} satır; planlayıcının join tahmini gibi).",
                    f"Assumed an average of {per_key:.1f} child rows per parent row ({col}: {non_null:,.0f} rows / "
                    f"the larger of n_distinct {distinct:,.0f} and {parent.qualified} {parent_keys:,.0f} rows; "
                    "as the planner's join estimate).")
            ]
            by_distinct = non_null / max(distinct, 1.0)
            if by_distinct > 2 * per_key:
                upper_per_key = by_distinct
                text = msg(
                    f"{col}: n_distinct ({distinct:,.0f}) {parent.qualified} satır sayısının ({parent_keys:,.0f}) "
                    f"çok altında. Ya üst satırların çoğunun alt satırı yok, ya da ANALYZE farklı değer sayısını "
                    f"örnekten eksik saydı (büyük tablolarda olur: PostgreSQL 18'de 34 milyon satırda gerçek "
                    f"3,35 milyon, ANALYZE ~0,39 milyon). Tahmin üst satır başına {per_key:.1f}; yalnızca alt "
                    f"satırı olan üst satırlar etkileniyorsa {by_distinct:.1f}'e kadar çıkar. Gerçek sayıyı "
                    f"`SELECT count(DISTINCT {fk.columns[0]}) FROM {child.qualified}` ile bulup "
                    f"`ALTER TABLE {child.qualified} ALTER COLUMN {fk.columns[0]} SET (n_distinct = <sayı>)` ve "
                    "ANALYZE ile planlayıcıya verebilirsiniz (istatistik hedefini 10000'e çıkarmak 2,57 milyona "
                    "kadar getirdi).",
                    f"{col}: n_distinct ({distinct:,.0f}) is far below the row count of {parent.qualified} "
                    f"({parent_keys:,.0f}). Either most parent rows have no children, or ANALYZE undercounted the "
                    f"distinct values from its sample (this happens on large tables: on PostgreSQL 18, 34 million "
                    f"rows, 3.35 million real, ~0.39 million from ANALYZE). The estimate is {per_key:.1f} per parent "
                    f"row; if only parents that have children are affected it is up to {by_distinct:.1f}. You can "
                    f"count the real value with `SELECT count(DISTINCT {fk.columns[0]}) FROM {child.qualified}` and "
                    f"give it to the planner with `ALTER TABLE {child.qualified} ALTER COLUMN {fk.columns[0]} SET "
                    "(n_distinct = <count>)` and ANALYZE (raising the statistics target to 10000 got to 2.57 "
                    "million).")
                if report is not None:
                    report.info("CASCADE_FANOUT_RANGE", text)
                reasons.append(msg(f"Yalnızca alt satırı olan üst satırlar etkileniyorsa üst satır başına "
                                   f"{by_distinct:.1f}'e kadar.",
                                   f"Up to {by_distinct:.1f} per parent row if only parents that have children "
                                   "are affected."))
        else:
            per_key = child.reltuples / max(parent.reltuples, 1.0)
            level = "low"
            reasons = [msg(f"{child.qualified}.{fk.columns[0]} için istatistik yok; satır oranı kullanıldı.", f"No statistics for {child.qualified}.{fk.columns[0]}; the row ratio was used.")]
        if len(fk.columns) > 1:
            level = "low"
            reasons.append(msg("Çok kolonlu FK: yalnızca ilk kolonun istatistiği kullanıldı.", "Multi-column FK: only the first column's statistics were used."))
        lv, rs = table_confidence(child)
        level = _min_conf(level, lv)
        rows = min(parent_rows * per_key, child.reltuples)
        upper = None
        if upper_per_key is not None or parent_upper is not None:
            upper = min((parent_upper if parent_upper is not None else parent_rows) * (upper_per_key or per_key),
                        child.reltuples)
        return rows, level, reasons + rs, upper

    @staticmethod
    def _fk_indexed(child: Table, columns: list[str]) -> bool:
        wanted = set(columns)
        for idx in child.indexes:
            if not idx.is_valid or idx.is_partial:
                continue
            # Only key columns can be searched; INCLUDE columns are payload. An index whose
            # key / INCLUDE split is unknown is not assumed to cover the FK.
            keys = idx.key_columns
            if keys is None:
                continue
            lead = keys[: len(columns)]
            if len(lead) == len(columns) and None not in lead and set(lead) == wanted:
                return True
        return False

    def _cascade(
        self,
        parent: Table,
        event: str,
        parent_rows: float | None,
        columns: list[str] | None,
        path: frozenset[str],
        depth: int,
        report: ImpactReport,
        *,
        truncate_cascade: bool = False,
        truncated: set[str] | None = None,
        key_values: dict[str, list[str]] | None = None,
        parent_upper: float | None = None,
    ) -> list[CascadeNode]:
        """``key_values``: parent columns the statement compares with constants; only for the
        statement's own target (depth 0), whose keys are known."""
        nodes: list[CascadeNode] = []
        for fk in self.resolver.remaining_foreign_keys_referencing(parent, above=True):
            child = self.resolver.table(TableRef(name=fk.table, schema=fk.schema))
            child_name = f"{fk.schema}.{fk.table}"

            if event == "TRUNCATE":
                if child_name in (truncated or set()):
                    continue
                if not fk.enforced:
                    continue
                if truncate_cascade:
                    rows = child.reltuples if child is not None and child.reltuples >= 0 else None
                    node = CascadeNode(child_name, "TRUNCATE", fk.name, fk.columns, "TRUNCATE CASCADE",
                                       rows, "medium" if rows is not None else "unknown")
                    if fk.name not in path and child is not None and depth < MAX_CASCADE_DEPTH:
                        node.children = self._cascade(child, "TRUNCATE", rows, None, path | {fk.name},
                                                      depth + 1, report, truncate_cascade=True,
                                                      truncated=truncated)
                    nodes.append(node)
                else:
                    nodes.append(CascadeNode(child_name, "CHECK", fk.name, fk.columns, "TRUNCATE",
                                             None, "high", may_fail=True))
                    report.warn(
                        "TRUNCATE_REFERENCED",
                        msg(f"{parent.qualified} tablosuna {child_name} FK ile referans veriyor; CASCADE "
                        "olmadan TRUNCATE hata verir.", f"{child_name} references {parent.qualified} via an FK; without CASCADE "
"TRUNCATE fails."),
                        incomplete=False,
                    )
                continue

            if event == "UPDATE" and columns is not None and not set(fk.ref_columns) & set(columns):
                continue
            action = fk.on_delete if event == "DELETE" else fk.on_update
            rule = f"ON {event} {action}"
            if not fk.enforced:
                nodes.append(CascadeNode(child_name, "NONE", fk.name, fk.columns, rule + " (NOT ENFORCED)",
                                         0.0, "high", [msg("NOT ENFORCED: kontrol veya cascade yapılmaz.", "NOT ENFORCED: no checks or cascades happen.")]))
                continue

            rows, level, reasons, upper = self._child_rows(parent, child, fk, parent_rows, key_values, report,
                                                           parent_upper)
            if action == "CASCADE":
                child_action = event
            elif action in {"SET NULL", "SET DEFAULT"}:
                child_action = "UPDATE"
            else:
                child_action = "CHECK"
            node = CascadeNode(child_name, child_action, fk.name, fk.columns, rule, rows, level, reasons,
                               upper_rows=upper)

            if child is not None:
                node.fk_indexed = self._fk_indexed(child, fk.columns)
                if not node.fk_indexed:
                    big = child.reltuples > FK_SCAN_WARNING_ROWS
                    note_text = (
                        msg(f"{child_name}.({', '.join(fk.columns)}) üzerinde indeks yok: {parent.qualified} "
                        f"tablosunda {event} edilen her satır için {child_name} tablosu baştan sona taranır.", f"No index on {child_name}.({', '.join(fk.columns)}): for every row affected by {event} on "
f"{parent.qualified}, the whole {child_name} table is scanned.")
                    )
                    if big:
                        report.warn("FK_NOT_INDEXED", note_text, incomplete=False)
                    else:
                        report.info("FK_NOT_INDEXED", note_text)

            if child_action == "CHECK":
                node.may_fail = rows is None or rows > 0
                if node.may_fail:
                    when = msg(" (commit anında)", " (at commit)") if fk.initially_deferred else ""
                    report.warn(
                        "FK_RESTRICT",
                        msg(f"{child_name} tablosu {fk.name} ile referans veriyor ({rule}): etkilenen "
                        f"satırlara referans varsa ifade hata verir{when}.", f"{child_name} references this table via {fk.name} ({rule}): the statement fails if "
f"affected rows are referenced{when}."),
                        incomplete=False,
                    )
            elif fk.name in path:
                node.estimated_rows, node.confidence = None, "unknown"
                node.reasons.append(msg("Özyinelemeli FK: cascade derinliği verilere bağlı, tahmin edilemez.", "Recursive FK: the cascade depth depends on the data and cannot be estimated."))
                report.warn("RECURSIVE_CASCADE",
                            msg(f"{fk.name} kendine/döngüsel referans veren bir FK; cascade derinliği bilinmiyor.", f"{fk.name} is a self-referencing/cyclic FK; the cascade depth is unknown."))
            elif child is not None and depth < MAX_CASCADE_DEPTH:
                next_cols = fk.columns if child_action == "UPDATE" else None
                node.children = self._cascade(child, child_action, rows, next_cols, path | {fk.name},
                                              depth + 1, report, parent_upper=upper)
            elif depth >= MAX_CASCADE_DEPTH:
                report.warn("CASCADE_TOO_DEEP", msg(f"Cascade {MAX_CASCADE_DEPTH} seviyeden derin; geri kalanı analiz edilmedi.", f"The cascade is deeper than {MAX_CASCADE_DEPTH} levels; the rest was not analyzed."))
            nodes.append(node)
        return nodes

    # -- rules and triggers

    def _rules(self, table: Table | View, events: list[str], report: ImpactReport) -> None:
        hits = [r.name for r in self.resolver.objects.rules_of(table) if r.event in events]
        if hits:
            report.warn(
                "RULE_REWRITES",
                msg(f"{table.qualified} üzerindeki RULE ({', '.join(hits)}) ifadeyi yeniden yazabilir; "
                "gerçek etki farklı olabilir.", f"A RULE on {table.qualified} ({', '.join(hits)}) may rewrite the statement; "
"the real effect may differ."),
            )

    def _triggers(
        self,
        table: Table | View,
        events: list[str],
        rows: float | None,
        columns: list[str] | None,
        origin: str,
        depth: int,
        report: ImpactReport,
        visited: set[tuple[str, str]],
        defaults: set[str] | None = None,
    ) -> None:
        """The triggers that fire when rows of the table are written, and the functions that this runs besides them.
        ``defaults``: the columns that take their default value; None when that follows from ``columns``."""
        self._hidden(table, hidden_calls.of_rows(self.resolver, table, events, columns, defaults), rows, origin, depth, report, visited)
        for trig in self.resolver.objects.triggers_of(table):
            matched = [e for e in trig.events if e in events]
            if not matched:
                continue
            key = (table.qualified, trig.name)
            if key in visited:
                report.warn("RECURSIVE_TRIGGER", msg(f"{table.qualified}.{trig.name} kendini dolaylı olarak tetikliyor.", f"{table.qualified}.{trig.name} fires itself indirectly."))
                continue
            if trig.enabled == "D":
                continue
            if trig.enabled == "R":
                report.info("REPLICA_TRIGGER",
                            msg(f"{table.qualified}.{trig.name} yalnızca session_replication_role=replica iken çalışır.", f"{table.qualified}.{trig.name} only fires when session_replication_role=replica."))
                continue
            spec = trigger_spec(trig.definition)
            conditional = spec.when is not None
            if "UPDATE" in matched and spec.update_of:
                if columns is not None and not set(spec.update_of) & set(columns):
                    matched.remove("UPDATE")
                    if not matched:
                        continue
                elif columns is None:
                    conditional = True
            fires = rows if trig.level == "ROW" else 1.0
            if spec.when is not None:
                in_script = (table.qualified, trig.name) in self.resolver.objects.triggers
                self._hidden(table, [hidden_calls.Source(msg(f"{trig.name} trigger'ının WHEN koşulu", f"WHEN condition of the trigger {trig.name}"),
                                                         functions.calls_in(f"SELECT {spec.when}"), in_script)], rows, origin, depth, report, visited)
            body = self._with_calls(trig, analyze_function_body(trig.function_language, trig.function_source))
            report.triggers.append(
                TriggerImpact(
                    table=table.qualified, trigger=trig.name, timing=trig.timing, level=trig.level,
                    events=matched, function=trig.function, fires=fires, conditional=conditional,
                    condition=spec.when, origin=origin, depth=depth, body=body,
                )
            )
            if not body.analyzable:
                report.warn(
                    "TRIGGER_NOT_ANALYZABLE",
                    msg(f"{table.qualified}.{trig.name} ({trig.function}) tam analiz edilemedi: ", f"{table.qualified}.{trig.name} ({trig.function}) could not be fully analyzed: ")
                    + " ".join(body.problems),
                )
            elif body.problems:
                report.warn("TRIGGER_PARTIALLY_ANALYZED", f"{table.qualified}.{trig.name}: " + " ".join(body.problems))
            if body.may_raise:
                report.info("TRIGGER_MAY_RAISE",
                            msg(f"{table.qualified}.{trig.name} belirli koşullarda hata fırlatıp ifadeyi iptal edebilir.", f"{table.qualified}.{trig.name} can raise an error under certain conditions and abort the statement."))
            self._written(body.writes, msg(f"{trig.name} trigger'ı", f"The trigger {trig.name}"), f"trigger {trig.name}", fires, depth,
                          report, visited | {key})

    def _written(self, writes: Iterable[TableWrite], who: str, origin: str, fires: float | None, depth: int, report: ImpactReport,
                 visited: set[tuple[str, str]]) -> None:
        """The triggers of the tables that a trigger or another function writes to."""
        for write in writes:
            target = self.resolver.table(write.table)
            w = view_writes.resolve(self.resolver, write.table, write.operation, [write.operation]) if target is None else None
            if w is not None and w.table is not None:
                target = self.resolver.table(w.table)
            elif w is not None and w.unknown is None:
                self._through_view(w, report) if depth < MAX_TRIGGER_DEPTH and w.triggered is None else report.warn(
                    "TRIGGER_CHAIN_TOO_DEEP", msg(f"{who} {w.views[0]} view'ına yazar; onun trigger'ları analiz edilmedi.",
                                                  f"{who} writes to the view {w.views[0]}; the triggers of that view were not analyzed."))
                continue
            if target is None:
                report.warn("TRIGGER_TARGET_UNKNOWN",
                            msg(f"{who} {write.table} tablosuna yazar; o tablo snapshot'ta bulunamadı.",
                                f"{who} writes to {write.table}, which was not found in the snapshot."))
                continue
            if depth + 1 > MAX_TRIGGER_DEPTH:
                report.warn("TRIGGER_CHAIN_TOO_DEEP",
                            msg(f"Trigger zinciri {MAX_TRIGGER_DEPTH} seviyeden derin; devamı analiz edilmedi.", f"The trigger chain is deeper than {MAX_TRIGGER_DEPTH} levels; the rest was not analyzed."))
                continue
            self._triggers(target, [write.operation], fires, None, origin, depth + 1, report, visited)

    def _hidden(self, table: Table | View, sources: list[hidden_calls.Source], rows: float | None, origin: str, depth: int,
                report: ImpactReport, visited: set[tuple[str, str]]) -> None:
        for where, effects in hidden_calls.follow(self.resolver, sources):
            call, key = HiddenCall(table.qualified, where, origin, depth, effects), (table.qualified, where)
            if key in visited or call in report.hidden_calls:
                continue
            report.hidden_calls.append(call)
            if effects.unknown:
                names = ", ".join(effects.unknown)
                report.warn("HIDDEN_CALLS_NOT_ANALYZABLE",
                            msg(f"{table.qualified}: {where} {names} fonksiyonunu çalıştırır; ne yaptığı tam analiz edilemedi.",
                                f"{table.qualified}: the {where} runs {names}; what it does could not be fully analyzed."))
            if effects.external:
                names = ", ".join(effects.external)
                report.info("EXTENSION_FUNCTION",
                            msg(f"{table.qualified}: {where} {names} fonksiyonunu çalıştırır. Bir eklentinin ya da C dilindeki fonksiyonların "
                                "gövdesine bakılmaz; tablo kilitlemediği varsayıldı.",
                                f"{table.qualified}: the {where} runs {names}. The bodies of functions of extensions and in C are not "
                                "looked into; it was assumed to lock no table."))
            for name, operation, function in effects.writes:
                self._written([TableWrite(name, operation)], msg(f"{function}() fonksiyonu", f"The function {function}()"), f"{function}()",
                              rows, depth, report, visited | {key})

    def _with_calls(self, trig: Trigger, body: FunctionBodyAnalysis) -> FunctionBodyAnalysis:
        """The body of a trigger function with what the functions it calls do; its tables found along its own search_path."""
        schema, _, name = cut(trig.function)
        own = next((f for f in self.resolver.functions_by_name.get(name, ()) if f.schema == schema), None)
        paths = self.resolver.objects.function_paths
        path = paths[trig.function] if trig.function in paths else functions.own_search_path(own.definition) if own is not None else None
        inner, calls = self.resolver, body.user_calls()
        if path is not None:
            inner = Resolver(self.resolver.snapshot, list(path))
            body = replace(body, reads=[inner.relation(t)[0] for t in body.reads],
                           writes=[TableWrite(inner.relation(w.table)[0], w.operation) for w in body.writes],
                           statements=[replace(s, path=path) for s in body.statements], changes=[replace(s, path=path) for s in body.changes])
        if not calls:
            return body
        effects = functions.follow(calls, self.resolver, inner, inner)
        problems = list(body.problems)
        if effects.unknown:
            names = ", ".join(effects.unknown)
            problems.append(msg(f"Çağırdığı {names} fonksiyonunun ne yaptığı tam analiz edilemedi.",
                                f"What the function it calls does ({names}) could not be fully analyzed."))
        if effects.external:
            problems.append(msg("Çağrılan fonksiyonların (", "The bodies of the called functions (") + ", ".join(effects.external)
                            + msg(") içeriği analiz edilmedi.", ") were not analyzed."))
        return replace(body, analyzable=body.analyzable and not effects.unknown, problems=problems, may_raise=body.may_raise or effects.may_raise,
                       statements=[*body.statements, *effects.statements], changes=[*body.changes, *effects.changes],
                       reads=list(dict.fromkeys([*body.reads, *(t for t, _ in effects.reads)])),
                       writes=list(dict.fromkeys([*body.writes, *(TableWrite(t, op) for t, op, _ in effects.writes)])))

    # -- DROP TABLE

    def _drop_table(self, stmt: ParsedStatement, report: ImpactReport) -> None:
        cascade = bool(stmt.ddl.options.get("cascade"))
        dropped = {self.resolver.qualified(r) for r in stmt.tables_written}
        for ref in stmt.tables_written:
            table = self.resolver.table(ref)
            if table is None:
                if not stmt.ddl.options.get("if_exists"):
                    report.warn("TABLE_NOT_IN_SNAPSHOT", msg(f"{ref.qualified} snapshot'ta bulunamadı.", f"{ref.qualified} was not found in the snapshot."))
                continue
            if table.qualified in self.resolver.objects.fresh:
                continue            # the script made it: the snapshot describes another table that had the name
            report.info(
                "DROP_TABLE_ROWS",
                msg(f"{table.qualified}: ~{max(table.reltuples, 0):,.0f} satır kalıcı olarak silinir.", f"{table.qualified}: ~{max(table.reltuples, 0):,.0f} rows are deleted permanently."),
            )
            for fk in self.resolver.remaining_foreign_keys_referencing(table):
                child = f"{fk.schema}.{fk.table}"
                if child in dropped:
                    continue
                if cascade:
                    report.cascade.append(
                        CascadeNode(child, "DROP CONSTRAINT", fk.name, fk.columns, "DROP ... CASCADE",
                                    0.0, "high", [msg("FK kısıtı düşürülür; satırlar silinmez.", "The FK constraint is dropped; no rows are deleted.")])
                    )
                else:
                    report.cascade.append(
                        CascadeNode(child, "CHECK", fk.name, fk.columns, "DROP TABLE", None, "high", may_fail=True)
                    )
                    report.warn("DROP_REFERENCED",
                                msg(f"{child} tablosu {fk.name} ile referans veriyor; CASCADE olmadan DROP TABLE hata verir.", f"{child} references this table via {fk.name}; without CASCADE, DROP TABLE fails."),
                                incomplete=False)
            if not self.resolver.objects.known:
                report.warn("DEPENDENTS_UNKNOWN",
                            msg("Tabloya bağlı view, fonksiyon ve diğer nesneler snapshot'ta yok; CASCADE ile neyin düşeceği tam analiz edilmedi.",
                                "Views, functions and other objects that depend on the table are not in the snapshot; what CASCADE would drop was "
                                "not fully analyzed.") if cascade else
                            msg("Tabloya bağlı view vb. nesneler snapshot'ta yok; varsa DROP hata verir.",
                                "Views and other objects that depend on the table are not in the snapshot; if there are any, DROP fails."))
