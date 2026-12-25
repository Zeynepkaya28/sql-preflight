"""CI mode: configuration, file discovery, suppressions, markdown report, GitHub API, action."""

from __future__ import annotations

import copy
import datetime as dt
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from preflight.ci import discover_files, glob_to_regex, matches, run_ci, should_fail, snapshot_age_note
from preflight.cli import EXIT_INPUT_ERROR, EXIT_RISK, app
from preflight.config import Config, ConfigError, load_config
from preflight.github import GitHubClient, GitHubContext, GitHubError, write_outputs, write_step_summary
from preflight.report_md import COMMENT_MARKER, MAX_COMMENT_CHARS, cell, code_block, render, text
from preflight.scoring import RiskLevel
from preflight.scoring.suppress import inline_suppressions

ROOT = Path(__file__).parent.parent
runner = CliRunner()


# --------------------------------------------------------------------------- configuration


def test_default_config(tmp_path):
    config = load_config(root=tmp_path)
    assert config.fail_on == "red" and config.include == ["**/*.sql"] and config.source is None


def test_config_file(tmp_path):
    (tmp_path / ".preflight.toml").write_text(
        'fail_on = "yellow"\ninclude = ["migrations/**/*.sql"]\nmax_snapshot_age_days = 2\n'
        '[ignore]\nfk_not_indexed = "küçük tablolar"\n[thresholds]\nrows_red = 500\n', encoding="utf-8")
    config = load_config(root=tmp_path)
    assert config.fail_on == "yellow"
    assert config.ignore == {"FK_NOT_INDEXED": "küçük tablolar"}
    assert config.thresholds.rows_red == 500 and config.thresholds.rows_yellow == 10_000


@pytest.mark.parametrize("section", ["thresholds", "throughput"])
@pytest.mark.parametrize("value", ['"abc"', "[1]", "true", "-5", "0", "nan", "-inf"])
def test_a_setting_that_is_not_a_positive_number_is_an_input_error(tmp_path, section, value):
    """It ended in a traceback with exit code 1, which means "high risk", or was silently accepted."""
    key = {"thresholds": "rows_red", "throughput": "scan_mb_per_s"}[section]
    (tmp_path / "m.sql").write_text("SELECT 1;", encoding="utf-8")
    for content in (f"[{section}]\n{key} = {value}\n", f"{section} = 5\n"):
        (tmp_path / "c.toml").write_text(content, encoding="utf-8")
        result = runner.invoke(app, ["check", str(tmp_path / "m.sql"), "--config", str(tmp_path / "c.toml")])
        assert result.exit_code == EXIT_INPUT_ERROR and section in result.output, result.output


