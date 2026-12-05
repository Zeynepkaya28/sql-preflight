"""Transaction ID (and multixact) wraparound.

PostgreSQL 18, https://www.postgresql.org/docs/18/routine-vacuuming.html (24.1.5, 24.1.6):

* "Tables whose relfrozenxid value is more than autovacuum_freeze_max_age transactions old are
  always vacuumed"; the same holds for the multixact age and
  autovacuum_multixact_freeze_max_age (24.1.5.1). Defaults: 200 million transactions, 400
  million multixacts (https://www.postgresql.org/docs/18/runtime-config-vacuum.html).
* An autovacuum running "to prevent wraparound" is "not automatically interrupted" when another
  process requests a conflicting lock. VACUUM holds SHARE UPDATE EXCLUSIVE
  (https://www.postgresql.org/docs/18/explicit-locking.html), so any statement that needs
  SHARE UPDATE EXCLUSIVE or stronger on such a table waits until that vacuum ends, and every
  query that needs the table queues behind the statement.
* vacuum_failsafe_age (default 1.6 billion) is "VACUUM's strategy of last resort".
* "the system will begin to emit warning messages ... when the database's oldest XIDs reach
  forty million transactions from the wraparound point" and "will refuse to assign new XIDs
  once there are fewer than three million transactions left until wraparound".

The ages are those at snapshot time; they grow with every transaction until the deployment.
TOAST tables have their own relfrozenxid and are not analyzed.
"""

from __future__ import annotations

from preflight.analyzers.lock_catalog import LockMode
from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.metadata.models import Snapshot, Table

WRAPAROUND_POINT = 2 ** 31            # XIDs are compared modulo 2^32: half of the space is "the past"
WARNING_MARGIN = 40_000_000           # the server starts warning this far from the wraparound point
DEFAULTS = {
    "autovacuum_freeze_max_age": 200_000_000,
    "autovacuum_multixact_freeze_max_age": 400_000_000,
    "vacuum_failsafe_age": 1_600_000_000,
    "vacuum_multixact_failsafe_age": 1_600_000_000,
}


def _setting(snapshot: Snapshot, name: str) -> int:
    value = snapshot.settings.get(name, {}).get("setting")
    try:
        return int(value)
    except (TypeError, ValueError):
        return DEFAULTS[name]


def _reloption(table: Table, name: str) -> int | None:
    for option in table.reloptions:
        key, _, value = option.partition("=")
        if key == name:
            try:
                return int(value)
            except ValueError:
                return None
    return None


def _millions(n: int) -> str:
    return f"{n / 1_000_000:,.0f}M"


