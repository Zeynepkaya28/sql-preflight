"""Migration tool presets (Alembic, dbmate, goose) and the pre-commit entry point (ci --filter)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from preflight import i18n
from preflight.ci import discover_files, run_ci
from preflight.cli import app
from preflight.config import ConfigError, load_config
from preflight.migration_tools import up_section

runner = CliRunner()


@pytest.fixture(autouse=True)
def _reset_language(monkeypatch):
    monkeypatch.delenv(i18n.ENV_VAR, raising=False)
    i18n._explicit.set(None)
    i18n._configured.set(None)
    yield
    i18n._explicit.set(None)
    i18n._configured.set(None)

DBMATE = """\
-- migrate:up
CREATE TABLE users (id bigint PRIMARY KEY);
CREATE INDEX users_id ON users (id);

-- migrate:down
DROP TABLE users;
"""

GOOSE = """\
-- +goose Up
-- +goose StatementBegin
ALTER TABLE users ADD COLUMN email text;
-- +goose StatementEnd

-- +goose Down
ALTER TABLE users DROP COLUMN email;
"""


# --------------------------------------------------------------------------- up section


def test_dbmate_keeps_only_up_and_line_numbers():
    out = up_section(DBMATE, "dbmate")
    lines = out.splitlines()
    assert lines[0] == "BEGIN;"                              # the marker line opens the transaction
    assert lines[1].startswith("CREATE TABLE") and lines[2].startswith("CREATE INDEX")
    assert "DROP" not in out
    assert len(lines) == len(DBMATE.splitlines()) + 1 and lines[-1] == "COMMIT;"


def test_dbmate_transaction_false_is_not_wrapped():
    out = up_section("-- migrate:up transaction:false\nCREATE INDEX CONCURRENTLY i ON t (a);\n-- migrate:down\nDROP INDEX i;\n",
                     "dbmate")
    assert "BEGIN" not in out and "COMMIT" not in out and "CONCURRENTLY" in out and "DROP" not in out


def test_dbmate_several_sections():
    text = "-- migrate:up\nSELECT 1;\n-- migrate:down\nSELECT 2;\n-- migrate:up\nSELECT 3;\n-- migrate:down\nSELECT 4;\n"
    out = up_section(text, "dbmate")
    assert "SELECT 1" in out and "SELECT 3" in out and "SELECT 2" not in out and "SELECT 4" not in out
    assert out.count("BEGIN;") == 1 and out.count("COMMIT;") == 1


def test_goose_up_and_no_transaction():
    out = up_section(GOOSE, "goose")
    assert "ADD COLUMN" in out and "DROP COLUMN" not in out and out.startswith("BEGIN;")
    plain = up_section("-- +goose NO TRANSACTION\n" + GOOSE, "goose")
    assert "BEGIN" not in plain and "ADD COLUMN" in plain


def test_file_without_markers_is_not_claimed():
    assert up_section("ALTER TABLE t ADD c int;\n", "goose") is None
    assert up_section("ALTER TABLE t ADD c int;\n", "dbmate") is None


def _dbmate_repo(tmp_path: Path) -> Path:
    (tmp_path / "db" / "migrations").mkdir(parents=True)
    (tmp_path / "db" / "migrations" / "20261201_users.sql").write_text(DBMATE, encoding="utf-8")
    (tmp_path / "db" / "migrations" / "20261202_idx.sql").write_text(
        "-- migrate:up\nCREATE INDEX CONCURRENTLY i ON shop.orders (id);\n-- migrate:down\nDROP INDEX shop.i;\n",
        encoding="utf-8")
    (tmp_path / ".preflight.toml").write_text('[[generate]]\npreset = "dbmate"\n', encoding="utf-8")
    return tmp_path


def test_dbmate_preset_in_ci(tmp_path):
    root = _dbmate_repo(tmp_path)
    config = load_config(root=root)
    report = run_ci(discover_files(config, root), root, config, None, None)
    users, _ = report.files
    assert users.generated_by == "dbmate"
    assert [sa.statement.statement_type for sa in users.analysis.statements] == ["BEGIN", "CREATE TABLE", "CREATE INDEX", "COMMIT"]
    assert all("DROP" not in sa.statement.sql for sa in users.analysis.statements)
    assert users.analysis.statements[1].statement.line == 2                # same line as in the file


@pytest.mark.postgres
def test_dbmate_concurrently_without_transaction_false_is_caught(tmp_path, snapshot):
    """dbmate runs the up part in a transaction; CREATE INDEX CONCURRENTLY would fail there."""
    root = _dbmate_repo(tmp_path)
    report = run_ci(["db/migrations/20261202_idx.sql"], root, load_config(root=root), snapshot, None)
    idx = report.files[0].analysis
    codes = {n.code for sa in idx.statements for n in [*sa.notes, *(sa.locks.notes if sa.locks else [])]}
    assert "NOT_ALLOWED_IN_TRANSACTION" in codes


# --------------------------------------------------------------------------- alembic


def _alembic_repo(tmp_path: Path) -> Path:
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "aaa111_create_users.py").write_text(
        "revision: str = 'aaa111'\ndown_revision: Union[str, Sequence[str], None] = None\n", encoding="utf-8")
    (versions / "bbb222_add_email.py").write_text(
        'revision = "bbb222"\ndown_revision = "aaa111"\n', encoding="utf-8")
    (versions / "__init__.py").write_text("", encoding="utf-8")
    # stands in for `alembic upgrade <down>:<rev> --sql`
    (tmp_path / "fake_alembic.py").write_text(
        "import sys\n"
        "assert sys.argv[1] == 'upgrade' and sys.argv[3] == '--sql', sys.argv\n"
        "down, rev = sys.argv[2].split(':')\n"
        "print('BEGIN;')\n"
        "print({'aaa111': 'CREATE TABLE users (id int);', 'bbb222': 'ALTER TABLE users ADD email text;'}[rev])\n"
        "print(f'-- from {down}')\n"
        "print('COMMIT;')\n", encoding="utf-8")
    python = Path(sys.executable).as_posix()
    (tmp_path / ".preflight.toml").write_text(
        f"[[generate]]\npreset = \"alembic\"\ncommand = ['{python}', 'fake_alembic.py', 'upgrade', '{{down}}:{{rev}}', '--sql']\n",
        encoding="utf-8")
    return tmp_path


def test_alembic_range_comes_from_the_file(tmp_path):
    root = _alembic_repo(tmp_path)
    config = load_config(root=root)
    files = discover_files(config, root)
    assert files == ["migrations/versions/aaa111_create_users.py", "migrations/versions/bbb222_add_email.py"]
    report = run_ci(files, root, config, None, None)
    first, second = report.files
    assert first.error is None and second.error is None
    assert "-- from base" in first.analysis.parse.statements[-1].sql or any(
        "base" in s.leading_comments for s in first.analysis.parse.statements if s.leading_comments)
    assert [sa.statement.statement_type for sa in second.analysis.statements] == ["BEGIN", "ALTER TABLE", "COMMIT"]


def test_alembic_merge_revision_is_reported(tmp_path):
    root = _alembic_repo(tmp_path)
    merge = root / "migrations" / "versions" / "ccc333_merge.py"
    merge.write_text("revision = 'ccc333'\ndown_revision = ('aaa111', 'bbb222')\n", encoding="utf-8")
    report = run_ci(["migrations/versions/ccc333_merge.py"], root, load_config(root=root), None, None)
    assert "content" in report.files[0].error and report.failed


# --------------------------------------------------------------------------- configuration and pre-commit


@pytest.mark.parametrize("toml, error", [
    ("[[generate]]\nmatch = 'x'\nsection = 'flyway'\n", "section"),
    ("[[generate]]\npreset = 'goose'\ncommand = ['x']\n", "command"),
    ("[[generate]]\nmatch = 'x'\ncommand = ['x']\ncontent = '('\n", "geçersiz"),
    ("[[generate]]\nmatch = 'x'\ncommand = ['x']\ndefaults = { a = 1 }\n", "defaults"),
])
def test_invalid_generator_settings(tmp_path, toml, error):
    (tmp_path / ".preflight.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError, match=error):
        load_config(root=tmp_path)


def test_ci_filter_keeps_only_selected_files(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "a.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("print('not a migration')\n", encoding="utf-8")
    config = load_config(root=tmp_path)
    assert discover_files(config, tmp_path, ["db/a.sql", "app.py"], filter_explicit=True) == ["db/a.sql"]
    assert discover_files(config, tmp_path, ["db/a.sql", "app.py"]) == ["app.py", "db/a.sql"]
    result = runner.invoke(app, ["--lang", "en", "ci", "--root", str(tmp_path), "--filter", "--no-shadow",
                                 "db/a.sql", "app.py"])
    assert result.exit_code == 0, result.output
    assert "1 file" in " ".join(result.stdout.split())


def test_pre_commit_hook_definition():
    import yaml

    hooks = yaml.safe_load((Path(__file__).parents[1] / ".pre-commit-hooks.yaml").read_text(encoding="utf-8"))
    hook = {h["id"]: h for h in hooks}["sql-preflight"]
    assert hook["entry"].split()[:3] == ["preflight", "ci", "--filter"]
    assert hook["language"] == "python" and hook["require_serial"] is True
