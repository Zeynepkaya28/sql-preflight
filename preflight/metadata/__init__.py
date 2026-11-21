"""Read-only schema + statistics snapshots of a production database."""

from preflight.metadata.connection import ReadOnlyViolation, connect_readonly
from preflight.metadata.models import Snapshot
from preflight.metadata.snapshot import capture, take_snapshot

__all__ = ["ReadOnlyViolation", "Snapshot", "capture", "connect_readonly", "take_snapshot"]
