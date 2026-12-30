"""Logical replication (publication) impact.

* "Tables with a replica identity defined as NOTHING, DEFAULT without a primary key, or USING
  INDEX with a dropped index, cannot support UPDATE or DELETE operations when included in a
  publication replicating these actions. Attempting such operations will result in an error on
  the publisher." INSERT proceeds regardless.
  https://www.postgresql.org/docs/18/logical-replication-publication.html
  (Checked on PostgreSQL 18.7: the error is raised even when no row matches.)
* REPLICA IDENTITY FULL logs the old values of every column; the subscriber may have to search
  with a sequential scan per changed row.
  https://www.postgresql.org/docs/18/sql-altertable.html#SQL-ALTERTABLE-REPLICA-IDENTITY
* "The database schema and DDL commands are not replicated." Until the subscriber's schema is
  updated replication errors; additive changes are applied to the subscriber first.
  https://www.postgresql.org/docs/18/logical-replication-restrictions.html

Not analyzed: the subscriber side, CREATE / ALTER PUBLICATION in the script, tables created in
the script, and UPDATE / DELETE reaching other tables through FK cascades or triggers.
"""

from __future__ import annotations

from dataclasses import dataclass

from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.metadata.models import Publication, Snapshot, Table
from preflight.parser import ParsedStatement

_SCHEMA_CHANGES = {"ADD COLUMN", "DROP COLUMN", "ALTER COLUMN TYPE"}
_DOC_RESTRICTIONS = "https://www.postgresql.org/docs/18/logical-replication-restrictions.html"


@dataclass
class _Identity:
    mode: str              # d (default) | n (nothing) | f (full) | i (index)
    has_pk: bool
    pk_constraint: str | None
    index: str | None      # REPLICA IDENTITY USING INDEX index

    @property
    def usable(self) -> bool:
        return self.mode == "f" or (self.mode == "d" and self.has_pk) or (self.mode == "i" and self.index is not None)

    def describe(self) -> str:
        if self.mode == "n":
            return "REPLICA IDENTITY NOTHING"
        if self.mode == "i":
            return msg("REPLICA IDENTITY USING INDEX (indeks yok)", "REPLICA IDENTITY USING INDEX (index gone)")
        return msg("REPLICA IDENTITY DEFAULT, primary key yok", "REPLICA IDENTITY DEFAULT without a primary key")


def _identity(table: Table) -> _Identity:
    pk = next((i for i in table.indexes if i.is_primary), None)
    ident = next((i for i in table.indexes if i.is_replica_identity), None)
    return _Identity(table.replica_identity or "d", pk is not None, pk.constraint if pk else None,
                     ident.name if ident else None)


