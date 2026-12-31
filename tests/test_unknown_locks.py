"""Statements that change catalogs, and statements whose locks cannot be known: the locks against pg_locks on
PostgreSQL 18, what the gate says, and the rewrites of SET EXPRESSION and of columns with a domain type."""

import dataclasses
import json

import psycopg
import pytest
from typer.testing import CliRunner

from preflight import i18n
from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import LockMode
from preflight.cli import EXIT_INPUT_ERROR, EXIT_RISK, app
from preflight.gate import check_gate
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS ul CASCADE; DROP SCHEMA IF EXISTS ul_side CASCADE; DROP SCHEMA IF EXISTS ul_empty CASCADE;
DROP PUBLICATION IF EXISTS ul_pub; DROP ROLE IF EXISTS ul_role; DROP ROLE IF EXISTS ul_role2;
CREATE SCHEMA ul; CREATE SCHEMA ul_side; CREATE SCHEMA ul_empty; CREATE ROLE ul_role; SET search_path = ul;
CREATE DOMAIN d_check AS int CHECK (VALUE > 0); CREATE DOMAIN d_free AS int; CREATE DOMAIN d_const AS int DEFAULT 7;
CREATE DOMAIN d_nn AS int NOT NULL DEFAULT 1; CREATE DOMAIN d_vol AS int DEFAULT (random() * 10)::int;
CREATE DOMAIN d_nested AS d_check; CREATE DOMAIN d_used AS int; CREATE DOMAIN d_alone AS int;
CREATE TYPE en AS ENUM ('a'); CREATE TYPE en_alone AS ENUM ('a');
CREATE TABLE t (id int PRIMARY KEY, b int, gen int GENERATED ALWAYS AS (id * 2) STORED, e en, u d_used);
INSERT INTO t (id, b) SELECT g, g FROM generate_series(1, 3000) g;
CREATE INDEX t_b ON t (b); CREATE INDEX t_ex ON t ((b + 1)); CREATE INDEX t_gin ON t USING gin ((ARRAY[b]));
CREATE TABLE virt (id int, v int GENERATED ALWAYS AS (id * 2) VIRTUAL); INSERT INTO virt SELECT generate_series(1, 3000);
CREATE TABLE o (a int); CREATE TABLE lg (x int); CREATE TABLE in_ul (x int REFERENCES t);
CREATE TABLE p (a int); CREATE TABLE c1 () INHERITS (p);
CREATE TABLE q (a int, b int) PARTITION BY RANGE (a); CREATE TABLE q1 PARTITION OF q FOR VALUES FROM (0) TO (9);
CREATE INDEX q_i ON ONLY q (a); CREATE INDEX q1_i ON q1 (a);
CREATE FUNCTION tf() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END';
CREATE FUNCTION f1(int) RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT 1';
CREATE FUNCTION writes() RETURNS void LANGUAGE sql AS 'UPDATE ul.t SET b = 1 WHERE false';
CREATE FUNCTION evt() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN END'; CREATE PROCEDURE pr() LANGUAGE sql AS 'SELECT 1';
CREATE PROCEDURE dyn() LANGUAGE plpgsql AS 'DECLARE s text := ''SELECT 1''; BEGIN EXECUTE s; END';
CREATE FUNCTION dynf() RETURNS int LANGUAGE plpgsql AS 'DECLARE s text := ''SELECT 1''; BEGIN EXECUTE s; RETURN 1; END';
CREATE TRIGGER tg BEFORE INSERT ON t FOR EACH ROW EXECUTE FUNCTION tf();
CREATE TRIGGER qt AFTER INSERT ON q FOR EACH ROW EXECUTE FUNCTION tf();
CREATE RULE ru AS ON DELETE TO t WHERE false DO ALSO NOTHING; CREATE POLICY po ON t;
CREATE STATISTICS st ON id, b FROM t;
CREATE VIEW v AS SELECT id, b FROM t; CREATE MATERIALIZED VIEW mv AS SELECT b FROM t; CREATE INDEX mv_i ON mv (b);
CREATE MATERIALIZED VIEW mv_alone AS SELECT b FROM t; CREATE INDEX mv_alone_i ON mv_alone (b);
CREATE VIEW vv AS SELECT v.id, o.a FROM v JOIN o ON o.a = v.id JOIN p ON p.a = v.id; CREATE VIEW vm AS SELECT b FROM mv;
CREATE SEQUENCE sq; CREATE PUBLICATION ul_pub FOR TABLE t;
CREATE TABLE ul_side.s1 (x int PRIMARY KEY); CREATE VIEW ul_side.sv AS SELECT 1 AS one; CREATE SEQUENCE ul_side.ss;
CREATE TABLE refs_side (x int CONSTRAINT refs_side_fk REFERENCES ul_side.s1);
ANALYZE;
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield admin_dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP PUBLICATION ul_pub; DROP SCHEMA ul, ul_side, ul_empty CASCADE; DROP ROLE ul_role")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["ul", "ul_side", "ul_empty"], measure_throughput=False)


