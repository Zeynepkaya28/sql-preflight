-- Olist Brazilian E-Commerce (Kaggle: olistbr/brazilian-ecommerce, CC BY-NC-SA 4.0) için şema.
-- Kolonlar CSV dosyalarındaki sırayı izler; veri bu depoda yoktur, kullanıcı indirir.
-- Sipariş alt tabloları cascade tahminlerini ölçebilmek için ON DELETE CASCADE'dir; Olist
-- bir uygulama şeması değil, bunu biz seçtik. order_items.product_id FK'si bilerek yok
-- (iş yükünde M8 ekliyor).
CREATE SCHEMA olist;
SET search_path = olist;

CREATE TABLE category_translation (product_category_name text PRIMARY KEY, product_category_name_english text);
CREATE TABLE customers (customer_id text PRIMARY KEY, customer_unique_id text NOT NULL,
                        customer_zip_code_prefix int, customer_city varchar(64), customer_state char(2));
CREATE TABLE geolocation (geolocation_zip_code_prefix int, geolocation_lat float8, geolocation_lng float8,
                          geolocation_city varchar(64), geolocation_state char(2));
CREATE TABLE sellers (seller_id text PRIMARY KEY, seller_zip_code_prefix int, seller_city varchar(64),
                      seller_state char(2));
CREATE TABLE products (product_id text PRIMARY KEY, product_category_name text, product_name_lenght int,
                       product_description_lenght int, product_photos_qty int, product_weight_g int,
                       product_length_cm int, product_height_cm int, product_width_cm int);
CREATE TABLE orders (order_id text PRIMARY KEY,
                     customer_id text NOT NULL REFERENCES customers ON DELETE CASCADE,
                     order_status text NOT NULL, order_purchase_timestamp timestamp NOT NULL,
                     order_approved_at timestamp, order_delivered_carrier_date timestamp,
                     order_delivered_customer_date timestamp, order_estimated_delivery_date timestamp);
CREATE INDEX orders_customer ON orders (customer_id);
CREATE TABLE order_items (order_id text NOT NULL REFERENCES orders ON DELETE CASCADE, order_item_id int NOT NULL,
                          product_id text NOT NULL, seller_id text NOT NULL REFERENCES sellers,
                          shipping_limit_date timestamp, price numeric(10,2), freight_value numeric(10,2),
                          PRIMARY KEY (order_id, order_item_id));
CREATE TABLE order_payments (order_id text NOT NULL REFERENCES orders ON DELETE CASCADE,
                             payment_sequential int NOT NULL, payment_type text, payment_installments int,
                             payment_value numeric(10,2), PRIMARY KEY (order_id, payment_sequential));
CREATE TABLE order_reviews (review_id text NOT NULL, order_id text NOT NULL REFERENCES orders ON DELETE CASCADE,
                            review_score smallint, review_comment_title text, review_comment_message text,
                            review_creation_date timestamp, review_answer_timestamp timestamp);
CREATE INDEX order_reviews_order ON order_reviews (order_id);
