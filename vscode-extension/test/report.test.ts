// Unit tests for the editor-independent parts of the extension (node:test).
// Fixtures are real CLI reports produced by tests/test_vscode_contract.py.

import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { beforeEach, test } from "node:test";

import { CliNotFoundError, DSN_ENV, checkArgs, describeExit, rollbackArgs, runCli } from "../src/cli";
import {
  ReportFormatError, alternativeText, detailsHtml, escapeHtml, locateStatement, parseReport, toView,
} from "../src/report";
import { setLanguage } from "../src/i18n";

beforeEach(() => setLanguage("tr"));   // the fixtures are Turkish reports

const fixtures = path.join(__dirname, "..", "..", "test", "fixtures");
const report = fs.readFileSync(path.join(fixtures, "report.json"), "utf8");
const syntax = fs.readFileSync(path.join(fixtures, "report_syntax_error.json"), "utf8");

test("rejects non-JSON and old report versions", () => {
  assert.throws(() => parseReport("✖ Snapshot okunamadı"), ReportFormatError);
  assert.throws(() => parseReport(JSON.stringify({ report_version: 2 })), /CLI'yi güncelleyin/);
});

test("maps statements to lines, levels and CodeLens titles", () => {
  const view = toView(parseReport(report));
  assert.equal(view.statements.length, 7);
  const alter = view.statements.find((s) => s.type === "ALTER TABLE")!;
  assert.equal(alter.line, 2);                      // 1-based line 3 in the file
  assert.equal(alter.level, "yellow");
  assert.match(alter.lensTitle, /🟡 Dikkat/);
  assert.match(alter.lensTitle, /ACCESS EXCLUSIVE/);
  assert.match(alter.lensTitle, /güvenli alternatif/);
  assert.ok(alter.alternatives.some((a) => a.steps.some((s) => s.includes("NOT VALID"))));
  assert.match(view.summary, /🟡 Dikkat — 7 ifade/);
});

test("green statements get no diagnostic, yellow ones a warning", () => {
  const view = toView(parseReport(report));
  const lines = view.diagnostics.map((d) => d.statementIndex);
  assert.ok(!lines.includes(1));                    // accepted risk -> green
  const alter = view.diagnostics.find((d) => d.statementIndex === 3)!;
  assert.equal(alter.severity, "warning");
  assert.equal(alter.code, "SAFE_ALTERNATIVE");
});

test("accepted risks keep their reason", () => {
  const index = toView(parseReport(report)).statements.find((s) => s.index === 1)!;
  assert.equal(index.level, "green");
  assert.equal(index.accepted[0].reason, "tablo yeni, boş");
});

test("notes from parser, impact and lock analysis are shown together", () => {
  const del = toView(parseReport(report)).statements.find((s) => s.index === 7)!;
  assert.ok(del.notes.some((n) => n.code === "NO_WHERE_CLAUSE"));
});

test("syntax errors become error diagnostics; selections shift lines", () => {
  const view = toView(parseReport(syntax), 10);
  assert.equal(view.diagnostics.length, 1);
  assert.equal(view.diagnostics[0].severity, "error");
  assert.equal(view.diagnostics[0].line, 11);       // line 2 of the selection starting at line 10
  assert.equal(view.diagnostics[0].code, "SYNTAX_ERROR");
});

test("statement text is located even when it shares a line", () => {
  const line = "BEGIN; ALTER TABLE shop.orders ADD CONSTRAINT total_pos CHECK (total >= 0); COMMIT;";
  const sql = "ALTER TABLE shop.orders ADD CONSTRAINT total_pos CHECK (total >= 0)";
  const loc = locateStatement(line, sql)!;
  assert.equal(line.slice(loc.start, loc.end), sql + ";");
  assert.equal(locateStatement("SELECT 1; SELECT 1;", "SELECT 1"), null);   // ambiguous
  assert.equal(locateStatement("SELECT 2;", "SELECT 1"), null);
});

test("alternative text ends every step with a semicolon exactly once", () => {
  const text = alternativeText({ title: "t", explanation: "", code: "X",
    steps: ["ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0) NOT VALID;", "ALTER TABLE t VALIDATE CONSTRAINT c",
      "UPDATE t SET a = 1;  -- küçük partiler halinde"] });
  assert.deepEqual(text.split("\n"), [
    "ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0) NOT VALID;",
    "ALTER TABLE t VALIDATE CONSTRAINT c;",
    "UPDATE t SET a = 1;  -- küçük partiler halinde",
  ]);
});

test("details panel escapes everything coming from SQL", () => {
  const st = toView(parseReport(report)).statements[2];
  const html = detailsHtml({ ...st, sql: "SELECT '<script>alert(1)</script>'" });
  assert.ok(!html.includes("<script>"));
  assert.ok(html.includes("&lt;script&gt;"));
  assert.ok(html.includes("Content-Security-Policy"));
  assert.equal(escapeHtml(`"'&`), "&quot;&#39;&amp;");
});

const base = { cliPath: "preflight", snapshot: "/w/snap.json", estimateSource: "none" as const, searchPath: "", maxRollbackRows: 500 };

test("CLI arguments never contain the connection string", () => {
  assert.deepEqual(checkArgs("f.sql", base, true), ["check", "f.sql", "--json", "--snapshot", "/w/snap.json"]);
  const live = checkArgs("f.sql", { ...base, estimateSource: "live" }, true);
  assert.ok(live.includes("--dsn-env") && live.includes(DSN_ENV));
  const shadow = checkArgs("f.sql", { ...base, estimateSource: "shadow", searchPath: "app" }, false);
  assert.ok(shadow.includes("--shadow") && !shadow.includes("--dsn-env"));
  assert.deepEqual(shadow.slice(-2), ["--search-path", "app"]);
  const rb = rollbackArgs("f.sql", "/out", base);
  assert.ok(rb.includes("--yes") && rb.includes("--dsn-env") && rb.includes("500"));
});

test("runCli passes the DSN through the environment only", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pf-ext-"));
  const fake = path.join(dir, "fake.js");
  fs.writeFileSync(fake, `process.stdout.write(JSON.stringify({argv: process.argv.slice(2), dsn: process.env.${DSN_ENV}}));
process.exit(Number(process.argv[2] === "fail") * 3);`);
  const ok = await runCli(process.execPath, [fake, "check", "x.sql"], { dsn: "postgresql://u:secret@h/db" });
  const out = JSON.parse(ok.stdout);
  assert.equal(ok.code, 0);
  assert.deepEqual(out.argv, ["check", "x.sql"]);
  assert.equal(out.dsn, "postgresql://u:secret@h/db");
  const failed = await runCli(process.execPath, [fake, "fail"]);
  assert.equal(failed.code, 3);
  assert.match(describeExit(failed)!, /bağlantı hatası/);
  await assert.rejects(runCli(path.join(dir, "does-not-exist"), []), CliNotFoundError);
  fs.rmSync(dir, { recursive: true, force: true });
});

