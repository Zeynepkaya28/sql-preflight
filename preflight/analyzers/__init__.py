"""Analyzers: impact (rows, cascade, triggers) and locks. Later phases add plan_diff,
migration and rollback."""

from preflight.analyzers.estimates import EstimateError, EstimateSource, LiveExplainSource
from preflight.analyzers.pipeline import ScriptAnalysis, StatementAnalysis, TransactionBlock, analyze_script

__all__ = [
    "EstimateError",
    "EstimateSource",
    "LiveExplainSource",
    "ScriptAnalysis",
    "StatementAnalysis",
    "TransactionBlock",
    "analyze_script",
]
