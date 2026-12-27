"""CI mode: analyze the SQL files changed by a pull request and decide pass / fail.

* Files are taken from the command line, or from ``git diff <base>...HEAD`` filtered by
  the ``include`` / ``exclude`` globs of the configuration.
* Files are analyzed in sorted order (migration tools name them V1__, V2__, ...) on one
  shared shadow database, so a later migration sees the schema of the earlier ones.
* Optional critical queries are planned before the first and after the last file.
* The overall risk decides the exit code according to ``fail_on``.
"""

from __future__ import annotations

from preflight.i18n import msg

import datetime as dt
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Collection
from typing import Any

from preflight.analyzers.dependents import ScriptObjects
from preflight.analyzers.estimates import EstimateSource
from preflight.analyzers.pipeline import ScriptAnalysis, analyze_script
from preflight.analyzers.plan_compare import (
    baseline_plans,
    detect_stats_lost,
    diff_after,
    parse_queries,
    update_diff_context,
)
from preflight.analyzers.plan_diff import DiffContext, PlanDiff
from preflight.common import Note, Severity
from preflight.config import Config
from preflight.metadata.models import Snapshot
from preflight.parser.models import StatementCategory
from preflight.scoring import RiskAssessment, RiskLevel
from preflight.scoring.suppress import apply_acceptance


class CiError(RuntimeError):
    pass


@dataclass
class FileResult:
    path: str
    analysis: ScriptAnalysis | None = None
    error: str | None = None
    generated_by: str | None = None   # [[generate]] name when the SQL came from a command

    @property
    def level(self) -> RiskLevel:
        if self.error or self.analysis is None or self.analysis.risk is None:
            return RiskLevel.RED
        return self.analysis.risk.level


@dataclass
class CiReport:
    files: list[FileResult] = field(default_factory=list)
    plan_diffs: list[PlanDiff] = field(default_factory=list)
    plan_notes: list[Note] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    risk: RiskAssessment = field(default_factory=RiskAssessment)
    fail_on: str = "red"
    failed: bool = False
    snapshot: dict[str, Any] | None = None
    estimate_source: str | None = None
    config_source: str | None = None

    @property
    def statement_count(self) -> int:
        return sum(len(f.analysis.statements) for f in self.files if f.analysis)


# ----------------------------------------------------------------- file discovery


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob with ``**`` (any number of directories) to a regex on '/' paths."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(f"^{out}$")


def matches(path: str, include: list[str], exclude: list[str]) -> bool:
    path = path.replace("\\", "/")
    return any(glob_to_regex(p).match(path) for p in include) and not any(glob_to_regex(p).match(path) for p in exclude)


def changed_files(base_ref: str, root: Path) -> list[str]:
    """Files added / modified / renamed between ``base_ref`` and HEAD (merge-base diff)."""
    try:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...HEAD"],
            cwd=root, capture_output=True, text=True, check=True,
        )
    except FileNotFoundError as exc:
        raise CiError(msg("git bulunamadı.", "git not found.")) from exc
    except subprocess.CalledProcessError as exc:
        raise CiError(
            msg(f"'git diff {base_ref}...HEAD' başarısız: {exc.stderr.strip()} "
            "(CI'da checkout için 'fetch-depth: 0' gerekebilir)", f"'git diff {base_ref}...HEAD' failed: {exc.stderr.strip()} "
"(in CI the checkout may need 'fetch-depth: 0')")) from exc
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _selected(path: str, config: Config) -> bool:
    if matches(path, config.include, config.exclude):
        return True
    generated = any(g.pattern().search(path) for g in config.generate)
    return generated and not any(glob_to_regex(p).match(path) for p in config.exclude)


def discover_files(config: Config, root: Path, explicit: list[str] | None = None,
                   base_ref: str | None = None, filter_explicit: bool = False) -> list[str]:
    if explicit:
        files = [f.replace("\\", "/") for f in explicit]
        if filter_explicit:
            files = [f for f in files if _selected(f, config)]
    elif base_ref:
        files = [f for f in changed_files(base_ref, root) if _selected(f, config)]
    else:
        candidates = root.rglob("*") if config.generate else root.rglob("*.sql")
        files = [p.relative_to(root).as_posix() for p in candidates if p.is_file()]
        files = [f for f in files if _selected(f, config)]
    return sorted(dict.fromkeys(files))


GENERATE_TIMEOUT_S = 120
# Environment variables a [[generate]] command does not get: the production DSN, the shadow
# server's DSN and the tokens of the CI job. The commands come from the PR's .preflight.toml and
# usually import the project's own code (manage.py sqlmigrate imports the PR's migrations);
# they only need to print SQL, not to reach production or GitHub.
GENERATE_HIDDEN_ENV = frozenset({
    "PREFLIGHT_DSN", "PREFLIGHT_SHADOW_DSN", "GITHUB_TOKEN", "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL",
    # libpq reads these when the DSN leaves them out: a password-less DSN with PGPASSWORD is common
    # in CI (https://www.postgresql.org/docs/18/libpq-envars.html)
    "PGPASSWORD", "PGPASSFILE", "PGSERVICEFILE", "PGSSLKEY", "PGSSLPASSWORD",
})