class WraparoundAnalyzer:
    def __init__(self, snapshot: Snapshot, resolver) -> None:
        self.snapshot = snapshot
        self.resolver = resolver
        self.captured = snapshot.server.xid_age is not None
        self.freeze_max = _setting(snapshot, "autovacuum_freeze_max_age")
        self.mxid_freeze_max = _setting(snapshot, "autovacuum_multixact_freeze_max_age")
        # "silently limited to no less than 105% of autovacuum_freeze_max_age"
        self.failsafe = max(_setting(snapshot, "vacuum_failsafe_age"), int(self.freeze_max * 1.05))
        self.mxid_failsafe = max(_setting(snapshot, "vacuum_multixact_failsafe_age"), int(self.mxid_freeze_max * 1.05))
        self.reported: set[tuple[str, str]] = set()

    def script_notes(self) -> list[Note]:
        """Database-wide: the server is already warning or about to stop assigning XIDs."""
        if not self.captured:
            return [Note(
                "WRAPAROUND_NOT_CAPTURED",
                msg("Snapshot eski bir sürümle alınmış: transaction ID wraparound analizi yapılmadı. "
                    "Snapshot'ı yeniden alın.",
                    "The snapshot was taken by an older version: transaction ID wraparound was not analyzed. "
                    "Take the snapshot again."),
                Severity.INFO)]
        server = self.snapshot.server
        notes = []
        for kind, age in (("XID", server.xid_age), ("MultiXact", server.mxid_age)):
            if age is None:
                continue
            left = WRAPAROUND_POINT - age
            if left <= WARNING_MARGIN:
                notes.append(Note(
                    "WRAPAROUND_IMMINENT",
                    msg(f"Veritabanının en eski {kind} değeri wraparound noktasına ~{_millions(left)} uzakta "
                        f"(yaş {age:,}); sunucu uyarı veriyor ve 3 milyonun altında yeni {kind} vermeyi reddeder. "
                        "Migration'dan önce VACUUM (FREEZE) ile yaşı düşürün.",
                        f"The database's oldest {kind} is ~{_millions(left)} from the wraparound point "
                        f"(age {age:,}); the server is warning and refuses new {kind}s below 3 million. "
                        "Lower the age with VACUUM (FREEZE) before the migration."),
                    Severity.WARNING))
        return notes

    def analyze(self, stmt, locks) -> list[Note]:
        if not self.captured:
            return []
        notes: list[Note] = []
        tables: dict[str, int] = {}
        for lock in (locks.tables if locks is not None else []):
            tables[lock.table] = max(tables.get(lock.table, 0), lock.level)
        for ref in stmt.tables_written:
            tables.setdefault(self.resolver.qualified(ref), int(LockMode.ROW_EXCLUSIVE))
        for name, level in sorted(tables.items()):
            table = self.resolver.table(name)
            if table is None or table.xid_age is None:
                continue
            notes += self._table(table, level)
        return notes

    def _table(self, table: Table, level: int) -> list[Note]:
        notes = []
        checks = (
            ("XID", table.xid_age, _reloption(table, "autovacuum_freeze_max_age") or self.freeze_max, self.failsafe,
             "autovacuum_freeze_max_age"),
            ("MultiXact", table.mxid_age,
             _reloption(table, "autovacuum_multixact_freeze_max_age") or self.mxid_freeze_max, self.mxid_failsafe,
             "autovacuum_multixact_freeze_max_age"),
        )
        for kind, age, freeze_max, failsafe, setting in checks:
            if age is None:
                continue
            if age >= failsafe and (table.qualified, "failsafe") not in self.reported:
                self.reported.add((table.qualified, "failsafe"))
                notes.append(Note(
                    "WRAPAROUND_FAILSAFE",
                    msg(f"{table.qualified}: {kind} yaşı {age:,} ≥ failsafe eşiği {failsafe:,}; VACUUM son çare "
                        "moduna geçer (wraparound noktası 2.147M). Bu tabloda büyük migration yerine önce "
                        "VACUUM'un bitmesini sağlayın.",
                        f"{table.qualified}: {kind} age {age:,} ≥ failsafe threshold {failsafe:,}; VACUUM switches to "
                        "its last-resort mode (wraparound point 2,147M). Let VACUUM finish on this table before "
                        "a large migration."),
                    Severity.WARNING))
            elif (age >= freeze_max and level >= int(LockMode.SHARE_UPDATE_EXCLUSIVE)
                  and (table.qualified, "vacuum") not in self.reported):
                self.reported.add((table.qualified, "vacuum"))
                notes.append(Note(
                    "ANTI_WRAPAROUND_VACUUM",
                    msg(f"{table.qualified}: {kind} yaşı {age:,} ≥ {setting} ({freeze_max:,}); bu tabloda "
                        "\"to prevent wraparound\" autovacuum çalışıyor ya da başlamak üzere ve kilit isteğiyle "
                        "kesilmez. İfade onun bitmesini bekler, tabloya gelen sorgular da ifadenin arkasında "
                        "kuyruğa girer. Önce VACUUM (FREEZE) çalıştırın ya da pg_stat_activity'yi kontrol edin; "
                        "lock_timeout kullanın.",
                        f"{table.qualified}: {kind} age {age:,} ≥ {setting} ({freeze_max:,}); an autovacuum \"to "
                        "prevent wraparound\" is running or about to start on this table and is not interrupted "
                        "by lock requests. The statement waits for it to finish, and queries on the table queue "
                        "behind the statement. Run VACUUM (FREEZE) first or check pg_stat_activity; use "
                        "lock_timeout."),
                    Severity.WARNING))
        return notes