@pytest.fixture
def english():
    i18n.set_language("en")
    yield
    i18n.set_language("tr")


def _one(sql, snap):
    return analyze_script(sql + ";", snap, search_path=["ul"]).statements[-1]


def _real(dsn, sql):
    """(strongest lock per relation, relations whose files changed) on PostgreSQL 18."""
    relations = "SELECT c.oid, n.nspname || '.' || c.relname, c.relkind, c.relfilenode FROM pg_class c " \
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname LIKE 'ul%'"
    with psycopg.connect(dsn) as conn:
        conn.execute("SET search_path = ul")
        before = {r[0]: r[1:] for r in conn.execute(relations)}
        conn.execute(sql)
        locks = {}
        for oid, mode in conn.execute("SELECT relation, mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation IS NOT NULL"):
            level = next(m for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
            if oid in before:
                name, kind, _ = before[oid]
                locks[name] = (max(level, locks.get(name, (level,))[0]), kind)
        rewritten = {before[r[0]][0] for r in conn.execute(relations) if r[0] in before and before[r[0]][2] != r[3]}
        conn.rollback()
    return locks, rewritten


KNOWN = [
    # triggers, rules, policies, statistics
    "DROP TRIGGER tg ON t", "DROP TRIGGER IF EXISTS tg ON ul.t CASCADE", "DROP TRIGGER qt ON q", "ALTER TRIGGER tg ON t RENAME TO x",
    "ALTER TRIGGER qt ON q RENAME TO x", "ALTER TRIGGER tg ON t DEPENDS ON EXTENSION plpgsql",
    "CREATE TRIGGER x AFTER INSERT ON q FOR EACH ROW EXECUTE FUNCTION tf()", "CREATE TRIGGER x AFTER INSERT ON q EXECUTE FUNCTION tf()",
    "CREATE RULE x AS ON DELETE TO t WHERE false DO ALSO NOTHING", "CREATE RULE x AS ON DELETE TO t DO ALSO INSERT INTO lg SELECT a FROM o",
    "ALTER RULE ru ON t RENAME TO x", "DROP RULE ru ON t",
    "CREATE POLICY x ON t", "CREATE POLICY x ON t USING (id IN (SELECT a FROM o))", "ALTER POLICY po ON t USING (true)",
    "ALTER POLICY po ON t RENAME TO x", "DROP POLICY po ON t", "CREATE POLICY x ON q",
    "CREATE STATISTICS x ON id, b FROM t", "ALTER STATISTICS st SET STATISTICS 5", "DROP STATISTICS st",
    # indexes
    "ALTER INDEX t_b RENAME TO x", "ALTER TABLE t_b RENAME TO x", "ALTER INDEX o RENAME TO x", "ALTER INDEX t_b SET (fillfactor = 50)",
    "ALTER INDEX t_b RESET (fillfactor)", "ALTER INDEX t_b SET (deduplicate_items = off)", "ALTER INDEX t_gin SET (fastupdate = off)",
    "ALTER INDEX t_b SET TABLESPACE pg_default", "ALTER INDEX t_ex ALTER COLUMN 1 SET STATISTICS 5", "ALTER INDEX q_i ATTACH PARTITION q1_i",
    "ALTER INDEX t_b DEPENDS ON EXTENSION plpgsql", "REINDEX TABLE t", "REINDEX INDEX t_b", "REINDEX TABLE mv",
    # views and sequences
    "DROP VIEW vv", "CREATE OR REPLACE VIEW v AS SELECT id, b FROM t", "CREATE OR REPLACE VIEW nv AS SELECT id FROM t", "ALTER VIEW v RENAME TO x",
    "ALTER VIEW v OWNER TO ul_role", "ALTER VIEW v SET SCHEMA ul_side", "DROP MATERIALIZED VIEW mv_alone", "ALTER MATERIALIZED VIEW mv RENAME TO x",
    "CREATE SEQUENCE x", "CREATE SEQUENCE x OWNED BY t.id", "ALTER SEQUENCE sq RESTART", "ALTER SEQUENCE sq OWNED BY t.id",
    "ALTER SEQUENCE sq OWNED BY NONE", "ALTER SEQUENCE sq RENAME TO x", "ALTER SEQUENCE sq OWNER TO ul_role", "DROP SEQUENCE sq",
    # tables made from others
    "CREATE TABLE x (LIKE t)", "CREATE TABLE x (LIKE t INCLUDING ALL)", "CREATE TABLE x (LIKE t, r int REFERENCES t)", "CREATE TABLE x (LIKE o, r int REFERENCES t)",
    "CREATE TABLE x (LIKE o) INHERITS (p)",
    # publications
    "CREATE PUBLICATION x FOR TABLE t, o", "CREATE PUBLICATION x FOR TABLE p", "CREATE PUBLICATION x FOR TABLE ONLY p", "CREATE PUBLICATION x FOR TABLE q",
    "CREATE PUBLICATION x FOR ALL TABLES", "CREATE PUBLICATION x FOR TABLES IN SCHEMA ul", "ALTER PUBLICATION ul_pub ADD TABLE p",
    "ALTER PUBLICATION ul_pub DROP TABLE t", "ALTER PUBLICATION ul_pub SET TABLE o", "ALTER PUBLICATION ul_pub SET (publish = 'insert')",
    "ALTER PUBLICATION ul_pub RENAME TO x", "DROP PUBLICATION ul_pub",
    # functions, types, schemas, roles
    "CREATE FUNCTION x() RETURNS bigint LANGUAGE sql AS 'SELECT count(*) FROM t'", "CREATE FUNCTION x() RETURNS void LANGUAGE sql AS 'UPDATE t SET b = 1'",
    "CREATE FUNCTION x() RETURNS bigint LANGUAGE sql BEGIN ATOMIC SELECT count(*) FROM t; END",
    "CREATE FUNCTION x() RETURNS void LANGUAGE plpgsql AS 'BEGIN UPDATE t SET b = 1; END'", "CREATE PROCEDURE x() LANGUAGE sql AS 'SELECT 1'",
    "ALTER FUNCTION f1(int) STABLE", "ALTER FUNCTION f1(int) OWNER TO ul_role", "ALTER FUNCTION f1(int) RENAME TO x", "ALTER FUNCTION f1(int) SET SCHEMA ul_side",
    "DROP FUNCTION f1(int)", "ALTER PROCEDURE pr() RENAME TO x", "DROP PROCEDURE pr()", "DROP ROUTINE f1(int)",
    "CREATE AGGREGATE x (int) (sfunc = int4pl, stype = int)", "CREATE OPERATOR === (leftarg = int, rightarg = int, function = int4eq)",
    "CREATE CAST (en AS int) WITH INOUT", "CREATE COLLATION x (locale = 'C')",
    "CREATE TYPE x AS ENUM ('a')", "CREATE TYPE x AS (a int)", "CREATE TYPE x AS RANGE (subtype = int)", "ALTER TYPE en ADD VALUE 'b'",
    "ALTER TYPE en RENAME VALUE 'a' TO 'b'", "ALTER TYPE en RENAME TO x", "ALTER TYPE en OWNER TO ul_role", "ALTER TYPE en SET SCHEMA ul_side", "DROP TYPE en_alone",
    "CREATE DOMAIN x AS int CHECK (VALUE > 0)", "ALTER DOMAIN d_used SET DEFAULT 1", "ALTER DOMAIN d_used DROP NOT NULL", "ALTER DOMAIN d_check DROP CONSTRAINT d_check_check",
    "ALTER DOMAIN d_used ADD CONSTRAINT x CHECK (VALUE > 0) NOT VALID", "ALTER DOMAIN d_used RENAME TO x", "ALTER DOMAIN d_check RENAME CONSTRAINT d_check_check TO x",
    "DROP DOMAIN d_alone",
    "CREATE SCHEMA ul_x", "ALTER SCHEMA ul_side RENAME TO ul_x", "ALTER SCHEMA ul_side OWNER TO ul_role", "DROP SCHEMA ul_empty",
    "CREATE ROLE ul_role2", "ALTER ROLE ul_role NOLOGIN", "ALTER ROLE ul_role SET work_mem = '1MB'", "ALTER ROLE ul_role RENAME TO ul_role2", "DROP ROLE ul_role",
    "GRANT ul_role TO CURRENT_USER", "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO ul_role", "CREATE EVENT TRIGGER x ON ddl_command_end EXECUTE FUNCTION evt()",
    # sessions
    "NOTIFY x", "LISTEN x", "UNLISTEN x", "DISCARD PLANS", "SET CONSTRAINTS ALL IMMEDIATE", "SET CONSTRAINTS ALL DEFERRED", "DEALLOCATE ALL", "CHECKPOINT",
    "DECLARE c CURSOR FOR SELECT * FROM t", "DECLARE c CURSOR FOR SELECT * FROM p", "DECLARE c CURSOR FOR SELECT * FROM vv",
    # queries on views
    "SELECT * FROM v", "SELECT * FROM vv", "SELECT * FROM vm", "SELECT * FROM v FOR UPDATE", "INSERT INTO lg SELECT id FROM v", "CREATE TABLE x AS SELECT * FROM vv",
    "CREATE MATERIALIZED VIEW x AS SELECT * FROM vv", "CREATE VIEW x AS SELECT * FROM vv", "UPDATE lg SET x = 1 FROM v WHERE v.id = lg.x",
    # comments
    "COMMENT ON TABLE t IS 'x'", "COMMENT ON COLUMN t.b IS 'x'", "COMMENT ON COLUMN v.b IS 'x'", "COMMENT ON VIEW v IS 'x'", "COMMENT ON MATERIALIZED VIEW mv IS 'x'",
    "COMMENT ON INDEX t_b IS 'x'", "COMMENT ON SEQUENCE sq IS 'x'", "COMMENT ON TRIGGER tg ON t IS 'x'", "COMMENT ON RULE ru ON t IS 'x'",
    "COMMENT ON POLICY po ON t IS 'x'", "COMMENT ON CONSTRAINT t_pkey ON t IS 'x'", "COMMENT ON FUNCTION f1(int) IS 'x'", "COMMENT ON SCHEMA ul IS 'x'",
    # what else a CASCADE drops, and the tables with a column of a domain
    "ALTER DOMAIN d_used ADD CHECK (VALUE > 0)",
    "DROP TYPE en CASCADE", "DROP DOMAIN d_used CASCADE", "DROP FUNCTION tf() CASCADE", "DROP VIEW v CASCADE", "DROP MATERIALIZED VIEW mv CASCADE",
    "DROP SEQUENCE sq CASCADE", "DROP SCHEMA ul_side CASCADE",
]


@pytest.mark.parametrize("sql", KNOWN)
def test_locks_match_postgres(db, snap, sql):
    real, _ = _real(db, sql)
    report = _one(sql, snap).locks
    listed = {k.table: LockMode(k.level) for k in report.tables if not k.conditional}
    assert not report.locks_unknown
    for name, (mode, kind) in real.items():
        # the locks of a query on the indexes of a table are the table's own; the report names the table only
        if kind in "iI" and mode <= LockMode.ROW_SHARE:
            continue
        assert listed.get(name) == mode, (name, mode.label)
    created = {f"ul.{x}" for x in ("x", "nv")}
    assert set(listed) - created <= set(real), "a lock PostgreSQL does not take"


UNKNOWN = [
    "DO $$ BEGIN DROP TABLE ul.t; END $$", "DO $$ DECLARE s text := 'SELECT 1'; BEGIN EXECUTE s; END $$", "CALL dyn()", "SELECT dynf()", "INSERT INTO o SELECT dynf()", "EXECUTE x",
    "DROP EXTENSION plpgsql CASCADE", "DROP OWNED BY ul_role", "CREATE EXTENSION hstore",
    "DROP INDEX nowhere", "ALTER INDEX nowhere SET (fillfactor = 50)", "ALTER PUBLICATION nowhere SET TABLE o",
    "CREATE VIEW nv AS SELECT * FROM t; UPDATE nv SET b = 1", "CREATE VIEW nv AS SELECT * FROM t; SELECT * FROM nv",
    "SECURITY LABEL ON TABLE t IS 'x'", "VACUUM", "REINDEX SCHEMA nowhere", "CREATE SCHEMA ul_y CREATE TABLE b (x int)",
]


@pytest.mark.parametrize("sql", UNKNOWN)
def test_unknown_locks_are_never_green_and_never_a_go(db, snap, sql):
    analysis = analyze_script(f"SET lock_timeout = '2s'; {sql};", snap, search_path=["ul"])
    sa = analysis.statements[-1]
    assert sa.locks.locks_unknown and sa.risk.level.value != "green" and analysis.risk.level.value != "green"
    with psycopg.connect(db) as conn:
        report = check_gate(conn, analysis, samples=1)
        assert report.verdict == "unknown"
        assert {u.index for u in report.unchecked} == {len(analysis.statements)} and all(u.reason for u in report.unchecked)
        allowed = check_gate(conn, analysis, samples=1, allow_unknown=True)
    assert allowed.verdict == "go" and allowed.unchecked == report.unchecked


@pytest.mark.parametrize("sql", [
    "DROP TRIGGER tg ON t", "DROP RULE ru ON t", "CREATE POLICY x ON t", "DROP POLICY po ON t", "CREATE RULE x AS ON DELETE TO t DO ALSO NOTHING",
    "REINDEX TABLE t", "REINDEX INDEX t_b", "REINDEX SCHEMA ul", "ALTER INDEX t_b SET TABLESPACE pg_default",
    "ALTER INDEX t_b RENAME TO t_b_new", "CREATE TABLE like_t (LIKE t)", "ALTER INDEX t_b SET (fillfactor = 90)",
])
def test_the_gate_waits_exactly_when_postgres_does(db, snap, sql):
    """Another session has read the table and not ended its transaction."""
    analysis = analyze_script(sql + ";", snap, search_path=["ul"])
    with psycopg.connect(db) as holder, psycopg.connect(db, autocommit=True) as conn:
        holder.execute("SELECT count(*) FROM ul.t")
        report = check_gate(conn, analysis, samples=1, lock_timeout_s=0)
        conn.execute("SET search_path = ul; SET lock_timeout = '200ms'")
        try:
            if sql.startswith("REINDEX"):       # cannot run (SCHEMA) or is not needed in a transaction block
                conn.execute(sql)
            else:
                with conn.transaction(force_rollback=True):
                    conn.execute(sql)
            waited = False
        except psycopg.errors.LockNotAvailable:
            waited = True
        holder.rollback()
    assert report.verdict == ("wait" if waited else "go")
    assert waited == (not any(w in sql for w in ("RENAME", "LIKE", "fillfactor")))


@pytest.mark.parametrize("sql, held, waits", [
    ("REINDEX TABLE q", "q1", True), ("REINDEX TABLE p", "c1", False), ("REINDEX SCHEMA ul", "q1", True), ("REINDEX TABLE t", "o", False),
])
def test_reindex_reaches_partitions_but_not_inheritance_children(db, snap, sql, held, waits):
    analysis = analyze_script(sql + ";", snap, search_path=["ul"])
    with psycopg.connect(db) as holder, psycopg.connect(db, autocommit=True) as conn:
        holder.execute(f"SELECT count(*) FROM ul.{held}")
        report = check_gate(conn, analysis, samples=1, lock_timeout_s=0)
        conn.execute("SET search_path = ul; SET lock_timeout = '200ms'")
        if waits:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn.execute(sql)
        else:
            conn.execute(sql)
        holder.rollback()
    assert report.verdict == ("wait" if waits else "go")


def test_a_blocker_counts_more_than_an_unknown_lock(db, snap):
    analysis = analyze_script("ALTER TABLE t ADD COLUMN n int; DO $$ DECLARE s text := 'SELECT 1'; BEGIN EXECUTE s; END $$;", snap, search_path=["ul"])
    with psycopg.connect(db) as holder, psycopg.connect(db) as conn:
        holder.execute("SELECT 1 FROM ul.t LIMIT 1")
        for allow in (False, True):
            report = check_gate(conn, analysis, samples=1, lock_timeout_s=0, allow_unknown=allow)
            assert report.verdict == "wait" and [u.index for u in report.unchecked] == [2]
        holder.rollback()


def test_an_unknown_duration_is_not_an_unknown_lock(db, snap):
    analysis = analyze_script("ALTER TABLE t ADD COLUMN n elsewhere.dom;", snap, search_path=["ul"])
    assert not analysis.statements[0].locks.complete and not analysis.statements[0].locks.locks_unknown
    with psycopg.connect(db) as conn:
        assert check_gate(conn, analysis, samples=1).verdict == "go"


def test_an_index_of_the_script_is_known(snap):
    analysis = analyze_script("CREATE INDEX fresh ON t (id, b); ALTER INDEX fresh SET (fillfactor = 50); DROP INDEX fresh;", snap, search_path=["ul"])
    assert not any(sa.locks.locks_unknown for sa in analysis.statements)


def test_drop_index_if_exists(snap):
    """Repeatable migrations drop an index that is usually not there; without IF EXISTS, or outside the snapshot, it is unknown."""
    assert not _one("DROP INDEX CONCURRENTLY IF EXISTS nowhere", snap).locks.locks_unknown
    assert _one("DROP INDEX CONCURRENTLY nowhere", snap).locks.locks_unknown
    assert _one("DROP INDEX CONCURRENTLY IF EXISTS elsewhere.nowhere", snap).locks.locks_unknown


def test_a_function_replaced_in_the_script_is_not_trusted(snap):
    assert not _one("SELECT f1(1)", snap).locks.locks_unknown
    assert _one("CREATE OR REPLACE FUNCTION f1(int) RETURNS int LANGUAGE plpgsql AS 'DECLARE s text := ''SELECT 1''; BEGIN EXECUTE s; RETURN 1; END'; SELECT f1(1)", snap).locks.locks_unknown
    known = _one("CREATE OR REPLACE FUNCTION f1(int) RETURNS int LANGUAGE plpgsql AS 'BEGIN UPDATE ul.o SET a = 1; RETURN 1; END'; SELECT f1(1)", snap).locks
    assert not known.locks_unknown and [(t.table, t.mode) for t in known.tables] == [("ul.o", "ROW EXCLUSIVE")]
    assert not _one("SELECT nextval('sq'), setval('sq', 5), pg_sleep(0), lower('A')", snap).locks.locks_unknown


def _gate_cli(dsn, tmp_path, sql, *args):
    path = tmp_path / "m.sql"
    path.write_text(sql, encoding="utf-8")
    return CliRunner().invoke(app, ["gate", str(path), "--dsn", dsn, "--samples", "1", "--search-path", "ul", *args])


def test_gate_command(db, tmp_path):
    sql = "ALTER TABLE o ADD COLUMN n int;\nDO $$ DECLARE s text := 'SELECT 1'; BEGIN EXECUTE s; END $$;"
    refused = _gate_cli(db, tmp_path, sql)
    assert refused.exit_code == EXIT_RISK and "TAM KONTROL EDİLEMEDİ" in refused.output and "#2 DO" in refused.output and "--allow-unknown" in refused.output
    data = json.loads(_gate_cli(db, tmp_path, sql, "--json").stdout)
    assert data["verdict"] == "unknown" and data["unchecked"][0]["index"] == 2
    allowed = _gate_cli(db, tmp_path, sql, "--allow-unknown")
    assert allowed.exit_code == 0 and "ŞİMDİ ÇALIŞTIRILABİLİR" not in allowed.output and "#2 DO" in allowed.output
    fine = _gate_cli(db, tmp_path, "ALTER TABLE o ADD COLUMN n int;")
    assert fine.exit_code == 0 and "ŞİMDİ ÇALIŞTIRILABİLİR" in fine.output


def test_gate_refuses_a_file_it_cannot_parse(db, tmp_path):
    result = _gate_cli(db, tmp_path, "ALTER TABL t;")
    assert result.exit_code == EXIT_INPUT_ERROR and "ŞİMDİ ÇALIŞTIRILABİLİR" not in result.output


# ----------------------------------------------------------------- rewrites

REWRITES = [
    ("t ALTER gen SET EXPRESSION AS (id * 3)", True), ("virt ALTER v SET EXPRESSION AS (id * 3)", False), ("t ALTER gen DROP EXPRESSION", False),
    ("o2 ADD COLUMN n d_check", True), ("o2 ADD COLUMN n ul.d_check", True), ("o2 ADD COLUMN n d_check DEFAULT 5", True), ("o2 ADD COLUMN n d_nn", True),
    ("o2 ADD COLUMN n d_vol", True), ("o2 ADD COLUMN n d_vol DEFAULT 5", False), ("o2 ADD COLUMN n d_nested", True), ("o2 ADD COLUMN n d_free", False),
    ("o2 ADD COLUMN n d_free DEFAULT 5", False), ("o2 ADD COLUMN n d_const", False), ("o2 ADD COLUMN n d_check[]", False), ("o2 ADD COLUMN n en", False),
    ("o2 ADD COLUMN n numeric(10, 2)", False), ("o2 ADD COLUMN n timestamp with time zone", False), ("o2 ADD COLUMN n virt", False),
]


@pytest.fixture(scope="module")
def big(db):
    """t, virt and o2 as if they had 8 GB each."""
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS ul.o2; CREATE TABLE ul.o2 (a int); INSERT INTO ul.o2 SELECT generate_series(1, 3000); ANALYZE ul.o2")
    snap = take_snapshot(db, schemas=["ul"], measure_throughput=False)
    return dataclasses.replace(snap, tables=[dataclasses.replace(t, size_bytes=8 << 30, total_size_bytes=9 << 30) for t in snap.tables])


@pytest.mark.parametrize("sub, rewritten", REWRITES)
def test_rewrites_match_postgres(db, big, sub, rewritten):
    sql, table = f"ALTER TABLE {sub}", "ul." + sub.split()[0]
    assert (table in _real(db, sql)[1]) == rewritten
    sa = analyze_script(f"SET lock_timeout = '2s'; {sql};", big, search_path=["ul"]).statements[-1]
    assert (sa.locks.duration.work == "rewrite") == rewritten and sa.locks.complete
    assert (sa.risk.level.value, sa.locks.duration.seconds > 60) == (("red", True) if rewritten else ("green", False))
    assert bool({"TABLE_REWRITE", "ADD_COLUMN_REWRITE"} & {f.code for f in sa.migration.findings}) == rewritten


def test_domains_of_the_script(big):
    def work(sql):
        return _one(sql, big).locks.duration.work

    assert work("CREATE DOMAIN n1 AS int CHECK (VALUE > 0); ALTER TABLE o2 ADD COLUMN n n1") == "rewrite"
    assert work("CREATE DOMAIN n1 AS int; ALTER TABLE o2 ADD COLUMN n n1") == "metadata"
    assert work("CREATE DOMAIN n1 AS d_check; ALTER TABLE o2 ADD COLUMN n n1") == "rewrite"
    assert work("ALTER DOMAIN d_free ADD CHECK (VALUE > 0); ALTER TABLE o2 ADD COLUMN n d_free") == "rewrite"
    assert work("ALTER DOMAIN d_free SET NOT NULL; ALTER TABLE o2 ADD COLUMN n d_free") == "rewrite"
    for create in ("n1 AS ENUM ('a')", "ul.n1 AS (a int)", "n1 AS RANGE (subtype = int)"):
        assert work(f"CREATE TYPE {create}; ALTER TABLE o2 ADD COLUMN n n1") == "metadata"
    unknown = _one("ALTER TABLE o2 ADD COLUMN n somewhere_else", big)
    assert not unknown.locks.complete and unknown.risk.level.value != "green" and not unknown.locks.locks_unknown


def test_the_advice_for_a_domain_works(db, big):
    finding = next(f for f in _one("ALTER TABLE o2 ADD COLUMN n d_check", big).migration.findings if f.code == "ADD_COLUMN_REWRITE")
    assert finding.alternative.steps == ["ALTER TABLE ul.o2 ADD COLUMN n integer;"]
    assert not _real(db, finding.alternative.steps[0])[1]


# ----------------------------------------------------------------- risk and wording

def test_what_a_cascade_deletes(snap):
    sa = _one("DROP SCHEMA ul_side CASCADE", snap)
    assert sa.risk.level.value == "red" and "DATA_LOSS" in {r.code for r in sa.risk.reasons}
    assert {"ul_side.s1", "ul_side.sv", "ul_side.ss", "ul.refs_side"} <= {k.table for k in sa.locks.tables}
    assert "DATA_LOSS" in {r.code for r in _one("DROP TYPE en CASCADE", snap).risk.reasons}
    assert "DATA_LOSS" not in {r.code for r in _one("DROP SCHEMA ul_empty", snap).risk.reasons}


def test_only_names_that_queries_use_break_them(snap):
    def breaks(sql):
        return "BREAKING_CHANGE" in {f.code for f in _one(sql, snap).migration.findings}

    assert not any(map(breaks, ["ALTER INDEX t_b RENAME TO x", "ALTER TRIGGER tg ON t RENAME TO x", "ALTER POLICY po ON t RENAME TO x"]))
    assert all(map(breaks, ["ALTER TABLE t RENAME TO x", "ALTER TABLE t RENAME COLUMN b TO x", "ALTER VIEW v RENAME TO x", "ALTER FUNCTION f1(int) RENAME TO x"]))


def test_no_turkish_in_the_english_report(big, english):
    reasons = [r for k in _one("SELECT * FROM t", big).locks.tables for r in k.reasons]
    assert reasons == ["read"]
    huge = dataclasses.replace(big, tables=[dataclasses.replace(t, size_bytes=48 << 30) for t in big.tables])
    text = json.dumps(dataclasses.asdict(_one("ALTER TABLE t ALTER b TYPE bigint", huge).locks), default=str, ensure_ascii=False)
    assert " min" in text and " dk" not in text


def test_the_table_of_a_trigger_is_in_the_text():
    statement = parse("DROP TRIGGER tg ON s.t;").statements[0]
    assert statement.ddl.options["on_table"] == ["s.t"] and not statement.notes
