"""Sequence (integer key) overflow.

A column fed by a sequence (serial, identity, ``DEFAULT nextval(...)``) stops accepting rows
when the sequence or the column type reaches its limit: "nextval ... will return an error"
once the maximum is reached (https://www.postgresql.org/docs/18/sql-createsequence.html), and
a value beyond the column type is "out of range". The limit is the lower of the sequence's
MAXVALUE and the column type's maximum (smallint 32767, integer 2147483647, bigint
9223372036854775807; https://www.postgresql.org/docs/18/datatype-numeric.html).

How far a sequence has come is read from pg_sequences.last_value ("The last sequence value
written to disk. If caching is used, this value can be greater than the last value handed out
from the sequence"; https://www.postgresql.org/docs/18/view-pg-sequences.html), so the usage
shown can be slightly high, never low. It is a counter, not row data.

Widening a serial column is a trap: ``ALTER TABLE ... ALTER COLUMN id TYPE bigint`` widens the
column but the serial's sequence stays ``integer`` (MAXVALUE 2147483647); it needs
``ALTER SEQUENCE ... AS bigint`` too. An identity column's sequence follows the column type.
(Checked on PostgreSQL 18.7.)

Not analyzed: sequences with a negative increment, sequences used only from application code
(no column default), and the usage reached between the snapshot and the deployment.
"""

from __future__ import annotations

from preflight.analyzers.search_path import ScriptSearchPath
from preflight.common import Note, Severity
from preflight.i18n import msg
from preflight.metadata.models import SequenceUsage, Snapshot
from preflight.parser import ParsedStatement
from preflight.parser.models import TableRef

TYPE_MAX = {"smallint": 32767, "integer": 2147483647, "bigint": 9223372036854775807}
_WIDE = {"bigint", "int8"}
_TYPE_ALIASES = {"int2": "smallint", "int4": "integer", "int": "integer", "int8": "bigint",
                 "serial": "integer", "bigserial": "bigint", "smallserial": "smallint"}


def _norm_type(name: str | None) -> str | None:
    if not name:
        return None
    t = name.strip().lower().removeprefix("pg_catalog.")
    return _TYPE_ALIASES.get(t, t)


def limit(u: SequenceUsage, column_type: str | None = None, data_type: str | None = None) -> int:
    """The highest value the column can get from this sequence.

    ``data_type`` is the sequence type after the script. "Changing the data type automatically
    changes the minimum and maximum values of the sequence if and only if the previous minimum
    and maximum values were the minimum or maximum value of the old data type"
    (https://www.postgresql.org/docs/18/sql-altersequence.html)."""
    max_value = u.max_value
    old, new = _norm_type(u.data_type), _norm_type(data_type)
    if new in TYPE_MAX and new != old and TYPE_MAX.get(old) == u.max_value:
        max_value = TYPE_MAX[new]
    candidates = [max_value]
    for t in (_norm_type(column_type or u.column_type), _norm_type(data_type or u.data_type)):
        if t in TYPE_MAX:
            candidates.append(TYPE_MAX[t])
    return min(candidates)


def usage_ratio(u: SequenceUsage, cap: int) -> float | None:
    if u.last_value is None or u.increment <= 0 or cap <= u.min_value:
        return None
    return max(0.0, (u.last_value - u.min_value) / (cap - u.min_value))


