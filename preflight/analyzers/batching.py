"""Batched alternative for a large UPDATE / DELETE.

One big statement holds its row locks, and the WAL it produces must reach replicas, until
it ends. The alternative processes the same rows in key order, ``batch_size`` rows per
transaction, using a top-level ``DO`` block with ``COMMIT`` inside it (transaction control
in DO blocks: https://www.postgresql.org/docs/18/plpgsql-transactions.html).

Keyset pagination on a single-column, NOT NULL unique key (the primary key when there is
one) makes every row be visited exactly once, also when an UPDATE does not make rows stop
matching the WHERE clause (no endless loop). Only statements whose meaning cannot change
are rewritten: one target table, no FROM / USING / WITH / RETURNING / WHERE CURRENT OF,
and an UPDATE that does not change the key. Anything else gets no alternative.

The rewrite is done on the AST (pglast) and deparsed, so quoting is pglast's.
"""

from __future__ import annotations

from preflight.i18n import msg

from pglast import ast, parse_sql
from pglast.enums import (
    A_Expr_Kind, BoolExprType, LimitOption, LockClauseStrength, LockWaitPolicy, NullTestType, SetOperation,
    SortByDir, SortByNulls,
)
from pglast.stream import RawStream

from preflight.analyzers.migration import SafeAlternative
from preflight.metadata.models import Table

DEFAULT_BATCH_SIZE = 10_000
_ALIAS_BATCH = "preflight_batch"


def _ident(name: str) -> str:
    return RawStream()(ast.ColumnRef(fields=(ast.String(sval=name),)))


def _col(*parts: str) -> ast.ColumnRef:
    return ast.ColumnRef(fields=tuple(ast.String(sval=p) for p in parts))


def _eq(left: ast.Node, right: ast.Node, op: str = "=") -> ast.A_Expr:
    return ast.A_Expr(kind=A_Expr_Kind.AEXPR_OP, name=(ast.String(sval=op),), lexpr=left, rexpr=right)


def batch_key(table: Table) -> tuple[str, str] | None:
    """(column, type) of a single-column, NOT NULL unique key; the primary key first."""
    columns = {c.name: c for c in table.columns}
    # key_columns: an INCLUDE column is not part of the unique key (None: split unknown, skip)
    candidates = sorted(
        (i for i in table.indexes if i.is_valid and i.is_unique and not i.is_partial
         and (keys := i.key_columns) is not None and len(keys) == 1 and keys[0] is not None
         and i.method == "btree"),
        key=lambda i: not i.is_primary)
    for idx in candidates:
        col = columns.get(idx.key_columns[0])
        if col is not None and col.not_null:
            return col.name, col.type
    return None


