"""SARIF / GitLab Code Quality export, [[generate]] for framework migrations, remote Docker."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from preflight.analyzers.pipeline import analyze_script
from preflight.ci import discover_files, run_ci
from preflight.cli import EXIT_INPUT_ERROR, app
from preflight.config import ConfigError, load_config
from preflight.export import collect, to_codequality, to_sarif
from preflight.shadow.server import docker_endpoint

runner = CliRunner()
SQL = """\
-- preflight-ignore: DYNAMIC_CODE -- bakım bloğu, gözden geçirildi
DO $$ BEGIN PERFORM 1; END $$;
TRUNCATE shop.audit_log;
DO $$ BEGIN PERFORM 2; END $$;
"""


def _findings():
    return collect("db/V1.sql", analyze_script(SQL))


def test_sarif_is_valid_2_1_0_with_suppressions():
    sarif = to_sarif(_findings())
    assert sarif["version"] == "2.1.0" and sarif["$schema"].endswith("sarif-2.1.0.json")
    run = sarif["runs"][0]
    ids = [r["id"] for r in run["tool"]["driver"]["rules"]]
    assert len(ids) == len(set(ids))
    for result in run["results"]:
        assert run["tool"]["driver"]["rules"][result["ruleIndex"]]["id"] == result["ruleId"]
        assert result["level"] in {"error", "warning"}
        loc = result["locations"][0]["physicalLocation"]
        assert loc["artifactLocation"]["uri"] == "db/V1.sql" and loc["region"]["startLine"] >= 1
    dynamic = [r for r in run["results"] if r["ruleId"] == "DYNAMIC_CODE"]
    # line 2 was accepted with a reason (kept, suppressed); line 4 was not
    assert {r["locations"][0]["physicalLocation"]["region"]["startLine"]: "suppressions" in r for r in dynamic} \
        == {2: True, 4: False}
    assert dynamic[0]["suppressions"][0]["justification"] == "bakım bloğu, gözden geçirildi"


def test_codequality_format():
    report = to_codequality(_findings())
    assert report and all(set(r) == {"description", "check_name", "fingerprint", "severity", "location"} for r in report)
    assert {r["severity"] for r in report} <= {"critical", "major"}
    assert len({r["fingerprint"] for r in report}) == len(report)
    assert not any(r["check_name"] == "DYNAMIC_CODE" and r["location"]["lines"]["begin"] == 2 for r in report)
    assert to_codequality(_findings()) == report   # stable fingerprints


def test_parse_errors_and_file_errors_are_findings():
    found = collect("x.sql", analyze_script("SELECT 1;\nUPDATE SET x = 1;"))
    assert [(f.code, f.line) for f in found] == [("PARSE_ERROR", 2)]
    assert collect("y.sql", None, "okunamadı")[0].code == "FILE_ERROR"


def test_cli_writes_both_formats(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "V1.sql").write_text(SQL, encoding="utf-8")
    sarif, cq = tmp_path / "r.sarif", tmp_path / "cq.json"
    result = runner.invoke(app, ["ci", "--root", str(tmp_path), "db/V1.sql", "--fail-on", "never",
                                 "--sarif-out", str(sarif), "--codequality-out", str(cq)])
    assert result.exit_code == 0, result.output
    assert json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]["results"]
    assert json.loads(cq.read_text(encoding="utf-8"))[0]["location"]["path"] == "db/V1.sql"


# --------------------------------------------------------------------------- [[generate]]


def _django_repo(tmp_path: Path, exit_code: int = 0) -> Path:
    """A repository whose 'manage.py sqlmigrate' prints SQL (stands in for Django)."""
    (tmp_path / "shop" / "migrations").mkdir(parents=True)
    (tmp_path / "shop" / "migrations" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "shop" / "migrations" / "0042_add_note.py").write_text("# django migration\n", encoding="utf-8")
    (tmp_path / "manage.py").write_text(
        "import sys\n"
        "assert sys.argv[1:] == ['sqlmigrate', 'shop', '0042_add_note'], sys.argv\n"
        f"if {exit_code}:\n    print('CommandError: no such migration', file=sys.stderr); sys.exit({exit_code})\n"
        "print('BEGIN;')\nprint('ALTER TABLE shop_order ADD COLUMN note text DEFAULT now()::text;')\nprint('COMMIT;')\n",
        encoding="utf-8")
    python = Path(sys.executable).as_posix()
    (tmp_path / ".preflight.toml").write_text(
        f"[[generate]]\npreset = \"django\"\ncommand = ['{python}', 'manage.py', 'sqlmigrate', '{{app}}', '{{name}}']\n",
        encoding="utf-8")
    return tmp_path


def test_django_migration_is_turned_into_sql(tmp_path):
    root = _django_repo(tmp_path)
    config = load_config(root=root)
    assert discover_files(config, root) == ["shop/migrations/0042_add_note.py"]   # __init__.py does not match
    report = run_ci(["shop/migrations/0042_add_note.py"], root, config, None, None)
    file = report.files[0]
    assert file.error is None and file.generated_by == "django"
    assert [sa.statement.statement_type for sa in file.analysis.statements] == ["BEGIN", "ALTER TABLE", "COMMIT"]
    assert "GENERATED_SQL" in {n.code for n in file.analysis.notes}


def test_generator_failure_is_reported_not_skipped(tmp_path):
    root = _django_repo(tmp_path, exit_code=1)
    report = run_ci(["shop/migrations/0042_add_note.py"], root, load_config(root=root), None, None)
    assert "no such migration" in report.files[0].error and report.failed


def test_changed_framework_files_are_discovered_from_git(tmp_path):
    root = _django_repo(tmp_path)
    git = ["git", "-C", str(root), "-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "manage.py", ".preflight.toml"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    base = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "migration"], check=True)
    assert discover_files(load_config(root=root), root, base_ref=base) == ["shop/migrations/0042_add_note.py"]


@pytest.mark.parametrize("toml, error", [
    ("[[generate]]\npreset = 'rails'\n", "bilinmeyen preset"),
    ("[[generate]]\nmatch = 'x'\ncommand = 'python manage.py'\n", "metin listesi"),
    ("[[generate]]\nmatch = '('\ncommand = ['x']\n", "geçersiz"),
    ("[[generate]]\ncommand = ['x']\n", "'match'"),
])
def test_invalid_generators(tmp_path, toml, error):
    (tmp_path / ".preflight.toml").write_text(toml, encoding="utf-8")
    with pytest.raises(ConfigError, match=error):
        load_config(root=tmp_path)
    assert runner.invoke(app, ["ci", "--root", str(tmp_path)]).exit_code == EXIT_INPUT_ERROR


# --------------------------------------------------------------------------- Docker endpoint


def test_remote_docker_daemon_is_reached_by_its_host_name():
    assert docker_endpoint("", container=False) == ("127.0.0.1", "127.0.0.1::5432")
    assert docker_endpoint("unix:///var/run/docker.sock", container=False) == ("127.0.0.1", "127.0.0.1::5432")
    assert docker_endpoint("tcp://localhost:2375", container=False) == ("127.0.0.1", "127.0.0.1::5432")
    assert docker_endpoint("tcp://docker:2375", container=False) == ("docker", "5432")   # GitLab docker:dind
    # inside the published image, talking to the host daemon through its socket: reach the shadow by IP
    assert docker_endpoint("", container=True) == (None, None)
    assert docker_endpoint("tcp://docker:2375", container=True) == ("docker", "5432")


def test_gitlab_example_uses_existing_options():
    import yaml

    ci = yaml.safe_load((Path(__file__).parent.parent / "examples" / "gitlab" / ".gitlab-ci.yml").read_text(encoding="utf-8"))
    job = ci["preflight"]
    script = " ".join(job["script"])
    for option in ("--base-ref", "--codequality-out", "--markdown-out", "--json-out"):
        assert option in script
    assert job["artifacts"]["reports"]["codequality"] == "gl-code-quality-report.json"
    assert job["variables"]["DOCKER_HOST"] == "tcp://docker:2375"
    install = " ".join(ci[".install_preflight"])
    assert install.count("--require-hashes") == 2
    import typer

    ci_command = typer.main.get_command(app).commands["ci"]   # help text is colored on CI: read the options
    options = {o for p in ci_command.params for o in getattr(p, "opts", [])}
    assert {"--codequality-out", "--sarif-out", "--base-ref", "--markdown-out", "--json-out"} <= options
