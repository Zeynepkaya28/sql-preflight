# SQL PreFlight evaluation — TPC-H-shaped data, SF 1

**English** · [Türkçe](RESULTS.tr.md)

Raw results: [results/sf1.md](results/sf1.md) (tables) and [results/sf1.json](results/sf1.json) (every measurement).
To reproduce:

```bash
python benchmarks/run_benchmark.py --sf 1
```

Environment: PostgreSQL 18.7, Docker (WSL2), 16 CPUs, 15 GB memory. Loading the data took 87 s. Total
data 1.7 GB; the `lineitem` table has 6.0 million rows and 1.1 GB.

## Method

Two throwaway PostgreSQL 18 containers were used: one as "production", one as the shadow server.

1. **Data.** Production was loaded with data that follows the TPC-H schema and cardinalities, then
   `VACUUM ANALYZE` was run. The data was generated deterministically inside PostgreSQL with `hashint4`.
   **It is not official `dbgen` output**; like dbgen, the distributions are largely uniform. The
   `lineitem → orders` FK was made `ON DELETE CASCADE` to measure cascades.
2. **Snapshot and shadow.** The tool took a snapshot of production and built the shadow database from it.
3. **Plans.** 9 queries (TPC-H Q1, Q3, Q5, Q6, Q10, Q12, Q14 and 2 point queries) were planned with
   `EXPLAIN` on production and in the shadow. `EXPLAIN ANALYZE` was also run on production to see the
   planner's own error.
4. **DML.** For 12 statements an estimate was taken first, from both the shadow and a production EXPLAIN.
   Then the statement was really run on production and the transaction rolled back. The actual row count
   came from `rowcount`; rows deleted by cascade came from the change in the child table's count.
5. **DDL.** Each of 13 statements got two estimates: one measured in a fresh shadow database, one from rules
   only. Then the statement was run on production in a transaction that was rolled back. The work actually
   done was classified from the relfilenode change, new indexes and scan counters. The actual lock was read
   from `pg_locks`.

**Metric.** Row estimates use the **q-error**: `max(estimate/actual, actual/estimate)`, with both values
rounded up to at least 1. 1 is a perfect estimate; 2 means off by at most 2×.

The order was arranged to keep the measurements clean. Estimates were taken on untouched data. DDL ran before
DML; since everything was rolled back, the tables did not grow. The table was vacuumed after every DML.
Autovacuum was off on production, so statistics did not change during the run.

## Results

### 1. The shadow database produces the same plans as production

| | Result |
|---|---|
| Same plan shape | **9 / 9** queries |
| Same row estimate | **9 / 9** queries; **12 / 12** for DML (shadow and production EXPLAIN estimates identical) |
| Shadow build time | 5 s (for 1.7 GB of data; independent of size because the files are sparse) |

This confirms the prototype finding from phase 3 (13/13) at a realistic size. Without connecting to
production, the shadow database makes the same decisions as the production planner.

### 2. Row estimates are as good as the planner, not better

| Metric | n | Median | p90 | Worst | Within 2× |
|---|---:|---:|---:|---:|---:|
| DML affected rows | 12 | **1.05** | 1.72 | 4.54 | 92 % |
| FK cascade rows | 2 | **1.21** | 1.23 | 1.24 | 100 % |
| The planner itself (EXPLAIN ANALYZE, queries) | 9 | 1.00 | 3.80 | 5.00 | 78 % |

- The estimates come straight from the PostgreSQL planner, so the tool's accuracy **equals the planner's**.
  Shadow and production EXPLAIN gave the same number for every statement.
- The worst result (**D7, a 4.5× underestimate**) appeared where expected: the correlated predicates
  `l_receiptdate > l_commitdate AND l_shipdate > l_commitdate`. Each condition compares two columns, which the
  planner estimates with a fixed 1/3 (no statistic, extended or not, covers it); 3.0 million rows were affected while 666 thousand were estimated. The risk score still flagged
  the statement 🟡, because even the estimate was above the threshold. It did not give a misleading 🟢.
- The cascade estimate (`n_distinct` and a uniform-distribution assumption) stayed within 1.2×. TPC-H has a
  uniform number of rows per order, so this is a favourable case; the error grows with skewed distributions.

### 3. The work a DDL will do: shadow measurement 100 %, rules 77 %

| | Correct |
|---|---|
| Work measured in the shadow (metadata / scan / index_build / rewrite) | **13 / 13** |
| Rules only | 10 / 13 |
| Lock level | **13 / 13** |

The three statements the rules got wrong (`numeric(15,2) → numeric(16,2)`, `varchar(117) → varchar(200)`,
`varchar → text`) are type changes that need no rewrite. The rules say "rewrites"; the shadow measurement sees
what PostgreSQL really does. The errors are on the safe side: the rules overstate the risk, they do not hide it.
Still, they show why the shadow should be the default.

**Fixed after this run.** The rules now compare the snapshot's column type with the new type and know which
type changes PostgreSQL 18 makes without a rewrite (see CHANGELOG, Unreleased). Rerun at SF 0.1 after the fix:
rules **13 / 13**, M3, M10 and M13 now `metadata`. The SF 1 tables above are from the earlier run.

### 4. Duration estimates are too cautious: 3–15× too high

