"""Rendering of results: structured JSON (for IDE/CI) and rich terminal output (humans)."""

from __future__ import annotations

from preflight.i18n import msg, count

import json
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from preflight import __version__
from preflight.analyzers.impact import CascadeNode, ImpactReport, RowEstimate
from preflight.analyzers.locks import LockReport, fmt_seconds, fmt_upper_bound
from preflight.analyzers.pipeline import ScriptAnalysis, StatementAnalysis
from preflight.common import Note, Severity, to_jsonable
from preflight.metadata.models import Snapshot

CHECK_REPORT_VERSION = 3

_SEVERITY_STYLE = {
    Severity.INFO: ("ℹ", "cyan"),
    Severity.WARNING: ("⚠", "yellow"),
    Severity.ERROR: ("✖", "red"),
}
def _CONFIDENCE_TR() -> dict:
    # a function, not a constant: messages follow the current language
    return {"high": msg("yüksek", "high"), "medium": msg("orta", "medium"), "low": msg("düşük", "low"), "unknown": msg("bilinmiyor", "unknown")}
_CONFIDENCE_STYLE = {"high": "green", "medium": "yellow", "low": "red", "unknown": "red"}


def check_report(result: ScriptAnalysis, source: str) -> dict[str, Any]:
    """The JSON document produced by ``preflight check --json``."""
    statements = []
    for sa in result.statements:
        item = to_jsonable(sa.statement)
        item["impact"] = to_jsonable(sa.impact)
        item["locks"] = to_jsonable(sa.locks)
        item["migration"] = to_jsonable(sa.migration)
        item["risk"] = to_jsonable(sa.risk)
        item["notes"] = to_jsonable(sa.statement.notes) + to_jsonable(sa.notes)
        statements.append(item)
    return {
        "tool": "sql-preflight",
        "tool_version": __version__,
        "report_version": CHECK_REPORT_VERSION,
        "source": source,
        "parser_postgres_version": result.parse.parser_postgres_version,
        "analysis_scope": result.analysis_scope,
        "snapshot": result.snapshot,
        "estimate_source": result.estimate_source,
        "search_path": result.search_path,
        "ok": result.parse.ok,
        "errors": to_jsonable(result.parse.errors),
        "notes": to_jsonable(result.notes),
        "risk": to_jsonable(result.risk),
        "statements": statements,
        "transactions": to_jsonable(result.transactions),
        "plan_diffs": to_jsonable(result.plan_diffs),
        "plan_notes": to_jsonable(result.plan_notes),
    }


def dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- terminal helpers


def _rows(value: float | None) -> str:
    if value is None:
        return "?"
    return f"~{value:,.0f}"


def _confidence(level: str) -> Text:
    return Text(msg(f"güven: {_CONFIDENCE_TR()[level]}", f"confidence: {_CONFIDENCE_TR()[level]}"), style=_CONFIDENCE_STYLE[level])


def _notes_text(notes: list[Note]) -> Text:
    text = Text()
    seen: set[tuple[str, str]] = set()
    for note in notes:
        if (note.code, note.message) in seen:
            continue
        seen.add((note.code, note.message))
        icon, color = _SEVERITY_STYLE[note.severity]
        if text:
            text.append("\n")
        text.append(f"{icon} {note.message}", style=color)
        text.append(f"  ({note.code})", style="dim")
    return text


def _tables_text(refs: list[Any]) -> str:
    return ", ".join(r.qualified + (" (ONLY)" if r.only else "") for r in refs) or "—"


def _estimate_line(est: RowEstimate) -> Text:
    line = Text(msg(f"{_rows(est.rows)} satır", f"{_rows(est.rows)} rows"))
    if est.percent is not None and est.table_rows:
        line.append(f" (%{est.percent:.1f} / {est.table_rows:,.0f})")
    line.append("  ")
    line.append_text(_confidence(est.confidence))
    source = {"explain": "EXPLAIN", "explain_generic": "EXPLAIN (generic)", "no_where": msg("WHERE yok → tüm tablo", "no WHERE → whole table"),
              "truncate": msg("tüm tablo", "whole table"), "none": msg("tahmin yok", "no estimate")}[est.source]
    line.append(f"  [{source}]", style="dim")
    return line


