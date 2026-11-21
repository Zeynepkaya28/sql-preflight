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

import dataclasses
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
    source: str | None = None   # file the configuration was read from


_SCALARS = {
    "fail_on": str, "queries": str, "shadow": bool, "shadow_image": str, "max_snapshot_age_days": (int, float),
}
_LISTS = {"include", "exclude", "search_path"}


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
        raise ConfigError(f"Yapılandırma okunamadı: {path} ({exc})") from exc

    config = Config(source=str(path))
    for key, value in data.items():
        if key in _SCALARS:
            if not isinstance(value, _SCALARS[key]) or (key == "max_snapshot_age_days" and isinstance(value, bool)):
                raise ConfigError(f"{path}: '{key}' değeri geçersiz: {value!r}")
            setattr(config, key, value)
        elif key in _LISTS:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{path}: '{key}' bir metin listesi olmalı.")
            setattr(config, key, value)
        elif key == "ignore":
            if not isinstance(value, dict):
                raise ConfigError(f"{path}: [ignore] tablosu 'KOD = \"gerekçe\"' biçiminde olmalı.")
            for code, reason in value.items():
                if not isinstance(reason, str) or not reason.strip():
                    raise ConfigError(f"{path}: [ignore] {code} için gerekçe yazılmalı (boş olamaz).")
            config.ignore = {code.upper(): reason.strip() for code, reason in value.items()}
        elif key == "thresholds":
            known = {f.name for f in dataclasses.fields(RiskThresholds)}
            unknown = set(value) - known
            if unknown:
                raise ConfigError(f"{path}: bilinmeyen eşik(ler): {', '.join(sorted(unknown))}")
            config.thresholds = RiskThresholds(**{k: float(v) for k, v in value.items()})
        elif key == "throughput":
            known = {f.name for f in dataclasses.fields(Throughput)} - {"source"}
            unknown = set(value) - known
            if unknown:
                raise ConfigError(f"{path}: bilinmeyen [throughput] ayar(lar)ı: {', '.join(sorted(unknown))} "
                                  f"(geçerli: {', '.join(sorted(known))})")
            for k, v in value.items():
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                    raise ConfigError(f"{path}: [throughput] {k} pozitif bir sayı olmalı: {v!r}")
            config.throughput = Throughput(**{k: float(v) for k, v in value.items()}, source=f"{path.name} [throughput]")
        else:
            raise ConfigError(f"{path}: bilinmeyen ayar '{key}'.")
    if config.fail_on not in FAIL_ON_VALUES:
        raise ConfigError(f"{path}: fail_on şunlardan biri olmalı: {', '.join(FAIL_ON_VALUES)}")
    return config