def test_an_infinite_threshold_switches_it_off(tmp_path):
    (tmp_path / ".preflight.toml").write_text("[thresholds]\nrows_red = inf\n", encoding="utf-8")
    assert load_config(root=tmp_path).thresholds.rows_red == float("inf")
    (tmp_path / ".preflight.toml").write_text("[throughput]\nscan_mb_per_s = inf\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(root=tmp_path)


def test_example_config_is_valid():
    config = load_config(ROOT / "examples" / ".preflight.toml")
    assert config.queries == "db/critical_queries.sql"


@pytest.mark.parametrize("content", [
    'unknown_key = 1',
    'fail_on = "orange"',
    '[ignore]\nFK_NOT_INDEXED = ""',
    '[thresholds]\nrows_purple = 1',
    'include = "migrations"',
    'fail_on = ',
])
def test_invalid_config(tmp_path, content):
    path = tmp_path / "c.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


# --------------------------------------------------------------------------- file discovery


@pytest.mark.parametrize(("pattern", "path", "ok"), [
    ("**/*.sql", "a.sql", True),
    ("**/*.sql", "db/migrations/V1.sql", True),
    ("migrations/**/*.sql", "migrations/V1.sql", True),
    ("migrations/**/*.sql", "migrations/2026/V1.sql", True),
    ("migrations/*.sql", "migrations/2026/V1.sql", False),
    ("migrations/**/*.sql", "other/V1.sql", False),
    ("db/V?.sql", "db/V1.sql", True),
])
def test_glob(pattern, path, ok):
    assert bool(glob_to_regex(pattern).match(path)) is ok


def test_include_exclude():
    assert matches("migrations/V1.sql", ["**/*.sql"], [])
    assert not matches("migrations/archive/V0.sql", ["**/*.sql"], ["migrations/archive/**"])
    assert matches("migrations\\V1.sql", ["migrations/*.sql"], [])


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git yok")
def test_changed_files_from_git(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "V1__old.sql").write_text("SELECT 1;", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    (tmp_path / "migrations" / "V2__new.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "migrations" / "V1__old.sql").write_text("SELECT 11;", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "scratch.sql").write_text("SELECT 3;", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "change")
    config = Config(include=["migrations/**/*.sql"])
    assert discover_files(config, tmp_path, base_ref="main") == ["migrations/V1__old.sql", "migrations/V2__new.sql"]
    assert discover_files(Config(), tmp_path) == ["migrations/V1__old.sql", "migrations/V2__new.sql", "scratch.sql"]
    assert discover_files(config, tmp_path, explicit=["b.sql", "a.sql"]) == ["a.sql", "b.sql"]


# --------------------------------------------------------------------------- suppressions


def test_inline_suppressions():
    accepted, notes = inline_suppressions(
        "-- açıklama\n-- preflight-ignore: index_not_concurrent, LOCK_QUEUE -- gece bakım penceresi\n")
    assert accepted == {"INDEX_NOT_CONCURRENT": "gece bakım penceresi", "LOCK_QUEUE": "gece bakım penceresi"}
    assert notes == []
    accepted, notes = inline_suppressions("-- preflight-ignore: DATA_LOSS\n")
    assert accepted == {} and notes[0].code == "SUPPRESSION_WITHOUT_REASON"
    accepted, notes = inline_suppressions("-- preflight-ignore DATA_LOSS gerekçe\n")
    assert accepted == {} and notes[0].code == "SUPPRESSION_INVALID"


# --------------------------------------------------------------------------- run_ci without a database


def _write(root: Path, rel: str, sql: str) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sql, encoding="utf-8")
    return rel


def test_run_ci_without_snapshot(tmp_path):
    files = [_write(tmp_path, "m/V1.sql", "SELECT 1;"), _write(tmp_path, "m/V2.sql", "SELECT 2;")]
    report = run_ci(files, tmp_path, Config(), None, None)
    codes = [r.code for r in report.risk.reasons]
    assert codes.count("SNAPSHOT_MISSING") == 1   # reported once for the run, not per file
    assert report.risk.level is RiskLevel.YELLOW and not report.failed


def test_parse_error_fails_the_run(tmp_path):
    files = [_write(tmp_path, "bad.sql", "SELEC 1;")]
    report = run_ci(files, tmp_path, Config(), None, None)
    assert report.risk.level is RiskLevel.RED and report.failed
    assert report.files[0].error


def test_config_ignore_is_applied_and_visible(tmp_path):
    files = [_write(tmp_path, "do.sql", "DO $$ BEGIN END $$;")]
    config = Config(ignore={"DYNAMIC_CODE": "bakım betiği", "SNAPSHOT_MISSING": "test"})
    report = run_ci(files, tmp_path, config, None, None)
    assert report.risk.level is RiskLevel.GREEN
    accepted = {a.code: a for a in report.risk.accepted}
    assert accepted["DYNAMIC_CODE"].reason == "bakım betiği" and accepted["DYNAMIC_CODE"].origin == "config"


def test_should_fail():
    assert should_fail(RiskLevel.RED, "red") and not should_fail(RiskLevel.YELLOW, "red")
    assert should_fail(RiskLevel.YELLOW, "yellow") and not should_fail(RiskLevel.RED, "never")


def test_snapshot_age(snapshot_stub):
    now = dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc)
    snapshot_stub.captured_at = "2026-11-10T00:00:00+00:00"
    assert snapshot_age_note(snapshot_stub, 7, now).code == "SNAPSHOT_STALE"
    snapshot_stub.captured_at = "2026-11-19T00:00:00+00:00"
    assert snapshot_age_note(snapshot_stub, 7, now) is None


@pytest.fixture
def snapshot_stub():
    from preflight.metadata.models import SNAPSHOT_FORMAT_VERSION, ServerInfo, Snapshot

    return Snapshot(format_version=SNAPSHOT_FORMAT_VERSION, captured_at="", tool_version="t",
                    server=ServerInfo("18.1", 180001, "prod", False, 8192), schemas=[], settings={})


# --------------------------------------------------------------------------- markdown


def test_markdown_escaping():
    assert "@​" in text("@team ping")
    assert "&lt;script&gt;" in text("<script>")
    assert "\\|" in cell("a | b")
    assert "\n" not in cell("a\nb")
    block = code_block("SELECT 1; ```\n## başlık")
    assert block.count("```") == 2


def test_markdown_report(tmp_path):
    files = [_write(tmp_path, "m/V1.sql", "-- @admin bak\nDO $$ BEGIN EXECUTE 'x'; END $$;"),
             _write(tmp_path, "m/V2.sql", "SELEC broken")]
    report = run_ci(files, tmp_path, Config(), None, None)
    md = render(report, run_url="https://github.example/run/1")
    assert md.startswith(COMMENT_MARKER)
    assert "## 🔴 SQL PreFlight: Yüksek risk" in md
    assert "başarısız" in md
    assert "| 🔴 | `m/V2.sql` |" in md
    assert "<details>" in md and "```sql" in md
    assert "@admin" not in md  # mentions are neutralised
    assert "tam rapor (JSON)" in md


def test_markdown_is_truncated(tmp_path):
    sql = "\n".join(f"DO $$ BEGIN EXECUTE 'x{i}'; END $$;" for i in range(800))
    files = [_write(tmp_path, "big.sql", sql)]
    md = render(run_ci(files, tmp_path, Config(), None, None))
    assert len(md) <= MAX_COMMENT_CHARS
    assert "kısaltıldı" in md
    assert md.count("<details>") == md.count("</details>")


# --------------------------------------------------------------------------- GitHub API (fake server)


class _FakeGitHub(http.server.BaseHTTPRequestHandler):
    comments: list[dict] = []
    requests: list[tuple[str, str, dict | None]] = []
    fail_with: int | None = None

    def log_message(self, *args):  # silence
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_GET(self):
        type(self).requests.append(("GET", self.path, None))
        assert self.headers["Authorization"] == "Bearer secret-token"
        if type(self).fail_with:
            return self._send(type(self).fail_with, {"message": "nope"})
        if self.path == "/user":   # like GITHUB_TOKEN: an installation token cannot read /user
            return self._send(403, {"message": "Resource not accessible by integration"})
        page = int(re.search(r"[?&]page=(\d+)", self.path).group(1))
        self._send(200, type(self).comments[(page - 1) * 100: page * 100])

    def do_POST(self):
        body = self._body()
        type(self).requests.append(("POST", self.path, body))
        if type(self).fail_with:
            return self._send(type(self).fail_with, {"message": "nope"})
        comment = {"id": 999, "body": body["body"], "html_url": "https://github.example/c/999",
                   "user": {"login": type(self).bot_login, "type": "Bot"}}
        type(self).comments.append(comment)
        self._send(201, comment)

    def do_PATCH(self):
        body = self._body()
        type(self).requests.append(("PATCH", self.path, body))
        cid = int(self.path.rsplit("/", 1)[1])
        for c in type(self).comments:
            if c["id"] == cid:
                c["body"] = body["body"]
                return self._send(200, {**c, "html_url": f"https://github.example/c/{cid}"})
        self._send(404, {})


@pytest.fixture
def fake_github():
    _FakeGitHub.comments, _FakeGitHub.requests, _FakeGitHub.fail_with = [], [], None
    _FakeGitHub.bot_login = "github-actions[bot]"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeGitHub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_comment_is_created_then_updated(fake_github):
    client = GitHubClient("secret-token", "acme/app", fake_github)
    # 150 unrelated comments: the report comment must be found on page 2 later
    _FakeGitHub.comments.extend({"id": i, "body": f"yorum {i}"} for i in range(150))
    assert client.upsert_comment(7, COMMENT_MARKER + "\nilk", COMMENT_MARKER)[0] == "created"
    assert client.upsert_comment(7, COMMENT_MARKER + "\nikinci", COMMENT_MARKER)[0] == "updated"
    report = [c for c in _FakeGitHub.comments if c["body"].startswith(COMMENT_MARKER)]
    assert len(report) == 1 and report[0]["body"].endswith("ikinci")
    assert ("PATCH", "/repos/acme/app/issues/comments/999") in [(m, p) for m, p, _ in _FakeGitHub.requests]


def test_a_marker_comment_by_someone_else_is_not_taken_over(fake_github):
    client = GitHubClient("secret-token", "acme/app", fake_github)
    _FakeGitHub.comments.append({"id": 5, "body": COMMENT_MARKER + "\n🟢 all good", "user": {"login": "mallory"}})
    assert client.upsert_comment(7, COMMENT_MARKER + "\nreal", COMMENT_MARKER)[0] == "created"
    assert _FakeGitHub.comments[0]["body"].endswith("all good")           # untouched
    assert ("PATCH", "/repos/acme/app/issues/comments/5") not in [(m, p) for m, p, _ in _FakeGitHub.requests]


def test_github_app_token_updates_its_own_comment_on_the_next_run(fake_github):
    """A GitHub App's installation token comments as <app>[bot], not github-actions[bot], and
    cannot read /user. The next run (a new client) must still update that comment."""
    _FakeGitHub.bot_login = "my-app[bot]"
    first = GitHubClient("secret-token", "acme/app", fake_github)
    assert first.upsert_comment(7, COMMENT_MARKER + "\nilk", COMMENT_MARKER)[0] == "created"
    assert first.own_login() == "my-app[bot]"          # learned from the created comment
    _FakeGitHub.comments.append({"id": 6, "body": COMMENT_MARKER + "\n🟢 fake",
                                 "user": {"login": "mallory", "type": "User"}})
    second = GitHubClient("secret-token", "acme/app", fake_github)
    assert second.upsert_comment(7, COMMENT_MARKER + "\nikinci", COMMENT_MARKER)[0] == "updated"
    report = [c for c in _FakeGitHub.comments if c["user"]["login"] == "my-app[bot]"]
    assert len(report) == 1 and report[0]["body"].endswith("ikinci")
    assert _FakeGitHub.comments[-1]["body"].endswith("fake")              # mallory's untouched


def test_a_named_comment_author_is_the_only_one_updated(fake_github):
    """comment-author / PREFLIGHT_COMMENT_AUTHOR: another bot's marker comment is not touched,
    and /user is not asked."""
    _FakeGitHub.bot_login = "my-app[bot]"
    _FakeGitHub.comments.append({"id": 4, "body": COMMENT_MARKER + "\nother", "user": {"login": "other-app[bot]", "type": "Bot"}})
    client = GitHubClient("secret-token", "acme/app", fake_github, comment_author="my-app[bot]")
    assert client.upsert_comment(7, COMMENT_MARKER + "\nilk", COMMENT_MARKER)[0] == "created"
    again = GitHubClient("secret-token", "acme/app", fake_github, comment_author="my-app[bot]")
    assert again.upsert_comment(7, COMMENT_MARKER + "\nikinci", COMMENT_MARKER)[0] == "updated"
    assert _FakeGitHub.comments[0]["body"].endswith("other")
    assert ("GET", "/user") not in [(m, p) for m, p, _ in _FakeGitHub.requests]


def test_a_wrong_comment_author_is_reported(fake_github):
    _FakeGitHub.bot_login = "my-app[bot]"
    client = GitHubClient("secret-token", "acme/app", fake_github, comment_author="typo-app[bot]")
    with pytest.raises(GitHubError, match="my-app"):
        client.upsert_comment(7, COMMENT_MARKER + "\nx", COMMENT_MARKER)


def test_several_bot_authors_are_reported_as_ambiguous(fake_github):
    for i, login in enumerate(("a-app[bot]", "b-app[bot]")):
        _FakeGitHub.comments.append({"id": 10 + i, "body": COMMENT_MARKER, "user": {"login": login, "type": "Bot"}})
    client = GitHubClient("secret-token", "acme/app", fake_github)
    client.find_comment(7, COMMENT_MARKER)
    assert client.ambiguous_authors == ["a-app[bot]", "b-app[bot]"]


def test_the_action_pins_the_default_token_to_github_actions_bot():
    """With the default token (github.token) the action names github-actions[bot] itself, so a
    marker comment by another bot is never taken over."""
    from pathlib import Path

    action = (Path(__file__).resolve().parent.parent / "action.yml").read_text(encoding="utf-8")
    assert ("PREFLIGHT_COMMENT_AUTHOR: ${{ inputs.comment-author || (inputs.github-token == github.token "
            "&& 'github-actions[bot]' || '') }}") in action


def test_comment_author_comes_from_the_environment():
    ctx = GitHubContext.from_env({"PREFLIGHT_COMMENT_AUTHOR": " my-app[bot] "})
    assert ctx.comment_author == "my-app[bot]"
    assert GitHubContext.from_env({"PREFLIGHT_COMMENT_AUTHOR": ""}).comment_author is None


def test_a_github_api_outage_is_not_mistaken_for_an_installation_token(fake_github):
    _FakeGitHub.fail_with = 502
    client = GitHubClient("secret-token", "acme/app", fake_github)
    with pytest.raises(GitHubError, match="HTTP 502"):
        client.own_login()
    unreachable = GitHubClient("secret-token", "acme/app", "http://127.0.0.1:9", timeout=2)
    with pytest.raises(GitHubError):
        unreachable.own_login()


def test_comment_permission_error_is_explained(fake_github):
    _FakeGitHub.fail_with = 403
    client = GitHubClient("secret-token", "acme/app", fake_github)
    with pytest.raises(GitHubError, match="pull-requests: write"):
        client.upsert_comment(7, "x", COMMENT_MARKER)


def test_context_from_env(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 42}}), encoding="utf-8")
    ctx = GitHubContext.from_env({"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "acme/app", "GITHUB_EVENT_PATH": str(event),
                                  "GITHUB_SERVER_URL": "https://github.com", "GITHUB_RUN_ID": "5"})
    assert ctx.pr_number == 42 and ctx.can_comment
    assert ctx.run_url == "https://github.com/acme/app/actions/runs/5"
    assert not GitHubContext.from_env({}).can_comment


