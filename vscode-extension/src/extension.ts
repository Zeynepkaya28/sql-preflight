// VS Code integration for SQL PreFlight. All analysis is done by the `preflight` CLI;
// this file only runs it and shows the result (diagnostics, CodeLens, quick fixes,
// a details panel, a status bar item) and generates rollback scripts on request.

import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import * as vscode from "vscode";

import { CliNotFoundError, Settings, checkArgs, describeExit, rollbackArgs, runCli } from "./cli";
import { msg, setLanguage } from "./i18n";
import {
  ReportFormatError, ReportView, StatementView, alternativeText, detailsHtml, locateStatement, parseReport, toView,
} from "./report";

const SECRET_KEY = "sqlPreflight.dsn";
const views = new Map<string, ReportView>();     // document uri -> last report
const runs = new Map<string, number>();          // document uri -> latest run id (drop stale results)
let diagnostics: vscode.DiagnosticCollection;
let statusBar: vscode.StatusBarItem;
let output: vscode.OutputChannel;
const lensChanged = new vscode.EventEmitter<void>();

function settings(): Settings {
  const cfg = vscode.workspace.getConfiguration("sqlPreflight");
  const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? "";
  const snapshot = cfg.get<string>("snapshot", "");
  return {
    cliPath: cfg.get<string>("cliPath", "preflight"),
    snapshot: snapshot ? path.resolve(folder, snapshot) : "",
    estimateSource: cfg.get<"none" | "shadow" | "live">("estimateSource", "none"),
    searchPath: cfg.get<string>("searchPath", ""),
    maxRollbackRows: cfg.get<number>("maxRollbackRows", 10_000),
  };
}

function writeTemp(text: string): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "sql-preflight-"));
  const file = path.join(dir, "input.sql");
  fs.writeFileSync(file, text, "utf8");
  return file;
}

async function analyze(context: vscode.ExtensionContext, doc: vscode.TextDocument, selection?: vscode.Selection) {
  if (doc.languageId !== "sql") return;
  const key = doc.uri.toString();
  const runId = (runs.get(key) ?? 0) + 1;
  runs.set(key, runId);
  const cfg = settings();
  const dsn = await context.secrets.get(SECRET_KEY);
  const text = selection && !selection.isEmpty ? doc.getText(selection) : doc.getText();
  const offset = selection && !selection.isEmpty ? selection.start.line : 0;
  const file = writeTemp(text);
  const args = checkArgs(file, cfg, Boolean(dsn));
  if (!cfg.snapshot && !dsn) {
    statusBar.text = `$(shield) SQL PreFlight: ${msg("snapshot yok", "no snapshot")}`;
    statusBar.tooltip = msg(
      "Etki ve kilit analizi için sqlPreflight.snapshot ayarını veya canlı bağlantıyı tanımlayın.",
      "Impact and lock analysis need the sqlPreflight.snapshot setting or a production connection.");
  }
  output.appendLine(`> ${cfg.cliPath} ${args.join(" ")}`);
  try {
    const result = await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Window, title: msg("SQL PreFlight analiz ediyor…", "SQL PreFlight is analyzing…") },
      () => runCli(cfg.cliPath, args, { dsn, cwd: vscode.workspace.workspaceFolders?.[0]?.uri.fsPath }),
    );
    if (runs.get(key) !== runId) return;          // a newer analysis is running
    const problem = describeExit(result);
    if (problem) throw new Error(problem);
    const view = toView(parseReport(result.stdout), offset);
    views.set(key, view);
    show(doc, view);
  } catch (err) {
    const message = err instanceof CliNotFoundError || err instanceof ReportFormatError || err instanceof Error
      ? err.message : String(err);
    output.appendLine(message);
    vscode.window.showErrorMessage(`SQL PreFlight: ${message}`);
  } finally {
    fs.rmSync(path.dirname(file), { recursive: true, force: true });
  }
}

function show(doc: vscode.TextDocument, view: ReportView) {
  const items = view.diagnostics.map((d) => {
    const end = doc.lineAt(Math.min(d.endLine, doc.lineCount - 1)).range.end;
    const diag = new vscode.Diagnostic(
      new vscode.Range(d.line, d.column, end.line, end.character), d.message,
      d.severity === "error" ? vscode.DiagnosticSeverity.Error : vscode.DiagnosticSeverity.Warning);
    diag.source = "SQL PreFlight";
    diag.code = d.code;
    return diag;
  });
  diagnostics.set(doc.uri, items);
  statusBar.text = `$(shield) ${view.summary}`;
  statusBar.tooltip = msg("SQL PreFlight — ayrıntılar için ifadelerin üstündeki satırlara tıklayın",
    "SQL PreFlight — click the lines above the statements for details");
  statusBar.show();
  lensChanged.fire();
}

