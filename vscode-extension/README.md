# SQL PreFlight — VS Code extension

**English** · [Türkçe](https://github.com/Zeynepkaya28/sql-preflight/blob/main/vscode-extension/README.tr.md)

Shows the production impact of PostgreSQL 18 queries and migrations in the editor, **before you run
them**. All analysis is done by the `preflight` CLI; the extension runs it and displays the result.

Commands and messages are in English, and in Turkish when VS Code is in Turkish. Report messages follow the
editor's language from `sql-preflight` 0.4.42 on; `PREFLIGHT_LANG` or `lang` in `.preflight.toml` overrides it.

## What it shows

- **CodeLens** (above every statement): risk level, estimated row count, strongest lock and its
  duration, number of safe alternatives. Click it to open the details panel.
- **Problems panel**: 🔴 statements appear as errors, 🟡 as warnings; syntax errors are shown at the
  right line and column.
- **Quick fix** (💡): rewrites a statement that has a safe alternative in one click, e.g.
  `CREATE INDEX` → `CREATE INDEX CONCURRENTLY`, `ADD CONSTRAINT` → `NOT VALID` + `VALIDATE`.
- **Details panel**: reasons, locks, measured work, alternatives, accepted risks and analysis limits.
- **Status bar**: the overall risk level of the file.
- **Rollback script** (right-click → *Create Rollback Script*): reads the
  rows an `UPDATE` / `DELETE` would change from production, read-only, also backs up the child
  tables an FK cascade would affect, and opens the rollback script. The script is **not run**; you
  review and run it yourself.

## Installation

1. Install the CLI: `pip install sql-preflight` (or clone the
   repository and run `pip install -e .`).
2. Build the extension: `npm install && npm run compile`. Start it in VS Code with *Run Extension*, or
   build a `.vsix` with `npx @vscode/vsce package` and install that.

The extension is not on the VS Code Marketplace.

## Settings

| Setting | Description |
|---|---|
| `sqlPreflight.cliPath` | Path to the `preflight` command (user settings only) |
| `sqlPreflight.snapshot` | A snapshot taken with `preflight snapshot` (recommended) |
| `sqlPreflight.estimateSource` | `none` (fastest) · `shadow` (shadow database, needs Docker) · `live` (plain EXPLAIN on production) |
| `sqlPreflight.searchPath` | Schema order for unqualified table names |
| `sqlPreflight.analyzeOnSave` | Analyze on save |
| `sqlPreflight.maxRollbackRows` | Row limit per statement for the rollback script |

## Security

- **The production connection** is entered with the *Set Production Connection* command and stored in VS Code's secure storage (SecretStorage), never in settings
  files. It is passed to the CLI through an environment variable (`SQL_PREFLIGHT_DSN`), not on the
  command line, so it does not show up in the process list. Use a role without write privileges.
- **The CLI is called without a shell** (`execFile`); file names and settings cannot be interpreted
  as commands.
- **The details panel** runs no scripts (`enableScripts: false`, strict CSP); everything that comes
  from SQL is escaped.
- **Rollback** is the only feature that reads rows from production. It asks for confirmation every
  time; the backup is written to `.preflight-rollback/` in the workspace, and a `.gitignore` is added
  to that directory automatically.
- The extension is disabled in untrusted workspaces and virtual workspaces, and a repository's
  `.vscode/settings.json` cannot change `sqlPreflight.cliPath`.

## Development

```bash
npm install
npm test        # compiles and runs the node:test unit tests
```

The unit tests use real JSON output from the CLI (`test/fixtures/`). The fields the extension reads
are listed in `src/contract.json`. On the Python side, `tests/test_vscode_contract.py` checks that the
CLI produces these fields, and refreshes the fixtures with `UPDATE_VSCODE_FIXTURES=1`.
