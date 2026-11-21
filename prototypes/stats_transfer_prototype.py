"""Prototype: does an empty shadow database with production statistics produce the
same plans as production?

Usage (two PostgreSQL 18 containers; prod already loaded with schema.sql + data.sql
and VACUUM ANALYZE'd, shadow empty):

    python prototypes/stats_transfer_prototype.py \
        postgresql://postgres:p@127.0.0.1:55432/postgres \
        postgresql://postgres:p@127.0.0.1:55433/postgres pfshadow

Mode A: schema + pg_restore_relation_stats / pg_restore_attribute_stats only.
Mode B: A + the shadow relation files extended (sparse, all-zero pages) to the
        production size, because the planner scales reltuples by the *current*
        number of blocks of the file (table_block_relation_estimate_size()).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import psycopg

HERE = Path(__file__).parent
BLOCK = 8192
SEGMENT_BLOCKS = 131072  # RELSEG_SIZE: 1 GB segment files

QUERIES = [
    "SELECT * FROM app.orders WHERE status = 'open'",
    "SELECT * FROM app.orders WHERE customer_id = 123",
    "SELECT * FROM app.orders WHERE created_at > '2023-06-01'",
    "SELECT * FROM app.orders WHERE created_at BETWEEN '2023-03-01' AND '2023-03-02'",
    "SELECT c.country, count(*) FROM app.orders o JOIN app.customers c ON c.id = o.customer_id GROUP BY 1",
    "SELECT * FROM app.customers WHERE lower(country) = 'de'",
    "SELECT * FROM app.orders o JOIN app.customers c ON c.id = o.customer_id WHERE c.country = 'X5'",
    "SELECT * FROM app.orders WHERE tags @> ARRAY['gift']",
    "SELECT count(*) FROM app.orders WHERE status = 'cancelled' AND amount > 1000",
    "DELETE FROM app.orders WHERE status = 'cancelled'",
    "UPDATE app.orders SET amount = 0 WHERE customer_id IN "
    "(SELECT id FROM app.customers WHERE tier = 3 AND country = 'TR')",
    "SELECT id FROM app.orders ORDER BY created_at DESC LIMIT 10",
    "SELECT * FROM app.orders WHERE created_at > '2023-06-17'",
]

STAT_TYPES = {
    "null_frac": "real", "avg_width": "integer", "n_distinct": "real",
    "most_common_vals": "text", "most_common_freqs": "real[]", "histogram_bounds": "text",
    "correlation": "real", "most_common_elems": "text", "most_common_elem_freqs": "real[]",
    "elem_count_histogram": "real[]", "range_length_histogram": "text",
    "range_empty_frac": "real", "range_bounds_histogram": "text",
}


def transfer_stats(prod: psycopg.Connection, shadow: psycopg.Connection) -> list[str]:
    problems = []
    version = prod.execute("SELECT current_setting('server_version_num')::int").fetchone()[0]
    rels = prod.execute(
        "SELECT c.relname, c.relpages, c.reltuples, c.relallvisible, c.relallfrozen "
        "FROM pg_class c WHERE c.relnamespace = 'app'::regnamespace AND c.relkind IN ('r','i','p')"
    ).fetchall()
    for name, pages, tuples, allvis, allfrozen in rels:
        ok = shadow.execute(
            "SELECT pg_restore_relation_stats('version', %s::int, 'schemaname', 'app', 'relname', %s::text,"
            " 'relpages', %s::int, 'reltuples', %s::real, 'relallvisible', %s::int, 'relallfrozen', %s::int)",
            (version, name, pages, tuples, allvis, allfrozen),
        ).fetchone()[0]
        if not ok:
            problems.append(f"relation {name}")
    cols = ", ".join(f"{k}::text" if STAT_TYPES[k] == "text" else k for k in STAT_TYPES)
    rows = prod.execute(
        f"SELECT tablename, attname, inherited, {cols} FROM pg_stats WHERE schemaname = 'app'"
    ).fetchall()
    for row in rows:
        table, att, inherited, *values = row
        args, params = ["'version', %s::int", "'schemaname', 'app'", "'relname', %s::text",
                        "'attname', %s::text", "'inherited', %s::bool"], [version, table, att, inherited]
        for key, value in zip(STAT_TYPES, values):
            if value is not None:
                args.append(f"'{key}', %s::{STAT_TYPES[key]}")
                params.append(value)
        ok = shadow.execute(f"SELECT pg_restore_attribute_stats({', '.join(args)})", params).fetchone()[0]
        if not ok:
            problems.append(f"attribute {table}.{att}")
    return problems


def extend_files(prod: psycopg.Connection, shadow: psycopg.Connection, container: str) -> None:
    datadir = shadow.execute("SHOW data_directory").fetchone()[0]
    sizes = dict(prod.execute(
        "SELECT relname, pg_relation_size(oid) FROM pg_class "
        "WHERE relnamespace = 'app'::regnamespace AND relkind IN ('r','i')"
    ).fetchall())
    for name, size in sizes.items():
        path = shadow.execute("SELECT pg_relation_filepath(%s)", (f"app.{name}",)).fetchone()[0]
        blocks = size // BLOCK
        seg = 0
        while True:
            seg_blocks = min(SEGMENT_BLOCKS, blocks - seg * SEGMENT_BLOCKS)
            target = f"{datadir}/{path}" + (f".{seg}" if seg else "")
            subprocess.run(["docker", "exec", "-u", "postgres", container, "truncate", "-s",
                            str(max(seg_blocks, 0) * BLOCK), target], check=True)
            if blocks - (seg + 1) * SEGMENT_BLOCKS <= 0:
                break
            seg += 1


def signature(node: dict) -> tuple:
    keys = ("Node Type", "Join Type", "Relation Name", "Index Name", "Strategy", "Parent Relationship")
    return (tuple(node.get(k) for k in keys), tuple(signature(c) for c in node.get("Plans", [])))


def explain(conn: psycopg.Connection, sql: str) -> dict:
    return conn.execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchone()[0][0]["Plan"]


def compare(prod: psycopg.Connection, shadow: psycopg.Connection, label: str) -> int:
    same = 0
    print(f"\n=== {label} ===")
    print(f"{'#':>2}  {'plan':5}  {'prod rows':>10}  {'shadow rows':>11}  {'prod cost':>10}  {'shadow cost':>11}  top node")
    for i, q in enumerate(QUERIES, 1):
        p, s = explain(prod, q), explain(shadow, q)
        equal = signature(p) == signature(s)
        same += equal
        print(f"{i:>2}  {'SAME' if equal else 'DIFF':5}  {p['Plan Rows']:>10}  {s['Plan Rows']:>11}  "
              f"{p['Total Cost']:>10.0f}  {s['Total Cost']:>11.0f}  {p['Node Type']} | {s['Node Type']}")
    print(f"same plan: {same}/{len(QUERIES)}")
    return same


def main(prod_dsn: str, shadow_dsn: str, container: str) -> None:
    with psycopg.connect(prod_dsn, autocommit=True) as prod, psycopg.connect(shadow_dsn, autocommit=True) as shadow:
        shadow.execute("ALTER SYSTEM SET autovacuum = off")
        shadow.execute("SELECT pg_reload_conf()")
        shadow.execute((HERE / "schema.sql").read_text(encoding="utf-8"))
        problems = transfer_stats(prod, shadow)
        print("restore problems:", problems or "none")
        compare(prod, shadow, "Mode A: statistics only")
        extend_files(prod, shadow, container)
        compare(prod, shadow, "Mode B: statistics + files extended to production size")


if __name__ == "__main__":
    main(*sys.argv[1:4])
