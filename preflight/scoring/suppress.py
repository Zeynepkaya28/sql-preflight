"""Accepting known risks, with a written reason.

Inline, in the comment lines right before a statement::

    -- preflight-ignore: INDEX_NOT_CONCURRENT -- tablo boş, gece bakım penceresinde çalışıyor
    CREATE INDEX ...;

or project-wide in ``.preflight.toml`` (``[ignore] CODE = "reason"``). An accepted risk
does not count towards the level any more but stays visible in every report, together
with its reason. A suppression without a reason is rejected and reported.
"""

from __future__ import annotations

from preflight.i18n import msg

import re

from preflight.common import Note, Severity
from preflight.scoring.risk import AcceptedRisk, RiskAssessment, RiskLevel

_DIRECTIVE = re.compile(r"--\s*preflight-ignore\s*:\s*(?P<codes>[A-Za-z0-9_,\s]+?)\s*(?:--\s*(?P<reason>.*\S))?\s*$")


def inline_suppressions(sql: str) -> tuple[dict[str, str], list[Note]]:
    """Directives in the comment lines that precede the statement's first SQL line."""
    accepted: dict[str, str] = {}
    notes: list[Note] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("--"):
            break  # directives must come before the statement itself
        match = _DIRECTIVE.match(stripped)
        if match is None:
            if "preflight-ignore" in stripped:
                notes.append(Note("SUPPRESSION_INVALID",
                                  msg(f"Anlaşılamayan preflight-ignore yorumu yok sayıldı: {stripped}", f"Ignored an unrecognized preflight-ignore comment: {stripped}"), Severity.WARNING))
            continue
        codes = [c.strip().upper() for c in match.group("codes").split(",") if c.strip()]
        reason = (match.group("reason") or "").strip()
        if not reason:
            notes.append(Note("SUPPRESSION_WITHOUT_REASON",
                              msg(f"Gerekçesiz preflight-ignore kabul edilmez ({', '.join(codes)}); "
                              "'-- preflight-ignore: KOD -- gerekçe' biçimini kullanın.", f"A preflight-ignore without a reason is not accepted ({', '.join(codes)}); "
"use the form '-- preflight-ignore: CODE -- reason'."), Severity.WARNING))
            continue
        for code in codes:
            accepted[code] = reason
    return accepted, notes


def apply_acceptance(risk: RiskAssessment, accepted: dict[str, str], *, origin: str) -> RiskAssessment:
    """Move reasons whose code is accepted into ``risk.accepted`` and recompute the level."""
    if not accepted:
        return risk
    keep = []
    for reason in risk.reasons:
        if reason.code in accepted and reason.level is not RiskLevel.GREEN:
            risk.accepted.append(AcceptedRisk(reason.level, reason.code, reason.message, accepted[reason.code], origin))
        else:
            keep.append(reason)
    risk.reasons = keep
    risk.level = max((r.level for r in keep), key=lambda lv: lv.rank, default=RiskLevel.GREEN)
    return risk
