"""About 6,400 statements and short scripts, run on PostgreSQL 18 and compared with the report:

- a statement that PostgreSQL refuses is reported as one that fails, and no other statement is;
- every lock PostgreSQL takes on a table, view or sequence is in the report.

The schema is in fixtures/against_postgres.sql, the statements in fixtures/against_postgres.txt,
refused_queries.txt, calls_and_options.txt, scripts_that_follow.txt, sessions_and_options.txt, types_and_inheritance.txt,
writes_partitions_functions.txt, renamed_tables.txt, code_and_names.txt, other_names.txt and texts_and_foreign_tables.txt, one script per line. What the report leaves out on purpose is listed here with the reason, and a line that no longer needs its entry fails too.
"""

from __future__ import annotations

import dataclasses

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from conftest import FIXTURES
from preflight.analyzers import analyze_script
from preflight.analyzers.lock_catalog import LockMode
from preflight.ci import run_ci
from preflight.config import Config
from preflight.gate import unchecked_statements
from preflight.metadata.snapshot import take_snapshot
from preflight.parser import parse

STATEMENTS = [line for name in ("against_postgres.txt", "refused_queries.txt", "calls_and_options.txt", "scripts_that_follow.txt", "sessions_and_options.txt",
                                                 "types_and_inheritance.txt", "writes_partitions_functions.txt", "renamed_tables.txt", "code_and_names.txt", "other_names.txt", "texts_and_foreign_tables.txt") for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()]
RELATIONS = "SELECT c.oid, n.nspname || '.' || c.relname, c.relkind::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace " \
            "WHERE n.nspname IN ('g', 'g2')"
RELATIONS_NOW = RELATIONS.split("WHERE")[0] + "WHERE c.oid = ANY(%s::oid[])"        # the script can rename the schema too

