"""Rendering of results: structured JSON (for IDE/CI) and rich terminal output (humans)."""

from __future__ import annotations

import json
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from preflight import __version__
from preflight.analyzers.impact import CascadeNode, ImpactReport, RowEstimate
from preflight.analyzers.locks import LockReport, fmt_seconds
from preflight.analyzers.pipeline import ScriptAnalysis, StatementAnalysis
from preflight.common import Note, Severity, to_jsonable
from preflight.metadata.models import Snapshot

CHECK_REPORT_VERSION = 3

_SEVERITY_STYLE = {
    Severity.INFO: ("ℹ", "cyan"),
    Severity.WARNING: ("⚠", "yellow"),
    Severity.ERROR: ("✖", "red"),
}
_CONFIDENCE_TR = {"high": "yüksek", "medium": "orta", "low": "düşük", "unknown": "bilinmiyor"}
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
    return Text(f"güven: {_CONFIDENCE_TR[level]}", style=_CONFIDENCE_STYLE[level])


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
    line = Text(f"{_rows(est.rows)} satır")
    if est.percent is not None and est.table_rows:
        line.append(f" (%{est.percent:.1f} / {est.table_rows:,.0f})")
    line.append("  ")
    line.append_text(_confidence(est.confidence))
    source = {"explain": "EXPLAIN", "explain_generic": "EXPLAIN (generic)", "no_where": "WHERE yok → tüm tablo",
              "truncate": "tüm tablo", "none": "tahmin yok"}[est.source]
    line.append(f"  [{source}]", style="dim")
    return line


def _cascade_lines(nodes: list[CascadeNode], depth: int = 0) -> list[Text]:
    lines = []
    for n in nodes:
        t = Text("  " * depth + "└ ")
        t.append(n.table, style="bold")
        action = "etki yok" if n.action == "NONE" else f"{n.action} {_rows(n.estimated_rows)}"
        t.append(f" {action}  ({n.rule}, {n.fk})")
        if n.fk_indexed is False:
            t.append("  indeks yok!", style="yellow")
        if n.may_fail:
            t.append("  hata riski", style="red")
        lines.append(t)
        lines.extend(_cascade_lines(n.children, depth + 1))
    return lines


def _impact_rows(grid: Table, impact: ImpactReport) -> None:
    for m in impact.modifications:
        label = f"{m.operation} {m.table}" + (" (CTE)" if m.nested else "")
        line = _estimate_line(m.estimate)
        if m.access_paths:
            line.append(f"  {', '.join(m.access_paths)}", style="dim")
        grid.add_row("Etkilenen satır", Text(label + ": ") + line)
        for reason in m.estimate.reasons:
            grid.add_row("", Text(f"  · {reason}", style="dim"))
    if impact.read_estimate is not None:
        grid.add_row("Dönecek satır", _estimate_line(impact.read_estimate))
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
                line.append(" koşullu", style="dim")
            writes = ", ".join(f"{w.operation} {w.table}" for w in t.body.writes)
            if writes:
                line.append(f" → {writes}")
            if not t.body.analyzable:
                line.append("  analiz edilemedi", style="red")
            line.append(f"  [{t.origin}]", style="dim")
            lines.append(line)
        grid.add_row("Trigger'lar", Text("\n").join(lines))


def _lock_rows(grid: Table, locks: LockReport) -> None:
    if locks.tables:
        lines = []
        for lock in locks.tables:
            style = "red" if lock.level >= 8 else "yellow" if lock.level >= 5 else ""
            line = Text(f"{lock.table}: ")
            line.append(lock.mode, style=style)
            line.append(f"  ({'; '.join(lock.reasons)})", style="dim")
            if lock.conditional:
                line.append(" koşullu", style="dim")
            if lock.provenance != "pg_locks":
                line.append(f" [{lock.provenance}]", style="dim")
            lines.append(line)
        grid.add_row("Tablo kilitleri", Text("\n").join(lines))
        if locks.blocked_operations:
            grid.add_row("Bekleyecekler", "; ".join(locks.blocked_operations))
    if locks.row_locks:
        grid.add_row(
            "Satır kilitleri",
            "\n".join(f"{r.table}: {r.kind} {_rows(r.estimated_rows)} satır" for r in locks.row_locks),
        )
    if locks.duration is not None:
        d = locks.duration
        value = "bilinmiyor" if d.seconds is None else (
            "anlık" if d.seconds == 0 else f"~{fmt_seconds(d.seconds)}")
        line = Text(f"{value}  ")
        line.append_text(_confidence(d.confidence))
        line.append(f"  {d.basis}", style="dim")
        held = "transaction sonuna kadar" if locks.held_until == "transaction" else "ifade bitene kadar"
        grid.add_row("Kilit süresi", line)
        grid.add_row("", Text(f"  · kilitler {held} tutulur", style="dim"))