test("everything the extension itself says is English unless the editor is Turkish", () => {
  // Only the extension's own words: the report's texts (Turkish in the fixture) are blanked.
  const data = JSON.parse(report, (key, value) =>
    ["message", "reason", "title", "explanation", "sql"].includes(key) && typeof value === "string" ? "x" : value);
  for (const tag of ["en", "de", "pt-br", "trv"]) {
    setLanguage(tag);
    const view = toView(parseReport(JSON.stringify(data)));
    const shown = [view.summary, ...view.statements.flatMap((s) => [s.lensTitle, s.message, ...s.details,
      detailsHtml({ ...s, alternatives: s.alternatives.map((a) => ({ ...a, steps: [] })) })])].join("\n");
    assert.match(shown, /🟡 Caution — 7 statements/);
    assert.match(shown, /safe alternative/);
    assert.match(shown, /<html lang="en">/);
    assert.doesNotMatch(shown, /[çğışöüÇĞİŞÖÜ]|satır|ifade|Notlar|Kilit/);
  }
  assert.throws(() => parseReport("not json"), /The CLI output is not JSON/);
  assert.match(describeExit({ code: 3, stdout: "", stderr: "x" })!, /^Database connection error: x$/);
  setLanguage("tr-TR");
  assert.match(toView(parseReport(report)).summary, /🟡 Dikkat — 7 ifade/);
});

test("the CLI gets the editor's language as a default, not as an override", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "pf-ext-"));
  const fake = path.join(dir, "fake.js");
  fs.writeFileSync(fake, "process.stdout.write(JSON.stringify([process.env.PREFLIGHT_DEFAULT_LANG, process.env.PREFLIGHT_LANG ?? null]));");
  const saved = process.env.PREFLIGHT_LANG;
  delete process.env.PREFLIGHT_LANG;
  try {
    setLanguage("en");
    assert.deepEqual(JSON.parse((await runCli(process.execPath, [fake])).stdout), ["en", null]);
    setLanguage("tr");
    assert.deepEqual(JSON.parse((await runCli(process.execPath, [fake])).stdout), ["tr", null]);
  } finally {
    if (saved !== undefined) process.env.PREFLIGHT_LANG = saved;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
