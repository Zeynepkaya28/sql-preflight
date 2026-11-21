-- Test schema loaded into a disposable PostgreSQL 18 container.
CREATE SCHEMA shop;

CREATE TABLE shop.users (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email      text NOT NULL,
    status     text NOT NULL DEFAULT 'active',
    created_at timestamptz DEFAULT now(),
    email_len  int GENERATED ALWAYS AS (length(email)) STORED
);
CREATE UNIQUE INDEX users_email_lower ON shop.users (lower(email));

CREATE TABLE shop.orders (
    id         bigserial PRIMARY KEY,
    user_id    bigint NOT NULL REFERENCES shop.users (id) ON DELETE CASCADE,
    total      numeric(12, 2),
    status     text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX orders_user_id ON shop.orders (user_id);
CREATE INDEX orders_open ON shop.orders (created_at) WHERE status = 'open';

CREATE TABLE shop.order_items (
    order_id bigint REFERENCES shop.orders (id) ON DELETE CASCADE,
    sku      text,
    qty      int CHECK (qty > 0)
);

CREATE TABLE shop.audit_log (id bigserial, tbl text, op text, at timestamptz DEFAULT now());

CREATE FUNCTION shop.audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO shop.audit_log (tbl, op) VALUES (TG_TABLE_NAME, TG_OP);
    RETURN NULL;
END $$;
CREATE TRIGGER orders_audit AFTER INSERT OR UPDATE OR DELETE ON shop.orders
    FOR EACH ROW EXECUTE FUNCTION shop.audit();

CREATE FUNCTION shop.dyn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('DELETE FROM %I.%I WHERE false', TG_TABLE_SCHEMA, 'audit_log');
    RETURN NEW;
END $$;
CREATE TRIGGER users_dyn BEFORE UPDATE ON shop.users
    FOR EACH ROW EXECUTE FUNCTION shop.dyn();

-- PostgreSQL 18: foreign keys can be NOT ENFORCED (no cascade, no checks).
CREATE TABLE shop.notes (
    id      int,
    user_id bigint,
    CONSTRAINT notes_user_fk FOREIGN KEY (user_id) REFERENCES shop.users (id) NOT ENFORCED
);

CREATE TABLE shop.never_analyzed (id int);

-- NO ACTION FK: deleting a referenced order fails; no index on order_id.
CREATE TABLE shop.shipments (id int, order_id bigint REFERENCES shop.orders (id));

-- Column-specific, conditional trigger that can abort the statement.
CREATE FUNCTION shop.reject_negative() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'negative total %', NEW.total;
END $$;
CREATE TRIGGER orders_total_check BEFORE UPDATE OF total ON shop.orders
    FOR EACH ROW WHEN (NEW.total < 0) EXECUTE FUNCTION shop.reject_negative();

CREATE STATISTICS shop.orders_stat (dependencies) ON user_id, status FROM shop.orders;

INSERT INTO shop.users (email, status)
SELECT 'user' || g || '@example.com', CASE WHEN g % 10 = 0 THEN 'passive' ELSE 'active' END
FROM generate_series(1, 1000) g;

INSERT INTO shop.orders (user_id, total, status)
SELECT (g % 1000) + 1, g * 1.5, CASE WHEN g % 4 = 0 THEN 'open' ELSE 'closed' END
FROM generate_series(1, 5000) g;

INSERT INTO shop.order_items (order_id, sku, qty)
SELECT (g % 5000) + 1, 'SKU-' || (g % 50), (g % 5) + 1
FROM generate_series(1, 10000) g;

INSERT INTO shop.shipments (id, order_id) SELECT g, g FROM generate_series(1, 100) g;

-- ON DELETE SET NULL (rollback must restore the FK values)
CREATE TABLE shop.reviews (
    id      int PRIMARY KEY,
    user_id bigint REFERENCES shop.users (id) ON DELETE SET NULL,
    stars   int
);
INSERT INTO shop.reviews SELECT g, (g % 1000) + 1, g % 5 + 1 FROM generate_series(1, 300) g;

-- Partitioned table (partition lock tests)
CREATE TABLE shop.meas (id int, ts date) PARTITION BY RANGE (ts);
CREATE TABLE shop.meas_2025 PARTITION OF shop.meas FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE shop.meas_2026 (id int, ts date);

-- ANALYZE runs from conftest.py in a separate transaction, after the insert
-- statistics have been flushed, so n_mod_since_analyze starts at 0.

-- A login role without privileges on shop.orders: pg_stats hides its rows.
CREATE ROLE preflight_ro LOGIN PASSWORD 'preflight_ro';
GRANT USAGE ON SCHEMA shop TO preflight_ro;
GRANT SELECT ON shop.users TO preflight_ro;
