-- StackSample: 10% of Stack Overflow Q&A (Kaggle: stackoverflow/stacksample) için şema.
-- Kolonlar CSV dosyalarındaki sırayı izler; veri bu depoda yoktur, kullanıcı indirir. Dosyalar Latin-1
-- kodlamalıdır ve boş değerler "NA" yazılıdır (stacksample_workload.COPY_OPTIONS).
-- Bu veri seti, diğerlerinde olmayan üç durumu dener: uzun metinler (soru ve cevap gövdeleri TOAST'ta),
-- GIN indeksler (tam metin arama) ve çok indeksli bir tablo (answers: 5 indeks; skor indeksli olduğundan
-- skoru değiştiren UPDATE HOT olamaz ve her indeksi günceller). Anahtarlar, FK'ler ve indeksler yüklemeden
-- sonra eklenir (stacksample_workload.AFTER_LOAD).
CREATE SCHEMA stacksample;
SET search_path = stacksample;

CREATE TABLE questions (id int NOT NULL, owner_user_id int, creation_date timestamptz NOT NULL,
                        closed_date timestamptz, score int NOT NULL, title text, body text);
CREATE TABLE answers (id int NOT NULL, owner_user_id int, creation_date timestamptz NOT NULL, parent_id int NOT NULL,
                      score int NOT NULL, body text);
CREATE TABLE tags (id int NOT NULL, tag text);
