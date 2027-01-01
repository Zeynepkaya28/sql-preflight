# Changelog

## 0.4.66

### Security

- **On Windows, `preflight snapshot --redact '*'` could keep every sampled value.** The `*` became the names of the files in the current directory: with one file there the command succeeded and removed nothing, with more it failed. If you
  made a snapshot like that on Windows and shared it, take it again. Values of `--redact`, `--dsn` and other options that are not paths are no longer changed.
- `--redact` warns about a pattern that matches no column.

## 0.4.65

Tagged but not published to PyPI or ghcr.io; 0.4.66 has all of it.

### Fixed

- **Missing locks**: the tables of a query that a built-in function gets as a text (`query_to_xml()`, `table_to_xml()`, `schema_to_xml()`, `ts_stat()`, ...) were not listed, and `preflight gate` said "go". A constant is read now; anything
  else makes the locks unknown. The sequence of `setval(pg_get_serial_sequence('t', 'id'), ...)` is listed too.
- **A false error**: calling the constructor of a range type that the script creates (`CREATE TYPE r AS RANGE ...; SELECT r(1, 2)`).
- More statements that PostgreSQL refuses: actions of `ALTER TABLE` and constraints that a foreign table cannot have, a subquery in an argument of `CALL`, and collations and dictionaries that do not exist in `'x'::regcollation` and
  `'x'::regdictionary`.

## 0.4.64

### Added

- **More names that do not exist** are now an error: collations, languages, foreign servers and wrappers, access methods, extended statistics, text search configurations and dictionaries. They need a new snapshot; with an older one
  they stay as they were.
- **`CALL` and named arguments are checked**: the number, names and types of the arguments (`CALL p('x')`, `make_interval(dayz => 5)`), also of procedures and functions that the script creates, renames or drops.
- **`EXECUTE` of a constant is read** like any other statement in `DO` blocks, functions and triggers, also when the text is put together from constants with `||`, `concat()`, `format()`, `quote_ident()` and `quote_literal()`. An
  `EXECUTE` of a variable still makes the locks unknown.
- `CREATE FOREIGN TABLE` is analyzed: its names, columns and locks, constraints that a foreign table cannot have, and a partition of a table with a unique index.
- `CREATE OR REPLACE` of a function or procedure that removes the `DEFAULT` of a parameter, and a constant that is not a label of the enum that a function of the database takes, are reported.

### Fixed

- **A missed warning**: `RETURN QUERY EXECUTE` in a function was not recognized as dynamic SQL, so its locks were not called unknown.
- **False errors**: the options of `ALTER TEXT SEARCH DICTIONARY`, `ALTER OPERATOR` and `CREATE TYPE ... AS RANGE` were read as the names of types.

## 0.4.63

### Added

- **`DO` blocks, `CALL` and volatile functions are read.** The tables that their statements lock are listed, with the triggers and foreign keys behind them, also for procedures with parameters and functions that the script
  creates. Until now their locks were "unknown" and `preflight gate` never said "go". A schema change inside such code is listed with its locks; the statements after it are still judged by the schema before it
  (`CHANGES_NOT_FOLLOWED`, "not fully checked"). Dynamic SQL and other languages still cannot be read.
- **Names that do not exist** are now an error: tables, views, schemas, sequences in `nextval()`, procedures, aggregates, publications, event triggers and extensions. Tables and schemas need a new snapshot; with an older
  one they stay as they were.
- More statements that PostgreSQL refuses: `CALL` of a function and `DROP PROCEDURE` of one, a trigger whose function does not return `trigger`, an event trigger for an event that does not exist, `USING` or `WITH CHECK` in a
  policy that cannot have it, `ALTER FOREIGN TABLE` and `COMMENT ON DOMAIN` of something else, `OWNED BY` and `SET SCHEMA` of a sequence that belongs to a column, `MERGE` that updates a generated column.

- **Durations with the default speeds show two figures**: `~2 s on a fast server, at most ~16 s` instead of only the upper bound, in the report, in the risk reason and for transactions (JSON: `fast_seconds`). The first one uses
  the speeds measured in the benchmark (NVMe disk, data in memory); it is a typical value and no lower bound. The risk level still uses the upper bound, and measured or configured speeds work as before.

### Fixed

- **Missing locks**: writing to a partition that the script created or attached also locks its parent, and fires the parent's row triggers. An
  `INSERT` into a table that the same statement also reads locks the tables that inherit from it.
- **False errors**: `DROP COLUMN` after `DROP PUBLICATION` or `ALTER PUBLICATION ... DROP / SET TABLE` had taken the column out of the publication; `DROP SEQUENCE` when a default uses it only as text
  (`nextval('s'::text)`); an open cursor whose table was renamed, after a new table took the old name.
- Columns in the column list or `WHERE` of a publication that the script makes cannot be dropped: that was not reported.
- A function with its own `SET search_path` that the script creates is read with that path.

### Changed

- **The command line speaks the computer's language**: Turkish on a Turkish system, English on any other; it was always Turkish. `--lang`, `PREFLIGHT_LANG` and `lang` in `.preflight.toml` choose one as before. Set one of them on a build
  server that should keep Turkish: its system language is usually not set, so it now gets English.
- **`preflight ci` and `preflight gate` can give another answer**: "go" for a `DO` block, `CALL` or volatile function whose locks are now known and harmless, "wait" for one that takes a heavy lock, and an error for a name
  that does not exist.

## 0.4.62

### Fixed

- **A lock that a trigger takes with a statement of its own was missing**, and `preflight gate` could say "go". `TRUNCATE`, `LOCK TABLE`, `REFRESH MATERIALIZED VIEW`, `ALTER TABLE`, `CREATE INDEX`, `DROP` and
  others inside a trigger or function are now listed with the tables they lock, `CASCADE` included, and count for the gate (`STRONG_LOCK_IN_FUNCTION`).
- **After `ALTER TYPE t RENAME TO t_old; CREATE TYPE t ...` the new type was described with the columns and labels of the old one**: `DEPENDENTS_EXIST` for `DROP TYPE t_old` after every column was moved, and
  `INVALID_VALUE` for a label that only the new enum has. Renamed and moved types are now followed, with the columns, domains, functions and views that use them.
- **Names with a dot** (`"users.idx"`, `"my.table"`, `"a.b"`) were split at the last dot: `DROP INDEX`, `REINDEX INDEX`, `CLUSTER ... USING`, `USING INDEX`, `DROP TRIGGER`, `DROP TYPE` and columns were "not in the
  snapshot", without the lock, or a false error.
- **Two unique keys on the same columns**: the snapshot now says which one a foreign key depends on, so dropping the other one no longer gives `CONSTRAINT_MAY_BE_REFERENCED` or `CASCADE_DROPS_FOREIGN_KEYS`. `DROP INDEX`
  of such an index was not reported when it fails, nor the table that `CASCADE` locks. With an older snapshot the answer is still "may".
- **`WILL_FAIL_NOT_NULL` and `WILL_FAIL_NULLS` were errors for tables without rows**: those without statistics, and those that the script empties first (`TRUNCATE`, `DELETE` without `WHERE`). When it is not known
  whether there are rows, it is now a warning: `MAY_FAIL_NOT_NULL`, `MAY_FAIL_NULLS`. `serial`, identity columns and domains with a default have one, `DEFAULT NULL` does not.
- **`preflight rollback` wrote a script that failed**
  - for changed columns of a type without `=` (`json`, `xml`, `point`, ...); for `box` and `circle` the guard compared only the area.
  - when the values of a unique column move from row to row (`SET pos = pos - 1`): the rows are now written back in an order that works, and deferrable constraints are deferred. Where that cannot be worked out
    (expression indexes, exclusion constraints), the plan says so (`ROLLBACK_UNIQUE_ORDER`).
- **`preflight rollback` stopped with a `KeyError`** for a column that the script adds or renames first. It now refuses that statement with the reason (`ROLLBACK_COLUMN_UNKNOWN`, `ROLLBACK_COLUMN_CHANGED`), also when a
  rename would have made it back up another column. A column that the script changes later is a warning.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**: one whose trigger takes a heavy lock, and one that PostgreSQL refuses because of a renamed type or a name with a dot.
- Take a new snapshot for the exact answer about two unique keys on the same columns; older snapshots can still be read.

## 0.4.61

### Added

- **A table that the script renames or moves to another schema is followed.** After `ALTER TABLE t RENAME TO t_old` the report said that `t_old` is not in the snapshot: no rows, no duration, no cascade,
  triggers, partitions or sequences. They are now the ones of `t`, also after `SET SCHEMA`, `ALTER SCHEMA ... RENAME` and swaps, and the same holds for views and materialized views. `EXPLAIN` on production
  uses the name that production has.
- The comparison with PostgreSQL 18 now has 5,600 statements and scripts.
- A foreign key to a column without a unique key, `ON CONFLICT` without one and `REFRESH MATERIALIZED VIEW CONCURRENTLY` without a unique index are errors for renamed tables and for tables that the script makes, too.

### Fixed

- **After a swap (`t` → `t_old`, `t_new` → `t`), `t` was described with the rows, size and foreign keys of the old table**, and `EXPLAIN` measured the old one. If production has another table of the name that a statement
  uses, the row count is now "not determined", with the reason.
- **`preflight rollback` could back up the wrong table**: the one that has the name on production, although an earlier statement of the script drops or renames it. Such a statement is now refused
  (`ROLLBACK_TABLE_REPLACED`). If a later statement renames or drops a table of the backup, the plan says so.
