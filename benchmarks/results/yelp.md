# Benchmark sonuçları — Yelp Open Dataset (Kaggle) gerçek veri

Tarih: 2026-12-21 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 111 sn · snapshot 0.1 sn · gölge kurulum 4.0 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| review | 6,976,012 | 4,473 MB | 5,315 MB |
| users | 1,988,090 | 295 MB | 372 MB |
| tip | 908,915 | 146 MB | 176 MB |
| checkin | 131,930 | 74 MB | 154 MB |
| business | 150,346 | 104 MB | 111 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q2 | ✅ | 11,007 | 11,007 | 89,940.0 | 8.17 |
| Q3 | ✅ | 4 | 4 | 1,208.0 | 302.00 |
| Q4 | ✅ | 3,347 | 3,347 | 14,567.0 | 4.35 |
| P1 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P2 | ✅ | 20 | 20 | 20.0 | 1.00 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | bağımlı kolonlar (şehir ve eyalet) alt sorguda | 967,517 | 155,300 | 6.23 | 155,300 | 6.23 | — | 37.59 / 17.15 / 7.74 / 46.65 | yellow | CORRELATED_PREDICATES |
| D2 | bağımlı koşullar: tek yıldız ve LIKE | 89,940 | 11,007 | 8.17 | 11,007 | 8.17 | — | 30.37 / 4.32 / 1.32 / 23.17 | yellow | CORRELATED_PREDICATES, ESTIMATE_MAY_BE_LOW |
| D3 | bağımlı aralıklar: çok yorum ve çok takipçi | 1,208 | 4 | 302.00 | 4 | 302.00 | — | 1.97 / 0.22 / 0.06 / 0.34 | green | CORRELATED_PREDICATES |
| D4 | küçük tablo + büyük cascade | 7,715 | 7,347 | 1.05 | 7,347 | 1.05 | 391,762 / 483,734 | 20.65 / 35.46 / 17.71 / 11.71 | yellow | — |
| D5 | tarih aralığı, indeksli | 142,683 | 152,094 | 1.07 | 152,094 | 1.07 | — | 7.60 / 13.52 / 6.76 / 6.55 | yellow | — |
| D6 | TOAST'taki metni yeniden yazma | 404,880 | 431,332 | 1.07 | 431,332 | 1.07 | — | 51.39 / 41.68 / 20.00 / 19.08 | yellow | — |
| D7 | nadir değer | 10,539 | 10,240 | 1.03 | 10,240 | 1.03 | — | 1.49 / 1.02 / 0.48 / 0.16 | yellow | — |
| D8 | LIKE + eşitlik | 5,852 | 4,961 | 1.18 | 4,961 | 1.18 | — | 0.25 / 0.44 / 0.22 / 0.27 | green | CORRELATED_PREDICATES |
| D9 | bağımlı koşullar: elit ve eski üye | 19,329 | 5,472 | 3.53 | 5,472 | 3.53 | — | 2.24 / 0.70 / 0.30 / 1.21 | green | CORRELATED_PREDICATES |
| D10 | iki koşul (kontrol) | 2,412,577 | 2,462,688 | 1.02 | 2,462,688 | 1.02 | — | 152.95 / 222.23 / 110.28 / 82.39 | red | CORRELATED_PREDICATES |
| D11 | IN (alt sorgu), yoğun kullanıcılar | 16,646 | 554 | 30.05 | 554 | 30.05 | — | 2.00 / 0.27 / 0.08 / 0.31 | green | — |
| D12 | jsonb ? (istatistik yok) | 56,914 | 53,671 | 1.06 | 53,671 | 1.06 | — | 3.38 / 4.84 / 2.40 / 1.17 | yellow | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.12 | 27.86 | 302.00 | 58% | 83% |
| DML satır (canlı EXPLAIN) | 12 | 1.12 | 27.86 | 302.00 | 58% | 83% |
| Cascade satır | 1 | 1.23 | 1.23 | 1.23 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 6 | 2.68 | 155.09 | 302.00 | 50% | 83% |
| DML süre oranı | 12 | 1.86 | 6.28 | 9.35 | 58% | 100% |
| DDL süre oranı | 10 | 15.73 | 41.29 | 99.41 | 0% | 50% |
| DML süre oranı (kalibre) | 12 | 2.44 | 5.24 | 6.40 | 33% | 100% |
| DDL süre oranı (kalibre) | 10 | 3.85 | 16.74 | 53.06 | 20% | 80% |
| DML süre oranı (beklenen) | 12 | 2.54 | 6.21 | 17.49 | 42% | 92% |
| DDL süre oranı (beklenen) | 10 | 1.50 | 12.91 | 13.26 | 60% | 80% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D1, D2, D3, D9, D11, M3, M11. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D1, D2, D3, D8, D9, D11, M3, M5, M6, M7, M8, M11).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `CREATE INDEX review_stars ON yelp.review (stars)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 38.69 / 7.88 / 3.11 / 1.72 | red |
| M2 | `CREATE INDEX business_attributes ON yelp.business USING gin (attributes)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 22.89 / 12.22 / 3.05 / 0.23 | red |
| M3 | `CREATE INDEX tip_text_fts ON yelp.tip USING gin (to_tsvector('english', text))` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 23.16 / 0.99 / 0.25 / 3.17 | red |
| M4 | `ALTER TABLE yelp.review ALTER COLUMN useful TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 132.88 / 155.23 / 38.81 / 36.96 | red |
| M5 | `ALTER TABLE yelp.review ADD CONSTRAINT review_stars_range CHECK (stars BETWEEN 1 AND 5)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 29.82 / 3.40 / 0.85 / 0.86 | red |
| M6 | `ALTER TABLE yelp.review ALTER COLUMN date SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 29.82 / 3.29 / 0.82 / 0.88 | red |
| M7 | `CREATE INDEX review_business_date ON yelp.review (business_id, date)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 50.67 / 11.07 / 4.70 / 5.66 | red |
| M8 | `ALTER TABLE yelp.users ADD COLUMN veteran boolean GENERATED ALWAYS AS (yelping_since < '2010-01-01') STORED` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 9.31 / 9.89 / 2.47 / 2.93 | yellow |
| M9 | `CREATE INDEX review_text_md5 ON yelp.review (md5(text))` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 267.99 / 125.30 / 61.82 / 9.86 | red |
| M10 | `ALTER TABLE yelp.review ADD COLUMN lang text DEFAULT 'en'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M11 | `CREATE INDEX business_categories ON yelp.business (categories)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 1.42 / 0.35 / 0.15 / 0.36 | yellow |
| M12 | `ALTER TABLE yelp.review ALTER COLUMN text SET STORAGE EXTERNAL` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| index_key | 66 MB/sn | 15 MB/sn | 4 |
| gin | 258 MB/sn | 5 MB/sn | 2 |
| rewrite | 135 MB/sn | 40 MB/sn | 2 |
| scan | 5,144 MB/sn | 150 MB/sn | 2 |
| DML | 21,715 satır/sn | 20,000 satır/sn | 12 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 2570
index_key_mb_per_s = 30
gin_mb_per_s = 130
rewrite_mb_per_s = 70
dml_rows_per_s = 11000
```
