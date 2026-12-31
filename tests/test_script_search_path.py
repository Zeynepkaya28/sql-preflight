"""The review of 0.4.49: a search_path that the script sets, keys that foreign keys reference, durations that cannot be
known, tables outside the snapshot, and queries run by other statements. Compared with PostgreSQL 18."""

import copy
import json

import psycopg
import pytest

from preflight import i18n
from preflight.analyzers import analyze_script
from preflight.analyzers.estimates import LiveExplainSource
from preflight.analyzers.lock_catalog import LockMode, Work
from preflight.analyzers.resolver import Resolver
from preflight.analyzers.rollback import RollbackBuilder
from preflight.analyzers.search_path import ScriptSearchPath, split_names
from preflight.analyzers.sequences import SequenceAnalyzer
from preflight.ci import run_ci
from preflight.config import Config
from preflight.gate import check_gate
from preflight.metadata import connect_readonly
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse
from preflight.parser.models import TableRef
from preflight.scoring import RiskLevel

pytestmark = pytest.mark.postgres

SETUP = """
DROP SCHEMA IF EXISTS sp_a, sp_b, "Sp_C", sp_out CASCADE; DROP ROLE IF EXISTS sp_b;
CREATE ROLE sp_b; CREATE SCHEMA sp_a; CREATE SCHEMA sp_b; CREATE SCHEMA "Sp_C"; CREATE SCHEMA sp_out;
GRANT USAGE ON SCHEMA sp_a, sp_b, "Sp_C", sp_out TO sp_b;
CREATE TABLE sp_a.child (id int, a int); CREATE TABLE sp_b.child (id int, a int); CREATE TABLE "Sp_C".child (id int, a int);
CREATE TABLE sp_out.child (id int, a int); CREATE TABLE sp_a.only_a (id int);
INSERT INTO sp_a.child VALUES (1, 1); INSERT INTO sp_b.child SELECT g, g FROM generate_series(1, 5000) g;
SET search_path = sp_a;
CREATE TABLE parent (id int PRIMARY KEY, u int CONSTRAINT parent_u UNIQUE, twin int);
CREATE TABLE f_pk (x int CONSTRAINT f_pk_fk REFERENCES parent); CREATE TABLE f_u (x int CONSTRAINT f_u_fk REFERENCES parent (u));
CREATE TABLE f_part (x int CONSTRAINT f_part_fk REFERENCES parent) PARTITION BY LIST (x); CREATE TABLE f_part1 PARTITION OF f_part DEFAULT;
CREATE TABLE lone (id int PRIMARY KEY);
CREATE TABLE twin (id int CONSTRAINT twin_pk PRIMARY KEY); CREATE UNIQUE INDEX twin_u ON twin (id);
CREATE TABLE f_twin (x int CONSTRAINT f_twin_fk REFERENCES twin);
CREATE TABLE big (id int, a int); INSERT INTO big SELECT g, g FROM generate_series(1, 5000) g;
CREATE TABLE pt (a int) PARTITION BY RANGE (a); CREATE TABLE pt1 PARTITION OF pt DEFAULT;
CREATE VIEW v AS SELECT id FROM big; CREATE MATERIALIZED VIEW mv AS SELECT v.id FROM v JOIN pt ON pt.a = v.id;
CREATE UNIQUE INDEX mv_i ON mv (id);
CREATE FUNCTION vol() RETURNS int LANGUAGE plpgsql VOLATILE AS 'BEGIN PERFORM 1 FROM sp_a.lone; RETURN 1; END';
CREATE FUNCTION stab() RETURNS int LANGUAGE plpgsql STABLE AS 'BEGIN RETURN 1; END';
CREATE FUNCTION imm() RETURNS int LANGUAGE plpgsql IMMUTABLE AS 'BEGIN RETURN 1; END';
CREATE MATERIALIZED VIEW mv_f AS SELECT vol() AS x;
CREATE TABLE keyed (id int PRIMARY KEY, a int); INSERT INTO keyed VALUES (1, 1);
CREATE TABLE sp_b.keyed (id int PRIMARY KEY, a int); INSERT INTO sp_b.keyed SELECT g, g FROM generate_series(1, 50) g;
CREATE TABLE ser (id serial); CREATE TABLE sp_b.ser (id serial);
ANALYZE;
"""


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute(SETUP)
    yield admin_dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute('DROP SCHEMA sp_a, sp_b, "Sp_C", sp_out CASCADE; DROP ROLE sp_b')


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["sp_a", "sp_b", "Sp_C"], measure_throughput=False)


