"""Parse SQL text with PostgreSQL's own parser (libpg_query via pglast).

The parser works purely on the SQL text: it never connects to a database.
Unqualified table names therefore stay unresolved (``schema=None``); they are
resolved against a metadata snapshot in later phases.
"""

from __future__ import annotations

from preflight.i18n import msg

import dataclasses
import re
from typing import Any, Iterable

from pglast import ast, parse_sql
from pglast.parser import ParseError, get_postgresql_version
from pglast.stream import RawStream

from preflight.common import FK_ACTIONS, Note, Severity
from preflight.parser.models import (
    Condition,
    DdlInfo,
    DdlSubcommand,
    Modification,
    ParsedStatement,
    ParseErrorInfo,
    ParseResult,
    StatementCategory,
    ObjectName,
    TableRef,
)

# Functions that are known not to read or write tables. Calls to anything else
# are reported, because their bodies (table access, side effects) are not analyzed.
PURE_BUILTINS = frozenset(
    """
    abs avg bool_and bool_or ceil ceiling coalesce concat concat_ws count
    current_date current_setting current_timestamp date_part date_trunc
    extract floor format gen_random_uuid greatest json_agg json_build_object
    jsonb_agg jsonb_build_object jsonb_set least left length lower lpad ltrim
    make_interval max md5 min now nullif random regexp_replace replace right
    round rpad rtrim split_part string_agg substr substring sum to_char to_date
    to_jsonb to_timestamp trim trunc upper array_agg array_length unnest
    row_number rank dense_rank lag lead first_value last_value
    clock_timestamp statement_timestamp transaction_timestamp timezone
    char_length octet_length position strpos starts_with uuidv4 uuidv7
    pg_notify quote_ident quote_literal quote_nullable to_json row_to_json
    jsonb_build_array json_build_array jsonb_strip_nulls
    """.split()
)

# Relation-like object types whose DROP/ALTER targets are tables we track.
_TABLE_OBJECT_TYPES = frozenset(
    {"OBJECT_TABLE", "OBJECT_MATVIEW", "OBJECT_VIEW", "OBJECT_FOREIGN_TABLE"}
)

_OBJECT_TYPE_NAMES = {
    "MATVIEW": "MATERIALIZED VIEW",
    "FOREIGN_TABLE": "FOREIGN TABLE",
}

# Lock modes as numbered in src/include/storage/lockdefs.h (PostgreSQL 18).
_LOCK_MODES = {
    1: "ACCESS SHARE",
    2: "ROW SHARE",
    3: "ROW EXCLUSIVE",
    4: "SHARE UPDATE EXCLUSIVE",
    5: "SHARE",
    6: "SHARE ROW EXCLUSIVE",
    7: "EXCLUSIVE",
    8: "ACCESS EXCLUSIVE",
}

_ALTER_ACTION_OVERRIDES = {
    "AT_SetTableSpace": "SET TABLESPACE",
    "AT_AlterColumnType": "ALTER COLUMN TYPE",
    "AT_AddIdentity": "ADD IDENTITY",
    "AT_SetExpression": "SET EXPRESSION",
    "AT_SetUnLogged": "SET UNLOGGED",
    "AT_SetRelOptions": "SET (...)",
    "AT_ResetRelOptions": "RESET (...)",
    "AT_SetOptions": "ALTER COLUMN SET (...)",
    "AT_ResetOptions": "ALTER COLUMN RESET (...)",
    "AT_ChangeOwner": "OWNER TO",
    "AT_DropCluster": "SET WITHOUT CLUSTER",
    "AT_DropOids": "SET WITHOUT OIDS",
    "AT_AddInherit": "INHERIT",
    "AT_DropInherit": "NO INHERIT",
    "AT_AddOf": "OF",
    "AT_DropOf": "NOT OF",
    "AT_EnableTrig": "ENABLE TRIGGER",
    "AT_EnableAlwaysTrig": "ENABLE ALWAYS TRIGGER",
    "AT_EnableReplicaTrig": "ENABLE REPLICA TRIGGER",
    "AT_EnableTrigAll": "ENABLE TRIGGER ALL",
    "AT_EnableTrigUser": "ENABLE TRIGGER USER",
    "AT_DisableTrig": "DISABLE TRIGGER",
    "AT_DisableTrigAll": "DISABLE TRIGGER ALL",
    "AT_DisableTrigUser": "DISABLE TRIGGER USER",
}

# Simple node -> (statement type, category) mapping; nodes with richer handling
# are dealt with in _describe().
_SIMPLE_TYPES: dict[str, tuple[str, StatementCategory]] = {
    "CreateSeqStmt": ("CREATE SEQUENCE", StatementCategory.DDL),
    "AlterSeqStmt": ("ALTER SEQUENCE", StatementCategory.DDL),
    "CreateTrigStmt": ("CREATE TRIGGER", StatementCategory.DDL),
    "CreateSchemaStmt": ("CREATE SCHEMA", StatementCategory.DDL),
    "CreateEnumStmt": ("CREATE TYPE", StatementCategory.DDL),
    "AlterEnumStmt": ("ALTER TYPE", StatementCategory.DDL),
    "CompositeTypeStmt": ("CREATE TYPE", StatementCategory.DDL),
    "CreateDomainStmt": ("CREATE DOMAIN", StatementCategory.DDL),
    "CreateExtensionStmt": ("CREATE EXTENSION", StatementCategory.DDL),
    "CommentStmt": ("COMMENT", StatementCategory.DDL),
    "RefreshMatViewStmt": ("REFRESH MATERIALIZED VIEW", StatementCategory.DDL),
    "ClusterStmt": ("CLUSTER", StatementCategory.DDL),
    "ReindexStmt": ("REINDEX", StatementCategory.DDL),
    "TruncateStmt": ("TRUNCATE", StatementCategory.DDL),
    "CreateStmt": ("CREATE TABLE", StatementCategory.DDL),
    "CallStmt": ("CALL", StatementCategory.UTILITY),
    "DoStmt": ("DO", StatementCategory.UTILITY),
    "VariableShowStmt": ("SHOW", StatementCategory.UTILITY),
    "PrepareStmt": ("PREPARE", StatementCategory.UTILITY),
    "ExecuteStmt": ("EXECUTE", StatementCategory.UTILITY),
    "DeallocateStmt": ("DEALLOCATE", StatementCategory.UTILITY),
    "InsertStmt": ("INSERT", StatementCategory.DML),
    "UpdateStmt": ("UPDATE", StatementCategory.DML),
    "DeleteStmt": ("DELETE", StatementCategory.DML),
    "MergeStmt": ("MERGE", StatementCategory.DML),
}


# --------------------------------------------------------------------------- helpers


def _deparse(node: Any) -> str:
    try:
        return RawStream()(node)
    except Exception:  # pragma: no cover - defensive: deparser gaps on exotic nodes
        return repr(node)


