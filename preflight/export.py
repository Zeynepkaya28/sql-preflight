"""Findings in standard formats code hosts render next to the diff.

* SARIF 2.1.0 (https://docs.oasis-open.org/sarif/sarif/v2.1.0/sarif-v2.1.0.html), shown by
  GitHub code scanning (https://docs.github.com/en/code-security/code-scanning/integrating-with-code-scanning/sarif-support-for-code-scanning).
  Accepted risks are kept as *suppressed* results with their justification, so they stay visible.
* GitLab Code Quality (CodeClimate subset,
  https://docs.gitlab.com/ci/testing/code_quality/#code-quality-report-format), shown in merge
  requests. It has no suppression concept, so accepted risks are left out there.

🔴 maps to error / critical, 🟡 to warning / major. 🟢 produces no result.
"""

from __future__ import annotations

from preflight.i18n import msg

import hashlib
from dataclasses import dataclass
from typing import Any

from preflight import __version__
from preflight.analyzers.pipeline import ScriptAnalysis
from preflight.scoring import RiskLevel

INFORMATION_URI = "https://github.com/Zeynepkaya28/sql-preflight"
_SCRIPT_LEVEL = {"LOCK_HELD_ACROSS_STATEMENTS", "UNCLOSED_TRANSACTION", "QUERY_BREAKS", "PLAN_REGRESSION",
                 "STATS_LOST_AFTER_MIGRATION", "SNAPSHOT_MISSING", "NO_ESTIMATE_SOURCE"}


@dataclass
class Finding:
    path: str
    line: int
    level: RiskLevel
    code: str
    message: str
    suppressed: str | None = None     # justification of an accepted risk


def collect(path: str, analysis: ScriptAnalysis | None, error: str | None = None) -> list[Finding]:
    """Findings of one analyzed file (statement-level reasons at the statement's line)."""
    if error is not None or analysis is None:
        return [Finding(path, 1, RiskLevel.RED, "FILE_ERROR", error or msg("Dosya analiz edilemedi.", "The file could not be analyzed."))]
    out: list[Finding] = []
    for err in analysis.parse.errors:
        out.append(Finding(path, err.line or 1, RiskLevel.RED, "PARSE_ERROR", msg(f"Sözdizimi hatası: {err.message}", f"Syntax error: {err.message}")))
    for sa in analysis.statements:
        if sa.risk is None:
            continue
        line = sa.statement.line
        for r in sa.risk.reasons:
            if r.level is not RiskLevel.GREEN:
                out.append(Finding(path, line, r.level, r.code, r.message))
        for a in sa.risk.accepted:
            out.append(Finding(path, line, a.level, a.code, a.message, suppressed=a.reason))
    if analysis.risk is not None:
        first = analysis.statements[0].statement.line if analysis.statements else 1
        for r in analysis.risk.reasons:
            if r.code in _SCRIPT_LEVEL and r.level is not RiskLevel.GREEN:
                out.append(Finding(path, first, r.level, r.code, r.message))
    return out


def to_sarif(findings: list[Finding]) -> dict[str, Any]:
    codes = sorted({f.code for f in findings})
    rules = [{"id": c, "name": c.title().replace("_", ""),
              "shortDescription": {"text": c.replace("_", " ").lower()},
              "helpUri": f"{INFORMATION_URI}#readme"} for c in codes]
    results = []
    for f in findings:
        result: dict[str, Any] = {
            "ruleId": f.code,
            "ruleIndex": codes.index(f.code),
            "level": "error" if f.level is RiskLevel.RED else "warning",
            "message": {"text": f.message},
            "locations": [{"physicalLocation": {
                "artifactLocation": {"uri": f.path.replace("\\", "/")},
                "region": {"startLine": max(1, f.line)},
            }}],
            "partialFingerprints": {"preflight/v1": _fingerprint(f)},
        }
        if f.suppressed is not None:
            result["suppressions"] = [{"kind": "inSource", "justification": f.suppressed}]
        results.append(result)
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {"name": "SQL PreFlight", "version": __version__,
                                "informationUri": INFORMATION_URI, "rules": rules}},
            "results": results,
        }],
    }


def to_codequality(findings: list[Finding]) -> list[dict[str, Any]]:
    return [{
        "description": f.message,
        "check_name": f.code,
        "fingerprint": _fingerprint(f),
        "severity": "critical" if f.level is RiskLevel.RED else "major",
        "location": {"path": f.path.replace("\\", "/"), "lines": {"begin": max(1, f.line)}},
    } for f in findings if f.suppressed is None]


def _fingerprint(f: Finding) -> str:
    # stable across runs as long as the finding does not change; the line is left out on
    # purpose so that inserting a line above does not turn it into a "new" finding
    return hashlib.sha256(f"{f.path}|{f.code}|{f.message}".encode()).hexdigest()[:32]