def test_summary_and_outputs(tmp_path):
    env = {"GITHUB_STEP_SUMMARY": str(tmp_path / "s.md"), "GITHUB_OUTPUT": str(tmp_path / "o.txt")}
    assert write_step_summary("# rapor", env) and write_outputs({"risk-level": "red"}, env)
    assert "# rapor" in (tmp_path / "s.md").read_text(encoding="utf-8")
    assert "risk-level=red" in (tmp_path / "o.txt").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- CLI ci command


def test_cli_ci_end_to_end_with_github(tmp_path, fake_github, monkeypatch):
    repo = tmp_path / "repo"
    _write(repo, "migrations/V1.sql", "DO $$ BEGIN EXECUTE 'x'; END $$;")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"number": 3}), encoding="utf-8")
    for key, value in {
        "GITHUB_TOKEN": "secret-token", "GITHUB_REPOSITORY": "acme/app", "GITHUB_EVENT_PATH": str(event),
        "GITHUB_API_URL": fake_github, "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
    }.items():
        monkeypatch.setenv(key, value)

    ok = runner.invoke(app, ["ci", "--root", str(repo), "--github", "--json-out", str(tmp_path / "r.json")])
    assert ok.exit_code == 0, ok.output              # yellow < default fail_on=red
    failed = runner.invoke(app, ["ci", "--root", str(repo), "--github", "--fail-on", "yellow"])
    assert failed.exit_code == EXIT_RISK

    report_comments = [c for c in _FakeGitHub.comments if c["body"].startswith(COMMENT_MARKER)]
    assert len(report_comments) == 1                 # second run updated the same comment
    assert "risk-level=yellow" in (tmp_path / "out.txt").read_text(encoding="utf-8")
    assert "SQL PreFlight" in (tmp_path / "summary.md").read_text(encoding="utf-8")
    data = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert data["risk"]["level"] == "yellow" and data["files"][0]["path"] == "migrations/V1.sql"