DATA = "whether it fails depends on the rows"
TYPES = "the type of the expression is not worked out: UNION with a constant, or a value made with +"
ARGUMENTS = "what the functions of a trigger, an aggregate, an operator or an extension take and return is not checked"
BODY = "the shadow database checks the body of a function"
SCRIPT = "what the script made of it earlier is not followed this far"
VALUES = "what a constant argument means to the function is not checked"
VIEW = "the NOT NULL columns under a view are not checked"
UNKNOWN = "the name is not in the snapshot: the report says so and the gate does not let it pass"
ONE_TRANSACTION = "without BEGIN it depends on how the script is run: the report warns (NEW_ENUM_VALUE)"
MAYBE = "which of the joined tables a column of the view belongs to is not worked out: the report warns that the statement may fail"
SESSION = "the session, or the tool that runs the script, may have it: the report warns that the statement may fail"
ONE_BLOCK = "it only fails when the script runs in one transaction: with a BEGIN in the script see test_refused_session.py"
SERVER = "the snapshot does not have the encodings and files of the server"
NOT_REPORTED = {
    **dict.fromkeys(["DO $$BEGIN PERFORM id FROM g.p ORDER BY t COLLATE nosuch; END$$", "DO $$BEGIN CALL g.prc(now()); END$$"],
                    "which statements of a body run depends on the data, and it can catch their errors: they are not judged"),
    **dict.fromkeys(["DROP FOREIGN DATA WRAPPER fw", "CREATE FOREIGN TABLE z(a int) SERVER srv; DROP SERVER srv", "CREATE USER MAPPING FOR CURRENT_USER SERVER srv; DROP SERVER srv",
                     "CREATE TABLE z(a text COLLATE coll); DROP COLLATION coll"], "what depends on a server, a wrapper and a collation is not in the snapshot"),
    **dict.fromkeys(["DROP FOREIGN DATA WRAPPER fw CASCADE; CREATE FOREIGN TABLE z(a int) SERVER srv", "CREATE EXTENSION btree_gist; CREATE TABLE z(a int) USING nosuch",
                     "ALTER PROCEDURE prc(int, text) RENAME TO prc2; CALL prc2(now())", "CREATE LANGUAGE plpgsql",
                     "CREATE TABLE sp(a int) PARTITION BY RANGE(a); CREATE FOREIGN TABLE z PARTITION OF sp FOR VALUES FROM(0) TO(4) SERVER srv; CREATE TABLE z2 PARTITION OF sp FOR VALUES FROM(1) TO(6)"], SCRIPT),
    **dict.fromkeys(["CREATE STATISTICS zs(ndistinct) ON a,b FROM xst; ALTER STATISTICS zs SET SCHEMA g2; DROP STATISTICS zs",
                     "CREATE PROCEDURE prc(a date) LANGUAGE sql AS 'SELECT 1'; DROP PROCEDURE prc"], "a name without a schema counts as there when any schema has it, and as unique"),
    "CREATE PROCEDURE zp(a comp) LANGUAGE plpgsql AS 'BEGIN END'; CALL zp(1)": TYPES,
    **dict.fromkeys(["EXPLAIN ANALYZE EXECUTE nosuch"], SESSION),
    **dict.fromkeys(["SELECT cursor_to_xml('nosuch', 1, true, false, '')", "SELECT pg_get_serial_sequence('g.s', 'nosuch')", "SELECT query_to_xml('SELECT * FROM g.lone FOR UPDATE', true, false, '')",
                     "ALTER TEXT SEARCH CONFIGURATION tsc ADD MAPPING FOR url WITH simple"], VALUES),
    **dict.fromkeys(["CREATE COLLATION zc FROM \"C\"; ALTER TABLE xst ALTER t TYPE text COLLATE zc; DROP COLLATION zc",
                     "CREATE TABLE z(a text, v tsvector GENERATED ALWAYS AS (to_tsvector('g.tsc', a)) STORED); DROP TEXT SEARCH CONFIGURATION tsc"],
                    "what depends on a collation or a text search configuration is not in the snapshot"),
    **dict.fromkeys(["SET search_path = g2; DROP STATISTICS xst_s", "SET search_path = g2; CREATE TABLE z(a text COLLATE coll)", "SET search_path = g2; SELECT to_tsvector('tsc', 'x')",
                     "CREATE PROCEDURE g2.zp(a int) LANGUAGE sql AS 'SELECT 1'; CALL zp(1)"], "a name without a schema counts as there when any schema has it"),
    **dict.fromkeys(["SET default_text_search_config = 'nosuch'", "SET default_table_access_method = zheap; CREATE TABLE z(a int)"], "values of settings that are texts are not checked"),
    **dict.fromkeys(["CREATE FOREIGN TABLE zf(a int, b int) SERVER srv; ALTER TABLE qp ATTACH PARTITION zf FOR VALUES IN(7)",
                     "CREATE FOREIGN TABLE zf(a int, b int) SERVER srv; ALTER TABLE q ATTACH PARTITION zf FOR VALUES FROM(300) TO(400)",
                     "CREATE PROCEDURE zp(INOUT a int) LANGUAGE plpgsql AS 'BEGIN a := 1; END'; CALL zp(NULL); CALL zp()", "CREATE TYPE zr AS RANGE(subtype=int4); DROP TYPE zr; SELECT zr(1,2)"], SCRIPT),
    "CREATE PROCEDURE zp(a int, b int DEFAULT 1) LANGUAGE plpgsql AS 'BEGIN INSERT INTO g.lone VALUES(a,b); COMMIT; END'; CALL zp(b => 2, a => 1)":
        "COMMIT in a procedure only fails when the script runs in one transaction",
    **dict.fromkeys(["PREPARE a AS SELECT 1; EXECUTE a; DROP TABLE lone"], "after EXECUTE the report only warns: what the statement does is not worked out"),
    **dict.fromkeys(["DECLARE c CURSOR FOR SELECT * FROM lone FOR UPDATE; FETCH c; DELETE FROM lone WHERE CURRENT OF c",
                     "CREATE TABLE z PARTITION OF q FOR VALUES FROM(300) TO(400); INSERT INTO z VALUES(500,1)"], DATA),
    **dict.fromkeys(["CREATE EXTENSION btree_gist; CREATE TABLE z(a int, b int4range, PRIMARY KEY(a, b WITHOUT OVERLAPS)); CREATE TABLE y(a int, b int4range, FOREIGN KEY(a, PERIOD b) REFERENCES z(a, b))"], "after CREATE EXTENSION the report only warns"),
    **dict.fromkeys(["CREATE EXTENSION btree_gist; CREATE TABLE z(a int, b int4range, PRIMARY KEY(a, b WITHOUT OVERLAPS)); CREATE TABLE y(a int, b int8range, FOREIGN KEY(a, PERIOD b) REFERENCES z)",
                     "CREATE TABLE z(a int4range, b int4range, PRIMARY KEY(a, b WITHOUT OVERLAPS)); INSERT INTO z VALUES('[1,2)','[1,2)') ON CONFLICT(a,b) DO NOTHING"], "the types and indexes of keys WITHOUT OVERLAPS are not compared"),
    **dict.fromkeys(["CREATE TABLE z(a int4range, b int4range, UNIQUE(a, b WITHOUT OVERLAPS)); ALTER TABLE z REPLICA IDENTITY USING INDEX z_a_b_key",
                     "CREATE COLLATION zc(provider=icu, locale='en'); CREATE TABLE z(a text COLLATE zc); DROP COLLATION zc",
                     "CREATE OPERATOR === (LEFTARG=int, RIGHTARG=int, FUNCTION=int4eq); SELECT 1===1; DROP OPERATOR ===(int,int); SELECT 1===1",
                     "CREATE CAST (comp AS text) WITH INOUT; DROP CAST (comp AS text); DROP CAST (comp AS text)",
                     "CREATE FUNCTION zf(int) RETURNS int LANGUAGE sql AS 'SELECT 1'; ALTER FUNCTION zf(int) SET SCHEMA g2; SELECT zf(1)"], SCRIPT),
    **dict.fromkeys(["CREATE AGGREGATE za(int)(SFUNC=int4pl, STYPE=int); SELECT za(a) FROM lone; DROP AGGREGATE za(int); SELECT za(a) FROM lone"], "a call of an unknown aggregate may have changed something: the report warns"),
    **dict.fromkeys(["DECLARE c CURSOR FOR SELECT id FROM vw; DROP TABLE p CASCADE",
                     "DECLARE c CURSOR FOR SELECT id FROM vw; TRUNCATE p CASCADE",
                     "DECLARE c CURSOR FOR SELECT id FROM vj; ALTER TABLE f ADD z int",
                     "CREATE VIEW zv AS SELECT a FROM lone; DECLARE c CURSOR FOR SELECT a FROM zv; ALTER TABLE lone ADD z int",
                     "DECLARE c CURSOR FOR SELECT a FROM va2; ALTER TABLE a2 ADD z int",
                     "DECLARE c CURSOR FOR SELECT a FROM va2; ALTER TABLE a0 ADD z int",
                     "DECLARE c CURSOR FOR SELECT a FROM upv; TRUNCATE lone"], "the plan of the cursor may leave the table out, or it is read through a view: the report warns"),
    **dict.fromkeys(["CREATE MATERIALIZED VIEW m2 AS SELECT 1 AS a WITH NO DATA; CREATE VIEW v2 AS SELECT * FROM m2; SELECT * FROM v2"], "whether the query really reads what is under the view is not worked out: the report warns"),
    **dict.fromkeys(["SELECT * FROM p TABLESAMPLE nosuch(1)",
                     "CREATE EXTENSION btree_gist; CREATE TABLE z(a int, b int, PRIMARY KEY(a, b WITHOUT OVERLAPS))"], "an extension could have added it: the report warns"),
    **dict.fromkeys(["CREATE EXTENSION btree_gist; CREATE TABLE z(a int, b int4range, PRIMARY KEY(a, b WITHOUT OVERLAPS)); CREATE TABLE y(a int, b int4range, FOREIGN KEY(a, b) REFERENCES z)",
                     "CREATE EXTENSION btree_gist; CREATE TABLE z(a int, b int4range, PRIMARY KEY(a, b WITHOUT OVERLAPS)); CREATE TABLE y(a int, b int4range, FOREIGN KEY(a, PERIOD b) REFERENCES z ON DELETE CASCADE)"], "foreign keys with PERIOD are not checked"),
    **dict.fromkeys(["CREATE ACCESS METHOD m2 TYPE TABLE HANDLER nosuch"], "the handler of a new access method is not checked: the report says that the statement is not analyzed"),
    **dict.fromkeys(["CREATE MATERIALIZED VIEW m2 AS SELECT 1 AS a; CREATE UNIQUE INDEX k ON m2(a); DROP INDEX k; REFRESH MATERIALIZED VIEW CONCURRENTLY m2"], SCRIPT),
    **dict.fromkeys(["SELECT * FROM p TABLESAMPLE system(200)",
                     'SELECT JSON_VALUE(\'{"a":1}\'::jsonb, \'$..a\')',
                     "SELECT EXISTS (SELECT 1 LIMIT -1)"], VALUES),
    **dict.fromkeys(["SELECT JSON_VALUE(t, '$') FROM p LIMIT 1",
                     "MERGE INTO lone USING f ON a=x WHEN NOT MATCHED THEN INSERT DEFAULT VALUES"], DATA),
    **dict.fromkeys(["WITH RECURSIVE a(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM a WHERE n<3) CYCLE n SET n USING q SELECT * FROM a",
                     "WITH RECURSIVE a AS (SELECT 1 AS n UNION ALL SELECT n FROM (SELECT count(*)::int AS n FROM a) x WHERE n<0) SELECT * FROM a",
                     "SELECT count(DISTINCT id ORDER BY id+1) FROM p",
                     "SELECT GROUPING(t) FROM p GROUP BY 1"], "the shape of this query is not worked out"),
    **dict.fromkeys(["SELECT sum(id) OVER (ORDER BY id RANGE BETWEEN 1.5 PRECEDING AND CURRENT ROW) FROM p LIMIT 1",
                     "SELECT b'1' IS JSON",
                     "UPDATE p SET c=ROW(1,'a','b')",
                     "INSERT INTO ucc(x.e) VALUES ('zz')",
                     "SELECT (pg_control_system()).nope"], TYPES),
    **dict.fromkeys(["SELECT * FROM unnest(ARRAY[1]) AS x(a int)",
                     "SELECT * FROM json_populate_record(NULL::comp,'{}') AS x(a int)",
                     "SELECT * FROM pg_get_keywords() AS x(a int)",
                     "SELECT * FROM jsonb_each('{}') AS x(a text, b jsonb)"], "what a function in FROM returns is only known when it is one plain type"),
    **dict.fromkeys(["FETCH nosuch", "DECLARE c CURSOR FOR SELECT id FROM p; FETCH d", "UPDATE p SET t='x' WHERE CURRENT OF nosuch", "CLOSE nosuch", "MOVE nosuch",
                     "EXECUTE nosuch", "DEALLOCATE nosuch", "CREATE TABLE z AS EXECUTE nosuch", "EXPLAIN EXECUTE nosuch", "SAVEPOINT a; ROLLBACK TO b",
                     "SAVEPOINT a; RELEASE b", 'SAVEPOINT "A"; ROLLBACK TO a', "ROLLBACK TO nosuch", "RELEASE nosuch"], SESSION),
    **dict.fromkeys(["DECLARE c CURSOR WITH HOLD FOR SELECT * FROM lone; ALTER TABLE lone ADD c int",
                     "DECLARE c CURSOR FOR SELECT a FROM q; ALTER TABLE q1 ADD CONSTRAINT k CHECK(b>0)",
                     "DECLARE c CURSOR FOR SELECT a FROM q1; ALTER TABLE q ADD c int",
                     "DECLARE c CURSOR FOR SELECT a FROM ih; ALTER TABLE ih1 ADD c int",
                     "DECLARE c CURSOR FOR SELECT a FROM ih1; ALTER TABLE ih ADD c int",
                     "DECLARE c CURSOR FOR SELECT id FROM vw; ALTER TABLE p ADD z int",
                     "DECLARE c CURSOR FOR SELECT (SELECT count(*) FROM lone) FROM p; ALTER TABLE lone ADD z int",
                     "DECLARE c CURSOR FOR SELECT id FROM p WHERE EXISTS(SELECT 1 FROM lone); ALTER TABLE lone ADD z int",
                     "DECLARE c CURSOR FOR SELECT * FROM ih; ALTER TABLE ih1 NO INHERIT ih",
                     "DECLARE c CURSOR FOR SELECT * FROM lone UNION ALL SELECT 1,2; ALTER TABLE lone ADD c int",
                     "DECLARE c CURSOR FOR SELECT * FROM (SELECT * FROM lone) x; ALTER TABLE lone ADD c int"],
                    "the plan of the cursor may leave the table out, or it is read through a view: the report warns, except for a view"),
    "ALTER TABLE nn DROP COLUMN a; SET CONSTRAINTS nn_b DEFERRED": "which columns a CHECK of the snapshot reads is not known: it may have gone with the column",
    **dict.fromkeys(["RESET nosuch", "SHOW nosuch", "SHOW lc_collate", "EXPLAIN (NOSUCH) SELECT 1"], "an extension can add settings and options of its own: the report warns"),
    **dict.fromkeys(["SET TRANSACTION ISOLATION LEVEL SERIALIZABLE", "SELECT 1; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
                     "SET TRANSACTION READ ONLY; INSERT INTO lone(a) VALUES(1)", "SET TRANSACTION READ ONLY; CREATE TABLE z(a int)",
                     "SET TRANSACTION READ ONLY; SELECT id FROM p FOR UPDATE", "SET TRANSACTION READ ONLY; CREATE TEMP TABLE z(a int)",
                     "SET TRANSACTION READ ONLY; SELECT nextval('s_id_seq')", "SELECT 1; SET TRANSACTION READ ONLY; SET TRANSACTION READ WRITE",
                     "SET transaction_read_only = on; INSERT INTO lone(a) VALUES(1)"], ONE_BLOCK),
    **dict.fromkeys(["COPY p TO STDOUT WITH (ENCODING 'nosuch')",
                     "LOAD 'nosuch'"], SERVER),
    "CREATE TABLE z(a int REFERENCES q); ALTER TABLE z DROP CONSTRAINT z_a_fkey1": "PostgreSQL gives a foreign key to a partitioned table more constraints, whose names are not followed",
    "CREATE CONSTRAINT TRIGGER ct AFTER INSERT ON lone FOR EACH ROW EXECUTE FUNCTION trf(); ALTER TABLE lone DROP CONSTRAINT ct": "the constraint of a constraint trigger is not followed",
    "CREATE TABLE z(id serial); DROP SEQUENCE z_id_seq CASCADE; INSERT INTO z DEFAULT VALUES": "the NOT NULL columns of a new table are not checked in INSERT",
    "PREPARE s1 AS UPDATE p SET t=$1 WHERE id=$2; EXECUTE s1('x', 'y')": "only the types that PREPARE lists are compared with the values",
    "PREPARE s1 AS SELECT * FROM lone; ALTER TABLE lone ADD COLUMN c int; EXECUTE s1": "whether the result of a prepared statement changed is not checked",
    "EXPLAIN SELECT id FROM p WHERE id=$1": "a parameter without PREPARE stands for a value that the application gives",
    "EXPLAIN CREATE TABLE p AS SELECT 1 AS a": "what EXPLAIN would create is not checked",
    "CREATE UNIQUE INDEX ON p(t)": DATA,
    "UPDATE p SET id=999999 WHERE id=2999": DATA,
    "INSERT INTO p(id) VALUES(1) ON CONFLICT(u) DO UPDATE SET t='z'": DATA,
    "SELECT currval('s_id_seq')": "depends on the session",
    "CLUSTER p": "the snapshot does not say which index a table was clustered on",
    "ALTER TABLE lone OF comp": "the columns are not compared with the type",
    "ALTER PUBLICATION gpub ADD TABLE pubt": "the snapshot does not say how a table came into a publication",
    "CREATE TABLE z(a int REFERENCES z(a))": "a foreign key of a new table to itself is not checked",
    "CREATE EXTENSION plpgsql": "the snapshot leaves plpgsql out",
    "ALTER TABLE p SET (timescaledb.compress)": "the parameter may belong to an installed extension: the report warns (test_refused_calls.py)",
    "DROP VIEW vj; ALTER TABLE f ALTER y TYPE bigint; CREATE VIEW vj AS SELECT p.id,f.y FROM p JOIN f ON f.p_id=p.id; ALTER TABLE f ALTER y TYPE numeric": MAYBE,
    "MERGE INTO lone l USING f ON false WHEN NOT MATCHED THEN INSERT(b) VALUES(1)": DATA,
    "CREATE TABLE z(a money DEFAULT 'x')": "constants are read only for the common types",
    "SELECT * FROM p WHERE id=ANY('{1,x}')": "the elements of an array constant are not read",
    "SELECT * FROM p WHERE id IN ('3000000000',5)": "with other numbers in the list the constant is read as their common type",
    "SELECT '1e400'::float8": "the range is only checked for whole numbers",
    "SELECT nope FROM jsonb_array_elements('[1]') x": "the columns of a function in FROM are not known",
    "SELECT 1 FROM lone JOIN g2.lone ON lone.a=zz": "two tables with the same name and no alias",
    "CREATE TABLE zt(a serial[])": "arrays of serial",
    "CREATE TABLE zt(a int4, b int8, c float8, d bool, e timestamptz, f bpchar, g \"char\", h name, i oid, j regclass, k xid8, l tsvector, m int4range, n int4multirange, o record)": "pseudo-types",
    "CREATE TYPE zz AS RANGE (subtype=int4); CREATE TABLE zt(a zz, b zzmultirange, c zz_multirange)": "names of multirange types are not checked",
    "CREATE FUNCTION zf(a p.nope%TYPE) RETURNS int LANGUAGE sql AS 'SELECT 1'": "%TYPE is not followed",
    "CREATE TABLE z PARTITION OF q FOR VALUES FROM (200) TO (300); DROP TABLE z; CREATE TABLE z2 PARTITION OF q FOR VALUES FROM (250) TO (400)":
        "the foreign key to the parent also holds a partition that the script creates",
    "CREATE TABLE n(a text) PARTITION BY RANGE(a); CREATE TABLE n1 PARTITION OF n FOR VALUES FROM ('a') TO ('m'); CREATE TABLE n2 PARTITION OF n FOR VALUES FROM ('b') TO ('z')":
        "the order of texts depends on the collation",
    **dict.fromkeys(["INSERT INTO lone(a,b) SELECT 'x',1 UNION SELECT 'y',2", "SELECT 1 UNION SELECT 'x'",
                     "SELECT id FROM p UNION SELECT 'x'", "SELECT NULL UNION SELECT NULL UNION SELECT 1",
                     "CREATE TABLE z PARTITION OF q FOR VALUES FROM (10+90) TO (300)"], TYPES),
    **dict.fromkeys(["CREATE AGGREGATE zz(int)(sfunc=nosuch, stype=int)",
                     "CREATE OPERATOR = (leftarg=text,rightarg=int,function=int4eq)", "SELECT lower(e::text), md5(t), digest(t,'md5') FROM p LIMIT 1",
                     "SELECT crypt('a',gen_salt('md5'))"], ARGUMENTS),
    **dict.fromkeys(["INSERT INTO vw(t) VALUES('x')", "INSERT INTO upv(b) VALUES(1)"], VIEW),
    'CREATE TABLE z AS SELECT current_date, now(), extract(year FROM now()), \'a\'::text, 1::int, NULL::int4 AS n4, EXISTS(SELECT 1), nullif(1,2), greatest(1,2), row(1,2) AS r; SELECT "current_date",now,extract,text,int4,n4,"exists","nullif",greatest FROM z': "pseudo-types",
    'SELECT count(p), count(p.*), row_to_json(p), to_jsonb(p.*) FROM p': "what GROUP BY requires is not checked",
    'CREATE CAST (en AS int) WITH INOUT; SELECT 1 FROM p WHERE e::int=1': DATA,
    "SELECT * FROM p WHERE to_tsvector(t) @@ to_tsquery('a') OR t % 'a'": "operators other than comparisons and LIKE are not checked",
    "CREATE TABLE n(a timestamptz) PARTITION BY RANGE(a); CREATE TABLE n1 PARTITION OF n FOR VALUES FROM ('2025-01-01') TO ('2025-02-01'); CREATE TABLE n2 PARTITION OF n FOR VALUES FROM ('2025-02-01 00:00+03') TO ('2025-03-01')":
        "depends on the time zone of the session",
    **dict.fromkeys(["ALTER TYPE en ADD VALUE 'c'; INSERT INTO p(id,e) VALUES(99999,'c')", "ALTER TYPE en ADD VALUE 'c'; SELECT 1 FROM p WHERE e='c' LIMIT 1",
                     "ALTER TYPE en ADD VALUE 'c'; ALTER TABLE p ALTER e SET DEFAULT 'c'", "ALTER TYPE en ADD VALUE 'c'; ALTER TABLE p ADD CHECK (e<>'c') NOT VALID",
                     "ALTER TYPE en ADD VALUE 'c'; CREATE INDEX ON p(id) WHERE e='c'"], ONE_TRANSACTION),
    **dict.fromkeys(["ALTER TABLE p ADD COLUMN id2 bigint; UPDATE p SET id2=id WHERE id<10; ALTER TABLE p ALTER id2 SET NOT NULL", "ALTER TABLE p ADD COLUMN x int NOT NULL",
                     "ALTER TABLE s ALTER id DROP DEFAULT; DROP SEQUENCE s_id_seq; ALTER TABLE s ALTER id ADD GENERATED BY DEFAULT AS IDENTITY; INSERT INTO s(a) VALUES(1)",
                     "SELECT (SELECT max(o.id) FROM f) FROM p o", "SELECT id/0 FROM p LIMIT 1", "ALTER SEQUENCE s_id_seq MAXVALUE 10"], DATA),
    **dict.fromkeys(["SELECT 1/0", "SELECT id FROM p WHERE ts > now() - '30 dayz'::interval",
                     "SELECT id FROM p WHERE extract(nosuch FROM ts)=1"], "what a function, an interval or a division by a constant 0 gives is not worked out"),
    **dict.fromkeys(["SELECT array_append(ARRAY[1],'x') FROM p", "SELECT ts::date+'1 day' FROM p LIMIT 1", "SELECT '1 day'-ts FROM p", "SELECT sum('5')"], TYPES),
    **dict.fromkeys(["SELECT p.* FROM p TABLESAMPLE nosuch(1)"], "a sampling method is a function, which an extension could have added: the report warns"),
    **dict.fromkeys(["SELECT p.id, count(*) FROM p GROUP BY p", "SELECT f2.u, count(*) FROM p LEFT JOIN f2 USING(u) GROUP BY p.u"],
                    "GROUP BY of a whole row, or of a column with the same name in another table"),
    **dict.fromkeys(["SELECT p.id FROM p LEFT JOIN f ON f.p_id=p.id WHERE p.id>5 FOR UPDATE LIMIT 1", "SELECT p.id FROM p LEFT JOIN (SELECT p_id FROM f) f ON f.p_id=p.id FOR UPDATE",
                     "SELECT id FROM (SELECT DISTINCT id FROM p) s FOR UPDATE"], "FOR UPDATE is not followed into subqueries, nor what a WHERE leaves of an outer join"),
    **dict.fromkeys(["CREATE TABLE z(a serial, b int); CREATE TABLE zc(a int, b int); ALTER TABLE zc INHERIT z", "CREATE TABLE z(d dom NOT NULL); CREATE TABLE zc(d dom); ALTER TABLE zc INHERIT z"],
                    "constraints and children of a parent that the script creates or changes"),
    **dict.fromkeys(["CREATE DOMAIN zd AS int CHECK (VALUE)", "INSERT INTO lone(a) VALUES(max(1))"],
                    "expressions of domains, and aggregates in VALUES"),
    **dict.fromkeys(["SELECT date_trunc('nosuch', ts) FROM p",
                     'SELECT json_build_object(1) FROM p',
                     'SELECT nextval(5)',
                     "SELECT pg_total_relation_size('nosuch')"], VALUES),
    **dict.fromkeys(["SELECT lag(id, 1, 'x') OVER (ORDER BY id) FROM p",
                     "SELECT array_position(y, 'zz') FROM ucc"], TYPES),
    **dict.fromkeys(['SELECT gen_random_uuid(1)',
                     "SELECT digest(id, 'sha256') FROM p"], ARGUMENTS),
    **dict.fromkeys(['SELECT tkf(f) FROM f'], ARGUMENTS),
    **dict.fromkeys(['UPDATE p SET u = length(t), t = upper(t)',
                     'CREATE UNIQUE INDEX zi ON p(lower(t)); ALTER TABLE p ADD CONSTRAINT zc UNIQUE USING INDEX zi'], DATA),
    **dict.fromkeys(["CREATE FUNCTION zf(a int) RETURNS int LANGUAGE sql AS 'SELECT a'; CREATE FUNCTION zf(a text) RETURNS int LANGUAGE sql AS 'SELECT 1'; DROP FUNCTION zf",
                     'CREATE INDEX zi ON ONLY m0(b); CREATE INDEX z1 ON ONLY m1(c); ALTER INDEX zi ATTACH PARTITION z1',
                     'CREATE TABLE z(a int NOT NULL, b int, PRIMARY KEY(b)); ALTER TABLE q ATTACH PARTITION z FOR VALUES FROM (300) TO (400)'], SCRIPT),
    **dict.fromkeys(['CREATE VIEW z AS SELECT count(*) FROM p WITH CHECK OPTION'], "whether a new view can be written to is not worked out"),
    **dict.fromkeys(["ALTER VIEW vw ALTER COLUMN nope SET DEFAULT 'x'"], "the columns of a view in ALTER VIEW are not checked"),
    **dict.fromkeys(["CREATE FUNCTION zf() RETURNS int LANGUAGE sql AS 'SELECT ''x'''",
                     "CREATE FUNCTION zf() RETURNS int LANGUAGE sql AS 'SELECT nope FROM p'",
                     "CREATE FUNCTION zf() RETURNS int LANGUAGE sql AS 'SELECT count(*) FROM nosuch'",
                     'CREATE FUNCTION zf() RETURNS int LANGUAGE sql BEGIN ATOMIC SELECT nope FROM p; END',
                     "CREATE FUNCTION zf() RETURNS int LANGUAGE plpgsql AS 'BEGIN RETRUN 1; END'"], BODY),
    **dict.fromkeys(["SET lock_timout = '5s'"], "a server can have settings of its own: the report only warns"),
    "CREATE TABLE z(LIKE lone, a int)": "a column that LIKE brings too",
    "CREATE SEQUENCE zs MAXVALUE 100; ALTER SEQUENCE zs RESTART 200": "the limits of a sequence that the script creates are not kept",
    **dict.fromkeys(["REINDEX INDEX nope"], UNKNOWN),
}


