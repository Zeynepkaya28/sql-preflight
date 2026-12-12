# Benchmark sonuçları — Olist (Kaggle) gerçek e-ticaret verisi

Tarih: 2026-12-12 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 6 sn · snapshot 0.2 sn · gölge kurulum 5.6 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| geolocation | 1,000,163 | 68 MB | 68 MB |
| orders | 99,441 | 14 MB | 29 MB |
| order_items | 112,650 | 18 MB | 25 MB |
| order_reviews | 99,224 | 14 MB | 22 MB |
| customers | 99,441 | 12 MB | 19 MB |
| order_payments | 103,886 | 9 MB | 17 MB |
| products | 32,951 | 3 MB | 6 MB |
| sellers | 3,095 | 0 MB | 1 MB |
| category_translation | 71 | 0 MB | 0 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q2 | ✅ | 27 | 27 | 27.0 | 1.00 |
| Q3 | ✅ | 20 | 20 | 20.0 | 1.00 |
| Q4 | ✅ | 5 | 5 | 5.0 | 1.00 |
| Q5 | ✅ | 10 | 10 | 10.0 | 1.00 |
| P1 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P2 | ✅ | 75 | 75 | 235.0 | 3.13 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | tarih aralığı (histogram) | 11,695 | 11,694 | 1.00 | 11,694 | 1.00 | — | 0.68 / 0.14 / 0.09 | yellow | — |
| D2 | MCV + üç tabloya cascade | 625 | 537 | 1.16 | 537 | 1.16 | 1,821 / 1,815 | 0.21 / 0.05 / 0.02 | green | — |
| D3 | çarpık eşitlik (en çok satan satıcı) | 2,033 | 2,028 | 1.00 | 2,028 | 1.00 | — | 0.22 / 0.05 / 0.02 | green | — |
| D4 | büyük MCV (%42) | 41,746 | 41,682 | 1.00 | 41,682 | 1.00 | — | 2.16 / 0.43 / 0.18 | yellow | — |
| D5 | MCV + NULL oranı | 2,679 | 6,809 | 2.54 | 6,809 | 2.54 | — | 0.43 / 0.09 / 0.01 | green | CORRELATED_PREDICATES |
| D6 | IS NULL (null_frac) | 610 | 612 | 1.00 | 612 | 1.00 | — | 0.05 / 0.01 / 0.01 | green | — |
| D7 | iki kolon karşılaştırması (varsayılan seçicilik) | 7,827 | 33,147 | 4.23 | 33,147 | 4.23 | — | 1.75 / 0.35 / 0.07 | yellow | COLUMN_COMPARISON_ESTIMATE |
| D8 | ilişkili kolonlar (şehir → eyalet) | 135,799 | 53,675 | 2.53 | 53,675 | 2.53 | — | 3.13 / 0.65 / 0.07 | yellow | CORRELATED_PREDICATES |
| D9 | ilişkili kolonlar (tip → taksit) | 5,775 | 2,974 | 1.94 | 2,974 | 1.94 | — | 0.21 / 0.05 / 0.03 | green | CORRELATED_PREDICATES |
| D10 | IN (alt sorgu) + iki seviyeli cascade | 609 | 620 | 1.02 | 620 | 1.02 | 2,722 / 1,862 | 0.34 / 0.08 / 0.03 | green | — |
| D11 | LIKE '%…' serbest metinde | 5,486 | 5,824 | 1.06 | 5,824 | 1.06 | — | 0.38 / 0.08 / 0.04 | green | — |
| D12 | join'li UPDATE | 11,115 | 10,379 | 1.07 | 10,379 | 1.07 | — | 0.66 / 0.14 / 0.06 | yellow | — |
| D13 | birincil anahtar + küçük cascade | 1 | 1 | 1.00 | 1 | 1.00 | 3 / 5 | 0.00 / 0.00 / 0.00 | green | — |
| D14 | histogram kuyruğu | 844 | 992 | 1.18 | 992 | 1.18 | — | 0.17 / 0.04 / 0.01 | green | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 14 | 1.07 | 2.54 | 4.23 | 79% | 100% |
| DML satır (canlı EXPLAIN) | 14 | 1.07 | 2.54 | 4.23 | 79% | 100% |
| Cascade satır | 3 | 1.46 | 1.63 | 1.67 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 7 | 1.00 | 1.85 | 3.13 | 86% | 100% |
| DML süre oranı | 14 | 12.08 | 38.72 | 57.16 | 7% | 21% |
| DDL süre oranı | 8 | 6.63 | 12.06 | 16.61 | 0% | 75% |
| DML süre oranı (kalibre) | 14 | 2.63 | 7.92 | 12.02 | 21% | 93% |
| DDL süre oranı (kalibre) | 8 | 2.92 | 5.96 | 7.76 | 25% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: yok.

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE olist.orders ADD COLUMN channel text DEFAULT 'web'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M2 | `ALTER TABLE olist.order_items ADD COLUMN id uuid DEFAULT gen_random_uuid()` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.61 / 0.49 / 0.18 | yellow |
| M3 | `ALTER TABLE olist.order_items ALTER COLUMN price TYPE numeric(12,2)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M4 | `ALTER TABLE olist.order_payments ALTER COLUMN payment_installments TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.43 / 0.36 / 0.11 | yellow |
| M5 | `CREATE INDEX geolocation_zip ON olist.geolocation (geolocation_zip_code_prefix)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 1.35 / 0.69 / 0.13 | yellow |
| M6 | `ALTER TABLE olist.products ADD CONSTRAINT weight_pos CHECK (product_weight_g >= 0)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.02 / 0.01 / 0.00 | yellow |
| M7 | `ALTER TABLE olist.customers ALTER COLUMN customer_city SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.08 / 0.04 / 0.00 | yellow |
| M8 | `ALTER TABLE olist.order_items ADD CONSTRAINT order_items_product_fk FOREIGN KEY (product_id) REFERENCES olist.products` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 0.12 / 0.02 / 0.02 | yellow |
| M9 | `ALTER TABLE olist.order_reviews ADD CONSTRAINT score_range CHECK (review_score BETWEEN 1 AND 5) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M10 | `ALTER TABLE olist.customers ALTER COLUMN customer_city TYPE varchar(128)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M11 | `ALTER TABLE olist.order_reviews ADD CONSTRAINT score_nn NOT NULL review_score NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M12 | `CLUSTER olist.order_payments USING order_payments_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.43 / 0.43 / 0.08 | yellow |
| M13 | `ALTER TABLE olist.geolocation ALTER COLUMN geolocation_city TYPE text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M14 | `CREATE INDEX order_items_seller ON olist.order_items (seller_id)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 0.36 / 0.13 / 0.05 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 149 MB/sn | 40 MB/sn | 3 |
| index_build | 425 MB/sn | 50 MB/sn | 2 |
| DML | 177,480 satır/sn | 20,000 satır/sn | 9 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
index_build_mb_per_s = 210
rewrite_mb_per_s = 70
dml_rows_per_s = 89000
```
