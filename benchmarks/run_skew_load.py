"""Benchmark, part 2: skewed / correlated data and DDL under concurrent load.

    python benchmarks/run_skew_load.py [--customers 100000] [--orders 1000000] [--workers 8]

The TPC-H-shaped benchmark (run_benchmark.py) has uniform data and runs with no other
sessions. This one measures what that cannot:

A. Skewed and correlated data (schema ``skew``):
   - ``orders.customer_id`` follows a Zipf-like distribution (log-uniform: customer k is
     chosen with probability ~ 1/k), so a few customers have tens of thousands of orders and
     most have a handful;
   - ``customer.city`` determines ``customer.country`` (functional dependency);
   - ``orders.status`` is correlated with ``orders.created`` (old orders are closed);
   - ``orders.shipped`` is always after ``orders.created``.
   Each DML statement is predicted (shadow and live EXPLAIN, cascades, notes) and then run in
   a rolled-back transaction.

B. DDL under load: ``--workers`` threads run short reads and updates on ``skew.orders``
   while a DDL statement runs (in a transaction that is rolled back). Measured: how long the
   DDL holds its lock and how long the workers are stalled, against the tool's lock-duration
   prediction. Then the lock queue: a session keeps a transaction open on the table, the DDL
   waits behind it, and every worker waits behind the DDL - without and with lock_timeout.

Writes results/skew_load.{json,md}.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
import threading
import time
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from preflight.analyzers import LiveExplainSource, analyze_script  # noqa: E402
from preflight.metadata import connect_readonly, take_snapshot  # noqa: E402
from preflight.shadow import ShadowDatabase, ShadowExplainSource, ShadowServer  # noqa: E402
from run_benchmark import PROD_ARGS, log, q_error, summary  # noqa: E402

SCHEMA = """
CREATE SCHEMA skew;
CREATE FUNCTION skew.u(seed bigint) RETURNS float8 LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS 'SELECT ((hashint8(seed) & 2147483647)::float8 + 0.5) / 2147483648.0';
CREATE TABLE skew.customer (id int PRIMARY KEY, country text NOT NULL, city text NOT NULL, tier int NOT NULL);
CREATE TABLE skew.orders (
    id bigint PRIMARY KEY,
    customer_id int NOT NULL REFERENCES skew.customer ON DELETE CASCADE,
    status text NOT NULL, created date NOT NULL, shipped date NOT NULL,
    amount numeric(12,2) NOT NULL, qty int NOT NULL, note text);
"""

# country: Zipf over 40 countries; city: one of 5 cities of that country (city -> country)
DATA = """
INSERT INTO skew.customer
SELECT g, 'C' || c, 'C' || c || '-' || (floor(skew.u(g * 3) * 5)::int), floor(skew.u(g * 5) * 4)::int
FROM generate_series(1, {customers}) g,
     LATERAL (SELECT least(40, floor(exp(skew.u(g) * ln(41)))::int) AS c) x;
INSERT INTO skew.orders
SELECT g, least({customers}, floor(exp(skew.u(g) * ln({customers} + 1)))::int),
       CASE WHEN d < 1800 THEN 'closed' WHEN d < 1950 THEN 'shipped' ELSE 'open' END,
       DATE '2020-01-01' + d, DATE '2020-01-01' + d + 1 + floor(skew.u(g * 7) * 10)::int,
       round((skew.u(g * 11) * 1000)::numeric, 2), 1 + floor(skew.u(g * 13) * 20)::int, NULL
