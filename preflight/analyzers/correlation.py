"""Possible underestimate when a WHERE clause combines conditions on several columns.

Without extended statistics the planner multiplies the selectivities of AND-ed conditions,
i.e. it assumes the columns are independent
(https://www.postgresql.org/docs/18/planner-stats.html#PLANNER-STATS-EXTENDED). When the
columns are correlated the real row count can be far higher: the benchmark's worst case
(benchmarks/RESULTS.md, D7) was 4.5x too low for two correlated date conditions.

Extended statistics (CREATE STATISTICS) fix this in production, but PostgreSQL 18 cannot
import them into the shadow database, so shadow estimates ignore them.

Which kind to suggest was measured on PostgreSQL 18 (tests/test_resources.py; 200k rows,
day -> week functionally dependent, 700 combinations, ~286 real rows each): ``dependencies``
estimates every combination well. With ``mcv`` added, the result depends on the ANALYZE
sample: combinations in the MCV list (~100 of 700) are estimated well, the others as badly as
without statistics (e.g. 3 rows), because the MCV list takes over the clauses and the
dependency is no longer applied to them. So the suggestion is ``dependencies`` only.
"""

from __future__ import annotations

from preflight.i18n import msg

from preflight.common import Note, Severity
from preflight.metadata.models import Snapshot, Table
from preflight.parser.models import ParsedStatement

# Benchmark D7: the planner was 4.5x too low with correlated predicates; round up.
UNDERESTIMATE_FACTOR = 5.0


def _single_columns(stmt: ParsedStatement, table: Table) -> list[str]:
    names = {c.name for c in table.columns}
    out: list[str] = []
    for cond in stmt.where:
        cols = {c.rsplit(".", 1)[-1] for c in cond.columns}
        if len(cols) == 1:
            col = next(iter(cols))
            if col in names and col not in out:
                out.append(col)
    return out


def _covering_stats(snapshot: Snapshot, table: Table, columns: list[str]) -> list[str]:
    out = []
    for s in snapshot.extended_statistics:
        if s.table != table.qualified or not ({"f", "m"} & set(s.kinds)):
            continue
        cols_part = s.definition.split(" ON ", 1)[-1].split(" FROM ", 1)[0]
        listed = {c.strip().strip('"') for c in cols_part.split(",")}
        if sum(1 for c in columns if c in listed) >= 2:
            out.append(s.name)
    return out


def correlation_notes(stmt: ParsedStatement, table: Table, snapshot: Snapshot, rows: float | None,
                      estimate_source: str | None, rows_red: float) -> list[Note]:
    columns = _single_columns(stmt, table)
    if len(columns) < 2 or rows is None:
        return []
    cols = ", ".join(columns)
    covered = _covering_stats(snapshot, table, columns)
    if covered:
        if estimate_source == "shadow":
            return [Note(
                "EXT_STATS_NOT_IN_SHADOW",
                msg(f"{table.qualified} için genişletilmiş istatistik var ({', '.join(covered)}; kolonlar {cols}), ama "
                "PostgreSQL 18 bunları gölge veritabanına aktaramaz: gölge tahmini koşulları bağımsız sayar ve "
                "canlı planlayıcının tahmininden farklı olabilir.", f"{table.qualified} has extended statistics ({', '.join(covered)}; columns {cols}), but "
"PostgreSQL 18 cannot import them into the shadow database: the shadow estimate treats the conditions as "
"independent and may differ from the production planner's estimate."), Severity.WARNING)]
        return []
    note = Note(
        "CORRELATED_PREDICATES",
        msg(f"{table.qualified}: WHERE birden fazla kolonu ({cols}) birlikte koşullar; planlayıcı bunları bağımsız "
        "varsayar. Kolonlar ilişkiliyse gerçek satır sayısı tahminden çok daha yüksek olabilir (benchmark'ta 4,5 "
        f"kat). İlişkiliyse: CREATE STATISTICS ... (dependencies) ON {cols} FROM {table.qualified}; ANALYZE "
        f"{table.qualified}; ('mcv' eklemeyin: tüm kombinasyonlar MCV listesine sığmazsa listede olmayan "
        "değerlerin tahmini düzelmez).", f"{table.qualified}: the WHERE clause combines conditions on several columns ({cols}); the planner assumes "
"they are independent. If the columns are correlated, the real row count can be far higher than estimated "
f"(4.5x in the benchmark). If they are: CREATE STATISTICS ... (dependencies) ON {cols} FROM {table.qualified}; "
f"ANALYZE {table.qualified}; (do not add 'mcv': unless every combination fits in the MCV list, values "
"outside it are not estimated any better)."),
        Severity.INFO)
    if rows < rows_red <= rows * UNDERESTIMATE_FACTOR:
        return [note, Note(
            "ESTIMATE_MAY_BE_LOW",
            msg(f"Tahmin ~{rows:,.0f} satır, ama ilişkili kolonlarda {UNDERESTIMATE_FACTOR:g} kat düşük olabilir; bu "
            f"durumda ~{rows * UNDERESTIMATE_FACTOR:,.0f} satır yüksek risk eşiğini ({rows_red:,.0f}) aşar.", f"The estimate is ~{rows:,.0f} rows, but with correlated columns it can be {UNDERESTIMATE_FACTOR:g}x too low; "
f"then ~{rows * UNDERESTIMATE_FACTOR:,.0f} rows would exceed the high-risk threshold ({rows_red:,.0f})."),
            Severity.WARNING)]
    return [note]
