"""Benchmark: SQL PreFlight's predictions vs what really happens, on TPC-H-shaped data.

    python benchmarks/run_benchmark.py --sf 1
    python benchmarks/run_benchmark.py --dataset olist --data-dir <folder with the Olist CSVs>
    python benchmarks/run_benchmark.py --dataset instacart --data-dir <folder with the Instacart CSVs>
    python benchmarks/run_benchmark.py --dataset stacksample --data-dir <folder with the StackSample CSVs>
    python benchmarks/run_benchmark.py --dataset flights --data-dir <folder with the flight delay CSVs>
    python benchmarks/run_benchmark.py --dataset yelp --data-dir <folder with the Yelp files converted to CSV>
    python benchmarks/run_benchmark.py --dataset taxi --data-dir <folder with the 2016-01 and 2016-02 taxi CSVs>
    python benchmarks/run_benchmark.py --dataset instacart --data-dir <...> --cold   # cold cache
    python benchmarks/run_benchmark.py --sf 1 --load 8   # 8 concurrent pgbench clients during the measurements

With --cold every measured statement starts with empty caches: PostgreSQL's shared buffers are emptied
with pg_buffercache_evict_all() (PostgreSQL 18,
https://www.postgresql.org/docs/18/pgbuffercache.html#PGBUFFERCACHE-PG-BUFFERCACHE-EVICT-ALL) and the
kernel page cache of the Docker host with a privileged ``echo 3 > /proc/sys/vm/drop_caches``. Emptying
the shared buffers alone is not enough: a 1.5M-row scan took 31 ms after it and 242 ms after both
(measured on PostgreSQL 18). Results go to ``<dataset>-cold.json`` / ``.md``.
Caution: on Docker Desktop (Windows, 16 GB) the Instacart run took the whole Docker VM down at D10, and
every other container on the machine stopped with it. Run it where no other containers matter.

With --load N, N pgbench clients run the built-in TPC-B-like script (reads, updates and inserts;
https://www.postgresql.org/docs/18/pgbench.html) against a separate database on the production server
while every statement is measured: they share its CPUs, disk, WAL and shared buffers, not its tables.
The predictions and the snapshot are taken before the load starts. Results go to ``<stem>-loadN``.

The real datasets are not in this repository: download them from Kaggle
(olistbr/brazilian-ecommerce, CC BY-NC-SA 4.0; psparks/instacart-market-basket-analysis)
and unzip the CSV files into a folder.

Steps (two disposable PostgreSQL 18 containers: "production" and the shadow server):
1. load the data (TPC-H-shaped at scale factor SF, or a real dataset's CSVs) into "production",
   VACUUM ANALYZE;
2. take a snapshot with the tool, build a shadow database from it;
3. plans: production EXPLAIN vs shadow EXPLAIN (same shape?) and EXPLAIN ANALYZE
   (how good is the planner itself - an upper bound for any EXPLAIN-based estimate);
4. DML: predicted rows (shadow and live EXPLAIN), predicted cascade rows and duration,
   then the statement really runs in a transaction that is rolled back;
5. DDL: predicted work (measured in a fresh shadow database / rules only), lock and
   duration, then the statement really runs in production in a rolled-back transaction
   and its work is classified from relfilenodes and scan counters.
6. Calibrated durations: production runs with pg_stat_statements, so after steps 4-5 its
   history holds every statement. Each statement's duration is predicted again with speeds
   calibrated (preflight.calibrate, as a snapshot applies them) from the history of all the
   *other* statements - leave-one-out, so no statement sees its own run.

Order matters: predictions use pristine data; DDL runs before DML (every DDL is rolled
back, so no table grows); after each DML the table is VACUUMed to remove dead tuples.
Production runs with autovacuum off so statistics do not change during the run.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from preflight.analyzers import LiveExplainSource, analyze_script  # noqa: E402
from preflight.analyzers.lock_catalog import DEFAULT_THROUGHPUT, DML_ROWS_PER_S  # noqa: E402
from preflight.analyzers.plan_diff import same_shape  # noqa: E402
from preflight.calibrate import MIN_AUTO_SAMPLES, calibrate as calibrate_history  # noqa: E402
from preflight.metadata.snapshot import FEW_SAMPLES_FACTOR  # noqa: E402
from preflight.metadata import connect_readonly, take_snapshot  # noqa: E402
from preflight.shadow import ShadowDatabase, ShadowExplainSource, ShadowServer  # noqa: E402
import instacart_workload  # noqa: E402
import olist_workload  # noqa: E402
import flights_workload  # noqa: E402
import taxi_workload  # noqa: E402
import yelp_workload  # noqa: E402
import stacksample_workload  # noqa: E402
import workload  # noqa: E402

# The dataset being run; main() switches these for --dataset olist / instacart.
REAL_DATASETS = {"olist": olist_workload, "instacart": instacart_workload, "stacksample": stacksample_workload,
                 "flights": flights_workload, "yelp": yelp_workload,
                 "taxi": taxi_workload}
SCHEMA, DML, DDL, QUERIES = workload.SCHEMA, workload.DML, workload.DDL, workload.QUERIES

PROD_ARGS = ["-c", "shared_buffers=1GB", "-c", "maintenance_work_mem=512MB", "-c", "max_wal_size=8GB",
             "-c", "autovacuum=off", "-c", "max_connections=50",
             "-c", "shared_preload_libraries=pg_stat_statements"]
_LOCK_NAMES = {
    "AccessShareLock": "ACCESS SHARE", "RowShareLock": "ROW SHARE", "RowExclusiveLock": "ROW EXCLUSIVE",
    "ShareUpdateExclusiveLock": "SHARE UPDATE EXCLUSIVE", "ShareLock": "SHARE",
    "ShareRowExclusiveLock": "SHARE ROW EXCLUSIVE", "ExclusiveLock": "EXCLUSIVE",
    "AccessExclusiveLock": "ACCESS EXCLUSIVE",
}
_LOCK_ORDER = list(_LOCK_NAMES.values())


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def q_error(estimate: float | None, actual: float | None) -> float | None:
    if estimate is None or actual is None:
        return None
    e, a = max(float(estimate), 1.0), max(float(actual), 1.0)
    return max(e / a, a / e)


def summary(values: list[float]) -> dict[str, Any]:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return {"n": 0}

    def pct(p: float) -> float:
        k = (len(vals) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
        return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)

    return {"n": len(vals), "median": statistics.median(vals), "p90": pct(0.9), "max": vals[-1],
            "within_2x": sum(v <= 2 for v in vals) / len(vals), "within_10x": sum(v <= 10 for v in vals) / len(vals)}


# ----------------------------------------------------------------- production


def load(dsn: str, sf: float, data_dir: Path | None = None, dataset=None) -> dict[str, Any]:
    t0 = time.perf_counter()
    with psycopg.connect(dsn, autocommit=True) as c:
        if data_dir is None:
            c.execute((Path(__file__).parent / "tpch_schema.sql").read_text(encoding="utf-8"))
            c.execute((Path(__file__).parent / "tpch_data.sql").read_text(encoding="utf-8").replace("{sf}", repr(sf)))
        else:
            c.execute((Path(__file__).parent / dataset.SCHEMA_FILE).read_text(encoding="utf-8"))
            # a dataset may need more COPY options (StackSample: Latin-1, NA for missing values)
            options = getattr(dataset, "COPY_OPTIONS", "FORMAT csv, HEADER true")
            for table, name in dataset.FILES:
                log(f"COPY {name} …")
                with (data_dir / name).open("rb") as f, \
                        c.cursor().copy(f"COPY {SCHEMA}.{table} FROM STDIN ({options})") as copy:
                    while chunk := f.read(1 << 20):
                        copy.write(chunk)
            if dataset.AFTER_LOAD:
                c.execute(dataset.AFTER_LOAD)
        c.execute("VACUUM ANALYZE")
        sizes = c.execute(
            "SELECT relname, reltuples::bigint, pg_relation_size(oid), pg_total_relation_size(oid) FROM pg_class "
            "WHERE relnamespace = %s::regnamespace AND relkind = 'r' ORDER BY 4 DESC", (SCHEMA,)).fetchall()
        version = c.execute("SHOW server_version").fetchone()[0]
    return {"seconds": time.perf_counter() - t0, "server_version": version,
            "tables": [{"table": r[0], "rows": r[1], "heap_bytes": r[2], "total_bytes": r[3]} for r in sizes]}


def relfilenodes(c) -> dict[str, int]:
    return dict(c.execute("SELECT n.nspname || '.' || c.relname, c.relfilenode FROM pg_class c "
                          "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s", (SCHEMA,)).fetchall())


def xact_scans(c) -> dict[str, int]:
    return dict(c.execute("SELECT schemaname || '.' || relname, coalesce(seq_scan, 0) + coalesce(idx_scan, 0) "
                          "FROM pg_stat_xact_user_tables WHERE schemaname = %s", (SCHEMA,)).fetchall())


def indexes(c, table: str) -> set[str]:
    return {r[0] for r in c.execute("SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass",
                                    (table,)).fetchall()}


def strongest_lock(c, table: str) -> str | None:
    modes = [_LOCK_NAMES.get(r[0], r[0]) for r in c.execute(
        "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND relation = %s::regclass", (table,)).fetchall()]
    return max(modes, key=_LOCK_ORDER.index) if modes else None


# ----------------------------------------------------------------- phases


def plans(dsn: str, shadow: ShadowDatabase) -> list[dict[str, Any]]:
    out = []
    with psycopg.connect(dsn, autocommit=True) as c:
        for q in QUERIES:
            prod = c.execute(f"EXPLAIN (FORMAT JSON) {q.sql}").fetchone()[0][0]
            shad = shadow.explain(q.sql)
            t0 = time.perf_counter()
            analyzed = c.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {q.sql}").fetchone()[0][0]["Plan"]
            elapsed = time.perf_counter() - t0
            actual = analyzed["Actual Rows"] * analyzed.get("Actual Loops", 1)
            out.append({
                "id": q.id, "same_plan": same_shape(prod, shad),
                "prod_rows": prod["Plan"]["Plan Rows"], "shadow_rows": shad["Plan"]["Plan Rows"],
                "prod_cost": prod["Plan"]["Total Cost"], "shadow_cost": shad["Plan"]["Total Cost"],
                "actual_rows": actual, "planner_q_error": q_error(analyzed["Plan Rows"], actual),
                "seconds": elapsed,
            })
            log(f"plan {q.id}: same={out[-1]['same_plan']} est={prod['Plan']['Plan Rows']} actual={actual}")
    return out


def dml_predictions(dsn: str, snapshot, shadow: ShadowDatabase) -> dict[str, dict[str, Any]]:
    out = {}
    with connect_readonly(dsn) as ro:
        live, shad = LiveExplainSource(ro), ShadowExplainSource(shadow)
        for w in DML:
            s = analyze_script(w.sql, snapshot, shad).statements[0]
            lv = analyze_script(w.sql, snapshot, live).statements[0]
            out[w.id] = {
                "shadow_rows": s.impact.modifications[0].estimate.rows,
                "live_rows": lv.impact.modifications[0].estimate.rows,
                "confidence": s.impact.modifications[0].estimate.confidence,
                "cascade_rows": s.impact.total_cascade_rows(),
                "seconds": s.locks.duration.seconds if s.locks and s.locks.duration else None,
                # the higher figure when the row estimate may be too low (correlated conditions)
                "upper_seconds": s.locks.duration.upper_seconds if s.locks and s.locks.duration else None,
                "risk": s.risk.level.value,
                "notes": sorted({n.code for n in [*s.notes, *s.impact.notes]}),
            }
    return out


COLD = False   # --cold: empty the caches before every measured statement
LOAD_SCALE = 50   # pgbench scale factor: 50 x 100,000 accounts, ~750 MB, as large as the shared buffers


def start_load(container: str, dsn: str, clients: int) -> None:
    """Fill a separate database with pgbench's tables and start ``clients`` clients on it in the background."""
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("CREATE DATABASE loadgen")
    subprocess.run(["docker", "exec", "-u", "postgres", container, "pgbench", "-i", "-q", "-s", str(LOAD_SCALE),
                    "loadgen"], check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-d", "-u", "postgres", container, "pgbench", "-n", "-c", str(clients),
                    "-j", str(clients), "-T", "86400", "loadgen"], check=True)
    time.sleep(10)   # let the clients connect and warm up