- **`--verify-data` counted in the wrong table** in the same case, and could say that there are no duplicates although there are. The check is now `DATA_NOT_VERIFIED`.
- `EXPLAIN` of a query on a table that the script dropped or renamed before was not reported.
- `SELECT ... INTO t` and `EXPLAIN ANALYZE CREATE TABLE t AS ...` were errors after `t` was dropped or renamed.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it. `preflight rollback` refuses some scripts it accepted before
  (`ROLLBACK_TABLE_REPLACED`).

## 0.4.60

### Fixed

- **A foreign key that the script changes had its old effect in the report.** After `DROP CONSTRAINT fk` and `ADD CONSTRAINT fk ... ON DELETE SET NULL`, a `DELETE` was still said to delete the rows of the
  other table if that was what the old key did. Keys that the script adds were missing from the cascade altogether, also for `TRUNCATE ... CASCADE`.
- **A table that the script drops or renames and makes again** (`DROP TABLE t; CREATE TABLE t ...`) was described with the rows, size and foreign keys of the old one.
- **`DROP TABLE` of a table with a foreign key to a partitioned table** did not list the partitions, which PostgreSQL locks with ACCESS EXCLUSIVE.
- Missing locks: the referenced table when rows are written to a table whose foreign key the script added, and the sequence in `CREATE TABLE ... AS SELECT nextval(...)`.
- Valid scripts reported as errors: `WITH ... SELECT INTO` that writes through a view, `DROP FUNCTION IF EXISTS f(int)` followed by a call of `f()`, `DROP TABLE q` after `DROP TABLE` of one of its partitions
  with `CASCADE`, `ALTER TABLE ONLY ... SET NOT NULL` on a column that is `NOT NULL` already.
- Creating a view, default or policy that calls a function no longer turns the errors of the statements after it into warnings: the function does not run.

### Added

More statements that PostgreSQL refuses are reported before you run them. The comparison with PostgreSQL 18 now has 5,400 statements and scripts.

- **Partitions** are followed through the script: their columns, constraints, identity columns and the names of their indexes. Changes that only the parent allows, `ATTACH PARTITION` of a table with an
  identity column or without the generated column of the parent, `DETACH PARTITION` of something that is not a partition.
- **Functions** that the script makes: `DROP FUNCTION` while a view, default, `CHECK`, index, trigger or policy uses it, a call after it was dropped or renamed, `SELECT` of a procedure.
- Foreign keys with `PERIOD`, writes in `WITH` or `COPY` on a table with rules, `INSERT ... SELECT *` with the wrong number of columns, tables that a publication has already.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

## 0.4.59

### Fixed

- **The table that a `WITH` writes to was taken for a new one** in `CREATE TABLE n AS WITH d AS (DELETE FROM t ... RETURNING ...)`: the lock on `t` was missing, and the statements after it
  were not checked against the real table. With `SELECT ... INTO` only the second was the case.
- `WITH t AS (SELECT * FROM t) SELECT * FROM t` did not count as reading the table `t`, so its lock was missing. The name of a `WITH` now also ends with its query.
- The lock on the referenced table was missing for `ALTER CONSTRAINT ... [NOT] ENFORCED` on a foreign key that the script made.
- A function of `information_schema` was reported as missing.

### Added

More statements that PostgreSQL refuses are reported before you run them. The comparison with PostgreSQL 18 now has 5,100 statements and scripts.

- **Tables that inherit in the script**: columns, defaults, `NOT NULL` and `CHECK` constraints are followed from parent to child. Dropping, renaming or changing an inherited one, `ONLY` on a parent with children,
  `INHERIT` when the child lacks a constraint or has another condition, and dropping a parent without `CASCADE`.
- **Materialized views**: `REFRESH ... CONCURRENTLY` without a usable unique index or before the first `REFRESH`, and reading one that was made `WITH NO DATA`.
- **Types and domains**: dropping one that a table, view or type of the script uses, a constraint of a domain that is not there, an attribute that a composite type does not have
  (`(address).nosuch`, `SET address.nosuch = ...`), `ALTER DOMAIN` on something that is not a domain.
- **Queries**: `WITH RECURSIVE` that PostgreSQL does not run, a `WITH` that writes below the top level, `DISTINCT` with `OVER`, `FILTER` on a function that is not an aggregate, frames of a window,
  `GROUPING` of a column that is not grouped, `VALUES` rows whose types do not go together, `TABLESAMPLE`, `IS JSON`, `MERGE` with a `WHEN` that is never reached.
- **PostgreSQL 18**: statistics and publications on virtual generated columns, columns that a generated column of the script reads, `VALIDATE CONSTRAINT` on a `NOT ENFORCED` constraint, a primary key on a column whose
  `NOT NULL` is `NOT VALID`.
- An open cursor is also followed through the views it reads (`TABLE_IN_USE`, a warning).

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.
- The snapshot now has the names of the constraints of domains and whether a materialized view has data. With an older snapshot nothing is said about those; take a new one.

## 0.4.58

### Added

More statements that PostgreSQL refuses are reported before you run them. The comparison with PostgreSQL 18 now has 4,400 statements and scripts.

- **Cursors, prepared statements and savepoints** are followed through the script: one that was closed or ended with its transaction, a name that is taken, the wrong number of values for
  `EXECUTE`, `WHERE CURRENT OF` before the first `FETCH`, reading a `NO SCROLL` cursor backward. A name that the script never made is a warning, because the session may have it.
- **Changing a table that an open cursor reads** (`ALTER TABLE`, `DROP TABLE`, `TRUNCATE`, `CREATE INDEX`, `CLUSTER`, `REFRESH MATERIALIZED VIEW`): `TABLE_IN_USE`.
- **Transactions**: a write in a `READ ONLY` transaction (`READ_ONLY_TRANSACTION`), the isolation level after the first query, `SET CONSTRAINTS` for a constraint that is not there or not `DEFERRABLE`.
- **Options of `COPY`, `EXPLAIN`, `VACUUM`, `ANALYZE`, `CLUSTER` and `REINDEX`** that do not exist, have a wrong value or do not go together; the columns that `COPY` and `ANALYZE` name;
  `COPY ... FREEZE` into a table that the transaction neither created nor truncated.
- **Constraints of a table that the script creates**, also with the names PostgreSQL chooses (`t_a_check`, `t_a_not_null`, `t_a_fkey`): dropping one that is not there, a second primary key,
  `DROP NOT NULL` on a primary key or identity column, `ALTER CONSTRAINT` on one that is not a foreign key.
- Sequences and indexes used like tables, `DROP SEQUENCE` for the sequence of an identity column, `DROP TYPE` for the row type of a table, `INHERIT` in a circle, `SHOW` of an unknown setting.

### Fixed

- `EXPLAIN (ANALYZE off) INSERT ...` was treated as if it ran the statement.
- The name of a second foreign key on the same column (`t_a_fkey1`): its lock on
  the other table was missing when it was dropped.
- ACCESS SHARE on the sequence of a `serial` column when `INHERITS`, `PARTITION OF` or `LIKE ... INCLUDING DEFAULTS` copies its default.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

## 0.4.57

### Fixed

- **Scripts that PostgreSQL runs were reported as errors** when they used something that belongs to a table. The tool now follows the indexes and sequences of a table, and gives them the names
  PostgreSQL gives them. These no longer produce an error:
  - dropping a table, materialized view, column or constraint and creating it again together with its index or sequence (`DROP MATERIALIZED VIEW mv; CREATE MATERIALIZED VIEW mv ...;
    CREATE UNIQUE INDEX mv_i ON mv (id)`),
  - using a name that PostgreSQL chose: `t_a_idx`, `t_pkey`, `t_a_key`, `t_id_seq` (`CREATE INDEX ON t (a); DROP INDEX t_a_idx`),
  - renaming a constraint together with its index, `ADD CONSTRAINT ... USING INDEX`, and `SET SCHEMA`, which takes the indexes and sequences along,
  - `ALTER TRIGGER ... RENAME` and `ALTER RULE ... RENAME`, followed by the new name,
  - `SAVEPOINT` and `ROLLBACK TO` in a script without `BEGIN` (the migration tool opened the transaction),
  - a new type and a new default for a column in one `ALTER TABLE`,
  - `CREATE SEQUENCE` with the name of a sequence that was dropped before,
  - adding a constraint again after it was dropped along with a column, a key or a table (`DROP TABLE p CASCADE; CREATE TABLE p ...; ALTER TABLE f ADD CONSTRAINT f_fk ...`),
  - a foreign key to a table whose primary key was renamed,
  - `ADD COLUMN IF NOT EXISTS` for a column that is there, on a table whose row type is used elsewhere,
  - `ALTER INDEX ... RENAME` with the name of a table or sequence, which PostgreSQL accepts.
- An unqualified name after the first table of that name was dropped: the next schema of `search_path` is now looked at.
- Locks missing from the report: ACCESS EXCLUSIVE on the referenced table when a script drops a foreign key that it added itself, or the table that has it; on the sequences of a table that
  moves with `SET SCHEMA`; and on a sequence renamed with `ALTER INDEX` (SHARE UPDATE EXCLUSIVE was reported).

### Added

More statements that PostgreSQL refuses are reported before you run them. The comparison with PostgreSQL 18 now has 3,800 statements and scripts.

- **`SET` with a value the setting cannot have** (`SET lock_timeout = '5sec'`: the unit is `s`), and settings that a session cannot change. A name that PostgreSQL 18 does not have
  (`lock_timout`) is a warning, because a server can have settings of its own.
