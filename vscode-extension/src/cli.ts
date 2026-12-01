// Running the `preflight` CLI. execFile with an argument array: no shell, so file names
// and settings cannot inject commands. The production DSN is passed in an environment
// variable (never on the command line, where other users could see it in process lists).

import { execFile } from "node:child_process";

export const DSN_ENV = "SQL_PREFLIGHT_DSN";

export interface Settings {
  cliPath: string;
  snapshot: string;        // absolute path or ""
  estimateSource: "none" | "shadow" | "live";
  searchPath: string;
  maxRollbackRows: number;
}

export interface CliResult {
  code: number;
  stdout: string;
  stderr: string;
}

export class CliNotFoundError extends Error {}

export function checkArgs(file: string, settings: Settings, hasDsn: boolean): string[] {
  const args = ["check", file, "--json"];
  if (settings.snapshot) args.push("--snapshot", settings.snapshot);
  if (hasDsn && (settings.estimateSource === "live" || !settings.snapshot)) args.push("--dsn-env", DSN_ENV);
  if (settings.estimateSource === "shadow") args.push("--shadow");
  if (settings.searchPath) args.push("--search-path", settings.searchPath);
  return args;
}

export function rollbackArgs(file: string, outDir: string, settings: Settings): string[] {
  const args = ["rollback", file, "--dsn-env", DSN_ENV, "--out", outDir, "--yes", "--json",
    "--max-rows", String(settings.maxRollbackRows)];
  if (settings.snapshot) args.push("--snapshot", settings.snapshot);
  if (settings.searchPath) args.push("--search-path", settings.searchPath);
  return args;
}

export function runCli(cliPath: string, args: string[], options: { cwd?: string; dsn?: string; timeoutMs?: number } = {}):
  Promise<CliResult> {
  const env: NodeJS.ProcessEnv = { ...process.env, PYTHONIOENCODING: "utf-8" };
  if (options.dsn) env[DSN_ENV] = options.dsn;
  return new Promise((resolve, reject) => {
    execFile(cliPath, args, {
      cwd: options.cwd, env, timeout: options.timeoutMs ?? 300_000, maxBuffer: 64 * 1024 * 1024,
      windowsHide: true, encoding: "utf8",
    }, (error, stdout, stderr) => {
      if (error && (error as NodeJS.ErrnoException).code === "ENOENT") {
        reject(new CliNotFoundError(
          `'${cliPath}' bulunamadı. CLI'yi 'pip install "git+https://github.com/Zeynepkaya28/sql-preflight"' ile kurun veya sqlPreflight.cliPath ayarını düzeltin.`));
        return;
      }
      const code = typeof (error as { code?: unknown } | null)?.code === "number" ? (error as { code: number }).code : 0;
      resolve({ code: error ? code || 1 : 0, stdout, stderr });
    });
  });
}

/** Exit codes of the CLI (see README). */
export function describeExit(result: CliResult): string | null {
  switch (result.code) {
    case 0: case 1: case 2: return null;   // report (or syntax errors) is in stdout
    case 3: return `Veritabanı bağlantı hatası: ${result.stderr || result.stdout}`.trim();
    case 4: return `Gölge veritabanı başlatılamadı (Docker çalışıyor mu?): ${result.stderr || result.stdout}`.trim();
    default: return `preflight hata kodu ${result.code}: ${result.stderr || result.stdout}`.trim();
  }
}
