"""Row estimates the planner cannot get right from per-column statistics.

Two cases, both measured on PostgreSQL 18 (tests/test_correlation.py, 200k rows):

* Several AND-ed conditions on different columns. Without extended statistics the planner
  multiplies their selectivities, i.e. it assumes the columns are independent
  (https://www.postgresql.org/docs/18/planner-stats.html#PLANNER-STATS-EXTENDED). For correlated
  columns the real count is far higher: 51x for two equalities, 9.5x for two ranges.
  Which extended statistics fix it depends on the conditions:
  - equality / IN with constants: ``dependencies`` (exact in the measurement). Functional
    dependencies are applied only to these
    (https://www.postgresql.org/docs/18/planner-stats.html#PLANNER-STATS-EXTENDED-FUNCTIONAL-DEPS-LIMITS).
    ``mcv`` is not suggested here: combinations missing from the MCV list are then estimated as
    badly as without statistics (tests/test_resources.py).
  - a range (<, >, <=, >=, BETWEEN) among them: ``dependencies`` changes nothing (9.5x stays);
    ``mcv`` brings it to within about 2x. The documentation does not say which clauses MCV lists
    estimate, so this rests on the measurement.
  - other conditions (LIKE, functions, ...): no suggestion; the note only says the estimate
    may be low.

* A condition comparing two columns of the table (``a > b``, ``a = b``). The planner has no
  statistic on how two columns relate: an inequality gets a fixed selectivity of 1/3
  (DEFAULT_INEQ_SEL, src/include/utils/selfuncs.h), an equality 1/max(n_distinct). No extended
  statistics change this - dependencies, mcv, ndistinct and expression statistics on
  ``(a > b)`` were all measured, and so was an expression index. Benchmark D7
  (benchmarks/RESULTS.md) is this case: two such conditions, 4.5x too low.

Extended statistics are not imported into the shadow database by PostgreSQL 18, so shadow
estimates ignore them (EXT_STATS_NOT_IN_SHADOW).

How low the estimate can be: rows matching all the AND-ed conditions are at most the rows matching the most
selective one alone, and the planner estimates a single-column condition from that column's own statistics.
So each condition is EXPLAINed alone (``single_condition_bound``) and the smallest estimate is the upper
figure. A fixed factor was used before and was far too small on real data: the 2015 US flight delays
(benchmarks/RESULTS.md) were 9x, 45x and 64x too low with correlated columns, and the single-condition bound
the upper duration figure covered every one (D2: 766 rows estimated, 48,851 real).

The same holds inside ``column IN (SELECT ... FROM t WHERE a AND b)``: the statement's rows grow with the
subquery's, so the subquery's own bound (``subquery_bound``) is how low the statement's estimate can be. On the
Yelp reviews (benchmarks/RESULTS.md) ``city = 'Philadelphia' AND state = 'PA'`` in such a subquery made the
UPDATE's estimate 6.4x too low and its duration fell below the real one even with the default speeds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

from preflight.i18n import msg

from preflight.common import Note, Severity
from preflight.analyzers.estimates import EstimateError, EstimateSource, check_explainable
from preflight.metadata.models import Snapshot, Table
from preflight.parser.models import ParsedStatement, TableRef
from preflight.parser.parse import parse

# Several correlated conditions: a fixed factor (measured 9.5x for ranges, 51x for equalities;
# the benchmark's worst DML case was 4.5x), used only to say a threshold may be crossed.
UNDERESTIMATE_FACTOR = 5.0
# A column-vs-column inequality is estimated as 1/3 of the rows; the real share is at most 1.
COLUMN_COMPARISON_FACTOR = 3.0


def _column(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def _single_columns(stmt: ParsedStatement, table: Table) -> list[tuple[str, str]]:
    """(column, kind) of each conjunct on exactly one column of the table, first kind wins."""
    names = {c.name for c in table.columns}
    out: dict[str, str] = {}
    for cond in stmt.where:
        cols = {_column(c) for c in cond.columns}
        if len(cols) == 1:
            col = next(iter(cols))
            if col in names:
                out.setdefault(col, cond.kind)
    return list(out.items())


def single_condition_bound(stmt: ParsedStatement, table: Table, source: EstimateSource | None) -> float | None:
    """The smallest planner estimate of one AND-ed single-column condition alone: an upper bound on the rows
    matching them all. None without an estimate source or when no condition could be estimated."""
    if source is None or not stmt.has_where:
        return None
    names = {c.name for c in table.columns}
    # the conditions on one column go together: the planner estimates a range's two ends from the one histogram
    # (on the NYC taxi trips, pickup >= 08:00 AND pickup < 09:00 taken one end at a time bounded 6,051 estimated
    # rows by 10 million)
    groups: dict[tuple[str, str], list[str]] = {}
    for cond in stmt.where:
        cols = {_column(c) for c in cond.columns}
        # equality and range conditions only: the planner estimates them from the column's MCV list and
        # histogram; for LIKE, regular expressions or functions it may fall back to a default selectivity,
        # which can itself be too low
        if cond.kind not in {"equality", "range"} or len(cols) != 1 or next(iter(cols)) not in names:
            continue
        # a column written as alias.column keeps its alias
        aliases = {c.rsplit(".", 1)[0] for c in cond.columns if "." in c}
        if len(aliases) > 1:
            continue
        groups.setdefault((next(iter(cols)), next(iter(aliases), "")), []).append(cond.expression)
    best = None
    for (_, alias_name), expressions in groups.items():
        alias = f" AS {alias_name}" if alias_name else ""
        sql = f"SELECT 1 FROM {table.qualified}{alias} WHERE " + " AND ".join(f"({e})" for e in expressions)
        try:
            check_explainable(sql)
            plan = source.explain(sql, generic=False)
        except EstimateError:
            continue
        rows = float(plan.get("Plan", {}).get("Plan Rows", 0))
        if rows > 0:
            best = rows if best is None else min(best, rows)
    return best


@dataclass(frozen=True)
class SubqueryBound:
    """Correlated conditions in a ``column IN (SELECT ...)`` subquery of the statement's WHERE."""

    statement: ParsedStatement      # the subquery, parsed
    table: Table                    # the one table it reads
    rows: float                     # the planner's estimate of the subquery
    bound: float                    # its most selective condition alone

    @property
    def factor(self) -> float:
        return max(1.0, self.bound / self.rows) if self.rows > 0 else 1.0


