"""Language of user-facing messages: Turkish or English.

Precedence: ``--lang`` on the command line > ``PREFLIGHT_LANG`` > ``lang`` in
``.preflight.toml`` > ``PREFLIGHT_DEFAULT_LANG`` > the computer's language (Turkish on a Turkish system, otherwise
English). The last variable is for wrappers (the GitHub Action, the VS Code extension) that want another default
without overriding the project's own configuration. The value lives in a context variable, so library calls
(``analyze_script``, ``run_ci``) follow it too.

Messages are written next to the code that produces them, in both languages:
``msg(f"... {x} ...", f"... {x} ...")``. Note codes, JSON field names and the report
structure never change with the language.
"""

from __future__ import annotations

import contextvars
import functools
import os
import sys

SUPPORTED = ("tr", "en")
FALLBACK = "en"      # the computer's language is neither of them, or not known
ENV_VAR = "PREFLIGHT_LANG"
DEFAULT_ENV_VAR = "PREFLIGHT_DEFAULT_LANG"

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
    return _from_env(ENV_VAR) or _configured.get() or _from_env(DEFAULT_ENV_VAR) or system_language()


@functools.lru_cache(maxsize=1)
def system_language() -> str:
    """The display language of Windows; elsewhere the first of LC_ALL, LC_MESSAGES and LANG that is set
    (https://pubs.opengroup.org/onlinepubs/9799919799/basedefs/V1_chap08.html#tag_08_02)."""
    if sys.platform == "win32":
        language = _windows_language()
    else:
        language = next((v for v in map(os.environ.get, ("LC_ALL", "LC_MESSAGES", "LANG")) if v), "")
    code = language.lower().replace("-", "_").split(".")[0].split("_")[0]
    return code if code in SUPPORTED else FALLBACK


def _windows_language() -> str:
    # the low 10 bits are the primary language: 0x1F is LANG_TURKISH
    # https://learn.microsoft.com/windows/win32/api/winnls/nf-winnls-getuserdefaultuilanguage
    try:
        import ctypes

        return "tr" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x1F else ""
    except (AttributeError, OSError):
        return ""


def _from_env(name: str) -> str | None:
    value = os.environ.get(name, "").strip().lower()
    return value if value in SUPPORTED else None


def msg(tr: str, en: str) -> str:
    return en if current() == "en" else tr


def count(n: int, singular: str, plural: str | None = None) -> str:
    """English count with the right noun form: ``count(1, "file")`` → ``"1 file"``, 2 → ``"2 files"``.

    Turkish needs no such helper: the noun after a number stays singular ("2 ifade").
    """
    return f"{n} {singular if n == 1 else (plural or singular + 's')}"
