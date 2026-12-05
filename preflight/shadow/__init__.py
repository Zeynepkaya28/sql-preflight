"""Shadow database: an empty PostgreSQL 18 database with production's schema, statistics
and planner settings, so EXPLAIN produces production-like plans without production."""

from preflight.shadow.database import DdlEffects, ShadowBuildReport, ShadowDatabase, ShadowExplainSource
from preflight.shadow.ddl import DdlStep, build_ddl
from preflight.shadow.server import DEFAULT_IMAGE, ExternalShadowServer, ShadowServer, ShadowServerError

__all__ = [
    "DEFAULT_IMAGE",
    "DdlEffects",
    "DdlStep",
    "ExternalShadowServer",
    "ShadowBuildReport",
    "ShadowDatabase",
    "ShadowExplainSource",
    "ShadowServer",
    "ShadowServerError",
    "build_ddl",
]