| Kind of work | Default speed | Measured (median) | Ratio |
|---|---:|---:|---:|
| Table rewrite | 40 MB/s | 202 MB/s | 5× |
| Index build | 50 MB/s | 613 MB/s | 12× |
| Full scan | 150 MB/s | 1,615 MB/s | 11× |
| DML | 20,000 rows/s | 92,816 rows/s | 4.6× |

| Duration ratio (estimate/actual, either direction) | n | Median | p90 | Worst |
|---|---:|---:|---:|---:|
| DML | 12 | 5.65 | 9.78 | 12.49 |
| DDL (excluding metadata-only) | 7 | 6.00 | 12.28 | 12.45 |

- Durations were almost always **over**estimated; the direction is safe. Example: a `CREATE INDEX` was
  estimated at 16 s and rated 🔴; it actually took 1.3 s. This much caution causes needless alarms.
- The measured speeds are a best case. The data was entirely in memory (warm cache), there was no concurrent
  load, no WAL shipping to replicas, and the disk was a local NVMe. On a real production system durations
  are longer.
- **Calibrated with production's history** (this run, leave-one-out: each statement predicted with speeds
  measured from all the *other* statements' `pg_stat_statements` entries, as a snapshot applies them):

  | Duration ratio (either direction) | Defaults: median | Calibrated: median | Calibrated: p90 | Within 3× (default → calibrated) |
  |---|---:|---:|---:|---:|
  | DML (12) | 5.65 | 2.32 | 5.27 | 83% → 100% |
  | DDL (7, excluding metadata-only) | 6.00 | 4.20 | 8.75 | 71% → 86% |

  Only D7 was estimated below its real duration (15.6 s vs 35.1 s): the planner underestimates its rows 4.5×
  and the report says so (`CORRELATED_PREDICATES`). DDL stays further off: production had run only 1–3
  statements of each kind, so those speeds carry an extra margin; M5 (`CREATE INDEX`) had no other index build
  to learn from and stayed on the default (16 s vs 1.3 s). With the scan-plus-entries index model (see
  StackSample below; re-run in `results/sf1.*`) M5 is 13.0 s by default and 8.8 s calibrated, since its scan
  part uses the measured scan speed; the worst calibrated DDL ratio went from 13.6× to 7.8×.
- **Expected figure** (since 0.4.32; re-run of the same benchmark, `expected_seconds`): the same leave-one-out
  speeds without the margins, i.e. the median of the other statements' runs.

  | Duration ratio (either direction) | Cautious: median | Expected: median | Expected: p90 | Within 2× (cautious → expected) |
  |---|---:|---:|---:|---:|
  | DML (12) | 2.39 | 1.92 | 4.14 | 25% → 50% |
  | DDL (6–7, excluding metadata-only) | 3.98 | 1.65 | 1.95 | 14% → 83% |
  | Olist DML (14) | 2.82 | 1.19 | 3.88 | 21% → 79% |
  | Olist DDL (8) | 3.05 | 1.37 | 2.11 | 12% → 88% |
  | Instacart DML (12) | 2.09 | 1.47 | 3.49 | 50% → 75% |
  | Instacart DDL (8) | 3.53 | 1.29 | 2.59 | 12% → 75% |

  The expected figure is a typical value, not a bound: it was below the real duration for 7 of 16 statements
  (D3, D7, D10, M2, M4, M6, M8), mostly by less than 2×. The cautious figure was below only for D7, as before;
  the risk level keeps using it. D7's expected figure is 0.22× the real one: its rows are underestimated 4.5×,
  which the `CORRELATED_PREDICATES` note and the higher figure from 0.4.31 cover. M5 has no measured
  index-build speed, so it gets no expected figure.

  The Olist and Instacart rows come from re-runs of those benchmarks (`benchmarks/results/olist.*`,
  `instacart.*`); the sections below quote the earlier runs. On Olist the cautious figure was below the real
  duration for no statement, the expected one for 8 of 22. On Instacart the cautious figure was below for D6
  (rows 16× too low, flagged) and D2 (7.9 s vs 8.7 s; the same statement took 6.7 s in the earlier run, so this
  is run-to-run noise around a figure that fits), the expected one for 11 of 20.
- **Fast-server figure** (since 0.4.63, `fast_seconds`): when nothing was measured on production, the report also shows
  what this machine's speeds give. They come from the seven quiet runs in `benchmarks/results/`. Close to the medians: scan
  1,500 MB/s, B-tree entries 75, other indexes 250, rewrite 140 MB/s. GIN was measured only twice (30 and 258 MB/s), and
  the lower one is used. DML ranged from 17,000 to 171,000 rows/s (median 49,000); 70,000 fitted the durations best.
  Recomputed from the recorded results, statements of 50 ms and longer:

  | Duration ratio (either direction) | Upper bound: median | Fast server: median | Within 2× (upper → fast) | Real duration above the fast figure |
  |---|---:|---:|---:|---:|
  | DDL (57) | 6.76 | 1.54 | 3% → 73% | 34 |
  | DML (72) | 6.28 | 2.06 | 20% → 45% | 37 |

  The speeds were chosen on these same runs; with the plain medians of the *other* six datasets the ratios are 1.71 and 2.53. All of this is one machine, so the figure says
  nothing about a slow disk; the risk level keeps using the upper bound, which was too low for 4 of the 129 statements
  (rows underestimated).