- `CREATE TABLE` that contradicts itself: a column that is both `NULL` and `NOT NULL`, two constraints with one name, the name of a system column (`ctid`), `ON COMMIT` on a table that is not
  temporary, an `UNLOGGED` partitioned table, foreign keys between temporary and permanent tables, `ON DELETE SET NULL` for a column outside the key.
- Queries: a `WITH` name given twice, a `WITH` statement without `RETURNING` whose result is read, `ORDER BY` with an expression after `UNION`, columns in `LIMIT`, window frames that lack an
  `ORDER BY`, rows of different lengths that are compared, `UPDATE t SET t.a = ...`, and `MERGE ... INSERT` with too few values.
- What a script made itself: `CREATE OR REPLACE VIEW` that drops or moves a column of a view from the same script, and materialized views that are used like tables or views.
- `CREATE INDEX`, `CREATE TRIGGER`, `CREATE POLICY` and `CREATE RULE` on a table that the script dropped, and renaming a constraint or relation to a name that is taken.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

## 0.4.56

**Take a new snapshot.** With an older one every `TYPE_MISMATCH` is only a warning, because older snapshots do not say whether the database has casts to its enums (see "Fixed").

### Added

More statements that PostgreSQL refuses are reported as errors before you run them. 510 measured statements were added to the comparison with PostgreSQL 18, and about 30,000 random calls,
operators, casts and indexes were compared once. The tool now knows PostgreSQL 18's own functions, operators, casts and operator classes.

- **Functions called with the wrong arguments** (`upper(5)`, `round(float8, int)`, `max(boolean)`), also functions of the database and of the script, and quoted constants that are not a value of
  the argument's type. What a function returns is now known too, so `lower(t) = 5` and `extract(year FROM ts) = 'x'` are found.
- **Casts, operators and assignments that do not exist**, for all of PostgreSQL's types instead of the common ones (`ts::int`, `json * 2`, a `text[]` for an enum array).
- **Indexes and keys**: a type without an operator class for the access method (`NO_OPERATOR_CLASS`), options, sort orders, `INCLUDE` and `UNIQUE` that the method does not have
  (`NOT_SUPPORTED`), unknown or invalid storage parameters (`WRONG_OPTION`), `WITHOUT OVERLAPS`, partition keys, and `USING INDEX` with an unsuitable index that the script made.
- **Other statements**: privileges an object does not have in `GRANT`, `COMMENT ON` something of another kind or that is not there, and parts that do not go together in `CREATE STATISTICS`,
  `RULE`, `TRIGGER` (`WHEN`, transition tables), `FUNCTION` and `PUBLICATION`; `CREATE OR REPLACE VIEW` that changes the type of a column; `ON CONFLICT` without a matching key on a table
  the script creates.

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

### Fixed

- With a cast of your own to an enum (`CREATE CAST (varchar AS status) ... AS IMPLICIT`), `UPDATE t SET status = some_varchar` was reported as an error although PostgreSQL runs it. It is now a
  warning.
- A generated column or index with `timestamptz::text` or `date_trunc('day', timestamptz)` was not reported as not `IMMUTABLE`.
- Locks missing from the report: SHARE ROW EXCLUSIVE on the referenced table when a script makes a foreign key `ENFORCED` again after `NOT ENFORCED`; ACCESS SHARE on the tables of two new indexes in
  `ALTER INDEX ... ATTACH PARTITION`; ROW SHARE instead of ACCESS SHARE for `CREATE VIEW ... FOR UPDATE`.

## 0.4.55

**Take a new snapshot.** With an older one a missing operator (`text + integer`) is only a warning, because it does not say whether the database has such an operator of its own.

### Added

More statements that PostgreSQL refuses are reported as errors before you run them. 700 measured statements were added to the comparison with PostgreSQL 18:

- **Queries whose parts do not go together**: a column that is neither grouped nor aggregated (`NOT_GROUPED`), aggregates and window functions in `WHERE`, `ON`, `GROUP BY` or `SET`
  (`NOT_ALLOWED_HERE`), `DISTINCT` with another `ORDER BY` (`ORDER_BY_DISTINCT`), and `FOR UPDATE` where it is not allowed (`NOT_LOCKABLE`).
- **Conditions that are not boolean, and types that do not go together** in `+ - * / % ||`, `CASE`, `COALESCE`, `sum()` and `avg()` (`TYPE_MISMATCH`).
- **Generated and identity columns**: combinations that are not allowed, expressions that are not `IMMUTABLE` or read another generated column, keys and indexes on `VIRTUAL` columns
  (`COLUMN_STATE`, `NOT_IMMUTABLE`).
- **A new enum value used in the transaction that adds it** (`NEW_ENUM_VALUE`): an error inside `BEGIN`, a warning without it. Duplicate and too long labels are errors too.
- **Sequence options** that contradict each other (`INVALID_OPTION`), and `INSERT` into a new partitioned table without partitions (`NO_PARTITION`).
- **`INHERITS` and `ATTACH PARTITION`**: missing `CHECK` constraints and different types are compared, also for tables that the script creates or changes (`COLUMNS_DIFFER`).

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

### Fixed

- `preflight gate` could say "go" while a transaction held a conflicting lock, if the server's clock was set back at that moment: the transaction then looked too young. How long the gate
  itself sees the same transaction with the lock now counts too.
- `ADD COLUMN` with a `DEFAULT` that does not rewrite the table was not reported as refused when a column of another table has the row type of the table.
- The lock on a sequence that the script puts in a `DEFAULT`, or copies with `LIKE ... INCLUDING DEFAULTS`, was missing from a later `INSERT`.

## 0.4.54

**Take a new snapshot for the new errors.** Older snapshots still work; they lack the names of roles, types, tablespaces and policies and the columns of views, and nothing is reported about those.

### Added

More statements that PostgreSQL refuses are reported as errors before you run them. 850 measured statements were added to the comparison with PostgreSQL 18:

- **Names that are not there**: roles, types, functions, tablespaces and policies (`DOES_NOT_EXIST`), and roles, tablespaces and policies that already exist (`ALREADY_EXISTS`).
- **Partition bounds** that overlap another partition, are empty, or do not fit the partition key (`PARTITION_BOUND`).
- **Columns and aliases in every query**: joins, subqueries, `WITH`, views, `MERGE`, `RETURNING`; also a name that two of the tables have (`AMBIGUOUS_COLUMN`), a name used twice in `FROM`,
  and sides of a `UNION` or subqueries with the wrong number of columns (`COLUMN_COUNT`).
- **`NOT NULL` columns without a default** that an `INSERT` leaves out (`NOT_NULL_MISSING`); only a warning when it depends on whether there are rows to insert.
- **Constants and types**: a constant that is not a value of the column's type or does not fit (`INVALID_VALUE`), and types that cannot be compared or assigned (`TYPE_MISMATCH`; only a warning
  when the database has comparison operators or casts of its own between built-in types).

### Changed

- **`preflight ci` and `preflight gate` can fail on a statement they let pass before**, because it is now known that PostgreSQL refuses it.

### Fixed

- A column whose type is the row type of a table locks that table (ACCESS SHARE); the lock was missing from the report of `CREATE TABLE`, `ALTER TABLE` and `CREATE TYPE`.

## 0.4.53

**Take a new snapshot for event triggers.** Older snapshots still work; the report then says that it has no event triggers.

### Added

- **Functions that a statement runs without naming them** are followed: in column defaults, `CHECK` constraints, domains, generated columns, index expressions,
  partition keys and `WHEN` conditions of triggers. The tables they read and write are in the lock list, their writes in the impact report (`HIDDEN_CALLS_NOT_ANALYZABLE`,
  `EXTENSION_FUNCTION`).
- **Event triggers** are in the snapshot, and the tables that their functions lock in the report of every DDL statement that fires them (`EVENT_TRIGGER_EXTENSION`,
  `EVENT_TRIGGER_MAY_RAISE`, `EVENT_TRIGGERS_NOT_CAPTURED`).

### Changed

- **`preflight gate` can say "unknown" where it said "go"**: a default, a constraint, a trigger or an event trigger runs a function whose body cannot be read.

### Fixed

- **Functions that a trigger's function calls** were only mentioned; what they read and write was missing, and the gate said "go".
- A trigger function with its own `search_path` had its tables looked up with the path of the session.
- `CREATE INDEX`, `REINDEX`, `ANALYZE`, `REFRESH`, `COPY (query) TO` and table rewrites left out the tables that functions in their expressions read.
- `ALTER DOMAIN ... ADD CHECK` on a domain that an array column uses is an error (`COLUMN_IN_USE`).

## 0.4.52

**Take a new snapshot for writes through views.** Older snapshots still work; such writes are then reported as unknown, as before.

### Added

- **Functions that a script breaks without an error** (`FUNCTION_BREAKS`, `FUNCTION_MAY_BREAK`): a body written as a string that uses a table, column, sequence or
  function that the script drops or renames. PostgreSQL gives no error, the function fails the next time it is called.
- **Writes through a view** are followed to the table under it, with its rows, triggers, foreign keys and locks, and through the `INSTEAD OF` triggers and rules of the
  view. A write that the view does not allow is reported as an error (`VIEW_NOT_UPDATABLE`).
