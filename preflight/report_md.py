"""Markdown report for pull request comments and GitHub job summaries.

SQL, table names and messages come from the pull request and are untrusted. They are
neutralised before they reach the comment: ``@`` is broken so nobody gets mentioned,
HTML is escaped, table cells cannot break the table, and code fences cannot be closed
from inside a SQL snippet.
"""

from __future__ import annotations

from preflight.i18n import msg, count

import datetime as dt

from preflight import __version__
from preflight.ci import CiReport
from preflight.common import Severity
from preflight.scoring import RiskLevel

COMMENT_MARKER = "<!-- sql-preflight-report -->"
MAX_COMMENT_CHARS = 60_000   # GitHub's limit is 65,536
_ZWSP = "​"

def _FAIL_ON_TEXT() -> dict:
    # a function, not a constant: messages follow the current language
    return {"red": "🔴", "yellow": msg("🟡 ve üzeri", "🟡 and above"), "never": msg("hiçbir zaman", "never")}
def _VERDICT() -> dict:
    # a function, not a constant: messages follow the current language
    return {"regression": msg("🔴 gerileme", "🔴 regression"), "broken": msg("🔴 bozuluyor", "🔴 breaks"), "improvement": msg("🟢 iyileşme", "🟢 improved"),
            "unchanged": msg("değişmedi", "unchanged"), "changed": msg("🟡 değişti", "🟡 changed")}
def _SOURCE() -> dict:
    # a function, not a constant: messages follow the current language
    return {"shadow": msg("gölge veritabanı", "shadow database"), "explain": msg("canlı EXPLAIN (salt-okunur)", "production EXPLAIN (read-only)"), None: msg("yok", "none")}


def text(value: object) -> str:
    """Escape free text for markdown/HTML and break @mentions."""
    s = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace("@", "@" + _ZWSP)


