-- Deterministic TPC-H-shaped data. {sf} is replaced by the scale factor.
-- Cardinalities follow TPC-H (customer 150k·SF, orders 1.5M·SF, lineitem ≈ 4 per order,
-- part 200k·SF, partsupp 4 per part, supplier 10k·SF); values are pseudo-random via
-- hashint4 (repeatable) and mostly uniform like dbgen, but they are NOT dbgen output.
SET search_path = tpch;
CREATE FUNCTION tpch.h(seed int, n int) RETURNS int LANGUAGE sql IMMUTABLE PARALLEL SAFE
    AS 'SELECT (hashint4(seed) & 2147483647) % n';

INSERT INTO region SELECT g, (ARRAY['AFRICA','AMERICA','ASIA','EUROPE','MIDDLE EAST'])[g + 1], 'r'
FROM generate_series(0, 4) g;
INSERT INTO nation SELECT g, (ARRAY['ALGERIA','ARGENTINA','BRAZIL','CANADA','EGYPT','ETHIOPIA','FRANCE','GERMANY','INDIA',
    'INDONESIA','IRAN','IRAQ','JAPAN','JORDAN','KENYA','MOROCCO','MOZAMBIQUE','PERU','CHINA','ROMANIA','SAUDI ARABIA',
    'VIETNAM','RUSSIA','UNITED KINGDOM','UNITED STATES'])[g + 1], g % 5, 'n'
FROM generate_series(0, 24) g;

INSERT INTO supplier SELECT g, 'Supplier#' || g, 'addr' || g, h(g, 25), lpad(g::text, 15, '0'),
    h(g * 7, 1099999)::numeric / 100 - 999.99, 'supplier comment ' || h(g * 11, 1000)
FROM generate_series(1, (10000 * {sf})::int) g;

INSERT INTO customer SELECT g, 'Customer#' || g, 'addr' || g, h(g, 25), lpad(g::text, 15, '0'),
    h(g * 3, 1099999)::numeric / 100 - 999.99,
    (ARRAY['AUTOMOBILE','BUILDING','FURNITURE','MACHINERY','HOUSEHOLD'])[h(g * 5, 5) + 1],
    'customer comment ' || h(g * 13, 10000)
FROM generate_series(1, (150000 * {sf})::int) g;

INSERT INTO part SELECT g, 'part ' || g, 'Manufacturer#' || (h(g, 5) + 1), 'Brand#' || (h(g, 5) + 1) || (h(g * 3, 5) + 1),
    (ARRAY['STANDARD','SMALL','MEDIUM','LARGE','ECONOMY','PROMO'])[h(g * 7, 6) + 1] || ' ' ||
    (ARRAY['ANODIZED','BURNISHED','PLATED','POLISHED','BRUSHED'])[h(g * 11, 5) + 1] || ' ' ||
    (ARRAY['TIN','NICKEL','BRASS','STEEL','COPPER'])[h(g * 13, 5) + 1],
    h(g * 17, 50) + 1, (ARRAY['SM CASE','LG BOX','MED BAG','JUMBO PKG','WRAP DRUM'])[h(g * 19, 5) + 1],
    (90000 + (g / 10) % 20001 + 100 * (g % 1000))::numeric / 100, 'pc' || h(g, 1000)
FROM generate_series(1, (200000 * {sf})::int) g;

INSERT INTO partsupp
SELECT p, ((p + s * ((10000 * {sf})::int / 4)) % (10000 * {sf})::int) + 1,
    h(p * 4 + s, 9999) + 1, (h(p * 4 + s + 1, 99901) + 100)::numeric / 100, 'ps comment ' || h(p + s, 1000)
FROM generate_series(1, (200000 * {sf})::int) p, generate_series(0, 3) s;

INSERT INTO orders SELECT g, h(g, (150000 * {sf})::int) + 1, 'O', 0,
    DATE '1992-01-01' + h(g * 7, 2405), (ARRAY['1-URGENT','2-HIGH','3-MEDIUM','4-NOT SPECIFIED','5-LOW'])[h(g * 3, 5) + 1],
    'Clerk#' || lpad((h(g * 5, (1000 * {sf})::int + 1) + 1)::text, 9, '0'), 0, 'order comment ' || h(g * 11, 100000)
FROM generate_series(1, (1500000 * {sf})::int) g;

INSERT INTO lineitem
SELECT o.o_orderkey, h(o.o_orderkey * 8 + n, (200000 * {sf})::int) + 1, h(o.o_orderkey * 8 + n + 1, (10000 * {sf})::int) + 1, n,
    h(o.o_orderkey * 8 + n + 2, 50) + 1, (h(o.o_orderkey * 8 + n + 3, 100000) + 90000)::numeric / 100,
    h(o.o_orderkey * 8 + n + 4, 11)::numeric / 100, h(o.o_orderkey * 8 + n + 5, 9)::numeric / 100,
    CASE WHEN o.o_orderdate + 60 < DATE '1995-06-17' THEN (ARRAY['R','A'])[h(o.o_orderkey + n, 2) + 1] ELSE 'N' END,
    CASE WHEN o.o_orderdate + 60 < DATE '1995-06-17' THEN 'F' ELSE 'O' END,
    o.o_orderdate + 1 + h(o.o_orderkey * 8 + n + 6, 121),
    o.o_orderdate + 30 + h(o.o_orderkey * 8 + n + 7, 61),
    o.o_orderdate + 1 + h(o.o_orderkey * 8 + n + 6, 121) + 1 + h(o.o_orderkey * 8 + n + 8, 30),
    (ARRAY['DELIVER IN PERSON','COLLECT COD','NONE','TAKE BACK RETURN'])[h(o.o_orderkey + n * 3, 4) + 1],
    (ARRAY['REG AIR','AIR','RAIL','SHIP','TRUCK','MAIL','FOB'])[h(o.o_orderkey + n * 5, 7) + 1],
    'li comment ' || h(o.o_orderkey * 8 + n + 9, 1000)
FROM orders o, generate_series(1, 7) n
WHERE n <= 1 + h(o.o_orderkey * 31, 7);

UPDATE orders o SET o_totalprice = t.total, o_orderstatus = t.status
FROM (SELECT l_orderkey, sum(l_extendedprice * (1 + l_tax) * (1 - l_discount)) AS total,
             CASE WHEN bool_and(l_linestatus = 'F') THEN 'F' WHEN bool_and(l_linestatus = 'O') THEN 'O' ELSE 'P' END AS status
      FROM lineitem GROUP BY l_orderkey) t
WHERE o.o_orderkey = t.l_orderkey;

ALTER TABLE partsupp ADD FOREIGN KEY (ps_partkey) REFERENCES part;
CREATE INDEX lineitem_shipdate ON lineitem (l_shipdate);
CREATE INDEX lineitem_partkey_supp ON lineitem (l_partkey, l_suppkey);
CREATE INDEX orders_orderdate ON orders (o_orderdate);
CREATE INDEX orders_custkey ON orders (o_custkey);
CREATE INDEX customer_nation ON customer (c_nationkey);