- D10 (`IN (subquery)`) was underestimated because the model left out the scan that finds the rows. The
  estimate now adds a full read of each table the plan scans sequentially: 1.47 s vs 1.26 s real (calibrated).
- In D7 the 4.5× row underestimate and the cautious default speed cancelled out (39 s vs 35 s). That is a
  coincidence; with calibrated speeds the underestimate shows.

## Assessment

| Claim | Status |
|---|---|
| The shadow database produces the same plans as production without connecting to it | ✅ 9/9 plans, 12/12 DML estimates identical |
| Row estimate accuracy equals the planner's | ✅ q-error median 1.05 · worst 4.5 (correlated columns) |
| Whether a DDL will rewrite / scan the table is determined correctly | ✅ 13/13 with the shadow (10/13 with rules) |
| Lock levels are correct | ✅ 13/13 (also verified with `pg_locks` for 66 statements in phase 2) |
| Duration estimates are accurate | ⚠️ With the defaults 3–15× too high; calibrated from production's history median 2.3× (DML) / 4.2× (DDL) |

## Skewed data and concurrent load

The TPC-H-shaped data above is uniform and was measured with no other sessions. A second benchmark measures
both: [results/skew_load.md](results/skew_load.md) ([json](results/skew_load.json)).

```bash
python benchmarks/run_skew_load.py            # 100k customers, 1M orders, 8 worker threads
```

