"""Language of user-facing messages: Turkish (default) or English.

Precedence: ``--lang`` on the command line > ``PREFLIGHT_LANG`` > ``lang`` in
``.preflight.toml`` > Turkish. The value lives in a context variable, so library calls
(``analyze_script``, ``run_ci``) follow it too.

Messages are written next to the code that produces them, in both languages:
``msg(f"... {x} ...", f"... {x} ...")``. Note codes, JSON field names and the report
structure never change with the language.
"""

from __future__ import annotations

import contextvars
import os

SUPPORTED = ("tr", "en")
DEFAULT = "tr"
ENV_VAR = "PREFLIGHT_LANG"

_explicit: contextvars.ContextVar[str | None] = contextvars.ContextVar("preflight_lang", default=None)
_configured: contextvars.ContextVar[str | None] = contextvars.ContextVar("preflight_lang_config", default=None)


class LanguageError(ValueError):
    pass


def check(lang: str) -> str:
    value = lang.strip().lower()
    if value not in SUPPORTED:
        raise LanguageError(f"Desteklenmeyen dil / unsupported language: {lang!r} ({', '.join(SUPPORTED)})")
    return value


def set_language(lang: str) -> None:
    """Explicit choice (``--lang``): wins over the environment and the configuration."""
    _explicit.set(check(lang))


def set_configured_language(lang: str | None) -> None:
    """``lang`` from ``.preflight.toml``: used only when nothing more explicit is set."""
    _configured.set(check(lang) if lang else None)


def current() -> str:
    explicit = _explicit.get()
    if explicit:
        return explicit
    env = os.environ.get(ENV_VAR, "").strip().lower()
    if env in SUPPORTED:
        return env
    return _configured.get() or DEFAULT


def msg(tr: str, en: str) -> str:
    return en if current() == "en" else tr


def count(n: int, singular: str, plural: str | None = None) -> str:
    """English count with the right noun form: ``count(1, "file")`` → ``"1 file"``, 2 → ``"2 files"``.

    Turkish needs no such helper: the noun after a number stays singular ("2 ifade").
    """
    return f"{n} {singular if n == 1 else (plural or singular + 's')}"
