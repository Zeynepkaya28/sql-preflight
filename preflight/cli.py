"""Command line entry point: ``preflight``."""

from __future__ import annotations

from preflight.i18n import msg, count

import contextlib
import glob
import os
import sys
from pathlib import Path
from typing import Annotated, Iterator, Optional

import typer
from rich.console import Console
from rich.markup import escape

from preflight import __version__
from preflight.output import (
    check_report,
    dumps,
    plan_report_json,
    render_check,
    render_plan_report,
    render_snapshot_summary,
)


def _tolerate_code_page() -> None:
    # A console whose code page cannot encode the risk emoji (e.g. cp1254 on Windows) would
    # otherwise crash with UnicodeEncodeError after the analysis is done, or in --help; degrade to '?'.
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):  # pragma: no cover - detached / closed streams
                pass


# Options whose value is a text and never a path
_TEXT_OPTIONS = {"--redact", "--dsn", "--shadow-dsn", "--dsn-env", "--schema", "-s", "--search-path", "--role", "--shadow-image",
                 "--shadow-allow-extension", "--base-ref"}


def _expand_arguments(arguments: list[str]) -> list[str]:
    """``~``, environment variables and wildcards in paths, which a Windows shell leaves to the program. Typer does this for
    every argument, and so turned ``--redact '*'`` into the names of the files in the current directory."""
    found: list[str] = []
    for i, written in enumerate(arguments):
        if (i and arguments[i - 1] in _TEXT_OPTIONS) or written.partition("=")[0] in _TEXT_OPTIONS:
            found.append(written)
            continue
        path = os.path.expandvars(os.path.expanduser(written))
        found += glob.glob(path, recursive=True) or [path]
    return found


class _App(typer.Typer):
    def __call__(self, *args, **kwargs):
        # Typer prints --help and usage errors itself, before any command (and its _console()) runs
        _tolerate_code_page()
        if os.name == "nt" and not args and kwargs.get("args") is None:
            kwargs["args"] = _expand_arguments(sys.argv[1:])
        return super().__call__(*args, **kwargs)


app = _App(
    name="preflight",
    help=msg("SQL PreFlight: SQL ifadelerinin canlı veritabanındaki etkisini canlı veriye dokunmadan simüle eder.", "SQL PreFlight: simulates the production impact of SQL statements without touching production data."),
    no_args_is_help=True,
    add_completion=False,
)

# Exit codes (stable; consumed by CI integration later)
EXIT_OK = 0
EXIT_RISK = 1          # reserved: high risk findings (phase 5)
EXIT_INPUT_ERROR = 2   # unreadable file / SQL syntax error / bad snapshot
EXIT_CONNECTION_ERROR = 3
EXIT_SHADOW_ERROR = 4  # shadow database could not be started / built


class _Fail(Exception):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _write_exports(findings, sarif: Path | None, codequality: Path | None) -> None:
    from preflight.export import to_codequality, to_sarif

    if sarif:
        sarif.write_text(dumps(to_sarif(findings)), encoding="utf-8")
    if codequality:
        codequality.write_text(dumps(to_codequality(findings)), encoding="utf-8")


def _console() -> Console:
    _tolerate_code_page()
    return Console(highlight=False)


def _write_stdout(text: str) -> None:
    # JSON is always UTF-8 so CI tools / the VS Code extension can parse it reliably.
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.flush()


def _read_sql(file: str) -> tuple[str, str]:
    if file == "-":
        return sys.stdin.read(), "<stdin>"
    path = Path(file)
    try:
        return path.read_text(encoding="utf-8-sig"), str(path)
    except (OSError, UnicodeDecodeError) as exc:
        raise _Fail(msg(f"Dosya okunamadı: {path} ({exc})", f"Could not read the file: {path} ({exc})"), EXIT_INPUT_ERROR) from exc


def _search_path(value: str | None) -> list[str] | None:
    return [s.strip() for s in value.split(",") if s.strip()] if value else None


def _resolve_dsn(dsn: str | None, dsn_env: str | None) -> str | None:
    """``--dsn-env NAME`` reads the DSN from an environment variable, so passwords do not
    appear on the command line (visible in process lists); used by the VS Code extension."""
    if dsn_env:
        value = os.environ.get(dsn_env)
        if not value:
            raise _Fail(msg(f"{dsn_env} ortam değişkeni tanımlı değil.", f"The environment variable {dsn_env} is not set."), EXIT_INPUT_ERROR)
        return value
    return dsn


DsnEnvOpt = Annotated[
    Optional[str], typer.Option("--dsn-env", help=msg("Bağlantı dizesini bu ortam değişkeninden oku (komut satırında görünmez).", "Read the connection string from this environment variable (not visible on the command line)."))
]


def _snapshot(snapshot_path: Path | None, dsn: str | None, schemas: list[str] | None = None):
    from preflight.metadata import Snapshot, take_snapshot

    if snapshot_path is not None:
        try:
            return Snapshot.load(snapshot_path)
        except (OSError, ValueError, KeyError) as exc:
            raise _Fail(msg(f"Snapshot okunamadı: {snapshot_path} ({exc})", f"Could not read the snapshot: {snapshot_path} ({exc})"), EXIT_INPUT_ERROR) from exc
    if dsn:
        return take_snapshot(dsn, schemas=schemas)
    return None


@contextlib.contextmanager
def _shadow(snap, image: str, shadow_dsn: str | None = None,
            allow_extensions: list[str] | None = None) -> Iterator[object]:
    from preflight.shadow import ExternalShadowServer, ShadowDatabase, ShadowServer, ShadowServerError

    try:
        server_cm = (ExternalShadowServer(shadow_dsn, allowed_extensions=allow_extensions or ())
                     if shadow_dsn else ShadowServer(image))
        with server_cm as server:
            shadow = ShadowDatabase(server, snap).build()
            try:
                yield shadow
            finally:
                shadow.close()
    except ShadowServerError as exc:
        raise _Fail(str(exc), EXIT_SHADOW_ERROR) from exc


