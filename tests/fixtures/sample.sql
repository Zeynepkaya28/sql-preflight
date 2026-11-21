-- yorum
WITH old AS (DELETE FROM public.orders o WHERE o.created_at < now() - interval '1 year' RETURNING *)
INSERT INTO archive.orders SELECT * FROM old;

UPDATE accounts a SET balance = balance - 10 FROM users u
 WHERE a.user_id = u.id AND u.status = 'pasif' AND a.id IN (SELECT account_id FROM blocked);

DELETE FROM sessions;
SELECT * FROM t WHERE id = $1 FOR UPDATE SKIP LOCKED;
ALTER TABLE ONLY orders ADD COLUMN note text NOT NULL DEFAULT 'ğ', ALTER COLUMN total TYPE numeric(12,2) USING total::numeric,
  ADD CONSTRAINT fk_u FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE NOT VALID;
CREATE UNIQUE INDEX CONCURRENTLY idx_x ON orders (lower(email)) WHERE deleted_at IS NULL;
DROP TABLE IF EXISTS a, s.b CASCADE;
DROP INDEX idx_x;
LOCK TABLE orders IN SHARE MODE;
DO $$ BEGIN EXECUTE 'drop table x'; END $$;
SELECT my_schema.recalc(id) FROM orders;
