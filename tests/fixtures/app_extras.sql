-- Objects that the shadow database must be able to rebuild from a snapshot.
-- Loaded after prototypes/schema.sql + prototypes/data.sql.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE DOMAIN app.positive_amount AS numeric(12, 2) CHECK (VALUE > 0);
CREATE TYPE app.address AS (city text, zip text);
CREATE SEQUENCE app.invoice_no_seq START 1000 INCREMENT 5;

CREATE FUNCTION app.normalize_country(c text) RETURNS text
    LANGUAGE sql IMMUTABLE AS $$ SELECT upper(trim(c)) $$;

CREATE TABLE app.invoices (
    id          bigserial PRIMARY KEY,
    no          bigint NOT NULL DEFAULT nextval('app.invoice_no_seq'),
    order_id    bigint NOT NULL REFERENCES app.orders (id),
    total       app.positive_amount,
    billing     app.address,
    code        text COLLATE "C",
    code_upper  text GENERATED ALWAYS AS (upper(code)) STORED,
    issued_at   timestamptz NOT NULL DEFAULT now()
) WITH (fillfactor = 80);
CREATE UNIQUE INDEX invoices_no ON app.invoices (no);

CREATE TABLE app.audit (
    id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    note text
);

CREATE TABLE app.events (id bigint, at date NOT NULL, kind text) PARTITION BY RANGE (at);
CREATE TABLE app.events_2025 PARTITION OF app.events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE app.events_2026 PARTITION OF app.events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
ALTER TABLE app.events ADD PRIMARY KEY (id, at);
CREATE INDEX events_kind ON app.events (kind);

CREATE INDEX customers_country_norm ON app.customers (app.normalize_country(country));
CREATE INDEX customers_country_trgm ON app.customers USING gin (country gin_trgm_ops);

CREATE VIEW app.v_open_orders AS
    SELECT o.id, o.created_at, c.country FROM app.orders o JOIN app.customers c ON c.id = o.customer_id
    WHERE o.status = 'open';
CREATE MATERIALIZED VIEW app.mv_country_totals AS
    SELECT c.country, sum(o.amount) AS total FROM app.orders o JOIN app.customers c ON c.id = o.customer_id
    GROUP BY c.country;
CREATE UNIQUE INDEX mv_country_totals_country ON app.mv_country_totals (country);

INSERT INTO app.invoices (order_id, total, code)
SELECT g, (g % 500) + 1, 'inv-' || g FROM generate_series(1, 20000) g;
INSERT INTO app.events SELECT g, '2025-01-01'::date + (g % 600), 'k' || (g % 20) FROM generate_series(1, 50000) g;
