"""Message language: Turkish or English; codes and report structure never change."""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from preflight import i18n
from preflight.analyzers.pipeline import analyze_script
from preflight.cli import EXIT_INPUT_ERROR, app
from preflight.config import ConfigError, load_config

runner = CliRunner()
TR_CHARS = re.compile(r"[çğıöşüÇĞİÖŞÜ]")
TR_WORDS = re.compile(r"\b(ve|bir|için|ile|satır|satırlar|ifade|ifadesi|tablo|tablosu|yok|kilidi|edilemedi|"
                      r"tahmin|tahmini|olarak|gerekir|olabilir|Dikkat|bilinmiyor|Kategori|gölge|canlı)\b")
# fields that carry the user's own SQL or catalog text, which may contain anything
VERBATIM = {"sql", "text", "where", "expression", "definition", "function_source", "query", "path", "source",
            "table", "tables_read", "tables_written", "columns", "statement_type", "label", "file",
            "leading_comments", "reason"}   # the user's own comment and acceptance reason
SQL = """\
-- preflight-ignore: INDEX_NOT_CONCURRENT -- tablo yeni, boş
CREATE INDEX orders_status ON shop.orders (status);
BEGIN; ALTER TABLE shop.orders ADD CONSTRAINT total_pos CHECK (total >= 0); COMMIT;
DELETE FROM shop.users WHERE status = 'passive';
UPDATE shop.orders SET status = 'x' WHERE id = 1 AND user_id = 2;
DELETE FROM shop.audit_log;
DO $$ BEGIN PERFORM 1; END $$;
"""


@pytest.fixture(autouse=True)
def _reset_language(monkeypatch):
    monkeypatch.delenv(i18n.ENV_VAR, raising=False)
    monkeypatch.delenv(i18n.DEFAULT_ENV_VAR, raising=False)
    monkeypatch.setattr(i18n, "system_language", lambda: "tr")
    i18n._explicit.set(None)
    i18n._configured.set(None)
    yield
    i18n._explicit.set(None)
    i18n._configured.set(None)


def _strings(data, key=None):
    if isinstance(data, dict):
        for k, v in data.items():
            if k not in VERBATIM:
                yield from _strings(v, k)
    elif isinstance(data, list):
        for v in data:
            yield from _strings(v, key)
    elif isinstance(data, str):
        yield key, data


def _turkish(texts):
    return [t for t in texts if TR_CHARS.search(t) or TR_WORDS.search(t)]


def test_precedence(monkeypatch, tmp_path):
    assert i18n.current() == "tr"
    (tmp_path / ".preflight.toml").write_text('lang = "en"\n', encoding="utf-8")
    load_config(root=tmp_path)
    assert i18n.current() == "en"                         # configuration
    monkeypatch.setenv(i18n.ENV_VAR, "tr")
    assert i18n.current() == "tr"                         # environment beats configuration
    i18n.set_language("en")
    assert i18n.current() == "en"                         # --lang beats both


_system_language = i18n.system_language.__wrapped__      # the fixture replaces it, and it is cached


@pytest.mark.parametrize("env, expected", [
    ({"LANG": "tr_TR.UTF-8"}, "tr"), ({"LANG": "tr"}, "tr"), ({"LANG": "en_US.UTF-8"}, "en"), ({"LANG": "de_DE.UTF-8"}, "en"),
    ({"LANG": "C.UTF-8"}, "en"), ({"LANG": "trv_TW"}, "en"), ({}, "en"),
    ({"LANG": "tr_TR.UTF-8", "LC_ALL": "C"}, "en"), ({"LANG": "en_US.UTF-8", "LC_MESSAGES": "tr_TR.UTF-8"}, "tr"),
    ({"LANG": "tr_TR.UTF-8", "LC_ALL": ""}, "tr"),
])
def test_the_language_of_the_computer(monkeypatch, env, expected):
    monkeypatch.setattr(i18n.sys, "platform", "linux")
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _system_language() == expected


@pytest.mark.parametrize("langid, expected", [(0x041F, "tr"), (0x0409, "en"), (0x0407, "en"), (0x0C1F, "tr")])
def test_the_display_language_of_windows(monkeypatch, langid, expected):
    import ctypes
    from types import SimpleNamespace

    monkeypatch.setattr(i18n.sys, "platform", "win32")
    monkeypatch.setenv("LANG", "tr_TR.UTF-8")             # Git Bash sets it; the display language counts
    kernel32 = SimpleNamespace(GetUserDefaultUILanguage=lambda: langid)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    assert _system_language() == expected


def test_the_computers_language_is_only_the_default(monkeypatch):
    monkeypatch.setattr(i18n, "system_language", lambda: "en")
    assert i18n.current() == "en"
    monkeypatch.setenv(i18n.DEFAULT_ENV_VAR, "tr")
    assert i18n.current() == "tr"


def test_a_new_process_speaks_the_language_of_the_computer():
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k not in (i18n.ENV_VAR, i18n.DEFAULT_ENV_VAR, "LC_ALL", "LC_MESSAGES")}
    env |= {"LANG": "en_US.UTF-8", "PYTHONIOENCODING": "utf-8"}
    code = "from preflight import i18n; print(i18n.current(), i18n.msg('merhaba', 'hello'))"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, encoding="utf-8", check=True).stdout.split()
    language = _system_language() if sys.platform == "win32" else "en"
    assert out == [language, {"tr": "merhaba", "en": "hello"}[language]]