def _names(parts: Iterable[Any]) -> str:
    """Join a qualified name given as a sequence of ``String`` nodes."""
    if parts and all(isinstance(p, ast.String) for p in parts):
        return ObjectName(p.sval for p in parts)
    out = []
    for p in parts or ():
        if isinstance(p, ast.String):
            out.append(p.sval)
        elif isinstance(p, ast.A_Star):
            out.append("*")
        else:
            out.append(_deparse(p))
    return ".".join(out)


def _range_var(rv: ast.RangeVar) -> TableRef:
    return TableRef(name=rv.relname, schema=rv.schemaname, only=rv.inh is False)


def _name_list_to_table(parts: Iterable[Any]) -> TableRef:
    names = [p.sval for p in parts if isinstance(p, ast.String)]
    if len(names) >= 2:
        return TableRef(name=names[-1], schema=names[-2])
    return TableRef(name=names[-1] if names else "?")


def _camel_to_words(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", " ", name).upper()


def _object_type(enum_value: Any) -> str:
    raw = enum_value.name.removeprefix("OBJECT_") if enum_value is not None else "?"
    return _OBJECT_TYPE_NAMES.get(raw, raw.replace("_", " "))


def _enum_name(value: Any, prefix: str = "") -> str | None:
    if value is None:
        return None
    name = getattr(value, "name", str(value))
    return name.removeprefix(prefix)


def _skip_leading_trivia(sql: str, pos: int) -> int:
    """Advance past whitespace and comments so line numbers point at the keyword."""
    n = len(sql)
    while pos < n:
        if sql[pos].isspace():
            pos += 1
        elif sql.startswith("--", pos):
            nl = sql.find("\n", pos)
            pos = n if nl < 0 else nl + 1
        elif sql.startswith("/*", pos):
            end = sql.find("*/", pos + 2)
            pos = n if end < 0 else end + 2
        else:
            break
    return pos


def _line_col(sql: str, index: int) -> tuple[int, int]:
    line = sql.count("\n", 0, index) + 1
    col = index - (sql.rfind("\n", 0, index) + 1) + 1
    return line, col


# --------------------------------------------------------------------------- collector


class _Collector:
    """Walks one statement's AST and records table / function references.

    Every ``RangeVar`` is a *read* unless a handler below marks it as written.
    """

    def __init__(self) -> None:
        self.read: list[TableRef] = []
        self.written: list[TableRef] = []
        self.functions: list[str] = []
        self.ctes: list[str] = []
        self.scope: tuple[str, ...] = ()        # the WITH names that can be used at this place
        self.row_locking: list[str] = []
        self.has_params = False
        # Every INSERT/UPDATE/DELETE/MERGE node met, including those nested in CTEs.
        self.modifying: list[ast.Node] = []

    # -- recording

    def _is_cte(self, rv: ast.RangeVar) -> bool:
        return rv.schemaname is None and rv.relname in self.scope

    def add_read(self, rv: ast.RangeVar) -> None:
        if not self._is_cte(rv):
            _append_unique(self.read, _range_var(rv))

    def add_written(self, ref: TableRef | ast.RangeVar) -> None:
        if isinstance(ref, ast.RangeVar):
            if self._is_cte(ref):
                return
            ref = _range_var(ref)
        _append_unique(self.written, ref)

    # -- traversal

    def visit(self, node: Any) -> None:
        if node is None:
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                self.visit(item)
            return
        if not isinstance(node, ast.Node):
            return
        handler = getattr(self, f"visit_{type(node).__name__}", None)
        if handler is not None:
            handler(node)
        else:
            self.generic(node)

    def generic(self, node: ast.Node, skip: tuple[str, ...] = ()) -> None:
        slots = list(type(node).__slots__)
        # Register CTE names before visiting the body that references them.
        if "withClause" in slots:
            slots.remove("withClause")
            slots.insert(0, "withClause")
        outside = self.scope
        for name in slots:
            if name not in skip:
                self.visit(getattr(node, name, None))
        if "withClause" in slots and "withClause" not in skip:
            self.scope = outside

    # -- leaf nodes

    def visit_RangeVar(self, node: ast.RangeVar) -> None:
        self.add_read(node)

    def visit_ParamRef(self, node: ast.ParamRef) -> None:
        self.has_params = True

    def visit_FuncCall(self, node: ast.FuncCall) -> None:
        name = _names(node.funcname)
        if name not in self.functions:
            self.functions.append(name)
        self.generic(node, skip=("funcname",))

    def visit_WithClause(self, node: ast.WithClause) -> None:
        for cte in node.ctes or ():
            if cte.ctename not in self.ctes:
                self.ctes.append(cte.ctename)
        # "... RECURSIVE ... allows a subquery to refer to itself by name" and to later ones; without it a name can be used
        # only after its query (https://www.postgresql.org/docs/18/sql-select.html#SQL-WITH), and WITH t AS (SELECT * FROM t)
        # reads the table t
        if node.recursive:
            self.scope += tuple(c.ctename for c in node.ctes or ())
        for cte in node.ctes or ():
            self.visit(cte.ctequery)
            self.scope += (cte.ctename,)

    # -- DML

    def visit_SelectStmt(self, node: ast.SelectStmt) -> None:
        if node.intoClause is not None:
            self.add_written(node.intoClause.rel)
        for lc in node.lockingClause or ():
            strength = _enum_name(lc.strength, "LCS_") or "?"
            label = "FOR " + strength.removeprefix("FOR").replace("KEYSHARE", "KEY SHARE").replace(
                "NOKEYUPDATE", "NO KEY UPDATE"
            ).strip()
            wait = _enum_name(lc.waitPolicy)
            if wait == "LockWaitSkip":
                label += " SKIP LOCKED"
            elif wait == "LockWaitError":
                label += " NOWAIT"
            if label not in self.row_locking:
                self.row_locking.append(label)
        self.generic(node, skip=("intoClause",))

    def _visit_modifying(self, node: ast.Node) -> None:
        self.modifying.append(node)
        outside = self.scope
        self.visit(getattr(node, "withClause", None))
        self.add_written(node.relation)
        self.generic(node, skip=("relation", "withClause"))
        self.scope = outside

    visit_InsertStmt = _visit_modifying
    visit_UpdateStmt = _visit_modifying
    visit_DeleteStmt = _visit_modifying
    visit_MergeStmt = _visit_modifying

    # -- DDL / utility: decide which referenced relations are modified

    def visit_AlterTableStmt(self, node: ast.AlterTableStmt) -> None:
        if _enum_name(node.objtype) in _TABLE_OBJECT_TYPES:
            self.add_written(node.relation)
        self.generic(node, skip=("relation",))

    def visit_IndexStmt(self, node: ast.IndexStmt) -> None:
        self.add_written(node.relation)
        self.generic(node, skip=("relation",))

    def visit_CreateStmt(self, node: ast.CreateStmt) -> None:
        self.add_written(node.relation)
        if node.partbound is not None:  # CREATE TABLE ... PARTITION OF parent
            for parent in node.inhRelations or ():
                self.add_written(parent)
            self.generic(node, skip=("relation", "inhRelations"))
        else:
            self.generic(node, skip=("relation",))

    def visit_DropStmt(self, node: ast.DropStmt) -> None:
        if _enum_name(node.removeType) in _TABLE_OBJECT_TYPES:
            for obj in node.objects or ():
                if isinstance(obj, (list, tuple)):
                    self.add_written(_name_list_to_table(obj))

    def visit_TruncateStmt(self, node: ast.TruncateStmt) -> None:
        for rv in node.relations or ():
            self.add_written(rv)

    def visit_RenameStmt(self, node: ast.RenameStmt) -> None:
        if node.relation is not None and (
            _enum_name(node.renameType) in _TABLE_OBJECT_TYPES
            or _enum_name(node.relationType) in _TABLE_OBJECT_TYPES
        ):
            self.add_written(node.relation)

    def visit_AlterObjectSchemaStmt(self, node: ast.AlterObjectSchemaStmt) -> None:
        if node.relation is not None and _enum_name(node.objectType) in _TABLE_OBJECT_TYPES:
            self.add_written(node.relation)

    def visit_CreateTableAsStmt(self, node: ast.CreateTableAsStmt) -> None:
        self.add_written(node.into.rel)
        self.visit(node.query)

    def visit_ViewStmt(self, node: ast.ViewStmt) -> None:
        self.add_written(node.view)
        self.visit(node.query)

    def visit_RefreshMatViewStmt(self, node: ast.RefreshMatViewStmt) -> None:
        self.add_written(node.relation)

    def visit_ClusterStmt(self, node: ast.ClusterStmt) -> None:
        if node.relation is not None:
            self.add_written(node.relation)

    def visit_ReindexStmt(self, node: ast.ReindexStmt) -> None:
        if node.relation is not None and _enum_name(node.kind) == "REINDEX_OBJECT_TABLE":
            self.add_written(node.relation)

    def visit_CreateTrigStmt(self, node: ast.CreateTrigStmt) -> None:
        self.add_written(node.relation)

    def visit_VacuumStmt(self, node: ast.VacuumStmt) -> None:
        for vr in node.rels or ():
            if vr.relation is None:
                continue
            if node.is_vacuumcmd:  # VACUUM changes the table's physical storage
                self.add_written(vr.relation)
            else:  # ANALYZE only updates statistics
                self.add_read(vr.relation)

    def visit_CopyStmt(self, node: ast.CopyStmt) -> None:
        if node.relation is not None:
            if node.is_from:
                self.add_written(node.relation)
            else:
                self.add_read(node.relation)
        self.visit(node.query)

    def visit_CreateFunctionStmt(self, node: ast.CreateFunctionStmt) -> None:
        """Function bodies are opaque strings; do not walk them."""

    def visit_DoStmt(self, node: ast.DoStmt) -> None:
        """DO block bodies are opaque strings; do not walk them."""


def _target_names(targets: Any) -> list[str]:
    out: list[str] = []
    for rt in targets or ():
        if isinstance(rt, ast.ResTarget) and rt.name and rt.name not in out:
            out.append(rt.name)
    return out


def _modification(node: ast.Node, nested: bool) -> Modification:
    table = _range_var(node.relation)
    if isinstance(node, ast.InsertStmt):
        events = ["INSERT"]
        columns: list[str] | None = _target_names(node.cols) or None
        occ = node.onConflictClause
        if occ is not None and _enum_name(occ.action) == "ONCONFLICT_UPDATE":
            events.append("UPDATE")
            if columns is not None:
                columns = columns + [c for c in _target_names(occ.targetList) if c not in columns]
        return Modification(table, "INSERT", events, columns, None, nested)
    if isinstance(node, ast.UpdateStmt):
        return Modification(
            table, "UPDATE", ["UPDATE"], _target_names(node.targetList), node.whereClause is not None, nested
        )
    if isinstance(node, ast.DeleteStmt):
        return Modification(table, "DELETE", ["DELETE"], None, node.whereClause is not None, nested)
    # MERGE: the events depend on its WHEN clauses
    events = []
    columns = []
    for clause in node.mergeWhenClauses or ():
        cmd = (_enum_name(clause.commandType, "CMD_") or "").upper()
        if cmd in {"INSERT", "UPDATE", "DELETE"} and cmd not in events:
            events.append(cmd)
        if cmd == "UPDATE":
            columns += [c for c in _target_names(clause.targetList) if c not in columns]
    return Modification(table, "MERGE", events, columns or None, True, nested)


def _append_unique(items: list[TableRef], ref: TableRef) -> None:
    if all((r.schema, r.name) != (ref.schema, ref.name) for r in items):
        items.append(ref)


# --------------------------------------------------------------------------- WHERE


def _conjuncts(expr: Any) -> list[Any]:
    if isinstance(expr, ast.BoolExpr) and _enum_name(expr.boolop) == "AND_EXPR":
        out: list[Any] = []
        for arg in expr.args:
            out.extend(_conjuncts(arg))
        return out
    return [expr]


def _column_refs(node: Any, acc: list[str]) -> list[str]:
    if node is None:
        return acc
    if isinstance(node, (list, tuple)):
        for item in node:
            _column_refs(item, acc)
        return acc
    if not isinstance(node, ast.Node):
        return acc
    if isinstance(node, ast.ColumnRef):
        name = _names(node.fields)
        if name not in acc:
            acc.append(name)
        return acc
    for slot in type(node).__slots__:
        if isinstance(node, ast.SubLink) and slot == "subselect":
            continue  # columns of a subquery belong to its own tables
        _column_refs(getattr(node, slot, None), acc)
    return acc


_RANGE_OPS = {"<", ">", "<=", ">="}


def _condition_kind(c: Any) -> str:
    """How the planner can estimate the conjunct; see Condition.kind."""
    if not isinstance(c, ast.A_Expr) or c.lexpr is None:
        return "other"
    kind = _enum_name(c.kind, "AEXPR_")
    op = c.name[-1].sval if c.name and isinstance(c.name[-1], ast.String) else None
    left, right = bool(_column_refs(c.lexpr, [])), bool(_column_refs(c.rexpr, []))
    if kind == "OP" and op in _RANGE_OPS | {"=", "<>"}:
        if left and right:
            return "column_comparison"
        if left != right:
            return "equality" if op == "=" else "range" if op in _RANGE_OPS else "other"
    if kind == "IN" and op == "=" and left and not right:
        return "equality"
    if kind in {"BETWEEN", "BETWEEN_SYM"} and left and not right:
        return "range"
    return "other"


def _equality_values(c: Any) -> list[str] | None:
    """The constant side of an equality conjunct (column = constant, column IN (constants))."""
    kind = _enum_name(c.kind, "AEXPR_")
    if kind == "IN" and isinstance(c.rexpr, (list, tuple)):
        return [_deparse(v) for v in c.rexpr]
    if kind == "OP":
        other = c.rexpr if _column_refs(c.lexpr, []) else c.lexpr
        return [_deparse(other)]
    return None


def _conditions(expr: Any) -> list[Condition]:
    if expr is None:
        return []
    out = []
    for c in _conjuncts(expr):
        kind = _condition_kind(c)
        out.append(Condition(expression=_deparse(c), columns=_column_refs(c, []), kind=kind,
                             values=_equality_values(c) if kind == "equality" else None))
    return out


# --------------------------------------------------------------------------- DDL details


def _column_def_details(col: ast.ColumnDef) -> dict[str, Any]:
    details: dict[str, Any] = {"type": _deparse(col.typeName) if col.typeName else None}
    constraints = []
    for c in col.constraints or ():
        kind = _enum_name(c.contype, "CONSTR_")
        constraints.append(kind)
        if kind == "NOTNULL":
            details["not_null"] = True
        elif kind == "DEFAULT":
            details["default"] = _deparse(c.raw_expr)
        elif kind == "GENERATED":
            # PostgreSQL 18: generated columns are VIRTUAL unless STORED is given.
            details["generated"] = _deparse(c.raw_expr)
            details["generated_kind"] = "STORED" if c.generated_kind == "s" else "VIRTUAL"
        elif kind == "IDENTITY":
            details["identity"] = True
        elif kind == "FOREIGN" and c.pktable is not None:
            details["references"] = _range_var(c.pktable).qualified
            if c.pk_attrs:
                details["referenced_columns"] = [k.sval for k in c.pk_attrs]
    if col.raw_default is not None:  # ALTER COLUMN TYPE ... USING expr
        details["using"] = _deparse(col.raw_default)
    if col.collClause is not None:
        details["collate"] = ".".join('"' + n.sval.replace('"', '""') + '"' for n in col.collClause.collname)
    details["constraints"] = constraints
    details.setdefault("not_null", bool(col.is_not_null))
    details.setdefault("default", None)
    return details


def _constraint_details(c: ast.Constraint) -> dict[str, Any]:
    details: dict[str, Any] = {
        "constraint_type": _enum_name(c.contype, "CONSTR_"),
        "not_valid": bool(c.skip_validation),
        "nulls_not_distinct": bool(getattr(c, "nulls_not_distinct", False)),
    }
    if details["constraint_type"] in {"FOREIGN", "CHECK"}:
        details["enforced"] = bool(c.is_enforced)
    if c.is_no_inherit:
        details["no_inherit"] = True
    if c.keys:
        details["columns"] = [k.sval for k in c.keys]
    if c.fk_attrs:
        details["columns"] = [k.sval for k in c.fk_attrs]
    if c.pktable is not None:
        details["references"] = _range_var(c.pktable).qualified
        if c.pk_attrs:
            details["referenced_columns"] = [k.sval for k in c.pk_attrs]
        details["on_delete"] = FK_ACTIONS.get(c.fk_del_action, c.fk_del_action)
        details["on_update"] = FK_ACTIONS.get(c.fk_upd_action, c.fk_upd_action)
        details["match"] = {"f": "FULL", "s": "SIMPLE", "p": "PARTIAL"}.get(c.fk_matchtype, str(c.fk_matchtype))
    if c.indexname:
        details["using_index"] = c.indexname
    if c.raw_expr is not None:
        details["expression"] = _deparse(c.raw_expr)
    return details


def plain_index_columns(stmt: ast.IndexStmt) -> bool:
    """Only plain column names: no expression, COLLATE, operator class, DESC / NULLS FIRST or
    INCLUDE. Two such indexes with the same method, columns, uniqueness and no predicate are
    equivalent in the sense of CREATE INDEX on a partitioned table (it attaches an existing
    equivalent partition index instead of building one)."""
    if stmt.indexIncludingParams:
        return False
    return all(
        e.name and e.expr is None and not e.collation and not e.opclass and not e.opclassopts
        and int(e.ordering or 0) == 0 and int(e.nulls_ordering or 0) == 0
        for e in stmt.indexParams or ())


def _byte_order(e: ast.IndexElem) -> bool:
    """Whether the index compares this column's text byte by byte: COLLATE "C" / "POSIX", or a *_pattern_ops
    operator class (https://www.postgresql.org/docs/18/indexes-opclass.html)."""
    collation = e.collation[-1].sval if e.collation else None
    opclass = e.opclass[-1].sval if e.opclass else ""
    return collation in {"C", "POSIX"} or opclass.endswith("_pattern_ops")


def _alter_subcommand(cmd: ast.AlterTableCmd) -> DdlSubcommand:
    raw = _enum_name(cmd.subtype) or "?"
    action = _ALTER_ACTION_OVERRIDES.get(raw) or _camel_to_words(raw.removeprefix("AT_"))
    target = cmd.name
    details: dict[str, Any] = {}
    d = cmd.def_
    if raw == "AT_ColumnDefault":
        action = "ALTER COLUMN SET DEFAULT" if d is not None else "ALTER COLUMN DROP DEFAULT"
        if d is not None:
            details["default"] = _deparse(d)
    elif isinstance(d, ast.ColumnDef):
        target = target or d.colname
        details.update(_column_def_details(d))
    elif isinstance(d, ast.Constraint):
        target = target or d.conname
        details.update(_constraint_details(d))
    elif isinstance(d, ast.PartitionCmd):
        target = _range_var(d.name).qualified if d.name is not None else target
        details["concurrent"] = bool(d.concurrent)
        if d.bound is not None:
            details["default"] = bool(d.bound.is_default)
            details["bound"] = _deparse(d.bound)
    elif raw in {"AT_AddInherit", "AT_DropInherit"} and isinstance(d, ast.RangeVar):
        details["definition"] = _deparse(d)
        details["parent"] = _range_var(d).qualified
    elif isinstance(d, ast.ATAlterConstraint):
        details["definition"] = _deparse(d)
        details["constraint"] = d.conname
        if d.alterEnforceability:       # PostgreSQL 18: ALTER CONSTRAINT ... [NOT] ENFORCED
            details["enforced"] = bool(d.is_enforced)
    elif isinstance(d, (list, tuple)):  # SET (storage_parameter = ...)
        details["options"] = [
            f"{o.defnamespace}.{o.defname}" if o.defnamespace else o.defname
            for o in d
            if isinstance(o, ast.DefElem)
        ]
    elif d is not None:
        details["definition"] = _deparse(d)
    if cmd.behavior is not None and _enum_name(cmd.behavior) == "DROP_CASCADE":
        details["cascade"] = True
    if cmd.missing_ok:
        details["if_exists"] = True
    return DdlSubcommand(action=action, raw_type=raw, target=target, details=details)


# --------------------------------------------------------------------------- statements


def _describe(stmt: ast.Node) -> tuple[str, StatementCategory, DdlInfo | None, list[Note]]:
    """Return (statement_type, category, ddl_info, notes) for a top-level statement."""
    node_type = type(stmt).__name__
    notes: list[Note] = []

    if isinstance(stmt, ast.SelectStmt):
        if stmt.intoClause is not None:
            return "SELECT INTO", StatementCategory.DML, None, notes
        return "SELECT", StatementCategory.QUERY, None, notes

    if isinstance(stmt, ast.AlterTableStmt):
        objtype = _object_type(stmt.objtype)
        target = _range_var(stmt.relation)
        ddl = DdlInfo(
            operation=f"ALTER {objtype}",
            object_type=objtype,
            object_name=target.qualified,
            target_table=target if _enum_name(stmt.objtype) in _TABLE_OBJECT_TYPES else None,
            subcommands=[_alter_subcommand(c) for c in stmt.cmds or ()],
            options={"if_exists": bool(stmt.missing_ok), "only": target.only},
        )
        return ddl.operation, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.IndexStmt):
        cols = [e.name if e.name else _deparse(e.expr) for e in stmt.indexParams or ()]
        ddl = DdlInfo(
            operation="CREATE INDEX",
            object_type="INDEX",
            object_name=stmt.idxname,
            target_table=_range_var(stmt.relation),
            options={
                "concurrent": bool(stmt.concurrent),
                "unique": bool(stmt.unique),
                "nulls_not_distinct": bool(getattr(stmt, "nulls_not_distinct", False)),
                # per-column COLLATE / operator class: equality may differ from the column's own
                "custom_equality": any(e.collation or e.opclass for e in stmt.indexParams or ()),
                "method": stmt.accessMethod,
                "columns": cols,
                "byte_order": [_byte_order(e) for e in stmt.indexParams or ()],
                "partial_predicate": _deparse(stmt.whereClause) if stmt.whereClause else None,
                "if_not_exists": bool(stmt.if_not_exists),
                "plain_columns": plain_index_columns(stmt),
            },
        )
        stype = "CREATE UNIQUE INDEX" if stmt.unique else "CREATE INDEX"
        return stype, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.DropStmt):
        objtype = _object_type(stmt.removeType)
        objects = []
        for obj in stmt.objects or ():
            objects.append(ObjectName(p.sval for p in obj) if isinstance(obj, (list, tuple)) and all(isinstance(p, ast.String) for p in obj) else
                           _names(obj) if isinstance(obj, (list, tuple)) else
                           ObjectName(p.sval for p in obj.names) if isinstance(obj, ast.TypeName) and not obj.arrayBounds and obj.names[0].sval != "pg_catalog" else
                           obj.sval if isinstance(obj, ast.String) else _deparse(obj))
        # DROP TRIGGER / RULE / POLICY name ON table: the table's name comes before the object's own
        on = [_name_list_to_table(o[:-1]).qualified for o in stmt.objects or ()] if objtype in {"TRIGGER", "RULE", "POLICY"} else []
        ddl = DdlInfo(
            operation=f"DROP {objtype}",
            object_type=objtype,
            object_name=", ".join(objects),
            options={
                "objects": objects,
                "cascade": _enum_name(stmt.behavior) == "DROP_CASCADE",
                "if_exists": bool(stmt.missing_ok),
                "concurrent": bool(stmt.concurrent),
                **({"on_table": on} if on else {}),
            },
        )
        if objtype == "INDEX":
            notes.append(
                Note(
                    "TABLE_UNRESOLVED",
                    msg(f"DROP {objtype} ifadesinin ait olduğu tablo SQL metninden çıkarılamıyor; "
                    "metadata snapshot'ı ile çözülecek.", f"The table of the DROP {objtype} statement cannot be derived from the SQL text; "
"it will be resolved with the metadata snapshot."),
                )
            )
        return ddl.operation, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CreateForeignTableStmt):
        _, category, ddl, notes = _describe(stmt.base)
        return "CREATE FOREIGN TABLE", category, dataclasses.replace(ddl, operation="CREATE FOREIGN TABLE", object_type="FOREIGN TABLE"), notes

    if isinstance(stmt, ast.CreateStmt):
        target = _range_var(stmt.relation)
        opts: dict[str, Any] = {"if_not_exists": bool(stmt.if_not_exists), **_temporary(stmt.relation, stmt.oncommit)}
        if stmt.partbound is not None:
            opts["partition_of"] = [_range_var(p).qualified for p in stmt.inhRelations or ()]
        elif stmt.inhRelations:
            opts["inherits"] = [_range_var(p).qualified for p in stmt.inhRelations]
        like = [_range_var(e.relation).qualified for e in stmt.tableElts or () if isinstance(e, ast.TableLikeClause)]
        if like:
            opts["like"] = like
        if like or "inherits" in opts:
            constraints = [c for e in stmt.tableElts or () for c in (
                [e] if isinstance(e, ast.Constraint) else getattr(e, "constraints", None) or ())]
            opts["references"] = [_range_var(c.pktable).qualified for c in constraints if c.pktable is not None]
        columns = [e for e in stmt.tableElts or () if isinstance(e, ast.ColumnDef)]
        if not like and not stmt.inhRelations and stmt.ofTypename is None and stmt.partbound is None:
            opts["columns"] = [c.colname for c in columns]
        opts["foreign_keys"] = [     # (constraint, its columns, the referenced table, the referenced columns)
            (c.conname, tuple(k.sval for k in c.fk_attrs) if c.fk_attrs else (column,) if column else (),
             _range_var(c.pktable).qualified, tuple(k.sval for k in c.pk_attrs or ()))
            for column, c in [*((None, e) for e in stmt.tableElts or () if isinstance(e, ast.Constraint)),
                              *((e.colname, c) for e in columns for c in e.constraints or () if isinstance(c, ast.Constraint))]
            if c.pktable is not None]
        ddl = DdlInfo(
            operation="CREATE TABLE",
            object_type="TABLE",
            object_name=target.qualified,
            target_table=target,
            options=opts,
        )
        return "CREATE TABLE", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.RenameStmt):
        objtype = _object_type(stmt.renameType)
        target = _range_var(stmt.relation) if stmt.relation is not None else None
        # relationType is only set when a sub-object (column, constraint, ...) is renamed; for
        # "ALTER TABLE t RENAME TO u" it is left at 0 (OBJECT_ACCESS_METHOD) and renameType counts.
        kind = objtype if _enum_name(stmt.relationType) in (None, "OBJECT_ACCESS_METHOD") else _object_type(stmt.relationType)
        ddl = DdlInfo(
            operation=f"ALTER {kind if target else objtype} RENAME",
            object_type=objtype,
            object_name=target.qualified if target else None,
            target_table=target,
            options={"subname": stmt.subname, "new_name": stmt.newname, "if_exists": bool(stmt.missing_ok)},
        )
        return ddl.operation, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.AlterSeqStmt):
        name = _range_var(stmt.sequence).qualified
        opts = {"if_exists": bool(stmt.missing_ok)}
        for opt in stmt.options or ():
            if getattr(opt, "defname", None) == "as" and opt.arg is not None:
                opts["as"] = _deparse(opt.arg)
        opts |= _sequence_owner(stmt)
        ddl = DdlInfo(operation="ALTER SEQUENCE", object_type="SEQUENCE", object_name=name, options=opts)
        return "ALTER SEQUENCE", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CreateSeqStmt):
        ddl = DdlInfo(operation="CREATE SEQUENCE", object_type="SEQUENCE",
                      object_name=_range_var(stmt.sequence).qualified,
                      options={**_sequence_owner(stmt), "if_not_exists": bool(stmt.if_not_exists), **_temporary(stmt.sequence)})
        return "CREATE SEQUENCE", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, (ast.CreateEnumStmt, ast.CreateRangeStmt, ast.CompositeTypeStmt)):
        name = _range_var(stmt.typevar).qualified if isinstance(stmt, ast.CompositeTypeStmt) else _names(stmt.typeName)
        return "CREATE TYPE", StatementCategory.DDL, DdlInfo(operation="CREATE TYPE", object_type="TYPE", object_name=name), notes

    if isinstance(stmt, ast.CreateDomainStmt):
        constraints = [c for c in stmt.constraints or () if isinstance(c, ast.Constraint)]
        kinds = {_enum_name(c.contype, "CONSTR_") for c in constraints}
        default = next((_deparse(c.raw_expr) for c in constraints if _enum_name(c.contype) == "CONSTR_DEFAULT"), None)
        ddl = DdlInfo(operation="CREATE DOMAIN", object_type="DOMAIN", object_name=_names(stmt.domainname),
                      options={"base_type": _deparse(stmt.typeName), "not_null": "NOTNULL" in kinds,
                               "check": "CHECK" in kinds, "default": default})
        return "CREATE DOMAIN", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CreateTableAsStmt):
        objtype = _object_type(stmt.objtype)
        stype = "CREATE MATERIALIZED VIEW" if objtype == "MATERIALIZED VIEW" else "CREATE TABLE AS"
        ddl = DdlInfo(operation=stype, object_type=objtype, object_name=_range_var(stmt.into.rel).qualified,
                      options={"no_data": bool(stmt.into.skipData), "execute": isinstance(stmt.query, ast.ExecuteStmt),
                               "if_not_exists": bool(stmt.if_not_exists), **_temporary(stmt.into.rel, stmt.into.onCommit)})
        return stype, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.ViewStmt):
        stype = "CREATE OR REPLACE VIEW" if stmt.replace else "CREATE VIEW"
        ddl = DdlInfo(operation=stype, object_type="VIEW", object_name=_range_var(stmt.view).qualified,
                      options=_temporary(stmt.view))
        return stype, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CreateFunctionStmt):
        kind = "PROCEDURE" if stmt.is_procedure else "FUNCTION"
        notes.append(
            Note(
                "FUNCTION_BODY_NOT_ANALYZED",
                msg(f"{kind} gövdesi analiz edilmedi; çağrıldığı yerde yapacağı etki bilinmiyor.", f"The {kind} body was not analyzed; its effect where it is called is unknown."),
                Severity.WARNING,
            )
        )
        read, written = _sql_body_tables(stmt)
        ddl = DdlInfo(operation=f"CREATE {kind}", object_type=kind, object_name=_names(stmt.funcname),
                      options={"body_reads": read, "body_writes": written})
        return f"CREATE {kind}", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.GrantStmt):
        return ("GRANT" if stmt.is_grant else "REVOKE"), StatementCategory.DDL, None, notes

    if isinstance(stmt, ast.TransactionStmt):
        kind = (_enum_name(stmt.kind, "TRANS_STMT_") or "?").replace("_", " ")
        return kind, StatementCategory.TRANSACTION, None, notes

    if isinstance(stmt, ast.VariableSetStmt):
        kind = "RESET" if _enum_name(stmt.kind, "VAR_") in {"RESET", "RESET_ALL"} else "SET"
        value = ", ".join(_deparse(a) for a in stmt.args or ()) or None
        ddl = DdlInfo(
            operation=kind,
            object_name=stmt.name,
            options={"value": value, "local": bool(stmt.is_local)},
        )
        return kind, StatementCategory.UTILITY, ddl, notes

    if isinstance(stmt, ast.AlterObjectSchemaStmt) and stmt.relation is not None:
        objtype = _object_type(stmt.objectType)
        target = _range_var(stmt.relation)
        ddl = DdlInfo(
            operation=f"ALTER {objtype} SET SCHEMA",
            object_type=objtype,
            object_name=target.qualified,
            target_table=target if _enum_name(stmt.objectType) in _TABLE_OBJECT_TYPES else None,
            options={"new_schema": stmt.newschema},
        )
        return ddl.operation, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.VacuumStmt):
        opts = {
            o.defname: (o.arg is None or _deparse(o.arg).lower() not in {"false", "off", "0"})
            for o in stmt.options or ()
            if isinstance(o, ast.DefElem)
        }
        stype = "VACUUM" if stmt.is_vacuumcmd else "ANALYZE"
        ddl = DdlInfo(operation=stype, options={"full": bool(opts.get("full")), **opts})
        return stype, StatementCategory.UTILITY, ddl, notes

    if isinstance(stmt, ast.TruncateStmt):
        ddl = DdlInfo(
            operation="TRUNCATE",
            object_type="TABLE",
            object_name=", ".join(_range_var(r).qualified for r in stmt.relations or ()),
            options={
                "cascade": _enum_name(stmt.behavior) == "DROP_CASCADE",
                "restart_identity": bool(stmt.restart_seqs),
            },
        )
        return "TRUNCATE", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.RefreshMatViewStmt):
        target = _range_var(stmt.relation)
        ddl = DdlInfo(
            operation="REFRESH MATERIALIZED VIEW",
            object_type="MATERIALIZED VIEW",
            object_name=target.qualified,
            target_table=target,
            options={"concurrent": bool(stmt.concurrent), "no_data": bool(stmt.skipData)},
        )
        return ddl.operation, StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.ReindexStmt):
        kind = (_enum_name(stmt.kind, "REINDEX_OBJECT_") or "?").replace("_", " ")
        concurrent = any(
            isinstance(p, ast.DefElem) and p.defname == "concurrently" for p in stmt.params or ()
        )
        target = _range_var(stmt.relation) if stmt.relation is not None else None
        ddl = DdlInfo(
            operation=f"REINDEX {kind}",
            object_type=kind,
            object_name=target.qualified if target else stmt.name,
            target_table=target if kind == "TABLE" else None,
            options={"concurrent": concurrent},
        )
        return "REINDEX", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.ClusterStmt):
        target = _range_var(stmt.relation) if stmt.relation is not None else None
        ddl = DdlInfo(
            operation="CLUSTER",
            object_name=target.qualified if target else None,
            target_table=target,
            options={"index": stmt.indexname},
        )
        return "CLUSTER", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CreateTrigStmt):
        target = _range_var(stmt.relation)
        ddl = DdlInfo(
            operation="CREATE TRIGGER",
            object_type="TRIGGER",
            object_name=stmt.trigname,
            target_table=target,
            options={"replace": bool(stmt.replace), "row": bool(stmt.row),
                     "from": _range_var(stmt.constrrel).qualified if stmt.constrrel is not None else None},
        )
        return "CREATE TRIGGER", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.CommentStmt):
        objtype = _object_type(stmt.objtype)
        target = None
        if objtype in {"TABLE", "COLUMN"} and isinstance(stmt.object, (list, tuple)):
            parts = [p.sval for p in stmt.object if isinstance(p, ast.String)]
            if objtype == "COLUMN":
                parts = parts[:-1]
            if parts:
                target = TableRef(name=parts[-1], schema=parts[-2] if len(parts) > 1 else None)
        options: dict[str, Any] = {}
        if objtype in {"VIEW", "MATERIALIZED VIEW", "INDEX", "SEQUENCE"}:
            options["relation"] = _names(stmt.object)
        elif objtype in {"TRIGGER", "RULE", "POLICY", "TABCONSTRAINT"}:     # ... name ON table
            options["on_table"] = [_name_list_to_table(stmt.object[:-1]).qualified]
        ddl = DdlInfo(operation="COMMENT", object_type=objtype, target_table=target, options=options)
        return "COMMENT", StatementCategory.DDL, ddl, notes

    if isinstance(stmt, ast.LockStmt):
        mode = _LOCK_MODES.get(stmt.mode, str(stmt.mode))
        ddl = DdlInfo(operation="LOCK TABLE", options={"mode": mode, "nowait": bool(stmt.nowait)})
        return "LOCK TABLE", StatementCategory.UTILITY, ddl, notes

    if isinstance(stmt, ast.CopyStmt):
        return ("COPY FROM" if stmt.is_from else "COPY TO"), StatementCategory.UTILITY, None, notes

    if isinstance(stmt, ast.ExplainStmt):
        analyze = any(
            isinstance(o, ast.DefElem) and o.defname == "analyze" and (o.arg is None or _deparse(o.arg).strip("'").lower() not in {"false", "off", "0"})
            for o in stmt.options or ()
        )
        if analyze:
            notes.append(
                Note(
                    "EXPLAIN_ANALYZE_EXECUTES",
                    msg("EXPLAIN ANALYZE sorguyu gerçekten çalıştırır; içindeki yazma işlemleri uygulanır.", "EXPLAIN ANALYZE really runs the query; the writes inside it are applied."),
                    Severity.WARNING,
                )
            )
        return ("EXPLAIN ANALYZE" if analyze else "EXPLAIN"), StatementCategory.UTILITY, None, notes

    if node_type in _SIMPLE_TYPES:
        stype, category = _SIMPLE_TYPES[node_type]
        if node_type == "DoStmt":
            notes.append(
                Note(
                    "DYNAMIC_CODE",
                    msg("DO bloğu prosedürel kod içerir; okunabilen kilitleri listelenir, etkilediği satır sayısı ve süresi tahmin edilmez.",
                        "A DO block contains procedural code; the locks that can be read from it are listed, its row counts and duration are not estimated."),
                    Severity.WARNING,
                )
            )
        elif node_type in {"CallStmt", "ExecuteStmt"}:
            notes.append(
                Note(
                    "OPAQUE_CALL",
                    msg(f"{stype} ile çalıştırılan kodun etkilediği satır sayısı ve süresi tahmin edilmedi.", f"The row counts and duration of the code run by {stype} were not estimated."),
                    Severity.WARNING,
                )
            )
        return stype, category, None, notes

    # Fallback: classify by name, and say clearly that it was not analyzed in depth.
    words = _camel_to_words(node_type.removesuffix("Stmt"))
    category = (
        StatementCategory.DDL
        if words.split(" ")[0] in {"CREATE", "ALTER", "DROP", "COMMENT", "GRANT"}
        else StatementCategory.OTHER
    )
    notes.append(
        Note(
            "UNCLASSIFIED_STATEMENT",
            msg(f"'{node_type}' ifade türü bu sürümde ayrıntılı analiz edilmiyor.", f"Statement type '{node_type}' is not analyzed in detail in this version."),
            Severity.WARNING,
        )
    )
    options = _catalog_options(stmt)
    ddl = None if options is None else DdlInfo(operation=words, object_type=options.pop("object_type", None), options=options)
    return words, category, ddl, notes


