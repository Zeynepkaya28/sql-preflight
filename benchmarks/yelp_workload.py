"""Benchmark workload on the Yelp Open Dataset (Kaggle: yelp-dataset/yelp-dataset): 7 million reviews.

What the other datasets do not have:

- long text: review bodies average ~600 bytes, so most of the table lives in TOAST. Rewrites, scans and
  updates that change the text move that data too;
- jsonb (business attributes and hours), where the planner has no statistics for ``?`` and ``->>``;
- conditions the planner cannot see as dependent: one-star reviews and the word "terrible", long-time users
  and many fans, a city and its state;
- a heavy-tailed key: a few businesses and users have thousands of reviews.

The JSON files are converted to CSV without a header before the load: ``users.friends`` (3 GB of ids) is
replaced by its count, NUL characters are dropped. The data is real; the statements are ours.
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "yelp"
TITLE = "Yelp Open Dataset (Kaggle) gerçek veri"
SCHEMA_FILE = "yelp_schema.sql"
COPY_OPTIONS = "FORMAT csv"

DML = [
    Dml("D1", "UPDATE yelp.review SET useful = useful + 1 WHERE business_id IN "
              "(SELECT business_id FROM yelp.business WHERE city = 'Philadelphia' AND state = 'PA')",
        "bağımlı kolonlar (şehir ve eyalet) alt sorguda"),
    Dml("D2", "DELETE FROM yelp.review WHERE stars = 1 AND text ILIKE '%terrible%'",
        "bağımlı koşullar: tek yıldız ve LIKE"),
    Dml("D3", "UPDATE yelp.users SET fans = 0 WHERE review_count > 1000 AND fans > 100",
        "bağımlı aralıklar: çok yorum ve çok takipçi"),
    Dml("D4", "DELETE FROM yelp.business WHERE state = 'NV'", "küçük tablo + büyük cascade",
        cascade=("yelp.review", "yelp.tip")),
    Dml("D5", "UPDATE yelp.review SET cool = 0 WHERE date < '2010-01-01'", "tarih aralığı, indeksli"),
    Dml("D6", "UPDATE yelp.review SET text = upper(text) WHERE business_id IN "
              "(SELECT business_id FROM yelp.business WHERE city = 'Tucson')", "TOAST'taki metni yeniden yazma"),
    Dml("D7", "DELETE FROM yelp.tip WHERE compliment_count > 0", "nadir değer"),
    Dml("D8", "UPDATE yelp.business SET is_open = 0 WHERE categories LIKE '%Restaurants%' AND city = 'Philadelphia'",
        "LIKE + eşitlik"),
    Dml("D9", "UPDATE yelp.users SET elite = '' WHERE elite <> '' AND yelping_since < '2010-01-01'",
        "bağımlı koşullar: elit ve eski üye"),
    Dml("D10", "UPDATE yelp.review SET funny = 0 WHERE stars = 5 AND cool = 0",
        "iki koşul (kontrol)"),
    Dml("D11", "DELETE FROM yelp.review WHERE user_id IN (SELECT user_id FROM yelp.users WHERE review_count > 3000)",
        "IN (alt sorgu), yoğun kullanıcılar"),
    Dml("D12", "UPDATE yelp.business SET is_open = 1 WHERE attributes ? 'WiFi'",
        "jsonb ? (istatistik yok)"),
]

DDL = [
    Ddl("M1", "CREATE INDEX review_stars ON yelp.review (stars)", "index_build", "yelp.review"),
    Ddl("M2", "CREATE INDEX business_attributes ON yelp.business USING gin (attributes)", "index_build",
        "yelp.business"),
    Ddl("M3", "CREATE INDEX tip_text_fts ON yelp.tip USING gin (to_tsvector('english', text))", "index_build",
        "yelp.tip"),
    Ddl("M4", "ALTER TABLE yelp.review ALTER COLUMN useful TYPE bigint", "rewrite", "yelp.review"),
    Ddl("M5", "ALTER TABLE yelp.review ADD CONSTRAINT review_stars_range CHECK (stars BETWEEN 1 AND 5)", "scan",
        "yelp.review"),
    Ddl("M6", "ALTER TABLE yelp.review ALTER COLUMN date SET NOT NULL", "scan", "yelp.review"),
    Ddl("M7", "CREATE INDEX review_business_date ON yelp.review (business_id, date)", "index_build", "yelp.review"),
    Ddl("M8", "ALTER TABLE yelp.users ADD COLUMN veteran boolean "
              "GENERATED ALWAYS AS (yelping_since < '2010-01-01') STORED", "rewrite", "yelp.users"),
    Ddl("M9", "CREATE INDEX review_text_md5 ON yelp.review (md5(text))", "index_build", "yelp.review"),
    Ddl("M10", "ALTER TABLE yelp.review ADD COLUMN lang text DEFAULT 'en'", "metadata", "yelp.review"),
    Ddl("M11", "CREATE INDEX business_categories ON yelp.business (categories)", "index_build", "yelp.business"),
    Ddl("M12", "ALTER TABLE yelp.review ALTER COLUMN text SET STORAGE EXTERNAL", "metadata", "yelp.review"),
]

QUERIES = [
    Query("Q1", "SELECT b.city, avg(r.stars) FROM yelp.review r JOIN yelp.business b USING (business_id) "
                "GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q2", "SELECT review_id FROM yelp.review WHERE stars = 1 AND text ILIKE '%terrible%'"),
    Query("Q3", "SELECT user_id FROM yelp.users WHERE review_count > 1000 AND fans > 100"),
    Query("Q4", "SELECT business_id FROM yelp.business WHERE city = 'Philadelphia' AND state = 'PA'"),
    Query("P1", "SELECT * FROM yelp.business WHERE business_id = 'XQfwVwDr-v0ZS3_CbbE5Xw'"),
    Query("P2", "SELECT * FROM yelp.review WHERE business_id = 'XQfwVwDr-v0ZS3_CbbE5Xw' ORDER BY date DESC LIMIT 20"),
]

FILES = [
    ("business", "business.csv"),
    ("users", "user.csv"),
    ("review", "review.csv"),
    ("tip", "tip.csv"),
    ("checkin", "checkin.csv"),
]

# Reviews and tips cascade from their business (D4). Some reviews name users the dataset does not have: no key
# to users.
AFTER_LOAD = """
ALTER TABLE yelp.business ADD PRIMARY KEY (business_id);
ALTER TABLE yelp.users ADD PRIMARY KEY (user_id);
ALTER TABLE yelp.review ADD PRIMARY KEY (review_id);
ALTER TABLE yelp.tip ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY;
ALTER TABLE yelp.review ADD FOREIGN KEY (business_id) REFERENCES yelp.business ON DELETE CASCADE;
ALTER TABLE yelp.tip ADD FOREIGN KEY (business_id) REFERENCES yelp.business ON DELETE CASCADE;
ALTER TABLE yelp.checkin ADD FOREIGN KEY (business_id) REFERENCES yelp.business ON DELETE CASCADE;
CREATE INDEX review_business ON yelp.review (business_id);
CREATE INDEX review_user ON yelp.review (user_id);
CREATE INDEX review_date ON yelp.review (date);
CREATE INDEX tip_business ON yelp.tip (business_id);
CREATE INDEX checkin_business ON yelp.checkin (business_id);
CREATE INDEX business_city ON yelp.business (city);
"""
