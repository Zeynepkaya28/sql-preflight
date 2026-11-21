"""Parser tests (no database needed)."""

from __future__ import annotations

import pytest

from preflight.common import Severity
from preflight.parser import StatementCategory, parse


def one(sql: str):
    result = parse(sql)
    assert result.ok, result.errors
    assert len(result.statements) == 1
    return result.statements[0]


def names(refs) -> list[str]:
    return [r.qualified for r in refs]


def codes(stmt) -> set[str]:
    return {n.code for n in stmt.notes}


def test_parser_uses_postgres_18_grammar():
    assert parse("SELECT 1").parser_postgres_version.startswith("18.")


# --------------------------------------------------------------------------- DML


def test_select_with_join_and_subquery():
    s = one(
        "SELECT o.id FROM shop.orders o JOIN users u ON u.id = o.user_id "
        "WHERE o.total > 100 AND u.id IN (SELECT user_id FROM vip)"
    )
    assert s.statement_type == "SELECT"
    assert s.category is StatementCategory.QUERY
    assert names(s.tables_read) == ["shop.orders", "users", "vip"]
    assert s.tables_written == []
    assert [c.expression for c in s.where] == ["o.total > 100", "u.id IN (SELECT user_id FROM vip)"]
    assert s.where[0].columns == ["o.total"]
    assert s.where[1].columns == ["u.id"]  # subquery columns are not attributed to the outer query


def test_update_from_reads_and_writes():
    s = one("UPDATE accounts a SET balance = 0 FROM users u WHERE a.user_id = u.id AND u.status = 'x'")
    assert s.statement_type == "UPDATE"
    assert s.category is StatementCategory.DML
    assert names(s.tables_written) == ["accounts"]
    assert names(s.tables_read) == ["users"]
    assert s.has_where is True
    assert len(s.where) == 2


@pytest.mark.parametrize("sql", ["DELETE FROM sessions", "UPDATE t SET a = 1"])
def test_missing_where_is_flagged(sql):
    s = one(sql)
    assert s.has_where is False
    note = next(n for n in s.notes if n.code == "NO_WHERE_CLAUSE")
    assert note.severity is Severity.WARNING


def test_or_condition_is_kept_as_single_conjunct():
    s = one("DELETE FROM t WHERE a = 1 OR b = 2")
    assert [c.expression for c in s.where] == ["a = 1 OR b = 2"]
    assert s.where[0].columns == ["a", "b"]


def test_insert_select():
    s = one("INSERT INTO archive.orders (id) SELECT id FROM public.orders WHERE created_at < now()")
    assert names(s.tables_written) == ["archive.orders"]
    assert names(s.tables_read) == ["public.orders"]


def test_insert_on_conflict():
    s = one("INSERT INTO t (id, v) VALUES (1, 2) ON CONFLICT (id) DO UPDATE SET v = EXCLUDED.v")
    assert names(s.tables_written) == ["t"]
    assert s.tables_read == []


def test_merge():
    s = one(
        "MERGE INTO stock s USING incoming i ON s.sku = i.sku "
        "WHEN MATCHED THEN UPDATE SET qty = s.qty + i.qty "
        "WHEN NOT MATCHED THEN INSERT (sku, qty) VALUES (i.sku, i.qty)"
    )
    assert s.statement_type == "MERGE"
    assert names(s.tables_written) == ["stock"]
    assert names(s.tables_read) == ["incoming"]
    assert [c.expression for c in s.where] == ["s.sku = i.sku"]


def test_data_modifying_cte_is_reported():
    s = one(
        "WITH moved AS (DELETE FROM public.orders WHERE created_at < now() RETURNING *) "
        "INSERT INTO archive.orders SELECT * FROM moved"
    )
    assert s.statement_type == "INSERT"
    assert names(s.tables_written) == ["public.orders", "archive.orders"]
    assert s.tables_read == []  # the CTE name 'moved' is not a table
    assert s.ctes == ["moved"]
    assert "DATA_MODIFYING_CTE" in codes(s)


def test_select_with_modifying_cte_becomes_dml_and_flags_missing_where():
    s = one("WITH d AS (DELETE FROM logs RETURNING id) SELECT count(*) FROM d")
    assert s.category is StatementCategory.DML
    assert names(s.tables_written) == ["logs"]
    assert {"DATA_MODIFYING_CTE", "NO_WHERE_CLAUSE"} <= codes(s)


