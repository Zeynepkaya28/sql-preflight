"""Project configuration: ``.preflight.toml``.

Example::

    fail_on = "red"                 # red | yellow | never
    include = ["migrations/**/*.sql"]
    exclude = ["migrations/legacy/**"]
    queries = "db/critical_queries.sql"
    search_path = ["app", "public"]
    shadow = true
    shadow_image = "postgres:18"
    max_snapshot_age_days = 7

    [ignore]                        # accepted risks: code = "reason" (a reason is required)
    FK_NOT_INDEXED = "Alt tablolar küçük; indeks gereksiz."

    [thresholds]
    rows_yellow = 10000
    rows_red = 1000000
    lock_seconds_red = 10

    [throughput]                    # production speeds for lock-duration estimates
    scan_mb_per_s = 800             # (benchmarks/run_benchmark.py suggests values)
    index_build_mb_per_s = 300
    rewrite_mb_per_s = 100
    dml_rows_per_s = 45000
"""

from __future__ import annotations

from preflight.i18n import msg

import dataclasses
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from preflight.analyzers.lock_catalog import Throughput
from preflight.scoring import RiskThresholds

DEFAULT_CONFIG_FILE = ".preflight.toml"
FAIL_ON_VALUES = ("red", "yellow", "never")


class ConfigError(ValueError):
    pass


@dataclass
class Generator:
    """Turns a migration file that is not SQL (e.g. Django's .py) into SQL by running a command.

    ``match`` is a regular expression on the repository-relative path (forward slashes);
    its named groups, plus {path}, {stem} and {parent}, fill the ``command`` arguments. The
    command runs without a shell, in the repository root, and must print the SQL."""

    match: str
    command: list[str]
    name: str = ""

    def pattern(self) -> "re.Pattern[str]":
        return re.compile(self.match)


PRESETS: dict[str, Generator] = {
    # https://docs.djangoproject.com/en/stable/ref/django-admin/#sqlmigrate
    "django": Generator(r"(?:^|/)(?P<app>[^/]+)/migrations/(?P<name>\d{4}_\w+)\.py$",
                        ["python", "manage.py", "sqlmigrate", "{app}", "{name}"], "django"),
}


@dataclass
class Config:
    fail_on: str = "red"
    include: list[str] = field(default_factory=lambda: ["**/*.sql"])
    exclude: list[str] = field(default_factory=list)
    queries: str | None = None
    search_path: list[str] | None = None
    shadow: bool = True
    shadow_image: str = "postgres:18"
    max_snapshot_age_days: float = 7.0
    ignore: dict[str, str] = field(default_factory=dict)
    thresholds: RiskThresholds = field(default_factory=RiskThresholds)
    throughput: Throughput = field(default_factory=Throughput)
    generate: list[Generator] = field(default_factory=list)
    lang: str | None = None     # tr | en; --lang and PREFLIGHT_LANG take precedence
    source: str | None = None   # file the configuration was read from


_SCALARS = {
    "fail_on": str, "lang": str, "queries": str, "shadow": bool, "shadow_image": str, "max_snapshot_age_days": (int, float),
}
_LISTS = {"include", "exclude", "search_path"}


def _generator(path: Path, item: object) -> Generator:
    if not isinstance(item, dict):
        raise ConfigError(msg(f"{path}: [[generate]] bir tablo olmalı.", f"{path}: [[generate]] must be a table."))
    unknown = set(item) - {"preset", "match", "command", "name"}
    if unknown:
        raise ConfigError(msg(f"{path}: [[generate]] bilinmeyen ayar(lar): {', '.join(sorted(unknown))}", f"{path}: [[generate]] unknown setting(s): {', '.join(sorted(unknown))}"))
    if "preset" in item:
        preset = PRESETS.get(str(item["preset"]))
        if preset is None:
            raise ConfigError(msg(f"{path}: bilinmeyen preset {item['preset']!r} (geçerli: {', '.join(PRESETS)})", f"{path}: unknown preset {item['preset']!r} (valid: {', '.join(PRESETS)})"))
        gen = Generator(preset.match, list(preset.command), preset.name)
    else:
        gen = Generator("", [], "")
    gen.match = item.get("match", gen.match)
    gen.command = item.get("command", gen.command)
    gen.name = item.get("name", gen.name or "generate")
    if not isinstance(gen.match, str) or not gen.match:
        raise ConfigError(msg(f"{path}: [[generate]] 'match' (düzenli ifade) gerekli.", f"{path}: [[generate]] needs 'match' (a regular expression)."))
    if not isinstance(gen.command, list) or not gen.command or not all(isinstance(c, str) for c in gen.command):
        raise ConfigError(msg(f"{path}: [[generate]] 'command' bir metin listesi olmalı (kabuk kullanılmaz).", f"{path}: [[generate]] 'command' must be a list of strings (no shell is used)."))
    try:
        gen.pattern()
    except re.error as exc:
        raise ConfigError(msg(f"{path}: [[generate]] 'match' geçersiz: {exc}", f"{path}: [[generate]] 'match' is invalid: {exc}")) from exc
    return gen