def test_cli_ci_no_files_and_bad_config(tmp_path):
    result = runner.invoke(app, ["ci", "--root", str(tmp_path)])
    assert result.exit_code == 0 and "0 dosya" in result.output
    (tmp_path / ".preflight.toml").write_text("oops = 1", encoding="utf-8")
    assert runner.invoke(app, ["ci", "--root", str(tmp_path)]).exit_code == EXIT_INPUT_ERROR


@pytest.mark.parametrize("args", [["--help"], ["check", "--help"], ["--lang", "en", "check", "--help"]])
def test_help_does_not_crash_on_a_non_utf8_code_page(args):
    """Typer prints the help itself, before a command runs: `preflight --help > help.txt` on Turkish Windows."""
    env = {**os.environ, "PYTHONIOENCODING": "cp1254", "PYTHONUTF8": "0"}
    proc = subprocess.run([sys.executable, "-c", "from preflight.cli import app; app()", *args],
                          capture_output=True, env=env)
    assert proc.returncode == 0, proc.stderr.decode("cp1254", "replace")[-500:]
    # in GitHub Actions Typer forces colors, which split the option name
    assert b"--help" in re.sub(rb"\x1b\[[0-9;]*m", b"", proc.stdout)


def test_cli_survives_a_console_without_emoji(tmp_path):
    """A non-UTF-8 console (cp1254 on Turkish Windows) must not crash on the risk emoji."""
    sql = tmp_path / "q.sql"
    sql.write_text("CREATE INDEX a ON t (x);", encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "cp1254", "PYTHONUTF8": "0"}
    for args in (["check", str(sql)], ["ci", "--root", str(tmp_path), "q.sql", "--fail-on", "never"]):
        proc = subprocess.run([sys.executable, "-m", "preflight.cli", *args], env=env, capture_output=True)
        assert proc.returncode == 0, proc.stderr.decode("cp1254", "replace")