def _cascade_lines(nodes: list[CascadeNode], depth: int = 0) -> list[Text]:
    lines = []
    for n in nodes:
        t = Text("  " * depth + "└ ")
        t.append(n.table, style="bold")
        action = msg("etki yok", "no effect") if n.action == "NONE" else f"{n.action} {_rows(n.estimated_rows)}"
        t.append(f" {action}  ({n.rule}, {n.fk})")
        if n.fk_indexed is False:
            t.append(msg("  indeks yok!", "  no index!"), style="yellow")
        if n.may_fail:
            t.append(msg("  hata riski", "  error risk"), style="red")
        lines.append(t)
        lines.extend(_cascade_lines(n.children, depth + 1))
    return lines


def _impact_rows(grid: Table, impact: ImpactReport) -> None:
    for m in impact.modifications:
        label = f"{m.operation} {m.table}" + (" (CTE)" if m.nested else "")
        line = _estimate_line(m.estimate)
        if m.access_paths:
            line.append(f"  {', '.join(m.access_paths)}", style="dim")
        grid.add_row(msg("Etkilenen satır", "Rows affected"), Text(label + ": ") + line)
        for reason in m.estimate.reasons:
            grid.add_row("", Text(f"  · {reason}", style="dim"))
    if impact.read_estimate is not None:
        grid.add_row(msg("Dönecek satır", "Rows returned"), _estimate_line(impact.read_estimate))
        for reason in impact.read_estimate.reasons:
            grid.add_row("", Text(f"  · {reason}", style="dim"))
    cascade = _cascade_lines(impact.cascade)
    if cascade:
        grid.add_row("FK cascade", Text("\n").join(cascade))
    if impact.triggers:
        lines = []
        for t in impact.triggers:
            line = Text("  " * t.depth + f"{t.table}.{t.trigger} ({t.timing} {t.level}) × {_rows(t.fires)}")
            if t.conditional:
                line.append(msg(" koşullu", " conditional"), style="dim")
            writes = ", ".join(f"{w.operation} {w.table}" for w in t.body.writes)
            if writes:
                line.append(f" → {writes}")
            if not t.body.analyzable:
                line.append(msg("  analiz edilemedi", "  not analyzed"), style="red")
            line.append(f"  [{t.origin}]", style="dim")
            lines.append(line)
        grid.add_row(msg("Trigger'lar", "Triggers"), Text("\n").join(lines))
    writing = [c for c in impact.hidden_calls if c.effects.writes]
    if writing:
        grid.add_row(msg("Dolaylı yazma", "Indirect writes"), Text("\n").join(
            Text(f"{c.table}, {c.where}: " + ", ".join(f"{fn}() → {op} {t}" for t, op, fn in c.effects.writes)) for c in writing))