def _temporary(rel: ast.RangeVar, on_commit: Any = None) -> dict[str, Any]:
    """{"temporary": ...} for a relation that only this session has, with what COMMIT does to it."""
    if rel.relpersistence != "t" and rel.schemaname != "pg_temp":
        return {}
    dropped = getattr(on_commit, "name", None) == "ONCOMMIT_DROP" or on_commit == 3
    return {"temporary": "ON COMMIT DROP" if dropped else "YES"}


def _sequence_owner(stmt: Any) -> dict[str, Any]:
    """OWNED BY table.column of CREATE / ALTER SEQUENCE; OWNED BY NONE names no table."""
    for opt in stmt.options or ():
        if getattr(opt, "defname", None) == "owned_by" and isinstance(opt.arg, (list, tuple)) and len(opt.arg) > 1:
            return {"owned_by": _name_list_to_table(opt.arg[:-1]).qualified}
    return {}


def _sql_body_tables(stmt: ast.CreateFunctionStmt) -> tuple[list[str], list[str]]:
    """The tables an SQL-language function body names, read and written: CREATE FUNCTION checks the body and locks them
    (check_function_bodies, on by default). Bodies in other languages are not looked into."""
    if stmt.sql_body is not None:
        collector = _Collector()
        collector.visit(stmt.sql_body)
        reads, writes = collector.read, collector.written
    else:
        options = {o.defname: o.arg for o in stmt.options or () if isinstance(o, ast.DefElem)}
        language, body = options.get("language"), options.get("as")
        if not isinstance(language, ast.String) or language.sval.lower() != "sql" or not body:
            return [], []
        parsed = parse("".join(b.sval for b in body if isinstance(b, ast.String)))
        reads = [t for s in parsed.statements for t in s.tables_read]
        writes = [t for s in parsed.statements for t in s.tables_written]
    return list(dict.fromkeys(t.qualified for t in reads)), list(dict.fromkeys(t.qualified for t in writes))