def batched_alternative(sql: str, table: Table, rows: float | None,
                        batch_size: int = DEFAULT_BATCH_SIZE) -> SafeAlternative | None:
    try:
        stmts = parse_sql(sql)
    except Exception:  # noqa: BLE001
        return None
    if len(stmts) != 1:
        return None
    node = stmts[0].stmt
    if isinstance(node, ast.UpdateStmt):
        if node.fromClause:
            return None
    elif isinstance(node, ast.DeleteStmt):
        if node.usingClause:
            return None
    else:
        return None
    if node.withClause or node.returningClause or node.relation is None:
        return None
    if isinstance(node.whereClause, ast.CurrentOfExpr):
        return None
    key = batch_key(table)
    if key is None:
        return None
    key_col, _ = key
    if isinstance(node, ast.UpdateStmt) and key_col in {t.name for t in node.targetList or ()}:
        return None

    alias = node.relation.alias.aliasname if node.relation.alias else node.relation.relname
    relation = ast.RangeVar(schemaname=node.relation.schemaname, relname=node.relation.relname,
                            inh=node.relation.inh, relpersistence="p", alias=ast.Alias(aliasname=alias))
    rel_text = RawStream()(ast.RangeVar(schemaname=table.schema, relname=table.name, inh=True, relpersistence="p"))
    key_ident = _ident(key_col)
    verb = "UPDATE" if isinstance(node, ast.UpdateStmt) else "DELETE"

    def turn(keyset: bool) -> str:
        """One batch: WITH preflight_batch AS (SELECT key ... LIMIT n FOR UPDATE), pf_done AS (DML) ...

        Two variants (first turn / later turns) instead of "pf_last_key IS NULL OR key > pf_last_key":
        an OR with a parameter cannot become an index range in a generic plan, which would make
        every turn scan from the start."""
        conditions = [c for c in (node.whereClause,
                                  _eq(_col(alias, key_col), _col("pf_last_key"), ">") if keyset else None) if c]
        where = (conditions[0] if len(conditions) == 1 else
                 ast.BoolExpr(boolop=BoolExprType.AND_EXPR, args=tuple(conditions)) if conditions else None)
        select = ast.SelectStmt(
            targetList=(ast.ResTarget(val=_col(alias, key_col)),),
            fromClause=(relation,),
            whereClause=where,
            sortClause=(ast.SortBy(node=_col(alias, key_col), sortby_dir=SortByDir.SORTBY_DEFAULT,
                                   sortby_nulls=SortByNulls.SORTBY_NULLS_DEFAULT),),
            limitCount=ast.A_Const(val=ast.Integer(ival=batch_size)),
            limitOption=LimitOption.LIMIT_OPTION_COUNT,
            lockingClause=(ast.LockingClause(strength=LockClauseStrength.LCS_FORUPDATE,
                                             waitPolicy=LockWaitPolicy.LockWaitBlock),),
            op=SetOperation.SETOP_NONE,
        )
        join = _eq(_col(alias, key_col), _col(_ALIAS_BATCH, key_col))
        returning = ast.ReturningClause(exprs=(ast.ResTarget(val=_col(alias, key_col)),))
        batch_rel = ast.RangeVar(relname=_ALIAS_BATCH, inh=True, relpersistence="p")
        if verb == "UPDATE":
            dml = ast.UpdateStmt(relation=relation, targetList=node.targetList, fromClause=(batch_rel,),
                                 whereClause=join, returningClause=returning)
        else:
            dml = ast.DeleteStmt(relation=relation, usingClause=(batch_rel,), whereClause=join,
                                 returningClause=returning)
        return (f"WITH {_ALIAS_BATCH} AS ({RawStream()(select)}),\n"
                f"                 pf_done AS ({RawStream()(dml)})\n"
                f"            SELECT max({key_ident}), count(*) INTO pf_last_key, pf_rows FROM pf_done;")

    header = msg(
        f"""\
-- {verb} ifadesinin toplu (batch) sürümü: {key_col} sırasıyla her turda en fazla {batch_size:,} satır,
-- her tur ayrı bir transaction. Bir transaction bloğu içinde ÇALIŞTIRMAYIN (COMMIT için üst seviyede
-- çalışmalı). Yarıda kesilirse işlenmiş turlar kalıcıdır: kaldığı yerden devam etmek için son
-- bildirilen {key_col} değerini aşağıdaki pf_last_key başlangıç değerine yazın. Baştan çalıştırmak
-- UPDATE'i işlenmiş satırlara ikinci kez uygular (ör. x = x + 1 iki kez artar).""",
        f"""\
-- Batched version of the {verb}: at most {batch_size:,} rows per turn, in {key_col} order,
-- each turn its own transaction. Do NOT run it inside a transaction block (it must run at top
-- level to COMMIT). If interrupted, completed turns are kept: to resume, put the last reported
-- {key_col} value into the pf_last_key initial value below. Running it again from the start
-- applies the UPDATE to the processed rows a second time (e.g. x = x + 1 increments twice).""")
    resume = msg(f"devam: son bildirilen {key_col} değeri", f"resume: the last reported {key_col} value")
    progress = msg(f"preflight batch: % satır işlendi (son {key_col} = %)",
                   f"preflight batch: % rows processed (last {key_col} = %)")
    pause = msg("replikaların ve autovacuum'un yetişmesi için kısa ara",
                "short pause so replicas and autovacuum can keep up")
    block = f"""\
{header}
DO $preflight_batch$
DECLARE
    pf_last_key {rel_text}.{key_ident}%TYPE := NULL;  -- {resume}
    pf_rows bigint;
    pf_total bigint := 0;
BEGIN
    LOOP
        IF pf_last_key IS NULL THEN
            {turn(False)}
        ELSE
            {turn(True)}
        END IF;
        EXIT WHEN pf_rows = 0;
        pf_total := pf_total + pf_rows;
        COMMIT;
        RAISE NOTICE '{progress}', pf_total, pf_last_key;
        PERFORM pg_sleep(0.05);  -- {pause}
    END LOOP;
END
$preflight_batch$;"""
    total = msg(f"~{rows:,.0f} satır, ", f"~{rows:,.0f} rows, ") if rows else ""
    turns = msg(f"~{max(1, -(-int(rows) // batch_size)):,} tur", f"~{max(1, -(-int(rows) // batch_size)):,} turns") if rows else msg("tur sayısı bilinmiyor", "number of turns unknown")
    return SafeAlternative(
        title=msg(f"Toplu çalıştır ({batch_size:,} satırlık turlar)", f"Run in batches ({batch_size:,}-row turns)"),
        steps=[block],
        explanation=(
            msg(f"Tek ifade yerine {total}{turns}: her tur kısa bir transaction'dır. Satır kilitleri yalnızca bir tur "
            "boyunca tutulur, WAL parça parça üretilir (replika gecikmesi sınırlı kalır), yarıda kesilirse "
            f"işlenen turlar kalıcıdır. Satırlar {key_col} sırasıyla bir kez ziyaret edilir. Fark: toplu "
            "çalıştırma atomik değildir; turlar arasında diğer işlemler kısmi sonucu görebilir.", f"Instead of one statement: {total}{turns}, each turn a short transaction. Row locks are held for one turn "
"only, WAL is produced in pieces (replica lag stays bounded), and if interrupted, completed turns are "
f"kept. Rows are visited once, in {key_col} order. Difference: batched execution is not atomic; other "
"transactions can see the partial result between turns.")
        ),
    )