_ANY_SUBLINK = 2      # pg_query SubLinkType: EXISTS 0, ALL 1, ANY 2 (IN / = ANY)


def _in_subqueries(stmt: ParsedStatement) -> list[str]:
    """The SELECTs of the ``... IN (SELECT ...)`` conjuncts."""
    out = []
    for cond in stmt.where:
        if cond.kind != "other" or "SELECT" not in cond.expression.upper():
            continue
        try:
            node = parse_sql("SELECT 1 WHERE " + cond.expression)[0].stmt.whereClause
        except ParseError:
            continue
        if isinstance(node, ast.SubLink) and int(node.subLinkType) == _ANY_SUBLINK and node.subselect is not None:
            out.append(RawStream()(node.subselect))
    return out


def subquery_bound(stmt: ParsedStatement, resolve: Callable[[TableRef], Table | None],
                   source: EstimateSource | None) -> SubqueryBound | None:
    """The largest bound of an ``IN (SELECT ...)`` subquery that reads one table with several AND-ed
    single-column conditions; None if there is none or nothing could be estimated."""
    if source is None or not stmt.has_where:
        return None
    best = None
    for sql in _in_subqueries(stmt):
        parsed = parse(sql)
        if not parsed.ok or len(parsed.statements) != 1:
            continue
        inner = parsed.statements[0]
        if len(inner.tables_read) != 1:
            continue
        table = resolve(inner.tables_read[0])
        if table is None or len(_single_columns(inner, table)) < 2:
            continue
        try:
            check_explainable(sql)
            rows = float(source.explain(sql, generic=False).get("Plan", {}).get("Plan Rows", 0))
        except EstimateError:
            continue
        bound = single_condition_bound(inner, table, source)
        if rows <= 0 or bound is None:
            continue
        found = SubqueryBound(inner, table, rows, bound)
        if best is None or found.factor > best.factor:
            best = found
    return best


def subquery_notes(found: SubqueryBound, snapshot: Snapshot, rows: float, target: Table,
                   estimate_source: str | None, rows_red: float) -> list[Note]:
    """CORRELATED_PREDICATES for the subquery's table, saying the statement's rows follow it."""
    notes = correlation_notes(found.statement, found.table, snapshot, found.rows, estimate_source,
                              float("inf"), found.bound)
    factor = found.factor
    out = []
    for n in notes:
        if n.code == "CORRELATED_PREDICATES":
            n = Note(n.code, n.message + msg(
                f" Bu koşullar bir IN (SELECT ...) alt sorgusunda: değiştirilen satırlar da aynı oranda, "
                f"{factor:.3g} kata kadar fazla olabilir.",
                f" These conditions are in an IN (SELECT ...) subquery: the rows changed can be as many times "
                f"higher, up to {factor:.3g}x."), n.severity)
        out.append(n)
    if factor > 1:
        low = _may_be_low(rows, rows_red, factor, target.reltuples)
        if low:
            out.append(low)
    return out