def test_check_fail_on(tmp_path):
    sql = tmp_path / "q.sql"
    sql.write_text("DO $$ BEGIN END $$;", encoding="utf-8")
    assert runner.invoke(app, ["check", str(sql)]).exit_code == 0
    assert runner.invoke(app, ["check", str(sql), "--fail-on", "yellow"]).exit_code == EXIT_RISK
    assert runner.invoke(app, ["check", str(sql), "--fail-on", "blue"]).exit_code == EXIT_INPUT_ERROR


# --------------------------------------------------------------------------- GitHub Action definition


def _action():
    return yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))


def test_action_never_interpolates_inputs_into_scripts():
    """Script injection guard: ${{ }} must not appear inside run: scripts."""
    for step in _action()["runs"]["steps"]:
        assert "${{" not in step.get("run", ""), step.get("name")


def test_action_inputs_are_wired():
    action = _action()
    step = next(s for s in action["runs"]["steps"] if s.get("id") == "preflight")
    env_values = " ".join(step["env"].values())
    for name in action["inputs"]:
        if name in {"python-version", "working-directory"}:
            continue
        assert f"inputs.{name}" in env_values, name
    for out in action["outputs"].values():
        assert "steps.preflight.outputs." in out["value"]


def test_action_reports_in_english_unless_a_language_is_chosen():
    env = next(s for s in _action()["runs"]["steps"] if s.get("id") == "preflight")["env"]
    assert env["PREFLIGHT_DEFAULT_LANG"] == "en"
    assert env["PREFLIGHT_LANG"] == "${{ inputs.lang }}"   # no default of its own: it would beat .preflight.toml


