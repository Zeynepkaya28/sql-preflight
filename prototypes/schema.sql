-- Prototype schema: skewed data so that the planner has real choices to make.
CREATE SCHEMA app;
CREATE TYPE app.order_status AS ENUM ('open', 'paid', 'shipped', 'cancelled');
CREATE TABLE app.customers (
    id         bigint PRIMARY KEY,
    country    text NOT NULL,
    tier       int NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE app.orders (
    id          bigint PRIMARY KEY,
    customer_id bigint NOT NULL REFERENCES app.customers (id),
    status      app.order_status NOT NULL,
    amount      numeric(12, 2) NOT NULL,
    tags        text[],
    created_at  timestamptz NOT NULL
);
CREATE INDEX orders_customer ON app.orders (customer_id);
CREATE INDEX orders_created ON app.orders (created_at);
CREATE INDEX orders_open ON app.orders (created_at) WHERE status = 'open';
CREATE INDEX customers_country_lower ON app.customers (lower(country));
