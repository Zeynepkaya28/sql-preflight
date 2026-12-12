"""Benchmark workload on the TPC-H-shaped schema (olist_workload.py: real Olist data).

Each item is (id, sql, note). DML items with ``cascade`` also measure how many child
rows an ON DELETE CASCADE removes. ``expected`` for DDL is what PostgreSQL 18 is known
to do (from the phase 4 probes); the benchmark measures it again on this data.
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEMA = "tpch"


@dataclass(frozen=True)
class Dml:
    id: str
    sql: str
    note: str
    cascade: str | tuple[str, ...] | None = None   # table(s) whose cascaded deletions are counted


@dataclass(frozen=True)
class Ddl:
    id: str
    sql: str
    expected: str                # metadata | scan | index_build | rewrite
    table: str                   # table whose lock / files are measured


@dataclass(frozen=True)
class Query:
    id: str
    sql: str


DML = [
    Dml("D1", "UPDATE tpch.orders SET o_comment = 'x' WHERE o_orderdate BETWEEN '1995-01-01' AND '1995-01-31'",
        "tarih aralığı (histogram)"),
    Dml("D2", "DELETE FROM tpch.lineitem WHERE l_shipdate < '1992-03-01'", "aralığın ucu (histogram kenarı)"),
    Dml("D3", "UPDATE tpch.lineitem SET l_discount = l_discount + 0.01 WHERE l_shipmode = 'AIR' AND l_quantity > 45",
        "iki bağımsız koşul (MCV + histogram)"),
    Dml("D4", "DELETE FROM tpch.orders WHERE o_custkey = 4242", "eşitlik (n_distinct) + küçük cascade",
        cascade="tpch.lineitem"),
    Dml("D5", "DELETE FROM tpch.orders WHERE o_orderdate < '1992-02-01'", "aralık + büyük cascade",
        cascade="tpch.lineitem"),
    Dml("D6", "UPDATE tpch.customer c SET c_acctbal = 0 FROM tpch.nation n "
              "WHERE c.c_nationkey = n.n_nationkey AND n.n_name = 'GERMANY'", "join'li UPDATE"),
    Dml("D7", "UPDATE tpch.lineitem SET l_comment = 'late' "
              "WHERE l_receiptdate > l_commitdate AND l_shipdate > l_commitdate",
        "ilişkili kolonlar (planlayıcı bağımsızlık varsayar)"),
    Dml("D8", "DELETE FROM tpch.partsupp WHERE ps_availqty < 100", "aralık"),
    Dml("D9", "UPDATE tpch.part SET p_retailprice = p_retailprice * 1.1 WHERE p_type LIKE '%BRASS'",
        "LIKE '%…' (varsayılan seçicilik)"),
    Dml("D10", "UPDATE tpch.orders SET o_orderpriority = '1-URGENT' WHERE o_orderkey IN "
               "(SELECT l_orderkey FROM tpch.lineitem WHERE l_quantity = 50 AND l_discount = 0.10)",
        "IN (alt sorgu) / semi-join"),
    Dml("D11", "UPDATE tpch.customer SET c_mktsegment = 'X' WHERE c_mktsegment = 'BUILDING' AND c_acctbal > 9000",
        "MCV + histogram kuyruğu"),
    Dml("D12", "DELETE FROM tpch.lineitem WHERE l_orderkey = 7", "birincil anahtar öneki"),
]

DDL = [
    Ddl("M1", "ALTER TABLE tpch.orders ADD COLUMN o_note text DEFAULT 'x'", "metadata", "tpch.orders"),
    Ddl("M2", "ALTER TABLE tpch.orders ADD COLUMN o_uuid uuid DEFAULT gen_random_uuid()", "rewrite", "tpch.orders"),
    Ddl("M3", "ALTER TABLE tpch.lineitem ALTER COLUMN l_quantity TYPE numeric(16,2)", "metadata", "tpch.lineitem"),
    Ddl("M4", "ALTER TABLE tpch.orders ALTER COLUMN o_shippriority TYPE bigint", "rewrite", "tpch.orders"),
    Ddl("M5", "CREATE INDEX lineitem_receipt ON tpch.lineitem (l_receiptdate)", "index_build", "tpch.lineitem"),
    Ddl("M6", "ALTER TABLE tpch.customer ADD CONSTRAINT c_bal CHECK (c_acctbal > -10000)", "scan", "tpch.customer"),
    Ddl("M7", "ALTER TABLE tpch.orders ALTER COLUMN o_comment SET NOT NULL", "scan", "tpch.orders"),
    Ddl("M8", "ALTER TABLE tpch.lineitem ADD CONSTRAINT l_part_fk FOREIGN KEY (l_partkey) REFERENCES tpch.part",
        "scan", "tpch.lineitem"),
    Ddl("M9", "ALTER TABLE tpch.lineitem ADD CONSTRAINT l_disc CHECK (l_discount >= 0) NOT VALID", "metadata",
        "tpch.lineitem"),
    Ddl("M10", "ALTER TABLE tpch.customer ALTER COLUMN c_comment TYPE varchar(200)", "metadata", "tpch.customer"),
    Ddl("M11", "ALTER TABLE tpch.orders ADD CONSTRAINT o_cmt_nn NOT NULL o_comment NOT VALID", "metadata", "tpch.orders"),
    Ddl("M12", "CLUSTER tpch.part USING part_pkey", "rewrite", "tpch.part"),
    Ddl("M13", "ALTER TABLE tpch.lineitem ALTER COLUMN l_comment TYPE text", "metadata", "tpch.lineitem"),
]

QUERIES = [
    Query("Q1", "SELECT l_returnflag, l_linestatus, sum(l_quantity), sum(l_extendedprice), "
                "sum(l_extendedprice * (1 - l_discount)), avg(l_quantity), avg(l_discount), count(*) "
                "FROM tpch.lineitem WHERE l_shipdate <= DATE '1998-12-01' - INTERVAL '90 day' "
                "GROUP BY l_returnflag, l_linestatus ORDER BY l_returnflag, l_linestatus"),
    Query("Q3", "SELECT l_orderkey, sum(l_extendedprice * (1 - l_discount)) AS revenue, o_orderdate, o_shippriority "
                "FROM tpch.customer, tpch.orders, tpch.lineitem "
                "WHERE c_mktsegment = 'BUILDING' AND c_custkey = o_custkey AND l_orderkey = o_orderkey "
                "AND o_orderdate < DATE '1995-03-15' AND l_shipdate > DATE '1995-03-15' "
                "GROUP BY l_orderkey, o_orderdate, o_shippriority ORDER BY revenue DESC, o_orderdate LIMIT 10"),
    Query("Q5", "SELECT n_name, sum(l_extendedprice * (1 - l_discount)) AS revenue "
                "FROM tpch.customer, tpch.orders, tpch.lineitem, tpch.supplier, tpch.nation, tpch.region "
                "WHERE c_custkey = o_custkey AND l_orderkey = o_orderkey AND l_suppkey = s_suppkey "
                "AND c_nationkey = s_nationkey AND s_nationkey = n_nationkey AND n_regionkey = r_regionkey "
                "AND r_name = 'ASIA' AND o_orderdate >= DATE '1994-01-01' AND o_orderdate < DATE '1995-01-01' "
                "GROUP BY n_name ORDER BY revenue DESC"),
    Query("Q6", "SELECT sum(l_extendedprice * l_discount) FROM tpch.lineitem "
                "WHERE l_shipdate >= DATE '1994-01-01' AND l_shipdate < DATE '1995-01-01' "
                "AND l_discount BETWEEN 0.05 AND 0.07 AND l_quantity < 24"),
    Query("Q10", "SELECT c_custkey, c_name, sum(l_extendedprice * (1 - l_discount)) AS revenue, c_acctbal, n_name "
                 "FROM tpch.customer, tpch.orders, tpch.lineitem, tpch.nation "
                 "WHERE c_custkey = o_custkey AND l_orderkey = o_orderkey AND o_orderdate >= DATE '1993-10-01' "
                 "AND o_orderdate < DATE '1994-01-01' AND l_returnflag = 'R' AND c_nationkey = n_nationkey "
                 "GROUP BY c_custkey, c_name, c_acctbal, n_name ORDER BY revenue DESC LIMIT 20"),
    Query("Q12", "SELECT l_shipmode, count(*) FROM tpch.orders, tpch.lineitem "
                 "WHERE o_orderkey = l_orderkey AND l_shipmode IN ('MAIL', 'SHIP') AND l_commitdate < l_receiptdate "
                 "AND l_shipdate < l_commitdate AND l_receiptdate >= DATE '1994-01-01' "
                 "AND l_receiptdate < DATE '1995-01-01' GROUP BY l_shipmode ORDER BY l_shipmode"),
    Query("Q14", "SELECT 100.00 * sum(CASE WHEN p_type LIKE 'PROMO%' THEN l_extendedprice * (1 - l_discount) ELSE 0 END) "
                 "/ sum(l_extendedprice * (1 - l_discount)) FROM tpch.lineitem, tpch.part "
                 "WHERE l_partkey = p_partkey AND l_shipdate >= DATE '1995-09-01' AND l_shipdate < DATE '1995-10-01'"),
    Query("P1", "SELECT * FROM tpch.orders WHERE o_orderkey = 12345"),
    Query("P2", "SELECT * FROM tpch.lineitem WHERE l_partkey = 777 AND l_suppkey = 5"),
]