@pytest.fixture(scope="module")
def db(admin_dsn):
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS against_postgres")
        conn.execute("CREATE DATABASE against_postgres")
    dsn = make_conninfo(admin_dsn, dbname="against_postgres")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute((FIXTURES / "against_postgres.sql").read_text(encoding="utf-8"))
    yield dsn
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE against_postgres WITH (FORCE)")


@pytest.fixture(scope="module")
def snap(db):
    return take_snapshot(db, schemas=["g", "g2"], measure_throughput=False)


def _held(conn) -> set[tuple[int, str]]:
    return set(conn.execute("SELECT relation, mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation IS NOT NULL").fetchall())


def _run(dsn: str, script: str) -> tuple[int | None, str, dict[str, int]]:
    """(the index of the statement that fails, its error, the locks the last statement adds)."""
    with psycopg.connect(dsn, options="-c search_path=g", prepare_threshold=None) as conn:     # it would run DEALLOCATE ALL after DDL
        relations = {oid: (name, kind) for oid, name, kind in conn.execute(RELATIONS)}
        before: set[tuple[int, str]] = set()
        for i, stmt in enumerate(parse(script).statements):
            if i:       # by the names that the relations have when the last statement starts
                relations |= {oid: (name, kind) for oid, name, kind in conn.execute(RELATIONS_NOW, [list(relations)])}
            before = _held(conn) if i else set()
            try:
                if stmt.sql.startswith("COPY"):
                    with conn.cursor().copy(stmt.sql) as copy:
                        if "FROM STDIN" not in stmt.sql:
                            list(copy)
                else:
                    conn.execute(stmt.sql)
            except psycopg.Error as error:
                return i, str(error).splitlines()[0], {}
        locks: dict[str, int] = {}
        for oid, mode in _held(conn) - before:
            name, kind = relations.get(oid, ("", ""))
            if kind and kind in "rpvmfS":
                level = next(int(m) for m in LockMode if m.label.replace(" ", "") + "LOCK" == mode.upper())
                locks[name] = max(level, locks.get(name, 0))
        conn.rollback()
    return None, "", locks