function statementAt(doc: vscode.TextDocument, line: number): StatementView | undefined {
  return views.get(doc.uri.toString())?.statements.find((s) => line >= s.line && line <= s.endLine);
}

class LensProvider implements vscode.CodeLensProvider {
  onDidChangeCodeLenses = lensChanged.event;
  provideCodeLenses(doc: vscode.TextDocument): vscode.CodeLens[] {
    const view = views.get(doc.uri.toString());
    if (!view) return [];
    return view.statements
      .filter((s) => s.line < doc.lineCount)
      .map((s) => new vscode.CodeLens(new vscode.Range(s.line, 0, s.line, 0), {
        title: s.lensTitle, command: "sqlPreflight.showDetails", arguments: [doc.uri, s.index],
      }));
  }
}

class AlternativeActions implements vscode.CodeActionProvider {
  provideCodeActions(doc: vscode.TextDocument, range: vscode.Range): vscode.CodeAction[] {
    const st = statementAt(doc, range.start.line);
    if (!st) return [];
    const startOffset = doc.offsetAt(new vscode.Position(st.line, 0));
    const endPos = doc.lineAt(Math.min(st.endLine, doc.lineCount - 1)).range.end;
    const located = locateStatement(doc.getText(new vscode.Range(st.line, 0, endPos.line, endPos.character)), st.sql);
    const actions: vscode.CodeAction[] = [];
    for (const alt of st.alternatives.filter((a) => a.steps.length)) {
      const action = new vscode.CodeAction(`SQL PreFlight: ${alt.title}`, vscode.CodeActionKind.QuickFix);
      if (located) {
        const edit = new vscode.WorkspaceEdit();
        edit.replace(doc.uri, new vscode.Range(doc.positionAt(startOffset + located.start),
          doc.positionAt(startOffset + located.end)), alternativeText(alt));
        action.edit = edit;
      } else {
        action.disabled = { reason: msg(
          "İfade metni dosyada tek anlamlı bulunamadı; alternatifi ayrıntı panelinden kopyalayın.",
          "The statement could not be located unambiguously in the file; copy the alternative from the details panel.") };
      }
      actions.push(action);
    }
    actions.push(Object.assign(new vscode.CodeAction(
      `SQL PreFlight: ${msg("Ayrıntıları göster", "Show details")}`, vscode.CodeActionKind.Empty), {
      command: { command: "sqlPreflight.showDetails", title: msg("Ayrıntılar", "Details"), arguments: [doc.uri, st.index] },
    }));
    return actions;
  }
}

function showDetails(uri: vscode.Uri, index: number) {
  const st = views.get(uri.toString())?.statements.find((s) => s.index === index);
  if (!st) return;
  const panel = vscode.window.createWebviewPanel("sqlPreflight.details", `SQL PreFlight #${st.index}`,
    vscode.ViewColumn.Beside, { enableScripts: false });
  panel.webview.html = detailsHtml(st);
}