def _statement_panel(sa: StatementAnalysis) -> Panel:
    stmt = sa.statement
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column()

    grid.add_row("Kategori", stmt.category.value.upper())
    grid.add_row("Okunan tablolar", _tables_text(stmt.tables_read))
    grid.add_row("Yazılan/değişen", _tables_text(stmt.tables_written))
    if stmt.has_where is not None:
        if stmt.where:
            where = Text()
            for i, cond in enumerate(stmt.where):
                if i:
                    where.append("\n")
                where.append("• " + cond.expression)
            grid.add_row("WHERE", where)
        else:
            grid.add_row("WHERE", Text("yok", style="yellow"))
    if stmt.ddl is not None and stmt.ddl.subcommands:
        grid.add_row("DDL", "\n".join(
            f"• {s.action}" + (f" {s.target}" if s.target else "") for s in stmt.ddl.subcommands))

    if sa.impact is not None:
        _impact_rows(grid, sa.impact)
    if sa.locks is not None:
        _lock_rows(grid, sa.locks)
    if sa.migration is not None:
        work = _WORK_LABEL.get(sa.migration.work, sa.migration.work)
        source = "gölgede ölçüldü" if sa.migration.work_source == "shadow" else "kurallarla tahmin"
        grid.add_row("Yapılan iş", Text(f"{work}  ") + Text(f"[{source}]", style="dim"))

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
    title = f"#{stmt.index} {stmt.statement_type}  (satır {stmt.line})"
    border = "blue"
    if sa.risk is not None:
        title = f"{sa.risk.level.emoji} {title}"
        border = _RISK_STYLE[sa.risk.level.value]
    if incomplete:
        title += "  · analiz eksik"
    return Panel(Group(*parts), title=title, title_align="left", border_style=border)