@contextlib.contextmanager
def _errors(console: Console) -> Iterator[None]:
    import psycopg

    from preflight.common import InputError
    from preflight.metadata import ReadOnlyViolation

    try:
        yield
    except _Fail as exc:
        console.print(f"[red]✖ {escape(str(exc))}[/red]")
        raise typer.Exit(exc.code)
    except ReadOnlyViolation as exc:
        console.print(f"[red]✖ {escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_CONNECTION_ERROR)
    except psycopg.Error as exc:
        console.print(msg(f"[red]✖ Veritabanı hatası: {escape(str(exc))}[/red]", f"[red]✖ Database error: {escape(str(exc))}[/red]"))
        raise typer.Exit(EXIT_CONNECTION_ERROR)
    except InputError as exc:
        console.print(f"[red]✖ {escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_INPUT_ERROR)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"sql-preflight {__version__}")
        raise typer.Exit()


def _lang_callback(value: Optional[str]) -> Optional[str]:
    from preflight.i18n import LanguageError, set_language

    if value:
        try:
            set_language(value)
        except LanguageError as exc:
            raise typer.BadParameter(str(exc)) from exc
    return value


@app.callback()
def main(
    version: Annotated[
        Optional[bool],
        typer.Option("--version", callback=_version_callback, is_eager=True, help=msg("Sürümü göster.", "Show the version.")),
    ] = None,
    lang: Annotated[
        Optional[str],
        typer.Option("--lang", callback=_lang_callback, is_eager=True, envvar=None,
                     help=msg("Mesaj dili: tr | en (ya da PREFLIGHT_LANG, .preflight.toml 'lang').", "Message language: tr | en (or PREFLIGHT_LANG, .preflight.toml 'lang').")),
    ] = None,
) -> None:
    pass


SnapshotOpt = Annotated[
    Optional[Path], typer.Option("--snapshot", help=msg("'preflight snapshot' ile alınmış JSON snapshot.", "JSON snapshot taken with 'preflight snapshot'."))
]
SearchPathOpt = Annotated[
    Optional[str], typer.Option("--search-path", help=msg("Nitelenmemiş tablo adları için şema sırası, ör. 'app,public'.", "Schema order for unqualified table names, e.g. 'app,public'."))
]
ImageOpt = Annotated[str, typer.Option("--shadow-image", help=msg("Gölge veritabanı için Docker imajı.", "Docker image for the shadow database."))]
ShadowDsnOpt = Annotated[Optional[str], typer.Option(
    "--shadow-dsn", envvar="PREFLIGHT_SHADOW_DSN",
    help=msg("Docker yerine kendi boş PostgreSQL 18 sunucunuzu gölge olarak kullan (süper kullanıcı; ortam değişkeni: PREFLIGHT_SHADOW_DSN).",
             "Use your own empty PostgreSQL 18 server as the shadow instead of Docker (superuser; environment variable: PREFLIGHT_SHADOW_DSN)."))]
ShadowExtOpt = Annotated[Optional[list[str]], typer.Option(
    "--shadow-allow-extension",
    help=msg("--shadow-dsn ile: güvenilir (trusted) olmayan bu eklentiyi (ör. postgis) süper kullanıcı olarak kur. "
             "Birden çok kez verilebilir. Yalnızca gölge sunucuyu siz yönetiyorsanız kullanın.",
             "With --shadow-dsn: install this untrusted extension (e.g. postgis) as superuser. "
             "Can be given more than once. Use only if you control the shadow server."))]
JsonOpt = Annotated[bool, typer.Option("--json", help=msg("Sonucu JSON olarak yazdır.", "Print the result as JSON."))]


@app.command()
def check(
    file: Annotated[str, typer.Argument(help=msg("Analiz edilecek .sql dosyası ('-' = standart girdi).", "The .sql file to analyze ('-' = standard input)."))],
    json_output: JsonOpt = False,
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[
        Optional[str],
        typer.Option("--dsn", help=msg("Canlıya salt-okunur bağlantı: EXPLAIN tahminleri (ve --snapshot yoksa snapshot) için.", "Read-only production connection: for EXPLAIN estimates (and the snapshot, without --snapshot).")),
    ] = None,
    shadow: Annotated[
        bool,
        typer.Option("--shadow", help=msg("Satır tahminlerini canlı yerine gölge veritabanında (Docker) yap.", "Estimate rows in the shadow database (Docker) instead of production.")),
    ] = False,
    search_path: SearchPathOpt = None,
    dsn_env: DsnEnvOpt = None,
    queries: Annotated[
        Optional[str],
        typer.Option("--queries", help=msg("Script öncesi/sonrası planları karşılaştırılacak sorgular (.sql, --shadow ile).", "Queries whose plans are compared before/after the script (.sql, with --shadow).")),
    ] = None,
    shadow_image: ImageOpt = "postgres:18",
    shadow_dsn: ShadowDsnOpt = None,
    shadow_allow_extension: ShadowExtOpt = None,
    verify_data: Annotated[bool, typer.Option(
        "--verify-data",
        help=msg("Kısıtların veriye uyup uymadığını canlıda say (SET NOT NULL, PRIMARY KEY, UNIQUE, FOREIGN KEY); "
                 "yalnızca sayı döner, tabloyu baştan sona okur. --dsn gerekir.",
                 "Count on production whether the data allows the constraints (SET NOT NULL, PRIMARY KEY, UNIQUE, "
                 "FOREIGN KEY); returns numbers only, reads the whole table. Needs --dsn."))] = False,
    verify_timeout: Annotated[float, typer.Option(
        "--verify-timeout", help=msg("--verify-data sorgusu başına zaman sınırı (sn).", "Time limit per --verify-data query (s)."))] = 30.0,
    verify_max_mb: Annotated[float, typer.Option(
        "--verify-max-mb", help=msg("--verify-data'nın bir çalıştırmada okuyabileceği toplam tablo boyutu (MB); aşan kontroller sayılmaz, 'doğrulanmadı' olur.",
                                    "Total table size --verify-data may read in one run (MB); checks beyond it are not counted and reported as not verified."))] = 10_240.0,
    fail_on: Annotated[
        str, typer.Option("--fail-on", help=msg("Bu risk seviyesinde çıkış kodu 1: red | yellow | never.", "Exit code 1 at this risk level: red | yellow | never."))
    ] = "never",
    config_path: Annotated[
        Optional[Path],
        typer.Option("--config", help=msg("Yapılandırma (eşikler, [ignore], [throughput]); varsayılan: ./.preflight.toml", "Configuration (thresholds, [ignore], [throughput]); default: ./.preflight.toml")),
    ] = None,
    sarif: Annotated[
        Optional[Path], typer.Option("--sarif", help=msg("Bulguları SARIF 2.1.0 olarak bu dosyaya da yaz.", "Also write the findings to this file as SARIF 2.1.0."))
    ] = None,
    codequality: Annotated[
        Optional[Path], typer.Option("--codequality", help=msg("Bulguları GitLab Code Quality JSON olarak yaz.", "Write the findings as GitLab Code Quality JSON."))
    ] = None,
) -> None:
    """SQL dosyasını analiz eder: etki, kilitler, migration riskleri ve 🟢/🟡/🔴 risk skoru."""
    from preflight.analyzers import LiveExplainSource, analyze_script
    from preflight.config import ConfigError, load_config
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        if fail_on not in ("red", "yellow", "never"):
            raise _Fail(msg("--fail-on şunlardan biri olmalı: red, yellow, never", "--fail-on must be one of: red, yellow, never"), EXIT_INPUT_ERROR)
        try:
            config = load_config(config_path, Path("."))
        except ConfigError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        dsn = _resolve_dsn(dsn, dsn_env)
        shadow = shadow or bool(shadow_dsn)
        sql, source = _read_sql(file)
        queries_sql = _read_sql(queries)[0] if queries else None
        if queries_sql and not shadow:
            raise _Fail(msg("--queries yalnızca --shadow ile kullanılabilir.", "--queries can only be used with --shadow."), EXIT_INPUT_ERROR)
        if verify_data and not dsn:   # before the snapshot: fail before touching production
            raise _Fail(msg("--verify-data için --dsn gerekir.", "--verify-data needs --dsn."), EXIT_INPUT_ERROR)
        snap = _snapshot(snapshot_path, dsn)
        schemas = _search_path(search_path) or config.search_path
        options = {"thresholds": config.thresholds, "accepted": config.ignore, "throughput": config.throughput}
        with contextlib.ExitStack() as stack:
            if verify_data:
                from preflight.analyzers.verify_data import DataVerifier

                options["data_verifier"] = DataVerifier(stack.enter_context(connect_readonly(dsn)), verify_timeout,
                                                        budget_mb=verify_max_mb)
            if shadow:
                if snap is None:
                    raise _Fail(msg("--shadow için --snapshot veya --dsn gerekir.", "--shadow needs --snapshot or --dsn."), EXIT_INPUT_ERROR)
                from preflight.shadow import ShadowExplainSource

                with _shadow(snap, shadow_image, shadow_dsn, shadow_allow_extension) as db:
                    result = analyze_script(sql, snap, ShadowExplainSource(db), schemas, queries_sql, **options)
            elif dsn:
                with connect_readonly(dsn) as conn:
                    result = analyze_script(sql, snap, LiveExplainSource(conn), schemas, **options)
            else:
                result = analyze_script(sql, snap, None, schemas, **options)

    if json_output:
        _write_stdout(dumps(check_report(result, source)))
    else:
        render_check(console, result, source)
    if sarif or codequality:
        from preflight.export import collect

        _write_exports(collect(source if file != "-" else "stdin.sql", result), sarif, codequality)
    if not result.parse.ok:
        raise typer.Exit(EXIT_INPUT_ERROR)
    from preflight.ci import should_fail

    if result.risk is not None and should_fail(result.risk.level, fail_on):
        raise typer.Exit(EXIT_RISK)


@app.command("plan-diff")
def plan_diff(
    queries: Annotated[str, typer.Argument(help=msg("Planları karşılaştırılacak sorgular (.sql).", "Queries whose plans are compared (.sql)."))],
    migration: Annotated[
        Optional[str], typer.Option("--migration", help=msg("Uygulanacak migration (.sql): önce/sonra karşılaştırılır.", "Migration to apply (.sql): before/after are compared."))
    ] = None,
    after: Annotated[
        Optional[str], typer.Option("--after", help=msg("Sorguların yeni sürümü (.sql): eski/yeni karşılaştırılır.", "New version of the queries (.sql): old/new are compared."))
    ] = None,
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[Optional[str], typer.Option("--dsn", help=msg("--snapshot yoksa snapshot'ın alınacağı canlı DB.", "Production DB to take the snapshot from, without --snapshot."))] = None,
    search_path: SearchPathOpt = None,
    show_plans: Annotated[bool, typer.Option("--show-plans", help=msg("Tüm planları göster.", "Show all plans."))] = False,
    json_output: JsonOpt = False,
    shadow_image: ImageOpt = "postgres:18",
    shadow_dsn: ShadowDsnOpt = None,
    shadow_allow_extension: ShadowExtOpt = None,
) -> None:
    """Gölge veritabanında baz plan ile yeni planı karşılaştırır ve gerilemeleri açıklar."""
    from preflight.analyzers.plan_compare import compare_migration, compare_rewrite

    console = _console()
    with _errors(console):
        if (migration is None) == (after is None):
            raise _Fail(msg("--migration veya --after seçeneklerinden tam olarak biri verilmeli.", "Give exactly one of --migration and --after."), EXIT_INPUT_ERROR)
        queries_sql, source = _read_sql(queries)
        other_sql, _ = _read_sql(migration or after)
        snap = _snapshot(snapshot_path, dsn)
        if snap is None:
            raise _Fail(msg("Gölge veritabanı için --snapshot veya --dsn gerekir.", "The shadow database needs --snapshot or --dsn."), EXIT_INPUT_ERROR)
        with _shadow(snap, shadow_image, shadow_dsn, shadow_allow_extension) as db:
            if migration is not None:
                report = compare_migration(db, queries_sql, other_sql, _search_path(search_path))
            else:
                report = compare_rewrite(db, queries_sql, other_sql)
    if json_output:
        _write_stdout(dumps(plan_report_json(report, source)))
    else:
        render_plan_report(console, report, show_plans=show_plans)


@app.command("shadow-verify")
def shadow_verify(
    queries: Annotated[str, typer.Argument(help=msg("Doğrulamada kullanılacak sorgular (.sql).", "Queries used for the verification (.sql)."))],
    dsn: Annotated[str, typer.Option("--dsn", help=msg("Canlıya salt-okunur bağlantı (yalnızca EXPLAIN).", "Read-only production connection (EXPLAIN only)."))],
    snapshot_path: SnapshotOpt = None,
    schema: Annotated[
        Optional[list[str]], typer.Option("--schema", "-s", help=msg("Snapshot için şema(lar) (tekrarlanabilir).", "Schema(s) for the snapshot (repeatable)."))
    ] = None,
    show_plans: Annotated[bool, typer.Option("--show-plans", help=msg("Tüm planları göster.", "Show all plans."))] = False,
    json_output: JsonOpt = False,
    shadow_image: ImageOpt = "postgres:18",
    shadow_dsn: ShadowDsnOpt = None,
    shadow_allow_extension: ShadowExtOpt = None,
) -> None:
    """Gölge veritabanının canlıyla aynı planları üretip üretmediğini ölçer."""
    from preflight.analyzers import LiveExplainSource
    from preflight.analyzers.plan_compare import verify_shadow
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        queries_sql, source = _read_sql(queries)
        snap = _snapshot(snapshot_path, dsn, schema or None)
        with _shadow(snap, shadow_image, shadow_dsn, shadow_allow_extension) as db, connect_readonly(dsn) as conn:
            report = verify_shadow(db, LiveExplainSource(conn), queries_sql)
    if json_output:
        _write_stdout(dumps(plan_report_json(report, source)))
    else:
        render_plan_report(console, report, show_plans=show_plans)


@app.command("setup-role")
def setup_role(
    role: Annotated[str, typer.Option("--role", help=msg("Oluşturulacak snapshot rolünün adı.", "Name of the snapshot role to create."))] = "preflight_ro",
    schema: Annotated[
        Optional[list[str]],
        typer.Option("--schema", "-s", help=msg("İstatistikleri verilecek şema(lar) (tekrarlanabilir; boşsa tümü).", "Schema(s) whose statistics are exposed (repeatable; all when empty).")),
    ] = None,
    output: Annotated[
        Optional[Path], typer.Option("--output", "-o", help=msg("SQL'in yazılacağı dosya (boşsa standart çıktı).", "File to write the SQL to (standard output when empty)."))
    ] = None,
    workload: Annotated[
        bool,
        typer.Option("--workload", help=msg("pg_stat_statements'ın DML girdilerini de ver (kilit etkisi tahmini için).", "Also expose the DML entries of pg_stat_statements (for lock impact estimates).")),
    ] = False,
    activity: Annotated[
        bool,
        typer.Option("--activity", help=msg("Oturumların transaction yaşını da ver ('preflight gate' için; sorgu metni yok).", "Also expose the transaction age of sessions (for 'preflight gate'; no query texts).")),
    ] = False,
) -> None:
    """En az yetkili snapshot rolü için SQL üretir: tablolarda SELECT yetkisi olmadan istatistik okur.

    SQL'i araç çalıştırmaz; bir yönetici inceleyip canlıda çalıştırır."""
    from preflight.metadata.role import RoleSqlError, setup_role_sql

    console = _console()
    try:
        script = setup_role_sql(role, schema, workload, activity)
    except RoleSqlError as exc:
        console.print(f"[red]✖ {escape(str(exc))}[/red]")
        raise typer.Exit(EXIT_INPUT_ERROR) from exc
    if output is None:
        _write_stdout(script.rstrip("\n"))
        return
    output.write_text(script, encoding="utf-8", newline="\n")
    console.print(msg(f"SQL yazıldı: [bold]{output}[/bold]. İnceleyip canlıda bir yönetici rolüyle çalıştırın.", f"SQL written: [bold]{output}[/bold]. Review it and run it in production with an administrator role."))


@app.command()
def snapshot(
    output: Annotated[Path, typer.Option("--output", "-o", help=msg("Snapshot'ın yazılacağı JSON dosyası.", "JSON file to write the snapshot to."))],
    dsn: Annotated[
        Optional[str],
        typer.Option("--dsn", help=msg("PostgreSQL bağlantı dizesi. Verilmezse PREFLIGHT_DSN ortam değişkeni kullanılır.", "PostgreSQL connection string. Defaults to the PREFLIGHT_DSN environment variable.")),
    ] = None,
    schema: Annotated[
        Optional[list[str]],
        typer.Option("--schema", "-s", help=msg("Yalnızca bu şema(lar)ı al (tekrarlanabilir).", "Only take these schema(s) (repeatable).")),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help=msg("Snapshot'ı standart çıktıya da yazdır.", "Also print the snapshot to standard output."))] = False,
    redact: Annotated[
        Optional[list[str]],
        typer.Option(
            "--redact",
            help=msg("Bu kolonların istatistiklerindeki örnek değerleri çıkar: 'şema.tablo.kolon' glob'u "
                 "(ör. '*.users.email', tümü için '*'). Snapshot CI'da paylaşılacaksa önerilir.", "Remove the sampled values from the statistics of these columns: a 'schema.table.column' glob "
"(e.g. '*.users.email', '*' for all). Recommended when the snapshot is shared in CI."),
        ),
    ] = None,
    no_auto_redact: Annotated[
        bool,
        typer.Option(
            "--no-auto-redact",
            help=msg("Adı hassas veri çağrıştıran kolonları (email, telefon, tc_kimlik, iban, adres, password, "
                     "token, ...) otomatik ayıklama.",
                     "Do not automatically redact columns whose names suggest sensitive data (email, phone, "
                     "national ID, IBAN, address, password, token, ...)."),
        ),
    ] = False,
) -> None:
    """Canlı veritabanından salt-okunur bağlantıyla şema + istatistik snapshot'ı alır."""
    from preflight.metadata import take_snapshot
    from preflight.metadata.redact import auto_redact_snapshot, redact_snapshot, scan_definitions, unmatched_patterns

    dsn = dsn or os.environ.get("PREFLIGHT_DSN")
    console = _console()
    if not dsn:
        console.print(msg("[red]✖ Bağlantı bilgisi yok: --dsn verin veya PREFLIGHT_DSN tanımlayın.[/red]", "[red]✖ No connection: give --dsn or set PREFLIGHT_DSN.[/red]"))
        raise typer.Exit(EXIT_INPUT_ERROR)
    with _errors(console):
        snap = take_snapshot(dsn, schemas=schema or None)
    auto_redacted = [] if no_auto_redact else auto_redact_snapshot(snap)
    secrets = scan_definitions(snap)
    if redact:
        redact_snapshot(snap, redact)
    snap.save(output)
    if json_output:
        _write_stdout(dumps(snap.to_dict()))
    else:
        render_snapshot_summary(console, snap, str(output))
    # in --json mode stdout is the snapshot itself, so messages go to stderr
    target = Console(stderr=True, highlight=False) if json_output else console
    for pattern in unmatched_patterns(snap, redact or []):
        target.print(msg(f"[yellow]⚠ --redact '{escape(pattern)}' hiçbir kolona uymuyor; bu kalıpla hiçbir değer çıkarılmadı. Biçim: şema.tablo.kolon[/yellow]",
                         f"[yellow]⚠ --redact '{escape(pattern)}' matches no column; no values were removed for it. Format: schema.table.column[/yellow]"))
    if auto_redacted:
        target.print(msg(f"🔒 Hassas görünen {len(auto_redacted)} kolonun örnek değerleri otomatik çıkarıldı "
                         "(kapatmak için --no-auto-redact).",
                         f"🔒 Sampled values of {len(auto_redacted)} sensitive-looking column(s) were removed "
                         "automatically (turn off with --no-auto-redact)."))
    if secrets:
        target.print(msg(f"[yellow]⚠ Şu tanımlar parola ya da anahtar içeriyor olabilir: {', '.join(secrets)}. "
                         "Snapshot'ı paylaşmadan önce kontrol edin.[/yellow]",
                         f"[yellow]⚠ These definitions may contain a password or key: {', '.join(secrets)}. "
                         "Check before sharing the snapshot.[/yellow]"))
    if "*" not in (redact or []):   # "*" redacts everything, even next to other patterns
        target.print(
            msg("[yellow]⚠ Snapshot, pg_stats'tan örneklenmiş gerçek değerler içerir (most_common_vals, "
                "histogram_bounds). Adı ve biçimi tanınmayan kişisel veri (ör. serbest metindeki isimler) kalabilir; onları --redact ile ayıklayın; "
                "--redact '*' tüm örnek değerleri çıkarır.[/yellow]",
                "[yellow]⚠ The snapshot contains real values sampled by pg_stats (most_common_vals, "
                "histogram_bounds). Personal data whose name and format are not recognized (e.g. names in free text) may remain; strip it with --redact; "
                "--redact '*' removes all sampled values.[/yellow]"))


@app.command()
def gate(
    file: Annotated[str, typer.Argument(help=msg("Çalıştırılacak migration (.sql).", "Migration to run (.sql)."))],
    dsn: Annotated[Optional[str], typer.Option("--dsn", help=msg("Canlıya salt-okunur bağlantı.", "Read-only production connection."))] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    search_path: SearchPathOpt = None,
    lock_timeout: Annotated[
        float, typer.Option("--lock-timeout", help=msg("Migration'da kullanılacak lock_timeout (sn).", "lock_timeout the migration will use (s)."))
    ] = 2.0,
    samples: Annotated[int, typer.Option("--samples", help=msg("pg_locks kaç kez örneklensin.", "How many times pg_locks is sampled."))] = 3,
    interval: Annotated[float, typer.Option("--interval", help=msg("Örnekler arası süre (sn).", "Time between samples (s)."))] = 1.0,
    config_path: Annotated[
        Optional[Path],
        typer.Option("--config", help=msg("Yapılandırma ([thresholds] busy_sessions_yellow, search_path, lang); varsayılan: ./.preflight.toml", "Configuration ([thresholds] busy_sessions_yellow, search_path, lang); default: ./.preflight.toml")),
    ] = None,
    allow_unknown: Annotated[
        bool, typer.Option("--allow-unknown", help=msg("Kilitleri bilinmeyen ifadeler (ör. DO bloğu) çıkış kodunu 1 yapmasın; yine listelenirler.", "Do not exit with 1 for statements whose locks are unknown (e.g. a DO block); they are still listed."))
    ] = False,
    json_output: JsonOpt = False,
) -> None:
    """Dağıtım anı kontrolü: migration'ın kilitlerini şu an tutan uzun transaction'lar var mı?

    Çıkış kodu 0: şimdi çalıştırılabilir; 1: bekleyin (engelleyen oturumlar var) ya da bazı ifadelerin kilitleri bilinmiyor."""
    from preflight.analyzers.pipeline import analyze_script
    from preflight.common import to_jsonable
    from preflight.config import ConfigError, load_config
    from preflight.gate import check_gate
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        try:
            config = load_config(config_path, Path("."))
        except ConfigError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        dsn = _resolve_dsn(dsn, dsn_env) or os.environ.get("PREFLIGHT_DSN")
        if not dsn:
            raise _Fail(msg("Canlıya bağlantı gerekir: --dsn, --dsn-env veya PREFLIGHT_DSN.", "A production connection is needed: --dsn, --dsn-env or PREFLIGHT_DSN."), EXIT_INPUT_ERROR)
        sql, _ = _read_sql(file)
        snap = _snapshot(snapshot_path, dsn)
        analysis = analyze_script(sql, snap, search_path=_search_path(search_path) or config.search_path)
        if not analysis.parse.ok:       # nothing was analyzed: "go" would be a guess
            err = analysis.parse.errors[0]
            raise _Fail(msg(f"{err.message} (satır {err.line})", f"{err.message} (line {err.line})"), EXIT_INPUT_ERROR)
        with connect_readonly(dsn) as conn:
            report = check_gate(conn, analysis, samples=samples, interval=interval, lock_timeout_s=lock_timeout,
                                busy_sessions=config.thresholds.busy_sessions_yellow, allow_unknown=allow_unknown)
    if json_output:
        _write_stdout(dumps(to_jsonable(report)))
    else:
        verdict = {
            "go": msg("[green]✔ ŞİMDİ ÇALIŞTIRILABİLİR[/green]", "[green]✔ SAFE TO RUN NOW[/green]"),
            "wait": msg("[red]✖ BEKLEYİN[/red]", "[red]✖ WAIT[/red]"),
            "unknown": msg("[yellow]? TAM KONTROL EDİLEMEDİ[/yellow]", "[yellow]? NOT FULLY CHECKED[/yellow]"),
        }[report.verdict]
        if report.verdict == "go" and report.unchecked:
            verdict = msg("[yellow]✔ BİLİNEN KİLİTLER İÇİN ENGEL YOK[/yellow]", "[yellow]✔ NOTHING BLOCKS THE KNOWN LOCKS[/yellow]")
        console.print(verdict + msg(f"  ({len(report.needed)} tablo/indeks, {report.sampled_seconds:.0f} sn örneklendi)", f"  ({len(report.needed)} tables/indexes, sampled for {report.sampled_seconds:.0f} s)"))
        for b in report.blockers:
            s = b.session
            who = f"{s.usename or '?'} / {s.application_name or '-'} / {s.state or '?'}" if s else msg("oturum bilgisi gizli", "session details hidden")
            age = msg(f", transaction {s.xact_age:,.0f} sn", f", transaction {s.xact_age:,.0f} s") if s and s.xact_age is not None else ""
            queue = msg(" (kuyrukta bekliyor)", " (waiting in the queue)") if not b.granted else ""
            wants, needs = ("isteyebilir", "may need") if b.may_be_pruned else ("istiyor", "needs")
            if b.prepared is not None:
                console.print(msg(f"  • prepared transaction '{b.prepared}': {b.table} üzerinde {b.held_mode}; migration "
                                  f"{b.needed_mode} {wants} (COMMIT PREPARED / ROLLBACK PREPARED edilene kadar sürer)",
                                  f"  • prepared transaction '{b.prepared}': {b.held_mode} on {b.table}; the migration {needs} "
                                  f"{b.needed_mode} (held until COMMIT PREPARED / ROLLBACK PREPARED)"))
                continue
            console.print(msg(f"  • pid {b.pid}: {b.table} üzerinde {b.held_mode}{queue}; migration {b.needed_mode} "
                          f"{wants} ({who}{age})", f"  • pid {b.pid}: {b.held_mode} on {b.table}{queue}; the migration {needs} {b.needed_mode} "
f"({who}{age})"))
        for s in report.old_transactions:
            console.print(msg(f"  • pid {s.pid}: {s.xact_age:,.0f} sn'dir açık transaction ({s.usename or '?'} / "
                          f"{s.state or '?'}); CONCURRENTLY bunu bekler", f"  • pid {s.pid}: transaction open for {s.xact_age:,.0f} s ({s.usename or '?'} / "
f"{s.state or '?'}); CONCURRENTLY waits for it"))
        for u in report.unchecked:
            console.print(f"[yellow]  • #{u.index} {escape(u.statement_type)}: {escape(u.reason)}[/yellow]")
        for note in report.notes:
            console.print(f"[yellow]⚠ {escape(note.message)}[/yellow]")
        for line in report.advice:
            console.print(f"[dim]→ {line}[/dim]")
    if report.verdict != "go":
        raise typer.Exit(EXIT_RISK)


@app.command()
def calibrate(
    dsn: Annotated[Optional[str], typer.Option("--dsn", help=msg("Canlıya salt-okunur bağlantı.", "Read-only production connection."))] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    safety_factor: Annotated[
        float, typer.Option("--safety-factor", help=msg("Önerilen değer = medyan hız × bu katsayı.", "Suggested value = median rate × this factor."))
    ] = 0.5,
    json_output: JsonOpt = False,
) -> None:
    """[throughput] değerlerini canlının geçmişinden önerir (pg_stat_statements'taki geçmiş DDL ve DML)."""
    from preflight.calibrate import calibrate as run_calibration
    from preflight.common import to_jsonable
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        dsn = _resolve_dsn(dsn, dsn_env) or os.environ.get("PREFLIGHT_DSN")
        if not dsn:
            raise _Fail(msg("Canlıya bağlantı gerekir: --dsn, --dsn-env veya PREFLIGHT_DSN.", "A production connection is needed: --dsn, --dsn-env or PREFLIGHT_DSN."), EXIT_INPUT_ERROR)
        if not 0 < safety_factor <= 1:
            raise _Fail(msg("--safety-factor 0 ile 1 arasında olmalı.", "--safety-factor must be between 0 and 1."), EXIT_INPUT_ERROR)
        snap = _snapshot(snapshot_path, dsn)
        with connect_readonly(dsn) as conn:
            report = run_calibration(conn, snap, safety_factor)
    if json_output:
        _write_stdout(dumps(to_jsonable(report) | {"toml": report.toml()}))
        return
    for key, default in report.defaults.items():
        samples = [s for s in report.samples if s.field == key]
        if not samples:
            console.print(msg(f"  {key}: örnek yok (varsayılan {default:,.0f} kalır)", f"  {key}: no samples (the default {default:,.0f} stays)"))
            continue
        tables = ", ".join(sorted({s.table for s in samples})[:3])
        console.print(msg(f"  {key}: {len(samples)} örnek ({tables}) → önerilen {report.suggested[key]:,.0f} "
                      f"(varsayılan {default:,.0f})", f"  {key}: {len(samples)} samples ({tables}) → suggested {report.suggested[key]:,.0f} "
f"(default {default:,.0f})"))
    for note in report.notes:
        style = "yellow" if note.severity.value == "warning" else "dim"
        console.print(f"[{style}]• {escape(note.message)}[/{style}]")
    if report.suggested:
        console.print(msg("\n.preflight.toml için:\n", "\nFor .preflight.toml:\n"))
        _write_stdout(report.toml())


@app.command()
def rollback(
    file: Annotated[str, typer.Argument(help=msg("Geri alma betiği üretilecek SQL dosyası (UPDATE / DELETE).", "SQL file to generate a rollback script for (UPDATE / DELETE)."))],
    dsn: Annotated[Optional[str], typer.Option("--dsn", help=msg("Canlıya salt-okunur bağlantı.", "Read-only production connection."))] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    out: Annotated[
        Path, typer.Option("--out", "-o", help=msg("Çıktı dizini (rollback.sql + backup.json).", "Output directory (rollback.sql + backup.json)."))
    ] = Path(".preflight-rollback"),
    max_rows: Annotated[int, typer.Option("--max-rows", help=msg("İfade başına en fazla yedeklenecek satır.", "Maximum number of rows to back up per statement."))] = 10_000,
    search_path: SearchPathOpt = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help=msg("Satır okuma onayını sorma.", "Do not ask for confirmation before reading rows."))] = False,
    json_output: JsonOpt = False,
) -> None:
    """IDE modu: ifadenin değiştireceği satırları canlıdan (salt-okunur) yedekler ve geri alma betiği üretir.

    Bu, aracın canlıdan satır verisi okuduğu tek komuttur. Üretilen betik çalıştırılmaz."""
    from preflight.analyzers.resolver import Resolver
    from preflight.analyzers.rollback import RollbackBuilder
    from preflight.common import to_jsonable, write_private
    from preflight.metadata import connect_readonly
    from preflight.parser import parse

    console = _console()
    with _errors(console):
        dsn = _resolve_dsn(dsn, dsn_env)
        if not dsn:
            raise _Fail(msg("Geri alma için canlıya bağlantı gerekir: --dsn veya --dsn-env verin.", "A rollback needs a production connection: give --dsn or --dsn-env."), EXIT_INPUT_ERROR)
        sql, source = _read_sql(file)
        parsed = parse(sql)
        if not parsed.ok:
            err = parsed.errors[0]
            raise _Fail(msg(f"{err.message} (satır {err.line})", f"{err.message} (line {err.line})"), EXIT_INPUT_ERROR)
        if out.is_symlink():   # checked before reading production: the backup must not go elsewhere
            raise _Fail(msg(f"{out} bir sembolik bağlantı; yedek oraya yazılmaz.",
                            f"{out} is a symbolic link; the backup is not written there."), EXIT_INPUT_ERROR)
        if not yes and not typer.confirm(
            msg("Bu işlem, ifadenin değiştireceği satırları canlı veritabanından OKUR (salt-okunur bağlantı) ve "
            f"yedeği {out} dizinine yazar. Devam edilsin mi?", "This READS the rows the statement will change from the production database (read-only connection) and "
f"writes the backup to the {out} directory. Continue?"), default=False):
            raise typer.Exit(EXIT_OK)
        snap = _snapshot(snapshot_path, dsn)
        with connect_readonly(dsn) as conn:
            builder = RollbackBuilder(conn, snap, Resolver(snap, _search_path(search_path)), max_rows)
            package = builder.build(parsed.statements)

        # The backup holds production rows: keep it out of version control and private (directory 0700,
        # files created 0600 - never readable by others, not even between write and chmod; no symlinks).
        out.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            os.chmod(out, 0o700)   # mkdir's mode does nothing for a directory that already exists
        write_private(out / ".gitignore", "*\n")
        script_path, backup_path = out / "rollback.sql", out / "backup.json"
        write_private(script_path, package.script)
        write_private(backup_path, dumps(to_jsonable(package)))

    if json_output:
        _write_stdout(dumps({"script": str(script_path), "backup": str(backup_path),
                             "plans": [{"statement_index": p.statement_index, "statement_type": p.statement_type,
                                        "line": p.line, "supported": p.supported, "rows": p.row_count,
                                        "notes": to_jsonable(p.notes)} for p in package.plans],
                             "notes": to_jsonable(package.notes)}))
        return
    for plan in package.plans:
        mark = "✔" if plan.supported else "✖"
        console.print(msg(f"{mark} #{plan.statement_index} {plan.statement_type} (satır {plan.line}): ", f"{mark} #{plan.statement_index} {plan.statement_type} (line {plan.line}): ")
                      + (msg(f"{plan.row_count} satır yedeklendi", f"{plan.row_count} rows backed up") if plan.supported else msg("geri alınamaz", "cannot be rolled back")))
        for note in plan.notes:
            console.print(f"   [yellow]⚠ {escape(note.message)}[/yellow]")
    for note in package.notes:
        console.print(f"[yellow]⚠ {escape(note.message)}[/yellow]")
    console.print(msg(f"Geri alma betiği: [bold]{script_path}[/bold]  ·  yedek: {backup_path}", f"Rollback script: [bold]{script_path}[/bold]  ·  backup: {backup_path}"))
    console.print(msg("[dim]Yedek canlı veri içerir; dizine .gitignore eklendi. Betik otomatik çalıştırılmaz.[/dim]", "[dim]The backup contains production data; a .gitignore was added to the directory. The script is not run automatically.[/dim]"))