class SequenceAnalyzer:
    """Warns on statements that write to (or alter) a table whose key sequence is close to
    its limit, and on widening a serial column without its sequence."""

    def __init__(self, snapshot: Snapshot, resolver, statements: list[ParsedStatement],
                 yellow: float = 0.75, red: float = 0.90) -> None:
        self.resolver = resolver
        self.yellow, self.red = yellow, red
        self.captured = snapshot.sequence_usage is not None
        self.values_hidden = any(n.code == "SEQUENCE_VALUES_NOT_VISIBLE" for n in snapshot.notes)
        self.by_table: dict[str, list[SequenceUsage]] = {}
        for u in snapshot.sequence_usage or []:
            self.by_table.setdefault(f"{u.table_schema}.{u.table}", []).append(u)
        # what the script changes: column types and sequence types (looked up over the whole
        # script, so ALTER SEQUENCE ... AS bigint after the ALTER TABLE also counts)
        self.widened_sequences: set[str] = set()
        path = ScriptSearchPath(resolver)
        for s in statements:
            if s.ddl and s.ddl.operation == "ALTER SEQUENCE" and _norm_type(s.ddl.options.get("as")) in TYPE_MAX:
                if _norm_type(s.ddl.options["as"]) == "bigint":
                    self.widened_sequences.add(self._seq_name(s.ddl.object_name))
            path.follow(s)
        path.reset()
        self.column_types: dict[tuple[str | None, str], str] = {}
        self.reported: set[str] = set()

    def _seq_name(self, name: str | None) -> str:
        ref = TableRef.parse(name or "")
        if ref.schema:
            return ref.qualified
        known = {u.qualified for us in self.by_table.values() for u in us if u.name == ref.name}
        schema = self.resolver.schema_of(ref.name, known.__contains__)
        return f"{schema}.{ref.name}" if schema is not None else ref.name

    def analyze(self, stmt: ParsedStatement) -> list[Note]:
        if not self.captured:
            return []
        notes: list[Note] = []
        altered = stmt.ddl.target_table if stmt.ddl and stmt.ddl.operation == "ALTER TABLE" else None
        if altered is not None:
            notes += self._column_changes(stmt, self.resolver.qualified(altered))
        tables = {self.resolver.qualified(t) for t in stmt.tables_written}
        if altered is not None:
            tables.add(self.resolver.qualified(altered))
        for table in sorted(tables):
            notes += self._near_limit(table)
        return notes

    def _feeding(self, table: str) -> list[SequenceUsage]:
        """The sequences of the table's columns; the table may have another name now than in the snapshot."""
        return self.by_table.get(self.resolver.on_production(table) or "", [])

    def _column_changes(self, stmt: ParsedStatement, table: str) -> list[Note]:
        notes: list[Note] = []
        for sub in stmt.ddl.subcommands:
            if sub.action != "ALTER COLUMN TYPE" or not sub.target:
                continue
            new_type = _norm_type(sub.details.get("type"))
            self.column_types[(self.resolver.on_production(table), sub.target)] = new_type
            for u in self._feeding(table):
                if u.column != sub.target or new_type != "bigint" or u.identity:
                    continue
                if _norm_type(u.data_type) == "bigint" or u.qualified in self.widened_sequences:
                    continue
                notes.append(Note(
                    "SEQUENCE_NOT_WIDENED",
                    msg(f"{table}.{u.column} bigint yapılıyor ama onu besleyen {u.qualified} sequence'i "
                        f"{u.data_type} kalır (MAXVALUE {u.max_value:,}); sınır değişmez. Ayrıca "
                        f"'ALTER SEQUENCE {u.qualified} AS bigint;' çalıştırın (identity kolonlarda bu "
                        "otomatiktir, serial kolonlarda değildir).",
                        f"{table}.{u.column} becomes bigint but the sequence feeding it, {u.qualified}, stays "
                        f"{u.data_type} (MAXVALUE {u.max_value:,}); the limit does not change. Also run "
                        f"'ALTER SEQUENCE {u.qualified} AS bigint;' (automatic for identity columns, not for "
                        "serial columns)."),
                    Severity.WARNING))
        return notes

    def _near_limit(self, table: str) -> list[Note]:
        notes: list[Note] = []
        for u in self._feeding(table):
            if u.qualified in self.reported:
                continue
            if u.last_value is None:
                if self.values_hidden:
                    self.reported.add(u.qualified)
                    notes.append(Note(
                        "SEQUENCE_VALUE_UNKNOWN",
                        msg(f"{table}.{u.column}: {u.qualified} sequence'inin son değeri snapshot'ta yok; "
                            "taşma (overflow) analizi yapılamadı.",
                            f"{table}.{u.column}: the last value of sequence {u.qualified} is not in the snapshot; "
                            "overflow could not be analyzed."),
                        Severity.INFO))
                continue
            if u.increment <= 0:
                continue
            column_type = self.column_types.get((self.resolver.on_production(table), u.column))
            if u.identity and column_type:
                data_type = column_type           # an identity sequence follows the column type
            elif u.qualified in self.widened_sequences:
                data_type = "bigint"
            else:
                data_type = None
            cap = limit(u, column_type, data_type)
            ratio = usage_ratio(u, cap)
            if ratio is None or ratio < self.yellow:
                continue
            self.reported.add(u.qualified)
            left = max(0, (cap - u.last_value) // u.increment)
            code = "SEQUENCE_OVERFLOW_RISK" if ratio >= self.red else "SEQUENCE_NEAR_LIMIT"
            col_type = _norm_type(u.column_type)
            fix = (msg(f"Kolonu ve sequence'i bigint yapın (ALTER COLUMN ... TYPE bigint tabloyu yeniden yazar ve "
                       f"ACCESS EXCLUSIVE kilit alır; büyük tablolarda yeni kolon + arka planda doldurma "
                       "tercih edilir).",
                       "Move the column and the sequence to bigint (ALTER COLUMN ... TYPE bigint rewrites the "
                       "table under an ACCESS EXCLUSIVE lock; on large tables a new column backfilled in the "
                       "background is preferred).")
                   if col_type not in _WIDE else
                   msg("Sequence'in MAXVALUE değerini yükseltin.", "Raise the sequence's MAXVALUE."))
            notes.append(Note(
                code,
                msg(f"{table}.{u.column}: {u.qualified} sınırın %{ratio * 100:.1f}'ine ulaştı "
                    f"({u.last_value:,} / {cap:,}); ~{left:,} değer kaldı. Sınırda INSERT'ler hata verir. {fix}",
                    f"{table}.{u.column}: {u.qualified} has used {ratio * 100:.1f}% of its limit "
                    f"({u.last_value:,} / {cap:,}); ~{left:,} values left. At the limit INSERTs fail. {fix}"),
                Severity.WARNING))
        return notes
