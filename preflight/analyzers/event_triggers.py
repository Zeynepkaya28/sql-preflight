"""Event triggers: which of them a statement fires, and what their functions do.

A command fires ddl_command_start and ddl_command_end under its command tag, sql_drop when it drops something and
table_rewrite when ALTER TABLE or ALTER TYPE rewrites a table. Commands on what all databases share (roles, databases,
tablespaces) and on event triggers fire none, nor do TRUNCATE, VACUUM, ANALYZE, CLUSTER and LOCK
(https://www.postgresql.org/docs/18/event-trigger-definition.html; every tag here was compared with TG_TAG on
PostgreSQL 18, tests/test_event_triggers.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pglast import ast, enums, parse_sql

from preflight.analyzers import functions
from preflight.analyzers.lock_catalog import Work
from preflight.metadata.models import EventTrigger

if TYPE_CHECKING:
    from preflight.analyzers.resolver import Resolver
    from preflight.parser.models import ParsedStatement

_SHARED = {"DATABASE", "ROLE", "TABLESPACE", "PARAMETER_ACL", "EVENT_TRIGGER"}
# names of ObjectType that differ from the words of the command tag (src/backend/tcop/utility.c, CreateCommandTag)
_WORDS = {
    "TABCONSTRAINT": "TABLE", "DOMCONSTRAINT": "DOMAIN", "ATTRIBUTE": "TYPE", "MATVIEW": "MATERIALIZED VIEW",
    "FDW": "FOREIGN DATA WRAPPER", "FOREIGN_SERVER": "SERVER", "OPCLASS": "OPERATOR CLASS", "OPFAMILY": "OPERATOR FAMILY",
    "STATISTIC_EXT": "STATISTICS", "TSCONFIGURATION": "TEXT SEARCH CONFIGURATION", "TSDICTIONARY": "TEXT SEARCH DICTIONARY",
    "TSPARSER": "TEXT SEARCH PARSER", "TSTEMPLATE": "TEXT SEARCH TEMPLATE",
}
_TAGS = {
    "AlterCollationStmt": "ALTER COLLATION", "AlterDefaultPrivilegesStmt": "ALTER DEFAULT PRIVILEGES", "AlterDomainStmt": "ALTER DOMAIN",
    "AlterEnumStmt": "ALTER TYPE", "AlterExtensionContentsStmt": "ALTER EXTENSION", "AlterExtensionStmt": "ALTER EXTENSION",
    "AlterFdwStmt": "ALTER FOREIGN DATA WRAPPER", "AlterForeignServerStmt": "ALTER SERVER", "AlterOpFamilyStmt": "ALTER OPERATOR FAMILY",
    "AlterOperatorStmt": "ALTER OPERATOR", "AlterPolicyStmt": "ALTER POLICY", "AlterPublicationStmt": "ALTER PUBLICATION",
    "AlterSeqStmt": "ALTER SEQUENCE", "AlterStatsStmt": "ALTER STATISTICS", "AlterSubscriptionStmt": "ALTER SUBSCRIPTION",
    "AlterTSConfigurationStmt": "ALTER TEXT SEARCH CONFIGURATION", "AlterTSDictionaryStmt": "ALTER TEXT SEARCH DICTIONARY",
    "AlterTypeStmt": "ALTER TYPE", "AlterUserMappingStmt": "ALTER USER MAPPING", "CompositeTypeStmt": "CREATE TYPE",
    "CreateAmStmt": "CREATE ACCESS METHOD", "CreateCastStmt": "CREATE CAST", "CreateConversionStmt": "CREATE CONVERSION",
    "CreateDomainStmt": "CREATE DOMAIN", "CreateEnumStmt": "CREATE TYPE", "CreateExtensionStmt": "CREATE EXTENSION",
    "CreateFdwStmt": "CREATE FOREIGN DATA WRAPPER", "CreateForeignServerStmt": "CREATE SERVER", "CreateForeignTableStmt": "CREATE FOREIGN TABLE",
    "CreateOpClassStmt": "CREATE OPERATOR CLASS", "CreateOpFamilyStmt": "CREATE OPERATOR FAMILY", "CreatePLangStmt": "CREATE LANGUAGE",
    "CreatePolicyStmt": "CREATE POLICY", "CreatePublicationStmt": "CREATE PUBLICATION", "CreateRangeStmt": "CREATE TYPE",
    "CreateSchemaStmt": "CREATE SCHEMA", "CreateSeqStmt": "CREATE SEQUENCE", "CreateStatsStmt": "CREATE STATISTICS",
    "CreateStmt": "CREATE TABLE", "CreateSubscriptionStmt": "CREATE SUBSCRIPTION", "CreateTransformStmt": "CREATE TRANSFORM",
    "CreateTrigStmt": "CREATE TRIGGER", "CreateUserMappingStmt": "CREATE USER MAPPING", "DropOwnedStmt": "DROP OWNED",
    "DropSubscriptionStmt": "DROP SUBSCRIPTION", "DropUserMappingStmt": "DROP USER MAPPING", "ImportForeignSchemaStmt": "IMPORT FOREIGN SCHEMA",
    "IndexStmt": "CREATE INDEX", "RefreshMatViewStmt": "REFRESH MATERIALIZED VIEW", "ReindexStmt": "REINDEX", "RuleStmt": "CREATE RULE",
    "ViewStmt": "CREATE VIEW", "AlterTableMoveAllStmt": "ALTER TABLE",
}
# which attribute says what kind of object the statement is about
_ON = {"AlterTableStmt": ("ALTER", "objtype"), "AlterObjectSchemaStmt": ("ALTER", "objectType"), "AlterOwnerStmt": ("ALTER", "objectType"),
       "AlterObjectDependsStmt": ("ALTER", "objectType"), "AlterFunctionStmt": ("ALTER", "objtype"), "RenameStmt": ("ALTER", "renameType"),
       "DropStmt": ("DROP", "removeType"), "DefineStmt": ("CREATE", "kind")}


def _kind(value: int) -> str:
    return enums.ObjectType(value).name.removeprefix("OBJECT_")


def command_tags(node: ast.Node) -> set[str]:
    """The tags under which the statement fires event triggers; empty when it fires none."""
    name = type(node).__name__
    if name in _ON:
        verb, attribute = _ON[name]
        kind = _kind(getattr(node, attribute))
        if name == "RenameStmt" and kind == "COLUMN":
            kind = _kind(node.relationType)
        return set() if kind in _SHARED else {f"{verb} {_WORDS.get(kind, kind.replace('_', ' '))}"}
    if isinstance(node, (ast.CommentStmt, ast.SecLabelStmt)):
        return set() if _kind(node.objtype) in _SHARED else {"COMMENT" if isinstance(node, ast.CommentStmt) else "SECURITY LABEL"}
    if isinstance(node, ast.GrantStmt):
        return set() if _kind(node.objtype) in _SHARED else {"GRANT" if node.is_grant else "REVOKE"}
    if isinstance(node, ast.CreateFunctionStmt):
        return {"CREATE PROCEDURE" if node.is_procedure else "CREATE FUNCTION"}
    if isinstance(node, ast.CreateTableAsStmt):
        return {"CREATE MATERIALIZED VIEW" if _kind(node.objtype) == "MATVIEW" else "CREATE TABLE AS"}
    if isinstance(node, ast.SelectStmt):
        return {"SELECT INTO"} if node.intoClause is not None else set()
    if isinstance(node, ast.RefreshMatViewStmt) and node.concurrent:    # it works with a temporary table
        return {"REFRESH MATERIALIZED VIEW", "CREATE TABLE", "ALTER TABLE", "DROP TABLE"}
    return {_TAGS[name]} if name in _TAGS else set()


def may_drop(node: ast.Node) -> bool:
    """Whether the statement may fire sql_drop."""
    if isinstance(node, ast.AlterTableStmt):
        return any(enums.AlterTableType(c.subtype).name.startswith("AT_Drop") or c.subtype in _DROPS for c in node.cmds)
    if isinstance(node, ast.AlterDomainStmt):
        return node.subtype not in _DOMAIN_KEEPS
    return isinstance(node, (ast.DropStmt, ast.DropOwnedStmt, ast.AlterExtensionStmt)) or (
        isinstance(node, ast.RefreshMatViewStmt) and node.concurrent)


_DROPS = {enums.AlterTableType.AT_AlterColumnType, enums.AlterTableType.AT_DetachPartition, enums.AlterTableType.AT_AttachPartition,
          enums.AlterTableType.AT_SetExpression, enums.AlterTableType.AT_ColumnDefault, enums.AlterTableType.AT_AlterConstraint}
_DOMAIN_KEEPS = {"T", "C", "V", "O"}


def fired_by(stmt: "ParsedStatement", work: Work, resolver: "Resolver") -> list[EventTrigger]:
    """The event triggers whose function the statement runs."""
    triggers = [t for t in resolver.objects.event_triggers.values() if t.enabled in {"O", "A"}]
    if not triggers:
        return []
    node = parse_sql(stmt.sql)[0].stmt
    tags = command_tags(node)
    events = {"ddl_command_start", "ddl_command_end"} if tags else set()
    if tags and may_drop(node):
        events.add("sql_drop")
    if isinstance(node, ast.AlterTableStmt) and work in {Work.REWRITE, Work.UNKNOWN}:
        events.add("table_rewrite")
    return [t for t in triggers if t.event in events and (t.tags is None or tags & {tag.upper() for tag in t.tags})]


def effects(trigger: EventTrigger, resolver: "Resolver") -> functions.Effects | None:
    """What its function does; None when it belongs to an extension or is written in C, which are not looked into."""
    scripted = resolver.objects.bodies.get(trigger.function)
    if scripted is not None:
        return functions.follow_body(trigger.function, *scripted, resolver.objects.function_paths.get(trigger.function), resolver)
    if trigger.extension is not None or trigger.function_language in {"c", "internal"}:
        return None
    if trigger.function_definition is None:
        return functions.Effects(unknown=(trigger.function,))
    return functions.follow_body(trigger.function, *functions.source_of(trigger.function_definition),
                                 functions.own_search_path(trigger.function_definition), resolver)


def created(node: ast.CreateEventTrigStmt, resolver: "Resolver") -> EventTrigger:
    name = ".".join(p.sval for p in node.funcname)
    known = {f"{f.schema}.{f.name}": f for f in resolver.functions_by_name.get(node.funcname[-1].sval, ())}
    if len(node.funcname) == 1:
        schema = resolver.schema_of(name, lambda q: q in known or q in resolver.objects.bodies)
        name = f"{schema}.{name}" if schema else name
    tags = [t.sval for d in node.whenclause or () if d.defname == "tag" for t in d.arg]
    found = known.get(name)
    return EventTrigger(node.trigname, node.eventname, tags or None, "O", name,
                        functions.source_of(found.definition)[0] if found else "?", found.definition if found else None)


__all__ = ["command_tags", "created", "effects", "fired_by", "may_drop"]