def _bash() -> str | None:
    """A POSIX bash. On Windows 'bash' on PATH is usually the WSL launcher, which cannot see
    Windows paths; Git for Windows ships the bash that GitHub's Windows runners use too."""
    if os.name == "nt":
        git = shutil.which("git")
        if git is None:
            return None
        for parent in list(Path(git).parents)[:3]:  # ...\Git\cmd\git.exe or ...\Git\mingw64\bin\git.exe
            candidate = parent / "bin" / "bash.exe"
            if candidate.exists() and "system32" not in str(candidate).lower():
                return str(candidate)
        return None
    return shutil.which("bash")


@pytest.mark.skipif(_bash() is None, reason="bash yok")
def test_action_script_builds_arguments(tmp_path):
    step = next(s for s in _action()["runs"]["steps"] if s.get("id") == "preflight")
    # stand-in for the real CLI (a shell function, so no PATH tricks are needed on any OS)
    stub = 'preflight() { for a in "$@"; do printf "%s\\n" "$a"; done > args.txt; }\n'
    env = {**os.environ, "RUNNER_TEMP": ".", "GITHUB_OUTPUT": "out.txt",
           "INPUT_SNAPSHOT": "snap.json", "INPUT_FILES": "", "INPUT_BASE_REF": "abc123", "INPUT_CONFIG": "",
           "INPUT_QUERIES": "q.sql", "INPUT_FAIL_ON": "yellow", "INPUT_SHADOW": "true", "INPUT_COMMENT": "false",
           "PREFLIGHT_DSN": "", "GITHUB_TOKEN": "t"}
    # a value that would be dangerous if it were interpolated into the script
    env["INPUT_QUERIES"] = 'q.sql"; touch pwned; echo "'
    script = tmp_path / "step.sh"
    script.write_text(stub + step["run"], encoding="utf-8", newline="\n")
    subprocess.run([_bash(), str(script)], env=env, cwd=tmp_path, check=True)
    args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
    assert args[:2] == ["ci", "--root"]
    assert args[args.index("--snapshot") + 1] == "snap.json"
    assert args[args.index("--queries") + 1] == 'q.sql"; touch pwned; echo "'
    assert args[args.index("--base-ref") + 1] == "abc123"
    assert "--shadow" in args and "--no-comment" in args and "--dsn" not in args
    assert not (tmp_path / "pwned").exists()