def cell(value: object, limit: int = 160) -> str:
    s = " ".join(text(value).split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def code_block(sql: str, lang: str = "sql") -> str:
    safe = sql.replace("```", "`" + _ZWSP + "``")
    return f"```{lang}\n{safe}\n```"


def _age(captured_at: str) -> str:
    try:
        delta = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(captured_at)
    except ValueError:
        return "?"
    hours = delta.total_seconds() / 3600
    return msg(f"{hours:.0f} saat önce", f"{hours:.0f} hours ago") if hours < 48 else msg(f"{hours / 24:.0f} gün önce", f"{hours / 24:.0f} days ago")


def render(report: CiReport, *, run_url: str | None = None) -> str:
    level = report.risk.level
    lines = [COMMENT_MARKER, f"## {level.emoji} SQL PreFlight: {level.label}", ""]

    meta = [msg(f"**{len(report.files)} dosya, {report.statement_count} ifade**", f"**{count(len(report.files), "file")}, {count(report.statement_count, "statement")}**")]
    if report.snapshot:
        meta.append(f"snapshot `{cell(report.snapshot['database'])}` ({_age(report.snapshot['captured_at'])})")
    meta.append(msg(f"tahmin: {_SOURCE().get(report.estimate_source, report.estimate_source)}", f"estimates: {_SOURCE().get(report.estimate_source, report.estimate_source)}"))
    meta.append(msg(f"başarısız olma eşiği: {_FAIL_ON_TEXT()[report.fail_on]}", f"fails at: {_FAIL_ON_TEXT()[report.fail_on]}"))
    lines.append(" · ".join(meta))
    if report.failed:
        lines.append("")
        lines.append(msg(f"> ❌ Risk seviyesi eşiği aştığı için bu kontrol **başarısız**. Riskler kabul edilecekse "
                     "ifadenin önüne `-- preflight-ignore: KOD -- gerekçe` yorumu ekleyin.", f"> ❌ This check **failed** because the risk level exceeds the threshold. To accept a risk, put a "
"`-- preflight-ignore: CODE -- reason` comment in front of the statement."))
    lines.append("")

    # -- summary table: only statements that need attention
    rows = []
    for f in report.files:
        if f.error:
            rows.append(f"| 🔴 | `{cell(f.path)}` | — | {cell(f.error)} |")
            continue
        for sa in f.analysis.statements:
            if sa.risk is None or sa.risk.level is RiskLevel.GREEN:
                continue
            first = sa.risk.reasons[0].message if sa.risk.reasons else ""
            rows.append(f"| {sa.risk.level.emoji} | `{cell(f.path)}:{sa.statement.line}` | "
                        f"{cell(sa.statement.statement_type)} | {cell(first)} |")
    if rows:
        lines += [msg("| | Konum | İfade | Öne çıkan bulgu |", "| | Location | Statement | Key finding |"), "|---|---|---|---|", *rows, ""]
    elif report.files:
        lines += [msg("Dikkat gerektiren ifade bulunmadı.", "No statement needs attention."), ""]

    # -- plan comparison
    if report.plan_diffs:
        lines += [msg("### Kritik sorguların planları (migration öncesi → sonrası)", "### Plans of critical queries (before → after the migration)"), "",
                  msg("| | Sorgu | Maliyet | Değişim |", "| | Query | Cost | Change |"), "|---|---|---|---|"]
        for d in report.plan_diffs:
            cost = (f"{d.before_cost:,.0f} → {d.after_cost:,.0f}" if d.before_cost is not None and d.after_cost is not None
                    else "—")
            change = next((c.message for c in d.changes if c.impact == "regression"),
                          d.changes[0].message if d.changes else "")
            lines.append(f"| {_VERDICT().get(d.verdict, d.verdict)} | {cell(d.label, 80)} | {cost} | {cell(change)} |")
        lines.append("")

    # -- overall reasons
    if report.risk.reasons and level is not RiskLevel.GREEN:
        lines += [msg("### Gerekçeler", "### Reasons"), ""]
        for r in report.risk.reasons:
            lines.append(f"- {r.level.emoji} {text(r.message)}")
        lines.append("")
    elif level is RiskLevel.GREEN:
        lines += [f"{text(report.risk.reasons[0].message) if report.risk.reasons else ''}", ""]

    if report.risk.accepted:
        lines += [msg("### Kabul edilen riskler", "### Accepted risks"), ""]
        for a in report.risk.accepted:
            where = msg("satır içi yorum", "inline comment") if a.origin == "inline" else msg("yapılandırma", "configuration")
            lines.append(msg(f"- {a.level.emoji} ~~{text(a.message)}~~ — **gerekçe ({where}):** {text(a.reason)}", f"- {a.level.emoji} ~~{text(a.message)}~~ — **reason ({where}):** {text(a.reason)}"))
        lines.append("")

    # -- per statement details
    details = []
    for f in report.files:
        if f.analysis is None:
            continue
        for sa in f.analysis.statements:
            if sa.risk is None or sa.risk.level is RiskLevel.GREEN:
                continue
            details.append(_statement_details(f.path, sa))
    if details:
        details.insert(0, msg("### Ayrıntılar", "### Details") + "\n")

    tail: list[str] = []
    limits = [n for n in report.notes + report.plan_notes if n.severity is not Severity.INFO]
    if limits:
        tail += [msg("### Analiz notları", "### Analysis notes"), ""]
        tail += [f"- ⚠️ {text(n.message)}" for n in limits]
        tail.append("")

    footer = f"<sub>sql-preflight {__version__} · PostgreSQL 18"
    if run_url:
        footer += msg(f" · [tam rapor (JSON)]({run_url})", f" · [full report (JSON)]({run_url})")
    footer += msg(" · Risk skoru yapılan analizlerin kapsamıyla sınırlıdır; tek başına güvenlik onayı değildir.</sub>", " · The risk score is limited to the scope of the analyses performed; on its own it is not a safety approval.</sub>")
    return _assemble(lines, details, tail, footer)


def _statement_details(path: str, sa) -> str:
    stmt = sa.statement
    parts = [msg(f"<details><summary>{sa.risk.level.emoji} <code>{text(path)}</code> satır {stmt.line} — "
             f"{text(stmt.statement_type)}</summary>", f"<details><summary>{sa.risk.level.emoji} <code>{text(path)}</code> line {stmt.line} — "
f"{text(stmt.statement_type)}</summary>"), "", code_block(stmt.sql), ""]
    for r in sa.risk.reasons:
        parts.append(f"- {r.level.emoji} {text(r.message)}")
    parts.append("")
    if sa.impact is not None:
        for m in sa.impact.modifications:
            if m.estimate.rows is not None:
                parts.append(msg(f"- Etkilenecek satır: **~{m.estimate.rows:,.0f}** ({text(m.table)}, güven: {m.estimate.confidence})", f"- Rows affected: **~{m.estimate.rows:,.0f}** ({text(m.table)}, confidence: {m.estimate.confidence})"))
    if sa.locks is not None and sa.locks.tables:
        locks = ", ".join(f"{text(l.table)}: {l.mode}" for l in [l for l in sa.locks.tables if not l.may_be_pruned][:4])
        parts.append(msg(f"- Kilitler: {locks}", f"- Locks: {locks}"))
    if sa.migration is not None:
        source = msg("gölgede ölçüldü", "measured in the shadow") if sa.migration.work_source == "shadow" else msg("kurallarla tahmin", "estimated by rules")
        parts.append(msg(f"- Yapılan iş: {sa.migration.work} ({source})", f"- Work done: {sa.migration.work} ({source})"))
        for f in sa.migration.findings:
            if f.alternative is None:
                continue
            parts += ["", msg(f"**Güvenli alternatif — {text(f.alternative.title)}**", f"**Safe alternative — {text(f.alternative.title)}**")]
            if f.alternative.steps:
                parts += ["", code_block("\n".join(f.alternative.steps))]
            parts += ["", text(f.alternative.explanation)]
    parts += ["", "</details>", ""]
    return "\n".join(parts)


def _assemble(head: list[str], details: list[str], tail: list[str], footer: str) -> str:
    """The comment, shortened to GitHub's limit by whole parts, never inside one: the summary
    (``head``, which has no code blocks), then as many per-statement ``details`` blocks as fit,
    then the analysis notes (``tail``). Cutting by searching the text for <details> could land
    inside a SQL code block that contains that string."""
    body = "\n".join(head + details + tail + ["---", footer])
    if len(body) <= MAX_COMMENT_CHARS:
        return body
    note = msg("\n\n> ✂️ Rapor GitHub yorum sınırı nedeniyle kısaltıldı; tamamı JSON çıktısında.\n\n---\n",
               "\n\n> ✂️ The report was shortened because of GitHub's comment size limit; the full report is in "
               "the JSON output.\n\n---\n")
    budget = MAX_COMMENT_CHARS - len(footer) - len(note)
    out = "\n".join(head)
    if len(out) > budget:
        # the summary alone is too long: cut it at a line (it has no code blocks to break)
        out = out[:budget]
        return out[:max(out.rfind("\n"), 0)] + note + footer
    rest = "\n".join(tail)
    if rest and len(out) + 1 + len(rest) > budget:
        rest = ""
    room = budget - (len(rest) + 1 if rest else 0)
    for part in details:
        if len(out) + 1 + len(part) > room:
            break
        out += "\n" + part
    if rest:
        out += "\n" + rest
    return out + note + footer
