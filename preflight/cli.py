"""Command line entry point: ``preflight``."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import Annotated, Iterator, Optional

import typer
from rich.console import Console

from preflight import __version__
from preflight.output import (
    check_report,
    dumps,
    plan_report_json,
    render_check,
    render_plan_report,
    render_snapshot_summary,
)

app = typer.Typer(
    name="preflight",
    help="SQL PreFlight: SQL ifadelerinin canlı veritabanındaki etkisini canlı veriye dokunmadan simüle eder.",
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
    # A console whose code page cannot encode the risk emoji (e.g. cp1254 on Windows) would
    # otherwise crash with UnicodeEncodeError after the analysis is done; degrade to '?'.
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):  # pragma: no cover - detached / closed streams
                pass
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
        raise _Fail(f"Dosya okunamadı: {path} ({exc})", EXIT_INPUT_ERROR) from exc


def _search_path(value: str | None) -> list[str] | None:
    return [s.strip() for s in value.split(",") if s.strip()] if value else None


def _resolve_dsn(dsn: str | None, dsn_env: str | None) -> str | None:
    """``--dsn-env NAME`` reads the DSN from an environment variable, so passwords do not
    appear on the command line (visible in process lists); used by the VS Code extension."""
    if dsn_env:
        value = os.environ.get(dsn_env)
        if not value:
            raise _Fail(f"{dsn_env} ortam değişkeni tanımlı değil.", EXIT_INPUT_ERROR)
        return value
    return dsn


DsnEnvOpt = Annotated[
    Optional[str], typer.Option("--dsn-env", help="Bağlantı dizesini bu ortam değişkeninden oku (komut satırında görünmez).")
]


def _snapshot(snapshot_path: Path | None, dsn: str | None, schemas: list[str] | None = None):
    from preflight.metadata import Snapshot, take_snapshot

    if snapshot_path is not None:
        try:
            return Snapshot.load(snapshot_path)
        except (OSError, ValueError, KeyError) as exc:
            raise _Fail(f"Snapshot okunamadı: {snapshot_path} ({exc})", EXIT_INPUT_ERROR) from exc
    if dsn:
        return take_snapshot(dsn, schemas=schemas)
    return None


@contextlib.contextmanager
def _shadow(snap, image: str) -> Iterator[object]:
    from preflight.shadow import ShadowDatabase, ShadowServer, ShadowServerError

    try:
        with ShadowServer(image) as server:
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

    from preflight.metadata import ReadOnlyViolation

    try:
        yield
    except _Fail as exc:
        console.print(f"[red]✖ {exc}[/red]")
        raise typer.Exit(exc.code)
    except ReadOnlyViolation as exc:
        console.print(f"[red]✖ {exc}[/red]")
        raise typer.Exit(EXIT_CONNECTION_ERROR)
    except psycopg.Error as exc:
        console.print(f"[red]✖ Veritabanı hatası: {exc}[/red]")
        raise typer.Exit(EXIT_CONNECTION_ERROR)
    except ValueError as exc:
        console.print(f"[red]✖ {exc}[/red]")
        raise typer.Exit(EXIT_INPUT_ERROR)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"sql-preflight {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        Optional[bool],
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Sürümü göster."),
    ] = None,
) -> None:
    pass


SnapshotOpt = Annotated[
    Optional[Path], typer.Option("--snapshot", help="'preflight snapshot' ile alınmış JSON snapshot.")
]
SearchPathOpt = Annotated[
    Optional[str], typer.Option("--search-path", help="Nitelenmemiş tablo adları için şema sırası, ör. 'app,public'.")
]
ImageOpt = Annotated[str, typer.Option("--shadow-image", help="Gölge veritabanı için Docker imajı.")]
JsonOpt = Annotated[bool, typer.Option("--json", help="Sonucu JSON olarak yazdır.")]


@app.command()
def check(
    file: Annotated[str, typer.Argument(help="Analiz edilecek .sql dosyası ('-' = standart girdi).")],
    json_output: JsonOpt = False,
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[
        Optional[str],
        typer.Option("--dsn", help="Canlıya salt-okunur bağlantı: EXPLAIN tahminleri (ve --snapshot yoksa snapshot) için."),
    ] = None,
    shadow: Annotated[
        bool,
        typer.Option("--shadow", help="Satır tahminlerini canlı yerine gölge veritabanında (Docker) yap."),
    ] = False,
    search_path: SearchPathOpt = None,
    dsn_env: DsnEnvOpt = None,
    queries: Annotated[
        Optional[str],
        typer.Option("--queries", help="Script öncesi/sonrası planları karşılaştırılacak sorgular (.sql, --shadow ile)."),
    ] = None,
    shadow_image: ImageOpt = "postgres:18",
    fail_on: Annotated[
        str, typer.Option("--fail-on", help="Bu risk seviyesinde çıkış kodu 1: red | yellow | never.")
    ] = "never",
    config_path: Annotated[
        Optional[Path],
        typer.Option("--config", help="Yapılandırma (eşikler, [ignore], [throughput]); varsayılan: ./.preflight.toml"),
    ] = None,
    sarif: Annotated[
        Optional[Path], typer.Option("--sarif", help="Bulguları SARIF 2.1.0 olarak bu dosyaya da yaz.")
    ] = None,
    codequality: Annotated[
        Optional[Path], typer.Option("--codequality", help="Bulguları GitLab Code Quality JSON olarak yaz.")
    ] = None,
) -> None:
    """SQL dosyasını analiz eder: etki, kilitler, migration riskleri ve 🟢/🟡/🔴 risk skoru."""
    from preflight.analyzers import LiveExplainSource, analyze_script
    from preflight.config import ConfigError, load_config
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        if fail_on not in ("red", "yellow", "never"):
            raise _Fail("--fail-on şunlardan biri olmalı: red, yellow, never", EXIT_INPUT_ERROR)
        try:
            config = load_config(config_path, Path("."))
        except ConfigError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        dsn = _resolve_dsn(dsn, dsn_env)
        sql, source = _read_sql(file)
        queries_sql = _read_sql(queries)[0] if queries else None
        if queries_sql and not shadow:
            raise _Fail("--queries yalnızca --shadow ile kullanılabilir.", EXIT_INPUT_ERROR)
        snap = _snapshot(snapshot_path, dsn)
        schemas = _search_path(search_path) or config.search_path
        options = {"thresholds": config.thresholds, "accepted": config.ignore, "throughput": config.throughput}
        if shadow:
            if snap is None:
                raise _Fail("--shadow için --snapshot veya --dsn gerekir.", EXIT_INPUT_ERROR)
            from preflight.shadow import ShadowExplainSource

            with _shadow(snap, shadow_image) as db:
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
    queries: Annotated[str, typer.Argument(help="Planları karşılaştırılacak sorgular (.sql).")],
    migration: Annotated[
        Optional[str], typer.Option("--migration", help="Uygulanacak migration (.sql): önce/sonra karşılaştırılır.")
    ] = None,
    after: Annotated[
        Optional[str], typer.Option("--after", help="Sorguların yeni sürümü (.sql): eski/yeni karşılaştırılır.")
    ] = None,
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[Optional[str], typer.Option("--dsn", help="--snapshot yoksa snapshot'ın alınacağı canlı DB.")] = None,
    search_path: SearchPathOpt = None,
    show_plans: Annotated[bool, typer.Option("--show-plans", help="Tüm planları göster.")] = False,
    json_output: JsonOpt = False,
    shadow_image: ImageOpt = "postgres:18",
) -> None:
    """Gölge veritabanında baz plan ile yeni planı karşılaştırır ve gerilemeleri açıklar."""
    from preflight.analyzers.plan_compare import compare_migration, compare_rewrite

    console = _console()
    with _errors(console):
        if (migration is None) == (after is None):
            raise _Fail("--migration veya --after seçeneklerinden tam olarak biri verilmeli.", EXIT_INPUT_ERROR)
        queries_sql, source = _read_sql(queries)
        other_sql, _ = _read_sql(migration or after)
        snap = _snapshot(snapshot_path, dsn)
        if snap is None:
            raise _Fail("Gölge veritabanı için --snapshot veya --dsn gerekir.", EXIT_INPUT_ERROR)
        with _shadow(snap, shadow_image) as db:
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
    queries: Annotated[str, typer.Argument(help="Doğrulamada kullanılacak sorgular (.sql).")],
    dsn: Annotated[str, typer.Option("--dsn", help="Canlıya salt-okunur bağlantı (yalnızca EXPLAIN).")],
    snapshot_path: SnapshotOpt = None,
    schema: Annotated[
        Optional[list[str]], typer.Option("--schema", "-s", help="Snapshot için şema(lar) (tekrarlanabilir).")
    ] = None,
    show_plans: Annotated[bool, typer.Option("--show-plans", help="Tüm planları göster.")] = False,
    json_output: JsonOpt = False,
    shadow_image: ImageOpt = "postgres:18",
) -> None:
    """Gölge veritabanının canlıyla aynı planları üretip üretmediğini ölçer."""
    from preflight.analyzers import LiveExplainSource
    from preflight.analyzers.plan_compare import verify_shadow
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        queries_sql, source = _read_sql(queries)
        snap = _snapshot(snapshot_path, dsn, schema or None)
        with _shadow(snap, shadow_image) as db, connect_readonly(dsn) as conn:
            report = verify_shadow(db, LiveExplainSource(conn), queries_sql)
    if json_output:
        _write_stdout(dumps(plan_report_json(report, source)))
    else:
        render_plan_report(console, report, show_plans=show_plans)


@app.command("setup-role")
def setup_role(
    role: Annotated[str, typer.Option("--role", help="Oluşturulacak snapshot rolünün adı.")] = "preflight_ro",
    schema: Annotated[
        Optional[list[str]],
        typer.Option("--schema", "-s", help="İstatistikleri verilecek şema(lar) (tekrarlanabilir; boşsa tümü)."),
    ] = None,
    output: Annotated[
        Optional[Path], typer.Option("--output", "-o", help="SQL'in yazılacağı dosya (boşsa standart çıktı).")
    ] = None,
    workload: Annotated[
        bool,
        typer.Option("--workload", help="pg_stat_statements'ın DML girdilerini de ver (kilit etkisi tahmini için)."),
    ] = False,
    activity: Annotated[
        bool,
        typer.Option("--activity", help="Oturumların transaction yaşını da ver ('preflight gate' için; sorgu metni yok)."),
    ] = False,
) -> None:
    """En az yetkili snapshot rolü için SQL üretir: tablolarda SELECT yetkisi olmadan istatistik okur.

    SQL'i araç çalıştırmaz; bir yönetici inceleyip canlıda çalıştırır."""
    from preflight.metadata.role import RoleSqlError, setup_role_sql

    console = _console()
    try:
        script = setup_role_sql(role, schema, workload, activity)
    except RoleSqlError as exc:
        console.print(f"[red]✖ {exc}[/red]")
        raise typer.Exit(EXIT_INPUT_ERROR) from exc
    if output is None:
        _write_stdout(script.rstrip("\n"))
        return
    output.write_text(script, encoding="utf-8", newline="\n")
    console.print(f"SQL yazıldı: [bold]{output}[/bold]. İnceleyip canlıda bir yönetici rolüyle çalıştırın.")