def test_cte_name_shadowing_only_for_unqualified_refs():
    s = one("WITH orders AS (SELECT 1 AS id) SELECT * FROM orders, shop.orders")
    assert names(s.tables_read) == ["shop.orders"]


def test_row_locking_clause():
    s = one("SELECT * FROM jobs WHERE state = 'new' FOR UPDATE SKIP LOCKED")
    assert s.row_locking == ["FOR UPDATE SKIP LOCKED"]
    s = one("SELECT * FROM jobs FOR NO KEY UPDATE NOWAIT")
    assert s.row_locking == ["FOR NO KEY UPDATE NOWAIT"]


def test_select_into_writes():
    s = one("SELECT * INTO backup_users FROM users")
    assert s.statement_type == "SELECT INTO"
    assert names(s.tables_written) == ["backup_users"]
    assert names(s.tables_read) == ["users"]


def test_parameters_noted():
    s = one("SELECT * FROM t WHERE id = $1")
    assert "PARAMETERS_PRESENT" in codes(s)


def test_user_functions_are_flagged_builtins_are_not():
    s = one("SELECT lower(name), now(), count(*) FROM t GROUP BY 1")
    assert "FUNCTION_BODIES_NOT_ANALYZED" not in codes(s)
    s = one("SELECT billing.recalc(id) FROM t")
    assert "FUNCTION_BODIES_NOT_ANALYZED" in codes(s)
    assert s.functions_called == ["billing.recalc"]


def test_only_flag():
    s = one("DELETE FROM ONLY parent_tbl WHERE id = 1")
    assert s.tables_written[0].only is True


# --------------------------------------------------------------------------- DDL


def test_alter_table_subcommands():
    s = one(
        "ALTER TABLE shop.orders "
        "ADD COLUMN note text NOT NULL DEFAULT 'x', "
        "ALTER COLUMN total TYPE numeric(14,2) USING total::numeric, "
        "ALTER COLUMN status SET NOT NULL, "
        "ALTER COLUMN status SET DEFAULT 'open', "
        "ADD CONSTRAINT fk_u FOREIGN KEY (user_id) REFERENCES shop.users(id) ON DELETE CASCADE NOT VALID, "
        "DROP COLUMN legacy CASCADE"
    )
    assert s.statement_type == "ALTER TABLE"
    assert s.category is StatementCategory.DDL
    assert names(s.tables_written) == ["shop.orders"]
    assert names(s.tables_read) == ["shop.users"]  # FK target
    subs = s.ddl.subcommands
    assert [x.action for x in subs] == [
        "ADD COLUMN",
        "ALTER COLUMN TYPE",
        "SET NOT NULL",
        "ALTER COLUMN SET DEFAULT",
        "ADD CONSTRAINT",
        "DROP COLUMN",
    ]
    add = subs[0]
    assert add.target == "note"
    assert add.details["type"] == "text"
    assert add.details["not_null"] is True
    assert add.details["default"] == "'x'"
    assert subs[1].details["type"] == "numeric(14, 2)"
    assert "using" in subs[1].details
    fk = subs[4]
    assert fk.target == "fk_u"
    assert fk.details["constraint_type"] == "FOREIGN"
    assert fk.details["not_valid"] is True
    assert fk.details["references"] == "shop.users"
    assert fk.details["on_delete"] == "CASCADE"
    assert subs[5].details["cascade"] is True


def test_add_virtual_generated_column_pg18():
    s = one("ALTER TABLE t ADD COLUMN total_x2 numeric GENERATED ALWAYS AS (total * 2)")
    d = s.ddl.subcommands[0].details
    assert d["generated_kind"] == "VIRTUAL"
    s = one("ALTER TABLE t ADD COLUMN total_x2 numeric GENERATED ALWAYS AS (total * 2) STORED")
    assert s.ddl.subcommands[0].details["generated_kind"] == "STORED"


def test_create_index_concurrently():
    s = one("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix ON shop.users (lower(email)) WHERE deleted IS NULL")
    assert s.statement_type == "CREATE UNIQUE INDEX"
    assert s.ddl.operation == "CREATE INDEX"
    assert s.ddl.object_name == "ix"
    assert s.ddl.target_table.qualified == "shop.users"
    assert s.ddl.options["concurrent"] is True
    assert s.ddl.options["columns"] == ["lower(email)"]
    assert s.ddl.options["partial_predicate"] == "deleted IS NULL"