@app.command()
def ci(
    files: Annotated[
        Optional[list[str]],
        typer.Argument(help=msg("Analiz edilecek SQL dosyaları. Verilmezse --base-ref'ten bu yana değişenler bulunur.", "SQL files to analyze. Without them, the files changed since --base-ref are used.")),
    ] = None,
    base_ref: Annotated[
        Optional[str], typer.Option("--base-ref", help=msg("Değişen dosyalar bu referansla karşılaştırılarak bulunur.", "Changed files are found by comparing with this reference."))
    ] = None,
    config_path: Annotated[
        Optional[Path], typer.Option("--config", help=msg("Yapılandırma dosyası (varsayılan: .preflight.toml).", "Configuration file (default: .preflight.toml)."))
    ] = None,
    root: Annotated[Path, typer.Option("--root", help=msg("Depo kök dizini.", "Repository root directory."))] = Path("."),
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[
        Optional[str], typer.Option("--dsn", help=msg("--snapshot yoksa snapshot için canlı DB (önerilmez; bkz. README).", "Production DB for the snapshot, without --snapshot (not recommended; see README)."))
    ] = None,
    dsn_env: DsnEnvOpt = None,
    shadow: Annotated[
        Optional[bool], typer.Option("--shadow/--no-shadow", help=msg("Gölge veritabanı kullan (varsayılan: yapılandırma).", "Use the shadow database (default: configuration)."))
    ] = None,
    shadow_dsn: ShadowDsnOpt = None,
    shadow_allow_extension: ShadowExtOpt = None,
    queries: Annotated[Optional[str], typer.Option("--queries", help=msg("Kritik sorgular (.sql).", "Critical queries (.sql)."))] = None,
    fail_on: Annotated[Optional[str], typer.Option("--fail-on", help="red | yellow | never")] = None,
    json_out: Annotated[Optional[Path], typer.Option("--json-out", help=msg("JSON raporun yazılacağı dosya.", "File to write the JSON report to."))] = None,
    sarif_out: Annotated[Optional[Path], typer.Option("--sarif-out", help="SARIF 2.1.0 (GitHub code scanning).")] = None,
    codequality_out: Annotated[
        Optional[Path], typer.Option("--codequality-out", help="GitLab Code Quality JSON (merge request).")
    ] = None,
    markdown_out: Annotated[
        Optional[Path], typer.Option("--markdown-out", help=msg("Markdown raporun yazılacağı dosya.", "File to write the Markdown report to."))
    ] = None,
    github: Annotated[
        bool, typer.Option("--github", help=msg("GitHub Actions: job özeti, step çıktıları ve PR yorumu.", "GitHub Actions: job summary, step outputs and PR comment."))
    ] = False,
    comment: Annotated[
        bool, typer.Option("--comment/--no-comment", help=msg("--github ile PR'a rapor yorumu yaz/güncelle.", "With --github, write/update the report comment on the PR."))
    ] = True,
    filter_files: Annotated[
        bool, typer.Option("--filter", help=msg("Verilen dosyalardan yalnızca yapılandırmanın seçtiklerini (include / exclude / [[generate]]) analiz et; pre-commit için.",
                                                "Of the given files, analyze only those the configuration selects (include / exclude / [[generate]]); for pre-commit."))
    ] = False,
) -> None:
    """CI modu: değişen SQL dosyalarını analiz eder, rapor üretir; risk eşiği aşılırsa çıkış kodu 1."""
    from preflight.analyzers import LiveExplainSource
    from preflight.ci import CiError, discover_files, run_ci
    from preflight.common import to_jsonable
    from preflight.config import ConfigError, load_config
    from preflight.github import GitHubClient, GitHubContext, GitHubError, write_outputs, write_step_summary
    from preflight.metadata import connect_readonly
    from preflight.report_md import COMMENT_MARKER, render

    console = _console()
    with _errors(console):
        dsn = _resolve_dsn(dsn, dsn_env)
        try:
            config = load_config(config_path, root)
        except ConfigError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        if fail_on is not None:
            if fail_on not in ("red", "yellow", "never"):
                raise _Fail(msg("--fail-on şunlardan biri olmalı: red, yellow, never", "--fail-on must be one of: red, yellow, never"), EXIT_INPUT_ERROR)
            config.fail_on = fail_on
        if shadow is not None:
            config.shadow = shadow
        elif shadow_dsn:
            config.shadow = True
        if queries is not None:
            config.queries = queries
        try:
            selected = discover_files(config, root, files, base_ref, filter_explicit=filter_files)
        except CiError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        queries_sql = _read_sql(str(root / config.queries))[0] if config.queries and selected else None
        snap = _snapshot(snapshot_path, dsn) if selected else None

        # [[generate]] commands come from the PR: they get neither the variable --dsn-env names nor any
        # variable that holds this run's production or shadow DSN
        hidden = {"hidden_env_names": [dsn_env] if dsn_env else [],
                  "hidden_env_values": [v for v in (dsn, shadow_dsn) if v]}
        if selected and snap is not None and config.shadow:
            from preflight.shadow import ShadowExplainSource

            with _shadow(snap, config.shadow_image, shadow_dsn, shadow_allow_extension) as db:
                report = run_ci(selected, root, config, snap, ShadowExplainSource(db), queries_sql, **hidden)
        elif selected and dsn:
            with connect_readonly(dsn) as conn:
                report = run_ci(selected, root, config, snap, LiveExplainSource(conn), queries_sql, **hidden)
        else:
            report = run_ci(selected, root, config, snap, None, queries_sql, **hidden)

    gh = GitHubContext.from_env() if github else None
    markdown = render(report, run_url=gh.run_url if gh else None)
    if json_out:
        json_out.write_text(dumps(to_jsonable(report)), encoding="utf-8")
    if markdown_out:
        markdown_out.write_text(markdown, encoding="utf-8")
    if sarif_out or codequality_out:
        from preflight.export import collect

        findings = [f for fr in report.files for f in collect(fr.path, fr.analysis, fr.error)]
        _write_exports(findings, sarif_out, codequality_out)

    level = report.risk.level
    console.print(msg(f"{level.emoji} [bold]{level.label}[/bold] — {len(report.files)} dosya, {report.statement_count} ifade"
                  f" (eşik: {report.fail_on})", f"{level.emoji} [bold]{level.label}[/bold] — {count(len(report.files), "file")}, {count(report.statement_count, "statement")}"
f" (threshold: {report.fail_on})"))
    for reason in report.risk.reasons[:15]:
        console.print(f"  {reason.level.emoji} {reason.message}")
    if len(report.risk.reasons) > 15:
        console.print(msg(f"  … ve {len(report.risk.reasons) - 15} gerekçe daha (tamamı raporda)", f"  … and {count(len(report.risk.reasons) - 15, "more reason")} (all of them in the report)"))

    if gh is not None:
        write_step_summary(markdown)
        write_outputs({"risk-level": level.value, "failed": str(report.failed).lower()})
        if comment and gh.can_comment:
            try:
                client = GitHubClient(gh.token, gh.repository, gh.api_url, comment_author=gh.comment_author)
                if report.files or client.find_comment(gh.pr_number, COMMENT_MARKER):
                    action, url = client.upsert_comment(gh.pr_number, markdown, COMMENT_MARKER)
                    if client.ambiguous_authors:
                        console.print(msg(
                            f"[yellow]⚠ Birden çok bot hesabının rapor yorumu var ({', '.join(client.ambiguous_authors)}); "
                            "hangisinin güncelleneceği tahmin edildi. Hesabı belirtin: comment-author / "
                            "PREFLIGHT_COMMENT_AUTHOR.[/yellow]",
                            f"[yellow]⚠ Several bot accounts have a report comment ({', '.join(client.ambiguous_authors)}); "
                            "which one to update was guessed. Name the account: comment-author / "
                            "PREFLIGHT_COMMENT_AUTHOR.[/yellow]"))
                    console.print(msg(f"PR yorumu {'güncellendi' if action == 'updated' else 'eklendi'}: {url}", f"PR comment {'updated' if action == 'updated' else 'added'}: {url}"))
            except GitHubError as exc:
                # Commenting is best effort: the job summary and the exit code still carry the result.
                console.print(msg(f"[yellow]⚠ PR yorumu yazılamadı: {escape(str(exc))}[/yellow]", f"[yellow]⚠ Could not write the PR comment: {escape(str(exc))}[/yellow]"))
        elif comment:
            console.print(msg("[dim]PR yorumu atlandı (token, depo veya PR numarası yok).[/dim]", "[dim]PR comment skipped (no token, repository or PR number).[/dim]"))
    if report.failed:
        raise typer.Exit(EXIT_RISK)