def _server_of(value: str) -> tuple | None:
    """(host, port, dbname, user) of a connection string, URI or key=value; None if it is not one.
    postgres:// and postgresql://, extra parameters or another order are the same server."""
    v = value.strip()
    if not (v.startswith(("postgres://", "postgresql://")) or ("=" in v and ("host=" in v or "dbname=" in v))):
        return None
    try:
        from psycopg.conninfo import conninfo_to_dict

        d = conninfo_to_dict(v)
    except Exception:
        return None
    return (d.get("host"), str(d.get("port") or "5432"), d.get("dbname"), d.get("user"))


def _generate_env(hidden_names: Collection[str] = (), hidden_values: Collection[str] = ()) -> dict[str, str]:
    """The environment of a [[generate]] command: without GENERATE_HIDDEN_ENV, the variables named in
    ``hidden_names`` (``ci --dsn-env NAME``) and any variable whose value is one of ``hidden_values``
    (the production and shadow DSNs this run uses, whatever variable holds them, e.g. DATABASE_URL),
    or a connection string to the same server, database and user written another way."""
    names = GENERATE_HIDDEN_ENV | {n.upper() for n in hidden_names if n}
    values = {v.strip() for v in hidden_values if v and v.strip()}
    servers = {s for s in map(_server_of, values) if s is not None}

    def hidden(k: str, v: str) -> bool:
        return k.upper() in names or v.strip() in values or (bool(servers) and _server_of(v) in servers)

    return {k: v for k, v in os.environ.items() if not hidden(k, v)}


def generated_sql(rel: str, root: Path, config: Config, hidden_names: Collection[str] = (),
                  hidden_values: Collection[str] = ()) -> tuple[str, str] | None:
    """(sql, generator name) when a [[generate]] rule matches ``rel``; None for plain SQL files.

    A ``section`` rule keeps the up part of the file in-process (preflight.migration_tools); a
    file without the tool's markers falls through to the next rule or to plain SQL. A
    ``command`` rule runs without a shell in the repository root; its arguments are filled from
    the named groups of ``match`` and ``content``, ``defaults``, and {path} / {stem} / {parent}. The command does not see the production DSN or
    the CI tokens (see _generate_env)."""
    for gen in config.generate:
        m = gen.pattern().search(rel)
        if m is None:
            continue
        p = Path(rel)
        text: str | None = None
        if gen.section or gen.content:
            try:
                text = (root / rel).read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise CiError(msg(f"[[generate]] {gen.name}: dosya okunamadı: {exc}", f"[[generate]] {gen.name}: could not read the file: {exc}")) from exc
        if gen.section:
            from preflight.migration_tools import up_section

            sql = up_section(text or "", gen.section)
            if sql is None:
                continue
            return sql, gen.name
        values = {"path": rel, "stem": p.stem, "parent": p.parent.as_posix(), **gen.defaults,
                  **{k: v for k, v in m.groupdict().items() if v is not None}}
        content = gen.content_pattern()
        if content is not None:
            cm = content.search(text or "")
            if cm is None:
                raise CiError(msg(f"[[generate]] {gen.name}: komut için gereken değerler dosyada bulunamadı ('content' eşleşmedi).",
                                  f"[[generate]] {gen.name}: the values the command needs were not found in the file ('content' did not match)."))
            values.update({k: v for k, v in cm.groupdict().items() if v is not None})
        try:
            argv = [arg.format(**values) for arg in gen.command]
        except (KeyError, IndexError, ValueError) as exc:
            raise CiError(msg(f"[[generate]] {gen.name}: komut doldurulamadı ({exc}).", f"[[generate]] {gen.name}: could not fill in the command ({exc}).")) from exc
        try:
            proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, encoding="utf-8",
                                  timeout=GENERATE_TIMEOUT_S,
                                  env=_generate_env(hidden_names, hidden_values))
        except FileNotFoundError as exc:
            raise CiError(msg(f"[[generate]] {gen.name}: '{argv[0]}' bulunamadı.", f"[[generate]] {gen.name}: '{argv[0]}' not found.")) from exc
        except subprocess.TimeoutExpired as exc:
            raise CiError(msg(f"[[generate]] {gen.name}: komut {GENERATE_TIMEOUT_S} sn içinde bitmedi.", f"[[generate]] {gen.name}: the command did not finish within {GENERATE_TIMEOUT_S} s.")) from exc
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
            raise CiError(msg(f"[[generate]] {gen.name}: '{' '.join(argv)}' hata verdi ({proc.returncode}): ", f"[[generate]] {gen.name}: '{' '.join(argv)}' failed ({proc.returncode}): ")
                          + " / ".join(tail))
        if not proc.stdout.strip():
            raise CiError(msg(f"[[generate]] {gen.name}: '{' '.join(argv)}' SQL üretmedi.", f"[[generate]] {gen.name}: '{' '.join(argv)}' produced no SQL."))
        return proc.stdout, gen.name
    return None