def test_drop_table_and_index():
    s = one("DROP TABLE IF EXISTS a, s.b CASCADE")
    assert s.statement_type == "DROP TABLE"
    assert names(s.tables_written) == ["a", "s.b"]
    assert s.ddl.options["cascade"] is True
    s = one("DROP INDEX CONCURRENTLY ix")
    assert s.statement_type == "DROP INDEX"
    assert s.tables_written == []
    assert "TABLE_UNRESOLVED" in codes(s)
    assert s.ddl.options["concurrent"] is True


def test_alter_index_is_not_a_table_write():
    s = one("ALTER INDEX ix SET TABLESPACE fast")
    assert s.statement_type == "ALTER INDEX"
    assert s.tables_written == []
    assert s.ddl.subcommands[0].action == "SET TABLESPACE"


def test_create_table_partition_of():
    s = one("CREATE TABLE m_2026 PARTITION OF measurements FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')")
    assert names(s.tables_written) == ["m_2026", "measurements"]
    assert s.ddl.options["partition_of"] == ["measurements"]


def test_rename_and_truncate():
    s = one("ALTER TABLE users RENAME COLUMN mail TO email")
    assert s.statement_type == "ALTER TABLE RENAME"
    assert names(s.tables_written) == ["users"]
    s = one("TRUNCATE a, b RESTART IDENTITY")
    assert names(s.tables_written) == ["a", "b"]
    assert "TRUNCATE_ALL_ROWS" in codes(s)


def test_lock_table_mode():
    s = one("LOCK TABLE orders IN SHARE ROW EXCLUSIVE MODE NOWAIT")
    assert s.ddl.options == {"mode": "SHARE ROW EXCLUSIVE", "nowait": True}


def test_vacuum_vs_analyze():
    s = one("VACUUM (FULL) shop.orders")
    assert s.statement_type == "VACUUM"
    assert names(s.tables_written) == ["shop.orders"]
    s = one("ANALYZE shop.orders")
    assert s.statement_type == "ANALYZE"
    assert names(s.tables_read) == ["shop.orders"]


# --------------------------------------------------------------------------- opaque code


def test_do_block_is_not_silently_safe():
    s = one("DO $$ BEGIN EXECUTE 'DROP TABLE x'; END $$")
    assert s.statement_type == "DO"
    note = next(n for n in s.notes if n.code == "DYNAMIC_CODE")
    assert note.severity is Severity.WARNING


def test_explain_analyze_warns():
    s = one("EXPLAIN (ANALYZE, BUFFERS) DELETE FROM t WHERE id = 1")
    assert s.statement_type == "EXPLAIN ANALYZE"
    assert "EXPLAIN_ANALYZE_EXECUTES" in codes(s)
    assert names(s.tables_written) == ["t"]
    s = one("EXPLAIN SELECT 1")
    assert "EXPLAIN_ANALYZE_EXECUTES" not in codes(s)


def test_unclassified_statement_is_reported():
    s = one("CREATE PUBLICATION p FOR ALL TABLES")
    assert "UNCLASSIFIED_STATEMENT" in codes(s)


# --------------------------------------------------------------------------- script handling


def test_multi_statement_positions_with_comments_and_unicode():
    sql = "-- başlık\nSELECT 'ğüşiöç';\n\n/* açıklama */\nUPDATE t SET a = 'ş' WHERE id = 1;\nBEGIN; COMMIT;"
    result = parse(sql)
    assert [s.statement_type for s in result.statements] == ["SELECT", "UPDATE", "BEGIN", "COMMIT"]
    assert [s.line for s in result.statements] == [2, 5, 6, 6]
    assert result.statements[1].sql.endswith("WHERE id = 1")
    assert result.statements[2].category is StatementCategory.TRANSACTION


def test_syntax_error_location():
    result = parse("SELECT 'ğü';\nSELEC x")
    assert not result.ok
    err = result.errors[0]
    assert (err.line, err.column) == (2, 1)
    assert "SELEC" in err.message


def test_empty_input():
    result = parse("  -- sadece yorum\n")
    assert result.ok
    assert result.statements == []