def _lock_rows(grid: Table, locks: LockReport) -> None:
    if locks.tables:
        lines = []
        groups: dict[tuple, list[str]] = {}     # the partitions of a table that take the same lock share a line
        for lock in locks.tables:
            key = (lock.level, *lock.reasons, lock.conditional) if lock.may_be_pruned else (lock.table,)
            groups.setdefault(key, []).append(lock.table)
        for lock in locks.tables:
            names = groups.pop((lock.level, *lock.reasons, lock.conditional) if lock.may_be_pruned else (lock.table,), None)
            if names is None:
                continue
            style = "red" if lock.level >= 8 else "yellow" if lock.level >= 5 else ""
            more = msg(f" ve {len(names) - 5} bölüm daha", f" and {len(names) - 5} more partitions") if len(names) > 5 else ""
            line = Text(f"{', '.join(names[:5])}{more}: ")
            line.append(lock.mode, style=style)
            line.append(f"  ({'; '.join(lock.reasons)})", style="dim")
            if lock.conditional:
                line.append(msg(" koşullu", " conditional"), style="dim")
            elif lock.may_be_pruned:
                line.append(msg(" ifade o bölüme ulaşırsa", " if the statement reaches it"), style="dim")
            if lock.provenance != "pg_locks":
                line.append(f" [{lock.provenance}]", style="dim")
            lines.append(line)
        grid.add_row(msg("Tablo kilitleri", "Table locks"), Text("\n").join(lines))
        if locks.blocked_operations:
            grid.add_row(msg("Bekleyecekler", "Will wait"), "; ".join(locks.blocked_operations))
    if locks.row_locks:
        grid.add_row(
            msg("Satır kilitleri", "Row locks"),
            "\n".join(msg(f"{r.table}: {r.kind} {_rows(r.estimated_rows)} satır", f"{r.table}: {r.kind} {_rows(r.estimated_rows)} rows") for r in locks.row_locks),
        )
    if locks.duration is not None:
        d = locks.duration
        value = msg("bilinmiyor", "unknown") if d.seconds is None else (
            msg("anlık", "instant") if d.seconds == 0 else
            fmt_upper_bound(d.seconds, d.fast_seconds) if d.default_speed else
            # the medians come from production's history, mostly with the data in memory: with cold caches
            # the benchmark's statements took 1.3x longer at the median, up to 4x (benchmarks/RESULTS.md)
            msg(f"beklenen ~{fmt_seconds(d.expected_seconds)} (sıcak önbellekte), temkinli ~{fmt_seconds(d.seconds)}",
                f"expected ~{fmt_seconds(d.expected_seconds)} (warm cache), cautious ~{fmt_seconds(d.seconds)}")
            if d.expected_seconds is not None and d.expected_seconds < d.seconds else
            f"~{fmt_seconds(d.seconds)}")
        line = Text(f"{value}  ")
        line.append_text(_confidence(d.confidence))
        line.append(f"  {d.basis}", style="dim")
        held = msg("transaction sonuna kadar", "until the end of the transaction") if locks.held_until == "transaction" else msg("ifade bitene kadar", "until the statement ends")
        grid.add_row(msg("Kilit süresi", "Lock duration"), line)
        grid.add_row("", Text(msg(f"  · kilitler {held} tutulur", f"  · locks are held {held}"), style="dim"))


def _statement_panel(sa: StatementAnalysis) -> Panel:
    stmt = sa.statement
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column()

    grid.add_row(msg("Kategori", "Category"), stmt.category.value.upper())
    grid.add_row(msg("Okunan tablolar", "Tables read"), _tables_text(stmt.tables_read))
    grid.add_row(msg("Yazılan/değişen", "Written/changed"), _tables_text(stmt.tables_written))
    if stmt.has_where is not None:
        if stmt.where:
            where = Text()
            for i, cond in enumerate(stmt.where):
                if i:
                    where.append("\n")
                where.append("• " + cond.expression)
            grid.add_row("WHERE", where)
        else:
            grid.add_row("WHERE", Text(msg("yok", "none"), style="yellow"))
    if stmt.ddl is not None and stmt.ddl.subcommands:
        grid.add_row("DDL", "\n".join(
            f"• {s.action}" + (f" {s.target}" if s.target else "") for s in stmt.ddl.subcommands))

    if sa.impact is not None:
        _impact_rows(grid, sa.impact)
    if sa.locks is not None:
        _lock_rows(grid, sa.locks)
    if sa.migration is not None:
        work = _WORK_LABEL().get(sa.migration.work, sa.migration.work)
        source = msg("gölgede ölçüldü", "measured in the shadow") if sa.migration.work_source == "shadow" else msg("kurallarla tahmin", "estimated by rules")
        grid.add_row(msg("Yapılan iş", "Work done"), Text(f"{work}  ") + Text(f"[{source}]", style="dim"))

    sql = stmt.sql if len(stmt.sql) <= 300 else stmt.sql[:297] + "..."
    parts: list[Any] = [Text(sql, style="dim"), grid]
    notes = list(stmt.notes) + list(sa.notes)
    if sa.impact is not None:
        notes += sa.impact.notes
    if sa.locks is not None:
        notes += sa.locks.notes
    if notes:
        parts.append(_notes_text(notes))
    if sa.migration is not None and sa.migration.findings:
        parts.append(_findings(sa.migration.findings))
    if sa.risk is not None and sa.risk.reasons:
        parts.append(_risk_text(sa.risk))

    incomplete = (sa.impact is not None and not sa.impact.complete) or (sa.locks is not None and not sa.locks.complete)
    title = msg(f"#{stmt.index} {stmt.statement_type}  (satır {stmt.line})", f"#{stmt.index} {stmt.statement_type}  (line {stmt.line})")
    border = "blue"
    if sa.risk is not None:
        title = f"{sa.risk.level.emoji} {title}"
        border = _RISK_STYLE[sa.risk.level.value]
    if incomplete:
        title += msg("  · analiz eksik", "  · analysis incomplete")
    return Panel(Group(*parts), title=title, title_align="left", border_style=border)