@pytest.fixture
def english():
    i18n.set_language("en")
    yield
    i18n.set_language("tr")


def _run(sql, snap, **kwargs):
    return analyze_script(sql, snap, search_path=["sp_a"], **kwargs).statements


def _codes(sa):
    return {n.code for n in sa.locks.notes}


def _locks(sa):
    return {t.table: t.level for t in sa.locks.tables}


def _real(dsn, sql):
    """The strongest lock per table, view and materialized view that the last statement of ``sql`` holds."""
    *before, last = [s.sql for s in parse(sql).statements]
    with psycopg.connect(dsn) as conn:
        conn.execute("SET search_path = sp_a")
        names = dict(conn.execute("SELECT c.oid, n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = "
                                  "c.relnamespace WHERE n.nspname ILIKE 'sp\\_%' AND c.relkind IN ('r', 'p', 'v', 'm')").fetchall())
        for s in before:
            conn.execute(s)
        if last.startswith("COPY"):
            with conn.cursor().copy(last) as copy:
                list(copy)
        else:
            conn.execute(last)
        held = {}
        for oid, mode in conn.execute("SELECT relation, mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation IS NOT NULL"):
            if oid in names:
                level = next(m for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
                held[names[oid]] = max(int(level), held.get(names[oid], 0))
        conn.rollback()
    return held


# ------------------------------------------------------------------- 1: search_path

SCRIPTS = [
    "SET search_path = sp_b", "SET search_path TO SP_B, sp_a", 'SET search_path = "Sp_C"', "SET search_path = 'sp_b'",
    "SET search_path = 'sp_b, sp_a'", "SET SCHEMA 'sp_b'", "SET SESSION search_path = sp_b", "SET search_path = ''",
    "SELECT set_config('search_path', 'sp_b', false)", "SELECT pg_catalog.set_config('search_path', '\"Sp_C\", sp_b', false)",
    "SELECT set_config('search_path', 'SP_B', false)", "SELECT set_config('search_path', '', false)",
    "SELECT set_config('Search_Path'::text, 'sp_b'::text, 'f')", "SELECT set_config('work_mem', '8MB', false)",
    "SET search_path = sp_b; RESET search_path", "SET search_path = sp_b; SET search_path TO DEFAULT", "SET search_path = sp_b; RESET ALL",
    "SET search_path = sp_b; DISCARD ALL", "SET search_path = sp_b; DISCARD PLANS",
    "BEGIN; SET LOCAL search_path = sp_b", "BEGIN; SET LOCAL search_path = sp_b; COMMIT", "BEGIN; SET LOCAL search_path = sp_b; ROLLBACK",
    "BEGIN; SET search_path = sp_b; COMMIT", "BEGIN; SET search_path = sp_b; ROLLBACK", "BEGIN; SET LOCAL search_path = sp_b; COMMIT AND CHAIN",
    "BEGIN; SET search_path = sp_b; ROLLBACK AND CHAIN", "BEGIN; SET LOCAL search_path = sp_b; SET search_path = \"Sp_C\"; COMMIT",
    "BEGIN; SET search_path = sp_b; SET LOCAL search_path = \"Sp_C\"; COMMIT", "BEGIN; SET LOCAL search_path = sp_b; RESET search_path",
    "BEGIN; SELECT set_config('search_path', 'sp_b', true)", "BEGIN; SELECT set_config('search_path', 'sp_b', true); COMMIT",
    "BEGIN; SAVEPOINT s; SET search_path = sp_b; ROLLBACK TO s", "BEGIN; SET search_path = sp_b; SAVEPOINT s; ROLLBACK TO SAVEPOINT s",
    "BEGIN; SAVEPOINT s; SET LOCAL search_path = sp_b; RELEASE s", "BEGIN; SAVEPOINT s; SET LOCAL search_path = sp_b; RELEASE s; COMMIT",
    "BEGIN; SAVEPOINT s; SET search_path = sp_b; SAVEPOINT s; SET search_path = \"Sp_C\"; ROLLBACK TO s",
    'SET search_path = "$user"; SET ROLE sp_b', 'SET search_path = "$user"; SET ROLE sp_b; SET ROLE NONE',
    'SET search_path = "$user"; SET SESSION AUTHORIZATION sp_b', 'SET search_path = "$user", sp_a; SET ROLE sp_b; RESET ROLE',
    'SET search_path = "$user"; SET ROLE sp_b; RESET ALL', "CREATE SCHEMA sp_new; SET search_path = sp_new, sp_b",
]


@pytest.mark.parametrize("script", SCRIPTS)
def test_the_path_is_the_one_postgresql_has(db, snap, script):
    resolver = Resolver(snap, ["sp_a"])
    path = ScriptSearchPath(resolver)
    with psycopg.connect(db, autocommit=True, options="-c search_path=sp_a") as conn:
        for stmt in parse(script).statements:
            conn.execute(stmt.sql)
            path.follow(stmt)
        found = conn.execute("SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                             "WHERE c.oid = to_regclass('child')").fetchone()
        conn.execute("ROLLBACK") if script.startswith("BEGIN") else None
        conn.execute("RESET SESSION AUTHORIZATION")
        conn.execute("DROP SCHEMA IF EXISTS sp_new")
    table = resolver.table(TableRef("child"))
    assert (table.qualified if table else None) == (found[0] if found else None)
    assert resolver.unknown_path is None and not resolver.other_paths
    path.reset()
    assert resolver.table(TableRef("child")).qualified == "sp_a.child"


def test_names_in_a_set_config_value():
    assert split_names(' "$user", Public ,"a,b" , "q""x"') == ("$user", "public", "a,b", 'q"x')
    assert split_names("") == () and split_names('""') == ("",)


@pytest.mark.parametrize("setting", [
    "SET search_path = sp_out", "SET search_path = sp_out, sp_a", "SELECT set_config('search_path', current_setting('x'), false)",
    "DO $$ BEGIN SET search_path = sp_b; END $$", "SET LOCAL search_path = sp_b", "SELECT set_config('search_path', 'sp_b', true)",
    "CREATE SCHEMA IF NOT EXISTS sp_maybe; SET search_path = sp_maybe, sp_a",
])
def test_a_path_that_cannot_be_followed_is_unknown(db, snap, setting):
    """The review: a schema that is not in the snapshot must give "unknown"; SET LOCAL outside a transaction depends on the tool."""
    analysis = analyze_script(f"{setting}; ALTER TABLE child ALTER COLUMN id SET NOT NULL", snap, search_path=["sp_a"])
    last = analysis.statements[-1]
    assert "TABLE_NOT_IN_SNAPSHOT" in _codes(last) and last.locks.locks_unknown and last.locks.duration.seconds is None
    with psycopg.connect(db) as conn:
        assert check_gate(conn, analysis, samples=1).verdict == "unknown"


def test_what_is_the_same_either_way_is_known(snap):
    """only_a is in sp_a alone, so SET LOCAL sp_b, sp_a does not matter for it; nor does it for a name with a schema."""
    for sql in ("ALTER TABLE only_a ALTER COLUMN id SET NOT NULL", "ALTER TABLE sp_b.child ALTER COLUMN id SET NOT NULL"):
        last = _run(f"SET LOCAL search_path = sp_b, sp_a; {sql}", snap)[-1]
        assert not last.locks.locks_unknown and last.locks.duration.seconds is not None


@pytest.mark.parametrize("sql", [
    "ALTER TABLE child ALTER COLUMN id SET NOT NULL", "UPDATE child SET a = 1", "SELECT * FROM child", "TRUNCATE child", "DROP TABLE child",
    "CREATE INDEX ON child (id)",
])
def test_the_locks_are_on_the_table_of_the_new_path(db, snap, sql):
    script = f"SET search_path = sp_b; {sql}"
    assert _locks(_run(script, snap)[-1]) == _real(db, script)
    assert "sp_b.child" in _locks(_run(script, snap)[-1])


def test_functions_are_looked_up_along_every_possible_path(db, snap):
    """vol() is in sp_a alone: with a SET LOCAL that may or may not work, it may still be the one that runs."""
    last = _run("SET LOCAL search_path = sp_b; SELECT vol()", snap)[-1]
    assert last.locks.locks_unknown
    last = _run("SET LOCAL search_path = sp_b; ALTER TABLE sp_b.child ADD COLUMN g int DEFAULT imm()", snap)[-1]
    assert last.locks.duration.work == Work.UNKNOWN


def test_a_created_table_goes_to_the_first_schema_of_the_path(snap):
    last = _run("SET search_path = sp_b; CREATE TABLE fresh (id int); RESET search_path; ALTER TABLE sp_b.fresh ADD COLUMN x int", snap)[-1]
    assert not last.locks.locks_unknown
    last = _run("SET search_path = sp_b; CREATE TABLE fresh (id int); RESET search_path; ALTER TABLE fresh ADD COLUMN x int", snap)[-1]
    assert last.locks.locks_unknown


def test_estimates_use_the_path_of_the_script(db, snap):
    def rows(sa):
        return sa.impact.modifications[0].estimate.rows

    with connect_readonly(db) as conn:
        source = LiveExplainSource(conn)
        update = "UPDATE child SET a = 1 WHERE id > 0"
        small, _, large, _, unsure = _run(f"{update}; SET search_path = sp_b; {update}; SET search_path = sp_out; {update}", snap, source=source)
        assert rows(small) < 10 < 1000 < rows(large)
        assert rows(unsure) is None
        assert source.names_unsure is None and conn.execute("SHOW search_path").fetchone()[0] != "sp_out"


def test_the_shadow_uses_the_path_of_the_script(shadow_server, snap):
    from preflight.shadow import ShadowDatabase, ShadowExplainSource

    shadow = ShadowDatabase(shadow_server, snap).build()
    try:
        path = shadow.conn.execute("SHOW search_path").fetchone()
        _run("SET search_path = sp_b; ALTER TABLE child ADD COLUMN extra int; SET search_path = sp_out; ALTER TABLE child ADD COLUMN lost int",
             snap, source=ShadowExplainSource(shadow))
        columns = shadow.conn.execute("SELECT table_schema, column_name FROM information_schema.columns WHERE column_name IN ('extra', 'lost')").fetchall()
        assert columns == [("sp_b", "extra")]
        assert shadow.conn.execute("SHOW search_path").fetchone() == path
    finally:
        shadow.drop()


def test_plan_comparison_does_not_keep_the_scripts_path(shadow_server, snap):
    from preflight.analyzers.plan_compare import compare_migration
    from preflight.shadow import ShadowDatabase

    shadow = ShadowDatabase(shadow_server, snap).build()
    try:
        report = compare_migration(shadow, "SELECT * FROM child WHERE id = 5;",
                                   "SET search_path = sp_b; CREATE INDEX ON child (id);", search_path=["sp_a"])
        # sp_a.child has no new index, so the application's query keeps its plan
        assert [d.verdict for d in report.diffs] == ["unchanged"], report.diffs
        assert shadow.conn.execute("SELECT schemaname FROM pg_indexes WHERE indexname = 'child_id_idx'").fetchall() == [("sp_b",)]
    finally:
        shadow.drop()


def test_rollback_saves_the_table_of_the_script(db, snap):
    def build(sql):
        with connect_readonly(db) as conn:
            return RollbackBuilder(conn, snap, Resolver(snap, ["sp_a"]), 10_000).build(parse(sql).statements).plans

    before, after = build("DELETE FROM keyed WHERE id = 1; SET search_path = sp_b; DELETE FROM keyed WHERE id < 4")
    assert (before.row_count, after.row_count) == (1, 3)
    assert {s.table for s in after.sets} == {"sp_b.keyed"}
    (refused,) = build("SET search_path = sp_out; DELETE FROM keyed WHERE id < 4")
    assert not refused.supported and "ROLLBACK_SEARCH_PATH" in {n.code for n in refused.notes}


def test_verify_data_checks_the_table_of_the_script(db, snap):
    from preflight.analyzers.verify_data import DataVerifier

    seen = []
    with connect_readonly(db) as conn:
        verifier = DataVerifier(conn)

        def spy(stmt, resolver):
            table = resolver.table(TableRef("child"))
            seen.append(table.qualified if table else None)
            return verifier(stmt, resolver)

        _run("SET search_path = sp_b; ALTER TABLE child ALTER COLUMN id SET NOT NULL; SET search_path = sp_out; "
             "ALTER TABLE child ALTER COLUMN id SET NOT NULL", snap, data_verifier=spy)
    assert seen[-1] is None and "sp_b.child" in seen


def test_a_sequence_is_looked_up_along_the_scripts_path(snap):
    statements = parse("SET search_path = sp_b; ALTER SEQUENCE ser_id_seq AS bigint;").statements
    assert SequenceAnalyzer(snap, Resolver(snap, ["sp_a"]), statements).widened_sequences == {"sp_b.ser_id_seq"}


def test_the_files_of_a_pull_request_start_with_the_configured_path(tmp_path, snap):
    (tmp_path / "1.sql").write_text("SET search_path = sp_b; ALTER TABLE child ADD COLUMN x int;", encoding="utf-8")
    (tmp_path / "2.sql").write_text("ALTER TABLE child ADD COLUMN x int;", encoding="utf-8")
    config = Config()
    config.search_path = ["sp_a"]
    report = run_ci(["1.sql", "2.sql"], tmp_path, config, snap, None)
    assert [set(_locks(f.analysis.statements[-1])) for f in report.files] == [{"sp_b.child"}, {"sp_a.child"}]


# ------------------------------------------------------------------- 2: DROP CONSTRAINT of a referenced key

@pytest.mark.parametrize("sql", [
    "ALTER TABLE parent DROP CONSTRAINT parent_pkey CASCADE", "ALTER TABLE parent DROP CONSTRAINT parent_u CASCADE",
    "ALTER TABLE lone DROP CONSTRAINT lone_pkey CASCADE", "ALTER TABLE lone DROP CONSTRAINT lone_pkey",
    "ALTER TABLE f_pk DROP CONSTRAINT f_pk_fk; ALTER TABLE f_part DROP CONSTRAINT f_part_fk; ALTER TABLE parent DROP CONSTRAINT parent_pkey",
    "DROP TABLE f_pk, f_part; ALTER TABLE parent DROP CONSTRAINT parent_pkey",
])
def test_the_locks_of_dropping_a_key(db, snap, sql):
    last = _run(sql, snap)[-1]
    real = _real(db, sql)
    if "; " in sql:         # the locks of the statements before are still held
        assert set(_locks(last)) == {"sp_a.parent"}
    else:
        assert _locks(last) == real
    assert "CONSTRAINT_REFERENCED" not in _codes(last)


def test_a_cascade_names_the_foreign_keys(snap, english):
    last = _run("ALTER TABLE parent DROP CONSTRAINT parent_pkey CASCADE", snap)[-1]
    note = next(n for n in last.locks.notes if n.code == "CASCADE_DROPS_FOREIGN_KEYS")
    assert "f_pk_fk (sp_a.f_pk)" in note.message and "f_part_fk" in note.message and "f_u_fk" not in note.message
    assert last.risk.level is not RiskLevel.GREEN


def test_a_referenced_key_cannot_be_dropped_without_cascade(db, snap):
    sql = "ALTER TABLE parent DROP CONSTRAINT parent_pkey"
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        _real(db, sql)
    last = _run(sql, snap)[-1]
    assert "CONSTRAINT_REFERENCED" in _codes(last) and last.risk.level is RiskLevel.RED


def test_with_a_second_key_on_the_columns_the_index_of_the_foreign_key_decides(snap):
    last = _run("ALTER TABLE twin DROP CONSTRAINT twin_pk", snap)[-1]
    assert "CONSTRAINT_REFERENCED" in _codes(last) and "CONSTRAINT_MAY_BE_REFERENCED" not in _codes(last)
    last = _run("ALTER TABLE twin DROP CONSTRAINT twin_pk CASCADE", snap)[-1]
    assert not next(t for t in last.locks.tables if t.table == "sp_a.f_twin").conditional


def test_a_snapshot_that_does_not_say_which_key_it_is_gives_a_maybe(snap):
    old = copy.deepcopy(snap)
    for fk in old.foreign_keys:
        fk.ref_index = None         # taken by a version before 0.4.62
    assert "CONSTRAINT_MAY_BE_REFERENCED" in _codes(_run("ALTER TABLE twin DROP CONSTRAINT twin_pk", old)[-1])
    last = _run("ALTER TABLE twin DROP CONSTRAINT twin_pk CASCADE", old)[-1]
    assert next(t for t in last.locks.tables if t.table == "sp_a.f_twin").conditional


def test_a_foreign_key_of_the_script_counts(snap):
    script = "ALTER TABLE only_a ADD CONSTRAINT new_fk FOREIGN KEY (id) REFERENCES lone (id); ALTER TABLE lone DROP CONSTRAINT lone_pkey"
    assert "CONSTRAINT_REFERENCED" in _codes(_run(script, snap)[-1])


# ------------------------------------------------------------------- 3: a duration that is not known

@pytest.mark.parametrize("function", ["vol()", "stab()", "imm()", "sp_a.vol()", "sp_a.imm()", "length('a')", "(random() * 9)::int"])
def test_the_volatility_of_a_default_decides_the_rewrite(db, snap, function):
    sql = f"ALTER TABLE big ADD COLUMN g int DEFAULT {function}"
    with psycopg.connect(db) as conn:
        node = "SELECT relfilenode FROM pg_class WHERE oid = 'sp_a.big'::regclass"
        conn.execute("SET search_path = sp_a")
        before = conn.execute(node).fetchone()
        conn.execute(sql)
        rewritten = conn.execute(node).fetchone() != before
        conn.rollback()
    last = _run(sql, snap)[-1]
    assert last.locks.duration.work == (Work.REWRITE if rewritten else Work.METADATA)


@pytest.mark.parametrize("sql", [
    "ALTER TABLE big ADD COLUMN g int DEFAULT not_there()", "ALTER TABLE big ADD COLUMN g int DEFAULT not_there(), ALTER COLUMN a SET NOT NULL",
    "CREATE OR REPLACE FUNCTION imm() RETURNS int LANGUAGE plpgsql VOLATILE AS 'BEGIN RETURN 1; END'; ALTER TABLE big ADD COLUMN g int DEFAULT imm()",
])
def test_an_unknown_rewrite_has_no_duration(snap, sql):
    last = _run(sql, snap)[-1]
    assert last.locks.duration.work == Work.UNKNOWN and last.locks.duration.seconds is None and "WORK_UNKNOWN" in _codes(last)


# ------------------------------------------------------------------- 4: a table that is not in the snapshot

MISSING = [
    "DROP TABLE nope", "TRUNCATE nope CASCADE", "TRUNCATE nope", "ALTER TABLE nope RENAME TO x", "ALTER TABLE nope RENAME COLUMN a TO b",
    "ALTER TABLE nope ADD COLUMN x int", "CREATE TRIGGER t BEFORE INSERT ON nope FOR EACH ROW EXECUTE FUNCTION f()", "DROP TRIGGER t ON nope",
    "VACUUM FULL nope", "VACUUM nope", "CLUSTER nope USING i", "REINDEX TABLE nope", "CREATE INDEX ON nope (a)", "LOCK TABLE nope",
    "SELECT * FROM nope", "UPDATE nope SET a = 1", "ANALYZE nope", "REFRESH MATERIALIZED VIEW nope", "DROP VIEW nope", "DROP TABLE sp_out.child",
    "DROP TABLE IF EXISTS sp_out.child", "ALTER TABLE nope SET SCHEMA sp_b", "CREATE POLICY p ON nope", "COPY nope FROM STDIN",
]


@pytest.mark.parametrize("sql", MISSING)
def test_a_table_outside_the_snapshot_is_unknown(db, snap, sql):
    analysis = analyze_script(sql, snap, search_path=["sp_a"])
    assert analysis.statements[0].locks.locks_unknown and analysis.statements[0].risk.level is not RiskLevel.GREEN
    with psycopg.connect(db) as conn:
        assert check_gate(conn, analysis, samples=1).verdict == "unknown"


@pytest.mark.parametrize("sql", [
    "DROP TABLE IF EXISTS nope", "DROP TABLE IF EXISTS nope CASCADE", "DROP VIEW IF EXISTS nope", "CREATE TABLE n (a int); TRUNCATE n; DROP TABLE n",
    "SELECT * FROM pg_class", "SELECT * FROM information_schema.tables", "CREATE TEMP TABLE tt (a int); INSERT INTO tt VALUES (1); DROP TABLE tt",
    "WITH nope AS (SELECT 1 AS a) SELECT * FROM nope", "CREATE VIEW nv AS SELECT 1 AS a; DROP VIEW nv",
    "ALTER SEQUENCE nope RESTART", "SELECT 1 AS a INTO n2; ALTER TABLE n2 ADD COLUMN b int", "CREATE TABLE n3 AS SELECT 1 AS a; VACUUM n3", "SELECT * FROM v",
    "CREATE MATERIALIZED VIEW nm AS SELECT id FROM big; REFRESH MATERIALIZED VIEW nm",
])
def test_no_false_unknowns(snap, sql):
    assert [_codes(sa) for sa in _run(sql, snap) if sa.locks.locks_unknown] == []


# ------------------------------------------------------------------- 5: queries that other statements run

@pytest.mark.parametrize("sql", [
    "REFRESH MATERIALIZED VIEW mv", "REFRESH MATERIALIZED VIEW CONCURRENTLY mv", "REFRESH MATERIALIZED VIEW mv WITH NO DATA",
    "COPY (SELECT * FROM v) TO STDOUT", "COPY (SELECT * FROM pt) TO STDOUT", "COPY mv TO STDOUT", "COPY big TO STDOUT",
    "CREATE TABLE n AS SELECT * FROM v", "CREATE TABLE n AS SELECT * FROM v WITH NO DATA", "CREATE MATERIALIZED VIEW n AS SELECT * FROM v",
])
def test_the_tables_under_a_query(db, snap, sql):
    real = _real(db, sql)
    assert _locks(_run(sql, snap)[-1]) == real


@pytest.mark.parametrize("sql", ["COPY v TO STDOUT", "COPY pt TO STDOUT"])
def test_copy_cannot_read_a_view_or_a_partitioned_table(db, snap, sql):
    with pytest.raises(psycopg.errors.WrongObjectType):
        _real(db, sql)
    last = _run(sql, snap)[-1]
    assert "COPY_NOT_A_TABLE" in _codes(last) and last.risk.level is RiskLevel.RED


@pytest.mark.parametrize("sql, runs", [
    ("SELECT vol()", True), ("CREATE TABLE n AS SELECT vol()", True), ("CREATE TABLE n AS SELECT vol() WITH NO DATA", False),
    ("CREATE MATERIALIZED VIEW n AS SELECT vol()", True), ("COPY (SELECT vol()) TO STDOUT", True), ("SELECT vol() INTO n", True),
    ("REFRESH MATERIALIZED VIEW mv_f", True), ("REFRESH MATERIALIZED VIEW mv_f WITH NO DATA", False),
    ("ALTER TABLE big ADD COLUMN g int DEFAULT vol()", True), ("ALTER TABLE big ALTER COLUMN a SET DEFAULT vol()", False),
    ("ALTER TABLE big ALTER COLUMN a TYPE bigint USING vol()", True), ("ALTER TABLE big ADD CHECK (a >= vol())", True),
    ("ALTER TABLE big ADD CHECK (a >= vol()) NOT VALID", False), ("CREATE VIEW n AS SELECT vol()", False),
    ("CREATE TABLE n (a int DEFAULT vol())", False), ("CREATE TABLE n AS SELECT stab()", False),
])
def test_functions_run_by_a_statement(db, snap, sql, runs):
    """vol() reads the table lone: PostgreSQL shows whether it ran."""
    last = _run(sql, snap)[-1]
    assert not last.locks.locks_unknown and ("sp_a.lone" in _locks(last) or not runs)
    assert ("sp_a.lone" in _real(db, sql)) is runs


def test_the_json_report_has_the_notes(snap):
    analysis = analyze_script("ALTER TABLE parent DROP CONSTRAINT parent_pkey CASCADE", snap, search_path=["sp_a"])
    from preflight.common import to_jsonable
    assert "CASCADE_DROPS_FOREIGN_KEYS" in json.dumps(to_jsonable(analysis))
