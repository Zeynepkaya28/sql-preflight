"""Benchmark workload on the real Olist e-commerce data (Kaggle: olistbr/brazilian-ecommerce).

The data is real (skew, correlated columns, NULLs and free text come with it); the
statements are ours: the kind of migrations and data fixes a team running this shop
would write. ``cascade`` lists every table whose rows an ON DELETE CASCADE removes, so
the measured total matches what the tool predicts (it sums all levels).
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "olist"
TITLE = "Olist (Kaggle) gerçek e-ticaret verisi"
SCHEMA_FILE = "olist_schema.sql"
AFTER_LOAD = None
_ORDER_CHILDREN = ("olist.order_items", "olist.order_payments", "olist.order_reviews")

DML = [
    Dml("D1", "UPDATE olist.orders SET order_status = 'archived' WHERE order_purchase_timestamp < '2017-06-01'",
        "tarih aralığı (histogram)"),
    Dml("D2", "DELETE FROM olist.orders WHERE order_status = 'canceled'", "MCV + üç tabloya cascade",
        cascade=_ORDER_CHILDREN),
    Dml("D3", "UPDATE olist.order_items SET freight_value = freight_value * 1.1 "
              "WHERE seller_id = '6560211a19b47992c3666cc44a7e94c0'", "çarpık eşitlik (en çok satan satıcı)"),
    Dml("D4", "UPDATE olist.customers SET customer_city = upper(customer_city) WHERE customer_state = 'SP'",
        "büyük MCV (%42)"),
    Dml("D5", "DELETE FROM olist.order_reviews WHERE review_score = 1 AND review_comment_message IS NULL",
        "MCV + NULL oranı"),
    Dml("D6", "UPDATE olist.products SET product_category_name = 'outros' WHERE product_category_name IS NULL",
        "IS NULL (null_frac)"),
    Dml("D7", "UPDATE olist.orders SET order_status = 'late' "
              "WHERE order_delivered_customer_date > order_estimated_delivery_date",
        "iki kolon karşılaştırması (varsayılan seçicilik)"),
    Dml("D8", "DELETE FROM olist.geolocation WHERE geolocation_state = 'SP' AND geolocation_city = 'sao paulo'",
        "ilişkili kolonlar (şehir → eyalet)"),
    Dml("D9", "UPDATE olist.order_payments SET payment_value = 0 "
              "WHERE payment_type = 'voucher' AND payment_installments = 1", "ilişkili kolonlar (tip → taksit)"),
    Dml("D10", "DELETE FROM olist.customers WHERE customer_id IN "
               "(SELECT customer_id FROM olist.orders WHERE order_status = 'unavailable')",
        "IN (alt sorgu) + iki seviyeli cascade", cascade=("olist.orders", *_ORDER_CHILDREN)),
    Dml("D11", "UPDATE olist.order_reviews SET review_comment_title = NULL "
               "WHERE review_comment_message LIKE '%entrega%'", "LIKE '%…' serbest metinde"),
    Dml("D12", "UPDATE olist.order_items oi SET price = price * 0.9 FROM olist.products p "
               "WHERE p.product_id = oi.product_id AND p.product_category_name = 'cama_mesa_banho'",
        "join'li UPDATE"),
    Dml("D13", "DELETE FROM olist.orders WHERE order_id = 'e481f51cbdc54678b7cc49136f2d6af7'",
        "birincil anahtar + küçük cascade", cascade=_ORDER_CHILDREN),
    Dml("D14", "UPDATE olist.order_items SET price = round(price) WHERE price > 1000", "histogram kuyruğu"),
]

DDL = [
    Ddl("M1", "ALTER TABLE olist.orders ADD COLUMN channel text DEFAULT 'web'", "metadata", "olist.orders"),
    Ddl("M2", "ALTER TABLE olist.order_items ADD COLUMN id uuid DEFAULT gen_random_uuid()", "rewrite",
        "olist.order_items"),
    Ddl("M3", "ALTER TABLE olist.order_items ALTER COLUMN price TYPE numeric(12,2)", "metadata", "olist.order_items"),
    Ddl("M4", "ALTER TABLE olist.order_payments ALTER COLUMN payment_installments TYPE bigint", "rewrite",
        "olist.order_payments"),
    Ddl("M5", "CREATE INDEX geolocation_zip ON olist.geolocation (geolocation_zip_code_prefix)", "index_build",
        "olist.geolocation"),
    Ddl("M6", "ALTER TABLE olist.products ADD CONSTRAINT weight_pos CHECK (product_weight_g >= 0)", "scan",
        "olist.products"),
    Ddl("M7", "ALTER TABLE olist.customers ALTER COLUMN customer_city SET NOT NULL", "scan", "olist.customers"),
    Ddl("M8", "ALTER TABLE olist.order_items ADD CONSTRAINT order_items_product_fk FOREIGN KEY (product_id) "
              "REFERENCES olist.products", "scan", "olist.order_items"),
    Ddl("M9", "ALTER TABLE olist.order_reviews ADD CONSTRAINT score_range CHECK (review_score BETWEEN 1 AND 5) "
              "NOT VALID", "metadata", "olist.order_reviews"),
    Ddl("M10", "ALTER TABLE olist.customers ALTER COLUMN customer_city TYPE varchar(128)", "metadata",
        "olist.customers"),
    Ddl("M11", "ALTER TABLE olist.order_reviews ADD CONSTRAINT score_nn NOT NULL review_score NOT VALID", "metadata",
        "olist.order_reviews"),
    Ddl("M12", "CLUSTER olist.order_payments USING order_payments_pkey", "rewrite", "olist.order_payments"),
    Ddl("M13", "ALTER TABLE olist.geolocation ALTER COLUMN geolocation_city TYPE text", "metadata",
        "olist.geolocation"),
    Ddl("M14", "CREATE INDEX order_items_seller ON olist.order_items (seller_id)", "index_build",
        "olist.order_items"),
]

QUERIES = [
    Query("Q1", "SELECT p.product_category_name, sum(oi.price), count(*) FROM olist.order_items oi "
                "JOIN olist.products p USING (product_id) GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q2", "SELECT c.customer_state, count(*) FROM olist.orders o JOIN olist.customers c USING (customer_id) "
                "WHERE o.order_delivered_customer_date > o.order_estimated_delivery_date GROUP BY 1 ORDER BY 2 DESC"),
    Query("Q3", "SELECT oi.seller_id, avg(r.review_score), count(*) FROM olist.order_items oi "
                "JOIN olist.order_reviews r USING (order_id) GROUP BY 1 HAVING count(*) > 100 ORDER BY 2 LIMIT 20"),
    Query("Q4", "SELECT pay.payment_type, sum(pay.payment_value) FROM olist.orders o "
                "JOIN olist.order_payments pay USING (order_id) WHERE o.order_purchase_timestamp >= '2018-01-01' "
                "GROUP BY 1"),
    Query("Q5", "SELECT c.customer_city, count(*) FROM olist.customers c JOIN olist.orders o USING (customer_id) "
                "WHERE c.customer_state = 'RJ' AND o.order_status = 'delivered' GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("P1", "SELECT * FROM olist.orders WHERE order_id = 'e481f51cbdc54678b7cc49136f2d6af7'"),
    Query("P2", "SELECT * FROM olist.geolocation WHERE geolocation_zip_code_prefix = 1310"),
]

# (table, CSV file) in load order: parents before children.
FILES = [
    ("category_translation", "product_category_name_translation.csv"),
    ("customers", "olist_customers_dataset.csv"),
    ("geolocation", "olist_geolocation_dataset.csv"),
    ("sellers", "olist_sellers_dataset.csv"),
    ("products", "olist_products_dataset.csv"),
    ("orders", "olist_orders_dataset.csv"),
    ("order_items", "olist_order_items_dataset.csv"),
    ("order_payments", "olist_order_payments_dataset.csv"),
    ("order_reviews", "olist_order_reviews_dataset.csv"),
]