def _WORK_LABEL() -> dict:
    # a function, not a constant: messages follow the current language
    return {
    "none": msg("tabloda iş yok", "no work on the table"), "metadata": msg("yalnızca katalog değişikliği (anlık)", "catalog change only (instant)"), "rows": msg("satır işleme", "row processing"),
    "scan": msg("tam tablo taraması", "full table scan"), "index_build": msg("indeks oluşturma", "index build"), "rewrite": msg("tablo yeniden yazımı", "table rewrite"),
    "unknown": msg("bilinmiyor", "unknown"),
}
_RISK_STYLE = {"green": "green", "yellow": "yellow", "red": "red"}


def _findings(findings) -> Group:
    parts: list[Any] = []
    for f in findings:
        icon, color = _SEVERITY_STYLE[f.severity]
        line = Text(f"{icon} {f.message}", style=color)
        line.append(f"  ({f.code})", style="dim")
        parts.append(line)
        if f.alternative is not None:
            alt = Text(msg("   ↳ Güvenli alternatif: ", "   ↳ Safe alternative: "), style="bold green")
            alt.append(f.alternative.title, style="green")
            parts.append(alt)
            for step in f.alternative.steps:
                parts.append(Text(f"       {step}", style="cyan"))
            parts.append(Text(f"     {f.alternative.explanation}", style="dim"))
    return Group(*parts)


def _risk_text(risk) -> Text:
    text = Text(f"{risk.level.emoji} {risk.level.label}", style=f"bold {_RISK_STYLE[risk.level.value]}")
    for r in risk.reasons:
        text.append(f"\n  {r.level.emoji} {r.message}", style=_RISK_STYLE[r.level.value])
    return text