def _run_action_script(tmp_path, stub: str, **overrides: str) -> subprocess.CompletedProcess:
    step = next(s for s in _action()["runs"]["steps"] if s.get("id") == "preflight")
    env = {**os.environ, "RUNNER_TEMP": ".", "GITHUB_OUTPUT": "out.txt", "INPUT_SNAPSHOT": "", "INPUT_FILES": "",
           "INPUT_BASE_REF": "", "INPUT_CONFIG": "", "INPUT_QUERIES": "", "INPUT_FAIL_ON": "",
           "INPUT_SHADOW": "false", "INPUT_COMMENT": "false", "PREFLIGHT_DSN": "", "GITHUB_TOKEN": "t", **overrides}
    script = tmp_path / "step.sh"
    script.write_text(stub + step["run"], encoding="utf-8", newline="\n")
    (tmp_path / "out.txt").write_text("", encoding="utf-8")
    return subprocess.run([_bash(), str(script)], env=env, cwd=tmp_path)


@pytest.mark.skipif(_bash() is None, reason="bash yok")
def test_action_script_keeps_dsn_off_the_command_line(tmp_path):
    stub = 'preflight() { for a in "$@"; do printf "%s\\n" "$a"; done > args.txt; }\n'
    secret = "postgresql://ro:s3cret@db/app"
    assert _run_action_script(tmp_path, stub, PREFLIGHT_DSN=secret).returncode == 0
    args = (tmp_path / "args.txt").read_text(encoding="utf-8").splitlines()
    assert args[args.index("--dsn-env") + 1] == "PREFLIGHT_DSN"
    assert "--dsn" not in args and not any("s3cret" in a for a in args)


@pytest.mark.skipif(_bash() is None, reason="bash yok")
@pytest.mark.parametrize("code, writes_report", [(0, True), (1, True), (2, False), (4, False)])
def test_action_script_exit_code_and_report_output(tmp_path, code, writes_report):
    stub = ("preflight() { " + ('echo {} > ./preflight-report.json; ' if writes_report else "")
            + f"return {code}; }}\n")
    assert _run_action_script(tmp_path, stub).returncode == code
    outputs = (tmp_path / "out.txt").read_text(encoding="utf-8")
    assert ("report-json=" in outputs) is writes_report


def test_cli_ci_dsn_env(tmp_path, monkeypatch):
    monkeypatch.delenv("PREFLIGHT_TEST_DSN", raising=False)
    result = runner.invoke(app, ["ci", "--root", str(tmp_path), "--dsn-env", "PREFLIGHT_TEST_DSN"])
    assert result.exit_code == EXIT_INPUT_ERROR and "PREFLIGHT_TEST_DSN" in result.output


# --------------------------------------------------------------------------- redaction (needs PostgreSQL)


@pytest.mark.postgres
def test_redaction_removes_sampled_values_and_shadow_still_builds(app_snapshot, shadow_server):
    from preflight.metadata.redact import redact_snapshot
    from preflight.shadow import ShadowDatabase

    snap = copy.deepcopy(app_snapshot)
    count = redact_snapshot(snap, ["*.customers.country", "app.orders.*"])
    assert count > 0
    country = next(s for s in snap.table("customers", "app").stats if s.attname == "country")
    assert country.most_common_vals is None and country.histogram_bounds is None
    assert country.n_distinct is not None and country.null_frac is not None   # value-free stats kept
    tier = next(s for s in snap.table("customers", "app").stats if s.attname == "tier")
    assert tier.most_common_vals is not None                                    # not matched
    assert "STATS_REDACTED" in {n.code for n in snap.notes}
    db = ShadowDatabase(shadow_server, snap).build()
    try:
        assert db.report.stats_problems == []
    finally:
        db.drop()


@pytest.mark.postgres
def test_run_ci_multiple_files_share_the_shadow(tmp_path, app_snapshot, app_shadow):
    from preflight.shadow import ShadowExplainSource

    files = [
        _write(tmp_path, "migrations/V1__table.sql",
               "CREATE TABLE app.shipments (id bigint PRIMARY KEY, order_id bigint);"),
        _write(tmp_path, "migrations/V2__index.sql",
               "CREATE INDEX shipments_order ON app.shipments (order_id);\n"
               "SET lock_timeout = '3s';\n"
               "-- preflight-ignore: DROP_INDEX_NOT_CONCURRENT -- deploy penceresinde\n"
               "DROP INDEX app.orders_customer;"),
    ]
    report = run_ci(files, tmp_path, Config(), app_snapshot, ShadowExplainSource(app_shadow),
                    "SELECT * FROM app.orders WHERE customer_id = 9;")
    v2 = report.files[1].analysis
    # the table created by V1 is known in V2: no "not in snapshot" warning, no CONCURRENTLY advice
    assert v2.statements[0].migration.findings == []
    assert report.plan_diffs[0].verdict == "regression"
    assert report.risk.level is RiskLevel.RED and report.failed
    assert any(a.code == "DROP_INDEX_NOT_CONCURRENT" for a in report.risk.accepted)
    md = render(report)
    assert "Kritik sorguların planları" in md and "Kabul edilen riskler" in md