class ReplicationAnalyzer:
    def __init__(self, snapshot: Snapshot, resolver) -> None:
        self.resolver = resolver
        self.captured = snapshot.publications is not None
        self.publications: list[Publication] = snapshot.publications or []
        self.children: dict[str, list[str]] = {}
        self.tables = {t.qualified: t for t in snapshot.tables}
        for t in snapshot.tables:
            if t.parent:
                self.children.setdefault(t.parent, []).append(t.qualified)
        self.state: dict[str, _Identity] = {}
        self.touched = False

    # ------------------------------------------------------------------ lookups
    # by the names on production: a publication follows a table that the script renames
    def _related(self, name: str) -> set[str]:
        """The table, its ancestors (publish_via_partition_root lists the root) and its partitions."""
        out = {name}
        t = self.tables.get(name)
        while t is not None and t.parent:
            out.add(t.parent)
            t = self.tables.get(t.parent)
        stack = [name]
        while stack:
            for c in self.children.get(stack.pop(), []):
                out.add(c)
                stack.append(c)
        return out

    def _pubs(self, name: str, action: str | None = None) -> list[Publication]:
        related = self._related(name)
        return [p for p in self.publications
                if related & set(p.tables) and (action is None or getattr(p, action))]

    def _ident(self, name: str) -> _Identity | None:
        if name not in self.state:
            t = self.tables.get(name)
            if t is None:
                return None
            self.state[name] = _identity(t)
        return self.state[name]

    def _leaves(self, name: str) -> list[str]:
        kids = self.children.get(name)
        if not kids:
            return [name]
        return [leaf for k in kids for leaf in self._leaves(k)]

    # ------------------------------------------------------------------ analysis
    def analyze(self, stmt: ParsedStatement) -> list[Note]:
        if not self.captured or not self.publications:
            return []
        notes: list[Note] = []
        for m in stmt.modifications:
            if self.resolver.is_created_in_script(m.table):
                continue
            name = self.resolver.qualified(m.table)
            there = self.resolver.on_production(name) or ""
            events = set(m.events) | {m.operation}
            for action, event in (("update", "UPDATE"), ("delete", "DELETE")):
                if event not in events:
                    continue
                pubs = self._pubs(there, action)
                if not pubs:
                    continue
                self.touched = True
                for leaf in self._leaves(there):
                    ident = self._ident(leaf)
                    if ident is None or ident.usable:
                        continue
                    leaf = self.resolver.current.now(leaf)
                    names = ", ".join(p.name for p in pubs)
                    notes.append(Note(
                        "REPLICA_IDENTITY_MISSING",
                        msg(f"{event} {leaf}: tablo '{names}' publication'ında ve {ident.describe()}; "
                            f"PostgreSQL {event} işlemini reddeder (\"does not have a replica identity\"), "
                            "hiçbir satır eşleşmese bile. Önce primary key ekleyin ya da REPLICA IDENTITY "
                            "USING INDEX / FULL ayarlayın.",
                            f"{event} {leaf}: the table is in publication '{names}' and has {ident.describe()}; "
                            f"PostgreSQL rejects the {event} (\"does not have a replica identity\"), even when no "
                            "row matches. Add a primary key or set REPLICA IDENTITY USING INDEX / FULL first."),
                        Severity.ERROR))
                    break
            if m.operation == "TRUNCATE" and self._pubs(there, "truncate"):
                self.touched = True
                notes.append(Note(
                    "TRUNCATE_REPLICATED",
                    msg(f"TRUNCATE {name}: publication TRUNCATE yayınlıyor; abonelerdeki tablo da boşaltılır.",
                        f"TRUNCATE {name}: the publication publishes TRUNCATE; the table on the subscribers "
                        "is emptied too."),
                    Severity.INFO))
        if stmt.ddl is not None:
            notes += self._ddl(stmt)
        return notes

    def _ddl(self, stmt: ParsedStatement) -> list[Note]:
        ddl = stmt.ddl
        notes: list[Note] = []
        if ddl.operation == "DROP INDEX":
            for obj in ddl.options.get("objects") or []:
                found = self.resolver.index(obj)
                if found is None:
                    continue
                table, index = found
                ident = self._ident(self.resolver.on_production(table.qualified) or "")
                if ident is not None and ident.index == index.name:
                    before = ident.usable
                    ident.index = None
                    notes += self._lost(table.qualified, ident, before, f"DROP INDEX {index.name}")
            return notes
        if ddl.target_table is None or self.resolver.is_created_in_script(ddl.target_table):
            return notes
        name = self.resolver.qualified(ddl.target_table)
        there = self.resolver.on_production(name) or ""
        if not self._pubs(there):
            return notes
        self.touched = True
        ident = self._ident(there)
        if ddl.operation == "ALTER TABLE RENAME":
            notes.append(self._schema_change(name, msg("yeniden adlandırma", "rename")))
            return notes
        if ddl.operation != "ALTER TABLE" or ident is None:
            return notes
        changes = []
        for sub in ddl.subcommands:
            before = ident.usable
            if sub.action == "REPLICA IDENTITY":
                definition = (sub.details.get("definition") or "").upper()
                if "FULL" in definition.split():
                    ident.mode = "f"
                    notes.append(Note(
                        "REPLICA_IDENTITY_FULL",
                        msg(f"{name}: REPLICA IDENTITY FULL her UPDATE/DELETE'te tüm kolonların eski değerini "
                            "WAL'a yazar; abone uygun indeks yoksa her satır için tabloyu tarayabilir.",
                            f"{name}: REPLICA IDENTITY FULL writes the old value of every column to WAL on each "
                            "UPDATE/DELETE; without a suitable index the subscriber may scan the table per row."),
                        Severity.INFO))
                elif "NOTHING" in definition.split():
                    ident.mode = "n"
                elif "USING INDEX" in definition:
                    ident.mode, ident.index = "i", definition.split("USING INDEX", 1)[1].strip().lower() or "?"
                else:
                    ident.mode = "d"
                notes += self._lost(name, ident, before, sub.details.get("definition") or "REPLICA IDENTITY")
            elif sub.action == "ADD CONSTRAINT" and sub.details.get("constraint_type") == "PRIMARY":
                ident.has_pk, ident.pk_constraint = True, sub.target
            elif sub.action == "DROP CONSTRAINT" and sub.target:
                table = self.resolver.table(name)
                idx = next((i for i in table.indexes if i.constraint == sub.target), None) if table else None
                if ident.pk_constraint == sub.target:
                    ident.has_pk, ident.pk_constraint = False, None
                if idx is not None and ident.index == idx.name:
                    ident.index = None
                notes += self._lost(name, ident, before, f"DROP CONSTRAINT {sub.target}")
            elif sub.action in _SCHEMA_CHANGES or (sub.action.startswith("ALTER COLUMN TYPE")):
                changes.append(sub.action)
        if changes:
            notes.append(self._schema_change(name, ", ".join(sorted(set(changes)))))
        return notes

    def _lost(self, name: str, ident: _Identity, before: bool, what: str) -> list[Note]:
        if not before or ident.usable or not (self._pubs(there := self.resolver.on_production(name) or "", "update") or self._pubs(there, "delete")):
            return []
        names = ", ".join(p.name for p in self._pubs(name))
        return [Note(
            "REPLICA_IDENTITY_REMOVED",
            msg(f"{name}: {what} sonrası tablonun kullanılabilir replica identity'si kalmaz ({ident.describe()}). "
                f"Tablo '{names}' publication'ında olduğu için bundan sonraki tüm UPDATE/DELETE'ler hata verir.",
                f"{name}: after {what} the table has no usable replica identity ({ident.describe()}). Since it "
                f"is in publication '{names}', every later UPDATE/DELETE on it fails."),
            Severity.WARNING)]

    def _schema_change(self, name: str, what: str) -> Note:
        names = ", ".join(p.name for p in self._pubs(name))
        return Note(
            "PUBLISHED_TABLE_DDL",
            msg(f"{name} '{names}' publication'ında ({what}). DDL mantıksal replikasyonla aktarılmaz: abonede "
                "şema güncellenene kadar replikasyon hata verir. Ekleyen değişiklikleri önce abonede, "
                f"kaldıranları önce yayıncıda uygulayın. {_DOC_RESTRICTIONS}",
                f"{name} is in publication '{names}' ({what}). DDL is not replicated: replication errors until "
                "the subscriber's schema is updated. Apply additive changes on the subscriber first and "
                f"removals on the publisher first. {_DOC_RESTRICTIONS}"),
            Severity.WARNING)

    def limits(self) -> list[Note]:
        """Script-level note: what this analysis cannot see (only when it was relevant)."""
        if not self.captured or not self.touched:
            return []
        return [Note(
            "REPLICATION_LIMITS",
            msg("Replikasyon analizi yalnızca yayıncı (publisher) tarafını görür: abone şeması, script'teki "
                "CREATE/ALTER PUBLICATION ve FK cascade / trigger ile başka tablolara yayılan UPDATE/DELETE'ler "
                "analiz edilmedi.",
                "The replication analysis sees the publisher only: the subscriber schema, CREATE/ALTER "
                "PUBLICATION in the script and UPDATE/DELETE spreading to other tables through FK cascades / "
                "triggers were not analyzed."),
            Severity.INFO)]