def test_a_wrapper_default_never_overrides_a_choice(monkeypatch, tmp_path):
    monkeypatch.setenv(i18n.DEFAULT_ENV_VAR, "en")
    assert i18n.current() == "en"
    monkeypatch.setenv(i18n.ENV_VAR, "")                  # the action passes an empty 'lang' input like this
    assert i18n.current() == "en"
    (tmp_path / ".preflight.toml").write_text('lang = "tr"\n', encoding="utf-8")
    load_config(root=tmp_path)
    assert i18n.current() == "tr"                         # configuration beats it
    i18n.set_configured_language(None)
    monkeypatch.setenv(i18n.ENV_VAR, "tr")
    assert i18n.current() == "tr"                         # so does PREFLIGHT_LANG
    monkeypatch.delenv(i18n.ENV_VAR)
    monkeypatch.setenv(i18n.DEFAULT_ENV_VAR, "de")
    assert i18n.current() == "tr"                         # an unsupported value is ignored


def test_invalid_languages_are_rejected(tmp_path):
    (tmp_path / ".preflight.toml").write_text('lang = "de"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(root=tmp_path)
    sql = tmp_path / "q.sql"
    sql.write_text("SELECT 1;", encoding="utf-8")
    assert runner.invoke(app, ["--lang", "fr", "check", str(sql)]).exit_code == EXIT_INPUT_ERROR


def test_switching_language_in_one_process_changes_text_not_codes():
    tr = analyze_script(SQL)
    i18n.set_language("en")
    en = analyze_script(SQL)

    def flat(result):
        return [(n.code, n.message) for sa in result.statements for n in sa.statement.notes] + \
               [(r.code, r.message) for r in result.risk.reasons]

    assert [c for c, _ in flat(tr)] == [c for c, _ in flat(en)]
    assert _turkish(m for _, m in flat(tr))                # the default really is Turkish
    assert not _turkish(m for _, m in flat(en)), _turkish(m for _, m in flat(en))
    assert en.risk.level.label in {"Low risk", "Caution", "High risk"}


def test_cli_lang_option_without_snapshot(tmp_path):
    sql = tmp_path / "q.sql"
    sql.write_text(SQL, encoding="utf-8")
    result = runner.invoke(app, ["--lang", "en", "check", str(sql), "--json"])
    report = json.loads(result.stdout)
    texts = [t for _, t in _strings(report)]
    assert texts and not _turkish(texts), _turkish(texts)


@pytest.mark.postgres
def test_english_report_with_snapshot_has_no_turkish(snapshot, tmp_path):
    snap = tmp_path / "snap.json"
    snapshot.save(snap)
    sql = tmp_path / "q.sql"
    sql.write_text(SQL, encoding="utf-8")
    result = runner.invoke(app, ["--lang", "en", "check", str(sql), "--snapshot", str(snap), "--json"])
    report = json.loads(result.stdout)
    leftovers = _turkish(t for _, t in _strings(report))
    assert not leftovers, leftovers
    # the same report in Turkish has the same codes in the same places
    tr = json.loads(runner.invoke(app, ["--lang", "tr", "check", str(sql), "--snapshot", str(snap), "--json"]).stdout)
    codes = lambda r: [[reason["code"] for reason in s["risk"]["reasons"]] for s in r["statements"]]  # noqa: E731
    assert codes(tr) == codes(report)


@pytest.mark.postgres
def test_english_markdown_ci_report(snapshot, tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "V1.sql").write_text(SQL, encoding="utf-8")
    snap = tmp_path / "snap.json"
    snapshot.save(snap)
    md = tmp_path / "r.md"
    result = runner.invoke(app, ["--lang", "en", "ci", "--root", str(tmp_path), "db/V1.sql", "--snapshot", str(snap),
                                 "--no-shadow", "--fail-on", "never", "--markdown-out", str(md)])
    assert result.exit_code == 0, result.output
    text = md.read_text(encoding="utf-8")
    # strip the user's SQL (code blocks) and file paths, then look for Turkish
    prose = re.sub(r"```.*?```|`[^`]*`", "", text, flags=re.S)
    # an accepted risk shows the user's own reason verbatim (here Turkish, from the SQL comment)
    assert "**reason (inline comment):** tablo yeni, boş" in prose
    prose = re.sub(r"\*\*reason \([^)]*\):\*\* .*", "", prose)
    assert "### Details" in prose or "### Reasons" in prose
    assert not _turkish([prose]), [line for line in prose.splitlines() if _turkish([line])]


def test_count_uses_singular_for_one():
    assert i18n.count(1, "statement") == "1 statement"
    assert i18n.count(0, "statement") == "0 statements"
    assert i18n.count(2, "more reason") == "2 more reasons"
    assert i18n.count(3, "index", "indexes") == "3 indexes"


def test_cli_header_says_1_statement(tmp_path):
    sql = tmp_path / "one.sql"
    sql.write_text("DELETE FROM users;", encoding="utf-8")
    result = runner.invoke(app, ["--lang", "en", "check", str(sql)])
    out = " ".join(result.stdout.split())  # rich wraps long lines (e.g. a long tmp path)
    assert "1 statement (" in out and "1 statements" not in out