FROM generate_series(1, {orders}) g, LATERAL (SELECT floor(skew.u(g * 17) * 2000)::int AS d) x;
CREATE INDEX orders_customer ON skew.orders (customer_id);
CREATE INDEX orders_created ON skew.orders (created);
CREATE INDEX customer_country ON skew.customer (country);
"""

# (id, statement, what it exercises, child table whose cascaded rows are counted)
DML = [
    ("S1", "UPDATE skew.orders SET note = 'x' WHERE customer_id = 1", "en sıcak anahtar (MCV)", None),
    ("S2", "UPDATE skew.orders SET note = 'x' WHERE customer_id = 20", "sıcak anahtar (MCV)", None),
    ("S3", "UPDATE skew.orders SET note = 'x' WHERE customer_id = 3000", "ılık anahtar (MCV dışı)", None),
    ("S4", "UPDATE skew.orders SET note = 'x' WHERE customer_id = 77777", "soğuk anahtar (kuyruk)", None),
    ("S5", "UPDATE skew.orders SET note = 'x' WHERE customer_id IN (1, 2, 3)", "IN, sıcak anahtarlar", None),
    ("S6", "UPDATE skew.orders SET note = 'x' WHERE customer_id < 50", "çarpık kolonda aralık", None),
    ("S7", "UPDATE skew.customer SET tier = 0 WHERE country = 'C1' AND city = 'C1-2'",
     "ilişkili eşitlikler (city -> country)", None),
    ("S8", "UPDATE skew.orders SET note = 'x' WHERE status = 'open' AND created >= DATE '2025-05-01'",
     "ilişkili eşitlik + aralık", None),
    ("S9", "UPDATE skew.orders SET note = 'x' WHERE shipped > created", "iki kolonun karşılaştırılması", None),
    ("S10", "DELETE FROM skew.customer WHERE id = 1", "sıcak ebeveyn, büyük cascade", "skew.orders"),
    ("S11", "DELETE FROM skew.customer WHERE id = 77777", "soğuk ebeveyn, küçük cascade", "skew.orders"),
    ("S12", "DELETE FROM skew.customer WHERE country = 'C1'", "çarpık kolon + cascade", "skew.orders"),
]

# (id, statement, what it is)
LOAD_DDL = [
    ("L1", "ALTER TABLE skew.orders ADD COLUMN extra text DEFAULT 'x'", "metadata"),
    ("L2", "ALTER TABLE skew.orders ALTER COLUMN qty TYPE bigint", "rewrite"),
    ("L3", "CREATE INDEX orders_amount ON skew.orders (amount)", "index_build (SHARE: blocks writes)"),
]
QUEUE_HOLD_S = 3.0          # how long the blocking transaction stays open
LOCK_TIMEOUT_MS = 500


def load(dsn: str, customers: int, orders: int) -> dict[str, Any]:
    t0 = time.perf_counter()
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DROP SCHEMA IF EXISTS skew CASCADE")
        c.execute(SCHEMA)
        c.execute(DATA.format(customers=customers, orders=orders))
        c.execute("VACUUM ANALYZE skew.customer, skew.orders")
        top = c.execute("SELECT customer_id, count(*) FROM skew.orders GROUP BY 1 ORDER BY 2 DESC LIMIT 3").fetchall()
        median = c.execute("SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY n) FROM "
                           "(SELECT count(*) n FROM skew.orders GROUP BY customer_id) x").fetchone()[0]
        no_orders = c.execute("SELECT count(*) FROM skew.customer c WHERE NOT EXISTS "
                              "(SELECT 1 FROM skew.orders o WHERE o.customer_id = c.id)").fetchone()[0]
        sizes = c.execute("SELECT relname, reltuples::bigint, pg_total_relation_size(oid) FROM pg_class "
                          "WHERE relnamespace = 'skew'::regnamespace AND relkind = 'r'").fetchall()
    return {"seconds": time.perf_counter() - t0, "top_customers": top, "median_orders_per_customer": median,
            "customers_without_orders": no_orders,
            "tables": [{"table": r[0], "rows": r[1], "total_bytes": r[2]} for r in sizes]}


def _codes(sa) -> list[str]:
    codes = []
    for group in (sa.impact.notes if sa.impact else [], sa.locks.notes if sa.locks else [],
                  sa.migration.findings if sa.migration else [], sa.risk.reasons if sa.risk else []):
        codes += [n.code for n in group if n.code not in codes]
    return codes


def dml_phase(dsn: str, snapshot, shadow: ShadowDatabase) -> list[dict[str, Any]]:
    out = []
    with connect_readonly(dsn) as ro:
        live, shad = LiveExplainSource(ro), ShadowExplainSource(shadow)
        preds = {}
        for sid, sql, _, _ in DML:
            s = analyze_script(sql, snapshot, shad).statements[0]
            lv = analyze_script(sql, snapshot, live).statements[0]
            preds[sid] = {"shadow_rows": s.impact.modifications[0].estimate.rows,
                          "live_rows": lv.impact.modifications[0].estimate.rows,
                          "cascade_rows": s.impact.total_cascade_rows(), "risk": s.risk.level.value,
                          "codes": _codes(s)}
    for sid, sql, note, child in DML:
        with psycopg.connect(dsn) as c:
            before = c.execute(f"SELECT count(*) FROM {child}").fetchone()[0] if child else None
            rows = c.execute(sql).rowcount
            cascade = before - c.execute(f"SELECT count(*) FROM {child}").fetchone()[0] if child else None
            c.rollback()
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("VACUUM skew.customer, skew.orders")
        p = preds[sid]
        out.append({"id": sid, "sql": sql, "note": note, "cascade": child is not None, "pred": p,
                    "actual": {"rows": rows, "cascade_rows": cascade},
                    "q_shadow": q_error(p["shadow_rows"], rows), "q_live": q_error(p["live_rows"], rows),
                    "q_cascade": q_error(p["cascade_rows"], cascade) if child else None})
        log(f"{sid}: {rows} rows (est {p['shadow_rows']:.0f}), cascade {cascade} (est {p['cascade_rows']}) {p['codes']}")
    return out


# ----------------------------------------------------------------- load


class Workers:
    """Threads that run short statements on skew.orders and record each one's start and end."""

    def __init__(self, dsn: str, n: int, max_id: int) -> None:
        self.dsn, self.n, self.max_id = dsn, n, max_id
        self.stop = threading.Event()
        self.samples: list[tuple[float, float, bool]] = []   # (start, end, ok)
        self.lock = threading.Lock()
        self.threads = [threading.Thread(target=self._run, args=(i,), daemon=True) for i in range(n)]

    def _run(self, i: int) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            k = i
            while not self.stop.is_set():
                k = (k * 1103515245 + 12345) % 2**31
                oid = 1 + k % self.max_id
                t0 = time.perf_counter()
                ok = True
                try:
                    if k % 4:
                        c.execute("SELECT amount FROM skew.orders WHERE id = %s", (oid,)).fetchone()
                    else:
                        c.execute("UPDATE skew.orders SET amount = amount WHERE id = %s", (oid,))
                except psycopg.Error:
                    ok = False
                with self.lock:
                    self.samples.append((t0, time.perf_counter(), ok))

    def __enter__(self) -> "Workers":
        for t in self.threads:
            t.start()
        time.sleep(1.0)   # warm up
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        for t in self.threads:
            t.join()

    def window(self, start: float, end: float) -> dict[str, Any]:
        """Latency of statements that overlapped [start, end] and of a baseline before it."""
        with self.lock:
            during = [e - s for s, e, _ in self.samples if s < end and e > start]
            base = [e - s for s, e, _ in self.samples if e < start and s > start - 1.0]
        return {"statements": len(during), "max_latency_s": max(during, default=None),
                "baseline_p99_s": sorted(base)[int(len(base) * 0.99)] if base else None}


