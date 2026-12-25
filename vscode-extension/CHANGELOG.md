# Changelog

## 0.2.0

- Commands, settings and messages are in English, and in Turkish when VS Code is in Turkish. Report messages
  follow the editor's language too (needs `sql-preflight` 0.4.42 or newer), unless `PREFLIGHT_LANG` or `lang` in
  `.preflight.toml` chooses one.
- The message shown when the CLI is missing says `pip install sql-preflight`.
- Icon, license and changelog are part of the package.

## 0.1.0

- First version: risk summary above every statement (CodeLens), findings in the Problems panel, safe
  alternatives as quick fixes, a details panel and rollback scripts.