def _column_comparisons(stmt: ParsedStatement, table: Table) -> list[str]:
    """Conjuncts that compare two columns of the target table (not a join with another table)."""
    # another table in FROM / USING or a subquery: a column may belong to it (tables_read holds the
    # tables read besides the target)
    if any(t.name != table.name for t in stmt.tables_read):
        return []
    names = {c.name for c in table.columns}
    return [cond.expression for cond in stmt.where if cond.kind == "column_comparison"
            and len(cond.columns) == 2 and all(_column(c) in names for c in cond.columns)]


def _covering_stats(snapshot: Snapshot, table: Table, columns: list[str], kinds: set[str]) -> list[str]:
    out = []
    for s in snapshot.extended_statistics:
        if s.table != table.qualified or not (kinds & set(s.kinds)):
            continue
        cols_part = s.definition.split(" ON ", 1)[-1].split(" FROM ", 1)[0]
        listed = {c.strip().strip('"') for c in cols_part.split(",")}
        if sum(1 for c in columns if c in listed) >= 2:
            out.append(s.name)
    return out


def _may_be_low(rows: float, rows_red: float, factor: float, reltuples: float | None) -> Note | None:
    high = rows * factor
    if reltuples and reltuples > 0:
        high = min(high, reltuples)
    if not rows < rows_red <= high:
        return None
    return Note(
        "ESTIMATE_MAY_BE_LOW",
        msg(f"Tahmin ~{rows:,.0f} satır, ama {factor:g} kata kadar düşük olabilir; bu durumda ~{high:,.0f} satır "
            f"yüksek risk eşiğini ({rows_red:,.0f}) aşar.",
            f"The estimate is ~{rows:,.0f} rows, but it can be up to {factor:g}x too low; then ~{high:,.0f} rows "
            f"would exceed the high-risk threshold ({rows_red:,.0f})."),
        Severity.WARNING)


def _comparison_notes(table: Table, comparisons: list[str], rows: float, rows_red: float) -> list[Note]:
    shown = "; ".join(comparisons)
    notes = [Note(
        "COLUMN_COMPARISON_ESTIMATE",
        msg(f"{table.qualified}: WHERE iki kolonu birbiriyle karşılaştırıyor ({shown}). Planlayıcının iki kolonun "
            "ilişkisine dair istatistiği yoktur: eşitsizliğe sabit 1/3 seçicilik verir, eşitliği kolonların "
            "bağımsız olduğunu varsayarak tahmin eder. Gerçek satır sayısı tahminden çok farklı olabilir "
            "(benchmark'ta 4,5 kat düşük). CREATE STATISTICS bunu düzeltmez (PostgreSQL 18'de ölçüldü); tahmini "
            "bir üst sınır olarak değil, kaba bir değer olarak okuyun.",
            f"{table.qualified}: the WHERE clause compares two columns with each other ({shown}). The planner has "
            "no statistic on how two columns relate: it gives an inequality a fixed selectivity of 1/3 and "
            "estimates an equality as if the columns were independent. The real row count can differ widely "
            "(4.5x too low in the benchmark). CREATE STATISTICS does not fix this (measured on PostgreSQL 18); read "
            "the estimate as a rough figure, not a bound."),
        Severity.INFO)]
    factor = COLUMN_COMPARISON_FACTOR ** len(comparisons)
    low = _may_be_low(rows, rows_red, factor, table.reltuples)
    return notes + ([low] if low else [])


def _correlated_factor(rows: float, bound: float | None) -> float:
    """How many times too low an estimate of AND-ed correlated conditions can be: up to the most selective
    condition's own estimate when it is known, else the fixed factor."""
    if bound is not None and rows > 0:
        return max(1.0, bound / rows)
    return UNDERESTIMATE_FACTOR


def underestimate_factor(stmt: ParsedStatement, table: Table, notes: list[Note], rows: float | None = None,
                         bound: float | None = None) -> float | None:
    """How many times too low the row estimate can be, by the same factors as the notes; None if the
    notes do not say it can be low. Used to give the duration an upper figure too."""
    factor = 1.0
    if any(n.code == "CORRELATED_PREDICATES" for n in notes):
        factor = max(factor, _correlated_factor(rows or 0.0, bound))
    if any(n.code == "COLUMN_COMPARISON_ESTIMATE" for n in notes):
        factor = max(factor, COLUMN_COMPARISON_FACTOR ** len(_column_comparisons(stmt, table)))
    return factor if factor > 1 else None