- **The partitions a query may lock** are listed for `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `COPY`, `CREATE TABLE AS` and `REFRESH`, and through foreign keys,
  views and triggers. Which ones pruning leaves out is not worked out; they are marked.

### Changed

- **`preflight gate` can say "wait" where it said "go"**: a session that holds only one partition of a table the script queries counts (`PARTITION_MAY_BE_PRUNED`).
- **CI runs that were green can become yellow or red**: functions that would break, and writes that a view does not allow.

### Fixed

- A trigger function with an assignment (`NEW.updated_at := now()`) was reported as not analyzable.
- Triggers, rules and function bodies that the script itself creates or replaces were not taken into account in the statements after them.
- A write to a partition left out the foreign keys declared on the tables above it, and an `UPDATE` of it the lock on its parent.
- **`COPY ... FROM` left out the triggers it fires, the foreign keys it checks and the sequences it uses.** A `COPY` into a view without an `INSTEAD OF INSERT` trigger,
  or into a materialized view, is an error (`COPY_NOT_A_TABLE`).
- A query on a partition that is partitioned itself left out the lock on the tables above it; `ON UPDATE CASCADE` left out the check of the new values.
- A partitioned table whose partitions the script detached was reported as `PARTITIONS_NOT_IN_SNAPSHOT`.
- `CREATE TRIGGER` that a view or materialized view does not take, and `TRUNCATE` triggers `FOR EACH ROW`, are errors.
- A write to a view said `TABLE_NOT_IN_SNAPSHOT` although the view is in the snapshot.
- `ALTER TABLE` subcommands that a view or materialized view does not take (`DISABLE TRIGGER`, `INHERIT`, `SET UNLOGGED`, ...) and `MERGE` into a table with rules are errors.
- `SET UNLOGGED` was shown as `SET UN LOGGED`; other subcommands have their SQL names too.

## 0.4.51

**Take a new snapshot to get the first two points.** Older snapshots still work; what they lack is reported as unknown.

### Added

- **What a `CASCADE` drops, and what blocks a `DROP` without it.** The snapshot has the dependencies between objects (`pg_depend`). `DROP ... CASCADE` of tables,
  columns, types, domains, functions, views and schemas names what goes with it (`CASCADE_DROPS_DEPENDENTS`) and lists the locks; it is no longer "not fully checked".
  Without `CASCADE` the report says that the statement fails (`DEPENDENTS_EXIST`). `ALTER DOMAIN ... ADD CONSTRAINT` lists the tables it scans.
- **Statements that PostgreSQL refuses are reported as errors**: `ALREADY_EXISTS`, `DOES_NOT_EXIST`, `COLUMN_IN_USE`, `NO_UNIQUE_KEY`, `WRONG_OBJECT_KIND`,
  `TOO_MANY_VALUES`, `TOO_FEW_VALUES` and others. Tables, columns, constraints, indexes, types and functions that the script created, renamed or dropped earlier are taken
  into account, also across the files of a `ci` run. After a `DO` block, `CALL` or a volatile function they are only warnings.
- `preflight gate` names the statements that will fail (`STATEMENTS_FAIL`). The verdict is still about locks only.

### Changed

- **CI runs that were green can become red**, when a migration has a statement that fails with the schema of the snapshot. If the statement is right, the
  snapshot is out of date.

### Fixed

- Missing locks: sequences (`nextval`, `setval`, serial and identity columns in `INSERT`, `ALTER TABLE` of such a column, `TRUNCATE ... RESTART IDENTITY`, `DROP TABLE`);
  partitions of a table that `TRUNCATE ... CASCADE` reaches, that a new table references, or in `DROP INDEX`; the tables under a view in `LOCK TABLE`; the tables that rules write;
  the tables a called `STABLE` or `IMMUTABLE` function reads; `COPY (DELETE ... RETURNING) TO`; `DROP INDEX` of an index the script created; the children that `INHERIT` reads.
- Locks that are not taken: on partitions the script detached or dropped, and through foreign keys it dropped, a renamed one included.
- A temporary table was taken for the permanent table of the same name.
- `tests/test_against_postgres.py` runs 940 statements on PostgreSQL 18 and compares the locks and the errors with the report.

## 0.4.50

### Changed

- **`preflight gate` says "not fully checked" in more cases.** A table that is in neither the snapshot nor the script now gives it for
  every statement (`DROP TABLE`, `TRUNCATE`, `RENAME`, triggers, `VACUUM`, `CLUSTER`, `CREATE INDEX`, `SELECT`, `UPDATE`, ...), not
  only for `ALTER TABLE` and `REINDEX`: its foreign keys and partitions are unknown. `DROP ... IF EXISTS` of a table that is missing
  from a schema the snapshot covers stays a "go". A snapshot taken for some schemas only needs the others that the script uses.

### Fixed

- **A `search_path` set by the script was ignored, so an unqualified name could be analyzed as another table** (`SET search_path = other;
  ALTER TABLE child ...` was looked up in `public`). `SET [LOCAL | SESSION]`, `SET SCHEMA`, `RESET`, `DISCARD ALL`, `set_config()`,
  `SET ROLE`, transactions and savepoints are now followed statement by statement, compared with PostgreSQL 18. The row estimates, the shadow database,
  `--verify-data`, `preflight rollback` and CI use the same path. Where it cannot be told which table is meant (a schema that is not in
  the snapshot, a value that is not a constant or that a `DO` block sets, `SET LOCAL` outside a transaction), the result is unknown, and
  `preflight rollback` refuses the statement (`ROLLBACK_SEARCH_PATH`).
- `DROP CONSTRAINT` of a primary key or unique constraint that foreign keys reference: with `CASCADE` the report names the foreign
  keys that are dropped and lists the locks on their tables (`CASCADE_DROPS_FOREIGN_KEYS`); without it, it says that the statement fails
  (`CONSTRAINT_REFERENCED`).
- `ADD COLUMN ... DEFAULT f()` was shown as instant when it was not known whether `f()` rewrites the table. The volatility now comes
  from the snapshot; when it is not there, the duration is unknown.
- Functions that may lock other tables were only reported for `SELECT f()`; now also in `CREATE TABLE AS`, `CREATE MATERIALIZED VIEW`,
  `SELECT INTO`, `COPY (query) TO`, `REFRESH MATERIALIZED VIEW`, `DECLARE CURSOR`, inside views, and in `ALTER TABLE` expressions that are
  evaluated for the rows.
- `REFRESH MATERIALIZED VIEW` and `COPY (query) TO` list the tables they read, those under views included. `COPY` of a view or a
  partitioned table `TO` is reported as an error, as in PostgreSQL (`COPY_NOT_A_TABLE`).

## 0.4.49

### Changed

- **`preflight gate` has a third verdict, "not fully checked" (`"unknown"` in the JSON), with exit code 1.** It is given when
  nothing blocks the known locks but a statement may take locks the tool does not know: `DO`, `CALL`, a volatile
  function, most `... CASCADE` drops, `ALTER DOMAIN ... ADD CHECK`, ... It used to say "go". The statements are listed (`unchecked`).
  `--allow-unknown` exits with 0 if you have checked them yourself. A pipeline whose migrations have a `DO` block needs it.
- A statement whose locks are not all known is at least yellow; with no table listed it stayed green.
- `DROP SCHEMA ... CASCADE` is red when the schema has tables (`DATA_LOSS`), and `DROP TYPE` / `DROP DOMAIN ... CASCADE` report
  the columns they delete.
- `ALTER INDEX`, `ALTER TRIGGER`, `ALTER POLICY` and `ALTER RULE ... RENAME` no longer report `BREAKING_CHANGE`: queries do not use
  these names.

### Fixed

- The locks of these statements were unknown or wrong; each is now compared with `pg_locks` on PostgreSQL 18:
  `DROP TRIGGER`, `CREATE` / `ALTER` / `DROP` of rules and policies, `CREATE` / `DROP STATISTICS`, publications, `ALTER SEQUENCE`,
  `ALTER INDEX`, `DROP` of views, materialized views, sequences and schemas, `CREATE OR REPLACE VIEW`, `DECLARE CURSOR`, `COMMENT`, and
  the row triggers of a partitioned table (its partitions). Statements that lock no table, such as `CREATE TYPE`, are known as such.
- `REINDEX` takes ACCESS EXCLUSIVE on the indexes it rebuilds, so it also waits for sessions that only read the table;
  the gate said "go". `REINDEX SCHEMA` lists the tables of the schema.
- A query on a view did not list the tables under it.
- `ALTER COLUMN ... SET EXPRESSION` on a STORED generated column was shown as instant; it rewrites the table.
- `ADD COLUMN` with a domain that has a constraint or a volatile default was shown as instant; it rewrites the table.
  The advice: add the column with the base type and the rule as a `CHECK ... NOT VALID`.
- `CREATE TABLE (LIKE t)` was reported as blocking writes to `t` (it takes ACCESS SHARE), and `ALTER INDEX ... RENAME` as blocking
  reads (SHARE UPDATE EXCLUSIVE).
- `preflight gate` said "go" for a file it could not parse; it now exits with an input error.
- Two Turkish words in the English report ("okuma", "dk").

## 0.4.48

### Changed

- Statements on a table with inheritance children (`CREATE TABLE ... INHERITS`) may get a higher risk level: the
  children's locks and the time spent on them now count.

### Fixed

- Inheritance children were missing from the locks, so `preflight gate` said "go" while another session held one. They
  are now listed for `ALTER TABLE`, `RENAME COLUMN` / `CONSTRAINT`, `TRUNCATE`, `LOCK TABLE`, `DROP TABLE ... CASCADE`,
  `VACUUM`, `ANALYZE`, `SELECT`, `UPDATE`, `DELETE` and `MERGE`, each compared with `pg_locks` on PostgreSQL 18.
  Subcommands that stay on the parent (`OWNER TO`, `SET (...)`, triggers, row level security, ...) do not list them.
- The duration, disk and WAL estimates left out the children that `ALTER TABLE` and `VACUUM` scan or rewrite.
- `DROP COLUMN` did not list the table referenced by a foreign key on the column (ACCESS EXCLUSIVE), nor, with
  `CASCADE`, the tables that reference it.
- `LOCK TABLE`, `VACUUM` and `ANALYZE` on a partitioned table did not list the partitions.
- `ALTER TABLE` with several subcommands locks every table it reaches in the strongest mode any of them needs; the
  partitions were listed with the mode of their own subcommand.
- `CREATE TABLE ... INHERITS` listed SHARE ROW EXCLUSIVE on the parent; it takes SHARE UPDATE EXCLUSIVE. `NO INHERIT`
  did not list the parent.

### Added

- The snapshot records the inheritance children of each table, in every schema (`inheritance_children`). An older
  snapshot still works, but knows only one parent per child: take a new one if a child has several parents.
- `INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT`: a child outside the snapshot is locked too; what is missing is said.

## 0.4.47

### Changed

- Risk levels of partition operations change with the fixes below. `DETACH PARTITION ... CONCURRENTLY` turns from green
  to yellow. `ATTACH PARTITION` may go either way: up for a large partition, down for a small one under a large parent.

### Fixed

- `preflight gate` said "go" while another session held the partition of an `ATTACH PARTITION` or `DETACH PARTITION`
  whose name was written without its schema: the lock was listed as `child` and looked up as `public.child`.
- Locks that were missing from the report and from `preflight gate`, each compared with `pg_locks` on PostgreSQL 18:
  - `ATTACH PARTITION`, `DETACH PARTITION` and `CREATE TABLE ... PARTITION OF`: the tables on the other side of the
    parent's foreign keys, and the partitions below a partition or below the `DEFAULT` partition.
  - `DETACH PARTITION` and `DROP TABLE` of a partition: the `DEFAULT` partition. `DROP TABLE` of a partition: its parent.
  - `DETACH PARTITION ... CONCURRENTLY`: ACCESS EXCLUSIVE on the partition, which its second transaction takes.
  - `ALTER CONSTRAINT ... [NOT] ENFORCED`: the referenced table. `DROP CONSTRAINT` of a foreign key: the partitions of
    a partitioned referenced table. `INHERIT`: the parent.
- `ATTACH PARTITION` was timed on the size of the parent. It is now timed on what it reads: the partition, the
  `DEFAULT` partition, the indexes it builds and the foreign keys it verifies. `CREATE TABLE ... PARTITION OF` counts the
  scan of the `DEFAULT` partition, and `DETACH PARTITION` the check of the foreign keys that point at the table.
- `ALTER CONSTRAINT ... ENFORCED` was called instant. It verifies the existing rows, like `ADD FOREIGN KEY`.
- A foreign key dropped and added again under its old name (`NOT VALID`, then `VALIDATE CONSTRAINT`) was taken for the
  old one, already valid: the duration was too short and the lock on the referenced table missing.
- A foreign key to a table that the script itself creates and fills now says that the duration is incomplete.

### Added

- `ATTACH_BUILDS_INDEX` and `ATTACH_VERIFIES_FK` name the indexes and foreign keys that `ATTACH PARTITION` builds and
  verifies under the lock, and how to do it beforehand.

## 0.4.46

### Fixed

- A type change that rewrites the table (`int` → `bigint`, ...) verifies the foreign keys on the column again, on
  either side: PostgreSQL joins the two tables under the lock. The duration now includes it, and `FK_VERIFIED_AGAIN`
  names the foreign keys. A small table referenced by a large one was estimated far too short.
- `ADD FOREIGN KEY` and `VALIDATE CONSTRAINT` of a foreign key were timed as one scan of the referencing table. They
  join both tables, which took 15 times as long for 5 million rows on each side. The duration now uses the same
  calculation as a type change, so large tables may turn from yellow to red. A small table that references a large one
  stays fast: PostgreSQL looks its rows up in the index. Partitions of the referencing table are counted one by one.
- `VALIDATE CONSTRAINT` of a foreign key also lists the ROW SHARE lock on the referenced table, and `ADD FOREIGN KEY`
  the locks on the partitions of a partitioned referenced table. `CONSTRAINT_NOT_IN_SNAPSHOT` says when the
  constraint is not known.
- `ADD COLUMN ... REFERENCES` without a default is a catalog change: there is nothing to verify, and no scan.
- `preflight calibrate` and the speeds measured with a snapshot no longer take the time of a foreign key verification
  for a scan speed.

## 0.4.45

### Fixed

- A `[thresholds]` value that is not a number ended in a traceback with exit code 1, which means "high risk"; a
  negative number, `true` and `nan` were silently accepted. As in `[throughput]`, a value must now be a positive
  number, and anything else is a configuration error (exit code 2). This includes `0`, which was accepted before;
  `inf` switches a threshold off. `thresholds = 5` and `throughput = 5` are configuration errors too.
- Changing the type of a foreign key column, on either side, also takes ACCESS EXCLUSIVE on the other table, even when
  nothing is rewritten. The report and `preflight gate` left that table out.
- Command line errors and warnings lost text in square brackets such as `[thresholds]`.
- `TYPE_CHANGE_INDEX_REBUILD` no longer suggests dropping and rebuilding the index `CONCURRENTLY` where PostgreSQL
  refuses it (partitioned tables, indexes of a PRIMARY KEY, UNIQUE or EXCLUDE constraint or used by a foreign key) or
  where it breaks replication (the replica identity). It gives the expand / contract steps instead.
- When a type change rebuilds an index and also verifies CHECK constraints, the duration includes that extra scan.
- With `--shadow`, the rebuilt indexes in the message and in the duration are the measured ones, not the rules' (on a
  partitioned table, the parent's indexes are still named).

## 0.4.44

### Added

- `preflight gate` reads `.preflight.toml` (or `--config`): `busy_sessions_yellow` under `[thresholds]` sets from how
  many running sessions `SERVER_BUSY` warns (default 8, as before); `search_path` and `lang` apply too. A mistake in
  the file is now an error (exit code of other input errors) there as well.

### Changed

- The comments and step names in `examples/` are in English. The GitLab example reports in English unless
  `.preflight.toml` sets `lang`.

## 0.4.43

### Fixed

- `ALTER COLUMN TYPE` that keeps the table's rows (`varchar(n)` → `text`, ...) was always reported as an instant
  catalog change. PostgreSQL 18 still does work under the ACCESS EXCLUSIVE lock, now reported with its duration:
  - it rebuilds the column's indexes when the collation changes, also when the statement leaves out the `COLLATE` the
    column had (`TYPE_CHANGE_INDEX_REBUILD`; the safe alternative keeps the collation);
  - it rebuilds expression and partial indexes that use the column, and on a partitioned table every index with it;
  - it scans the table to verify the column's CHECK constraints again (`TYPE_CHANGE_CHECK_SCAN`).
- With `--shadow`, a statement that only rebuilds existing indexes is an index build (it was a scan), and one that
  rewrites the partitions of a partitioned table is a rewrite.
- `TYPE ... COLLATE` is no longer always a rewrite: with the column's own collation nothing is rebuilt. The
  expand / contract steps for a type change keep the `COLLATE`.

## 0.4.42

### Added

- `PREFLIGHT_DEFAULT_LANG`: the language used when `--lang`, `PREFLIGHT_LANG` and `lang` in `.preflight.toml` are
  all unset. For wrappers; the GitHub Action and the VS Code extension set it.
- A quick start for the GitHub Action at the top of the README.
- VS Code extension 0.2.0: English commands, settings and messages (Turkish when VS Code is in Turkish), an icon,
  a license and a changelog.

### Changed

- **The GitHub Action reports in English by default** (it was Turkish). To keep Turkish, set `lang: tr` in the
  workflow or `lang = "tr"` in `.preflight.toml`. The command line still defaults to Turkish.

## 0.4.41

### Changed

- The package is on PyPI: `pip install sql-preflight`.

### Fixed

- `preflight --help` no longer crashes when its output is redirected on a console with a non-UTF-8 code page (e.g.
  Turkish Windows); the risk emoji are written as `?` there.

## 0.4.40

### Added

- An issue form for reporting a predicted and a real duration (`.github/ISSUE_TEMPLATE/estimate.yml`).
- `run_benchmark.py --load N` runs N pgbench clients on the production server's own CPUs, disk and shared
  buffers while every statement is measured. On TPC-H SF 1, 8 clients (1,749 tps) made the statements a median
  1.2× slower, 32 clients (4,965 tps) 1.6× and at most 2.9×. With speeds
  calibrated from a quiet history, the upper figure still covered all 16 measurable statements under 32 clients;
  the main figure covered 13 (15 with no load). No load factor was added to the model.
- `preflight gate` counts the sessions running a statement in the database and adds a `SERVER_BUSY` warning at 8
  or more: predicted durations do not include other load. The verdict does not change.

### Changed

- A B-tree key column costs by its type, not only its width: 32 extra bytes per row for `numeric`, 64 for text in
  a collation other than C. On PostgreSQL 18, 8 million rows took 1.2-1.4 s for an integer or timestamp, 2.5-3.3 s
  for a numeric, 5.5 s for two numerics and 6.4 s for 12-character text (1.7 s with `COLLATE "C"`). B-tree figures
  on such columns go up, others stay. The snapshot records whether the database's collation is byte-ordered; an
  older snapshot is assumed not to be. On the NYC taxi trips an index on two numerics is now covered by the
  calibrated figure (18.0 s real, 42.2 s predicted; before 29.3 s and 22.3 s).

## 0.4.39

### Changed

- A hash index on a column whose values repeat is costed by their square: an insert walks its bucket's overflow
  chain, so one value's n rows cost about n² page visits (`_hash_doinsert`, hashinsert.c). The figure comes from
  `pg_stats` (most common values' frequencies, `n_distinct`) and is a lower bound. On the NYC taxi trips a hash
  index on `ratecode_id` (97% one value, 22 million rows) had done 9% after 2.5 hours and was cancelled; the
  table-size figure said ~66 s. It now says at least ~26 hours, and the basis suggests a B-tree or a partial
  index that leaves out the common value.
- Correlated conditions: the conditions on one column are estimated together for the upper figure. One end of a
  range at a time (`pickup >= 08:00`, then `pickup < 09:00`) bounded 5,802 estimated rows by 10 million on the
  taxi trips and gave a false `ESTIMATE_MAY_BE_LOW`; the upper figure is now 0.6 s for 0.15 s real, not 1,323 s.

### Added

- The NYC yellow taxi benchmark (January and February 2016, 22 million trips): `--dataset taxi`.

## 0.4.38

### Changed

- Correlated conditions inside `column IN (SELECT ... FROM t WHERE a AND b)` are found too. The statement's rows
  follow the subquery's, so the subquery's own bound (its most selective condition alone) is how low the
  statement's estimate can be, and the duration gets the higher figure. On the Yelp reviews
  `city = 'Philadelphia' AND state = 'PA'` in such a subquery made an UPDATE's estimate 6.4× too low (151,115 rows
  for 967,517) with no note, and its duration fell below the real one even with the default speeds (37 s for
  49 s). It now gets `CORRELATED_PREDICATES` and an upper figure of 64 s.

### Added

- The Yelp Open Dataset benchmark (7 million reviews, 6.2 GB): `--dataset yelp`.

## 0.4.37

### Changed

- Correlated conditions: how low the row estimate can be is now the most selective condition's own estimate (each
  equality or range condition `EXPLAIN`ed alone), not a fixed 5×. Rows matching every condition are at most the
  rows matching any one of them. On the 2015 US flight delays the estimates were 9×, 45× and 64× too low; the 5×
  figure covered none of the three, and the upper duration figure now covers the real duration of each (D2: 766
  rows estimated, 48,851 real).
  Without an estimate source, or with only `LIKE`-like conditions, 5× stays.
- The higher duration figure scales only the part that grows with the rows; the full scan that finds them takes
  as long either way (flight delays D2: 3.7 s instead of 122 s, for 0.63 s real).
- A BRIN index build is a table scan. Sharing the other methods' speed with hash, which took 9.3 s where BRIN took
  0.27 s on the same table, made the calibrated hash figure 9× too low. BRIN builds give no calibration sample:
  they read faster than a scan that checks each row.

## 0.4.36

### Changed

- Index build durations are a table scan plus the work on the indexed values, not the table's size alone. A
  B-tree costs rows × (key width + 16 bytes) of entries at `index_key_mb_per_s` (default 15); a GIN index rows ×
  twice the indexed columns' width at `gin_mb_per_s` (default 5); widths come from `pg_stats.avg_width`, and an
  expression counts the columns it reads. `CREATE INDEX`, `ADD PRIMARY KEY` / `UNIQUE` and `REINDEX` use it.
  Other methods keep the table-size figure at `index_build_mb_per_s` and say they are not modelled. On StackSample
  (PostgreSQL 18, one 1.2 GB table) a B-tree on two integers took 0.44 s, one on the title 1.6 s and a GIN
  full-text index on the body 72.6 s; the old formula gave all three 25 s, three times too low for the GIN index.
- `preflight calibrate`, the snapshot's measured speeds and the benchmark's suggestion give `index_key_mb_per_s`
  and `gin_mb_per_s` for B-tree and GIN builds. An `index_build_mb_per_s` measured or configured before now only
  applies to other index methods; a B-tree figure that still uses the default says so (run `preflight calibrate`
  again).
- An index build with only the index speed measured stays labelled an upper bound: its table scan uses the
  default scan speed.

## 0.4.35

### Added

- A cold-cache figure for DML whose plan finds rows with index searches: `with a cold cache ~N random reads ×
  1 ms: up to ~X s`. Each search reads an index page and the rows' heap pages one at a time; with a cold cache
  each is a disk read. The searches are counted from the plan (the inner side of a Nested Loop runs once per outer
  row), heap pages from `pg_stats.correlation`, capped at the pages the table and index have. Sequential scans
  are not counted (read-ahead). When the figure reaches the red lock threshold, `LONG_ROW_LOCKS` warns (yellow);
  the risk level is unchanged. On Instacart's D8 the tool counted 12,544 reads; PostgreSQL 18 did 11,221, and
  the statement took 6.9 s cold against a 4.4 s cautious figure.
- `[throughput] random_read_ms` (default 1 ms) sets the time of one random read.
- `preflight snapshot` records production's cache statistics: each table's and index's hit ratio
  (`pg_statio_all_tables` / `pg_statio_all_indexes`) and, with `track_io_timing` on, the mean read time
  (`pg_stat_io`). No privilege is needed. The cold-cache figure then also gives a figure with the past hit ratios
  (`with the past cache hit ratios (… 62%, … 83% from memory) ~N reads × 1 ms: ~X s`). The measured read time is
  used only when it is slower than `random_read_ms`: it includes kernel-cache and read-ahead reads, so it is
  lower than a random disk read (0.14 ms against 0.53 ms on the benchmark machine).

## 0.4.34

### Added

- Benchmark: `run_benchmark.py --cold` empties PostgreSQL's shared buffers and the host's page cache before every
  measured statement. A partial Instacart run is in RESULTS ("Cold cache"): statements took 1.3× longer at the
  median, up to 4×; the cautious duration held for 14 of 17, the expected one (learned warm) for 1. The run took
  the Docker VM down at D10, which the script now warns about.

### Changed

- README: the expected duration assumes a warm cache; it says so, with the cold-cache measurement.
- The report labels the expected duration `(warm cache)` / `(sıcak önbellekte)`: with cold caches the benchmark's
  statements took up to 4× longer than with warm ones.

## 0.4.33

### Changed

- The action's description and its input and output descriptions (`action.yml`) are now in English, for the
  GitHub Marketplace listing. Inputs, outputs and the report language are unchanged.

### Tests

- The lock conflict table copied from the PostgreSQL docs is now measured on PostgreSQL 18: every one of the 64
  pairs of modes is taken in two sessions (`LOCK TABLE ... NOWAIT`), and the `pg_locks` name of each mode is
  checked against the mapping `preflight gate` uses. All 64 pairs match the table.

## 0.4.32

### Added

- With speeds measured on production, lock durations now show an expected figure next to the cautious one
  (`expected ~4 s, cautious ~15 s`). The snapshot keeps the median speeds (`throughput.typical`, a new optional
  key; the snapshot format version is unchanged), and the expected figure uses them without the margins. The
  risk level still uses the cautious figure. The benchmark records both (`expected_seconds`).

## 0.4.31

### Fixed

- When the row estimate may be too low (`CORRELATED_PREDICATES`, `COLUMN_COMPARISON_ESTIMATE`), the lock duration
  now gets a higher figure too, with the same factor (at most the whole table), and `LONG_ROW_LOCKS` gives 🟡 if
  that figure crosses the red threshold. Before, the duration took the low row count as it was: in the Instacart
  benchmark D6's rows were 16× too low and its calibrated duration was half the real one.

### Changed

- The lock-queue warnings of `check` (`LOCK_TIMEOUT_MISSING`, `LOCK_QUEUE`) now point to `preflight gate`, which
  looks for open transactions holding a conflicting lock right before the deploy; `check` alone cannot see them.

## 0.4.30

### Fixed

- Cascade estimates were up to 10× too high on large child tables. Child rows per parent were the child rows
  divided by the FK column's `n_distinct`, which ANALYZE undercounts from its sample on large tables (on the
  34M-row Instacart table: 3.35 million real, 374k–394k estimated). They are now divided by the larger of that
  and the parent's row count, as the planner's join estimate does: 20,000 deleted orders gave 189,460 child
  rows (real 198,113) instead of 2,014,922. When the two differ by more than 2×, the new `CASCADE_FANOUT_RANGE`
  note gives the higher figure (right if only parents that have children are affected) and the
  `ALTER TABLE ... SET (n_distinct = ...)` fix; `CASCADE_MAY_BE_HIGHER` gives 🟡 if it crosses the high-risk
  threshold.

### Added

- The benchmark runs on the Instacart dataset (`--dataset instacart`, 34 million rows) as well as Olist.

## 0.4.29

### Added

- The benchmark runs on real data too: `run_benchmark.py --dataset olist --data-dir <folder>` loads the public
  Olist e-commerce dataset (downloaded from Kaggle; not in the repository) with our schema and a workload of
  14 DML, 14 DDL and 7 queries. Results in `benchmarks/RESULTS.md`: row estimates median q-error 1.07, DDL work
  and lock levels 14/14, and every estimate off by 2× or more carried `CORRELATED_PREDICATES` or
  `COLUMN_COMPARISON_ESTIMATE`. The DML table of the results now shows these notes.

### Tests

- `test_which_statistics_fix_a_range` failed now and then: ANALYZE samples rows at random, so the `(mcv)`
  estimate it checks ranged 5,600–9,500 between runs on PostgreSQL 18. The test now sets the statistics
  object's target to 1000, which samples every row (17,005 every time, the real count).

## 0.4.28

### Fixed

- DML durations left out the cost of finding the rows. A statement that changes few rows but finds them by
  reading a large table sequentially (`IN (subquery)`, an unindexed WHERE) was estimated below its real
  duration (benchmark D10: 0.19 s estimated with production's speeds, 0.90 s real). Each table the plan reads
  with a Seq Scan now adds its size at the scan speed, and the basis says so (`+ full scan … MB`).
- A snapshot used a measured speed only with 3 or more past runs. Production's history rarely holds that
  many `CREATE INDEX` / `ALTER TABLE` runs, so DDL durations stayed on the defaults (3–15× too high). A speed
  measured from 1 or 2 runs is now used too, with a further 50% margin (25% of the median), and the
  `THROUGHPUT_MEASURED` note names those speeds.

### Added

- The TPC-H benchmark runs production with `pg_stat_statements` and predicts every statement again with
  speeds calibrated from the history of all the other statements (leave-one-out, as a snapshot applies
  them). SF 1: DML duration ratio median 5.65 → 2.32, DDL 6.00 → 4.20; within 3×: DML 83% → 100%. The one
  statement estimated below its real duration is D7, where the planner underestimates the rows 4.5×
  (`CORRELATED_PREDICATES`). `preflight.calibrate.calibrate()` takes `exclude=` for this.

## 0.4.27

### Fixed

- Cascade estimates assumed every parent has the average number of children (n_distinct). On skewed data
  deleting one hot parent was estimated at 24 cascaded rows while 60,509 were deleted. When the statement
  names the parent keys (`WHERE id = 1`, `WHERE id IN (...)`), the direct children are now estimated by the
  planner for exactly those keys (shadow or production EXPLAIN), which uses the child column's MCV list:
  60,900 estimated. Other WHERE clauses keep the average.
- `CORRELATED_PREDICATES` suggested `CREATE STATISTICS ... (dependencies)` for range conditions too, where
  PostgreSQL applies no functional dependencies (measured: the estimate stayed 9.5x low). Ranges now get
  `(mcv)`, which came within about 2x; equalities and `IN` lists keep `(dependencies)`; other conditions get no
  suggestion. Existing `dependencies`-only statistics no longer hide the note for range conditions.
- Conditions comparing two columns of the table (`a > b`, `a = b`) were not flagged, although benchmark D7 - the
  case the note was written for - is exactly that. The planner gives them a fixed 1/3 (or assumes independence
  for `=`) and no extended statistics help (measured on PostgreSQL 18). They now get
  `COLUMN_COMPARISON_ESTIMATE`, and `ESTIMATE_MAY_BE_LOW` when the estimate up to 3^k times higher would
  cross the high-risk threshold.

### Added

- `benchmarks/run_skew_load.py`: a second benchmark on skewed (Zipf) and correlated data, and DDL under
  concurrent load. It measures how long worker threads are stalled against the predicted lock duration, and
  the lock queue behind an open transaction with and without `lock_timeout`. Results are in
  `benchmarks/RESULTS.md`.

## 0.4.26

### Fixed

- Rollback: an `UPDATE` of a key column was refused as `ROLLBACK_TOO_LARGE` (the message was right, the code
  said "too many rows"). It is now `ROLLBACK_KEY_UPDATE`; a multiple assignment or an array / field element
  update is `ROLLBACK_UNSUPPORTED`. `ROLLBACK_TOO_LARGE` is only the `--max-rows` limit.

### Added

- Randomized tests on fixed seeds compare `--verify-data` and the rollback script with PostgreSQL 18:
  random tables (plain, inheritance, partitioned; FK actions CASCADE / SET NULL / SET DEFAULT / NO ACTION /
  RESTRICT), random rows and random statements. A verified count must not fail on data, a violation must fail,
  nothing may pass silently, and a rollback claimed exact must restore every row. `PREFLIGHT_FUZZ_SEEDS` raises
  the number of seeds (60 by default; 500 and 1,000 were run for this release).

## 0.4.25

### Changed

- A lock duration computed with a built-in (deliberately slow) speed is shown as an upper bound: `at most ~…
  (upper bound, default speeds)` in the terminal and in a transaction's total, and the `LONG_BLOCKING_LOCK` /
  `LONG_ROW_LOCKS` reason says so and points to `preflight calibrate` and `[throughput]`. Speeds measured on
  production or set in `.preflight.toml` are not labelled. The risk level does not change. The JSON report's
  `locks.duration` gets `default_speed`.

## 0.4.24

### Fixed

- Without `--shadow`, `ALTER COLUMN TYPE` was always estimated as a table rewrite. The rules now compare the
  snapshot's column type with the new one and know the changes PostgreSQL 18 makes without a rewrite
  (measured): longer `varchar`, `varchar` ↔ `text`, more `numeric` precision with the same scale, more
  precision for `timestamp` / `time` / `interval`, longer `bit varying`, or dropping the limit. The benchmark's
  three misses (M3, M10, M13) are now right. `USING`, `COLLATE`, domains, arrays and columns of a table the
  script changed earlier still count as a rewrite.

## 0.4.23

### Added

- `--verify-data` counts `VALIDATE CONSTRAINT` of a `NOT VALID` `NOT NULL` constraint (PostgreSQL 18's way to add
  NOT NULL without a long lock): NULLs in the column named in the snapshot's constraint definition, the
  inheritance children included. It was `DATA_NOT_VERIFIED`.

### Fixed

- `[[generate]]` commands no longer get libpq's `PGPASSWORD`, `PGPASSFILE`, `PGSERVICEFILE`, `PGSSLKEY` and
  `PGSSLPASSWORD`, nor a variable that holds the run's production or shadow DSN written another way
  (`postgres://` instead of `postgresql://`, extra parameters, `key=value` form): the same server, port,
  database and user is enough.

