-- Instacart Market Basket (Kaggle: psparks/instacart-market-basket-analysis) için şema.
-- Kolonlar CSV dosyalarındaki sırayı izler; veri bu depoda yoktur, kullanıcı indirir.
-- order_products__prior ve __train aynı tabloya (order_products) yüklenir. Anahtarlar ve
-- FK'ler yüklemeden sonra eklenir (instacart_workload.AFTER_LOAD); order_products → orders
-- FK'si cascade tahminlerini ölçebilmek için ON DELETE CASCADE'dir. order_products.product_id
-- FK'si ve indeksi bilerek yok (iş yükünde M3 ve M4 ekliyor).
CREATE SCHEMA instacart;
SET search_path = instacart;

CREATE TABLE aisles (aisle_id int PRIMARY KEY, aisle text NOT NULL);
CREATE TABLE departments (department_id int PRIMARY KEY, department text NOT NULL);
CREATE TABLE products (product_id int PRIMARY KEY, product_name text NOT NULL,
                       aisle_id int NOT NULL REFERENCES aisles, department_id int NOT NULL REFERENCES departments);
CREATE TABLE orders (order_id int NOT NULL, user_id int NOT NULL, eval_set text, order_number int NOT NULL,
                     order_dow smallint NOT NULL, order_hour_of_day smallint NOT NULL,
                     days_since_prior_order real);
CREATE TABLE order_products (order_id int NOT NULL, product_id int NOT NULL, add_to_cart_order int NOT NULL,
                             reordered boolean NOT NULL);