def correlation_notes(stmt: ParsedStatement, table: Table, snapshot: Snapshot, rows: float | None,
                      estimate_source: str | None, rows_red: float, bound: float | None = None) -> list[Note]:
    """``bound``: the most selective single condition's own estimate (``single_condition_bound``)."""
    if rows is None:
        return []
    out: list[Note] = []
    comparisons = _column_comparisons(stmt, table)
    if comparisons:
        out += _comparison_notes(table, comparisons, rows, rows_red)
    singles = _single_columns(stmt, table)
    if len(singles) < 2:
        return out
    columns = [c for c, _ in singles]
    kinds = {k for _, k in singles}
    cols = ", ".join(columns)
    # the statistics kind that helps these conditions (module docstring)
    if kinds == {"equality"}:
        stat_kind = "dependencies"
    elif "range" in kinds and kinds <= {"equality", "range"}:
        stat_kind = "mcv"
    else:
        stat_kind = None
    stat_columns = [c for c, k in singles if k in {"equality", "range"}]
    covered = _covering_stats(snapshot, table, stat_columns,
                              {"f", "m"} if stat_kind == "dependencies" else {"m"}) if stat_kind else []
    if covered:
        if estimate_source == "shadow":
            out.append(Note(
                "EXT_STATS_NOT_IN_SHADOW",
                msg(f"{table.qualified} için genişletilmiş istatistik var ({', '.join(covered)}; kolonlar {cols}), ama "
                    "PostgreSQL 18 bunları gölge veritabanına aktaramaz: gölge tahmini koşulları bağımsız sayar ve "
                    "canlı planlayıcının tahmininden farklı olabilir.",
                    f"{table.qualified} has extended statistics ({', '.join(covered)}; columns {cols}), but "
                    "PostgreSQL 18 cannot import them into the shadow database: the shadow estimate treats the "
                    "conditions as independent and may differ from the production planner's estimate."),
                Severity.WARNING))
        return out
    if stat_kind == "dependencies":
        fix_tr = (f" İlişkiliyse: CREATE STATISTICS ... (dependencies) ON {cols} FROM {table.qualified}; ANALYZE "
                  f"{table.qualified}; ('mcv' eklemeyin: tüm kombinasyonlar MCV listesine sığmazsa listede olmayan "
                  "değerlerin tahmini düzelmez).")
        fix_en = (f" If they are: CREATE STATISTICS ... (dependencies) ON {cols} FROM {table.qualified}; "
                  f"ANALYZE {table.qualified}; (do not add 'mcv': unless every combination fits in the MCV list, "
                  "values outside it are not estimated any better).")
    elif stat_kind == "mcv":
        sc = ", ".join(stat_columns)
        fix_tr = (f" İlişkiliyse: CREATE STATISTICS ... (mcv) ON {sc} FROM {table.qualified}; ANALYZE "
                  f"{table.qualified}; ('dependencies' aralık koşullarına uygulanmaz).")
        fix_en = (f" If they are: CREATE STATISTICS ... (mcv) ON {sc} FROM {table.qualified}; ANALYZE "
                  f"{table.qualified}; ('dependencies' are not applied to range conditions).")
    else:
        fix_tr = fix_en = ""
    factor = _correlated_factor(rows, bound)
    if bound is not None and factor > 1:
        upper_tr = (f" En seçici koşul tek başına ~{bound:,.0f} satır tutuyor: gerçek sayı en çok bu kadar "
                    f"(tahminin {factor:.3g} katı).")
        upper_en = (f" The most selective condition alone matches ~{bound:,.0f} rows: the real count is at most "
                    f"that ({factor:.3g}x the estimate).")
    else:
        upper_tr = upper_en = ""
    out.append(Note(
        "CORRELATED_PREDICATES",
        msg(f"{table.qualified}: WHERE birden fazla kolonu ({cols}) birlikte koşullar; planlayıcı bunları bağımsız "
            "varsayar. Kolonlar ilişkiliyse gerçek satır sayısı tahminden çok daha yüksek olabilir (PostgreSQL "
            "18'de ölçülen: iki eşitlikte 51 kat, iki aralıkta 9,5 kat)." + upper_tr + fix_tr,
            f"{table.qualified}: the WHERE clause combines conditions on several columns ({cols}); the planner "
            "assumes they are independent. If the columns are correlated, the real row count can be far higher "
            "than estimated (measured on PostgreSQL 18: 51x for two equalities, 9.5x for two ranges)." + upper_en
            + fix_en),
        Severity.INFO))
    if not any(n.code == "ESTIMATE_MAY_BE_LOW" for n in out) and factor > 1:
        low = _may_be_low(rows, rows_red, factor, table.reltuples)
        if low:
            out.append(low)
    return out
