# SQL PreFlight

[Türkçe](README.tr.md) · **English**

A tool that simulates the production impact of an SQL statement **before** it reaches the production
PostgreSQL database, without touching production data.

- **IDE mode:** developers get an impact report before running a query against production by hand.
- **CI mode:** new queries and migrations in a pull request are analyzed and risky changes are blocked.

## Quick start: GitHub Action

Checks the SQL files of every pull request, comments the report on it and fails on 🔴. To start, it needs no
database access and no secrets. Save this as `.github/workflows/sql-preflight.yml`:

```yaml
name: SQL PreFlight
on:
  pull_request:
    paths: ["**.sql"]
permissions:
  contents: read
  pull-requests: write   # the report comment
jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0   # to find the files the pull request changed
      - uses: Zeynepkaya28/sql-preflight@v0
```

This minimal setup only parses the SQL: it catches syntax errors and statements such as a `DELETE` without
`WHERE`, and the report says what it could not analyze. **Locks, affected rows, durations and safe alternatives
need a [snapshot](#preflight-snapshot--take-schema--statistics-from-production)** of production's schema and
statistics (`snapshot: path/to/snapshot.json`); the complete workflows show how to keep one fresh. Reports are in English; `lang: tr` switches to
Turkish. All inputs and complete workflows: [GitHub Action](#github-action).

On the command line: `pip install sql-preflight`, then `preflight check migration.sql`.

## Access to production and accuracy

> **What it reads from production.** The connection is always read-only and the tool never writes. By
> default it reads only the catalog and statistics, never table rows. Three features go further, and you
> opt in to each:
> - `check` and `ci` with `--dsn` (and without `--shadow`), and `shadow-verify`, run a plain `EXPLAIN` in production. EXPLAIN does not execute the statement, but planning takes
>   the statement's table locks and can evaluate some functions
>   ([details](#explain-with---dsn-what-happens-in-production)).
> - `preflight rollback` reads the rows a statement will change, to back them up
>   ([details](#preflight-rollback--rollback-script)).
> - `check --verify-data` counts on production whether the data allows a new constraint (NULLs, duplicates,
>   rows without a parent). It returns numbers only, never row values, but reads the whole table
>   ([details](#counting-on-production---verify-data)).
>
> The snapshot holds values that `pg_stats` sampled from the tables. Columns whose names **or sampled values** look
> like personal data (e-mail, phone, national ID, IBAN, card number, IP address, address, password, token, ...) are
> stripped automatically; `--redact` strips others. Function, view and trigger definitions that seem to contain
> credentials are reported. See the
> [security model](#security-model).

**Evaluation summary** (one synthetic TPC-H-shaped dataset, SF 1, 6 million rows, single machine; the limits are in
[benchmarks/RESULTS.md](benchmarks/RESULTS.md#limits)):

- The shadow database produced the same plan as production for 9/9 queries.
- On skewed (Zipf) data the row estimates had a median q-error of 1.07. Under concurrent load, workers were
  stalled exactly as long as the DDL held its lock. An open transaction in front of a metadata-only DDL stalled
  them 3.0 s without `lock_timeout` and 0.56 s with it ([details](benchmarks/RESULTS.md#skewed-data-and-concurrent-load)).
- Row estimates: median q-error 1.05, worst 4.5; the worst case was correlated columns, where the planner
  itself is wrong. On real data (the public Olist e-commerce dataset) the median was 1.05, and each of the four
  estimates off by 2× or more carried a note saying why ([details](benchmarks/RESULTS.md#real-data-olist-e-commerce)).
  On the 34-million-row Instacart table the median was 1.07 too; it showed cascade estimates 10× too high on large
  tables, which is fixed ([details](benchmarks/RESULTS.md#real-data-at-size-instacart)).
- The work a DDL statement does was identified correctly 13/13 with the shadow (10/13 with rules only);
  lock levels 13/13.
- A passing shadow run does not prove the statement succeeds on production data: the shadow tables are
  empty, and data-dependent failures (NULLs, duplicates) are estimated from statistics, unless you count
  them on production with `check --verify-data`.
- Duration estimates with the built-in defaults are on the safe side but 3–15× too high. A snapshot therefore
  measures production's own speeds from `pg_stat_statements` when it can (and the scan speed from
  `pg_stat_io` when that has too few samples), and estimates use those. In the benchmark this brought the
  median DML estimate from 5.7× to 2.3× the real duration (DDL 6.0× → 4.2×).

Only **PostgreSQL 18** is supported.

## Language

Messages, reports and generated SQL comments are available in English and Turkish. The command line uses Turkish on a
computer whose language is Turkish and English on any other (up to 0.4.62 it was always Turkish). To choose one:

```bash
preflight --lang en check migration.sql        # one command
export PREFLIGHT_LANG=en                       # environment (also the language of --help texts)
```

or `lang = "en"` in `.preflight.toml`; the GitHub Action takes a `lang` input. Precedence: `--lang` >
`PREFLIGHT_LANG` > `lang` > the default. The default is the computer's language on the command line (Windows: the
display language; elsewhere `LC_ALL`, `LC_MESSAGES`, `LANG`), English in the GitHub Action and the editor's language in
the VS Code extension. Note codes (e.g. `LONG_BLOCKING_LOCK`), JSON field names and the report
structure are the same in both languages.

## Installation

Python 3.12+ is required.

```bash
pip install sql-preflight
```

The package is on [PyPI](https://pypi.org/project/sql-preflight/) from 0.4.40 on; its build provenance can be
verified (below). The command is `preflight`.

or the container image (linux/amd64, linux/arm64):

```bash
docker run --rm -v "$PWD:/work" ghcr.io/zeynepkaya28/sql-preflight check migration.sql --snapshot snapshot.json
```

For the shadow database (`--shadow`) the image starts sibling containers through the host's Docker. Mount the
Docker socket and add the socket's group; the image runs as a non-root user.

> ⚠️ **Mounting the Docker socket gives the container root-equivalent access to the host**: anything that can
> talk to the socket can start a privileged container. Only do this with an image you trust (pin it by digest,
> verify its attestation) and on a machine or CI runner where that is acceptable. Without `--shadow` the image
> needs no socket.

```bash
docker run --rm -v "$PWD:/work" \
  -v /var/run/docker.sock:/var/run/docker.sock --group-add "$(stat -c %g /var/run/docker.sock)" \
  ghcr.io/zeynepkaya28/sql-preflight check migration.sql --snapshot snapshot.json --shadow
```

The image detects that it runs inside a container and reaches the shadow by container IP (the host's
`127.0.0.1` is not visible from inside a container). With a remote Docker (`DOCKER_HOST=tcp://docker:2375`)
that address is used.

**Verification:** the PyPI package and the image are built from the release tag in GitHub Actions and carry a
Sigstore-signed build provenance attestation:

```bash
gh attestation verify sql_preflight-0.4.66-py3-none-any.whl --repo Zeynepkaya28/sql-preflight
gh attestation verify oci://ghcr.io/zeynepkaya28/sql-preflight:0.4.66 --repo Zeynepkaya28/sql-preflight
```

For development: `pip install -e ".[dev]"`.

To try it without installing anything locally, open the repository in **GitHub Codespaces** (*Code* →
*Codespaces*) or a VS Code dev container: `.devcontainer/` installs the CLI with the dev extras and a Docker
daemon, so `--shadow` and the full test suite work there.

> **Windows note:** the `psycopg-binary` DLLs fail to load from long paths (`DLL load failed ...`). Create the
> virtual environment in a short path (e.g. `C:\venvs\preflight`) or enable long path support in Windows.

## Usage

### `preflight check` — analyze an SQL file

```bash
preflight check query.sql                                   # parsing only
preflight check query.sql --snapshot snapshot.json          # + impact and lock analysis (no production connection)
preflight check query.sql --dsn "postgresql://preflight_ro@db/prod"   # + EXPLAIN row estimates
preflight check query.sql --snapshot snapshot.json --search-path app,public --json
cat query.sql | preflight check -                           # from standard input
```

| Input | What is done |
|---|---|
| file only | Parsing |
| `--snapshot` | + FK cascade tree, triggers, locks, DDL duration estimate. For DML with a WHERE clause the row count is reported as **unknown** |
| `--dsn` | + row estimates with plain `EXPLAIN` in production (the snapshot is taken from production if not given) |
| `--snapshot` + `--shadow` | + row estimates **in the shadow database** (never connects to production; needs Docker). The script's DDL is applied to the shadow in order, **what it really does is measured**, and later statements are estimated against the new schema |
| `--shadow --queries critical.sql` | + the plans of the given queries are compared before / after the script; regressions count towards the risk score |

Recommended CI / migration check:

```bash
preflight check migration.sql --snapshot snapshot.json --shadow --queries critical_queries.sql
```

Fields reported for every statement:

| Field | Description |
|---|---|
| `statement_type`, `category` | `UPDATE` / `dml`, `ALTER TABLE` / `ddl`, `SELECT` / `query` … |
| `tables_read`, `tables_written` | Including subqueries, JOINs, CTEs and writes inside CTEs |
| `where`, `has_where` | The WHERE clause, split into top-level `AND` conjuncts, with the columns used |
| `ddl` | Operation, target table, `ALTER TABLE` subcommands (type, default, `NOT VALID`, FK action …), index options (`CONCURRENTLY`, partial …) |
| `row_locking` | Row locking clauses such as `FOR UPDATE SKIP LOCKED` |
| `notes` | Situations the tool **could not fully analyze**, or that need attention |

Every entry in `notes` has a machine-readable `code` and a `message` in the selected language. Examples:

| Code | When |
|---|---|
| `NO_WHERE_CLAUSE` | `UPDATE`/`DELETE` (even inside a CTE) without WHERE |
| `DATA_MODIFYING_CTE` | Other writes inside `WITH` next to the main statement |
| `DYNAMIC_CODE` | A `DO` block — the locks that can be read from it are listed, its row counts and duration are not estimated |
| `FUNCTION_BODIES_NOT_ANALYZED` | A call to a user-defined function — the locks that can be read from it are listed, its row counts and duration are not estimated |
| `EXPLAIN_ANALYZE_EXECUTES` | `EXPLAIN ANALYZE` really runs the statement |
| `PARAMETERS_PRESENT` | Parameters such as `$1`: selectivity is estimated with generic assumptions |
| `UNCLASSIFIED_STATEMENT` | A statement type this version does not analyze in detail |

### Impact analysis (`impact`)

- **Affected rows:** the planner's estimate (`EXPLAIN`, `GENERIC_PLAN` for parameterized queries), its share
  of the table, the access path (Seq Scan / Index Scan) and a **confidence level** (`high` / `medium` / `low` /
  `unknown`) with reasons. Example reasons: stale statistics (more than 20% of rows changed since the last
  ANALYZE), the table was never analyzed, no statistics for a WHERE column, unknown parameter values.
- **FK cascade tree:** `ON DELETE/UPDATE CASCADE / SET NULL / SET DEFAULT` chains are followed recursively.
  Child row counts assume a uniform distribution, as the planner's join estimate does: child rows divided by the
  larger of the child column's `n_distinct` and the parent's row count. On large tables ANALYZE undercounts
  `n_distinct` from its sample (34 million rows: 3.35 million real, ~0.39 million estimated), and dividing by it
  alone made cascades 10× too high. When the two differ by more than 2×, `CASCADE_FANOUT_RANGE` gives the higher
  figure (right if only parents that have children are affected) and how to set the real `n_distinct`;
  `CASCADE_MAY_BE_HIGHER` gives 🟡 if that figure crosses the high-risk threshold. When the statement
  names the parent keys (`WHERE id = 1`, `IN (...)`), the planner estimates the direct children for exactly those
  keys, so a hot parent in skewed data is counted right. `NO ACTION/RESTRICT`
  references are reported as an **error risk** (`FK_RESTRICT`). Without an index on the FK column the report
  says the child table is scanned completely for every deleted row (`FK_NOT_INDEXED`). PG18 `NOT ENFORCED`
  FKs are shown as inactive.
- **Triggers:** matched by event and `UPDATE OF` columns; those with a `WHEN` condition are marked
  "conditional". PL/pgSQL bodies are parsed with PostgreSQL's own PL/pgSQL parser to find the tables a trigger
  writes, and so are the functions it calls; chains are followed up to 3 levels. Dynamic SQL (`EXECUTE`) whose text is not a constant, languages such as C/plpython and
  `RAISE EXCEPTION` are reported separately.
- **Correlated columns:** when `WHERE` combines conditions on several columns with `AND`, the planner treats them
  as independent; if the columns are correlated the real row count can be far higher (4.5× in the benchmark).
  The `CORRELATED_PREDICATES` note says so and suggests the extended statistics that help these conditions,
  as measured on PostgreSQL 18: `(dependencies)` for equalities and `IN` lists (exact in the measurement),
  `(mcv)` when a range (`<`, `>`, `BETWEEN`) is among them (dependencies are not applied to ranges and changed
  nothing; `mcv` came within about 2×), nothing for other conditions such as `LIKE`. How low the estimate can
  be: rows matching every condition are at most the rows matching the most selective one alone, so each equality
  or range condition is estimated alone (a plain `EXPLAIN`) and the smallest estimate is the upper figure; without
  an estimate source, or with only `LIKE`-like conditions, it is 5×. On the 2015 US flight delays the estimates
  were 9×, 45× and 64× too low and the upper figure covered each. The same is done for the conditions of a
  `column IN (SELECT ... FROM t WHERE ...)` subquery, whose rows the statement's follow (Yelp reviews: 6.4× too low,
  covered). If the upper figure would exceed the high-risk threshold, `ESTIMATE_MAY_BE_LOW` gives 🟡. The suggestion leaves out
  `mcv` on purpose; we measured it on PostgreSQL 18. `dependencies` estimates every combination well. With `mcv`
  added the result depends on the `ANALYZE` sample: combinations in the MCV list are estimated well, the others
  as if there were no statistics (3 rows for a real ~286). If production already has extended statistics, the
  shadow cannot use them (PostgreSQL 18 cannot import them); this is reported as `EXT_STATS_NOT_IN_SHADOW` 🟡.
- **Comparing two columns:** a condition such as `received > committed` (benchmark D7) has no statistics at
  all: the planner gives an inequality a fixed 1/3 and an equality `a = b` is estimated as if the columns were
  independent. No extended statistics fix this (dependencies, mcv, ndistinct and expression statistics were
  measured). The `COLUMN_COMPARISON_ESTIMATE` note says so; with k such conditions the estimate can be up to
  3^k times too low, and `ESTIMATE_MAY_BE_LOW` gives 🟡 if that would cross the high-risk threshold. A
  comparison with a column of another table (`UPDATE ... FROM`) is a join and is not flagged.
- **Durations follow:** when either note says the row count may be too low, the lock duration gets a higher figure
  too (the same factor: the most selective condition's own estimate for correlated conditions, 3^k for k
  comparisons, at most the whole table), shown in its basis. Only the part that grows with the rows is scaled: a
  full scan that finds them takes as long either way; if that figure crosses the red lock-duration threshold, `LONG_ROW_LOCKS` gives 🟡. In the Instacart
  benchmark the only calibrated duration below the real one was such a statement (D6: rows 16× too low).
- **Never silently "safe":** every situation that could not be fully analyzed is listed in `notes` and sets
  `complete: false`.

### Lock analysis (`locks`)

- The lock level taken on each table and why, including indirect locks from cascades, triggers and FK checks.
  Indirect locks are marked `conditional`, since they are only taken if rows are affected.
- What waits while the lock is held (the conflict matrix of the PostgreSQL docs), row locks (`FOR UPDATE` /
  `FOR NO KEY UPDATE`) and the estimated duration.
- **Lock levels are verified by measurement.** 66 different statements run inside a transaction on
  PostgreSQL 18 and are compared with `pg_locks` (`tests/test_lock_catalog.py`). The report names the source of
  each rule: `pg_locks` (measured), `docs` (documentation, for statements that cannot run in a transaction such
  as `CONCURRENTLY` / `VACUUM`) or `default` (the documented ACCESS EXCLUSIVE assumption for unmeasured
  `ALTER TABLE` subcommands). Another 5,600 statements and short scripts are run the same way for the locks and for what PostgreSQL
  refuses (`tests/test_against_postgres.py`); the differences that remain are listed there with their reason.
- **What a `CASCADE` drops**, and what blocks a `DROP` without it: views, materialized views, foreign keys, columns and defaults, functions, publications.
  The snapshot reads them from `pg_depend`, and objects the script creates, renames or drops are followed. A snapshot from before 0.4.51 does not
  have them: the report then says `DEPENDENTS_UNKNOWN`, as before. Take a new one.
- **Statements that PostgreSQL refuses** are reported as errors (🔴) before you run them: something that already exists or is not there, a column
  a view or a key uses, a foreign key without a unique key, too many or too few values in an `INSERT`, a role, type, function, tablespace or policy
  that is not there, a partition bound that overlaps another, a column that none of the joined tables or views has, a `NOT NULL` column that an `INSERT` leaves out,
  a constant that is not a value of the column's type (`'2025-02-30'`), a comparison of types that have no operator (`text = integer`), a column that is neither
  grouped nor aggregated, a condition that is not boolean, a generated column whose expression is not `IMMUTABLE`, a new enum value used in the transaction that adds it,
  a function, cast or operator that does not exist for these types (`upper(5)`), an index whose access method has no operator class for the column, a storage parameter that does not exist, a setting with a value it cannot have
  (`SET lock_timeout = '5sec'`), an option that `COPY` or `VACUUM` does not have, the wrong number of values for `EXECUTE`, a savepoint or cursor that has ended,
  a change to a table that an open cursor reads, a write in a `READ ONLY` transaction, a change to an inherited column or constraint, `REFRESH ... CONCURRENTLY` without a unique index,
  reading a materialized view made `WITH NO DATA`, dropping a type or function that something of the script uses, a change to a partition that only its parent allows, ... After a statement with an unknown
  effect (`DO`, `CALL`, a volatile function) such an error is only a warning. No error does not mean that the statement succeeds. Not checked: anything that depends
  on the rows (duplicates, `NULL`s, foreign key values), privileges, the bodies of functions, functions of extensions,
  `NOT NULL` columns under a view, names of encodings, what depends on a foreign server or a collation, what is in a jsonpath, values of settings that are texts, and the order of text partition bounds. A snapshot from before 0.4.54 does not have the names of roles,
  types, aggregates, tablespaces and policies nor the columns of views, so nothing is reported about them; with one from
  before 0.4.56 types that do not go together (`TYPE_MISMATCH`) are only a warning; with one from before 0.4.63 a table that is not there is only a warning (`TABLE_NOT_IN_SNAPSHOT`), and a schema that is not there is not reported; one from
  before 0.4.64 does not have the names of collations, languages, foreign servers and their wrappers, access methods, extended statistics and text search objects. Take a new one.
- **Functions that the script breaks without an error** (`FUNCTION_BREAKS`): PostgreSQL does not track what a body written as a string uses, so
  dropping or renaming a table, column, sequence or function succeeds and the function fails the next time it is called. The report names the functions,
  and the tables whose triggers call them. A body that cannot be read in full (dynamic SQL, other languages) is reported if it contains the
  name (`FUNCTION_MAY_BREAK`). Not seen: `SELECT *` into a variable whose fields no longer fit, and names built at run time.
- **Writes through a view** are followed to the table under it: its rows, triggers, foreign keys and locks. `INSTEAD OF` triggers and rules of the view
  are followed too, and a write that a view does not allow is an error (`VIEW_NOT_UPDATABLE`). A snapshot from before 0.4.52 does not have what
  this needs: the write is then "not determined". Take a new one. The same goes for a view the script itself creates or changes.
- **A type that the script renames or moves** is followed too: a new type of the old name has its own labels and no columns yet.
- **A table that the script renames or moves to another schema** keeps its rows, size, foreign keys, triggers, sequences and publications in the report,
  under its new name; `EXPLAIN` on production uses the name that production has. If the statement uses a name that another table has on production
  (`ALTER TABLE t RENAME TO t_old; ALTER TABLE t_new RENAME TO t`, where the script made `t_new`), nothing is asked of production: the row count is then "not determined".
- **Functions that a statement runs without naming them** are followed to the tables they read and write: those in column defaults, `CHECK` constraints,
  domains, generated columns, index expressions, partition keys and `WHEN` conditions of triggers, and the functions those call. Their locks are marked "conditional".
  A body that cannot be read (dynamic SQL, other languages) makes the locks of the statement unknown (`FUNCTION_LOCKS_UNKNOWN`), so the gate does not
  say "go". Statements in a body that take a heavy lock (`TRUNCATE`, `LOCK TABLE`, `REFRESH MATERIALIZED VIEW`, DDL) are listed with every table they
  lock and count for the gate (`STRONG_LOCK_IN_FUNCTION`). Functions of extensions and in C are assumed to lock no table; the report names those that are `VOLATILE`. Not listed: functions in row-level security policies, which depend
  on the role that runs the statement.
- **Event triggers**: the tables that their functions lock are listed for the DDL statements that fire them, with those the script creates,
  disables or drops. The ones of an extension (`pgaudit`, ...) are only named. A snapshot from before 0.4.53 does not have them; the first DDL statement then
  gets the note `EVENT_TRIGGERS_NOT_CAPTURED`. The DDL inside a `DO` block does not count as firing them.
- **`DO` blocks, `CALL` and volatile functions** are read: the tables that their statements lock are listed, with the triggers and foreign keys behind them.
  Which branch runs is not known, so everything in the body is listed. A schema change inside is listed with its locks, but the statements after it are
  still judged by the schema before it (`CHANGES_NOT_FOLLOWED`). Dynamic SQL (`EXECUTE` of a variable), other languages and a body that changes `search_path` or the role cannot be read.
  An `EXECUTE` whose text is known beforehand is read like any other statement: a constant, or one put together from constants with `||`, `concat()`, `format()`, `quote_ident()` and `quote_literal()`.
  The query that `query_to_xml()`, `table_to_xml()` or `ts_stat()` gets as a text is read too; if it is not a constant, the locks are unknown.
- Behaviours found by measuring that are easy to miss:
  - Dropping an FK (`DROP CONSTRAINT`, `DROP TABLE`) also takes ACCESS EXCLUSIVE on the **referenced** table.
  - `ADD CONSTRAINT ... NOT VALID` does not scan but still takes ACCESS EXCLUSIVE (briefly).
  - `CREATE TABLE ... PARTITION OF` and `DETACH PARTITION` take ACCESS EXCLUSIVE on the parent.
- **Script context:** `BEGIN … COMMIT` blocks are tracked; since locks are held until the end of the
  transaction, they are merged per block. Without `SET lock_timeout`, a lock queue warning is given for ACCESS
  EXCLUSIVE locks. `CREATE INDEX CONCURRENTLY` inside a transaction and `LOCK TABLE` outside one are reported as
  errors.
- **Duration estimates are rough** (`confidence: low`). For DDL the table size is divided by a throughput value,
  for DML the row count by a rows/s value, plus a full read of every table the plan scans sequentially to
  find the rows. An index build is a table scan plus the work on the indexed values: for a B-tree, rows ×
  (key width + 16 bytes) of index entries, plus 32 bytes per `numeric` and 64 per text key column, which are
  slower to compare (not text in the C collation: `COLLATE "C"`, `text_pattern_ops`); for GIN, rows × twice the indexed columns' width (`pg_stats.avg_width`
  is the compressed size; the build parses the text). An expression counts the columns it reads. Other methods
  (hash, GiST, SP-GiST) keep the table-size figure and the report says they are not modelled; BRIN is a table scan.
  A hash index on repeated values also gets their square: each insert walks the bucket's overflow chain, so a
  value with n rows costs ~n² page visits (on the NYC taxi trips one with 22 million rows of one value ran for
  hours); the report gives this as a lower bound and suggests a B-tree. On StackSample
  one 1.2 GB table took 0.44 s for a B-tree on two integers and 72.6 s for a GIN full-text index on the body; the
  table size alone gave both the same 25 s. The defaults are deliberately conservative: scan 150 MB/s, B-tree
  entries 15 MB/s, GIN values 5 MB/s, other indexes 50 MB/s, rewrite 40 MB/s, DML 20,000 rows/s. In the benchmark real durations were 3–15× shorter (measured
  with a warm cache and no concurrent load). A duration computed with a default speed is therefore shown as an
  upper bound (`at most ~…`), and the lock risk reason says so and how to give production's speeds; the risk
  level itself does not change. In front of it stands what the benchmark's speeds give: `~2 s on a fast server, at most ~16 s`.
  That figure (scan 1,500 MB/s, B-tree entries 75, GIN values 30, other indexes 250, rewrite 140 MB/s, DML 70,000 rows/s)
  is for an NVMe disk with the data in memory and is typical, not a lower bound: about half of the benchmark's statements
  took longer ([details](benchmarks/RESULTS.md#4-duration-estimates-are-too-cautious-315-too-high)). When the snapshot measured the speeds from production's history, the report
  shows two figures: `expected ~… (warm cache)` uses the median of the past runs, and `cautious ~…` the margins below
  (50% of the median, 25% with only one or two runs). The expected figure is a typical value, not a bound; the
  risk level uses the cautious one. The expected figure assumes the data is in memory, as it usually is on a busy
  server: with cold caches the benchmark's statements took 1.3× longer at the median, up to 4×
  ([benchmarks/RESULTS.md](benchmarks/RESULTS.md), cold cache). Snapshots taken before 0.4.32 and
  `.preflight.toml` values give only one figure.

  **Cold cache.** When the plan finds rows with index searches, each search reads an index page and the rows'
  table pages one at a time. With the data in memory that costs nothing; with a cold cache each page is a disk
  read, and a sequential scan stays fast (the disk reads ahead). The report then adds `with a cold cache ~N random
  reads × 1 ms: up to ~X s`. N counts the searches from the plan, one table page per search for rows stored in
  index order (`pg_stats.correlation`) or one per row otherwise, at most the pages the table and index have. One
  read is assumed to take 1 ms (`random_read_ms`; the benchmark machine's NVMe disk took 0.53 ms). If the figure
  reaches the red lock threshold, the lock reason says so (yellow); the level is unchanged. In the benchmark this
  covered the one statement whose cold duration the cautious figure missed (D8: 6.9 s cold, cautious 4.4 s, cold
  figure 11–17 s).

  `preflight snapshot` also records production's cache statistics; an unprivileged role can read them. Each
  table's and index's hit ratio comes from `pg_statio_all_tables` / `pg_statio_all_indexes` (since the last
  statistics reset, at least 1,000 block requests). With them the report adds a second figure, `with the past cache
  hit ratios (… 62%, … 83% from memory) ~N reads × 1 ms: ~X s`, counting only the share of pages each relation's
  history read rather than found in memory (D8: 3,519 reads, ~8 s). "Read" there includes the kernel's page cache,
  so the figure leans cautious. With `track_io_timing` on, the mean read time from `pg_stat_io` is recorded too.
  It is used only when slower than `random_read_ms`, because it includes kernel-cache and read-ahead reads (0.14 ms
  against 0.53 ms for a random read on the benchmark machine). With `track_io_timing` off the snapshot notes that
  the read time is assumed.

  Tune them for your hardware in `.preflight.toml`:

  ```toml
  [throughput]
  scan_mb_per_s = 800
  index_key_mb_per_s = 60       # B-tree: MB of index entries per second, after the table scan
  gin_mb_per_s = 30             # GIN: MB of indexed values per second
  index_build_mb_per_s = 300    # other index methods: table MB per second
  rewrite_mb_per_s = 100
  dml_rows_per_s = 45000
  random_read_ms = 0.5
  ```

  **Measured automatically.** When `pg_stat_statements` is installed, `preflight snapshot` (and `--dsn`)
  measures these speeds from production's past `CREATE INDEX` / `ALTER TABLE` / large DML, the same way as
  `preflight calibrate` (below), and stores them in the snapshot. A speed with at least 3 samples is used at
  half the median rate; one measured from only 1 or 2 runs (common for DDL) at a quarter of it. The order is: `[throughput]` in `.preflight.toml` if set, else the measured speeds,
  else the defaults above. Reports state which one each duration rests on: `(measured on production)`,
  `(.preflight.toml [throughput])` or `(default)`. `python benchmarks/run_benchmark.py --sf 1` also prints a
  suggested section. `check`, `ci` and the VS Code extension read the same file. With the least-privilege role,
  measuring needs `preflight setup-role --workload` (below); without it the snapshot's `THROUGHPUT_NOT_MEASURED`
  note says the texts were hidden and the defaults are used.

### How many queries does a lock hold up? (`pg_stat_statements`)

When [`pg_stat_statements`](https://www.postgresql.org/docs/18/pgstatstatements.html) is installed in
production, the snapshot also records reads and writes per second for every table. The lock analysis multiplies
that by the lock duration:

```
shop.users: the ACCESS EXCLUSIVE lock holds up 350.0 read and write queries per second on average for
~40 s: about 14,000 queries (pg_stat_statements average, last 3 days; more at peak hours).
```

- Which queries wait depends on the lock level: `ACCESS EXCLUSIVE` holds up reads and writes, `SHARE`
  (e.g. `CREATE INDEX`) only writes, `SHARE UPDATE EXCLUSIVE` (e.g. `CREATE INDEX CONCURRENTLY`) neither.
- The number of waiting queries affects the risk: by default 500 and more is 🟡, 10,000 and more 🔴. Tune it in
  `.preflight.toml` under `[thresholds]` with `blocked_queries_yellow` / `blocked_queries_red`. Even a short lock
  can be 🔴 on a very busy table.
- **Query texts are never stored.** They are parsed in memory only, to find the tables they touch; only
  per-table numbers go into the snapshot. Tests check that a comment in a query text does not reach the
  snapshot.
- Rates are averages since `stats_since`; they are higher at peak hours. If the counters were reset recently,
  the `WORKLOAD_SHORT_WINDOW` note is added. Time spent waiting *before* the lock is acquired (the lock queue
  behind a long transaction) cannot be estimated from statistics and is not included.
- Without `pg_stat_statements` the `WORKLOAD_UNAVAILABLE` note is added. If the role cannot see other users'
  queries, the `WORKLOAD_HIDDEN` warning says so explicitly and the load looks lower than it is. For the
  least-privilege role use `preflight setup-role --workload` (and `--activity` for `preflight gate`). It adds
  two functions: one that returns only DML entries (query rates), and one that returns only past
  `CREATE INDEX` / `ALTER TABLE` / `VACUUM` / `CLUSTER` / `REINDEX` / `REFRESH` and `UPDATE` / `DELETE`
  entries with their durations and row counts (measured speeds). It does not grant `pg_read_all_stats`, so the
  role cannot see other running queries (`pg_stat_activity`). A role set up with an earlier version gets the
  second function by running the script again.

### Disk and WAL

A rough extra disk and WAL volume is given for every statement (`RESOURCES` note):

- **Table rewrite:** the table and its indexes are written to new files from scratch; the old copy is not
  removed until COMMIT. Extra disk ≈ the table's total size, WAL the same (with `wal_level` replica/logical).
- **Index build:** the size of the new index (rows × average width of the indexed columns).
- **UPDATE:** a new version of every row is written; old versions take space until VACUUM. **DELETE:** WAL only.

If the WAL exceeds `max_wal_size`, the `WAL_EXCEEDS_MAX_WAL_SIZE` warning is given: extra checkpoints add I/O
and replicas fall behind. If the extra disk exceeds `[thresholds] disk_gb_yellow` (10 GB by default) it is 🟡;
the tool cannot see the free space, so check it yourself. In tests the estimates stayed within 4× of the measured
WAL (`pg_current_wal_insert_lsn` difference).

### EXPLAIN with `--dsn`: what happens in production?

`EXPLAIN` (**without** ANALYZE) does not run the statement and is allowed in a read-only transaction. It still
has these side effects on the production server (measured on PG18):

- During planning it takes the statement's table locks; e.g. `EXPLAIN UPDATE` takes ROW EXCLUSIVE on the target
  table and its indexes. Every EXPLAIN runs in its own short transaction and the locks are released at once.
- While EXPLAIN waits for such a lock (say a migration holds the table), later conflicting lock requests queue
  behind it, even ones that would not conflict with the lock actually held (tested on PG18). So EXPLAIN waits at
  most 100 ms (`SET LOCAL lock_timeout`), tries 3 times, and then gives up with `ESTIMATE_FAILED` ("the table is
  busy") instead of holding up production's queries.
- The planner may evaluate IMMUTABLE functions with constant arguments and may read index boundary values to
  improve estimates. No rows are returned to the client.
- Only a single `SELECT/INSERT/UPDATE/DELETE/MERGE` statement is sent; everything else (multiple statements,
  DDL, `EXPLAIN ANALYZE`, `SELECT INTO`) is rejected.

If you do not want these side effects, use `--snapshot` with `--shadow` instead of `--dsn`.

### Migration analysis (`migration`)

For every DDL statement the amount of work on the table (`metadata` / `scan` / `index_build` / `rewrite`) is
determined:

- **Measured with `--shadow`.** The statement runs in the shadow inside a transaction. A new `relfilenode` means
  the table was rewritten; increased `pg_stat_xact_user_tables` counters mean it was scanned. This shows
  PostgreSQL's **real** behaviour for this schema. For example `varchar(50)→varchar(100)`, `varchar→text` and
  `numeric(10,2)→numeric(12,2)` do not rewrite; `int→bigint` and a scale change do. Simple SQL functions are
  inlined, so a DEFAULT may not cause a rewrite even when marked VOLATILE. With a suitable `CHECK (x IS NOT
  NULL)`, `SET NOT NULL` skips the scan.
- **Without `--shadow` it is estimated by rules**, and the report says `estimated by rules`. For
  `ALTER COLUMN TYPE` the rules compare the column's type in the snapshot with the new one and know the
  changes PostgreSQL 18 makes without rewriting the table (measured): `varchar(n)` to a longer
  `varchar`, `varchar` or `text`; `text` to `varchar`; `numeric(p,s)` to `numeric(q,s)` with `q ≥ p` or to
  `numeric`; and `timestamp`, `timestamptz`, `time`, `timetz`, `interval`, `bit varying` to a precision or
  length that is not smaller. Such a change can still take long: PostgreSQL rebuilds the column's indexes when its
  collation changes (leaving out `COLLATE` resets it to the type's default), always rebuilds expression and
  partial indexes that use the column and the indexes of a partitioned table, and scans the table for a CHECK
  constraint on the column. These are reported as an index build or a scan. An index with a `COLLATE` of its own
  is counted as rebuilt although PostgreSQL keeps it; `--shadow` measures which ones are.
  A change that rewrites the table also verifies the column's foreign keys again, on either side; the duration
  includes reading and matching both tables (`FK_VERIFIED_AGAIN`). `ADD FOREIGN KEY` and `VALIDATE CONSTRAINT` are timed
  the same way; a small referencing table is timed as index lookups. Everything else counts as a rewrite: a `USING` expression, a
  domain or array type, `timestamp → timestamptz` (no rewrite only when `TimeZone` is UTC), and any column
  whose table an earlier statement of the script changes (type, add, drop, rename).
- The lock duration estimate uses the measured work.

Findings and **safe alternatives**. Alternative SQL is produced by transforming the statement's parse tree and
deparsing it with PostgreSQL's deparser; tests also run the alternatives in the shadow and check that they are
really lighter:

| Code | Problem | Safe alternative |
|---|---|---|
| `INDEX_NOT_CONCURRENT` | `CREATE INDEX` blocks writes | `CREATE INDEX CONCURRENTLY`; on a partitioned table `CREATE INDEX ... ON ONLY` + `CONCURRENTLY` per partition + `ALTER INDEX ... ATTACH PARTITION` |
| `DROP_INDEX_NOT_CONCURRENT` | `DROP INDEX` takes ACCESS EXCLUSIVE | `DROP INDEX CONCURRENTLY` |
| `FK_VALIDATION_SCAN`, `CHECK_VALIDATION_SCAN` | Full scan while adding a constraint | `... NOT VALID` + `VALIDATE CONSTRAINT` (SHARE UPDATE EXCLUSIVE) |
| `NOT_NULL_SCAN` | `SET NOT NULL` full scan | PostgreSQL 18: `ADD CONSTRAINT ... NOT NULL col NOT VALID` + `VALIDATE CONSTRAINT` |
| `UNIQUE_INDEX_BUILD` | `ADD UNIQUE/PRIMARY KEY` builds the index under a lock | `CREATE UNIQUE INDEX CONCURRENTLY` + `... USING INDEX` |
| `TYPE_CHANGE_REWRITE` | A type change rewrites the table | Expand/contract: new column, backfill in batches, short rename |
| `TYPE_CHANGE_INDEX_REBUILD` | A type change keeps the rows but rebuilds indexes (new collation, expression / partial index, partitioned table) | Write the column's `COLLATE`; or build the indexes `CONCURRENTLY` outside the change; expand/contract where the index cannot be dropped (constraint, foreign key, replica identity, partitioned table) |
| `TYPE_CHANGE_CHECK_SCAN` | A type change verifies the column's CHECK constraints again: full scan | Drop and add the constraint `NOT VALID` in the same statement + `VALIDATE CONSTRAINT` |
| `ADD_COLUMN_REWRITE` | Volatile default / STORED generated column | Add without default + `SET DEFAULT` + backfill in batches; or a PG18 `VIRTUAL` generated column |
| `TABLE_REWRITE` | `VACUUM FULL`, `CLUSTER`, `SET LOGGED/TABLESPACE` | pg_repack / pg_squeeze or a maintenance window |
| `REFRESH_BLOCKS_READS`, `DETACH_BLOCKS`, `ATTACH_SCAN` | Materialized view / partition operations | `CONCURRENTLY` variants, a matching CHECK constraint |
| `CASCADE_DROPS_FOREIGN_KEYS`, `CONSTRAINT_REFERENCED` 🔴 | `DROP CONSTRAINT` of a key that foreign keys reference: `CASCADE` drops them too and locks their tables; without it the statement fails | Drop the foreign keys first, one by one, with a short `lock_timeout` |
| `DEPENDENTS_EXIST`, `COLUMN_IN_USE` 🔴 | A `DROP` without `CASCADE`, or a type change, of something that other objects use: the statement fails | Drop or change the named objects first, in the same transaction |
| `CASCADE_DROPS_DEPENDENTS` | `CASCADE` also drops the views, columns and other objects that are named | Create again what is still needed |
| `ALREADY_EXISTS`, `DOES_NOT_EXIST`, `WRONG_OBJECT_KIND`, `NO_UNIQUE_KEY`, `AMBIGUOUS_COLUMN`, `NOT_NULL_MISSING`, `INVALID_VALUE`, `TYPE_MISMATCH`, `PARTITION_BOUND`, `NOT_GROUPED`, `NOT_ALLOWED_HERE`, `COLUMN_STATE`, `NEW_ENUM_VALUE`, ... 🔴 | PostgreSQL refuses the statement with this schema | Correct the statement, or take a new snapshot if it is out of date |
| `DEFAULT_PARTITION_SCAN` | `ATTACH PARTITION` / `CREATE TABLE ... PARTITION OF` locks the default partition ACCESS EXCLUSIVE and scans it | A CHECK constraint on the default partition that excludes the new range |
| `ATTACH_BUILDS_INDEX`, `ATTACH_VERIFIES_FK` | `ATTACH PARTITION` builds the parent's indexes the partition lacks and verifies the parent's foreign keys, with the partition locked ACCESS EXCLUSIVE | Build the indexes `CONCURRENTLY` and validate the same foreign key on the partition first |
| `CONCURRENT_INDEX_PARTITIONED`, `DETACH_CONCURRENTLY_DEFAULT` 🔴 | `CREATE INDEX CONCURRENTLY` on a partitioned table; `DETACH ... CONCURRENTLY` with a default partition (both error in PostgreSQL) | The `ON ONLY` steps above; a plain `DETACH` with a short `lock_timeout` |
| `LOCK_TIMEOUT_MISSING` | ACCESS EXCLUSIVE without `lock_timeout` | `SET lock_timeout = '5s'` + retry |
| `BREAKING_CHANGE`, `DATA_LOSS` | Rename, `DROP COLUMN/TABLE` | Expand/contract deployment order |

**Data-dependent failures.** Shadow tables are empty, so these failures do not show up in the shadow; they are
estimated from statistics instead:

- `WILL_FAIL_NULLS`: `SET NOT NULL` or `PRIMARY KEY` on a column with `null_frac > 0`.
- `WILL_FAIL_NOT_NULL`: adding a `NOT NULL` column without a default to a non-empty table.
- `MAY_FAIL_NULLS`, `MAY_FAIL_NOT_NULL`: the same, when it is not known whether the table has rows (never analyzed, or changed by the script before). A table that the script
  empties first (`TRUNCATE`, `DELETE` without `WHERE`) gives neither.
- `MAY_FAIL_DUPLICATES`: adding `UNIQUE` when `n_distinct` indicates duplicate values.

#### Counting on production (`--verify-data`)

Statistics are a sample. To know for sure, `check --dsn ... --verify-data` counts it on production before the
statement runs (with `row_security = off`: if a row-level security policy would hide rows from the reading role,
the count fails and says so instead of coming out low; give the role `BYPASSRLS` or run it as the table owner):

| Statement | Counted |
|---|---|
| `SET NOT NULL`, `ADD PRIMARY KEY` | rows where the column is NULL |
| `ADD PRIMARY KEY`, `ADD UNIQUE`, `CREATE UNIQUE INDEX` | key values that occur more than once; with `NULLS NOT DISTINCT`, repeated NULLs too |
| `ADD FOREIGN KEY` (not `NOT VALID`) | `MATCH SIMPLE`: rows whose key is fully set and has no parent; `MATCH FULL`: also rows whose key is partly NULL |
| `VALIDATE CONSTRAINT` of a `NOT VALID` foreign key | the same, with the key's columns, parent and `MATCH` type from the snapshot |
| `ADD CONSTRAINT name NOT NULL col` (PostgreSQL 18, not `NOT VALID`) | rows where the column is NULL, the inheritance children's included |
| `VALIDATE CONSTRAINT` of a `NOT VALID` `NOT NULL` constraint | the same, with the column from the snapshot's constraint definition |

Traditional inheritance (`CREATE TABLE ... INHERITS`) is counted the way PostgreSQL checks it: a foreign key reads
the parent table with `ONLY` (a key found only in a child table is missing) and checks only the referencing
table's own rows; a `UNIQUE` / `PRIMARY KEY` value repeated in a child table is no duplicate. `SET NOT NULL` and
a primary key's `NOT NULL` reach the children, so their rows are counted, unless the statement says
`ALTER TABLE ONLY`. A partitioned table's constraints cover its partitions. `CREATE UNIQUE INDEX ... ON ONLY` a
partitioned table creates an invalid index that reads no rows: it is not counted (`DATA_NO_CHECK`, info); each
partition's index checks the data when it is built.

- A violation is `DATA_VIOLATES` 🔴 (the statement will fail), no violation `DATA_VERIFIED`.
- If the script changes the counted data earlier (DML or `TRUNCATE` on the table or, for a foreign key, on the
  parent, including tables reached through FK cascades and `TRUNCATE ... CASCADE`; a data-changing `ALTER TABLE`;
  `ATTACH` / `DETACH PARTITION` and `INHERIT` / `NO INHERIT`, which add rows to the parent or take them away; a write to a table with an enabled trigger or a
  rule, which may write anywhere, triggers the script creates or enables included; a call of a `VOLATILE`
  function outside `pg_catalog`, or of one whose volatility is unknown, in any statement, `SELECT fn()`
  included (an unqualified name counts if any schema of `search_path` has a `VOLATILE` function of that name:
  argument types, which are not known here, can pick it over the built-in); `SET session_replication_role`; a `DO` block, ...), the count
  shows the data as it is now, not as the statement will see it: a violation is only a warning
  (`DATA_VIOLATES_NOW` 🟡) and a clean count is `DATA_NOT_VERIFIED` 🟡, never `DATA_VERIFIED`.
- A check on a column whose type the same `ALTER TABLE` changes is `DATA_NOT_VERIFIED`: PostgreSQL applies the
  type change before adding the constraint, whatever the written order, and the cast can merge values
  (`numeric` → `integer` rounds 1.2 and 1.4 to 1).
- **A count holds only for the moment it was taken.** Rows written after it can break the constraint before the
  migration runs; the note says when it counted. Run the check again right before the deploy, or rely on the
  `NOT VALID` + `VALIDATE CONSTRAINT` pattern, which PostgreSQL itself checks.
- Only `count(*)` results come back, never row values. The queries are built from table and column names found in
  the snapshot (production's catalog), quoted as identifiers; no text from the analyzed SQL is sent.
- They run on the read-only connection, each with `lock_timeout=200ms` and `--verify-timeout` (default 30 s).
  A check that cannot finish in time is `DATA_NOT_VERIFIED` 🟡.
- Counting reads the whole table (or the index), which costs I/O on production; that is why it is off by default.
  The same check is counted once per run, and one run reads at most `--verify-max-mb` (default 10 GB, from the
  snapshot's table sizes); checks beyond that are `DATA_NOT_VERIFIED` instead of run.
- Never a silent pass: CHECK constraints, expression or partial unique indexes (they would run expressions from
  the analyzed script on production), unique indexes with a per-column `COLLATE` or operator class (their equality
  may differ from the column's own), `MATCH PARTIAL` and columns missing from the snapshot are reported as
  `DATA_NOT_VERIFIED` 🟡, and so are tables that the script renames or replaces, `EXCLUDE` constraints (their operators come from the analyzed SQL), any other
  constraint type, `VALIDATE CONSTRAINT` of a CHECK constraint or of one the snapshot does not have
  (added earlier in the script), and domain constraints (`ALTER DOMAIN ... ADD CONSTRAINT` not `NOT VALID`,
  `VALIDATE CONSTRAINT`, `SET NOT NULL`), which check every column that uses the domain. Tests compare every
  answer with what PostgreSQL itself does with the statement, and a randomized test
  (`tests/test_randomized_verify_data.py`) does the same for random tables (plain, with an inheritance child,
  partitioned), random data and random constraints, on fixed seeds.
- The least-privilege role cannot count (it has no `SELECT` on tables): use a role that can read them.

### Sequence overflow (integer keys)

A column fed by a sequence (`serial`, identity, `DEFAULT nextval(...)`) stops accepting `INSERT`s at the lower
of the sequence's `MAXVALUE` and the column type's limit (`integer`: 2,147,483,647). The snapshot reads each
sequence's counter (`pg_sequences.last_value`; a counter, not row data). A statement that writes to or alters
such a table gets:

- `SEQUENCE_OVERFLOW_RISK` 🔴 / `SEQUENCE_NEAR_LIMIT` 🟡: the sequence has used `[thresholds]`
  `sequence_usage_red` (0.90) / `sequence_usage_yellow` (0.75) of its limit; the values left and the fix
  (moving to `bigint`, which rewrites the table) are shown.
- `SEQUENCE_NOT_WIDENED` 🟡: `ALTER COLUMN id TYPE bigint` on a **serial** column leaves its sequence `integer`
  (checked on PostgreSQL 18.7), so the limit does not move; `ALTER SEQUENCE ... AS bigint` is needed too. Identity
  columns follow the column type. A matching `ALTER SEQUENCE ... AS bigint` anywhere in the script counts.
- `SEQUENCE_VALUE_UNKNOWN`: the snapshot role could not read the counter (`SEQUENCE_VALUES_NOT_VISIBLE` in the
  snapshot); the analysis says so instead of reporting 🟢. The `setup-role` script's `preflight_stats.sequences()`
  function fixes this.

Not analyzed: sequences with a negative increment, sequences used only from application code, and the growth
between the snapshot and the deployment.

### Logical replication (publications)

The snapshot records publications and their tables (`pg_publication_tables`) and each table's replica identity.
Per the [documentation](https://www.postgresql.org/docs/18/logical-replication-publication.html), a published
table without a usable replica identity rejects `UPDATE` / `DELETE` on the publisher:

- `REPLICA_IDENTITY_MISSING` 🔴: `UPDATE` / `DELETE` / `MERGE` on such a table **will fail** (even when no row
  matches; checked on PostgreSQL 18.7). Adding a primary key or `REPLICA IDENTITY` earlier in the script is
  taken into account.
- `REPLICA_IDENTITY_REMOVED` 🔴: dropping the primary key / the replica identity index, or
  `REPLICA IDENTITY NOTHING`, makes every later `UPDATE` / `DELETE` on the table fail.
- `PUBLISHED_TABLE_DDL` 🟡: adding, dropping, retyping or renaming columns (or renaming the table) of a published
  table. [DDL is not replicated](https://www.postgresql.org/docs/18/logical-replication-restrictions.html):
  apply additive changes on the subscriber first, removals on the publisher first.
- `REPLICA_IDENTITY_FULL`, `TRUNCATE_REPLICATED`: informational.

`REPLICATION_LIMITS` lists what is not analyzed: the subscriber, `CREATE` / `ALTER PUBLICATION` in the script,
and `UPDATE` / `DELETE` reaching other tables through FK cascades or triggers. A snapshot taken by an older
version has none of this data (`OVERFLOW_REPLICATION_NOT_CAPTURED`).

### Transaction ID wraparound

The snapshot records each table's and the database's transaction ID / multixact age (`age(relfrozenxid)`,
`mxid_age(relminmxid)`; catalog values, readable by any role) and the vacuum freeze settings, including per-table
`reloptions`. Per the [documentation](https://www.postgresql.org/docs/18/routine-vacuuming.html):

- `ANTI_WRAPAROUND_VACUUM` 🟡: the table's age is past `autovacuum_freeze_max_age` (200M by default) or
  `autovacuum_multixact_freeze_max_age` (400M). An autovacuum "to prevent wraparound" is running or due, and it
  is **not interrupted** by a conflicting lock request. A statement needing `SHARE UPDATE EXCLUSIVE` or stronger
  (most DDL, `CREATE INDEX CONCURRENTLY`) waits for it, and the table's queries queue behind the statement.
  Plain `INSERT` / `UPDATE` / `DELETE` do not conflict and are not flagged.
- `WRAPAROUND_FAILSAFE` 🔴: the age is past `vacuum_failsafe_age` (1.6B), VACUUM's last-resort mode.
- `WRAPAROUND_IMMINENT` 🔴 (whole script): the database is within 40M transactions of the wraparound point; the
  server is already warning and refuses new XIDs below 3M.

The ages are those at snapshot time; they grow until the deployment. TOAST tables are not analyzed. A snapshot
taken by an older version has no ages (`WRAPAROUND_NOT_CAPTURED`).

### Large UPDATE / DELETE: running in batches

For an `UPDATE` or `DELETE` whose affected row count exceeds `rows_yellow`, a `DO` block is suggested that does
the same work in primary-key order, 10,000 rows per turn, each turn in its own transaction (`BATCH_ALTERNATIVE`,
a quick fix in VS Code). Row locks are held for one turn only, WAL is produced in pieces, and if interrupted,
completed turns are kept.

- Rows are visited **exactly once** in key order, also when the row keeps matching the condition, as in
  `SET v = v + 1`; the loop never runs forever. The first turn and the following turns are separate queries, so
  every turn starts with an index range and large tables do not slow down quadratically.
- Only statements whose meaning cannot change are rewritten: a single target table; no `FROM`, `USING`, `WITH`,
  `RETURNING` or `WHERE CURRENT OF`; the key is not changed; the table has a single-column NOT NULL unique key.
  Otherwise no alternative is offered.
- Tests check on real PostgreSQL 18 that the batched version gives **exactly the same result** as the original
  statement: a condition with an alias and `OR`, a statement without `WHERE`, `v = v + 1`, and DELETE.
- Difference: batched execution is not atomic; other transactions can see the partial result between turns. It
  does not run inside a transaction block (PostgreSQL raises an error).

### Risk score (`risk`)

Every statement and the whole script get 🟢 **Low risk**, 🟡 **Caution** or 🔴 **High risk**, always with the
reasons that produced the level. Rules:

- 🔴: the statement will fail (it failed in the shadow, statistics show NULLs or duplicates, `CONCURRENTLY` in a
  transaction), `DROP TABLE` / `TRUNCATE`, more than 1 million rows (or more than 50% of a table with at least
  10 thousand rows), a strong lock held longer than 10 s, a query breaking after the migration or its cost
  growing more than 10×.
- 🟡: more than 10 thousand rows, a strong lock longer than 1 s, missing `lock_timeout`, every migration finding
  with a safe alternative, FK risks, plan regressions.
- **An incomplete analysis is never 🟢.** An unknown row count, a trigger that cannot be analyzed, a missing
  snapshot or estimate source make it at least 🟡.
- 🟢 also comes with its scope: "No significant risk was found by the analyses performed (parse, impact, locks,
  ...)."
- Thresholds can be tuned in `.preflight.toml` under `[thresholds]`.

## IDE mode

### VS Code extension

[vscode-extension/](vscode-extension/README.md): shows a risk / rows / lock summary above every statement
(CodeLens). 🔴/🟡 statements appear in the Problems panel. Safe alternatives are applied with one click (quick
fix), details open in a panel and rollback scripts are generated from the editor. The `preflight` CLI does all
the analysis.

### `preflight gate` — right before the deploy: is it safe to run now?

The most common cause of migration outages is not the migration's own work but the **lock queue**. An
`ALTER TABLE` waits for a long transaction that holds a conflicting lock, and every new query on the table
queues up behind the `ALTER`. Statistics cannot predict this; only a look at production at deploy time can:

```bash
preflight gate migrations/V42__add_column.sql --dsn-env PREFLIGHT_DSN && psql -f migrations/V42__add_column.sql
```

```
✖ WAIT  (1 tables/indexes, sampled for 2 s)
  • pid 4711: ACCESS SHARE on shop.users; the migration needs ACCESS EXCLUSIVE
    (report / report-job / idle in transaction, transaction 1,840 s)
→ Run the migration with 'SET lock_timeout = '2s';' and retry a few times on failure …
```

- `pg_locks` is sampled several times. Sessions that hold a lock conflicting with the migration's locks in every
  sample, and sessions already waiting in the queue, count as blockers. `pg_locks` is readable by every role.
- `CREATE INDEX CONCURRENTLY`, `REINDEX CONCURRENTLY` and `DETACH PARTITION CONCURRENTLY` wait for **every**
  older transaction in the database; those are listed too. They are recognized from the parse tree, so a comment
  that says CONCURRENTLY does not count (`REFRESH MATERIALIZED VIEW CONCURRENTLY` does not wait for them).
- Prepared transactions (`PREPARE TRANSACTION`) keep their locks until someone commits or rolls them back; their
  locks have no `pid`. They are reported by `gid` (`pg_prepared_xacts`), always count as blockers, and a
  `PREPARED_TRANSACTIONS` warning lists them.
- Without `ONLY`, `CREATE INDEX`, `TRUNCATE`, `DROP TABLE` and most `ALTER TABLE` subcommands on a partitioned
  table lock every partition too; the gate checks the partitions in the snapshot. Subcommands that stay on the
  parent (`REPLICA IDENTITY`, `SET TABLESPACE`, `OWNER TO`, row level security, column options, ...) and
  `CREATE INDEX ON ONLY` (catalog only, instant) were measured in `pg_locks` on PostgreSQL 18.
- Inheritance children (`CREATE TABLE ... INHERITS`) are listed for every statement that reaches them: most
  `ALTER TABLE` subcommands, `TRUNCATE`, `LOCK TABLE`, `DROP TABLE ... CASCADE`, `VACUUM`, `ANALYZE`, `SELECT`,
  `UPDATE`, `DELETE` and `MERGE` without `ONLY`. A child in a schema the snapshot does not cover is listed by name, with the
  warning `INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT`.
- **A statement whose locks cannot be known is never a "go".** Dynamic SQL, code that changes the schema inside a `DO` block, `CALL` or function,
  writes to a view that the script creates or changes, a `... CASCADE` drop with a snapshot from before 0.4.51 and the like give `? NOT FULLY CHECKED` and are listed with
  the reason. Check them yourself, then run with `--allow-unknown`: the known locks are still checked, the statements are
  still listed, and the exit code is 0 if nothing blocks.
- `STATEMENTS_FAIL` names the statements that fail whatever the locks are, according to the report. It does not change the verdict.
- A table that is in neither the snapshot nor the script gives the same verdict, whatever the statement (`TABLE_NOT_IN_SNAPSHOT`): its foreign keys
  and partitions are unknown. Take the snapshot with every schema the script uses. `DROP ... IF EXISTS` of a table missing from a schema
  the snapshot covers does nothing and is not counted.
- **Unqualified names follow the script's own `search_path`**: `SET [LOCAL]`, `SET SCHEMA`, `RESET`, `DISCARD ALL`, `set_config()`, `SET ROLE`,
  transactions and savepoints, in `check`, `ci`, `gate` and `rollback` alike. A name is unknown, not guessed, when the path has a schema that is not in the
  snapshot, comes from a `DO` block or a value that is not a constant, or depends on a `SET LOCAL` outside a transaction (it does nothing in psql,
  but it works in a tool that runs the file in one transaction). Not seen: a path changed inside a called function, and temporary tables that the session had before the script.
- `REINDEX` also waits for sessions that only read the table: a query locks every index of the tables it reads.
- Locks that depend on the data (foreign key checks, tables that a trigger, an event trigger or a function in a default or constraint uses) are in the `check` report, but the gate does not
  wait for them.
- Queries and `INSERT`, `UPDATE`, `DELETE`, `MERGE` on a partitioned table list every partition. Which of them are really locked depends on
  partition pruning, which is not worked out: `WHERE id = 5` may lock only one. The report marks them ("if the statement reaches it"), and a
  session that holds such a partition makes the gate say `✖ WAIT`, with the note `PARTITION_MAY_BE_PRUNED`.
- Transaction age, state and application name come from the `setup-role --activity` function, which returns no
  query texts. A privileged role uses `pg_stat_activity`. Without either, the `ACTIVITY_HIDDEN` note is added.
- With 8 or more sessions running a statement in this database (the median of the samples), a `SERVER_BUSY`
  warning says the migration may take longer than predicted: the durations do not include other load. 8 is the
  smallest load the [benchmark](benchmarks/RESULTS.md) measured; set what is unusual on your server with
  `busy_sessions_yellow` under `[thresholds]` in `.preflight.toml` (or the file given with `--config`). It does not change the verdict or the exit code,
  and the tool does not know how many CPUs the server has.
- Exit code: `0` safe to run now, `1` wait or not fully checked. Read-only; it never touches any session.

### `preflight rollback` — rollback script

```bash
preflight rollback query.sql --dsn-env PREFLIGHT_DSN -o .preflight-rollback/
```

This is the **only command that reads row data from production** (the IDE mode exception). Safeguards:

- **Confirmation and limit.** It asks before reading (`--yes` skips this). The connection is read-only. The
  whole backup is taken in a single `REPEATABLE READ READ ONLY` transaction, so parent and child rows come from
  the same snapshot; each statement runs in its own savepoint, so one failing backup query does not drop the
  statements after it. The row limit per statement (all its backup queries together, cascade levels included)
  is set with `--max-rows` (default 10,000). The backup runs with `row_security = off`: a row-level security
  policy that would hide rows from the reading role refuses the plan (`ROLLBACK_RLS`) instead of leaving them
  out of the backup.
- **What a backup can miss.** Every backup reads the data as it is before the script. When an earlier statement
  of the same script changes a table this one reads, rows it makes match are not in the backup
  (`ROLLBACK_EARLIER_CHANGE`). "Reads" covers the target, tables in FROM / USING / sub-selects, the tables under
  a view (views of views too; names in a view body are resolved with the `search_path` of the session that took
  the snapshot, as `pg_get_viewdef` wrote them; names in the statement itself with the script's own `search_path`, and the plan is refused with `ROLLBACK_SEARCH_PATH`
  when it cannot be told which table is meant; it is refused with `ROLLBACK_TABLE_REPLACED` when an earlier statement drops or renames one of these tables), and child tables reached through FK cascades. "Changes" covers
  the FK actions of the earlier statement, each with the event it makes in the child: ON DELETE CASCADE deletes
  there, ON DELETE SET NULL / SET DEFAULT and the ON UPDATE actions update there, and that update follows the
  child's own referencing ON UPDATE actions. `TRUNCATE ... CASCADE` empties every referencing table whatever
  its FK action. A view whose definition is missing from the snapshot is reported (`ROLLBACK_VIEW_UNKNOWN`).
  A row condition (WHERE, WITH, FROM / USING) whose value can change between the backup and the statement is a
  warning (`ROLLBACK_VOLATILE_CONDITION`): a VOLATILE function (`random()`, `nextval()`, `uuid_generate_v4()`
  ...), a STABLE built-in (`now()`, one-argument `age()` / `mxid_age()`, `txid_current()`, `pg_stat_get_*()`,
  `current_user` ...), a STABLE user function, `current_date` & co, or `'now'::date`. Only the STABLE built-ins
  known to depend on session settings alone (`concat()`, `format()`, `date_trunc()` / `extract()` / `to_char()`
  of timestamptz, `to_tsvector()` ...) give an info note instead, asking to run the backup and the statement
  with the same settings (`ROLLBACK_SESSION_DEPENDENT`); a STABLE built-in not on that list is a warning, never
  a silent pass. Volatility comes from `pg_proc.provolatile` of every function, built-in ones
  included, by argument count; an unqualified name is resolved along `search_path`, schema names with their
  exact case.
- **Output.** `rollback.sql` (the rollback script) and `backup.json` (the backed-up rows). A `.gitignore` is
  added to the output directory, the directory is 0700 and the files are readable by their owner only;
  symbolic links are refused. **The script is not run**; the
  user reviews and runs it.
- **DELETE.** The rows to be deleted and all child rows deleted by FK cascades are backed up. Old values of child
  rows changed by `ON DELETE SET NULL / SET DEFAULT` are kept too: only the columns the action changes
  (`SET NULL (col, ...)` included), restored only where they still hold the value the action wrote (NULL, or a
  default without function calls; other defaults get a `ROLLBACK_PARTIAL_GUARD` warning). If the FK triggers may
  not fire when the statement runs (`session_replication_role = replica`, `DISABLE TRIGGER ALL` on the parent,
  in the script or already in the live database), a DELETE with FK actions is not rollbackable
  (`ROLLBACK_FK_TRIGGERS_OFF`). `ALTER DATABASE ... SET session_replication_role = replica` counts the same way
  unless the script sets `origin` itself; the same setting for single roles (`ALTER ROLE ... SET`) gives a
  warning (`ROLLBACK_REPLICA_ROLE_SETTING`), since which role runs the migration is not known. A setting the
  client passes (`PGOPTIONS='-c session_replication_role=replica'`) cannot be seen at all: do not run a
  migration with FK actions that way. Restore order: parent first, then children.
  The cascade is followed level by level to the bottom, self-referencing trees included; a row reached through
  several FKs or paths is backed up and re-inserted once, after every deleted row it references through any
  enforced FK. Rows referencing each other in a cycle are kept in one INSERT (one table), or the cycle's
  DEFERRABLE FKs are deferred, or its nullable FK columns are inserted as NULL and written back by an UPDATE;
  a cycle none of these breaks makes the statement not rollbackable (`ROLLBACK_CASCADE_CYCLE`). Past 5 levels the backup stops
  with a warning (`ROLLBACK_CASCADE_DEPTH`).
  `OVERRIDING SYSTEM VALUE` for `GENERATED ALWAYS` identity columns and skipping generated columns are handled
  automatically.
- **UPDATE.** The old values of the changed columns are backed up. **Guard:** if the SET expressions are
  deterministic, the new values are computed too, and the rollback only applies to rows still holding them; a
  change made in between by someone else is not overwritten. When `UPDATE ... FROM` matches a row with several
  source rows that give different new values, PostgreSQL writes an unpredictable one of them: that column is
  left out of the guard (`ROLLBACK_AMBIGUOUS_FROM`). The guard compares the text form, so it works for types without `=` (`json`, `xml`, `point`).
- **UNIQUE columns whose values move from row to row** (`SET pos = pos - 1`) are written back in an order that never collides; deferrable constraints are
  deferred. For expression indexes and exclusion constraints the order is not worked out: the plan warns (`ROLLBACK_UNIQUE_ORDER`) that the script may
  fail with "duplicate key" and change nothing.
- **Columns that the script changes itself.** A statement that uses a column which an earlier statement adds, renames, drops or gives another type is
  refused (`ROLLBACK_COLUMN_UNKNOWN`, `ROLLBACK_COLUMN_CHANGED`); if a later statement does it, that is a warning: undo that statement first.
- **Value format.** Values are stored in PostgreSQL's text form (`'value'::type`), the round-trip format COPY
  uses, which works for every type.
- **Not supported** (reported with the reason): INSERT (keys cannot be known in advance; delete with
  `RETURNING`), MERGE, TRUNCATE, DDL, parameterized statements, key column updates (`ROLLBACK_KEY_UPDATE`) and tables without a key
  (identical rows cannot be matched reliably). A unique index with a per-column COLLATE or operator class is not
  used as the key: its equality can be finer than the column's `=`, which the rollback matches with. Only an
  index's key columns identify a row; its `INCLUDE` columns are not part of the key (they may be NULL and may be
  updated). Side effects of triggers (those the script creates included) and of `VOLATILE` functions the
  statement calls are not rolled back; the report says so, and for `DO ALSO` rules too. A `DO INSTEAD` rule
  on a backed-up table makes the statement not rollbackable (`ROLLBACK_RULE_INSTEAD`): it rewrites the
  statement and the rollback script's own `INSERT` / `UPDATE`. A `DELETE` / `UPDATE` without `ONLY` on a table
  with inheritance children (`CREATE TABLE ... INHERITS`) changes the children's rows too and is not
  rollbackable (`ROLLBACK_INHERITANCE`): their rows would come back in the parent without the children's own
  columns. Write it with `ONLY`; the script's `UPDATE`s use `ONLY` as well, since a key is unique per table, not
  across the hierarchy. Partitioned tables are not affected. A cycle is broken with a temporary NULL only when no
  CHECK constraint, `NULLS NOT DISTINCT` unique index, unique / exclusion expression or `NOT NULL` domain on the
  column would reject it.

Tests do a round trip on real PostgreSQL 18: back up → run the statement → run the script → check that every row,
including cascade-deleted child rows, is exactly as before.

`check` and `rollback` also take `--dsn-env VARIABLE`, which reads the connection string from an environment
variable so the password does not appear on the command line (process list).

## CI integration

### `preflight ci`

```bash
preflight ci --base-ref origin/main --snapshot snapshot.json     # changed SQL files
preflight ci migrations/V7__x.sql migrations/V8__y.sql --snapshot snapshot.json
preflight ci --base-ref origin/main --snapshot snapshot.json --json-out r.json --markdown-out r.md
```

- Files come from the command line; otherwise the files changed in `git diff <base>...HEAD` are used, filtered by
  the `include` / `exclude` globs of the configuration.
- Files are analyzed in order (V1, V2, …) in **the same shadow database**, so a later migration sees the tables
  and indexes created by earlier ones.
- With `queries`, the critical queries are planned before the first file and after the last; regressions count
  towards the risk score.
- A snapshot older than `max_snapshot_age_days` gives a 🟡 warning.
- Exit code: `1` if the overall risk reaches the `fail_on` threshold, otherwise `0`. `check` also takes
  `--fail-on red|yellow|never` (default `never`).
- `--github`: writes the job summary (`GITHUB_STEP_SUMMARY`) and step outputs (`risk-level`, `failed`) and adds a
  report comment to the PR; every later push **updates the same comment**. If the comment cannot be written
  (e.g. the read-only token of a fork PR) the check still works; the result is in the job summary and the exit
  code.

### pre-commit

With [pre-commit](https://pre-commit.com), staged migrations are checked before every commit:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/Zeynepkaya28/sql-preflight
    rev: v0.4.66
    hooks:
      - id: sql-preflight
        args: [--snapshot, snapshot.json]   # optional; without a snapshot only parsing is done
```

The hook runs `preflight ci --filter` on the staged `.sql` and `.py` files; `--filter` keeps only the files that
`.preflight.toml` selects (`include` / `exclude` / `[[generate]]`), so Django and Alembic migrations are covered
by their presets. The commit is stopped when the risk reaches `fail_on`. The hook never connects to production;
add `--no-shadow` to skip the shadow database (no Docker needed).

### Configuration: `.preflight.toml`

Example: [examples/.preflight.toml](examples/.preflight.toml). Settings: `fail_on`, `lang`, `include`,
`exclude`, `queries`, `search_path`, `shadow`, `shadow_image`, `max_snapshot_age_days`, `[ignore]`,
`[thresholds]`, `[throughput]`, `[[generate]]`. `ci` reads the file from the repository root, `check` and `gate` from the
working directory (or `--config`); the `--fail-on` value of `check` is independent of the configuration.
Unknown settings are an error, so typos are never silently ignored. `[thresholds]` and `[throughput]` values must
be positive numbers; `inf` switches a threshold off.

### Migration tools (`[[generate]]`)

`ci` analyzes `.sql` files as they are. For tools whose migrations are not plain SQL, a `[[generate]]` rule
turns the changed file into the SQL that will run:

- **command** rules run a command without a shell in the repository root; the SQL on its standard output is
  analyzed. If the command fails, the file is reported as 🔴, never skipped. Line numbers refer to the generated
  SQL (`GENERATED_SQL` note). The command does not get the production DSN or the CI tokens
  (`PREFLIGHT_DSN`, `PREFLIGHT_SHADOW_DSN`, `GITHUB_TOKEN`, `GH_TOKEN`, `ACTIONS_*_TOKEN`), nor libpq's
  `PGPASSWORD`, `PGPASSFILE`, `PGSERVICEFILE`, `PGSSLKEY`, `PGSSLPASSWORD`, nor the variable `ci --dsn-env` names,
  nor any variable that holds a connection string to the run's production or shadow server, database and user
  (e.g. `DATABASE_URL`, written as a URI with `postgres://` or `postgresql://` or as `key=value`): it comes from the PR's `.preflight.toml` and usually imports the PR's own code, and it only
  needs to print SQL. Other variables of the job (cloud credentials, for example) are passed on: keep secrets
  the generator does not need out of the job that runs `ci`.
- **section** rules (dbmate, goose) keep only the forward ("up") part of a file that also holds the rollback, so
  the rollback's `DROP` statements are not reported as risks. Line numbers stay those of the file. The tool's
  own transaction is kept (`BEGIN` … `COMMIT`), unless the file turns it off (`transaction:false`,
  `-- +goose NO TRANSACTION`); so a `CREATE INDEX CONCURRENTLY` without it is caught
  (`NOT_ALLOWED_IN_TRANSACTION`).

```toml
[[generate]]
preset = "alembic"      # or "django", "dbmate", "goose"

# Your own tool: 'match' is a regular expression on the repository-relative path; its named groups,
# the named groups of 'content' (searched in the file), 'defaults' and {path} / {stem} / {parent}
# fill in the 'command' arguments.
[[generate]]
name = "mytool"
match = 'db/(?P<name>\w+)\.py$'
command = ["python", "scripts/print_sql.py", "{name}"]
```

| Tool | How |
|---|---|
| Django | `preset = "django"`: `python manage.py sqlmigrate <app> <name>` |
| Alembic | `preset = "alembic"`: `alembic upgrade <down_revision>:<revision> --sql` ([offline mode](https://alembic.sqlalchemy.org/en/latest/offline.html)); both revisions are read from the file, the first one starts at `base`. Needs `alembic.ini` in the repository root (or override `command` with `-c`). Merge revisions (several `down_revision`s) are reported, not guessed |
| dbmate | `preset = "dbmate"` (`db/migrations/*.sql`; change `match` for another directory) |
| goose | `preset = "goose"` (any `.sql` file with `-- +goose Up`; other `.sql` files stay plain SQL) |
| golang-migrate | Plain SQL; skip the rollbacks: `exclude = ["**/*.down.sql"]` |
| Flyway | Plain SQL; skip undo migrations: `exclude = ["**/U*__*.sql"]` |
| sqitch | Plain SQL; only deploy scripts: `include = ["deploy/**/*.sql"]` |
| Prisma | Plain SQL (`migrations/*/migration.sql`): nothing to configure |
| Rails, Laravel, Knex, TypeORM, Liquibase (XML/YAML) | These print SQL only with a database connection, so there is no preset; generate the SQL with your own `command`, or `preflight check -` |

`check` also reads standard input: `python manage.py sqlmigrate shop 0042 | preflight check -`.

> The commands come from `.preflight.toml` in the repository. A pull request from a fork can change that file too,
> but with the `pull_request` trigger that is the same as running the PR's own code on a runner without secrets.

### Accepting risks (a reason is required)

```sql
-- preflight-ignore: INDEX_NOT_CONCURRENT -- the table is empty; runs in the nightly maintenance window
CREATE INDEX ...;
```

Or project-wide in `.preflight.toml`: `[ignore] CODE = "reason"`. An accepted risk no longer affects the level
but **stays visible in the report, with its reason**. A `preflight-ignore` without a reason is rejected and
reported as a warning. The comment must be on the lines right above the statement.

### GitHub Action

```yaml
- uses: Zeynepkaya28/sql-preflight@v0   # pin to a commit SHA for the strictest security
  with:
    snapshot: .preflight/snapshot.json
    queries: db/critical_queries.sql
    fail-on: red
    lang: en            # the default; tr for Turkish
```

Complete examples:

- [examples/github-actions/sql-preflight.yml](examples/github-actions/sql-preflight.yml) — PR check
- [examples/github-actions/preflight-snapshot.yml](examples/github-actions/preflight-snapshot.yml) —
  scheduled snapshot

Inputs: `snapshot`, `files`, `base-ref`, `config`, `queries`, `fail-on`, `shadow`, `comment`, `dsn`,
`github-token`, `comment-author`, `python-version`, `working-directory`, `lang`. Outputs: `risk-level`, `failed`, `report-json`,
`sarif` (files are set only when a report was produced; empty on a tool error — exit code 2 and above).

**Which comment is updated:** only a report comment written by the token's own account. With the default
token (`github.token`) the action names that account itself: `github-actions[bot]`. A GitHub App's installation
token cannot look its account up, so a report comment by any bot account is taken then; if several bots have
one, the run warns. Set `comment-author: my-app[bot]` (CLI: `PREFLIGHT_COMMENT_AUTHOR`) to update only that
account's comment; a wrong name is reported as an error.

**Findings on the PR diff:** when the `sarif` output is uploaded with `github/codeql-action/upload-sarif`, every
finding appears on its line and in the repository's *Code scanning* tab. Accepted risks stay as "suppressed",
with their reason (ready in the example workflow). `check --sarif` and `ci --sarif-out` produce the same output.

### GitLab CI

[examples/gitlab/.gitlab-ci.yml](examples/gitlab/.gitlab-ci.yml): a scheduled snapshot job and the merge request
check. Findings appear in the MR's **Code Quality** section (`ci --codequality-out`); the Markdown report is
attached as an artifact. The shadow database runs in the `docker:dind` service: with
`DOCKER_HOST=tcp://docker:2375` the tool reaches the container at the `docker` address.

**Versions:** `@v0` follows the latest 0.x release; use `@v0.4.66` for a specific release, or a commit SHA for the
strictest security.

**Security design**

- **Use `pull_request`, never `pull_request_target`.** The Action runs the PR's DDL in the shadow database to
  measure it. That SQL runs as an unprivileged role in a restricted container (see
  [Security model](#security-model)), but it is still untrusted code. With `pull_request` it stays on a
  temporary runner without secrets; `pull_request_target` runs code from forks where secrets and a token with
  write access are available.
- **PR workflows never connect to production.** The production connection string lives only in the scheduled
  snapshot workflow, in a protected `environment`. Code in a PR (forks included) cannot reach it. The snapshot is
  passed on as an artifact; the PR workflow downloads it with `actions: read`.
- **The supply chain is pinned.** Third-party actions are pinned to commit SHAs, Python dependencies (build tool
  included) to their hashes (`requirements/`). No versions are resolved from PyPI at run time. Dependabot updates
  the pins, CodeQL scans the code, and releases carry a Sigstore-signed build attestation. Details and
  vulnerability reporting: [SECURITY.md](SECURITY.md).
- **The connection string never reaches the command line.** The `dsn` input is passed to the CLI through an
  environment variable (`--dsn-env`), so it does not appear in the process list.
- **No script injection.** Inputs are never embedded in scripts with `${{ }}`; they are passed only through
  environment variables. Tests check this both statically and by running the script with a malicious input.
- **The PR comment is sanitized.** SQL and table names come from the PR and are treated as untrusted input:
  `@` mentions are broken, HTML is escaped, table cells and code blocks cannot break out. The comment is shortened
  to GitHub's limit; the full report is in the JSON.
- **The snapshot may contain real data samples.** `most_common_vals` and `histogram_bounds` in `pg_stats` are
  values sampled from the tables (e.g. email addresses). `preflight snapshot` strips them automatically for
  columns whose names suggest personal or secret data (email, phone, tc_kimlik, iban, address, password, token,
  birth date, salary, ...), and for expression indexes over such columns; `--no-auto-redact` turns this off.
  Names do not catch everything, so strip other sensitive columns yourself:

  ```bash
  preflight snapshot -o snapshot.json --redact '*.users.email' --redact '*.*.phone'
  ```

  For stripped columns `null_frac`, `n_distinct` and `correlation` are kept. Equality conditions on them are
  estimated with `n_distinct`, range conditions with the planner's defaults, so plans may differ from production.
  The snapshot also contains function and view definitions; if they hold secrets, restrict access to the
  artifact and its retention.

## Shadow database

An empty PostgreSQL 18 database that produces **the same plans** as production without connecting to it. It is
built in a temporary `postgres:18` Docker container and removed afterwards, or, without Docker, on a server you
provide ([`--shadow-dsn`](#without-docker---shadow-dsn)).

1. The schema is recreated from the snapshot: schemas, extensions, enum/domain/composite types, sequences,
   functions, tables (partitions, generated/identity columns, collations, storage parameters), constraints,
   indexes, FKs, views and materialized views.
2. Statistics are transferred with PostgreSQL 18's `pg_restore_relation_stats` / `pg_restore_attribute_stats`;
   production's planner settings are applied. Autovacuum is off in the shadow and ANALYZE never runs (it would
   overwrite the transferred statistics).
3. **Table and index files are extended to their production size as sparse files.** The planner scales row
   counts by the file's current number of blocks; without this step estimates for empty tables drop to 0. Sparse
   files take no disk space (a 100 GB table ≈ 0 KB) and contain no rows.

**Verification:** the approach was first validated with a prototype: statistics alone gave the same plan as
production for 2 of 13 queries, file extension for all 13 ([prototypes/RESULTS.md](prototypes/RESULTS.md)).
Tests now check the same plan and row estimate for 19 queries (partitions, views, materialized views, function
indexes, FK joins) on every run. For your own database:

```bash
preflight shadow-verify queries.sql --dsn "postgresql://preflight_ro@db/prod" -s app
```

**Known limits** (stated explicitly in the report):

- For range conditions on values **outside the histogram** that were added after the last ANALYZE, the
  production planner reads the index's real boundary value; this cannot be imitated without reading row data.
- **GIN indexes** compute their costs from statistics in their own metapage, which cannot be transferred
  without data (`GIN_COSTS_APPROXIMATE`). Row estimates are not affected.
- **Extended statistics** (`CREATE STATISTICS`) cannot be restored in PostgreSQL 18.
- **B-tree height:** the planner reads an index's height from its metapage, and the shadow's indexes are
  empty (height 0). Each index descent therefore costs slightly less in the shadow. In a nested loop this
  is paid once per outer row (measured: ~3% cheaper on a 50,000-row join), so when production's join
  strategies are within a few percent of each other the shadow may pick the nested loop.
- Foreign tables and C-language functions are not created in the shadow.

### Without Docker (`--shadow-dsn`)

```bash
PREFLIGHT_SHADOW_DSN="postgresql://postgres:...@shadow-host/postgres" preflight check migration.sql --snapshot snapshot.json
```

`check`, `ci`, `plan-diff` and `shadow-verify` accept `--shadow-dsn` (or the `PREFLIGHT_SHADOW_DSN` environment
variable) and build the shadow on that server instead of a container. Tests check that it plans the same as
the Docker shadow.

- It must be a **dedicated, empty PostgreSQL 18 server**, never production: the shadow runs the analyzed SQL and
  resizes data files. The tool refuses a server that is not PostgreSQL 18, is a standby, has any database other
  than `postgres` / `template0` / `template1` or any user table, or a connection that is not a superuser.
- File sizes are set with `COPY ... TO PROGRAM 'truncate -s ...'`, which runs on the server host as the operating
  system user that runs PostgreSQL ([COPY](https://www.postgresql.org/docs/18/sql-copy.html)); the server must run
  on Linux or macOS.
- Run it with `autovacuum=off`; otherwise the report warns (`SHADOW_AUTOVACUUM_ON`) that ANALYZE may overwrite
  the restored statistics.
- Shadow databases are created from `template0`, so objects added to the server's `template1` never reach them.
- Each run creates its own runner role (`preflight_runner_<random>`) and drops its databases and that role at the
  end. The container sandbox (dropped Linux capabilities, process limit) does not apply here: isolate the server
  yourself.

## `preflight plan-diff` — compare the baseline plan with the new plan

```bash
# Effect of a migration on existing queries: plan → apply the migration to the shadow → plan again
preflight plan-diff queries.sql --migration migration.sql --snapshot snapshot.json

# Old and new version of a query
preflight plan-diff old.sql --after new.sql --snapshot snapshot.json --show-plans --json
```

For every query a verdict (`regression` / `improvement` / `unchanged` / `changed` / `broken`) is reported with
reasons:

| Code | Meaning |
|---|---|
| `INDEX_SCAN_LOST` | Index use turned into a full table scan; the migration step that dropped the index is named |
| `INDEX_NOW_USED` | An index added by the migration is now used |
| `COST_REGRESSION` / `COST_IMPROVEMENT` | The estimated cost changed more than 1.5× |
| `SORT_ADDED` | A Sort step was added because the index providing the order is gone |
| `JOIN_STRATEGY_CHANGED`, `PARALLELISM_CHANGED`, `ESTIMATE_CHANGED` | Plan structure / estimate changed |
| `QUERY_BREAKS` | The query fails after the migration (e.g. a renamed column) |
| `MIGRATION_STEP_FAILED` | A migration step failed in the shadow; since the schema matches production, it will very likely fail there too (e.g. the type of a column used by a view cannot change) |
| `STATS_LOST_AFTER_MIGRATION` | A column's statistics are deleted when its type changes; plans can go wrong until ANALYZE runs |

Costs are the planner's abstract units; only two plans on the same server with the same settings can be compared.

Exit codes: `0` success, `1` risk threshold exceeded (`--fail-on`), `2` unreadable file / syntax error / invalid
snapshot, `3` connection error, `4` the shadow database could not be started.

### `preflight calibrate` — tune duration estimates from production's history

```bash
preflight calibrate --dsn-env PREFLIGHT_DSN
```

```
  index_key_mb_per_s: 6 samples (app.orders, app.events) → suggested 40 (default 15)
  rewrite_mb_per_s: 2 samples (app.users) → suggested 85 (default 40)
  dml_rows_per_s: 11 samples (app.events, app.orders) → suggested 38,000 (default 20,000)
  scan_mb_per_s: no samples (the default 150 stays)
```

`pg_stat_statements` also records past DDL (`track_utility`). This command classifies the work of earlier
`CREATE INDEX` / `ALTER TABLE` statements with the same rules as the lock analysis and computes MB/s; it computes
rows/s from large `UPDATE` / `DELETE` statements. The suggestion is half the median rate (`--safety-factor`).

- `min_exec_time` is used for DDL; the mean includes time spent waiting for the lock.
- `CONCURRENTLY` statements and tables smaller than 10 MB are not counted.
- Table sizes are today's. Once a type change has been applied, the rules no longer see it as a rewrite; the most
  reliable samples are `CREATE INDEX` and large DML.
- Query texts are parsed in memory only; the output contains only table names and numbers. Seeing other users'
  texts needs a superuser or `pg_read_all_stats`; hidden ones are reported with `WORKLOAD_HIDDEN`.

### `preflight snapshot` — take schema + statistics from production

```bash
preflight snapshot --dsn "postgresql://preflight_ro@db.example.com/prod" -o snapshot.json
PREFLIGHT_DSN="postgresql://..." preflight snapshot -o snapshot.json --schema public --schema billing
```

For the connecting role, the least-privilege role created with `preflight setup-role` is recommended (see
[Security model](#security-model)).

The snapshot (JSON) contains: the server version, settings that affect the planner (`random_page_cost`,
`work_mem`, `enable_*` …), tables (`reltuples`, `relpages`, `relallvisible`, `relallfrozen`, size), columns,
indexes, constraints, foreign keys (`ON DELETE` action, PG18 `NOT ENFORCED`), triggers (with the function
source), event triggers, rules, `pg_stats` rows, extended statistics definitions, and for the shadow database types, sequences,
functions, views and partition definitions. The format is versioned (`format_version: 2`); loading an older
snapshot asks you to take it again. Snapshots taken with 0.4.14 or earlier have no key column count for indexes
(`n_key_columns`); it is then read from the index definition, and an index without one is not used as a key.

**Speeds.** If `pg_stat_statements` has fewer than 3 samples for the scan speed and `track_io_timing` is on, the
scan speed is taken from `pg_stat_io` instead: client backends' relation reads (`read_bytes` / `read_time`,
[pg_stat_io](https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-IO-VIEW)), at least 1 GB,
with the same 50% margin. That rate leaves out CPU time and also counts reads served from the kernel page cache, so
it is an upper bound: it is used only when it is **slower** than the default (`THROUGHPUT_FROM_IO`), so it can only
make estimates more cautious. It measures only the scan speed.

**Personal data.** Before the snapshot is saved, the values sampled for every column (`most_common_vals`,
`histogram_bounds`, `most_common_elems`) are checked for e-mail addresses, phone numbers, IBANs (mod 97), Turkish
national ID numbers (checksum), card numbers (Luhn) and IP addresses. If most of a column's values match one kind,
its values are removed like a sensitive-looking name (`PII_BY_CONTENT` note), whatever the column is called.
Free text (names in a `note` column, say) is not recognized; use `--redact` for it. Function, view and trigger
definitions are scanned for passwords, connection strings with a password, API keys, AWS keys and private keys:
they are listed by name (`SECRETS_IN_DEFINITIONS`) but not removed, because the shadow needs them.

## Security model

**No row data is read from production.** Only system catalogs and statistics views are queried (`pg_class`,
`pg_attribute`, `pg_index`, `pg_constraint`, `pg_trigger`, `pg_event_trigger`, `pg_stats`, `pg_stat_all_tables`, `pg_settings`).
Tests check this by verifying that table scan counters (`seq_scan`, `idx_scan`) do not change across a snapshot.
There are two exceptions, both opt-in: `rollback` (IDE mode) reads the rows it backs up, and `check --verify-data`
counts rows (numbers only, [details](#counting-on-production---verify-data)).

**The connection is always read-only.** On every connection:

1. `default_transaction_read_only=on` is passed as a startup option and repeated with
   `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY`;
2. then `transaction_read_only` is checked to really be `on`, otherwise the connection is refused (see
   [SET TRANSACTION](https://www.postgresql.org/docs/18/sql-set-transaction.html)).

This is a safety net against bugs in the tool, **not a privilege boundary**. Real isolation comes from database
privileges.

**Least-privilege snapshot role (recommended).** `pg_stats` only shows statistics for columns the user may read
([documentation](https://www.postgresql.org/docs/18/view-pg-stats.html)). A plain snapshot role would therefore
need `SELECT` on the tables, so it could read rows if it wanted to. Instead, `preflight setup-role` generates this
SQL:

```bash
preflight setup-role --role preflight_ro --schema app -o preflight-role.sql
psql -d prod -v ON_ERROR_STOP=1 -f preflight-role.sql      # an administrator, after reviewing it
psql -d prod -c "ALTER ROLE preflight_ro PASSWORD '...'"
```

- `preflight_stats.pg_stats()`: a `SECURITY DEFINER` function owned by the administrator who runs the script (a
  superuser or a member of `pg_read_all_data`; both are tested). It returns `pg_stats` rows only for the given
  schemas. Its `search_path` is pinned
  ([why](https://www.postgresql.org/docs/18/sql-createfunction.html#SQL-CREATEFUNCTION-SECURITY)).
- `preflight_stats.sequences()`: returns only the sequence counters (`pg_sequences.last_value`) of the given
  schemas, for the overflow analysis; no row data.
- The `preflight_ro` role can only run these functions. **It has no `SELECT` on any table, not even `USAGE` on
  the schemas.** The database refuses any row read. It is read-only by default.
- The snapshot finds and uses this function automatically (`STATS_VIA_FUNCTION` note). The statistics it gets
  are identical to what a superuser sees; tests compare them.
- The tool **never runs this SQL itself**: it never writes to production under any circumstances.

Tables outside the function's scope are reported explicitly in the snapshot with the `STATS_NOT_VISIBLE` warning.

> `most_common_vals` and `histogram_bounds` in `pg_stats` are values sampled from the tables. This role sees them
> too; sensitive-looking columns are stripped automatically, use `snapshot --redact` for the others.
>
> Plain EXPLAIN in production (`--dsn`) and `rollback` do not work with this role: EXPLAIN needs the same table
> privileges as the statement itself, and rollback reads rows. The recommended flow is snapshot + shadow
> database, which works fully with this role.

**Not blocking production:**

- Every catalog query is its own short transaction (autocommit), so the `AccessShareLock`s taken are not held for
  the whole snapshot.
- `lock_timeout=1s` and `statement_timeout=30s` are used; plain EXPLAIN uses `lock_timeout=100ms` (see above).
- Some catalog functions (`pg_relation_size`, `pg_get_indexdef`, `pg_get_expr`, `pg_get_constraintdef` for CHECK)
  take a lock on the table; we verified this by testing on PostgreSQL 18. A table locked at that moment (e.g. by a
  running migration) does not stop the snapshot: its size is estimated as `relpages × block_size`, definition
  texts are left `null`, and `SIZE_ESTIMATED` / `DEFINITIONS_INCOMPLETE` warnings are added to the report.

**The shadow database treats the analyzed SQL as untrusted.** With `--shadow` the script's DDL really runs in the
shadow to be measured. In CI that SQL comes from a PR, so:

- Every analyzed statement and every EXPLAIN runs as a separate non-superuser **login role**
  (`preflight_runner`). With it, `COPY ... PROGRAM`, reading server files (`pg_read_file`) and defining functions
  in C or untrusted languages are not possible
  ([predefined roles](https://www.postgresql.org/docs/18/predefined-roles.html)). `SET ROLE` on a superuser
  connection would not have been enough, because the SQL could `RESET ROLE`. The shadow's objects are owned by
  this role, so ordinary migrations keep working.
- The superuser connection is used only to build the shadow: schema, statistics transfer and file sizes. Objects
  (except extensions) are still created as the runner role.
- **Protect the snapshot like code.** The shadow's definitions come from the snapshot file; whoever can change it
  chooses the SQL run in the shadow. Extensions, and the rare object the runner role cannot create (e.g. a
  LEAKPROOF function), are created as superuser only in the throwaway Docker container. On a `--shadow-dsn` server
  everything runs as the runner role: only extensions PostgreSQL marks trusted can be created (not `dblink`,
  `postgres_fdw` or untrusted languages), and anything else is reported as not created. A tampered snapshot
  cannot run superuser SQL (`COPY ... TO PROGRAM`) there. To install an untrusted extension you need, such
  as PostGIS, name it: `--shadow-allow-extension postgis` (repeatable). Only those names are created as
  superuser; PostgreSQL runs the extension's own install script from the server. If you share the
  snapshot as a CI artifact, restrict access to it; in public repositories use `--redact '*'`. Snapshot and
  rollback files are written owner-only (0600).
- Every statement is **cancelled from outside after 120 s**, with `pg_cancel_backend` from a superuser session.
  The analyzed SQL can change its own `statement_timeout`, but it cannot prevent this cancellation.
- The container runs without Linux capabilities (`--cap-drop ALL`); only the few the official image needs at
  startup to hand the data directory to the `postgres` user are added back. `no-new-privileges` and a process
  limit (`--pids-limit 512`) also apply.

Tests verify these limits on real PostgreSQL 18 (`tests/test_shadow.py`). With `--shadow-dsn` the runner role,
the outside cancellation and the superuser-only build stay the same, but the container limits are up to you.

## Architecture

```
preflight/
  parser/      parses SQL with PostgreSQL's own parser (pglast / libpg_query, PG 18)
  metadata/    read-only connection + schema/statistics snapshot (JSON), setup-role SQL, workload
  shadow/      server.py (Docker container, sandbox), ddl.py (snapshot → DDL), database.py (statistics
               transfer, settings, sparse files, applying the script's DDL)
  analyzers/   impact.py (rows, cascades, triggers), locks.py + lock_catalog.py (locks),
               triggers.py (PL/pgSQL analysis), hidden_calls.py, event_triggers.py, estimates.py (EXPLAIN), pipeline.py;
               plan_diff.py + plan_compare.py (plan comparison);
               migration.py (measured work, findings, safe alternatives); batching.py; resources.py;
               correlation.py; rollback.py (IDE-mode rollback: backup + reverse script);
               sequences.py (sequence overflow); replication.py (publications); wraparound.py
  scoring/     risk.py: 🟢 / 🟡 / 🔴 risk score, reasons and thresholds
  i18n.py      message language (tr / en)
  output.py    JSON and rich terminal output
  ci.py        CI mode (file discovery, multi-file analysis, verdict)
  gate.py      deploy-time check
  calibrate.py [throughput] from pg_stat_statements history
  export.py    SARIF / GitLab Code Quality
  report_md.py PR comment / job summary (Markdown)
  github.py    GitHub API (sticky PR comment), job summary, step outputs
  config.py    .preflight.toml
  cli.py       typer CLI
action.yml     GitHub Action (composite)
Dockerfile     container image
examples/      example workflows and configuration
vscode-extension/  VS Code extension (TypeScript; calls the CLI)
benchmarks/    TPC-H-shaped benchmark (run_benchmark.py) and results (RESULTS.md)
prototypes/    statistics transfer prototype and its results
```

## Feedback: was the estimate right?

The duration model was measured on a few datasets on one machine. If you ran a statement after checking it, tell us
the predicted and the real duration with [this form](https://github.com/Zeynepkaya28/sql-preflight/issues/new?template=estimate.yml).
Good estimates help too. Issues are public: replace table and column names, and do not attach a snapshot.

## Tests

```bash
pytest
```

Database tests start a real **PostgreSQL 18** in Docker with `testcontainers`. If Docker is not reachable these
tests are skipped, and the skip is reported explicitly. Tests without a database only: `pytest -m "not postgres"`.
