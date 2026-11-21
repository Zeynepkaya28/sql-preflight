"""Markdown report for pull request comments and GitHub job summaries.

SQL, table names and messages come from the pull request and are untrusted. They are
neutralised before they reach the comment: ``@`` is broken so nobody gets mentioned,
HTML is escaped, table cells cannot break the table, and code fences cannot be closed
from inside a SQL snippet.
"""

from __future__ import annotations

import datetime as dt

from preflight import __version__
from preflight.ci import CiReport
from preflight.common import Severity
from preflight.scoring import RiskLevel

COMMENT_MARKER = "<!-- sql-preflight-report -->"
MAX_COMMENT_CHARS = 60_000   # GitHub's limit is 65,536
_ZWSP = "​"

_FAIL_ON_TEXT = {"red": "🔴", "yellow": "🟡 ve üzeri", "never": "hiçbir zaman"}
_VERDICT = {"regression": "🔴 gerileme", "broken": "🔴 bozuluyor", "improvement": "🟢 iyileşme",
            "unchanged": "değişmedi", "changed": "🟡 değişti"}
_SOURCE = {"shadow": "gölge veritabanı", "explain": "canlı EXPLAIN (salt-okunur)", None: "yok"}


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
    return f"{hours:.0f} saat önce" if hours < 48 else f"{hours / 24:.0f} gün önce"


def render(report: CiReport, *, run_url: str | None = None) -> str:
    level = report.risk.level
    lines = [COMMENT_MARKER, f"## {level.emoji} SQL PreFlight: {level.label}", ""]

    meta = [f"**{len(report.files)} dosya, {report.statement_count} ifade**"]
    if report.snapshot:
        meta.append(f"snapshot `{cell(report.snapshot['database'])}` ({_age(report.snapshot['captured_at'])})")
    meta.append(f"tahmin: {_SOURCE.get(report.estimate_source, report.estimate_source)}")
    meta.append(f"başarısız olma eşiği: {_FAIL_ON_TEXT[report.fail_on]}")
    lines.append(" · ".join(meta))
    if report.failed:
        lines.append("")
        lines.append(f"> ❌ Risk seviyesi eşiği aştığı için bu kontrol **başarısız**. Riskler kabul edilecekse "
                     "ifadenin önüne `-- preflight-ignore: KOD -- gerekçe` yorumu ekleyin.")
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
        lines += ["| | Konum | İfade | Öne çıkan bulgu |", "|---|---|---|---|", *rows, ""]
    elif report.files:
        lines += ["Dikkat gerektiren ifade bulunmadı.", ""]

    # -- plan comparison
    if report.plan_diffs:
        lines += ["### Kritik sorguların planları (migration öncesi → sonrası)", "",
                  "| | Sorgu | Maliyet | Değişim |", "|---|---|---|---|"]
        for d in report.plan_diffs:
            cost = (f"{d.before_cost:,.0f} → {d.after_cost:,.0f}" if d.before_cost is not None and d.after_cost is not None
                    else "—")
            change = next((c.message for c in d.changes if c.impact == "regression"),
                          d.changes[0].message if d.changes else "")
            lines.append(f"| {_VERDICT.get(d.verdict, d.verdict)} | {cell(d.label, 80)} | {cost} | {cell(change)} |")
        lines.append("")

    # -- overall reasons
    if report.risk.reasons and level is not RiskLevel.GREEN:
        lines += ["### Gerekçeler", ""]
        for r in report.risk.reasons:
            lines.append(f"- {r.level.emoji} {text(r.message)}")
        lines.append("")
    elif level is RiskLevel.GREEN:
        lines += [f"{text(report.risk.reasons[0].message) if report.risk.reasons else ''}", ""]

    if report.risk.accepted:
        lines += ["### Kabul edilen riskler", ""]
        for a in report.risk.accepted:
            where = "satır içi yorum" if a.origin == "inline" else "yapılandırma"
            lines.append(f"- {a.level.emoji} ~~{text(a.message)}~~ — **gerekçe ({where}):** {text(a.reason)}")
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
        lines += ["### Ayrıntılar", "", *details]

    limits = [n for n in report.notes + report.plan_notes if n.severity is not Severity.INFO]
    if limits:
        lines += ["### Analiz notları", ""]
        lines += [f"- ⚠️ {text(n.message)}" for n in limits]
        lines.append("")

    footer = f"<sub>sql-preflight {__version__} · PostgreSQL 18"
    if run_url:
        footer += f" · [tam rapor (JSON)]({run_url})"
    footer += " · Risk skoru yapılan analizlerin kapsamıyla sınırlıdır; tek başına güvenlik onayı değildir.</sub>"
    body = "\n".join(lines + ["---", footer])
    return _truncate(body, footer)


def _statement_details(path: str, sa) -> str:
    stmt = sa.statement
    parts = [f"<details><summary>{sa.risk.level.emoji} <code>{text(path)}</code> satır {stmt.line} — "
             f"{text(stmt.statement_type)}</summary>", "", code_block(stmt.sql), ""]
    for r in sa.risk.reasons:
        parts.append(f"- {r.level.emoji} {text(r.message)}")
    parts.append("")
    if sa.impact is not None:
        for m in sa.impact.modifications:
            if m.estimate.rows is not None:
                parts.append(f"- Etkilenecek satır: **~{m.estimate.rows:,.0f}** ({text(m.table)}, güven: {m.estimate.confidence})")
    if sa.locks is not None and sa.locks.tables:
        locks = ", ".join(f"{text(l.table)}: {l.mode}" for l in sa.locks.tables[:4])
        parts.append(f"- Kilitler: {locks}")
    if sa.migration is not None:
        source = "gölgede ölçüldü" if sa.migration.work_source == "shadow" else "kurallarla tahmin"
        parts.append(f"- Yapılan iş: {sa.migration.work} ({source})")
        for f in sa.migration.findings:
            if f.alternative is None:
                continue
            parts += ["", f"**Güvenli alternatif — {text(f.alternative.title)}**"]
            if f.alternative.steps:
                parts += ["", code_block("\n".join(f.alternative.steps))]
            parts += ["", text(f.alternative.explanation)]
    parts += ["", "</details>", ""]
    return "\n".join(parts)


def _truncate(body: str, footer: str) -> str:
    if len(body) <= MAX_COMMENT_CHARS:
        return body
    cut = body[: MAX_COMMENT_CHARS - len(footer) - 200]
    if "<details>" in cut[cut.rfind("</details>"):]:
        cut = cut[: cut.rfind("<details>")]
    return cut + "\n\n> ✂️ Rapor GitHub yorum sınırı nedeniyle kısaltıldı; tamamı JSON çıktısında.\n\n---\n" + footer