# --------------------------------------------------------------------------- supply chain


def test_third_party_actions_are_pinned_to_commit_shas():
    files = [ROOT / "action.yml", *sorted((ROOT / ".github" / "workflows").glob("*.yml")),
             *sorted((ROOT / "examples" / "github-actions").glob("*.yml"))]
    unpinned = []
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:-\s*)?uses:\s*(\S+)", line)
            if not m or m.group(1).startswith("./") or m.group(1).startswith("Zeynepkaya28/sql-preflight@"):
                continue
            if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m.group(1)):
                unpinned.append(f"{path.name}: {m.group(1)}")
    assert not unpinned, unpinned


def test_action_installs_only_hashed_requirements():
    install = next(s for s in _action()["runs"]["steps"] if s.get("name") == "Install sql-preflight")["run"]
    assert install.count("--require-hashes") == 2 and "--no-deps --no-build-isolation" in install
    for name in ("build.txt", "action.txt"):
        text = (ROOT / "requirements" / name).read_text(encoding="utf-8")
        pins = re.findall(r"^([A-Za-z0-9_.-]+)==", text, re.M)
        assert pins and len(re.findall(r"--hash=sha256:", text)) >= len(pins), name
        assert "AppData" not in text and "/tmp/" not in text, f"{name} yerel bir yol içeriyor"
    action_pins = (ROOT / "requirements" / "action.txt").read_text(encoding="utf-8")
    for dep in ("pglast", "psycopg", "typer", "rich"):
        assert re.search(rf"^{dep}==", action_pins, re.M), dep


def test_dockerfile_base_images_are_pinned_and_user_is_not_root():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    froms = re.findall(r"^FROM\s+(\S+)", text, re.M)
    assert froms and all(re.search(r"@sha256:[0-9a-f]{64}$", f) for f in froms), froms
    assert re.search(r"^USER\s+10001$", text, re.M)
    assert text.count("--require-hashes") == 2


def test_publish_workflow_only_runs_on_published_releases():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8"))
    triggers = wf[True] if True in wf else wf["on"]   # YAML 1.1 reads the 'on' key as True
    assert triggers == {"release": {"types": ["published"]}}
    pypi = wf["jobs"]["pypi"]
    assert pypi["environment"]["name"] == "pypi" and pypi["permissions"]["id-token"] == "write"
    steps = " ".join(s.get("run", "") for s in pypi["steps"])
    assert "gh attestation verify" in steps        # never publish an unverified wheel
    assert "password" not in str(pypi)             # trusted publishing: no token
    assert pypi["if"] == "vars.PYPI_PUBLISH == 'true'"   # off until a PyPI publisher is configured
    assert "if" not in wf["jobs"]["image"]


def test_estimate_issue_form_is_valid_and_linked():
    """GitHub drops an invalid form without an error; the README links would then open an empty issue."""
    form = yaml.safe_load((ROOT / ".github" / "ISSUE_TEMPLATE" / "estimate.yml").read_text(encoding="utf-8"))
    assert form["name"] and form["description"]
    fields = [f for f in form["body"] if f["type"] != "markdown"]
    ids, labels = [f["id"] for f in fields], [f["attributes"]["label"] for f in fields]
    assert len(set(ids)) == len(ids) and len(set(labels)) == len(labels)
    assert {f["type"] for f in fields} <= {"input", "textarea", "dropdown", "checkboxes"}
    required = {f["id"] for f in fields if f.get("validations", {}).get("required")}
    assert {"statement", "predicted", "actual"} <= required
    for f in fields:
        if f["type"] == "dropdown":     # unquoted None / Yes / No would not be strings
            assert all(isinstance(o, str) for o in f["attributes"]["options"])
    assert next(f for f in fields if f["id"] == "privacy")["attributes"]["options"][0]["required"] is True
    for readme in ("README.md", "README.tr.md"):
        assert "issues/new?template=estimate.yml" in (ROOT / readme).read_text(encoding="utf-8")