def _catalog_options(stmt: ast.Node) -> dict[str, Any] | None:
    """What the lock analysis needs from statements that are otherwise only classified by name."""
    if isinstance(stmt, (ast.CreatePolicyStmt, ast.AlterPolicyStmt)):
        return {"on_table": [_range_var(stmt.table).qualified]}
    if isinstance(stmt, ast.RuleStmt):
        return {"on_table": [_range_var(stmt.relation).qualified]}
    if isinstance(stmt, ast.CreateStatsStmt):
        return {"on_table": [_range_var(r).qualified for r in stmt.relations or () if isinstance(r, ast.RangeVar)]}
    if isinstance(stmt, ast.AlterObjectDependsStmt):
        on = [_range_var(stmt.relation).qualified] if stmt.relation is not None else []
        return {"object_type": _object_type(stmt.objectType), "on_table": on}
    if isinstance(stmt, (ast.AlterOwnerStmt, ast.AlterObjectSchemaStmt)):
        return {"object_type": _object_type(stmt.objectType)}
    if isinstance(stmt, ast.AlterDomainStmt):
        return {"object_type": "DOMAIN", "name": _names(stmt.typeName), "action": _char(stmt.subtype),
                "not_valid": bool(getattr(stmt.def_, "skip_validation", False)),
                "default": _deparse(stmt.def_) if _char(stmt.subtype) == "T" and stmt.def_ is not None else None}
    if isinstance(stmt, ast.AlterPublicationStmt):
        return {"object_type": "PUBLICATION", "name": stmt.pubname,
                "replaces": bool(stmt.pubobjects) and _enum_name(stmt.action) == "AP_SetObjects"}
    return None