def _errors(sa) -> list[str]:
    found = [n.code for part in (sa.locks, sa.impact) if part is not None for n in part.notes if n.severity.value == "error"]
    found += [n.code for n in sa.notes if n.severity.value == "error"]
    return found + [n.code for n in (sa.impact.notes if sa.impact is not None else []) if n.code in {"DROP_REFERENCED", "TRUNCATE_REFERENCED"}]


def _codes(sa) -> set[str]:
    return {n.code for n in sa.locks.notes}


@pytest.mark.parametrize("script", STATEMENTS, ids=range(1, len(STATEMENTS) + 1))
def test_the_report_and_postgres_agree(db, snap, script):
    failed, error, locks = _run(db, script)
    analysis = analyze_script(script, snap, search_path=["g"])
    reported = [_errors(sa) for sa in analysis.statements]
    before = reported if failed is None else reported[:failed]
    assert not any(before), f"PostgreSQL runs it: {before}"
    if failed is not None:
        assert bool(reported[failed]) != (script in NOT_REPORTED), f"{error}; reported: {reported[failed]}"
        if NOT_REPORTED.get(script) == UNKNOWN:
            assert unchecked_statements(analysis)
        if NOT_REPORTED.get(script) == ONE_TRANSACTION:
            assert "NEW_ENUM_VALUE" in _codes(analysis.statements[failed])
        if NOT_REPORTED.get(script) == MAYBE:
            assert "COLUMN_MAY_BE_IN_USE" in _codes(analysis.statements[failed])
        return
    assert script not in NOT_REPORTED
    if unchecked_statements(analysis):
        return
    listed = {lock.table: lock.level for lock in analysis.statements[-1].locks.tables} if analysis.statements[-1].locks else {}
    missing = {name: level for name, level in locks.items() if listed.get(name, 0) < level}
    assert not missing


