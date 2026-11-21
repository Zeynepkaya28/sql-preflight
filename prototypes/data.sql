INSERT INTO app.customers
SELECT g,
       CASE WHEN g % 100 < 70 THEN 'TR' WHEN g % 100 < 90 THEN 'DE' ELSE 'X' || (g % 37) END,
       g % 5,
       '2020-01-01'::timestamptz + (g || ' minutes')::interval
FROM generate_series(1, 50000) g;
INSERT INTO app.orders
SELECT g,
       1 + (hashint4(g) & 2147483647) % 50000,
       (CASE WHEN g % 1000 = 0 THEN 'open' WHEN g % 10 = 0 THEN 'cancelled'
             WHEN g % 3 = 0 THEN 'shipped' ELSE 'paid' END)::app.order_status,
       (g % 997) * 1.5,
       CASE WHEN g % 7 = 0 THEN ARRAY['gift', 'promo'] ELSE ARRAY['std'] END,
       '2023-01-01'::timestamptz + (g * 37 || ' seconds')::interval
FROM generate_series(1, 400000) g;
