# Benchmark sonuçları — StackSample (Kaggle) gerçek Stack Overflow soru ve cevapları

Tarih: 2026-12-19 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 50 sn · snapshot 0.1 sn · gölge kurulum 2.7 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| answers | 2,011,349 | 1,363 MB | 1,575 MB |
| questions | 1,264,981 | 1,244 MB | 1,442 MB |
| tags | 3,750,994 | 159 MB | 214 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q2 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q3 | ✅ | 1,264,981 | 1,264,981 | 9.0 | 140,553.44 |
| P1 | ✅ | 5 | 5 | 3.0 | 1.67 |
| P2 | ✅ | 1 | 1 | 1.0 | 1.00 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | çok indeksli tablo, HOT olmayan UPDATE | 29,160 | 29,575 | 1.01 | 29,575 | 1.01 | — | 1.48 / 1.71 / 0.86 / 1.57 | yellow | — |
| D2 | uzun metni yeniden yazan UPDATE (TOAST) | 15,675 | 17,038 | 1.09 | 17,040 | 1.09 | — | 0.85 / 0.99 / 0.49 / 0.44 | yellow | — |
| D3 | IS NULL, indeksli kolon | 13,200 | 13,744 | 1.04 | 13,744 | 1.04 | — | 0.69 / 0.80 / 0.40 / 0.32 | yellow | — |
| D4 | aralık + iki tabloya cascade | 4,148 | 4,926 | 1.19 | 4,981 | 1.20 | 22,439 / 35,200 | 1.37 / 1.57 / 0.78 / 0.07 | yellow | — |
| D5 | ILIKE '%…%' | 30,705 | 51,110 | 1.66 | 51,110 | 1.66 | — | 10.85 / 4.61 / 1.88 / 1.85 | yellow | — |
| D6 | çarpık eşitlik (MCV) | 124,155 | 120,907 | 1.03 | 120,907 | 1.03 | — | 7.11 / 7.20 / 3.55 / 0.47 | yellow | — |
| D7 | IN (alt sorgu), indeks aramaları | 5,941 | 5,752 | 1.03 | 5,752 | 1.03 | — | 1.35 / 0.55 / 0.22 / 0.25 | yellow | — |
| D8 | tarih aralığı, çok indeksli tablodan silme | 117,356 | 116,341 | 1.01 | 116,341 | 1.01 | — | 5.82 / 6.73 / 3.37 / 0.11 | yellow | — |
| D9 | uzun metni kısaltan UPDATE (TOAST) | 35,046 | 34,602 | 1.01 | 34,602 | 1.01 | — | 1.73 / 2.00 / 1.00 / 1.11 | yellow | — |
| D10 | iki koşul (null_frac + histogram) | 10,218 | 15,545 | 1.52 | 15,545 | 1.52 | — | 9.07 / 2.60 / 0.87 / 0.55 | yellow | CORRELATED_PREDICATES |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 10 | 1.04 | 1.54 | 1.66 | 100% | 100% |
| DML satır (canlı EXPLAIN) | 10 | 1.04 | 1.54 | 1.66 | 100% | 100% |
| Cascade satır | 1 | 1.57 | 1.57 | 1.57 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 5 | 1.00 | 84332.73 | 140553.44 | 80% | 80% |
| DML süre oranı | 10 | 5.62 | 21.84 | 53.23 | 30% | 60% |
| DDL süre oranı | 8 | 6.14 | 29.06 | 35.37 | 12% | 75% |
| DML süre oranı (kalibre) | 10 | 2.51 | 25.07 | 61.62 | 20% | 70% |
| DDL süre oranı (kalibre) | 8 | 5.06 | 31.16 | 75.81 | 12% | 75% |
| DML süre oranı (beklenen) | 10 | 1.42 | 12.53 | 30.81 | 70% | 80% |
| DDL süre oranı (beklenen) | 8 | 1.68 | 19.36 | 20.33 | 50% | 75% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: M8. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D1, D7, D9, M2, M3, M4, M8).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `CREATE INDEX questions_title_fts ON stacksample.questions USING gin (to_tsvector('english', title))` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 33.39 / 20.08 / 5.02 / 3.79 | red |
| M2 | `CREATE INDEX questions_body_fts ON stacksample.questions USING gin (to_tsvector('english', body))` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 425.70 / 246.03 / 61.51 / 78.73 | red |
| M3 | `CREATE INDEX tags_tag ON stacksample.tags (tag)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 6.79 / 3.50 / 0.87 / 1.76 | yellow |
| M4 | `ALTER TABLE stacksample.answers ALTER COLUMN score TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 39.38 / 22.23 / 5.56 / 7.44 | red |
| M5 | `ALTER TABLE stacksample.answers ADD CONSTRAINT score_range CHECK (score > -10000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 9.08 / 19.47 / 4.87 / 0.26 | yellow |
| M6 | `CLUSTER stacksample.questions USING questions_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 36.05 / 26.42 / 6.60 / 5.25 | red |
| M7 | `ALTER TABLE stacksample.questions ADD COLUMN note text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M8 | `ALTER TABLE stacksample.tags ADD CONSTRAINT tags_question_fk FOREIGN KEY (id) REFERENCES stacksample.questions` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 1.06 / 0.12 / 0.03 / 0.59 | yellow |
| M9 | `CREATE INDEX answers_parent_score ON stacksample.answers (parent_id, score)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 12.15 / 5.55 / 1.39 / 0.46 | red |
| M10 | `ALTER TABLE stacksample.questions ALTER COLUMN body TYPE varchar` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| gin | 30 MB/sn | 5 MB/sn | 2 |
| index_key | 74 MB/sn | 15 MB/sn | 2 |
| rewrite | 243 MB/sn | 40 MB/sn | 2 |
| scan | 2,788 MB/sn | 150 MB/sn | 2 |
| DML | 33,435 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 1390
index_key_mb_per_s = 40
gin_mb_per_s = 10
rewrite_mb_per_s = 120
dml_rows_per_s = 17000
```