def _char(value: Any) -> str:
    """A C ``char`` field: pglast gives a one-letter string, or its code."""
    return chr(value) if isinstance(value, int) else str(value or "")


def _analyze_statement(stmt: ast.Node, index: int, text: str, line: int) -> ParsedStatement:
    stype, category, ddl, notes = _describe(stmt)

    collector = _Collector()
    collector.visit(stmt)

    where_expr = None
    has_where: bool | None = None
    if isinstance(stmt, (ast.SelectStmt, ast.UpdateStmt, ast.DeleteStmt)):
        where_expr = stmt.whereClause
        has_where = where_expr is not None
    elif isinstance(stmt, ast.MergeStmt):
        where_expr = stmt.joinCondition
        has_where = True

    if isinstance(stmt, (ast.UpdateStmt, ast.DeleteStmt)) and not has_where:
        notes.append(
            Note(
                "NO_WHERE_CLAUSE",
                msg(f"{stype} ifadesinde WHERE koşulu yok: tablodaki tüm satırlar etkilenir.", f"The {stype} statement has no WHERE clause: every row of the table is affected."),
                Severity.WARNING,
            )
        )
    modifications = [_modification(n, nested=n is not stmt) for n in collector.modifying]
    if isinstance(stmt, ast.TruncateStmt):
        modifications = [
            Modification(_range_var(rv), "TRUNCATE", ["TRUNCATE"],
                         cascade=_enum_name(stmt.behavior) == "DROP_CASCADE")
            for rv in stmt.relations or ()
        ]

    nested = [n for n in collector.modifying if n is not stmt]
    if nested:
        kinds = []
        for n in nested:
            kind = _SIMPLE_TYPES[type(n).__name__][0]
            label = f"{kind} {_range_var(n.relation).qualified}"
            if label not in kinds:
                kinds.append(label)
            if isinstance(n, (ast.UpdateStmt, ast.DeleteStmt)) and n.whereClause is None:
                notes.append(
                    Note(
                        "NO_WHERE_CLAUSE",
                        msg(f"İç içe {kind} ({_range_var(n.relation).qualified}) WHERE koşulu "
                        "içermiyor: tablodaki tüm satırlar etkilenir.", f"The nested {kind} ({_range_var(n.relation).qualified}) has no WHERE clause: "
"every row of the table is affected."),
                        Severity.WARNING,
                    )
                )
        if category is StatementCategory.QUERY:
            category = StatementCategory.DML
        notes.append(
            Note(
                "DATA_MODIFYING_CTE",
                msg("İfade, WITH içinde ek yazma işlemleri içeriyor: ", "The statement contains additional writes inside WITH: ") + ", ".join(kinds) + ".",
                Severity.WARNING,
            )
        )
    if isinstance(stmt, ast.TruncateStmt):
        notes.append(
            Note("TRUNCATE_ALL_ROWS", msg("TRUNCATE tablodaki tüm satırları siler.", "TRUNCATE deletes every row of the table."), Severity.WARNING)
        )
    if collector.has_params:
        notes.append(
            Note(
                "PARAMETERS_PRESENT",
                msg("Sorguda parametre ($1, $2, ...) var; değerler bilinmediği için seçicilik "
                "tahminleri genel varsayımlara dayanacak.", "The query has parameters ($1, $2, ...); their values are unknown, so selectivity "
"estimates rest on generic assumptions."),
            )
        )
    opaque = [
        f for f in collector.functions
        if not f.startswith("pg_catalog.") and f.lower() not in PURE_BUILTINS
    ]
    if opaque:
        notes.append(
            Note(
                "FUNCTION_BODIES_NOT_ANALYZED",
                msg("Çağrılan fonksiyonların (", "The row counts and duration of the called functions (") + ", ".join(opaque) + msg(") etkilediği satır "
                "sayısı ve süresi tahmin edilmedi; okunabilen kilitleri listelenir.", ") were not estimated; "
                    "the locks that can be read from them are listed."),
                Severity.WARNING,
            )
        )

    return ParsedStatement(
        index=index,
        sql=text,
        line=line,
        statement_type=stype,
        category=category,
        node_type=type(stmt).__name__,
        tables_read=collector.read,
        tables_written=collector.written,
        where=_conditions(where_expr),
        has_where=has_where,
        row_locking=collector.row_locking,
        modifications=modifications,
        functions_called=collector.functions,
        ctes=collector.ctes,
        ddl=ddl,
        notes=notes,
    )


