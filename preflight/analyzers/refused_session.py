"""Statements about cursors, prepared statements, savepoints and the transaction that PostgreSQL refuses.

Part of refused.py, with the same limits. Measured on PostgreSQL 18 (tests/test_against_postgres.py). What the session or the
transaction had before the script began is not known: a name the script never used is only a possible error.
https://www.postgresql.org/docs/18/sql-declare.html, sql-fetch.html, sql-execute.html, sql-savepoint.html,
sql-set-transaction.html, sql-set-constraints.html
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterable

from pglast import ast, enums

from preflight.analyzers import functions, refused_queries, session_state
from preflight.analyzers.dependents import family
from preflight.i18n import msg
from preflight.parser.models import TableRef

if TYPE_CHECKING:
    from preflight.analyzers.refused import _Check

# what a read-only transaction may run besides queries (ClassifyUtilityCommandAsReadOnly in src/backend/tcop/utility.c)
_READS = (ast.VariableSetStmt, ast.VariableShowStmt, ast.TransactionStmt, ast.DeclareCursorStmt, ast.FetchStmt, ast.ClosePortalStmt, ast.PrepareStmt,
          ast.ExecuteStmt, ast.DeallocateStmt, ast.ListenStmt, ast.NotifyStmt, ast.UnlistenStmt, ast.CheckPointStmt, ast.LockStmt, ast.VacuumStmt,
          ast.ClusterStmt, ast.ReindexStmt, ast.DiscardStmt, ast.LoadStmt, ast.ConstraintsSetStmt, ast.DoStmt, ast.CallStmt, ast.ExplainStmt, ast.CopyStmt,
          ast.SelectStmt, ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt, ast.AlterSystemStmt)


def check(c: "_Check", node: Any) -> None:
    session = c.o.session
    if isinstance(node, ast.DeclareCursorStmt):
        _declare(c, node)
    elif isinstance(node, (ast.FetchStmt, ast.ClosePortalStmt)) and node.portalname:
        _there(c, "cursor", node.portalname)
        found = session.cursors.get(node.portalname)
        if isinstance(node, ast.FetchStmt) and found is not None and found.options & session_state.NO_SCROLL and _backward(node):
            _fails(c, "NOT_ALLOWED_HERE", f"{node.portalname}, NO SCROLL bir cursor; geriye doğru okunamaz", f"{node.portalname} is a NO SCROLL cursor; it cannot be read backward")
    elif isinstance(node, ast.PrepareStmt):
        if node.name in session.prepared:
            c.exists(msg(f"{node.name} adlı hazırlanmış ifade", f"The prepared statement {node.name}"))
        numbers, given = session_state.parameters(node.query), len(node.argtypes or ())
        lost = sorted(set(range(1, max(numbers, default=0) + 1)) - numbers - set(range(1, given + 1)))
        if lost:
            _fails(c, "DOES_NOT_EXIST", f"${lost[0]} parametresi sorguda kullanılmıyor, tipi de verilmemiş", f"The query does not use the parameter ${lost[0]}, and its type is not given")
    elif isinstance(node, ast.DeallocateStmt) and node.name:
        _there(c, "statement", node.name)
    elif isinstance(node, ast.ConstraintsSetStmt):
        _constraints(c, node)
    if (execute := _execute(node)) is not None:
        _there(c, "statement", execute.name)
        found = session.prepared.get(execute.name)
        if found is not None and (gone := sorted(t for t in found.tables if t in c.o.dropped and t not in c.o.created)):
            _fails(c, "DOES_NOT_EXIST", f"{execute.name}, betiğin bu noktasında olmayan {gone[0]} tablosunu kullanıyor", f"{execute.name} uses {gone[0]}, which is not there at this point of the script")
        elif found is not None and found.parameters and len(execute.params or ()) != found.parameters:      # values for a statement without any are ignored
            _fails(c, "WRONG_NUMBER_OF_VALUES", f"{execute.name} {found.parameters} parametre alıyor, {len(execute.params or ())} verilmiş",
                   f"{execute.name} takes {found.parameters} parameters and is given {len(execute.params or ())}")
        elif found is not None:
            queries = refused_queries.Queries(c.r, c.fails, c.report.warn)
            for i, (value, type_name) in enumerate(zip(execute.params or (), found.types), 1):
                queries.assign_type(queries.expression(value, refused_queries._Level([])), type_name, f"{execute.name} (${i})", stored_now=False)
    if isinstance(node, (ast.UpdateStmt, ast.DeleteStmt)) and isinstance(node.whereClause, ast.CurrentOfExpr) and node.whereClause.cursor_name:
        _current_of(c, node)
    _read_only(c, node)
    _in_use(c, node)


def _fails(c: "_Check", code: str, tr: str, en: str) -> None:
    c.fails(code, msg(f"{tr}; ifade hata verir.", f"{en}; the statement fails."))


def _there(c: "_Check", kind: str, name: str) -> None:
    session = c.o.session
    if name in (session.cursors if kind == "cursor" else session.prepared):
        return
    tr, en = ("cursor", "cursor") if kind == "cursor" else ("hazırlanmış ifade", "prepared statement")
    if (kind, name) in session.ended:
        _fails(c, "DOES_NOT_EXIST", f"{name} adlı {tr} betiğin bu noktasında yok (kapatıldı ya da transaction'ıyla birlikte bitti)",
               f"The {en} {name} is not there at this point of the script (closed, or it ended with its transaction)")
    else:
        c.report.warn("DOES_NOT_EXIST", msg(f"Betik {name} adlı bir {tr} oluşturmuyor; oturumda daha önce açılmış ya da bir fonksiyon tarafından açılmış değilse ifade hata verir.",
                                            f"The script does not make a {en} {name}; unless the session had it before or a function opened it, the statement fails."))


def _declare(c: "_Check", node: Any) -> None:
    if node.portalname in c.o.session.cursors:
        c.exists(msg(f"{node.portalname} adlı cursor", f"The cursor {node.portalname}"))
    if getattr(node.query, "lockingClause", None):
        for bit, word in ((session_state.HOLD, "WITH HOLD"), (session_state.SCROLL, "SCROLL"), (session_state.INSENSITIVE, "INSENSITIVE")):
            if node.options & bit:
                _fails(c, "NOT_ALLOWED_HERE", f"FOR UPDATE / FOR SHARE içeren bir cursor {word} olamaz", f"A cursor with FOR UPDATE / FOR SHARE cannot be {word}")
                return


def _backward(node: Any) -> bool:
    kinds = enums.FetchDirection
    return (node.direction == kinds.FETCH_BACKWARD and node.howMany > 0) or (node.direction == kinds.FETCH_FORWARD and node.howMany < 0)


def _execute(node: Any) -> Any:
    query = node.query if isinstance(node, (ast.CreateTableAsStmt, ast.ExplainStmt)) else node
    if isinstance(node, ast.ExplainStmt) and isinstance(query, ast.CreateTableAsStmt):
        query = query.query
    return query if isinstance(query, ast.ExecuteStmt) else None


def _current_of(c: "_Check", node: Any) -> None:
    name = node.whereClause.cursor_name
    _there(c, "cursor", name)
    found = c.o.session.cursors.get(name)
    if found is None:
        return
    target = c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0]
    if c.kind(target) == "p" and len(family(c.r, target)) == 1:
        return              # without partitions there is nothing to look for
    if found.tables is not None and c.kind(target) in {"r", "p"}:
        related = {t for table in found.tables for t in family(c.r, table)}
        if target not in related and not set(family(c.r, target)) & found.tables and not c.o.opaque:
            _fails(c, "WRONG_OBJECT_KIND", f"{name} cursor'ı {target} tablosunu okumuyor", f"The cursor {name} does not read {target}")
            return
    if not found.used:
        _fails(c, "NOT_ALLOWED_HERE", f"{name} cursor'ından henüz satır okunmadı (FETCH yok)", f"No row has been read from the cursor {name} yet (there is no FETCH)")


def _in_use(c: "_Check", node: Any) -> None:
    """A table that an open cursor of the same session reads cannot be changed (CheckTableNotInUse in src/backend/commands/tablecmds.c)."""
    kinds = enums.ObjectType
    if isinstance(node, ast.AlterTableStmt) and node.objtype in {kinds.OBJECT_TABLE, kinds.OBJECT_MATVIEW}:
        if {k.subtype for k in node.cmds} & {enums.AlterTableType.AT_AttachPartition, enums.AlterTableType.AT_DetachPartition}:
            return
        named = [node.relation]
    elif isinstance(node, ast.DropStmt) and node.removeType in {kinds.OBJECT_TABLE, kinds.OBJECT_MATVIEW}:
        named = [ast.RangeVar(relname=parts[-1].sval, schemaname=parts[-2].sval if len(parts) > 1 else None) for parts in node.objects]
    elif isinstance(node, ast.TruncateStmt):
        named = list(node.relations)
    elif isinstance(node, (ast.IndexStmt, ast.ClusterStmt, ast.RefreshMatViewStmt)) and node.relation is not None:
        named = [node.relation]
    elif isinstance(node, ast.DropStmt) and node.removeType == kinds.OBJECT_SCHEMA and node.behavior == enums.DropBehavior.DROP_CASCADE:
        going = {o.sval for o in node.objects}
        named = [ast.RangeVar(relname=t.partition(".")[2], schemaname=t.partition(".")[0]) for t in sorted({
            t for cursor in c.o.session.cursors.values() for t in cursor.tables or ()}) if t.partition(".")[0] in going]
    else:
        return
    targets = [c.r.relation(TableRef(relation.relname, relation.schemaname))[0] for relation in named]
    if isinstance(node, ast.AlterTableStmt):        # DROP CONSTRAINT also changes the table that a foreign key references
        going = {k.name for k in node.cmds if k.subtype == enums.AlterTableType.AT_DropConstraint}
        targets += [e.on for e in c.o.edges if e.kind == "constraint" and e.relation == targets[0] and e.name in going and e.on_kind == "relation"]
        targets += [f"{fk.ref_schema}.{fk.ref_table}" for fk in c.r.snapshot.foreign_keys if f"{fk.schema}.{fk.table}" == targets[0]
                    and fk.name in going and targets[0] not in c.o.created]
    for target in dict.fromkeys(targets):
        for name, cursor in c.o.session.cursors.items():
            if cursor.held or cursor.tables is None or not (
                    any(target in family(c.r, table) for table in cursor.tables) or cursor.tables & set(family(c.r, target))):
                continue
            if cursor.reads == target and (c.r.began or not cursor.options & session_state.HOLD):
                _fails(c, "TABLE_IN_USE", f"Açık olan {name} cursor'ı {target} tablosunu okuyor; önce CLOSE {name} gerekir",
                       f"The open cursor {name} reads {target}; it needs CLOSE {name} first")
            else:
                c.report.warn("TABLE_IN_USE", msg(f"Açık olan {name} cursor'ı {target} tablosunu okuyorsa ifade hata verir; önce CLOSE {name} yazın.",
                                                  f"If the open cursor {name} reads {target}, the statement fails; write CLOSE {name} first."))
            return


# --------------------------------------------------------------------------- the transaction


def savepoint(c: "_Check", node: Any) -> None:
    """ROLLBACK TO and RELEASE."""
    kinds = enums.TransactionStmtKind
    if node.kind not in {kinds.TRANS_STMT_ROLLBACK_TO, kinds.TRANS_STMT_RELEASE} or node.savepoint_name in c.r.savepoints:
        return
    name = node.savepoint_name
    if c.r.began or name in c.o.session.savepoints:
        _fails(c, "DOES_NOT_EXIST", f"{name} adlı savepoint betiğin bu noktasında yok", f"There is no savepoint {name} at this point of the script")
    else:
        c.report.warn("DOES_NOT_EXIST", msg(f"Betik {name} adlı bir savepoint oluşturmuyor; betiği çalıştıran araç oluşturmuş değilse ifade hata verir.",
                                            f"The script does not make a savepoint {name}; unless the tool that runs the script made it, the statement fails."))


def setting(c: "_Check", node: Any) -> None:
    """SET TRANSACTION in a block that the script began."""
    if not isinstance(node, ast.VariableSetStmt) or not c.r.began or node.name in {"SESSION CHARACTERISTICS", "default_transaction_read_only"}:
        return
    session, values = c.o.session, session_state.settings(node)
    level = values.get("transaction_isolation")
    if level is not None and level != (session.isolation or "read committed") and (session.queried or len(c.r.savepoints)):
        _fails(c, "NOT_ALLOWED_HERE", "Yalıtım düzeyi (ISOLATION LEVEL) transaction'ın ilk sorgusundan ve savepoint'lerden önce verilmeli",
               "The isolation level has to be set before the first query of the transaction, and not after a savepoint")
    if "transaction_read_only" in values and values["transaction_read_only"] not in {"on", "true", "1", "yes"} and session.read_only == "sure" and session.queried:
        _fails(c, "NOT_ALLOWED_HERE", "READ ONLY bir transaction ilk sorgudan sonra READ WRITE yapılamaz", "A READ ONLY transaction cannot become READ WRITE after its first query")


def _read_only(c: "_Check", node: Any) -> None:
    how = c.o.session.read_only
    if how is None or not _writes(c, node):
        return
    if how == "sure":
        _fails(c, "READ_ONLY_TRANSACTION", "Transaction READ ONLY; bu ifade yazar", "The transaction is READ ONLY, and this statement writes")
    else:
        c.report.warn("READ_ONLY_TRANSACTION", msg("Betik daha önce READ ONLY istedi; bu ifade o ayarla çalışırsa hata verir (betiğin tek bir transaction içinde çalışıp çalışmadığına bağlı).",
                                                   "The script asked for READ ONLY earlier; if this statement runs with it, it fails (that depends on whether the script runs in one transaction)."))


def _writes(c: "_Check", node: Any) -> bool:
    if isinstance(node, ast.ExplainStmt) and c.stmt.statement_type != "EXPLAIN ANALYZE":
        return False
    if isinstance(node, ast.CopyStmt) and node.is_from:
        return not c.r.relation(TableRef(node.relation.relname, node.relation.schemaname))[0].startswith("pg_temp.")
    if not isinstance(node, _READS) or getattr(node, "intoClause", None) is not None:
        return True
    if isinstance(node, ast.PrepareStmt):
        return False
    if any(not c.r.relation(m.table)[0].startswith("pg_temp.") for m in c.stmt.modifications):
        return True
    return bool(c.stmt.row_locking) or any(not c.r.relation(s)[0].startswith("pg_temp.") for s in functions.named_sequences(c.stmt.sql))


# --------------------------------------------------------------------------- SET CONSTRAINTS


def _constraints(c: "_Check", node: Any) -> None:
    for given in node.constraints or ():
        schemas: Iterable[str] = [given.schemaname] if given.schemaname else [s for s in c.r.search_path if s != "pg_catalog"]
        found: list[bool | None] = []
        for schema in schemas:
            found = _named(c, schema, given.relname)
            if found:
                break
        if not found:
            if all(s in c.r.snapshot.schemas and not _unknown(c, s) for s in schemas):
                _fails(c, "DOES_NOT_EXIST", f"{given.relname} adlı bir kısıt yok", f"There is no constraint {given.relname}")
        elif node.deferred and False in found:
            _fails(c, "NOT_ALLOWED_HERE", f"{given.relname} kısıtı DEFERRABLE değil; ertelenemez", f"The constraint {given.relname} is not DEFERRABLE")


def _unknown(c: "_Check", schema: str) -> bool:
    start = f"{schema}."
    return any(t.startswith(start) for t in c.o.unnamed_constraints) or any(
        t.definitions_incomplete for t in c.r.snapshot.tables if t.schema == schema) or schema not in c.r.snapshot.schemas


def _named(c: "_Check", schema: str, name: str) -> list[bool | None]:
    """Whether each constraint of that name is deferrable; None: not known."""
    start = f"{schema}."
    out: list[bool | None] = [k.deferrable if k.kind != "t" else None for table, names in c.o.table_constraints.items() if table.startswith(start)
                              for n, k in names.items() if n == name]
    snapshot = {(t.qualified, k.name): " DEFERRABLE" in (k.definition or " DEFERRABLE") for t in c.r.snapshot.tables if t.schema == schema for k in t.constraints}
    out += [own.deferrable if own.deferrable is not None else snapshot.get((own.table, name)) for own in c.o.owned.values()
            if own.constraint == name and own.table.startswith(start)]
    return out


__all__ = ["check", "savepoint", "setting"]