def load_stats(dsn: str) -> tuple[int, int]:
    """(transactions committed in loadgen so far, its active sessions now)."""
    with psycopg.connect(dsn, autocommit=True) as c:
        commits = c.execute("SELECT xact_commit FROM pg_stat_database WHERE datname = 'loadgen'").fetchone()
        active = c.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = 'loadgen' AND state = 'active'"
                           ).fetchone()[0]
    return (commits[0] if commits else 0), active


def stop_load(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'loadgen'")


def drop_caches(dsn: str) -> None:
    """Empty PostgreSQL's shared buffers and the Docker host's page cache (module docstring)."""
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS pg_buffercache")
        c.execute("CHECKPOINT")
        c.execute("SELECT pg_buffercache_evict_all()")
    subprocess.run(["docker", "run", "--rm", "--privileged", "alpine:3", "sh", "-c",
                    "sync; echo 3 > /proc/sys/vm/drop_caches"], check=True, capture_output=True)


def dml_actuals(dsn: str) -> dict[str, dict[str, Any]]:
    out = {}
    for w in DML:
        children = (w.cascade,) if isinstance(w.cascade, str) else w.cascade or ()

        def child_rows(c) -> int:
            return sum(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in children)  # noqa: B023

        with psycopg.connect(dsn) as c:
            child_before = child_rows(c) if children else None
            if COLD:
                drop_caches(dsn)
            t0 = time.perf_counter()
            cur = c.execute(w.sql)
            elapsed = time.perf_counter() - t0
            rows = cur.rowcount
            cascade = child_before - child_rows(c) if children else None
            c.rollback()
        target = w.sql.split()[2] if w.sql.startswith("DELETE") else w.sql.split()[1]
        with psycopg.connect(dsn, autocommit=True) as c:
            for t in (target, *children):
                c.execute(f"VACUUM {t}")
        out[w.id] = {"rows": rows, "cascade_rows": cascade, "seconds": elapsed}
        log(f"{w.id}: {rows} rows ({cascade if cascade is not None else '-'} cascaded) in {elapsed:.2f}s")
    return out


def ddl_predictions(server: ShadowServer, snapshot) -> dict[str, dict[str, Any]]:
    out = {}
    for d in DDL:
        db = ShadowDatabase(server, snapshot).build()   # fresh shadow per statement
        try:
            s = analyze_script(d.sql, snapshot, ShadowExplainSource(db)).statements[0]
        finally:
            db.drop()
        rules = analyze_script(d.sql, snapshot).statements[0]
        out[d.id] = {
            "work_shadow": s.migration.work, "work_source": s.migration.work_source,
            "work_rules": rules.migration.work, "lock": s.locks.strongest,
            "seconds": s.locks.duration.seconds, "risk": s.risk.level.value,
            "findings": [f.code for f in s.migration.findings],
            # (speed key, MB) of an index build: B-tree entries / GIN values (locks._index_duration)
            "work_mb": [list(x) for x in s.locks.duration.work_mb],
            "verifies_foreign_key": s.locks.duration.verifies_foreign_key,
        }
        log(f"{d.id} predicted: {s.migration.work} ({s.migration.work_source}), rules={rules.migration.work}")
    return out


def ddl_actuals(dsn: str) -> dict[str, dict[str, Any]]:
    out = {}
    for d in DDL:
        with psycopg.connect(dsn) as c:
            files, scans, idx = relfilenodes(c), xact_scans(c), indexes(c, d.table)
            if COLD:
                drop_caches(dsn)
            t0 = time.perf_counter()
            c.execute(d.sql)
            elapsed = time.perf_counter() - t0
            files_after, scans_after, idx_after = relfilenodes(c), xact_scans(c), indexes(c, d.table)
            lock = strongest_lock(c, d.table)
            c.rollback()
        rewritten = files_after.get(d.table) != files.get(d.table)
        scanned = [t for t, n in scans_after.items() if n > scans.get(t, 0)]
        work = ("rewrite" if rewritten else "index_build" if idx_after - idx else "scan" if scanned else "metadata")
        out[d.id] = {"work": work, "lock": lock, "seconds": elapsed, "scanned": scanned}
        log(f"{d.id} actual: {work} lock={lock} {elapsed:.2f}s")
    return out


# ----------------------------------------------------------------- report


def calibrated_durations(dsn: str, snapshot) -> dict[str, tuple[float | None, float | None]]:
    """Each statement's duration predicted with speeds calibrated from the other statements' runs:
    (cautious, expected) - with the margins as ``preflight snapshot`` applies them, and with the
    medians themselves."""
    out: dict[str, tuple[float | None, float | None]] = {}
    with psycopg.connect(dsn) as conn, connect_readonly(dsn) as ro:
        for sid, sql, dml in [*((w.id, w.sql, True) for w in DML), *((d.id, d.sql, False) for d in DDL)]:
            report = calibrate_history(conn, snapshot, exclude={sql})
            counts = {k: sum(1 for s in report.samples if s.field == k) for k in report.suggested}
            values = {k: v if counts[k] >= MIN_AUTO_SAMPLES else v * FEW_SAMPLES_FACTOR
                      for k, v in report.suggested.items() if counts[k]}
            snapshot.throughput = {"values": values, "samples": counts,
                                   "typical": {k: report.medians[k] for k in values}} if values else None
            try:
                s = analyze_script(sql, snapshot, LiveExplainSource(ro) if dml else None).statements[0]
            finally:
                snapshot.throughput = None
            d = s.locks.duration if s.locks else None
            out[sid] = (d.seconds, d.expected_seconds, d.upper_seconds) if d else (None, None, None)
    return out


def calibrate(snapshot, ddl_pred, ddl_act, dml_pred, dml_act) -> dict[str, Any]:
    sizes = {t.qualified: t for t in snapshot.tables}
    per_work: dict[str, list[float]] = {}
    for d in DDL:
        act = ddl_act[d.id]
        if act["work"] in {"scan", "index_build", "rewrite"} and act["seconds"] > 0.05:
            t = sizes[d.table]
            size = t.total_size_bytes if act["work"] == "rewrite" and t.total_size_bytes else t.size_bytes
            work, mb = act["work"], size / 1024 / 1024
            work_mb = ddl_pred[d.id].get("work_mb") or []
            if ddl_pred[d.id].get("verifies_foreign_key"):
                continue        # the join with the other table is in the time (as calibrate.py)
            if work == "index_build" and work_mb and work_mb[0][0] == "scan_mb_per_s":
                continue        # BRIN: as calibrate.py, no sample
            if work == "index_build" and len(work_mb) == 1:
                # B-tree / GIN: the MB the model divides by these speeds, over the whole run (as calibrate.py)
                key, mb = work_mb[0]
                work = _WORK_OF_KEY[key]
            per_work.setdefault(work, []).append(mb / act["seconds"])
    rows_per_s = [((a["rows"] or 0) + (a["cascade_rows"] or 0)) / a["seconds"]
                  for a in dml_act.values() if (a["rows"] or 0) >= 1000 and a["seconds"] > 0]
    return {
        "mb_per_s": {w: {"measured_median": statistics.median(v), "samples": len(v),
                         "current_default": getattr(DEFAULT_THROUGHPUT, _THROUGHPUT_KEYS[w])}
                     for w, v in per_work.items()},
        "dml_rows_per_s": {"measured_median": statistics.median(rows_per_s) if rows_per_s else None,
                           "samples": len(rows_per_s), "current_default": DML_ROWS_PER_S},
    }


def write_markdown(path: Path, r: dict[str, Any]) -> None:
    def fmt(v, digits=1):
        if v is None:
            return "—"
        if isinstance(v, float):
            return f"{v:,.{digits}f}"
        return f"{v:,}" if isinstance(v, int) else str(v)

    title = r.get("title") or f"TPC-H biçimli veri, SF {r['sf']}"
    L = [f"# Benchmark sonuçları — {title}", "",
         f"Tarih: {r['date']} · PostgreSQL {r['load']['server_version']} · {r['env']['cpus']} CPU, "
         f"{r['env']['memory_gb']:.0f} GB (Docker) · veri yükleme {r['load']['seconds']:.0f} sn · "
         f"snapshot {r['timings']['snapshot']:.1f} sn · gölge kurulum {r['timings']['shadow_build']:.1f} sn", "",
         "| Tablo | Satır | Heap | Toplam |", "|---|---:|---:|---:|"]
    for t in r["load"]["tables"]:
        L.append(f"| {t['table']} | {t['rows']:,} | {t['heap_bytes'] / 2**20:,.0f} MB | {t['total_bytes'] / 2**20:,.0f} MB |")

    L += ["", "## Planlar: gölge ve canlı", "",
          "| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |",
          "|---|:---:|---:|---:|---:|---:|"]
    for p in r["plans"]:
        L.append(f"| {p['id']} | {'✅' if p['same_plan'] else '❌'} | {fmt(p['prod_rows'])} | {fmt(p['shadow_rows'])} | "
                 f"{fmt(p['actual_rows'])} | {fmt(p['planner_q_error'], 2)} |")

    L += ["", "## DML: tahmin edilen ve gerçekleşen satırlar", "",
          "| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | "
          "Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |",
          "|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|"]
    for d in r["dml"]:
        casc = f"{fmt(d['pred']['cascade_rows'], 0)} / {fmt(d['actual']['cascade_rows'])}" if d["cascade"] else "—"
        L.append(f"| {d['id']} | {d['note']} | {fmt(d['actual']['rows'])} | {fmt(d['pred']['shadow_rows'], 0)} | "
                 f"{fmt(d['q_shadow'], 2)} | {fmt(d['pred']['live_rows'], 0)} | {fmt(d['q_live'], 2)} | {casc} | "
                 f"{fmt(d['pred']['seconds'], 2)} / {fmt(d.get('calibrated_seconds'), 2)} / "
                 f"{fmt(d.get('expected_seconds'), 2)} / "
                 f"{fmt(d['actual']['seconds'], 2)} | {d['pred']['risk']} | "
                 f"{', '.join(c for c in d['pred'].get('notes', []) if c in _ESTIMATE_NOTES) or '—'} |")
    s = r["summary"]
    L += ["", "| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |", "|---|---:|---:|---:|---:|---:|---:|"]
    for key, label in [("dml_q_shadow", "DML satır (gölge)"), ("dml_q_live", "DML satır (canlı EXPLAIN)"),
                       ("cascade_q", "Cascade satır"), ("planner_q", "Planlayıcı (EXPLAIN ANALYZE)"),
                       ("dml_seconds_ratio", "DML süre oranı"), ("ddl_seconds_ratio", "DDL süre oranı"),
                       ("dml_calibrated_ratio", "DML süre oranı (kalibre)"),
                       ("ddl_calibrated_ratio", "DDL süre oranı (kalibre)"),
                       ("dml_expected_ratio", "DML süre oranı (beklenen)"),
                       ("ddl_expected_ratio", "DDL süre oranı (beklenen)")]:
        v = s[key]
        if v.get("n"):
            L.append(f"| {label} | {v['n']} | {v['median']:.2f} | {v['p90']:.2f} | {v['max']:.2f} | "
                     f"{v['within_2x']:.0%} | {v['within_10x']:.0%} |")

    under = s.get("calibrated_under", [])
    L += ["", "Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin "
              "pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). "
              f"Kalibre tahminin gerçeğin altında kaldığı ifadeler: {', '.join(under) if under else 'yok'}. "
              "Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir "
              f"(gerçeğin altında: {', '.join(s.get('expected_under', [])) or 'yok'})."]
    L += ["", "## DDL: yapılan iş, kilit ve süre", "",
          "| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |",
          "|---|---|---|---|---|---|---:|:---:|"]
    for d in r["ddl"]:
        ok_s = "✅" if d["pred"]["work_shadow"] == d["actual"]["work"] else "❌"
        ok_r = "✅" if d["pred"]["work_rules"] == d["actual"]["work"] else "❌"
        ok_l = "✅" if d["pred"]["lock"] == d["actual"]["lock"] else "❌"
        L.append(f"| {d['id']} | `{d['sql']}` | {d['actual']['work']} | {ok_s} {d['pred']['work_shadow']} | "
                 f"{ok_r} {d['pred']['work_rules']} | {ok_l} {d['pred']['lock']} / {d['actual']['lock']} | "
                 f"{fmt(d['pred']['seconds'], 2)} / {fmt(d.get('calibrated_seconds'), 2)} / "
                 f"{fmt(d.get('expected_seconds'), 2)} / "
                 f"{fmt(d['actual']['seconds'], 2)} | {d['pred']['risk']} |")
    L += ["", f"Gölge ölçümü doğruluğu: **{s['ddl_work_shadow_accuracy']:.0%}** · kurallar: "
              f"**{s['ddl_work_rules_accuracy']:.0%}** · kilit seviyesi: **{s['ddl_lock_accuracy']:.0%}**"]

    c = r["calibration"]
    L += ["", "## Kalibrasyon (bu makinede ölçülen hızlar)", "", "| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |",
          "|---|---:|---:|---:|"]
    for w, v in c["mb_per_s"].items():
        L.append(f"| {w} | {v['measured_median']:,.0f} MB/sn | {v['current_default']:,.0f} MB/sn | {v['samples']} |")
    d = c["dml_rows_per_s"]
    if d["measured_median"]:
        L.append(f"| DML | {d['measured_median']:,.0f} satır/sn | {d['current_default']:,.0f} satır/sn | {d['samples']} |")
    snippet = suggested_throughput(c)
    if snippet:
        L += ["", f"Bu makine için önerilen ayar (ölçülenin %{SAFETY_FACTOR * 100:.0f}'i: ölçümler sıcak önbellekte ve "
                  "eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:", "", "```toml", snippet, "```"]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


SAFETY_FACTOR = 0.5
# Notes that warn a row estimate may be off (shown in the DML table).
_ESTIMATE_NOTES = {"CORRELATED_PREDICATES", "COLUMN_COMPARISON_ESTIMATE", "ESTIMATE_MAY_BE_LOW",
                   "EXT_STATS_NOT_IN_SHADOW"}
_THROUGHPUT_KEYS = {"scan": "scan_mb_per_s", "index_key": "index_key_mb_per_s", "gin": "gin_mb_per_s",
                    "index_build": "index_build_mb_per_s", "rewrite": "rewrite_mb_per_s"}
_WORK_OF_KEY = {v: k for k, v in _THROUGHPUT_KEYS.items()}


def suggested_throughput(calibration: dict[str, Any]) -> str:
    """A ``[throughput]`` section for .preflight.toml from the measured speeds."""
    lines = []
    for work, key in _THROUGHPUT_KEYS.items():
        measured = calibration["mb_per_s"].get(work, {}).get("measured_median")
        if measured:
            lines.append(f"{key} = {max(1, round(measured * SAFETY_FACTOR, -1)):g}")
    rows = calibration["dml_rows_per_s"].get("measured_median")
    if rows:
        lines.append(f"dml_rows_per_s = {max(100, round(rows * SAFETY_FACTOR, -3)):g}")
    return "[throughput]\n" + "\n".join(lines) if lines else ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sf", type=float, default=1.0)
    ap.add_argument("--dataset", choices=["tpch", *REAL_DATASETS], default="tpch")
    ap.add_argument("--data-dir", type=Path, help="folder with the dataset's CSV files (real datasets)")
    ap.add_argument("--out-dir", type=Path, default=Path(__file__).parent / "results")
    ap.add_argument("--cold", action="store_true", help="empty the caches before every measured statement")
    ap.add_argument("--load", type=int, default=0, metavar="N",
                    help="run N concurrent pgbench clients on the production server during the measurements")
    args = ap.parse_args()
    global SCHEMA, DML, DDL, QUERIES, COLD
    COLD = args.cold
    W = REAL_DATASETS.get(args.dataset)
    if W:
        if not args.data_dir:
            ap.error(f"--dataset {args.dataset} needs --data-dir")
        SCHEMA, DML, DDL, QUERIES = W.SCHEMA, W.DML, W.DDL, W.QUERIES
    args.out_dir.mkdir(parents=True, exist_ok=True)
    info = json.loads(subprocess.run(["docker", "info", "--format", "{{json .}}"], capture_output=True, text=True,
                                     check=True).stdout)
    result: dict[str, Any] = {"sf": args.sf if args.dataset == "tpch" else None,
                              "title": ((W.TITLE if W else f"TPC-H biçimli veri, SF {args.sf:g}")
                                        + (" — soğuk önbellek" if args.cold else "")
                                        + (f" — {args.load} eşzamanlı istemci yükü" if args.load else ""))
                             if (W or args.cold or args.load) else None,
                              "cold": args.cold, "load_clients": args.load,
                              "date": dt.date.today().isoformat(),
                              "env": {"cpus": info.get("NCPU"), "memory_gb": info.get("MemTotal", 0) / 2**30,
                                      "host": platform.platform()}, "timings": {}}

    with ShadowServer(server_args=PROD_ARGS, name_prefix="preflight-bench-prod") as prod, ShadowServer() as shadow_server:
        dsn = prod.dsn("postgres")
        log(f"loading {args.dataset} data …")
        result["load"] = load(dsn, args.sf, args.data_dir if W else None, W)
        log(f"loaded in {result['load']['seconds']:.0f}s")
        t0 = time.perf_counter()
        snapshot = take_snapshot(dsn, schemas=[SCHEMA])
        result["timings"]["snapshot"] = time.perf_counter() - t0
        t0 = time.perf_counter()
        shadow = ShadowDatabase(shadow_server, snapshot).build()
        result["timings"]["shadow_build"] = time.perf_counter() - t0
        result["shadow_report"] = {"failed": shadow.report.failed, "stats_problems": shadow.report.stats_problems}

        result["plans"] = plans(dsn, shadow)
        dml_pred = dml_predictions(dsn, snapshot, shadow)
        shadow.drop()
        ddl_pred = ddl_predictions(shadow_server, snapshot)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
            c.execute("SELECT pg_stat_statements_reset()")
        if args.load:
            log(f"starting {args.load} pgbench clients …")
            start_load(prod.name, dsn, args.load)
            commits0, t_load = load_stats(dsn)[0], time.perf_counter()
        ddl_act = ddl_actuals(dsn)
        dml_act = dml_actuals(dsn)
        if args.load:
            commits1, active = load_stats(dsn)
            result["background"] = {"clients": args.load, "tps": (commits1 - commits0) / (time.perf_counter() - t_load),
                                    "active_at_end": active}
            stop_load(dsn)
            log(f"background load: {result['background']['tps']:.0f} tps")
        log("calibrated durations (leave-one-out) …")
        calibrated = calibrated_durations(dsn, snapshot)

    result["dml"] = [{
        "id": w.id, "sql": w.sql, "note": w.note, "cascade": w.cascade,
        "pred": dml_pred[w.id], "actual": dml_act[w.id],
        "q_shadow": q_error(dml_pred[w.id]["shadow_rows"], dml_act[w.id]["rows"]),
        "q_live": q_error(dml_pred[w.id]["live_rows"], dml_act[w.id]["rows"]),
        "q_cascade": q_error(dml_pred[w.id]["cascade_rows"], dml_act[w.id]["cascade_rows"]) if w.cascade else None,
        "calibrated_seconds": calibrated.get(w.id, (None, None))[0],
        "expected_seconds": calibrated.get(w.id, (None, None))[1],
        "calibrated_upper_seconds": calibrated.get(w.id, (None, None, None))[2],
    } for w in DML]
    result["ddl"] = [{"id": d.id, "sql": d.sql, "expected": d.expected, "pred": ddl_pred[d.id], "actual": ddl_act[d.id],
                      "calibrated_seconds": calibrated.get(d.id, (None, None))[0],
                      "expected_seconds": calibrated.get(d.id, (None, None))[1]} for d in DDL]
    ratio = lambda p, a: (max(p, 1e-3) / max(a, 1e-3)) if p is not None and a else None  # noqa: E731
    dml_ratios = [max(x, 1 / x) for x in (ratio(d["pred"]["seconds"], d["actual"]["seconds"]) for d in result["dml"])
                  if x]
    ddl_ratios = [max(x, 1 / x) for x in (ratio(d["pred"]["seconds"], d["actual"]["seconds"]) for d in result["ddl"]
                                          if d["actual"]["work"] != "metadata") if x]
    def ratios(items, key, skip_metadata=False):
        return [max(x, 1 / x) for x in (ratio(i.get(key) if key != "pred" else i["pred"]["seconds"],
                                              i["actual"]["seconds"]) for i in items
                                        if not (skip_metadata and i["actual"]["work"] == "metadata")) if x]

    measurable = [i for i in [*result["dml"], *result["ddl"]] if i["actual"]["seconds"] >= 0.01
                  and i.get("calibrated_seconds") is not None and i["actual"].get("work") != "metadata"]
    result["summary"] = {
        "dml_calibrated_ratio": summary(ratios(result["dml"], "calibrated_seconds")),
        "ddl_calibrated_ratio": summary(ratios(result["ddl"], "calibrated_seconds", skip_metadata=True)),
        # below the real duration (10 ms and longer statements; shorter ones are fixed costs)
        "calibrated_under": [i["id"] for i in measurable if i["calibrated_seconds"] < i["actual"]["seconds"]],
        "dml_expected_ratio": summary(ratios(result["dml"], "expected_seconds")),
        "ddl_expected_ratio": summary(ratios(result["ddl"], "expected_seconds", skip_metadata=True)),
        # the expected figure is a typical value, not a bound: being below the real one is not a failure
        "expected_under": [i["id"] for i in measurable if i.get("expected_seconds") is not None
                           and i["expected_seconds"] < i["actual"]["seconds"]],
        "default_under": [i["id"] for i in measurable if (i["pred"]["seconds"] or 0) < i["actual"]["seconds"]],
        "dml_q_shadow": summary([d["q_shadow"] for d in result["dml"]]),
        "dml_q_live": summary([d["q_live"] for d in result["dml"]]),
        "cascade_q": summary([d["q_cascade"] for d in result["dml"] if d["q_cascade"] is not None]),
        "planner_q": summary([p["planner_q_error"] for p in result["plans"]]),
        "dml_seconds_ratio": summary(dml_ratios),
        "ddl_seconds_ratio": summary(ddl_ratios),
        "plans_same": sum(p["same_plan"] for p in result["plans"]) / len(result["plans"]),
        "ddl_work_shadow_accuracy": sum(d["pred"]["work_shadow"] == d["actual"]["work"] for d in result["ddl"]) / len(DDL),
        "ddl_work_rules_accuracy": sum(d["pred"]["work_rules"] == d["actual"]["work"] for d in result["ddl"]) / len(DDL),
        "ddl_lock_accuracy": sum(d["pred"]["lock"] == d["actual"]["lock"] for d in result["ddl"]) / len(DDL),
    }
    result["calibration"] = calibrate(snapshot, ddl_pred, ddl_act, dml_pred, dml_act)
    stem = ((f"sf{args.sf:g}" if args.dataset == "tpch" else args.dataset) + ("-cold" if args.cold else "")
            + (f"-load{args.load}" if args.load else ""))
    (args.out_dir / f"{stem}.json").write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str),
                                               encoding="utf-8")
    write_markdown(args.out_dir / f"{stem}.md", result)
    log(f"written {args.out_dir / (stem + '.md')}")


if __name__ == "__main__":
    main()