async function rollback(context: vscode.ExtensionContext) {
  const editor = vscode.window.activeTextEditor;
  if (!editor || editor.document.languageId !== "sql") return;
  const dsn = await context.secrets.get(SECRET_KEY);
  if (!dsn) {
    vscode.window.showWarningMessage(msg(
      "Önce 'SQL PreFlight: Canlı bağlantıyı ayarla' komutuyla salt-okunur bağlantıyı tanımlayın.",
      "First set a read-only connection with the 'SQL PreFlight: Set Production Connection' command."));
    return;
  }
  const consent = await vscode.window.showWarningMessage(
    msg("Geri alma betiği için ifadenin değiştireceği satırlar canlı veritabanından OKUNACAK (salt-okunur bağlantı) " +
      "ve çalışma alanında .preflight-rollback dizinine yazılacak. Bu dizin canlı veri içerir.",
    "To create the rollback script, the rows the statement will change will be READ from the production database " +
      "(read-only connection) and written to .preflight-rollback in the workspace. That directory will contain production data."),
    { modal: true }, msg("Satırları oku ve betiği oluştur", "Read the rows and create the script"));
  if (!consent) return;
  const cfg = settings();
  const text = editor.selection.isEmpty ? editor.document.getText() : editor.document.getText(editor.selection);
  const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? os.tmpdir();
  const outDir = path.join(folder, ".preflight-rollback", new Date().toISOString().replace(/[:.]/g, "-"));
  const file = writeTemp(text);
  try {
    const result = await vscode.window.withProgress(
      { location: vscode.ProgressLocation.Notification, title: msg("SQL PreFlight: yedek alınıyor…", "SQL PreFlight: backing up…") },
      () => runCli(cfg.cliPath, rollbackArgs(file, outDir, cfg), { dsn, cwd: folder }));
    const problem = describeExit(result) ?? (result.code !== 0 ? result.stdout || result.stderr : null);
    if (problem) throw new Error(problem);
    const summary = JSON.parse(result.stdout);
    const refused = summary.plans.filter((p: { supported: boolean }) => !p.supported);
    const doc = await vscode.workspace.openTextDocument(summary.script);
    await vscode.window.showTextDocument(doc, vscode.ViewColumn.Beside);
    if (refused.length) {
      vscode.window.showWarningMessage(msg(
        `${refused.length} ifade otomatik geri alınamıyor; nedenleri betiğin başında yazıyor.`,
        `Statements that cannot be rolled back automatically: ${refused.length}. The reasons are at the top of the script.`));
    }
  } catch (err) {
    vscode.window.showErrorMessage(`${msg("SQL PreFlight geri alma", "SQL PreFlight rollback")}: ${(err as Error).message}`);
  } finally {
    fs.rmSync(path.dirname(file), { recursive: true, force: true });
  }
}

export function activate(context: vscode.ExtensionContext) {
  setLanguage(vscode.env.language);
  diagnostics = vscode.languages.createDiagnosticCollection("sql-preflight");
  statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  output = vscode.window.createOutputChannel("SQL PreFlight");
  const selector: vscode.DocumentSelector = { language: "sql" };

  context.subscriptions.push(
    diagnostics, statusBar, output,
    vscode.languages.registerCodeLensProvider(selector, new LensProvider()),
    vscode.languages.registerCodeActionsProvider(selector, new AlternativeActions(),
      { providedCodeActionKinds: [vscode.CodeActionKind.QuickFix] }),
    vscode.commands.registerCommand("sqlPreflight.analyze", () => {
      const doc = vscode.window.activeTextEditor?.document;
      if (doc) return analyze(context, doc);
    }),
    vscode.commands.registerCommand("sqlPreflight.analyzeSelection", () => {
      const editor = vscode.window.activeTextEditor;
      if (editor) return analyze(context, editor.document, editor.selection);
    }),
    vscode.commands.registerCommand("sqlPreflight.showDetails", showDetails),
    vscode.commands.registerCommand("sqlPreflight.rollback", () => rollback(context)),
    vscode.commands.registerCommand("sqlPreflight.setConnection", async () => {
      const value = await vscode.window.showInputBox({
        prompt: msg(
          "Canlı veritabanı bağlantısı (yazma yetkisi olmayan bir rol önerilir). Bilgisayarınızın güvenli deposunda saklanır.",
          "Production database connection (a role without write privileges is recommended). Kept in your computer's secure storage."),
        placeHolder: "postgresql://preflight_ro@db.example.com/prod", password: true, ignoreFocusOut: true,
      });
      if (value) {
        await context.secrets.store(SECRET_KEY, value);
        vscode.window.showInformationMessage(msg("SQL PreFlight: bağlantı kaydedildi.", "SQL PreFlight: connection saved."));
      }
    }),
    vscode.commands.registerCommand("sqlPreflight.clearConnection", async () => {
      await context.secrets.delete(SECRET_KEY);
      vscode.window.showInformationMessage(msg("SQL PreFlight: bağlantı silindi.", "SQL PreFlight: connection deleted."));
    }),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (vscode.workspace.getConfiguration("sqlPreflight").get<boolean>("analyzeOnSave", true)) {
        void analyze(context, doc);
      }
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      diagnostics.delete(doc.uri);
      views.delete(doc.uri.toString());
    }),
    vscode.workspace.onDidChangeTextDocument((e) => {
      // results refer to old line numbers: hide them until the next analysis
      if (views.delete(e.document.uri.toString())) {
        diagnostics.delete(e.document.uri);
        lensChanged.fire();
      }
    }),
  );
}

export function deactivate() {
  lensChanged.dispose();
}
