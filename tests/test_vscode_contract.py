"""Contract between the CLI's JSON report and the VS Code extension.

vscode-extension/src/contract.json lists every field the extension reads; these tests
generate real reports with the CLI and check that each field is there. With
UPDATE_VSCODE_FIXTURES=1 the reports are also written to vscode-extension/test/fixtures/
for the extension's own unit tests.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from preflight.cli import app

ROOT = Path(__file__).parent.parent
EXT = ROOT / "vscode-extension"
CONTRACT = json.loads((EXT / "src" / "contract.json").read_text(encoding="utf-8"))
runner = CliRunner()

SQL = """\
-- preflight-ignore: INDEX_NOT_CONCURRENT -- tablo yeni, boş
CREATE INDEX orders_status ON shop.orders (status);
BEGIN; ALTER TABLE shop.orders ADD CONSTRAINT total_pos CHECK (total >= 0); COMMIT;
DELETE FROM shop.users WHERE status = 'passive';
UPDATE shop.orders SET status = 'x' WHERE id = 1;
DELETE FROM shop.audit_log;
"""


def has_path(data: Any, path: str) -> bool:
    head, _, rest = path.partition(".")
    many = head.endswith("[]")
    key = head[:-2] if many else head
    if not isinstance(data, dict) or key not in data:
        return False
    value = data[key]
    if many:
        if not isinstance(value, list):
            return False
        return True if not rest else any(has_path(item, rest) for item in value)
    return True if not rest else has_path(value, rest)


def test_has_path():
    assert has_path({"a": [{"b": 1}, {"c": {"d": 2}}]}, "a[].c.d")
    assert not has_path({"a": [{"b": 1}]}, "a[].c")
    assert has_path({"e": []}, "e[]")


def _save(name: str, report: dict) -> None:
    # Fixtures are committed: never let a local path (user name, temp dirs) into them.
    report["source"] = Path(report["source"]).name
    if os.environ.get("UPDATE_VSCODE_FIXTURES") == "1":
        (EXT / "test" / "fixtures" / name).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.postgres
def test_cli_report_satisfies_extension_contract(snapshot, tmp_path):
    snap = tmp_path / "snap.json"
    snapshot.save(snap)
    sql = tmp_path / "q.sql"
    sql.write_text(SQL, encoding="utf-8")
    result = runner.invoke(app, ["check", str(sql), "--snapshot", str(snap), "--json"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["report_version"] >= CONTRACT["minReportVersion"]
    missing = [f for f in CONTRACT["fields"] if not has_path(report, f)]
    assert not missing, f"CLI raporunda eklentinin kullandığı alanlar yok: {missing}"
    _save("report.json", report)


def test_syntax_error_report(tmp_path):
    sql = tmp_path / "bad.sql"
    sql.write_text("SELECT 1;\nUPDATE SET x = 1;", encoding="utf-8")
    result = runner.invoke(app, ["check", str(sql), "--json"])
    report = json.loads(result.stdout)
    assert report["errors"][0]["line"] == 2
    _save("report_syntax_error.json", report)


def test_fixtures_exist_for_extension_tests():
    for name in ("report.json", "report_syntax_error.json"):
        path = EXT / "test" / "fixtures" / name
        assert path.exists(), f"{name} yok: UPDATE_VSCODE_FIXTURES=1 pytest tests/test_vscode_contract.py ile üretin."
        text = path.read_text(encoding="utf-8")
        assert ":\\\\" not in text and "/tmp/" not in text and "AppData" not in text, f"{name} yerel bir yol içeriyor"