## 0.4.22

### Fixed

- `--verify-data` no longer passes these silently:
  - `ADD CONSTRAINT name NOT NULL col` (PostgreSQL 18) is counted like `SET NOT NULL`, the inheritance
    children included (`ALTER TABLE ONLY` fails while a child lacks the constraint, whatever the data).
  - `ADD CONSTRAINT ... EXCLUDE` and any other constraint type get `DATA_NOT_VERIFIED`.
  - `ALTER DOMAIN ... ADD CONSTRAINT` (not `NOT VALID`), `VALIDATE CONSTRAINT` and `SET NOT NULL`, which check
    every column of the domain, get `DATA_NOT_VERIFIED`.
- `CREATE UNIQUE INDEX ... ON ONLY` a partitioned table is no longer counted: the index is created invalid and
  reads no rows, so a value repeated across partitions gave a 🔴 `DATA_VIOLATES` for a statement that succeeds
  (the first step of the `ON ONLY` + `CONCURRENTLY` + `ATTACH PARTITION` method). It now gets an info note
  (`DATA_NO_CHECK`).
- `[[generate]]` commands no longer get the variable `ci --dsn-env` names, nor any variable whose value is the
  run's production or shadow DSN (e.g. `DATABASE_URL`).

## 0.4.21

### Fixed

