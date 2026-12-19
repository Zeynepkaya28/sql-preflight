"""Benchmark workload on StackSample, 10% of Stack Overflow's questions and answers (Kaggle: stackoverflow/stacksample).

The other datasets have narrow rows and B-tree indexes only. This one tests what they do not:

- long text: question and answer bodies are HTML, most of the table's bytes are in TOAST;
- GIN indexes: full-text search over titles and bodies;
- a table with many indexes: answers has five, and score is indexed, so an UPDATE of score cannot be HOT
  and changes every index.

The data is real; the statements are ours.
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "stacksample"
TITLE = "StackSample (Kaggle) gerçek Stack Overflow soru ve cevapları"
SCHEMA_FILE = "stacksample_schema.sql"

# The CSVs are Latin-1 and write missing values as NA.
COPY_OPTIONS = "FORMAT csv, HEADER true, ENCODING 'LATIN1', NULL 'NA'"

DML = [
    Dml("D1", "UPDATE stacksample.answers SET score = score + 1 WHERE score > 20",
        "çok indeksli tablo, HOT olmayan UPDATE"),
    Dml("D2", "UPDATE stacksample.answers SET body = body || ' ' WHERE parent_id < 200000",
        "uzun metni yeniden yazan UPDATE (TOAST)"),
    Dml("D3", "UPDATE stacksample.answers SET owner_user_id = 0 WHERE owner_user_id IS NULL",
        "IS NULL, indeksli kolon"),
    Dml("D4", "DELETE FROM stacksample.questions WHERE id < 300000", "aralık + iki tabloya cascade",
        cascade=("stacksample.answers", "stacksample.tags")),
    Dml("D5", "UPDATE stacksample.questions SET title = upper(title) WHERE title ILIKE '%python%'",
        "ILIKE '%…%'"),
    Dml("D6", "DELETE FROM stacksample.tags WHERE tag = 'javascript'", "çarpık eşitlik (MCV)"),
    Dml("D7", "UPDATE stacksample.questions SET score = score + 1 WHERE id IN "
              "(SELECT id FROM stacksample.tags WHERE tag = 'postgresql')", "IN (alt sorgu), indeks aramaları"),
    Dml("D8", "DELETE FROM stacksample.answers WHERE creation_date < '2010-01-01'",
        "tarih aralığı, çok indeksli tablodan silme"),
    Dml("D9", "UPDATE stacksample.answers SET body = left(body, 200) WHERE score < 0",
        "uzun metni kısaltan UPDATE (TOAST)"),
    Dml("D10", "UPDATE stacksample.questions SET closed_date = creation_date "
               "WHERE closed_date IS NULL AND score < -2", "iki koşul (null_frac + histogram)"),
]

DDL = [
    Ddl("M1", "CREATE INDEX questions_title_fts ON stacksample.questions USING gin (to_tsvector('english', title))",
        "index_build", "stacksample.questions"),
    Ddl("M2", "CREATE INDEX questions_body_fts ON stacksample.questions USING gin (to_tsvector('english', body))",
        "index_build", "stacksample.questions"),
    Ddl("M3", "CREATE INDEX tags_tag ON stacksample.tags (tag)", "index_build", "stacksample.tags"),
    Ddl("M4", "ALTER TABLE stacksample.answers ALTER COLUMN score TYPE bigint", "rewrite", "stacksample.answers"),
    Ddl("M5", "ALTER TABLE stacksample.answers ADD CONSTRAINT score_range CHECK (score > -10000)", "scan",
        "stacksample.answers"),
    Ddl("M6", "CLUSTER stacksample.questions USING questions_pkey", "rewrite", "stacksample.questions"),
    Ddl("M7", "ALTER TABLE stacksample.questions ADD COLUMN note text", "metadata", "stacksample.questions"),
    Ddl("M8", "ALTER TABLE stacksample.tags ADD CONSTRAINT tags_question_fk FOREIGN KEY (id) "
              "REFERENCES stacksample.questions", "scan", "stacksample.tags"),
    Ddl("M9", "CREATE INDEX answers_parent_score ON stacksample.answers (parent_id, score)", "index_build",
        "stacksample.answers"),
    Ddl("M10", "ALTER TABLE stacksample.questions ALTER COLUMN body TYPE varchar", "metadata",
        "stacksample.questions"),
]

QUERIES = [
    Query("Q1", "SELECT tag, count(*) FROM stacksample.tags GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q2", "SELECT q.id, count(a.id) FROM stacksample.questions q JOIN stacksample.answers a ON a.parent_id = q.id "
                "WHERE q.score > 100 GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q3", "SELECT date_trunc('year', creation_date), count(*) FROM stacksample.questions GROUP BY 1 ORDER BY 1"),
    Query("P1", "SELECT * FROM stacksample.answers WHERE parent_id = 80"),
    Query("P2", "SELECT * FROM stacksample.questions WHERE id = 80"),
]

FILES = [
    ("questions", "Questions.csv"),
    ("answers", "Answers.csv"),
    ("tags", "Tags.csv"),
]

# Keys and indexes after the bulk load. answers gets five indexes (the many-index case). Rows whose
# question is not in the sample, if any, are removed first so that the foreign keys hold.
AFTER_LOAD = """
ALTER TABLE stacksample.questions ADD PRIMARY KEY (id);
ALTER TABLE stacksample.answers ADD PRIMARY KEY (id);
DELETE FROM stacksample.answers a WHERE NOT EXISTS (SELECT FROM stacksample.questions q WHERE q.id = a.parent_id);
DELETE FROM stacksample.tags t WHERE NOT EXISTS (SELECT FROM stacksample.questions q WHERE q.id = t.id);
ALTER TABLE stacksample.answers ADD FOREIGN KEY (parent_id) REFERENCES stacksample.questions ON DELETE CASCADE;
ALTER TABLE stacksample.tags ADD FOREIGN KEY (id) REFERENCES stacksample.questions ON DELETE CASCADE;
CREATE INDEX answers_parent ON stacksample.answers (parent_id);
CREATE INDEX answers_owner ON stacksample.answers (owner_user_id);
CREATE INDEX answers_created ON stacksample.answers (creation_date);
CREATE INDEX answers_score ON stacksample.answers (score);
CREATE INDEX tags_id ON stacksample.tags (id);
"""