def load_config(path: str | Path | None = None, root: str | Path = ".") -> Config:
    """Read ``path`` (or ``<root>/.preflight.toml`` when it exists); defaults otherwise."""
    if path is None:
        candidate = Path(root) / DEFAULT_CONFIG_FILE
        if not candidate.exists():
            return Config()
        path = candidate
    path = Path(path)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(msg(f"Yapılandırma okunamadı: {path} ({exc})", f"Could not read the configuration: {path} ({exc})")) from exc

    config = Config(source=str(path))
    for key, value in data.items():
        if key in _SCALARS:
            if not isinstance(value, _SCALARS[key]) or (key == "max_snapshot_age_days" and isinstance(value, bool)):
                raise ConfigError(msg(f"{path}: '{key}' değeri geçersiz: {value!r}", f"{path}: invalid value for '{key}': {value!r}"))
            setattr(config, key, value)
        elif key in _LISTS:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(msg(f"{path}: '{key}' bir metin listesi olmalı.", f"{path}: '{key}' must be a list of strings."))
            setattr(config, key, value)
        elif key == "ignore":
            if not isinstance(value, dict):
                raise ConfigError(msg(f"{path}: [ignore] tablosu 'KOD = \"gerekçe\"' biçiminde olmalı.", f"{path}: the [ignore] table must have the form 'CODE = \"reason\"'."))
            for code, reason in value.items():
                if not isinstance(reason, str) or not reason.strip():
                    raise ConfigError(msg(f"{path}: [ignore] {code} için gerekçe yazılmalı (boş olamaz).", f"{path}: [ignore] {code} needs a reason (it cannot be empty)."))
            config.ignore = {code.upper(): reason.strip() for code, reason in value.items()}
        elif key == "thresholds":
            known = {f.name for f in dataclasses.fields(RiskThresholds)}
            unknown = set(value) - known
            if unknown:
                raise ConfigError(msg(f"{path}: bilinmeyen eşik(ler): {', '.join(sorted(unknown))}", f"{path}: unknown threshold(s): {', '.join(sorted(unknown))}"))
            config.thresholds = RiskThresholds(**{k: float(v) for k, v in value.items()})
        elif key == "throughput":
            known = {f.name for f in dataclasses.fields(Throughput)} - {"source"}
            unknown = set(value) - known
            if unknown:
                raise ConfigError(msg(f"{path}: bilinmeyen [throughput] ayar(lar)ı: {', '.join(sorted(unknown))} "
                                  f"(geçerli: {', '.join(sorted(known))})", f"{path}: unknown [throughput] setting(s): {', '.join(sorted(unknown))} "
f"(valid: {', '.join(sorted(known))})"))
            for k, v in value.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                    raise ConfigError(msg(f"{path}: [throughput] {k} pozitif bir sayı olmalı: {v!r}", f"{path}: [throughput] {k} must be a positive number: {v!r}"))
            config.throughput = Throughput(**{k: float(v) for k, v in value.items()}, source=f"{path.name} [throughput]")
        elif key == "generate":
            config.generate = [_generator(path, item) for item in (value if isinstance(value, list) else [value])]
        else:
            raise ConfigError(msg(f"{path}: bilinmeyen ayar '{key}'.", f"{path}: unknown setting '{key}'."))
    if config.lang is not None:
        from preflight.i18n import LanguageError, set_configured_language

        try:
            set_configured_language(config.lang)
        except LanguageError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    if config.fail_on not in FAIL_ON_VALUES:
        raise ConfigError(msg(f"{path}: fail_on şunlardan biri olmalı: {', '.join(FAIL_ON_VALUES)}", f"{path}: fail_on must be one of: {', '.join(FAIL_ON_VALUES)}"))
    return config