- `--verify-data` counts traditional inheritance (`CREATE TABLE ... INHERITS`) the way PostgreSQL checks it. A
  foreign key's parent is read with `ONLY`, so a key found only in a child table is now an orphan instead of a
  false `DATA_VERIFIED`; the referencing table's own rows, and a `UNIQUE` / `PRIMARY KEY` / `CREATE UNIQUE INDEX`
  on a parent, are counted with `ONLY` too, so a child's rows no longer give a `DATA_VIOLATES` that cannot
  happen. `SET NOT NULL` still counts the children, except with `ALTER TABLE ONLY`.
- Rollback refuses a `DELETE` / `UPDATE` without `ONLY` on a table with inheritance children
  (`ROLLBACK_INHERITANCE`), before reading rows: the children's rows were backed up as the parent's, with the
  parent's columns only, and the script put them back into the parent. Children are found in the snapshot and
  in `pg_inherits`. The script's `UPDATE`s now use `ONLY` on regular tables, so a child's row with the same key
  is left alone.
- `[[generate]]` commands no longer get `PREFLIGHT_DSN`, `PREFLIGHT_SHADOW_DSN`, `GITHUB_TOKEN`, `GH_TOKEN` or the
  `ACTIONS_*_TOKEN` variables.
- The PR comment is shortened between whole sections (summary, per-statement details, analysis notes), not by
  searching the text for `<details>`, which a SQL comment could contain. The analysis notes are kept.