def _predict(sql: str, snapshot) -> dict[str, Any]:
    s = analyze_script(sql + ";", snapshot).statements[0]
    d = s.locks.duration if s.locks else None
    return {"lock": s.locks.strongest if s.locks else None, "seconds": d.seconds if d else None,
            "upper_bound": bool(d and d.default_speed), "risk": s.risk.level.value, "codes": _codes(s)}


def _timed_ddl(dsn: str, sql: str, lock_timeout_ms: int | None = None) -> tuple[float, float, str | None]:
    """Runs the DDL in a transaction that is rolled back; (start, end, error SQLSTATE)."""
    with psycopg.connect(dsn) as c:
        if lock_timeout_ms:
            c.execute(f"SET lock_timeout = {lock_timeout_ms}")
        t0 = time.perf_counter()
        err = None
        try:
            c.execute(sql)
        except psycopg.Error as exc:
            err = exc.sqlstate
        t1 = time.perf_counter()
        c.rollback()
    return t0, t1, err


def load_phase(dsn: str, snapshot, workers: int, max_id: int) -> dict[str, Any]:
    out: dict[str, Any] = {"ddl": [], "queue": []}
    for lid, sql, kind in LOAD_DDL:
        pred = _predict(sql, snapshot)
        idle = _timed_ddl(dsn, sql)
        with Workers(dsn, workers, max_id) as w:
            t0, t1, err = _timed_ddl(dsn, sql)
            time.sleep(0.5)
            win = w.window(t0, t1)
        out["ddl"].append({"id": lid, "sql": sql, "kind": kind, "pred": pred, "idle_seconds": idle[1] - idle[0],
                           "load_seconds": t1 - t0, "error": err, **win})
        log(f"{lid}: idle {idle[1] - idle[0]:.2f}s, under load {t1 - t0:.2f}s, worker stall {win['max_latency_s']}, "
            f"predicted {pred['seconds']}")
    # the lock queue: an open transaction on the table, a metadata-only DDL behind it, the workers behind that
    sql = LOAD_DDL[0][1]
    pred = _predict(sql, snapshot)
    for timeout in (None, LOCK_TIMEOUT_MS):
        with Workers(dsn, workers, max_id) as w:
            holder = psycopg.connect(dsn)
            holder.execute("SELECT count(*) FROM skew.orders WHERE id < 10")   # ACCESS SHARE until commit
            release = threading.Timer(QUEUE_HOLD_S, holder.rollback)
            release.start()
            t0, t1, err = _timed_ddl(dsn, sql, timeout)
            release.join()
            holder.close()
            time.sleep(0.5)
            win = w.window(t0, t0 + QUEUE_HOLD_S)
        out["queue"].append({"lock_timeout_ms": timeout, "sql": sql, "pred": pred, "ddl_seconds": t1 - t0,
                             "error": err, "hold_seconds": QUEUE_HOLD_S, **win})
        log(f"queue lock_timeout={timeout}: ddl {t1 - t0:.2f}s err={err}, worker stall {win['max_latency_s']}")
    return out