# ----------------------------------------------------------------- run


def snapshot_age_note(snapshot: Snapshot, max_days: float, now: dt.datetime | None = None) -> Note | None:
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        captured = dt.datetime.fromisoformat(snapshot.captured_at)
    except ValueError:
        return Note("SNAPSHOT_AGE_UNKNOWN", msg("Snapshot'ın alınma zamanı okunamadı.", "Could not read when the snapshot was taken."), Severity.WARNING)
    age_days = (now - captured).total_seconds() / 86400
    if age_days > max_days:
        return Note("SNAPSHOT_STALE",
                    msg(f"Snapshot {age_days:.1f} gün önce alınmış (sınır {max_days:g} gün); şema ve istatistikler "
                    "canlıdan farklı olabilir. Snapshot'ı yenileyin.", f"The snapshot was taken {age_days:.1f} days ago (limit {max_days:g} days); schema and statistics "
"may differ from production. Take a new snapshot."), Severity.WARNING)
    return None


def run_ci(
    files: list[str],
    root: Path,
    config: Config,
    snapshot: Snapshot | None,
    source: EstimateSource | None,
    queries_sql: str | None = None,
    hidden_env_names: Collection[str] = (),
    hidden_env_values: Collection[str] = (),
) -> CiReport:
    report = CiReport(fail_on=config.fail_on, config_source=config.source,
                      estimate_source=source.name if source else None)
    if snapshot is not None:
        report.snapshot = {"database": snapshot.server.database, "server_version": snapshot.server.version,
                           "captured_at": snapshot.captured_at}
        stale = snapshot_age_note(snapshot, config.max_snapshot_age_days)
        if stale:
            report.notes.append(stale)
    elif files:
        report.notes.append(Note("SNAPSHOT_MISSING",
                                 msg("Snapshot verilmedi: yalnızca ayrıştırma yapıldı; etki, kilit ve migration analizi "
                                 "için --snapshot gerekir.", "No snapshot given: only parsing was done; impact, lock and migration analysis "
"need --snapshot."), Severity.WARNING))
    if snapshot is not None and files and source is None:
        report.notes.append(Note("NO_ESTIMATE_SOURCE",
                                 msg("Satır tahmini kaynağı yok (gölge veritabanı kapalı): WHERE koşullu ifadelerin "
                                 "etkisi bilinmiyor.", "No row estimate source (shadow database disabled): the effect of statements with a WHERE "
"clause is unknown."), Severity.WARNING))

    apply_ddl = getattr(source, "apply_ddl", None)
    queries, before, context = [], {}, DiffContext()
    touched: set[str] = set()
    if queries_sql and apply_ddl is not None:
        queries, query_notes = parse_queries(queries_sql)
        report.plan_notes.extend(query_notes)
        before = baseline_plans(source, queries)
    elif queries_sql:
        report.notes.append(Note("QUERIES_NEED_SHADOW",
                                 msg("Kritik sorguların plan karşılaştırması için gölge veritabanı gerekir.", "Comparing the plans of critical queries needs the shadow database."),
                                 Severity.WARNING))

    created: set[str] = set()
    reshaped: set[str] = set()
    filled: set[str] = set()
    dropped: set[tuple[str, str]] = set()
    objects = ScriptObjects(snapshot) if snapshot is not None else None
    for rel in files:
        path = root / rel
        generator = None
        try:
            generated = generated_sql(rel, root, config, hidden_env_names, hidden_env_values)
            if generated is not None:
                sql, generator = generated
            else:
                sql = path.read_text(encoding="utf-8-sig")
        except CiError as exc:
            report.files.append(FileResult(rel, error=str(exc)))
            continue
        except (OSError, UnicodeDecodeError) as exc:
            report.files.append(FileResult(rel, error=msg(f"Dosya okunamadı: {exc}", f"Could not read the file: {exc}")))
            continue
        analysis = analyze_script(sql, snapshot, source, config.search_path, None, config.thresholds,
                                  accepted=config.ignore, created_tables=created, throughput=config.throughput,
                                  reshaped_tables=reshaped, filled_tables=filled, dropped_constraints=dropped,
                                  script_objects=objects)
        if generator is not None:
            if any(g.name == generator and g.section for g in config.generate):
                text = msg(f"Yalnızca migration'ın ileri (up) bölümü analiz edildi ([[generate]] {generator}); geri alma (down) "
                           "bölümü atlandı. Satır numaraları dosyanınkilerle aynıdır.",
                           f"Only the forward (up) part of the migration was analyzed ([[generate]] {generator}); the rollback (down) "
                           "part was skipped. Line numbers match the file.")
            else:
                text = msg(f"SQL, [[generate]] {generator} komutuyla üretildi; satır numaraları üretilen SQL'e aittir.", f"The SQL was generated by the [[generate]] {generator} command; line numbers refer to the generated SQL.")
            analysis.notes.append(Note("GENERATED_SQL", text, Severity.INFO))
        if not analysis.parse.ok:
            err = analysis.parse.errors[0]
            report.files.append(FileResult(rel, analysis, error=msg(f"{err.message} (satır {err.line})", f"{err.message} (line {err.line})"),
                                           generated_by=generator))
            continue
        if queries:
            from preflight.analyzers.plan_compare import touched_tables
            from preflight.analyzers.resolver import Resolver
            from preflight.analyzers.search_path import ScriptSearchPath

            resolver = Resolver(snapshot, config.search_path)
            follow = ScriptSearchPath(resolver).follow
            for sa in analysis.statements:
                if sa.statement.category is StatementCategory.DDL:
                    update_diff_context(context, sa.statement)
                    touched |= set(touched_tables(sa.statement, resolver))
                follow(sa.statement)
        report.files.append(FileResult(rel, analysis, generated_by=generator))

    if queries:
        report.plan_notes.extend(detect_stats_lost(source.shadow, touched, context))
        diffs, notes = diff_after(source, queries, before, context)
        report.plan_diffs.extend(diffs)
        report.plan_notes.extend(notes)

    report.risk = _overall(report, config)
    report.failed = should_fail(report.risk.level, config.fail_on)
    return report