### Added

- `--verify-data` counts the orphans of `VALIDATE CONSTRAINT` on a `NOT VALID` foreign key, with the key from
  the snapshot; `VALIDATE` of other constraints is `DATA_NOT_VERIFIED` instead of passing silently.

## 0.4.20

### Fixed

- `SET LOCAL session_replication_role = origin` (or `local` / `DEFAULT`) no longer turns the replica state off for
  rollback. `SET LOCAL` ends with its transaction and does nothing outside one; after its `COMMIT` the session,
  role or database value (`replica`) is back and FK actions do not fire. Only a plain `SET`, `RESET` or `RESET
  ALL` ends it now, as before.
- A `DO INSTEAD` rule on the target table, or on a table an FK cascade reaches, refuses the rollback plan before
  any backup query reads rows from production (the plan was refused only after the rows were read). The check on
  the finished plan stays.
- `--max-rows` counts a row reached again through a second FK, a diamond or a cycle once: the cascade backup
  queries skip rows already backed up when they count, so the limit was no longer reached early.

## 0.4.19

### Fixed

- Row-level security no longer hides rows from the rollback backup or the `--verify-data` counts. Both read with
  `row_security = off`: if a policy would filter rows for the reading role (not the owner, no `BYPASSRLS`), the
  query fails instead. Rollback refuses the plan (`ROLLBACK_RLS`); `--verify-data` says `DATA_NOT_VERIFIED`
  with the reason, no longer a false `DATA_VERIFIED`.