# ----------------------------------------------------------------- report


def write_markdown(path: Path, r: dict[str, Any]) -> None:
    def f(v, d=0):
        if v is None:
            return "—"
        return f"{v:,.{d}f}" if isinstance(v, float) else f"{v:,}" if isinstance(v, int) else str(v)

    ld = r["load"]
    L = [f"# Benchmark: çarpık veri ve yük altında DDL", "",
         f"Tarih: {r['date']} · PostgreSQL {r['server_version']} · {r['customers']:,} müşteri, {r['orders']:,} sipariş · "
         f"{r['workers']} eşzamanlı iş parçacığı · veri yükleme {ld['seconds']:.0f} sn", "",
         f"Dağılım: en çok siparişi olan müşteriler " + ", ".join(f"#{c} ({n:,})" for c, n in ld["top_customers"]) +
         f"; müşteri başına medyan {f(ld['median_orders_per_customer'], 0)} sipariş; siparişi olmayan müşteri "
         f"{ld['customers_without_orders']:,}.", "",
         "## A. Çarpık ve ilişkili veri", "",
         "| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | "
         "Risk | Notlar |", "|---|---|---:|---:|---:|---:|---:|---:|:---:|---|"]
    for d in r["dml"]:
        casc = f"{f(d['pred']['cascade_rows'])} / {f(d['actual']['cascade_rows'])}" if d["cascade"] else "—"
        codes = ", ".join(c for c in d["pred"]["codes"] if c in NOTE_CODES) or "—"
        L.append(f"| {d['id']} | {d['note']} | {f(d['actual']['rows'])} | {f(d['pred']['shadow_rows'])} | "
                 f"{f(d['q_shadow'], 2)} | {f(d['pred']['live_rows'])} | {f(d['q_live'], 2)} | {casc} | "
                 f"{d['pred']['risk']} | {codes} |")
    s = r["summary"]
    L += ["", "| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |", "|---|---:|---:|---:|---:|---:|---:|"]
    for key, label in [("q_shadow", "DML satır (gölge)"), ("q_live", "DML satır (canlı EXPLAIN)"),
                       ("q_cascade", "Cascade satır")]:
        v = s[key]
        if v.get("n"):
            L.append(f"| {label} | {v['n']} | {v['median']:.2f} | {v['p90']:.2f} | {v['max']:.2f} | "
                     f"{v['within_2x']:.0%} | {v['within_10x']:.0%} |")
    L += ["", "## B. Yük altında DDL", "",
          "| # | İfade | Kilit (tahmin) | Süre tahmini | Boşta | Yük altında | İş parçacığı en uzun bekleme | "
          "Normal p99 | Risk |", "|---|---|---|---:|---:|---:|---:|---:|:---:|"]
    for d in r["load_phase"]["ddl"]:
        est = f(d["pred"]["seconds"], 2) + (" (üst sınır)" if d["pred"]["upper_bound"] else "")
        L.append(f"| {d['id']} | `{d['sql']}` | {d['pred']['lock']} | {est} | {d['idle_seconds']:.2f} | "
                 f"{d['load_seconds']:.2f} | {f(d['max_latency_s'], 2)} | {f(d['baseline_p99_s'], 4)} | "
                 f"{d['pred']['risk']} |")
    L += ["", f"### Kilit kuyruğu: açık bir işlemin arkasında metadata DDL ({QUEUE_HOLD_S:g} sn)", "",
          "| lock_timeout | DDL süresi | DDL sonucu | İş parçacığı en uzun bekleme | Aracın uyarısı |",
          "|---|---:|---|---:|---|"]
    for q in r["load_phase"]["queue"]:
        warn = ", ".join(c for c in q["pred"]["codes"] if c in {"LOCK_TIMEOUT_MISSING", "LOCK_QUEUE"}) or "—"
        L.append(f"| {q['lock_timeout_ms'] or 'yok'}{' ms' if q['lock_timeout_ms'] else ''} | {q['ddl_seconds']:.2f} | "
                 f"{q['error'] or 'tamamlandı'} | {f(q['max_latency_s'], 2)} | {warn} |")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


