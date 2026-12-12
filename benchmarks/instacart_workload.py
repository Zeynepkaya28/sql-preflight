"""Benchmark workload on the real Instacart grocery data (Kaggle: psparks/instacart-market-basket-analysis).

The point of this dataset is size: order_products has about 34 million rows (1.4 GB), so
durations are seconds, not milliseconds, and the duration model is tested on a large table.
The data is real (a very skewed product popularity, correlated columns); the statements are
ours.
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "instacart"
TITLE = "Instacart (Kaggle) gerçek market sepeti verisi"
SCHEMA_FILE = "instacart_schema.sql"

DML = [
    Dml("D1", "DELETE FROM instacart.orders WHERE eval_set = 'test'",
        "MCV + cascade (bu siparişlerin satırı yok)", cascade="instacart.order_products"),
    Dml("D2", "UPDATE instacart.order_products SET reordered = false WHERE product_id = 24852",
        "çarpık eşitlik (en popüler ürün)"),
    Dml("D3", "UPDATE instacart.order_products SET reordered = false WHERE product_id = 4",
        "eşitlik, MCV dışı (n_distinct)"),
    Dml("D4", "DELETE FROM instacart.orders WHERE user_id = 1", "eşitlik + küçük cascade",
        cascade="instacart.order_products"),
    Dml("D5", "UPDATE instacart.orders SET days_since_prior_order = 0 WHERE days_since_prior_order IS NULL",
        "IS NULL (null_frac)"),
    Dml("D6", "UPDATE instacart.orders SET order_dow = order_dow "
              "WHERE order_number = 1 AND days_since_prior_order IS NULL",
        "tam ilişkili kolonlar (ilk sipariş ⇔ NULL)"),
    Dml("D7", "UPDATE instacart.order_products SET reordered = true WHERE add_to_cart_order > 30",
        "histogram kuyruğu"),
    Dml("D8", "DELETE FROM instacart.order_products WHERE order_id IN "
              "(SELECT order_id FROM instacart.orders WHERE order_hour_of_day = 3)", "IN (alt sorgu) / semi-join"),
    Dml("D9", "UPDATE instacart.products SET product_name = lower(product_name) WHERE product_name LIKE '%Organic%'",
        "LIKE '%…'"),
    Dml("D10", "UPDATE instacart.order_products op SET reordered = false FROM instacart.products p "
               "WHERE p.product_id = op.product_id AND p.department_id = 7", "join'li büyük UPDATE"),
    Dml("D11", "DELETE FROM instacart.orders WHERE order_id BETWEEN 1 AND 20000",
        "birincil anahtar aralığı + cascade", cascade="instacart.order_products"),
    Dml("D12", "UPDATE instacart.orders SET eval_set = 'x' WHERE order_dow = 0 AND order_hour_of_day BETWEEN 9 AND 11",
        "iki bağımsız koşul"),
]

DDL = [
    Ddl("M1", "ALTER TABLE instacart.order_products ADD COLUMN note text", "metadata", "instacart.order_products"),
    Ddl("M2", "ALTER TABLE instacart.orders ALTER COLUMN days_since_prior_order TYPE numeric(4,1)", "rewrite",
        "instacart.orders"),
    Ddl("M3", "CREATE INDEX order_products_product ON instacart.order_products (product_id)", "index_build",
        "instacart.order_products"),
    Ddl("M4", "ALTER TABLE instacart.order_products ADD CONSTRAINT order_products_product_fk "
              "FOREIGN KEY (product_id) REFERENCES instacart.products", "scan", "instacart.order_products"),
    Ddl("M5", "ALTER TABLE instacart.orders ALTER COLUMN eval_set SET NOT NULL", "scan", "instacart.orders"),
    Ddl("M6", "ALTER TABLE instacart.order_products ALTER COLUMN add_to_cart_order TYPE bigint", "rewrite",
        "instacart.order_products"),
    Ddl("M7", "ALTER TABLE instacart.orders ADD CONSTRAINT hour_range CHECK (order_hour_of_day BETWEEN 0 AND 23)",
        "scan", "instacart.orders"),
    Ddl("M8", "ALTER TABLE instacart.order_products ADD CONSTRAINT cart_pos CHECK (add_to_cart_order > 0) NOT VALID",
        "metadata", "instacart.order_products"),
    Ddl("M9", "CREATE INDEX orders_user ON instacart.orders (user_id)", "index_build", "instacart.orders"),
    Ddl("M10", "ALTER TABLE instacart.orders ADD COLUMN created_at timestamptz DEFAULT now()", "metadata",
        "instacart.orders"),
    Ddl("M11", "CLUSTER instacart.orders USING orders_pkey", "rewrite", "instacart.orders"),
    Ddl("M12", "ALTER TABLE instacart.order_products ADD COLUMN qty int NOT NULL DEFAULT 1", "metadata",
        "instacart.order_products"),
]

QUERIES = [
    Query("Q1", "SELECT p.product_name, count(*) FROM instacart.order_products op "
                "JOIN instacart.products p USING (product_id) GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q2", "SELECT d.department, avg(op.reordered::int) FROM instacart.order_products op "
                "JOIN instacart.products p USING (product_id) JOIN instacart.departments d USING (department_id) "
                "GROUP BY 1 ORDER BY 2 DESC"),
    Query("Q3", "SELECT order_hour_of_day, count(*) FROM instacart.orders WHERE order_dow = 0 GROUP BY 1 ORDER BY 1"),
    Query("Q4", "SELECT o.order_number, count(*) FROM instacart.orders o "
                "JOIN instacart.order_products op USING (order_id) WHERE o.user_id = 1 GROUP BY 1 ORDER BY 1"),
    Query("P1", "SELECT * FROM instacart.order_products WHERE order_id = 2"),
    Query("P2", "SELECT * FROM instacart.orders WHERE order_id = 2539329"),
]

# (table, CSV file) in load order; both order_products files go into one table.
FILES = [
    ("aisles", "aisles.csv"),
    ("departments", "departments.csv"),
    ("products", "products.csv"),
    ("orders", "orders.csv"),
    ("order_products", "order_products__prior.csv"),
    ("order_products", "order_products__train.csv"),
]

# Keys after the bulk load (a row-by-row FK check during COPY would take far longer).
AFTER_LOAD = """
ALTER TABLE instacart.orders ADD PRIMARY KEY (order_id);
ALTER TABLE instacart.order_products ADD PRIMARY KEY (order_id, product_id);
ALTER TABLE instacart.order_products ADD FOREIGN KEY (order_id) REFERENCES instacart.orders ON DELETE CASCADE;
"""
