"""Impact analysis: how many rows a statement touches and what else it sets off.

* Row estimates come from the planner (see estimates.py). Without an estimate source
  only "no WHERE clause -> all rows" can be answered; everything else is reported as
  unknown, never as zero.
* The cascade tree is derived from the FK graph in the snapshot. Child row counts
  assume referencing rows are spread uniformly over parent keys (pg_stats.n_distinct),
  which is stated in each node's reasons.
* Triggers are matched by event / ``UPDATE OF`` columns and their bodies are analyzed
  statically (triggers.py); writes done by triggers are followed a few levels deep.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from preflight.analyzers.estimates import EstimateError, EstimateSource, PlanSummary, summarize_plan
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.triggers import FunctionBodyAnalysis, analyze_function_body, trigger_spec
from preflight.common import Note, Severity
from preflight.metadata.models import ForeignKey, Table
from preflight.parser.models import Modification, ParsedStatement, StatementCategory, TableRef

MAX_CASCADE_DEPTH = 10
MAX_TRIGGER_DEPTH = 3
STALE_STATS_RATIO = 0.2
FK_SCAN_WARNING_ROWS = 10_000

_CONFIDENCE_ORDER = {"unknown": 0, "low": 1, "medium": 2, "high": 3}


def _min_conf(*levels: str) -> str:
    return min(levels, key=lambda c: _CONFIDENCE_ORDER[c])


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


@dataclass
class ImpactReport:
    modifications: list[ModificationImpact] = field(default_factory=list)
    read_estimate: RowEstimate | None = None
    cascade: list[CascadeNode] = field(default_factory=list)
    triggers: list[TriggerImpact] = field(default_factory=list)
    estimate_source: str | None = None
    notes: list[Note] = field(default_factory=list)
    complete: bool = True

    def warn(self, code: str, message: str, *, incomplete: bool = True) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.WARNING))
        if incomplete:
            self.complete = False

    def info(self, code: str, message: str) -> None:
        if not any(n.code == code and n.message == message for n in self.notes):
            self.notes.append(Note(code, message, Severity.INFO))

    def total_cascade_rows(self) -> float | None:
        total = 0.0

        def walk(nodes: list[CascadeNode]) -> bool:
            nonlocal total
            for n in nodes:
                if n.action in {"DELETE", "UPDATE"}:
                    if n.estimated_rows is None:
                        return False
                    total += n.estimated_rows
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
        reasons.append(f"{table.qualified}: istatistikler görünmüyor (SELECT yetkisi yok).")
    if table.reltuples < 0:
        level = "low"
        reasons.append(f"{table.qualified}: tablo hiç ANALYZE edilmemiş.")
    elif table.n_mod_since_analyze is not None and table.reltuples >= 0:
        ratio = table.n_mod_since_analyze / max(table.reltuples, 1.0)
        if ratio > STALE_STATS_RATIO:
            level = _min_conf(level, "medium")
            reasons.append(
                f"{table.qualified}: istatistikler eski; son ANALYZE'dan beri ~%{ratio * 100:.0f} "
                "satır değişmiş."
            )
    if where_columns:
        have = {s.attname for s in table.stats}
        table_cols = {c.name for c in table.columns}
        missing = sorted(
            {_strip_qualifier(c) for c in where_columns} & table_cols - have
        )
        if missing and table.can_read_stats and table.reltuples >= 0:
            level = _min_conf(level, "medium")
            reasons.append(f"{table.qualified}: {', '.join(missing)} kolon(lar)ı için istatistik yok.")
    return level, reasons


# ----------------------------------------------------------------- analyzer


class ImpactAnalyzer:
    def __init__(self, resolver: Resolver, source: EstimateSource | None = None) -> None:
        self.resolver = resolver
        self.source = source

    # -- entry point

    def analyze(self, stmt: ParsedStatement) -> ImpactReport | None:
        is_drop_table = stmt.ddl is not None and stmt.ddl.operation == "DROP TABLE"
        if not stmt.modifications and stmt.category is not StatementCategory.QUERY and not is_drop_table:
            return None
        report = ImpactReport(estimate_source=self.source.name if self.source else None)

        for code in ("FUNCTION_BODIES_NOT_ANALYZED", "DYNAMIC_CODE"):
            note = next((n for n in stmt.notes if n.code == code), None)
            if note is not None:
                report.warn(code, note.message)

        plan, generic = self._plan(stmt, report)
        where_cols = [c for cond in stmt.where for c in cond.columns]

        if stmt.category is StatementCategory.QUERY and not stmt.modifications:
            report.read_estimate = self._read_estimate(stmt, plan, generic, where_cols)

        remaining = list(plan.modifies) if plan else []
        for mod in stmt.modifications:
            report.modifications.append(self._modification(mod, stmt, plan, remaining, generic, where_cols, report))

        for mod, mi in zip(stmt.modifications, report.modifications):
            table = self.resolver.table(mod.table)
            if table is None:
                continue
            rows = mi.estimate.rows
            truncate_cascade = bool(stmt.ddl and stmt.ddl.options.get("cascade"))
            for event in self._cascade_events(mod):
                report.cascade.extend(
                    self._cascade(table, event, rows, mod.columns, frozenset(), 0, report,
                                  truncate_cascade=truncate_cascade,
                                  truncated={self.resolver.qualified(m.table) for m in stmt.modifications})
                )
            self._rules(table, mod, report)
            self._triggers(table, mod.events, rows, mod.columns, "ifadenin kendisi", 0, report, set())

        def follow(nodes: list[CascadeNode]) -> None:
            for node in nodes:
                child = self.resolver.table(node.table)
                if child is not None and node.action in {"DELETE", "UPDATE", "TRUNCATE"}:
                    cols = node.fk_columns if node.action == "UPDATE" else None
                    self._triggers(child, [node.action], node.estimated_rows, cols,
                                   f"cascade ({node.fk})", 1, report, set())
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
        try:
            return summarize_plan(self.source.explain(stmt.sql, generic=generic)), generic
        except EstimateError as exc:
            report.warn("ESTIMATE_FAILED", f"Planlayıcı tahmini alınamadı: {exc}")
            return None, generic

    def _read_estimate(
        self, stmt: ParsedStatement, plan: PlanSummary | None, generic: bool, where_cols: list[str]
    ) -> RowEstimate:
        if plan is None:
            return RowEstimate(None, None, None, "none", "unknown",
                               ["Planlayıcı tahmini yok (--dsn verilmedi)."])
        level, reasons = "high", []
        for ref in stmt.tables_read:
            t = self.resolver.table(ref)
            if t is not None:
                lv, rs = table_confidence(t, where_cols)
                level = _min_conf(level, lv)
                reasons += rs
        if generic:
            level = _min_conf(level, "medium")
            reasons.append("Parametre değerleri bilinmiyor; genel (generic) plan kullanıldı.")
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
            if self.resolver.is_created_in_script(mod.table):
                report.info("TABLE_CREATED_IN_SCRIPT", f"{qualified} bu script içinde oluşturuluyor; istatistiği yok.")
            else:
                report.warn("TABLE_NOT_IN_SNAPSHOT", f"{qualified} snapshot'ta bulunamadı; etkisi analiz edilemedi.")
            estimate = RowEstimate(None, None, None, "none", "unknown", ["Tablo snapshot'ta yok."])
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
                    reasons.append("Parametre değerleri bilinmiyor; genel (generic) plan kullanıldı.")
                if mod.operation == "MERGE":
                    level = _min_conf(level, "medium")
                    reasons.append("MERGE için tahmin, eşleşen + eşleşmeyen satırların üst sınırıdır.")
            access = [
                f"{s.node_type}" + (f" ({s.index})" if s.index else "")
                for s in plan.scans
                if s.relation == qualified or s.relation.rsplit(".", 1)[-1] == table.name
            ]
            if "Seq Scan" in access and mod.has_where and table_rows and table_rows > FK_SCAN_WARNING_ROWS:
                report.info("TARGET_SEQ_SCAN", f"{qualified}: hedef satırlar tam tablo taramasıyla bulunacak.")
        if rows is None and mod.has_where is False:
            rows, source = table_rows, "no_where"
        if rows is None and source == "none":
            level = "unknown"
            if mod.operation == "INSERT":
                reasons.append("Eklenecek satır sayısı için planlayıcı tahmini yok.")
            else:
                reasons.append("WHERE koşulu var ama planlayıcı tahmini yok (--dsn verilmedi).")
            report.warn(
                "ESTIMATE_UNAVAILABLE",
                f"{qualified}: etkilenecek satır sayısı tahmin edilemedi. Canlıya salt-okunur "
                "bağlantı (--dsn) ile EXPLAIN tahmini alınabilir.",
            )
        if table.reltuples < 0 and rows is not None and source in {"no_where", "truncate"}:
            rows, level = None, "unknown"
        percent = (rows / table_rows * 100.0) if rows is not None and table_rows else None
        return ModificationImpact(
            qualified, mod.operation, mod.events, mod.columns, mod.nested, True,
            RowEstimate(rows, table_rows, percent, source, level, reasons), access,
        )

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

    def _child_rows(
        self, parent: Table, child: Table | None, fk: ForeignKey, parent_rows: float | None
    ) -> tuple[float | None, str, list[str]]:
        if child is None:
            return None, "unknown", ["Alt tablo snapshot'ta yok."]
        if parent_rows is None:
            return None, "unknown", ["Üst tablodaki etkilenen satır sayısı bilinmiyor."]
        if child.reltuples < 0:
            return None, "unknown", [f"{child.qualified} hiç ANALYZE edilmemiş."]
        if child.reltuples == 0 or parent_rows == 0:
            return 0.0, "medium", []
        stats = [s for s in child.stats if s.attname == fk.columns[0]]
        stats.sort(key=lambda s: s.inherited)  # prefer the table's own statistics
        if stats and stats[0].n_distinct:
            s = stats[0]
            distinct = s.n_distinct if s.n_distinct > 0 else -s.n_distinct * child.reltuples
            non_null = child.reltuples * (1.0 - (s.null_frac or 0.0))
            per_key = non_null / max(distinct, 1.0)
            level = "medium"
            reasons = [
                f"Her üst satıra ortalama {per_key:.1f} alt satır düştüğü varsayıldı "
                f"({child.qualified}.{fk.columns[0]} n_distinct, üniform dağılım)."
            ]
        else:
            per_key = child.reltuples / max(parent.reltuples, 1.0)
            level = "low"
            reasons = [f"{child.qualified}.{fk.columns[0]} için istatistik yok; satır oranı kullanıldı."]
        if len(fk.columns) > 1:
            level = "low"
            reasons.append("Çok kolonlu FK: yalnızca ilk kolonun istatistiği kullanıldı.")
        lv, rs = table_confidence(child)
        level = _min_conf(level, lv)
        return min(parent_rows * per_key, child.reltuples), level, reasons + rs

    @staticmethod
    def _fk_indexed(child: Table, columns: list[str]) -> bool:
        wanted = set(columns)
        for idx in child.indexes:
            if not idx.is_valid or idx.is_partial:
                continue
            lead = idx.columns[: len(columns)]
            if None not in lead and set(lead) == wanted:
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
    ) -> list[CascadeNode]:
        nodes: list[CascadeNode] = []
        for fk in self.resolver.foreign_keys_referencing(parent):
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
                        f"{parent.qualified} tablosuna {child_name} FK ile referans veriyor; CASCADE "
                        "olmadan TRUNCATE hata verir.",
                        incomplete=False,
                    )
                continue

            if event == "UPDATE" and columns is not None and not set(fk.ref_columns) & set(columns):
                continue
            action = fk.on_delete if event == "DELETE" else fk.on_update
            rule = f"ON {event} {action}"
            if not fk.enforced:
                nodes.append(CascadeNode(child_name, "NONE", fk.name, fk.columns, rule + " (NOT ENFORCED)",
                                         0.0, "high", ["NOT ENFORCED: kontrol veya cascade yapılmaz."]))
                continue

            rows, level, reasons = self._child_rows(parent, child, fk, parent_rows)
            if action == "CASCADE":
                child_action = event
            elif action in {"SET NULL", "SET DEFAULT"}:
                child_action = "UPDATE"
            else:
                child_action = "CHECK"
            node = CascadeNode(child_name, child_action, fk.name, fk.columns, rule, rows, level, reasons)

            if child is not None:
                node.fk_indexed = self._fk_indexed(child, fk.columns)
                if not node.fk_indexed:
                    big = child.reltuples > FK_SCAN_WARNING_ROWS
                    msg = (
                        f"{child_name}.({', '.join(fk.columns)}) üzerinde indeks yok: {parent.qualified} "
                        f"tablosunda {event} edilen her satır için {child_name} tablosu baştan sona taranır."
                    )
                    if big:
                        report.warn("FK_NOT_INDEXED", msg, incomplete=False)
                    else:
                        report.info("FK_NOT_INDEXED", msg)

            if child_action == "CHECK":
                node.may_fail = rows is None or rows > 0
                if node.may_fail:
                    when = " (commit anında)" if fk.initially_deferred else ""
                    report.warn(
                        "FK_RESTRICT",
                        f"{child_name} tablosu {fk.name} ile referans veriyor ({rule}): etkilenen "
                        f"satırlara referans varsa ifade hata verir{when}.",
                        incomplete=False,
                    )
            elif fk.name in path:
                node.estimated_rows, node.confidence = None, "unknown"
                node.reasons.append("Özyinelemeli FK: cascade derinliği verilere bağlı, tahmin edilemez.")
                report.warn("RECURSIVE_CASCADE",
                            f"{fk.name} kendine/döngüsel referans veren bir FK; cascade derinliği bilinmiyor.")
            elif child is not None and depth < MAX_CASCADE_DEPTH:
                next_cols = fk.columns if child_action == "UPDATE" else None
                node.children = self._cascade(child, child_action, rows, next_cols, path | {fk.name},
                                              depth + 1, report)
            elif depth >= MAX_CASCADE_DEPTH:
                report.warn("CASCADE_TOO_DEEP", f"Cascade {MAX_CASCADE_DEPTH} seviyeden derin; geri kalanı analiz edilmedi.")
            nodes.append(node)
        return nodes

    # -- rules and triggers

    def _rules(self, table: Table, mod: Modification, report: ImpactReport) -> None:
        hits = [r.name for r in table.rules if r.event in mod.events]
        if hits:
            report.warn(
                "RULE_REWRITES",
                f"{table.qualified} üzerindeki RULE ({', '.join(hits)}) ifadeyi yeniden yazabilir; "
                "gerçek etki farklı olabilir.",
            )

    def _triggers(
        self,
        table: Table,
        events: list[str],
        rows: float | None,
        columns: list[str] | None,
        origin: str,
        depth: int,
        report: ImpactReport,
        visited: set[tuple[str, str]],
    ) -> None:
        for trig in table.triggers:
            matched = [e for e in trig.events if e in events]
            if not matched:
                continue
            key = (table.qualified, trig.name)
            if key in visited:
                report.warn("RECURSIVE_TRIGGER", f"{table.qualified}.{trig.name} kendini dolaylı olarak tetikliyor.")
                continue
            if trig.enabled == "D":
                continue
            if trig.enabled == "R":
                report.info("REPLICA_TRIGGER",
                            f"{table.qualified}.{trig.name} yalnızca session_replication_role=replica iken çalışır.")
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
            body = analyze_function_body(trig.function_language, trig.function_source)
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
                    f"{table.qualified}.{trig.name} ({trig.function}) tam analiz edilemedi: "
                    + " ".join(body.problems),
                )
            elif body.problems:
                report.warn("TRIGGER_PARTIALLY_ANALYZED", f"{table.qualified}.{trig.name}: " + " ".join(body.problems))
            if body.may_raise:
                report.info("TRIGGER_MAY_RAISE",
                            f"{table.qualified}.{trig.name} belirli koşullarda hata fırlatıp ifadeyi iptal edebilir.")
            for write in body.writes:
                target = self.resolver.table(write.table)
                if target is None:
                    report.warn("TRIGGER_TARGET_UNKNOWN",
                                f"{trig.name} trigger'ının yazdığı {write.table} snapshot'ta bulunamadı.")
                    continue
                if depth + 1 > MAX_TRIGGER_DEPTH:
                    report.warn("TRIGGER_CHAIN_TOO_DEEP",
                                f"Trigger zinciri {MAX_TRIGGER_DEPTH} seviyeden derin; devamı analiz edilmedi.")
                    continue
                self._triggers(target, [write.operation], fires, None, f"trigger {trig.name}",
                               depth + 1, report, visited | {key})

    # -- DROP TABLE

    def _drop_table(self, stmt: ParsedStatement, report: ImpactReport) -> None:
        cascade = bool(stmt.ddl.options.get("cascade"))
        dropped = {self.resolver.qualified(r) for r in stmt.tables_written}
        for ref in stmt.tables_written:
            table = self.resolver.table(ref)
            if table is None:
                if not stmt.ddl.options.get("if_exists"):
                    report.warn("TABLE_NOT_IN_SNAPSHOT", f"{ref.qualified} snapshot'ta bulunamadı.")
                continue
            report.info(
                "DROP_TABLE_ROWS",
                f"{table.qualified}: ~{max(table.reltuples, 0):,.0f} satır kalıcı olarak silinir.",
            )
            for fk in self.resolver.foreign_keys_referencing(table):
                child = f"{fk.schema}.{fk.table}"
                if child in dropped:
                    continue
                if cascade:
                    report.cascade.append(
                        CascadeNode(child, "DROP CONSTRAINT", fk.name, fk.columns, "DROP ... CASCADE",
                                    0.0, "high", ["FK kısıtı düşürülür; satırlar silinmez."])
                    )
                else:
                    report.cascade.append(
                        CascadeNode(child, "CHECK", fk.name, fk.columns, "DROP TABLE", None, "high", may_fail=True)
                    )
                    report.warn("DROP_REFERENCED",
                                f"{child} tablosu {fk.name} ile referans veriyor; CASCADE olmadan DROP TABLE hata verir.",
                                incomplete=False)
            report.warn(
                "DEPENDENTS_UNKNOWN",
                "Tabloya bağlı view, fonksiyon ve diğer nesneler snapshot'ta yok; CASCADE ile neyin "
                "düşeceği tam analiz edilmedi." if cascade else
                "Tabloya bağlı view vb. nesneler snapshot'ta yok; varsa DROP hata verir.",
            )
