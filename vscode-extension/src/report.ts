// Pure mapping from the CLI's JSON report (`preflight check --json`) to what the editor
// shows. No VS Code imports here, so it is unit-tested with node:test.
//
// The fields read from the report are listed in contract.json; a Python test checks that
// the CLI really produces them (tests/test_vscode_contract.py).

import contract from "./contract.json";
import { language, msg } from "./i18n";

export type Level = "green" | "yellow" | "red";

export interface Alternative {
  title: string;
  steps: string[];
  explanation: string;
  code: string;
}

export interface StatementView {
  index: number;
  /** 0-based first and last line of the statement in the document */
  line: number;
  endLine: number;
  sql: string;
  type: string;
  level: Level;
  lensTitle: string;
  message: string;
  reasons: { level: Level; message: string }[];
  accepted: { message: string; reason: string }[];
  alternatives: Alternative[];
  notes: { severity: string; message: string; code: string }[];
  details: string[];
}

export interface DiagnosticView {
  line: number;
  endLine: number;
  column: number;
  severity: "error" | "warning";
  message: string;
  code: string;
  statementIndex: number | null;
}

export interface ReportView {
  level: Level;
  summary: string;
  statements: StatementView[];
  diagnostics: DiagnosticView[];
}

export class ReportFormatError extends Error {}

const LEVEL_EMOJI: Record<Level, string> = { green: "🟢", yellow: "🟡", red: "🔴" };

export function levelLabel(level: Level): string {
  const label = {
    green: msg("Düşük risk", "Low risk"), yellow: msg("Dikkat", "Caution"), red: msg("Yüksek risk", "High risk"),
  }[level];
  return `${LEVEL_EMOJI[level]} ${label}`;
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Json = any;

export function parseReport(text: string): Json {
  let data: Json;
  try {
    data = JSON.parse(text);
  } catch (err) {
    throw new ReportFormatError(msg(
      `CLI çıktısı JSON değil: ${(err as Error).message}`, `The CLI output is not JSON: ${(err as Error).message}`));
  }
  if (typeof data?.report_version !== "number" || data.report_version < contract.minReportVersion) {
    throw new ReportFormatError(msg(
      `Desteklenmeyen rapor sürümü (${data?.report_version}); CLI'yi güncelleyin (en az ${contract.minReportVersion}).`,
      `Unsupported report version (${data?.report_version}); update the CLI (at least ${contract.minReportVersion}).`,
    ));
  }
  return data;
}

function rows(value: number | null | undefined): string {
  if (value === null || value === undefined) return "?";
  return "~" + Math.round(value).toLocaleString(language() === "tr" ? "tr-TR" : "en-US");
}

function seconds(value: number | null | undefined): string | null {
  if (value === null || value === undefined) return null;
  if (value === 0) return msg("anlık", "instant");
  if (value < 1) return msg("<1 sn", "<1 s");
  if (value < 120) return `~${Math.round(value)} ${msg("sn", "s")}`;
  return `~${Math.round(value / 60)} ${msg("dk", "min")}`;
}

export function lensTitle(st: Json): string {
  const level: Level = st.risk?.level ?? "green";
  const parts = [levelLabel(level)];
  for (const m of st.impact?.modifications ?? []) {
    parts.push(`${rows(m.estimate?.rows)} ${msg("satır", "rows")}`);
  }
  if (st.locks?.strongest) {
    const dur = seconds(st.locks?.duration?.seconds);
    parts.push(dur ? `${st.locks.strongest} (${dur})` : st.locks.strongest);
  }
  const alternatives = (st.migration?.findings ?? []).filter((f: Json) => f.alternative?.steps?.length).length;
  if (alternatives) parts.push(msg(`${alternatives} güvenli alternatif`,
    `${alternatives} safe alternative${alternatives === 1 ? "" : "s"}`));
  return parts.join(" · ");
}

function statementView(st: Json, lineOffset: number): StatementView {
  const level: Level = st.risk?.level ?? "green";
  const line = Math.max(0, st.line - 1 + lineOffset);
  const endLine = line + (String(st.sql).match(/\n/g)?.length ?? 0);
  const reasons = (st.risk?.reasons ?? [])
    .filter((r: Json) => r.level !== "green")
    .map((r: Json) => ({ level: r.level as Level, message: String(r.message) }));
  const alternatives: Alternative[] = (st.migration?.findings ?? [])
    .filter((f: Json) => f.alternative)
    .map((f: Json) => ({
      title: String(f.alternative.title),
      steps: (f.alternative.steps ?? []).map(String),
      explanation: String(f.alternative.explanation ?? ""),
      code: String(f.code),
    }));
  const details: string[] = [];
  for (const m of st.impact?.modifications ?? []) {
    details.push(msg(`Etkilenecek satır: ${rows(m.estimate?.rows)} (${m.table}, güven: ${m.estimate?.confidence})`,
      `Affected rows: ${rows(m.estimate?.rows)} (${m.table}, confidence: ${m.estimate?.confidence})`));
  }
  for (const l of (st.locks?.tables ?? []).slice(0, 5)) details.push(`${msg("Kilit", "Lock")}: ${l.table} — ${l.mode}`);
  if (st.migration) {
    const src = st.migration.work_source === "shadow" 
      ? msg("gölgede ölçüldü", "measured in the shadow") : msg("kurallarla tahmin", "estimated with rules");
    details.push(`${msg("Yapılan iş", "Work done")}: ${st.migration.work} (${src})`);
  }
  return {
    index: st.index,
    line,
    endLine,
    sql: String(st.sql),
    type: String(st.statement_type),
    level,
    lensTitle: lensTitle(st),
    message: reasons.length
      ? `${levelLabel(level)}: ${reasons.map((r: { message: string }) => r.message).join(" • ")}`
      : levelLabel(level),
    reasons,
    accepted: (st.risk?.accepted ?? []).map((a: Json) => ({ message: String(a.message), reason: String(a.reason) })),
    alternatives,
    notes: [...(st.notes ?? []), ...(st.impact?.notes ?? []), ...(st.locks?.notes ?? [])]
      .filter((n: Json, i: number, all: Json[]) => all.findIndex((m: Json) => m.code === n.code && m.message === n.message) === i)
      .map((n: Json) => ({ severity: String(n.severity), message: String(n.message), code: String(n.code) })),
    details,
  };
}

/** Build everything the editor shows. ``lineOffset`` shifts lines when a selection was analyzed. */
export function toView(data: Json, lineOffset = 0): ReportView {
  const statements: StatementView[] = (data.statements ?? []).map((st: Json) => statementView(st, lineOffset));
  const diagnostics: DiagnosticView[] = [];
  for (const err of data.errors ?? []) {
    const line = Math.max(0, (err.line ?? 1) - 1 + lineOffset);
    diagnostics.push({
      line, endLine: line, column: Math.max(0, (err.column ?? 1) - 1),
      severity: "error", message: String(err.message), code: "SYNTAX_ERROR", statementIndex: null,
    });
  }
  for (const st of statements) {
    if (st.level === "green") continue;
    diagnostics.push({
      line: st.line, endLine: st.endLine, column: 0,
      severity: st.level === "red" ? "error" : "warning",
      message: st.message,
      code: st.alternatives.some((a) => a.steps.length) ? "SAFE_ALTERNATIVE" : (data.statements.find(
        (s: Json) => s.index === st.index)?.risk?.reasons?.[0]?.code ?? "RISK"),
      statementIndex: st.index,
    });
  }
  const level: Level = data.risk?.level ?? "green";
  const counts = statements.reduce((acc, s) => ({ ...acc, [s.level]: (acc[s.level] ?? 0) + 1 }), {} as Record<string, number>);
  const summary = `${levelLabel(level)} — ${statements.length} ${msg("ifade", statements.length === 1 ? "statement" : "statements")}` +
    (counts.red ? `, ${counts.red} 🔴` : "") + (counts.yellow ? `, ${counts.yellow} 🟡` : "");
  return { level, summary, statements, diagnostics };
}

/**
 * Where to put a safe alternative: the exact statement text inside the given lines
 * (statements can share a line, e.g. "BEGIN; ALTER ...;"). Returns character offsets
 * relative to ``text`` or null when the statement cannot be located unambiguously.
 */
export function locateStatement(text: string, sql: string): { start: number; end: number } | null {
  const start = text.indexOf(sql);
  if (start < 0 || text.indexOf(sql, start + 1) >= 0) return null;
  let end = start + sql.length;
  const rest = text.slice(end);
  const semi = rest.match(/^\s*;/);
  if (semi) end += semi[0].length;
  return { start, end };
}

/** Replacement text for a statement: the alternative's steps, one per line. */
export function alternativeText(alt: Alternative): string {
  return alt.steps.map((s) => (/;\s*(--.*)?$/.test(s) ? s : `${s};`)).join("\n");
}

const HTML_ESCAPES: Record<string, string> = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

export function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}