def parser_postgres_version() -> str:
    major, minor = get_postgresql_version()
    return f"{major}.{minor}"


def parse(sql: str) -> ParseResult:
    """Parse a SQL script (one or more statements) into :class:`ParseResult`."""
    version = parser_postgres_version()
    try:
        raw_stmts = parse_sql(sql)
    except ParseError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        location = exc.args[1] if len(exc.args) > 1 and isinstance(exc.args[1], int) else None
        line = col = None
        if location is not None:
            line, col = _line_col(sql, location)
        return ParseResult(
            errors=[ParseErrorInfo(message=msg(f"Sözdizimi hatası: {message}", f"Syntax error: {message}"), line=line, column=col)],
            parser_postgres_version=version,
        )

    statements: list[ParsedStatement] = []
    prev_end = 0
    for i, raw in enumerate(raw_stmts or (), start=1):
        # pglast reports stmt_location / stmt_len in characters; len 0 = until end.
        # The PostgreSQL 18 parser starts a statement at its first token, so comments
        # before it are between the previous statement's end and this location.
        start = raw.stmt_location or 0
        end = start + raw.stmt_len if raw.stmt_len else len(sql)
        begin = _skip_leading_trivia(sql, start)
        text = sql[start:end].strip()
        preamble = sql[prev_end:start].lstrip(";").strip()
        line, _ = _line_col(sql, begin)
        stmt = _analyze_statement(raw.stmt, i, text, line)
        statements.append(dataclasses.replace(stmt, leading_comments=preamble))
        prev_end = end
    return ParseResult(statements=statements, parser_postgres_version=version)