**Data.** `orders.customer_id` is Zipf-like (customer *k* is chosen with probability ~1/*k*): customer #1 has
60,509 orders, the median customer 2, and 17,975 customers have none. `customer.city` determines `country`,
`orders.status` follows `created`, and `shipped` is always after `created`.

**Rows (12 statements).** Median q-error 1.07 (shadow and production EXPLAIN gave the same numbers).
- Hot, warm and cold keys, `IN` lists and ranges on the skewed column are estimated well, within 1.2×. The
  planner's most-common-values list holds the hot keys.
- The misses are where the planner has no statistic for the relation between columns, and the tool says so
  in each case:
  - S7, two correlated equalities: 4.9× too low (`CORRELATED_PREDICATES`, suggests `(dependencies)`).
  - S8, a correlated equality and range: 36× too low (`CORRELATED_PREDICATES`, suggests `(mcv)`).
  - S9, `shipped > created`: 3× too low (`COLUMN_COMPARISON_ESTIMATE`).
- The worst q-error, 42, is an overestimate: a key with no rows (S4, S11) gets the planner's average for keys
  outside the MCV list.

**Cascades.** This run found a real error, fixed in the same change. Deleting customer #1 removes 60,509
orders by `ON DELETE CASCADE`, but the tool estimated **24**. It assumed every parent has the average number
of children (n_distinct). Now, when the statement names the parent keys (`WHERE id = 1`,
`WHERE id IN (...)`), the direct children are estimated by the planner for exactly those keys. The estimate
became 60,900. For a parent selected by another column (S12, `country = 'C1'`) the keys are not known; the
average is still used and was 4.8× too high (1,000,000 estimated, capped at the table size, 206,533 real).

**DDL under load.** Eight threads ran point reads and updates on `orders` (1M rows). Each DDL was run once
idle and once under that load.

| Statement | Lock | Estimate | Idle | Under load | Longest worker wait |
|---|---|---:|---:|---:|---:|
| `ADD COLUMN ... DEFAULT 'x'` | ACCESS EXCLUSIVE | 0 s | 0.00 s | 0.00 s | 0.003 s |
| `ALTER COLUMN qty TYPE bigint` (rewrite) | ACCESS EXCLUSIVE | ≤ 2.55 s | 0.99 s | 1.04 s | 1.07 s |
| `CREATE INDEX` | SHARE | ≤ 1.30 s | 0.25 s | 0.24 s | 0.27 s |

- The workers were stalled for as long as the lock was held, and no longer.
- The duration upper bound (default speeds) was 2.5–5× above the real duration. It was above it in every case.
- Light concurrent load did not slow the DDL itself.

**The lock queue.** A session kept a transaction open on `orders` for 3 s. Then the metadata-only `ADD
COLUMN` started.

| `lock_timeout` | DDL | Longest worker wait |
|---|---|---:|
| none | waited 3.00 s, then ran | **3.00 s** |
| 500 ms | gave up after 0.56 s (`55P03`) | **0.56 s** |

- The statement itself takes no time, yet with no `lock_timeout` every worker waited behind it for as long as
  the other transaction stayed open.
- With the timeout the outage was bounded, and the statement can simply be retried.
- The tool reports exactly this risk for the statement: `LOCK_TIMEOUT_MISSING`, and `LOCK_QUEUE` 🟡.

## Real data: Olist e-commerce

The same benchmark on real data: the public
[Olist Brazilian E-Commerce](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) dataset (CC BY-NC-SA
4.0; 9 tables, 1.6 million rows, 190 MB, with the skew, correlated columns, NULLs and free text real data has).
The data is not in this repository; download it from Kaggle, unzip the CSV files and run
`python benchmarks/run_benchmark.py --dataset olist --data-dir <folder>`. The schema
([olist_schema.sql](olist_schema.sql)) and the 14 DML, 14 DDL and 7 queries
([olist_workload.py](olist_workload.py)) are ours: the kind of migrations and data fixes a team running this
shop would write. Full results: [results/olist.md](results/olist.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 7/7 |
| DML rows, median q-error | 1.05 (worst 4.23; 71 % within 2×) |
| DDL work (shadow / rules) and lock level | 14/14, 14/14, 14/14 |
| Cascade rows (D2, D10, D13) | 2,020 vs 1,815 · 2,505 vs 1,862 · 3 vs 5 |
| Duration, median ratio: defaults → calibrated | DML 10.7× → 2.5×, DDL 6.3× → 2.9×; none calibrated below the real duration |

- **The four large row errors are all the planner's, and the tool flags each one.** D8 (`state = 'SP' AND
  city = 'sao paulo'`: the city implies the state) and D9 (`payment_type = 'voucher' AND installments = 1`)
  were estimated 2.4× and 2.0× too low, D5 (`review_score = 1 AND message IS NULL`) 2.5× too high; all three got
  `CORRELATED_PREDICATES`. D7 (`delivered > estimated`, the planner's fixed 1/3) was 4.2× too high and got
  `COLUMN_COMPARISON_ESTIMATE`. Confidence stayed `high` for them: confidence describes how fresh the
  statistics are, the notes describe the kind of condition.
- **Cascades are estimated from the average number of child rows per parent.** D13 deletes one order that has
  5 child rows where the average is about 3, so 3 were predicted. D10 deletes the customers of `unavailable`
  orders; those orders have no items, which an average cannot know, so the estimate was 1.3× too high.
- **Durations here are milliseconds** (the largest table is 68 MB), so the duration ratios carry more noise
  than on TPC-H; they point the same way: the defaults are far too cautious on this machine, and speeds
  calibrated from `pg_stat_statements` bring the estimate to within about 3×.

## Real data at size: Instacart

The [Instacart Market Basket](https://www.kaggle.com/datasets/psparks/instacart-market-basket-analysis) dataset
tests the same things on a large table: `order_products` has 33.8 million rows (1.4 GB heap, 2.1 GB with
indexes), `orders` 3.4 million. Durations are seconds here, not milliseconds. The data is not in this
repository; run `python benchmarks/run_benchmark.py --dataset instacart --data-dir <folder>`. Schema
([instacart_schema.sql](instacart_schema.sql)) and workload of 12 DML, 12 DDL and 6 queries
([instacart_workload.py](instacart_workload.py)) are ours. Full results: [results/instacart.md](results/instacart.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 6/6 |
| DML rows, median q-error | 1.07 (worst 16.1, D6, flagged) |
| DDL work (shadow / rules) and lock level | 12/12, 12/12, 12/12 |
| Duration, median ratio: defaults → calibrated | DML 11.8× → 2.4×, DDL 5.1× → 3.7× |

**It found a real error in the cascade estimate, now fixed.** Child rows per parent were the child rows
divided by the child column's `n_distinct`. On this table ANALYZE estimates `n_distinct(order_id)` from its
sample at 374k–394k (three runs on PostgreSQL 18) for 3,346,083 real values; raising the statistics target to
1000 gave 2.20 million, to 10000 2.57 million. So every order was assumed to have 87 items instead of 9.9:

| Statement | Cascade rows: before → now | Real |
|---|---:|---:|
| D11 `DELETE FROM orders WHERE order_id BETWEEN 1 AND 20000` | 2,014,922 → 189,460 | 198,113 |
| D4 `DELETE FROM orders WHERE user_id = 1` | 2,707 → 306 | 70 |
| D1 `DELETE FROM orders WHERE eval_set = 'test'` | 6,960,711 → 711,385 | 0 |

The estimate now divides by the larger of the child's `n_distinct` and the parent's row count, as the planner's
own join estimate does (for these 20,000 orders the planner estimated 191,698 child rows). D1 and D11 went from
🔴 to 🟡. D1 is still far off and cannot be helped from statistics: the `test` orders have no items at all.
The old, higher figure is right when only parents that have children are affected, so when the two differ by
more than 2× the `CASCADE_FANOUT_RANGE` note gives it with the `ALTER TABLE ... SET (n_distinct = ...)` fix, and
`CASCADE_MAY_BE_HIGHER` gives 🟡 if it crosses the high-risk threshold.

- **D6** (`order_number = 1 AND days_since_prior_order IS NULL`: both mean "first order") was estimated 16×
  too low, and got `CORRELATED_PREDICATES`. Its calibrated duration (0.38 s) was the only one below the real
  duration (0.78 s), because the row count was too low.
- **D3** (a rare product, not in the MCV list) was 7× too high: the planner's estimate for a value outside the
  MCV list is the average of the others.

## Real data with long text: StackSample

The [StackSample](https://www.kaggle.com/datasets/stackoverflow/stacksample) dataset (10% of Stack Overflow's
questions and answers) has long text: `questions` 1.27 million rows (1,244 MB heap, bodies in TOAST), `answers`
2.0 million (1,363 MB), `tags` 3.8 million. The data is not in this repository; run `python
benchmarks/run_benchmark.py --dataset stacksample --data-dir <folder>`. Schema
([stacksample_schema.sql](stacksample_schema.sql)) and workload of 10 DML, 10 DDL and 5 queries
([stacksample_workload.py](stacksample_workload.py)) are ours. Full results: [results/stacksample.md](results/stacksample.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 5/5 |
| DML rows, median q-error | 1.04 (worst 1.66, D5 `ILIKE '%…%'`) |
| DDL work (shadow / rules) and lock level | 10/10, 10/10, 10/10 |
| TOAST updates (D2, D9) and rewrites (M4, M6) | every cautious figure above the real one |

**It found a real error in the index build duration, now fixed.** An index build was costed by the table's
size alone, so every index on one table got the same figure, whatever it indexed:

| Statement | Real | Before: default / calibrated | Now: default / calibrated / expected |
|---|---:|---:|---:|
| M2 GIN `to_tsvector('english', body)` on `questions` | 78.7 s | 24.9 / **6.9** | 425.7 / 246.0 / 61.5 |
| M1 GIN `to_tsvector('english', title)` on `questions` | 3.8 s | 24.9 / 23.5 | 33.4 / 20.1 / 5.0 |
| M3 B-tree `tags (tag)` | 1.8 s | 3.2 / **0.9** | 6.8 / 3.5 / 0.9 |
| M9 B-tree `answers (parent_id, score)` | 0.46 s | 27.3 / 25.8 | 12.2 / 5.6 / 1.4 |

Before, two cautious figures were below the real duration (bold): M2's by 11×, because parsing 1.4 KB bodies
into tsvectors is most of that build (`to_tsvector` over the column alone took 47 s). Now an index build is a
table scan plus the work on the indexed values (B-tree: rows × (key width + 16 bytes); GIN: rows × twice the
columns' `avg_width`), each with its own speed: B-tree entries 74 MB/s and GIN values 30 MB/s on this machine.
Every default and calibrated figure is now above the real duration. Outside this workload, a hash index on
`questions (score)` (50 distinct values) took 69 s; hash and the other methods keep the table-size figure and
say they are not modelled. The Instacart and Olist index builds were not rerun (their data had been deleted);
on Instacart's M3 the new default figure is ~52 s for 6.7 s real (before: 28.6 s).

M10 (`ALTER COLUMN body TYPE varchar`) was labelled a rewrite in our workload; the tool said metadata and was
right (text → varchar without a length is binary-coercible). Q3's q-error of 140,553 is the planner's
(`date_trunc` in `GROUP BY`), the same in shadow and production.

## Real data with correlated columns: 2015 US flight delays

The [2015 Flight Delays and Cancellations](https://www.kaggle.com/datasets/usdot/flight-delays) dataset has
5.8 million flights (902 MB heap) whose columns depend on each other: a cancellation reason exists only for
cancelled flights, departure and arrival delays move together, an airline flies mostly from its hubs. The data is
not in this repository; run `python benchmarks/run_benchmark.py --dataset flights --data-dir <folder>`. Schema
([flights_schema.sql](flights_schema.sql)) and workload of 12 DML, 12 DDL and 6 queries
([flights_workload.py](flights_workload.py)) are ours. Full results: [results/flights.md](results/flights.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 6/6 |
| DML rows, median q-error | 3.85 (the planner's own: correlated columns) |
| DDL work (shadow / rules) and lock level | 12/12, 12/12, 12/12 |
| Duration, median ratio: defaults → calibrated | DML 7.8× → 3.3×, DDL 5.5× → 3.8× |

**It found two real errors, now fixed.**

1. *How low a correlated estimate can be.* The planner multiplies the conditions' selectivities; the tool said
   the estimate could be up to 5× too low. Here it was far more: 5× reached none of these row counts, and D1's
   upper duration figure stayed below the real duration:

   | Statement | Estimated → real rows | Calibrated / upper figure / real (s), before → now |
   |---|---:|---:|
   | D1 `origin_airport = 'JFK' AND airline = 'B6'` | 4,366 → 40,455 (9×) | 0.18 / 0.9 → 0.17 / 3.8 / 1.78 |
   | D2 `cancelled = 1 AND cancellation_reason = 'B'` | 766 → 48,851 (64×) | 1.90 / 9.5 → 1.85 / 3.7 / 0.63 |
   | D3 `arrival_delay > 120 AND departure_delay > 120` | 2,249 → 101,955 (45×) | 1.97 / 9.9 → 1.90 / 6.3 / 3.11 |
   | D12 `month = 10 AND origin_airport ~ '^[0-9]'` | 38,364 → 486,165 (13×) | 3.6 / 18 → 3.3 / 20.5 / 1.15 |

   Rows matching every condition are at most the rows matching the most selective one alone, and the planner
   estimates one condition well from that column's statistics. Each equality or range condition is now
   `EXPLAIN`ed alone and the smallest estimate is the upper figure. The upper duration figure now also scales
   only the part that grows with the rows: scaling the whole figure, the full scan that finds the rows included,
   gave D2 122 s for 0.63 s real.
2. *BRIN and hash shared a speed.* Both used the speed for other index methods. BRIN took 0.27 s for 902 MB and
   hash 9.3 s, so the hash figure calibrated from the BRIN run was 1.1 s: 9× too low. A BRIN build is now a table
   scan, and gives no calibration sample (it reads faster than a scan that checks each row: as a scan sample it
   made the calibrated M7 index figure fall below the real one). With no other hash build to learn from, hash keeps the default figure: 18 s for 9.1 s.

Every cautious DDL figure is above the real duration. Overestimates remain where the planner overestimates: D5
(`distance > 2000 AND air_time < 200`: 323,949 estimated, 2 real) and D9 (`IN (SELECT ...)`: 6× too high), and the
partial index M10, whose figure counts every row of the table (10.9 s for 0.24 s).

## Real data with dependent numbers and timestamps: NYC taxi trips

The [NYC yellow taxi trips](https://www.kaggle.com/datasets/elemento/nyc-yellow-taxi-trip-data) of January and
February 2016: 22.3 million trips, 3.3 GB heap (4.2 GB with indexes). Fares follow distances and rate codes (a JFK
trip has a flat $52 fare), drop-off follows pickup by minutes, and trips without a GPS fix have both coordinates 0.
The data is not in this repository; run `python benchmarks/run_benchmark.py --dataset taxi --data-dir <folder>`
with the two monthly CSVs. Schema ([taxi_schema.sql](taxi_schema.sql)) and workload of 12 DML, 12 DDL and 6
queries ([taxi_workload.py](taxi_workload.py)) are ours. Full results: [results/taxi.md](results/taxi.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 6/6 |
| DML rows, median q-error | 29 (the planner's own: 56×, 57× and 60× for dependent conditions) |
| DDL work (shadow / rules) and lock level | 12/12, 12/12, 12/12 |
| Duration, median ratio: defaults → calibrated | DML 6.3× → 4.8×, DDL 8.3× → 3.6× |

**It found two real errors, now fixed.**

1. *A hash index on one common value.* M9 was first `CREATE INDEX ... USING hash (ratecode_id)`: 97% of the trips
   have rate code 1. After 2.5 hours `pg_stat_progress_create_index` showed 1,988,358 of 22,288,907 tuples done
   and the statement was cancelled. The table-size figure for it was ~66 s. A hash index puts equal keys in one
   bucket, and each insert walks that bucket's overflow chain from its primary page until a page has room
   (`_hash_doinsert`, src/backend/access/hash/hashinsert.c); the documentation calls hash indexes most suitable
   for "unique, nearly unique data or data with a low number of rows per hash bucket"
   ([hash-index.html](https://www.postgresql.org/docs/18/hash-index.html)). Measured on PostgreSQL 18 with one
   column of 6 values: 160k rows 0.94 s, 320k 2.8 s, 640k 12.2 s, while 1,000 values took 0.7 s for 640k. The model
   now adds ~2·10⁻¹⁰ s per (rows of one value)², from `pg_stats`, as a lower bound: ~26 hours here (the real build
   was slower still, as its 430 MB bucket chain outgrew shared buffers). The basis suggests a B-tree or a partial
   index leaving out the common value. M9 is now a hash index on the pickup time (few rows per value): 23.9 s
   real, 66.8 s predicted.
2. *A range on one column bounded one end at a time.* D6 has `pickup >= '08:00' AND pickup < '09:00' AND
   dropoff < '09:00'`. Each end alone matches about half the table, so the correlated-conditions bound was
   10 million rows for an estimate of 5,802 (real: 15,592): an upper duration of 1,323 s for 0.15 s and a false
   `ESTIMATE_MAY_BE_LOW`. The conditions on one column are now estimated together: the upper figure is 1.3 s.

The bound held on the dependent conditions: D1 (`ratecode_id = 2 AND fare_amount = 52`, 56× too low), D2 (57×) and
D11 (`pickup_longitude = 0 AND pickup_latitude = 0`, 60×) all had calibrated figures below the real duration
(D1: 10.3 s for 12.4 s) and upper figures above it (56.9 s).

What remains:

- M3, a B-tree on two `numeric` columns, was above its calibrated figure (29.3 s real, 22.3 s calibrated): comparing
  numerics costs more CPU than the timestamps the speed was learned from. **Fixed since:** the model adds bytes per
  `numeric` and text key column. In a rerun M3 took 18.0 s for a calibrated 42.2 s (typical 17.7 s). The computer
  slept during M4 of that rerun, so its later durations are not used and the tables here are from the first run.

  | B-tree key, 8 million rows, PostgreSQL 18 | Seconds (two runs) |
  |---|---:|
  | integer / bigint / timestamp | 1.2-1.4 |
  | numeric (random / few distinct) | 2.5-2.7 / 3.2-3.3 |
  | two numerics, few distinct | 5.5-5.6 |
  | 12-character text, en_US.utf8 | 6.4-6.6 |
  | the same, `COLLATE "C"` | 1.7-1.8 |
- Overestimates, safe: `dropoff < pickup` (D8) gets the planner's fixed 1/3, 7.4 million rows for 67, and
  `payment_type IN (SELECT ... 'Dispute')` (D12) the average share of a payment type, 3.7 million for 27,792.
  The blizzard of 23 January (D5) had 78,133 trips where the histogram expected 160,953.

## Real data with long text and jsonb: Yelp

The [Yelp Open Dataset](https://www.kaggle.com/datasets/yelp-dataset/yelp-dataset) has 7 million reviews
(4.5 GB heap, 5.3 GB with indexes and TOAST), 2 million users and 150,000 businesses with jsonb attributes. The
JSON files are converted to CSV first; `users.friends` (3 GB of user ids) is replaced by its count. The data is
not in this repository; run `python benchmarks/run_benchmark.py --dataset yelp --data-dir <folder>`. Schema
([yelp_schema.sql](yelp_schema.sql)) and workload of 12 DML, 12 DDL and 6 queries
([yelp_workload.py](yelp_workload.py)) are ours. Full results: [results/yelp.md](results/yelp.md).

| Measure | Result |
|---|---|
| Same plan in shadow and production | 6/6 |
| DML rows, median q-error | 1.12 (worst: the planner's own, 302× for two correlated ranges) |
| DDL work (shadow / rules) and lock level | 12/12, 12/12, 12/12 |
| Duration, median ratio: defaults → calibrated | DML 1.9× → 2.4×, DDL 15.7× → 3.9× |

**It found one real error, now fixed.** D1 updates the reviews of businesses in
`IN (SELECT business_id FROM yelp.business WHERE city = 'Philadelphia' AND state = 'PA')`. A city decides its
state, the planner multiplied the two selectivities, and the subquery's 3,347 businesses were really 14,567: the
UPDATE's estimate was 151,115 rows for 967,517. No note said so, because the correlated conditions were in the
subquery, not in the statement's own WHERE, and the duration fell below the real one even with the default
speeds (37.4 s for 49.2 s; calibrated 16.8 s). The subquery's conditions are now bounded like the statement's
own: `CORRELATED_PREDICATES` names them, and the upper figure is 64 s for 46.7 s real.

The statement-level bound held on the rest: D3 (`review_count > 1000 AND fans > 100`) was 302× too low and its
calibrated figure 0.22 s for 0.34 s, but the upper figure, 0.42 s, covered it; so did D2 (a LIKE with one star,
8× too low: 100 s for 23 s) and D9.

What remains:

- D11 (`user_id IN (SELECT user_id FROM yelp.users WHERE review_count > 3000)`): a few users write thousands of
  reviews, and the planner counts the reviews per user as the average. The estimate was 554 rows for 16,646, with
  no note; the default figure (2.0 s) covered the real 0.31 s, the calibrated one (0.27 s) did not.
- M3, a full-text GIN index (`to_tsvector('english', text)`), is CPU work the model charges as the column's width:
  the calibrated figure, learned from a jsonb GIN index that built 55× faster than predicted, was 1.0 s for 3.2 s.
  The default figure (23 s) covered it.
- Overestimates: an expression index on `md5(text)` is charged the text's width, not the 32-byte hash (267 s for
  10.5 s), and a jsonb GIN index the jsonb's width (23 s for 0.24 s). The heap of this table is read at about
  5 GB/s with a warm cache, so the default scan speed (150 MB/s) is 30× slow here; calibration brings it to 4×.

## Under concurrent load: TPC-H SF 1

`run_benchmark.py --load N` starts N pgbench clients (the built-in TPC-B-like script: reads, updates and
inserts; [pgbench](https://www.postgresql.org/docs/18/pgbench.html)) on a separate database of the production
server, 750 MB at scale 50, while every statement is measured. They share its 16 CPUs, its disk, its WAL and its
1 GB of shared buffers, not its tables. The snapshot and the predictions are taken before the load starts.
Same day, same machine: [sf1-load0.md](results/sf1-load0.md) (quiet), [sf1-load8.md](results/sf1-load8.md), [sf1-load32.md](results/sf1-load32.md).

| Background | Throughput | Slower than quiet: median | p90 | Worst | Default figure ≥ real | Quiet-calibrated figure ≥ real | Quiet-calibrated upper ≥ real |
|---|---:|---:|---:|---:|---:|---:|---:|
| 8 clients | 1,749 tps | 1.2× | 1.6× | 1.8× (D11) | 15/16 | 15/16 | 16/16 |
| 32 clients | 4,965 tps | 1.6× | 2.0× | 2.9× (D10) | 15/16 | 13/16 | 16/16 |

Statements of 50 ms and longer; metadata-only DDL left out.

- **The upper figure held, the main figure not always.** Calibrated from the history of a quiet server, with the
  margin a snapshot applies, the main figure was under the real duration for three statements with 32 clients:
  D3 (5.8 s for 6.5 s), D7 (28.9 s for 101.4 s) and D10 (2.8 s for 4.1 s). D3 and D10 were covered with no load,
  so the load used up their margin. What covers all three is the upper figure (26.2 s, 241.7 s, 7.2 s), and that
  exists for their uncertain row estimates, not for load. A statement without one has the speed margin alone:
  M8, a scan, kept 1.2×. No load factor was added to the model.
- **DML and scans slowed most.** With 32 clients UPDATEs and DELETEs, which compete with pgbench for WAL and
  buffers, took 0.9–2.9× their quiet time (median 1.8×), table scans 1.6–1.7×, index builds and rewrites
  1.1–1.3×.
- **D7 is not the load's miss.** It is under the default and the calibrated main figure with no load too (65.8 s
  quiet; 38.6 s and 28.9 s predicted).
- **One run per load level.** With 8 clients 5 of the 16 statements were faster than with none (D8 0.6×), so
  small differences are noise.
- Not measured: load beyond the machine's CPUs (32 clients on 16 CPUs was the heaviest), a disk shared with
  other machines, and lock waits behind long transactions (see the lock benchmark above).

## Cold cache: Instacart (partial)

The runs above all had a warm cache. This run emptied the caches before every measured statement:
PostgreSQL's shared buffers with `pg_buffercache_evict_all()` and the Docker host's page cache with
`drop_caches` (`run_benchmark.py --cold`). Emptying the shared buffers alone is not enough: a 1.5M-row scan took
31 ms after it and 242 ms after both. The disk was still the local NVMe; Docker Desktop cannot reliably throttle
it, so a slow cloud disk would add more.

**The run did not finish.** At D10 (a large `UPDATE ... FROM`) the Docker VM went down, and every container on
the machine stopped with it. The cause is not known: the privileged cache drop before each statement, or memory
pressure from D10. No results file was written; the 17 statements below (longer than 50 ms, not metadata-only)
are taken from the run's log and compared with the warm run's predictions (`results/instacart.json`). That is
the case that matters: speeds learned from a warm history, a deploy on a cold server.

| # | Cold (s) | Warm (s) | Slower | Cautious / cold | Expected / cold |
|---|---:|---:|---:|---:|---:|
| D1 | 7.95 | 7.86 | 1.0× | 1.35 | 0.67 |
| D2 | 7.81 | 8.73 | 0.9× | 1.01 | 0.50 |
| D3 | 1.36 | 0.66 | 2.1× | 1.44 | 0.72 |
| D4 | 0.17 | 0.21 | 0.8× | 1.58 | 0.79 |
| D5 | 2.23 | 1.13 | 2.0× | 1.26 | 0.63 |
| D6 | 2.08 | 0.81 | 2.6× | 0.20 | 0.10 |
| D7 | 5.69 | 2.91 | 2.0× | 1.38 | 0.69 |
| D8 | 1.90 | 0.47 | 4.1× | 0.45 | 0.23 |
| D9 | 0.07 | 0.03 | 2.3× | 0.97 | 0.49 |
| M2 | 2.91 | 3.05 | 1.0× | 3.40 | 0.85 |
| M3 | 6.69 | 6.70 | 1.0× | 1.34 | 0.33 |
| M4 | 2.16 | 1.67 | 1.3× | 1.60 | 0.40 |
| M5 | 0.19 | 0.15 | 1.3× | 2.96 | 0.74 |
| M6 | 22.32 | 19.99 | 1.1× | 3.95 | 0.99 |
| M7 | 0.25 | 0.12 | 2.1× | 2.57 | 0.64 |
| M9 | 0.45 | 0.34 | 1.3× | 7.33 | 1.83 |
| M11 | 5.15 | 3.07 | 1.7× | 1.92 | 0.48 |

- Cold was 1.3× slower at the median, up to 4.1× (D8). Large rewrites and index builds (M3, M6) barely changed:
  they are bound by writing, not by reading.
- **The cautious figure held for 14 of 17.** Below it: D6 (rows 16× too low, flagged), D9 (0.97, 70 ms) and D8
  (0.45). D8 is a real miss: 4× slower cold, more than the margin covers.
- **Why D8 missed, and the fix.** `EXPLAIN (ANALYZE, BUFFERS)` on PostgreSQL 18 after emptying the caches once:
  a Nested Loop scans `orders` (196 MB, 25,024 pages) and looks up `order_products` by index 5,474 times. The
  sequential scan waited 4 ms for reads; the index searches read 11,221 pages one at a time and waited 5,954 ms
  (0.53 ms a read) of the 6.9 s. Warm, the same statement took 0.45 s. The duration model had no cost for these
  reads. It now adds a cold-cache figure: the planner's 6,272 searches × (1 index page + 1 table page, as the rows
  are stored in order) = 12,544 reads, 11–17 s at 0.53–1 ms a read.
- **The expected figure held for 1 of 17** (0.10–0.99 of the cold duration). It is learned from a warm history,
  so it is what the statement takes with a warm cache. On a cold server read it as a lower figure; the risk
  level uses the cautious one for this reason.
- Not measured: D10–D12 and the leave-one-out calibration with cold speeds.

## Limits

- **The data is not dbgen and is uniform.** Real databases more often have skewed distributions and
  correlated columns. D7 shows that the error can then be as large as the planner's. The tool does not fix
  the planner; it only obtains the planner's estimate without touching production. Skewed and correlated
  data are measured separately (see above), and on six real datasets: Olist (190 MB), Instacart (2.4 GB), StackSample (3.2 GB), the 2015 US flight
  delays (1.2 GB), Yelp (6.2 GB) and the NYC taxi trips (4.2 GB).
- **One machine.** The durations were measured on one machine. Under concurrent load (pgbench, up to 32
  clients on 16 CPUs) statements were up to 2.9× slower; the calibrated upper figures held, the main ones did
  not always; a cold cache was
  measured on part of Instacart. Neither is a production workload.
- **Small sample.** 12 DML, 13 DDL and 9 queries are enough to show the direction, not to give statistical
  confidence intervals.
- **Rolled-back transactions.** DML and DDL were measured in transactions that were rolled back. The work
  done is the same, but the fsync time at COMMIT is not included.

## Calibration

Speeds are set in the `[throughput]` section of `.preflight.toml` (or measured from production with
`preflight calibrate`). The defaults are deliberately cautious: without knowing a team's hardware,
overestimating is safer than underestimating. Each benchmark run produces a suggestion for that machine; the
suggestion is half the measured speeds, because the measurements are taken with a warm cache and no
concurrent load. This run's suggestion:

```toml
[throughput]
scan_mb_per_s = 820
index_key_mb_per_s = 40
rewrite_mb_per_s = 120
dml_rows_per_s = 47000
```

With these values the duration estimates on this machine stay about 2× on the high side. Measuring on hardware
similar to production is best; running the benchmark on a copy of production (staging) is recommended.