/** Details panel (webview) HTML. Everything from the report is escaped; no scripts. */
export function detailsHtml(st: StatementView): string {
  const reasons = st.reasons.map((r) => `<li>${LEVEL_EMOJI[r.level]} ${escapeHtml(r.message)}</li>`).join("");
  const accepted = st.accepted
    .map((a) => `<li><s>${escapeHtml(a.message)}</s> — <b>${msg("gerekçe", "reason")}:</b> ${escapeHtml(a.reason)}</li>`).join("");
  const alts = st.alternatives.map((a) => `
      <h3>${msg("Güvenli alternatif", "Safe alternative")} — ${escapeHtml(a.title)}</h3>
      ${a.steps.length ? `<pre>${escapeHtml(a.steps.join("\n"))}</pre>` : ""}
      <p>${escapeHtml(a.explanation)}</p>`).join("");
  const notes = st.notes.map((n) => `<li>${escapeHtml(n.message)} <code>${escapeHtml(n.code)}</code></li>`).join("");
  return `<!DOCTYPE html>
<html lang="${language()}"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';">
<style>body{font-family:var(--vscode-font-family);padding:0 1rem}pre{background:var(--vscode-textCodeBlock-background);padding:.5rem;white-space:pre-wrap}</style>
</head><body>
<h2>${escapeHtml(levelLabel(st.level))} — #${st.index} ${escapeHtml(st.type)}</h2>
<pre>${escapeHtml(st.sql)}</pre>
${reasons ? `<h3>${msg("Gerekçeler", "Reasons")}</h3><ul>${reasons}</ul>` : ""}
${st.details.length ? `<ul>${st.details.map((d) => `<li>${escapeHtml(d)}</li>`).join("")}</ul>` : ""}
${accepted ? `<h3>${msg("Kabul edilen riskler", "Accepted risks")}</h3><ul>${accepted}</ul>` : ""}
${alts}
${notes ? `<h3>${msg("Notlar", "Notes")}</h3><ul>${notes}</ul>` : ""}
<p><small>${msg("Risk skoru yapılan analizlerin kapsamıyla sınırlıdır; tek başına güvenlik onayı değildir.",
    "The risk score is limited to the scope of the analyses performed; on its own it is not a safety approval.")}</small></p>
</body></html>`;
}