def should_fail(level: RiskLevel, fail_on: str) -> bool:
    if fail_on == "never":
        return False
    threshold = RiskLevel.RED if fail_on == "red" else RiskLevel.YELLOW
    return level.rank >= threshold.rank


# Reasons that describe the whole run, not a file: reported once as a CI note.
_RUN_LEVEL_CODES = {"SNAPSHOT_MISSING", "NO_ESTIMATE_SOURCE"}


def _located(path: str, message: str) -> str:
    return f"{path} {message}" if message.startswith("#") else f"{path}: {message}"


def _overall(report: CiReport, config: Config) -> RiskAssessment:
    from preflight.scoring.risk import AcceptedRisk

    risk = RiskAssessment()
    for note in report.notes:
        if note.severity is Severity.WARNING:
            risk.add(RiskLevel.YELLOW, note.code, note.message, "ci")
    for f in report.files:
        if f.error:
            risk.add(RiskLevel.RED, "FILE_ERROR", f"{f.path}: {f.error}", "ci")
            continue
        for r in f.analysis.risk.reasons:
            if r.level is not RiskLevel.GREEN and r.code not in _RUN_LEVEL_CODES:
                risk.add(r.level, r.code, _located(f.path, r.message), r.source)
        for a in f.analysis.risk.accepted:
            risk.accepted.append(AcceptedRisk(a.level, a.code, _located(f.path, a.message), a.reason, a.origin))
    t = config.thresholds
    for diff in report.plan_diffs:
        if diff.verdict == "broken":
            risk.add(RiskLevel.RED, "QUERY_BREAKS", f"{diff.label}: {diff.changes[0].message}", "plan")
        elif diff.verdict == "regression":
            level = RiskLevel.RED if (diff.cost_ratio or 0) >= t.plan_cost_ratio_red else RiskLevel.YELLOW
            main = next((c.message for c in diff.changes if c.impact == "regression"), msg("plan geriledi", "plan regressed"))
            risk.add(level, "PLAN_REGRESSION", f"{diff.label}: {main}", "plan")
    for note in report.plan_notes:
        if note.code == "STATS_LOST_AFTER_MIGRATION":
            risk.add(RiskLevel.YELLOW, note.code, note.message, "plan")
    apply_acceptance(risk, config.ignore, origin="config")
    if not report.files:
        risk.add(RiskLevel.GREEN, "NO_FILES", msg("Analiz edilecek değişmiş SQL dosyası yok.", "No changed SQL files to analyze."), "ci")
    elif risk.level is RiskLevel.GREEN and not risk.reasons:
        risk.add(RiskLevel.GREEN, "NO_RISK_FOUND", msg("Yapılan analizlerde belirgin bir risk bulunmadı.", "No significant risk was found by the analyses performed."), "ci")
    return risk.finish()