- `--max-rows` is a limit per statement, as documented: all backup queries of a statement count together
  (cascade levels, FKs and parent groups were each allowed the full limit).
- A temporary NULL is not used to break an FK cycle in a table with an enabled `BEFORE INSERT / UPDATE` row
  trigger, or one the script creates or enables: the trigger can reject or change it and stop the rollback
  script half-way. Another FK of the cycle is used, or the plan is refused.
- The snapshot records `session_replication_role` set with `ALTER DATABASE / ALTER ROLE ... SET`
  (`pg_db_role_setting`, new optional field `replication_role_settings`). A database-wide `replica` refuses
  rollbacks of DELETEs with FK actions unless the script sets `origin` itself; a per-role one gives
  `ROLLBACK_REPLICA_ROLE_SETTING`. Settings a client passes (`PGOPTIONS`) cannot be seen; the README says so.
- An unqualified function call counts as writing if any schema of `search_path` has a `VOLATILE` function of that
  name, not only the first schema that has the name. PostgreSQL picks by argument types: `abs(uuid)` reaches a
  user-defined `public.abs(uuid)` although `pg_catalog` comes first (measured on PG18). Applies to `--verify-data`
  and to the rollback warnings.
- Rollback follows rules. A `DO INSTEAD` rule on a backed-up table, for the statement's event or the restore's,
  makes the statement not rollbackable (`ROLLBACK_RULE_INSTEAD`): it rewrites the statement and the rollback
  script's own `INSERT` / `UPDATE`. A `DO ALSO` rule gets a warning (`ROLLBACK_RULE_SIDE_EFFECTS`). Rules the
  script creates count too; a rule whose definition is unknown counts as `INSTEAD`.
- `--verify-data` follows `DETACH PARTITION` (`CONCURRENTLY`, `FINALIZE`) and `NO INHERIT`: a violation counted
  in rows the script takes away from the parent is `DATA_VIOLATES_NOW`, no longer a false `DATA_VIOLATES`.
- Rollback no longer assumes FK actions run when their triggers do not. After `SET [LOCAL]
  session_replication_role = replica`, or `ALTER TABLE <parent> DISABLE TRIGGER ALL` (in the script, or already
  in the live database: the snapshot now records whether each FK's ON DELETE trigger is enabled), a DELETE that
  reaches an ON DELETE CASCADE / SET NULL / SET DEFAULT is not rollbackable (`ROLLBACK_FK_TRIGGERS_OFF`). Such
  backups showed child rows deleted that PostgreSQL leaves in place, and the script failed on a key conflict or
  duplicated rows. `RESET`, `SET ... TO DEFAULT`, `origin` / `local` and `ENABLE TRIGGER ALL` end the state;
  `DISABLE TRIGGER USER` does not start it. COMMITs are not followed: `SET LOCAL` counts until one of those.
- `ON DELETE SET NULL / SET DEFAULT` restores touch only the columns the action changes: `SET NULL (col, ...)`
  (PG15+, `pg_constraint.confdelsetcols`, new optional snapshot field `delete_set_columns`; older snapshots read
  the list from the constraint definition) no longer writes back the other FK columns. The restore is guarded:
  a row is restored only while its columns still hold what the action wrote (NULL, or a default without function
  calls), so a later change by someone else is not overwritten. A default such as `now()` / `nextval()` is not
  guarded and gets `ROLLBACK_PARTIAL_GUARD`. `SNAPSHOT_FORMAT_VERSION` is unchanged.

## 0.4.18

### Fixed

- `--verify-data` no longer says `DATA_VERIFIED` when the script can change the counted data out of sight. Each of
  these now makes later counts "not verified":
  - a call of a `VOLATILE` function outside `pg_catalog`, or of one whose volatility is unknown (not in the
    snapshot, or created / replaced by the script), in any statement, `SELECT app.backfill();` included. `STABLE` /
    `IMMUTABLE` functions cannot change data and are left alone;
  - a trigger the script creates or enables (`CREATE TRIGGER`, `ENABLE [ALWAYS | REPLICA] TRIGGER`), then a write
    to that table;
  - `SET session_replication_role`, which changes which triggers fire;
  - `ATTACH PARTITION` / `INHERIT`, which add the child's rows to the parent and its ancestors.
- `--verify-data` counts NULLs for `ADD PRIMARY KEY USING INDEX`: PostgreSQL sets NOT NULL on the index's key columns
  (not its `INCLUDE` columns) and fails on a NULL. It was skipped silently.
- Rollback breaks an FK cycle with a temporary NULL only when nothing else on the column rejects a NULL: a CHECK
  constraint on it, a `NULLS NOT DISTINCT` unique index, a unique index or exclusion constraint whose expression or
  `WHERE` uses it (`coalesce(fk, 0)`), or a `NOT NULL` / CHECK domain. Otherwise the statement is not rollbackable
  and `ROLLBACK_CASCADE_CYCLE` names the FK and what blocks it, instead of a script that fails halfway. A plain
  exclusion element (`EXCLUDE (fk WITH =)`) does not conflict on NULL and still allows it (measured on PG18).
- Rollback warns (`ROLLBACK_FUNCTION_SIDE_EFFECTS`) when the statement calls a `VOLATILE` user function, whose
  writes to other tables are not in the backup; the trigger warning now covers triggers the script creates or
  enables.

## 0.4.17

### Fixed

- Rollback re-insert order and FK cycles. The order only followed the cascade path, so a NO ACTION / RESTRICT FK
  between two deleted rows (`items.shipment_id -> shipments`, both deleted with their order) could put the
  referencing row first; a cycle of rows was written in split INSERTs with no deferral and a warning that
  described the wrong case. Now:
  - the order follows every enforced FK between deleted rows (NOT ENFORCED FKs are left out);
  - a cycle within one table is written as one INSERT, not split into 500-row chunks;
  - a cycle across tables defers its DEFERRABLE FKs (`SET CONSTRAINTS ALL DEFERRED`; by name would fail as a
    whole if a same-named constraint in the schema is not deferrable), then inserts the remaining FK columns as
    NULL and writes them back with an UPDATE;
  - if the cycle still cannot be broken (NOT DEFERRABLE and NOT NULL), the statement is marked as not
    rollbackable with `ROLLBACK_CASCADE_CYCLE` naming the FK, instead of producing a script that fails. Resolved
    cycles get an info note (`ROLLBACK_FK_DEFERRED`, `ROLLBACK_FK_ONE_STATEMENT`, `ROLLBACK_FK_RELINKED`).

## 0.4.16

### Fixed

- Rollback of FK cascades (`ON DELETE CASCADE / SET NULL / SET DEFAULT`). The walk kept track of the FKs it had
  followed by constraint name only, and kept one backup set per FK. A constraint name is only unique within its
  table. This caused:
  - with the same FK name on two levels (`parent -> child -> grandchild`, both `fk_parent`), the lower level was
    not backed up;
  - a row reached through two FKs (`sender` and `receiver` -> `users`) or two paths (a diamond `a -> b -> d`,
    `a -> c -> d`) was backed up twice: the rollback script failed on the primary key, or duplicated the row
    in a table without a key;
  - a self-referencing tree (`parent_id` -> the same table) was backed up one level deep only, with no warning;
  - in a diamond, a row could be re-inserted before one of its parents, and the script failed on the FK check.

  The cascade is now followed level by level until a level finds no new rows. Rows are identified by
  `(tableoid, ctid)` within the backup's single REPEATABLE READ snapshot, each is backed up once (`via` lists every
  FK that reaches it), and rows are re-inserted parents first. `ROLLBACK_CASCADE_DEPTH` is reported only when
  there is something left below the limit. Rows that reference each other in a cycle get `ROLLBACK_CASCADE_CYCLE`.
  Cascade queries use `ONLY` on regular tables as PostgreSQL's FK triggers do, so rows of inheritance children
  are no longer backed up. A `SET NULL` backup is no longer kept for a row that the same DELETE also deletes.

## 0.4.15

### Fixed

- Index `INCLUDE` columns were treated as key columns. `pg_index.indkey` lists key columns first and the
  `INCLUDE` (non-key) columns after them; only the first `indnkeyatts` entries are the key
  ([pg_index](https://www.postgresql.org/docs/18/catalog-pg-index.html),
  [CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html)). With
  `PRIMARY KEY (id) INCLUDE (note)` this caused:
  - the rollback matched rows by `id` **and** `note`, so a row with a NULL `note` was never restored, an
    `ON DELETE SET NULL` on an `INCLUDE` column was not undone, and an UPDATE of an `INCLUDE` column was refused
    as a key column update;
  - a unique index with a nullable `INCLUDE` column was not accepted as a rollback key;
  - `--verify-data` could not check `REFERENCES parent` without a column list (the primary key looked like two
    columns);
  - an UPDATE of an `INCLUDE` column was reported as taking `FOR UPDATE` row locks instead of
    `FOR NO KEY UPDATE` (measured on PostgreSQL 18);
  - batching, the FK index check and the migration helpers could pick an `INCLUDE` column as the key.
- The snapshot now records the key column count of each index (`n_key_columns`, from `pg_index.indnkeyatts`).
  The snapshot format version is unchanged: for older snapshots the count is read from the index definition;
  an index with neither is not used as a key anywhere.