NOTE_CODES = {"CORRELATED_PREDICATES", "COLUMN_COMPARISON_ESTIMATE", "ESTIMATE_MAY_BE_LOW", "EXT_STATS_NOT_IN_SHADOW",
              "CASCADE_ESTIMATE_ASSUMED"}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--customers", type=int, default=100_000)
    ap.add_argument("--orders", type=int, default=1_000_000)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out-dir", type=Path, default=Path(__file__).parent / "results")
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    r: dict[str, Any] = {"date": dt.date.today().isoformat(), "customers": args.customers, "orders": args.orders,
                         "workers": args.workers}
    with ShadowServer(server_args=PROD_ARGS, name_prefix="preflight-bench-prod") as prod, ShadowServer() as shadow_server:
        dsn = prod.dsn("postgres")
        log("loading skewed data …")
        r["load"] = load(dsn, args.customers, args.orders)
        with psycopg.connect(dsn) as c:
            r["server_version"] = c.execute("SHOW server_version").fetchone()[0]
        snapshot = take_snapshot(dsn, schemas=["skew"])
        shadow = ShadowDatabase(shadow_server, snapshot).build()
        try:
            r["dml"] = dml_phase(dsn, snapshot, shadow)
        finally:
            shadow.drop()
        r["load_phase"] = load_phase(dsn, snapshot, args.workers, args.orders)
    r["summary"] = {k: summary([d[k] for d in r["dml"] if d[k] is not None]) for k in ("q_shadow", "q_live", "q_cascade")}
    (args.out_dir / "skew_load.json").write_text(json.dumps(r, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    write_markdown(args.out_dir / "skew_load.md", r)
    log(f"written {args.out_dir / 'skew_load.md'}")


if __name__ == "__main__":
    main()