def render_check(console: Console, result: ScriptAnalysis, source: str) -> None:
    parsed = result.parse
    if parsed.errors:
        for err in parsed.errors:
            loc = msg(f" (satır {err.line}, sütun {err.column})", f" (line {err.line}, column {err.column})") if err.line else ""
            console.print(f"[red]✖ {err.message}{loc}[/red]")
        return
    if not parsed.statements:
        console.print(msg("[yellow]Dosyada SQL ifadesi bulunamadı.[/yellow]", "[yellow]No SQL statements found in the file.[/yellow]"))
        return
    header = msg(f"[bold]{source}[/bold]: {len(parsed.statements)} ifade (PostgreSQL {parsed.parser_postgres_version} ayrıştırıcısı)", f"[bold]{source}[/bold]: {count(len(parsed.statements), "statement")} (PostgreSQL {parsed.parser_postgres_version} parser)")
    if result.snapshot:
        header += f" · snapshot: {result.snapshot['database']} ({result.snapshot['captured_at'][:19]})"
    header += msg(f" · tahmin: {result.estimate_source or 'yok'}", f" · estimates: {result.estimate_source or 'none'}")
    console.print(header)
    if result.notes:
        console.print(_notes_text(result.notes))
    for sa in result.statements:
        console.print(_statement_panel(sa))
    for block in result.transactions:
        end = f"#{block.end_statement}" if block.end_statement else msg("kapanmıyor", "not closed")
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold", no_wrap=True)
        grid.add_column()
        grid.add_row(msg("İfadeler", "Statements"), ", ".join(f"#{i}" for i in block.statements) or "—")
        grid.add_row(msg("Tutulan kilitler", "Locks held"), "\n".join(f"{l.table}: {l.mode}" for l in block.locks) or "—")
        if block.estimated_seconds is not None:
            grid.add_row(msg("Tahmini süre", "Estimated duration"), fmt_upper_bound(block.estimated_seconds, block.fast_seconds)
                         if block.default_speed else f"~{fmt_seconds(block.estimated_seconds)}")
        parts: list[Any] = [grid]
        if block.notes:
            parts.append(_notes_text(block.notes))
        console.print(Panel(Group(*parts), title=f"Transaction #{block.begin_statement} → {end}",
                            title_align="left", border_style="magenta"))
    if result.plan_diffs or result.plan_notes:
        console.print(msg("[bold]Sorgu planları (script öncesi / sonrası, gölgede)[/bold]", "[bold]Query plans (before / after the script, in the shadow)[/bold]"))
        for diff in result.plan_diffs:
            console.print(_diff_panel(diff, "migration", show_plans=False))
        if result.plan_notes:
            console.print(_notes_text(result.plan_notes))
    if result.risk is not None:
        console.print(Panel(_risk_text(result.risk), title=msg("Genel risk", "Overall risk"), title_align="left",
                            border_style=_RISK_STYLE[result.risk.level.value]))
    console.print(
        msg("[dim]Risk skoru yapılan analizlerin kapsamıyla sınırlıdır; analiz edilemeyen noktalar raporda "
        "açıkça belirtilir. Bu çıktı tek başına bir güvenlik onayı değildir.[/dim]", "[dim]The risk score is limited to the scope of the analyses performed; what could not be analyzed is stated "
"explicitly in the report. This output on its own is not a safety approval.[/dim]")
    )


def render_snapshot_summary(console: Console, snap: Snapshot, path: str) -> None:
    table = Table(title=f"Snapshot: {snap.server.database} (PostgreSQL {snap.server.version})")
    table.add_column(msg("Tablo", "Table"))
    table.add_column(msg("Tür", "Kind"), justify="center")
    table.add_column(msg("Tahmini satır", "Estimated rows"), justify="right")
    table.add_column(msg("Boyut", "Size"), justify="right")
    table.add_column(msg("İndeks", "Indexes"), justify="right")
    table.add_column("Trigger", justify="right")
    table.add_column(msg("İstatistikli kolon", "Columns with stats"), justify="right")
    for t in snap.tables:
        rows = msg("bilinmiyor", "unknown") if t.reltuples < 0 else f"{int(t.reltuples):,}"
        size = "?" if t.size_bytes is None else _human_bytes(t.size_bytes) + ("~" if t.size_is_estimate else "")
        table.add_row(
            t.qualified, t.kind, rows, size, str(len(t.indexes)), str(len(t.triggers)),
            str(len({s.attname for s in t.stats})),
        )
    console.print(table)
    console.print(msg(f"Yabancı anahtar: {len(snap.foreign_keys)}  •  Kaydedildi: [bold]{path}[/bold]", f"Foreign keys: {len(snap.foreign_keys)}  •  Saved: [bold]{path}[/bold]"))
    if snap.notes:
        console.print(_notes_text(snap.notes))


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"  # pragma: no cover


# --------------------------------------------------------------------------- plan comparison

def _VERDICT_STYLE() -> dict:
    # a function, not a constant: messages follow the current language
    return {
    "regression": (msg("🔴 gerileme", "🔴 regression"), "red"),
    "broken": (msg("🔴 sorgu bozuluyor", "🔴 query breaks"), "red"),
    "improvement": (msg("🟢 iyileşme", "🟢 improved"), "green"),
    "unchanged": (msg("değişmedi", "unchanged"), "dim"),
    "changed": (msg("🟡 değişti", "🟡 changed"), "yellow"),
    "same": (msg("🟢 aynı plan", "🟢 same plan"), "green"),
    "different": (msg("🟡 farklı plan", "🟡 different plan"), "yellow"),
}
def _MODE_TITLE() -> dict:
    # a function, not a constant: messages follow the current language
    return {
    "migration": msg("Migration öncesi / sonrası plan karşılaştırması", "Plan comparison before / after the migration"),
    "rewrite": msg("Sorgu eski / yeni sürüm plan karşılaştırması", "Plan comparison of the old / new query version"),
    "verify": msg("Gölge veritabanı doğrulaması (canlı plan / gölge plan)", "Shadow database verification (production plan / shadow plan)"),
}


