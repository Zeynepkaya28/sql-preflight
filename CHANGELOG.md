# Changelog

## Unreleased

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