def test_every_exception_is_still_a_statement():
    assert set(NOT_REPORTED) <= set(STATEMENTS)


def test_the_files_of_a_ci_run_share_what_the_script_did(tmp_path, snap):
    (tmp_path / "1.sql").write_text("CREATE TABLE g.fresh (id int PRIMARY KEY); ALTER TABLE g.lone ADD COLUMN later int;", encoding="utf-8")
    (tmp_path / "2.sql").write_text("CREATE TABLE g.child (id int REFERENCES g.fresh); ALTER TABLE g.lone ADD COLUMN later int;", encoding="utf-8")
    (tmp_path / "3.sql").write_text("DROP TABLE g.fresh; ALTER TABLE g.lone DROP COLUMN later;", encoding="utf-8")
    report = run_ci(["1.sql", "2.sql", "3.sql"], tmp_path, Config(), snap, None)
    assert [[_errors(sa) for sa in f.analysis.statements] for f in report.files] == [[[], []], [[], ["ALREADY_EXISTS"]], [["DEPENDENTS_EXIST"], []]]


@pytest.mark.parametrize("sql", ["DROP TABLE p CASCADE", "DROP TYPE en CASCADE", "ALTER TABLE p DROP COLUMN id CASCADE"])
def test_an_older_snapshot_does_not_know_what_a_cascade_drops(snap, sql):
    old = dataclasses.replace(snap, dependencies=None)
    analysis = analyze_script(sql, old, search_path=["g"])
    assert "DEPENDENTS_UNKNOWN" in _codes(analysis.statements[0]) and unchecked_statements(analysis)
    assert analysis.risk.level.value != "green"
    assert not unchecked_statements(analyze_script(sql, snap, search_path=["g"]))


def test_after_a_statement_with_an_unknown_effect_a_refusal_is_only_possible(snap):
    drop = "ALTER TABLE lone DROP COLUMN no_such_column"
    assert _errors(analyze_script(drop, snap, search_path=["g"]).statements[0]) == ["DOES_NOT_EXIST"]
    after = analyze_script(f"DO $$ BEGIN PERFORM 1; END $$; {drop}", snap, search_path=["g"]).statements[1]
    note = next(n for n in after.locks.notes if n.code == "DOES_NOT_EXIST")
    assert note.severity.value == "warning"


def test_what_a_cascade_drops_is_listed(snap):
    sa = analyze_script("DROP TABLE p CASCADE", snap, search_path=["g"]).statements[0]
    note = next(n for n in sa.locks.notes if n.code == "CASCADE_DROPS_DEPENDENTS")
    assert "g.vj" in note.message and "g.mv" in note.message
    assert any("f_fk" in reason for lock in sa.locks.tables for reason in lock.reasons)       # foreign keys: next to the lock on their table