if __name__ == "__main__":  # pragma: no cover
    app()


# Command help in English (PREFLIGHT_LANG=en; read when the CLI is built).
check.__doc__ = msg(check.__doc__, "Analyzes an SQL file: impact, locks, migration risks and a 🟢/🟡/🔴 risk score.")
plan_diff.__doc__ = msg(plan_diff.__doc__, "Compares the baseline plan with the new plan in the shadow database and explains regressions.")
shadow_verify.__doc__ = msg(shadow_verify.__doc__, "Measures whether the shadow database produces the same plans as production.")
setup_role.__doc__ = msg(setup_role.__doc__, """Generates SQL for a least-privilege snapshot role: reads statistics without SELECT on any table.

    The tool does not run the SQL; an administrator reviews it and runs it in production.""")
snapshot.__doc__ = msg(snapshot.__doc__, "Takes a schema + statistics snapshot of the production database over a read-only connection.")
gate.__doc__ = msg(gate.__doc__, """Deploy-time check: are long transactions holding the migration's locks right now?

    Exit code 0: safe to run now; 1: wait (blocking sessions exist).""")
calibrate.__doc__ = msg(calibrate.__doc__, "Suggests [throughput] values from production's history (past DDL and DML in pg_stat_statements).")
rollback.__doc__ = msg(rollback.__doc__, """IDE mode: backs up the rows a statement will change from production (read-only) and generates a rollback script.

    This is the only command that reads row data from production. The generated script is not run.""")
ci.__doc__ = msg(ci.__doc__, "CI mode: analyzes the changed SQL files and writes reports; exit code 1 when the risk threshold is exceeded.")