def plan_report_json(report, source: str) -> dict[str, Any]:
    data = to_jsonable(report)
    data.update({"tool": "sql-preflight", "tool_version": __version__, "source": source,
                 "regression_count": len(report.regressions)})
    return data


def render_plan_report(console: Console, report, *, show_plans: bool = False) -> None:
    console.print(f"[bold]{_MODE_TITLE()[report.mode]}[/bold]")
    if report.shadow:
        s = report.shadow
        console.print(
            msg(f"[dim]Gölge: {s['objects_created']} nesne oluşturuldu, {len(s['objects_failed'])} başarısız, "
            f"{len(s['objects_skipped'])} atlandı; {s['settings_applied']} planlayıcı ayarı uygulandı.[/dim]", f"[dim]Shadow: {s['objects_created']} objects created, {len(s['objects_failed'])} failed, "
f"{len(s['objects_skipped'])} skipped; {s['settings_applied']} planner settings applied.[/dim]")
        )
        shadow_notes = [Note(n["code"], n["message"], Severity(n["severity"])) for n in s["notes"]]
        if shadow_notes:
            console.print(_notes_text(shadow_notes))
    if report.migration_steps:
        table = Table(title=msg("Migration adımları (gölgede)", "Migration steps (in the shadow)"), show_lines=False)
        table.add_column("#", justify="right")
        table.add_column(msg("İfade", "Statement"))
        table.add_column(msg("Uygulandı", "Applied"), justify="center")
        table.add_column(msg("Not", "Note"))
        for step in report.migration_steps:
            table.add_row(str(step.index), step.statement_type, "✔" if step.applied else "—", step.note or "")
        console.print(table)
    for diff in report.diffs:
        console.print(_diff_panel(diff, report.mode, show_plans=show_plans))
    if report.notes:
        console.print(_notes_text(report.notes))
    if report.mode != "verify":
        console.print(msg(f"[bold]Gerileme: {len(report.regressions)} / {len(report.diffs)} sorgu[/bold]", f"[bold]Regressions: {len(report.regressions)} / {len(report.diffs)} queries[/bold]"))


def _diff_panel(diff, mode: str, *, show_plans: bool) -> Panel:
    from preflight.analyzers.plan_diff import text_plan

    label, color = _VERDICT_STYLE().get(diff.verdict, (diff.verdict, ""))
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column()
    if diff.before_cost is not None and diff.after_cost is not None:
        ratio = f"  (×{diff.cost_ratio:.2f})" if diff.cost_ratio else ""
        grid.add_row(msg("Maliyet", "Cost"), f"{diff.before_cost:,.0f} → {diff.after_cost:,.0f}{ratio}")
        grid.add_row(msg("Satır tahmini", "Row estimate"), f"{diff.before_rows:,.0f} → {diff.after_rows:,.0f}")
    parts: list[Any] = [grid]
    if diff.changes:
        text = Text()
        for i, change in enumerate(diff.changes):
            style = {"regression": "red", "improvement": "green"}.get(change.impact, "yellow")
            if i:
                text.append("\n")
            text.append(f"• {change.message}", style=style)
            text.append(f"  ({change.kind})", style="dim")
        parts.append(text)
    if diff.notes:
        parts.append(_notes_text(diff.notes))
    if show_plans or diff.verdict in {"regression", "different"}:
        names = (msg("canlı", "production"), msg("gölge", "shadow")) if mode == "verify" else (msg("önce", "before"), "sonra")
        for name, plan in zip(names, (diff.before_plan, diff.after_plan)):
            if plan:
                parts.append(Text(f"{name}:\n" + "\n".join("  " + l for l in text_plan(plan)), style="dim"))
    return Panel(Group(*parts), title=f"{diff.label}  ·  {label}", title_align="left", border_style=color or "blue")