_WORK_LABEL = {
    "none": "tabloda iş yok", "metadata": "yalnızca katalog değişikliği (anlık)", "rows": "satır işleme",
    "scan": "tam tablo taraması", "index_build": "indeks oluşturma", "rewrite": "tablo yeniden yazımı",
    "unknown": "bilinmiyor",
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
            alt = Text("   ↳ Güvenli alternatif: ", style="bold green")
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
            loc = f" (satır {err.line}, sütun {err.column})" if err.line else ""
            console.print(f"[red]✖ {err.message}{loc}[/red]")
        return
    if not parsed.statements:
        console.print("[yellow]Dosyada SQL ifadesi bulunamadı.[/yellow]")
        return
    header = f"[bold]{source}[/bold]: {len(parsed.statements)} ifade (PostgreSQL {parsed.parser_postgres_version} ayrıştırıcısı)"
    if result.snapshot:
        header += f" · snapshot: {result.snapshot['database']} ({result.snapshot['captured_at'][:19]})"
    header += f" · tahmin: {result.estimate_source or 'yok'}"
    console.print(header)
    if result.notes:
        console.print(_notes_text(result.notes))
    for sa in result.statements:
        console.print(_statement_panel(sa))
    for block in result.transactions:
        end = f"#{block.end_statement}" if block.end_statement else "kapanmıyor"
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold", no_wrap=True)
        grid.add_column()
        grid.add_row("İfadeler", ", ".join(f"#{i}" for i in block.statements) or "—")
        grid.add_row("Tutulan kilitler", "\n".join(f"{l.table}: {l.mode}" for l in block.locks) or "—")
        if block.estimated_seconds is not None:
            grid.add_row("Tahmini süre", f"~{fmt_seconds(block.estimated_seconds)}")
        parts: list[Any] = [grid]
        if block.notes:
            parts.append(_notes_text(block.notes))
        console.print(Panel(Group(*parts), title=f"Transaction #{block.begin_statement} → {end}",
                            title_align="left", border_style="magenta"))
    if result.plan_diffs or result.plan_notes:
        console.print("[bold]Sorgu planları (script öncesi / sonrası, gölgede)[/bold]")
        for diff in result.plan_diffs:
            console.print(_diff_panel(diff, "migration", show_plans=False))
        if result.plan_notes:
            console.print(_notes_text(result.plan_notes))
    if result.risk is not None:
        console.print(Panel(_risk_text(result.risk), title="Genel risk", title_align="left",
                            border_style=_RISK_STYLE[result.risk.level.value]))
    console.print(
        "[dim]Risk skoru yapılan analizlerin kapsamıyla sınırlıdır; analiz edilemeyen noktalar raporda "
        "açıkça belirtilir. Bu çıktı tek başına bir güvenlik onayı değildir.[/dim]"
    )


def render_snapshot_summary(console: Console, snap: Snapshot, path: str) -> None:
    table = Table(title=f"Snapshot: {snap.server.database} (PostgreSQL {snap.server.version})")
    table.add_column("Tablo")
    table.add_column("Tür", justify="center")
    table.add_column("Tahmini satır", justify="right")
    table.add_column("Boyut", justify="right")
    table.add_column("İndeks", justify="right")
    table.add_column("Trigger", justify="right")
    table.add_column("İstatistikli kolon", justify="right")
    for t in snap.tables:
        rows = "bilinmiyor" if t.reltuples < 0 else f"{int(t.reltuples):,}"
        size = "?" if t.size_bytes is None else _human_bytes(t.size_bytes) + ("~" if t.size_is_estimate else "")
        table.add_row(
            t.qualified, t.kind, rows, size, str(len(t.indexes)), str(len(t.triggers)),
            str(len({s.attname for s in t.stats})),
        )
    console.print(table)
    console.print(f"Yabancı anahtar: {len(snap.foreign_keys)}  •  Kaydedildi: [bold]{path}[/bold]")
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

_VERDICT_STYLE = {
    "regression": ("🔴 gerileme", "red"),
    "broken": ("🔴 sorgu bozuluyor", "red"),
    "improvement": ("🟢 iyileşme", "green"),
    "unchanged": ("değişmedi", "dim"),
    "changed": ("🟡 değişti", "yellow"),
    "same": ("🟢 aynı plan", "green"),
    "different": ("🟡 farklı plan", "yellow"),
}
_MODE_TITLE = {
    "migration": "Migration öncesi / sonrası plan karşılaştırması",
    "rewrite": "Sorgu eski / yeni sürüm plan karşılaştırması",
    "verify": "Gölge veritabanı doğrulaması (canlı plan / gölge plan)",
}


def plan_report_json(report, source: str) -> dict[str, Any]:
    data = to_jsonable(report)
    data.update({"tool": "sql-preflight", "tool_version": __version__, "source": source,
                 "regression_count": len(report.regressions)})
    return data


def render_plan_report(console: Console, report, *, show_plans: bool = False) -> None:
    console.print(f"[bold]{_MODE_TITLE[report.mode]}[/bold]")
    if report.shadow:
        s = report.shadow
        console.print(
            f"[dim]Gölge: {s['objects_created']} nesne oluşturuldu, {len(s['objects_failed'])} başarısız, "
            f"{len(s['objects_skipped'])} atlandı; {s['settings_applied']} planlayıcı ayarı uygulandı.[/dim]"
        )
        shadow_notes = [Note(n["code"], n["message"], Severity(n["severity"])) for n in s["notes"]]
        if shadow_notes:
            console.print(_notes_text(shadow_notes))
    if report.migration_steps:
        table = Table(title="Migration adımları (gölgede)", show_lines=False)
        table.add_column("#", justify="right")
        table.add_column("İfade")
        table.add_column("Uygulandı", justify="center")
        table.add_column("Not")
        for step in report.migration_steps:
            table.add_row(str(step.index), step.statement_type, "✔" if step.applied else "—", step.note or "")
        console.print(table)
    for diff in report.diffs:
        console.print(_diff_panel(diff, report.mode, show_plans=show_plans))
    if report.notes:
        console.print(_notes_text(report.notes))
    if report.mode != "verify":
        console.print(f"[bold]Gerileme: {len(report.regressions)} / {len(report.diffs)} sorgu[/bold]")


def _diff_panel(diff, mode: str, *, show_plans: bool) -> Panel:
    from preflight.analyzers.plan_diff import text_plan

    label, color = _VERDICT_STYLE.get(diff.verdict, (diff.verdict, ""))
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column()
    if diff.before_cost is not None and diff.after_cost is not None:
        ratio = f"  (×{diff.cost_ratio:.2f})" if diff.cost_ratio else ""
        grid.add_row("Maliyet", f"{diff.before_cost:,.0f} → {diff.after_cost:,.0f}{ratio}")
        grid.add_row("Satır tahmini", f"{diff.before_rows:,.0f} → {diff.after_rows:,.0f}")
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
        names = ("canlı", "gölge") if mode == "verify" else ("önce", "sonra")
        for name, plan in zip(names, (diff.before_plan, diff.after_plan)):
            if plan:
                parts.append(Text(f"{name}:\n" + "\n".join("  " + l for l in text_plan(plan)), style="dim"))
    return Panel(Group(*parts), title=f"{diff.label}  ·  {label}", title_align="left", border_style=color or "blue")