@app.command()
def snapshot(
    output: Annotated[Path, typer.Option("--output", "-o", help="Snapshot'ın yazılacağı JSON dosyası.")],
    dsn: Annotated[
        Optional[str],
        typer.Option("--dsn", help="PostgreSQL bağlantı dizesi. Verilmezse PREFLIGHT_DSN ortam değişkeni kullanılır."),
    ] = None,
    schema: Annotated[
        Optional[list[str]],
        typer.Option("--schema", "-s", help="Yalnızca bu şema(lar)ı al (tekrarlanabilir)."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Snapshot'ı standart çıktıya da yazdır.")] = False,
    redact: Annotated[
        Optional[list[str]],
        typer.Option(
            "--redact",
            help="Bu kolonların istatistiklerindeki örnek değerleri çıkar: 'şema.tablo.kolon' glob'u "
                 "(ör. '*.users.email', tümü için '*'). Snapshot CI'da paylaşılacaksa önerilir.",
        ),
    ] = None,
) -> None:
    """Canlı veritabanından salt-okunur bağlantıyla şema + istatistik snapshot'ı alır."""
    from preflight.metadata import take_snapshot
    from preflight.metadata.redact import redact_snapshot

    dsn = dsn or os.environ.get("PREFLIGHT_DSN")
    console = _console()
    if not dsn:
        console.print("[red]✖ Bağlantı bilgisi yok: --dsn verin veya PREFLIGHT_DSN tanımlayın.[/red]")
        raise typer.Exit(EXIT_INPUT_ERROR)
    with _errors(console):
        snap = take_snapshot(dsn, schemas=schema or None)
    if redact:
        redact_snapshot(snap, redact)
    snap.save(output)
    if json_output:
        _write_stdout(dumps(snap.to_dict()))
    else:
        render_snapshot_summary(console, snap, str(output))
        if not redact:
            console.print(
                "[yellow]⚠ Snapshot, pg_stats'tan örneklenmiş gerçek değerler içerir (most_common_vals, "
                "histogram_bounds). Canlı ağın dışına çıkacaksa hassas kolonları --redact ile ayıklayın; "
                "--redact '*' tüm örnek değerleri çıkarır.[/yellow]")


@app.command()
def gate(
    file: Annotated[str, typer.Argument(help="Çalıştırılacak migration (.sql).")],
    dsn: Annotated[Optional[str], typer.Option("--dsn", help="Canlıya salt-okunur bağlantı.")] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    search_path: SearchPathOpt = None,
    lock_timeout: Annotated[
        float, typer.Option("--lock-timeout", help="Migration'da kullanılacak lock_timeout (sn).")
    ] = 2.0,
    samples: Annotated[int, typer.Option("--samples", help="pg_locks kaç kez örneklensin.")] = 3,
    interval: Annotated[float, typer.Option("--interval", help="Örnekler arası süre (sn).")] = 1.0,
    json_output: JsonOpt = False,
) -> None:
    """Dağıtım anı kontrolü: migration'ın kilitlerini şu an tutan uzun transaction'lar var mı?

    Çıkış kodu 0: şimdi çalıştırılabilir; 1: bekleyin (engelleyen oturumlar var)."""
    from preflight.analyzers.pipeline import analyze_script
    from preflight.common import to_jsonable
    from preflight.gate import check_gate
    from preflight.metadata import connect_readonly

    console = _console()
    with _errors(console):
        dsn = _resolve_dsn(dsn, dsn_env) or os.environ.get("PREFLIGHT_DSN")
        if not dsn:
            raise _Fail("Canlıya bağlantı gerekir: --dsn, --dsn-env veya PREFLIGHT_DSN.", EXIT_INPUT_ERROR)
        sql, _ = _read_sql(file)
        snap = _snapshot(snapshot_path, dsn)
        analysis = analyze_script(sql, snap, search_path=_search_path(search_path))
        with connect_readonly(dsn) as conn:
            report = check_gate(conn, analysis, samples=samples, interval=interval, lock_timeout_s=lock_timeout)
    if json_output:
        _write_stdout(dumps(to_jsonable(report)))
    else:
        ok = report.verdict == "go"
        console.print(("[green]✔ ŞİMDİ ÇALIŞTIRILABİLİR[/green]" if ok else "[red]✖ BEKLEYİN[/red]")
                      + f"  ({len(report.needed)} tablo, {report.sampled_seconds:.0f} sn örneklendi)")
        for b in report.blockers:
            s = b.session
            who = f"{s.usename or '?'} / {s.application_name or '-'} / {s.state or '?'}" if s else "oturum bilgisi gizli"
            age = f", transaction {s.xact_age:,.0f} sn" if s and s.xact_age is not None else ""
            queue = " (kuyrukta bekliyor)" if not b.granted else ""
            console.print(f"  • pid {b.pid}: {b.table} üzerinde {b.held_mode}{queue}; migration {b.needed_mode} "
                          f"istiyor ({who}{age})")
        for s in report.old_transactions:
            console.print(f"  • pid {s.pid}: {s.xact_age:,.0f} sn'dir açık transaction ({s.usename or '?'} / "
                          f"{s.state or '?'}); CONCURRENTLY bunu bekler")
        for note in report.notes:
            console.print(f"[yellow]⚠ {note.message}[/yellow]")
        for line in report.advice:
            console.print(f"[dim]→ {line}[/dim]")
    if report.verdict != "go":
        raise typer.Exit(EXIT_RISK)


@app.command()
def calibrate(
    dsn: Annotated[Optional[str], typer.Option("--dsn", help="Canlıya salt-okunur bağlantı.")] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    safety_factor: Annotated[
        float, typer.Option("--safety-factor", help="Önerilen değer = medyan hız × bu katsayı.")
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
            raise _Fail("Canlıya bağlantı gerekir: --dsn, --dsn-env veya PREFLIGHT_DSN.", EXIT_INPUT_ERROR)
        if not 0 < safety_factor <= 1:
            raise _Fail("--safety-factor 0 ile 1 arasında olmalı.", EXIT_INPUT_ERROR)
        snap = _snapshot(snapshot_path, dsn)
        with connect_readonly(dsn) as conn:
            report = run_calibration(conn, snap, safety_factor)
    if json_output:
        _write_stdout(dumps(to_jsonable(report) | {"toml": report.toml()}))
        return
    for key, default in report.defaults.items():
        samples = [s for s in report.samples if s.field == key]
        if not samples:
            console.print(f"  {key}: örnek yok (varsayılan {default:,.0f} kalır)")
            continue
        tables = ", ".join(sorted({s.table for s in samples})[:3])
        console.print(f"  {key}: {len(samples)} örnek ({tables}) → önerilen {report.suggested[key]:,.0f} "
                      f"(varsayılan {default:,.0f})")
    for note in report.notes:
        style = "yellow" if note.severity.value == "warning" else "dim"
        console.print(f"[{style}]• {note.message}[/{style}]")
    if report.suggested:
        console.print("\n.preflight.toml için:\n")
        _write_stdout(report.toml())


@app.command()
def rollback(
    file: Annotated[str, typer.Argument(help="Geri alma betiği üretilecek SQL dosyası (UPDATE / DELETE).")],
    dsn: Annotated[Optional[str], typer.Option("--dsn", help="Canlıya salt-okunur bağlantı.")] = None,
    dsn_env: DsnEnvOpt = None,
    snapshot_path: SnapshotOpt = None,
    out: Annotated[
        Path, typer.Option("--out", "-o", help="Çıktı dizini (rollback.sql + backup.json).")
    ] = Path(".preflight-rollback"),
    max_rows: Annotated[int, typer.Option("--max-rows", help="İfade başına en fazla yedeklenecek satır.")] = 10_000,
    search_path: SearchPathOpt = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Satır okuma onayını sorma.")] = False,
    json_output: JsonOpt = False,
) -> None:
    """IDE modu: ifadenin değiştireceği satırları canlıdan (salt-okunur) yedekler ve geri alma betiği üretir.

    Bu, aracın canlıdan satır verisi okuduğu tek komuttur. Üretilen betik çalıştırılmaz."""
    from preflight.analyzers.resolver import Resolver
    from preflight.analyzers.rollback import RollbackBuilder
    from preflight.common import to_jsonable
    from preflight.metadata import connect_readonly
    from preflight.parser import parse

    console = _console()
    with _errors(console):
        dsn = _resolve_dsn(dsn, dsn_env)
        if not dsn:
            raise _Fail("Geri alma için canlıya bağlantı gerekir: --dsn veya --dsn-env verin.", EXIT_INPUT_ERROR)
        sql, source = _read_sql(file)
        parsed = parse(sql)
        if not parsed.ok:
            err = parsed.errors[0]
            raise _Fail(f"{err.message} (satır {err.line})", EXIT_INPUT_ERROR)
        if not yes and not typer.confirm(
            "Bu işlem, ifadenin değiştireceği satırları canlı veritabanından OKUR (salt-okunur bağlantı) ve "
            f"yedeği {out} dizinine yazar. Devam edilsin mi?", default=False):
            raise typer.Exit(EXIT_OK)
        snap = _snapshot(snapshot_path, dsn)
        with connect_readonly(dsn) as conn:
            builder = RollbackBuilder(conn, snap, Resolver(snap, _search_path(search_path)), max_rows)
            package = builder.build(parsed.statements)

    out.mkdir(parents=True, exist_ok=True)
    # The backup holds production rows: keep it out of version control and private.
    (out / ".gitignore").write_text("*\n", encoding="utf-8")
    script_path, backup_path = out / "rollback.sql", out / "backup.json"
    script_path.write_text(package.script, encoding="utf-8")
    backup_path.write_text(dumps(to_jsonable(package)), encoding="utf-8")
    for path in (script_path, backup_path):
        try:
            os.chmod(path, 0o600)
        except OSError:  # pragma: no cover - e.g. some Windows file systems
            pass

    if json_output:
        _write_stdout(dumps({"script": str(script_path), "backup": str(backup_path),
                             "plans": [{"statement_index": p.statement_index, "statement_type": p.statement_type,
                                        "line": p.line, "supported": p.supported, "rows": p.row_count,
                                        "notes": to_jsonable(p.notes)} for p in package.plans],
                             "notes": to_jsonable(package.notes)}))
        return
    for plan in package.plans:
        mark = "✔" if plan.supported else "✖"
        console.print(f"{mark} #{plan.statement_index} {plan.statement_type} (satır {plan.line}): "
                      + (f"{plan.row_count} satır yedeklendi" if plan.supported else "geri alınamaz"))
        for note in plan.notes:
            console.print(f"   [yellow]⚠ {note.message}[/yellow]")
    for note in package.notes:
        console.print(f"[yellow]⚠ {note.message}[/yellow]")
    console.print(f"Geri alma betiği: [bold]{script_path}[/bold]  ·  yedek: {backup_path}")
    console.print("[dim]Yedek canlı veri içerir; dizine .gitignore eklendi. Betik otomatik çalıştırılmaz.[/dim]")


@app.command()
def ci(
    files: Annotated[
        Optional[list[str]],
        typer.Argument(help="Analiz edilecek SQL dosyaları. Verilmezse --base-ref'ten bu yana değişenler bulunur."),
    ] = None,
    base_ref: Annotated[
        Optional[str], typer.Option("--base-ref", help="Değişen dosyalar bu referansla karşılaştırılarak bulunur.")
    ] = None,
    config_path: Annotated[
        Optional[Path], typer.Option("--config", help="Yapılandırma dosyası (varsayılan: .preflight.toml).")
    ] = None,
    root: Annotated[Path, typer.Option("--root", help="Depo kök dizini.")] = Path("."),
    snapshot_path: SnapshotOpt = None,
    dsn: Annotated[
        Optional[str], typer.Option("--dsn", help="--snapshot yoksa snapshot için canlı DB (önerilmez; bkz. README).")
    ] = None,
    dsn_env: DsnEnvOpt = None,
    shadow: Annotated[
        Optional[bool], typer.Option("--shadow/--no-shadow", help="Gölge veritabanı kullan (varsayılan: yapılandırma).")
    ] = None,
    queries: Annotated[Optional[str], typer.Option("--queries", help="Kritik sorgular (.sql).")] = None,
    fail_on: Annotated[Optional[str], typer.Option("--fail-on", help="red | yellow | never")] = None,
    json_out: Annotated[Optional[Path], typer.Option("--json-out", help="JSON raporun yazılacağı dosya.")] = None,
    sarif_out: Annotated[Optional[Path], typer.Option("--sarif-out", help="SARIF 2.1.0 (GitHub code scanning).")] = None,
    codequality_out: Annotated[
        Optional[Path], typer.Option("--codequality-out", help="GitLab Code Quality JSON (merge request).")
    ] = None,
    markdown_out: Annotated[
        Optional[Path], typer.Option("--markdown-out", help="Markdown raporun yazılacağı dosya.")
    ] = None,
    github: Annotated[
        bool, typer.Option("--github", help="GitHub Actions: job özeti, step çıktıları ve PR yorumu.")
    ] = False,
    comment: Annotated[
        bool, typer.Option("--comment/--no-comment", help="--github ile PR'a rapor yorumu yaz/güncelle.")
    ] = True,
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
                raise _Fail("--fail-on şunlardan biri olmalı: red, yellow, never", EXIT_INPUT_ERROR)
            config.fail_on = fail_on
        if shadow is not None:
            config.shadow = shadow
        if queries is not None:
            config.queries = queries
        try:
            selected = discover_files(config, root, files, base_ref)
        except CiError as exc:
            raise _Fail(str(exc), EXIT_INPUT_ERROR) from exc
        queries_sql = _read_sql(str(root / config.queries))[0] if config.queries and selected else None
        snap = _snapshot(snapshot_path, dsn) if selected else None

        if selected and snap is not None and config.shadow:
            from preflight.shadow import ShadowExplainSource

            with _shadow(snap, config.shadow_image) as db:
                report = run_ci(selected, root, config, snap, ShadowExplainSource(db), queries_sql)
        elif selected and dsn:
            with connect_readonly(dsn) as conn:
                report = run_ci(selected, root, config, snap, LiveExplainSource(conn), queries_sql)
        else:
            report = run_ci(selected, root, config, snap, None, queries_sql)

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
    console.print(f"{level.emoji} [bold]{level.label}[/bold] — {len(report.files)} dosya, {report.statement_count} ifade"
                  f" (eşik: {report.fail_on})")
    for reason in report.risk.reasons[:15]:
        console.print(f"  {reason.level.emoji} {reason.message}")
    if len(report.risk.reasons) > 15:
        console.print(f"  … ve {len(report.risk.reasons) - 15} gerekçe daha (tamamı raporda)")

    if gh is not None:
        write_step_summary(markdown)
        write_outputs({"risk-level": level.value, "failed": str(report.failed).lower()})
        if comment and gh.can_comment:
            try:
                client = GitHubClient(gh.token, gh.repository, gh.api_url)
                if report.files or client.find_comment(gh.pr_number, COMMENT_MARKER):
                    action, url = client.upsert_comment(gh.pr_number, markdown, COMMENT_MARKER)
                    console.print(f"PR yorumu {'güncellendi' if action == 'updated' else 'eklendi'}: {url}")
            except GitHubError as exc:
                # Commenting is best effort: the job summary and the exit code still carry the result.
                console.print(f"[yellow]⚠ PR yorumu yazılamadı: {exc}[/yellow]")
        elif comment:
            console.print("[dim]PR yorumu atlandı (token, depo veya PR numarası yok).[/dim]")
    if report.failed:
        raise typer.Exit(EXIT_RISK)


if __name__ == "__main__":  # pragma: no cover
    app()
