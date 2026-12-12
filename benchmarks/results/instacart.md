# Benchmark sonuçları — Instacart (Kaggle) gerçek market sepeti verisi

Tarih: 2026-12-12 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 26 sn · snapshot 0.1 sn · gölge kurulum 2.5 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| order_products | 33,821,664 | 1,428 MB | 2,153 MB |
| orders | 3,421,083 | 196 MB | 269 MB |
| products | 49,688 | 4 MB | 5 MB |
| aisles | 134 | 0 MB | 0 MB |
| departments | 21 | 0 MB | 0 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q2 | ✅ | 21 | 21 | 21.0 | 1.00 |
| Q3 | ✅ | 24 | 24 | 24.0 | 1.00 |
| Q4 | ✅ | 27 | 27 | 11.0 | 2.45 |
| P1 | ✅ | 83 | 83 | 9.0 | 9.22 |
| P2 | ✅ | 1 | 1 | 1.0 | 1.00 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | MCV + cascade (bu siparişlerin satırı yok) | 75,000 | 71,957 | 1.04 | 71,957 | 1.04 | 711,385 / 0 | 40.47 / 8.17 / 1.05 | yellow | — |
| D2 | çarpık eşitlik (en popüler ürün) | 491,291 | 488,159 | 1.01 | 488,159 | 1.01 | — | 33.93 / 6.74 / 6.72 | yellow | — |
| D3 | eşitlik, MCV dışı (n_distinct) | 351 | 2,476 | 7.05 | 2,476 | 7.05 | — | 9.65 / 1.83 / 0.66 | green | — |
| D4 | eşitlik + küçük cascade | 11 | 31 | 2.82 | 31 | 2.82 | 306 / 70 | 1.32 / 0.25 / 0.22 | green | — |
| D5 | IS NULL (null_frac) | 206,209 | 209,370 | 1.02 | 209,370 | 1.02 | — | 11.77 / 2.36 / 1.09 | yellow | — |
| D6 | tam ilişkili kolonlar (ilk sipariş ⇔ NULL) | 206,209 | 12,813 | 16.09 | 12,813 | 16.09 | — | 1.94 / 0.38 / 0.78 | yellow | CORRELATED_PREDICATES |
| D7 | histogram kuyruğu | 483,892 | 435,132 | 1.11 | 435,132 | 1.11 | — | 31.28 / 6.20 / 2.92 | yellow | — |
| D8 | IN (alt sorgu) / semi-join | 53,759 | 62,007 | 1.15 | 62,007 | 1.15 | — | 4.40 / 0.87 / 0.29 | yellow | — |
| D9 | LIKE '%…' | 5,035 | 5,521 | 1.10 | 5,521 | 1.10 | — | 0.30 / 0.06 / 0.02 | green | — |
| D10 | join'li büyük UPDATE | 2,804,175 | 2,942,583 | 1.05 | 2,942,583 | 1.05 | — | 156.68 / 31.55 / 11.20 | red | — |
| D11 | birincil anahtar aralığı + cascade | 20,000 | 19,164 | 1.04 | 19,521 | 1.02 | 189,460 / 198,113 | 10.43 / 2.15 / 0.39 | yellow | — |
| D12 | iki bağımsız koşul | 140,298 | 147,428 | 1.05 | 147,428 | 1.05 | — | 8.67 / 1.74 / 1.02 | yellow | CORRELATED_PREDICATES |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.07 | 6.63 | 16.09 | 75% | 92% |
| DML satır (canlı EXPLAIN) | 12 | 1.07 | 6.63 | 16.09 | 75% | 92% |
| Cascade satır | 3 | 4.38 | 569108.49 | 711384.52 | 33% | 67% |
| Planlayıcı (EXPLAIN ANALYZE) | 6 | 1.00 | 5.84 | 9.22 | 67% | 100% |
| DML süre oranı | 12 | 11.77 | 25.55 | 38.54 | 0% | 33% |
| DDL süre oranı | 8 | 5.10 | 11.32 | 11.62 | 0% | 75% |
| DML süre oranı (kalibre) | 12 | 2.37 | 5.25 | 7.78 | 25% | 100% |
| DDL süre oranı (kalibre) | 8 | 3.67 | 6.52 | 9.42 | 25% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D6.

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE instacart.order_products ADD COLUMN note text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M2 | `ALTER TABLE instacart.orders ALTER COLUMN days_since_prior_order TYPE numeric(4,1)` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.72 / 9.86 / 2.94 | yellow |
| M3 | `CREATE INDEX order_products_product ON instacart.order_products (product_id)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 28.57 / 8.82 / 6.43 | red |
| M4 | `ALTER TABLE instacart.order_products ADD CONSTRAINT order_products_product_fk FOREIGN KEY (product_id) REFERENCES instacart.products` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 9.52 / 3.30 / 1.65 | yellow |
| M5 | `ALTER TABLE instacart.orders ALTER COLUMN eval_set SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 1.30 / 0.55 / 0.14 | yellow |
| M6 | `ALTER TABLE instacart.order_products ALTER COLUMN add_to_cart_order TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 53.83 / 85.60 / 20.17 | red |
| M7 | `ALTER TABLE instacart.orders ADD CONSTRAINT hour_range CHECK (order_hour_of_day BETWEEN 0 AND 23)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 1.30 / 0.62 / 0.12 | yellow |
| M8 | `ALTER TABLE instacart.order_products ADD CONSTRAINT cart_pos CHECK (add_to_cart_order > 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M9 | `CREATE INDEX orders_user ON instacart.orders (user_id)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 3.91 / 3.17 / 0.34 | yellow |
| M10 | `ALTER TABLE instacart.orders ADD COLUMN created_at timestamptz DEFAULT now()` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |
| M11 | `CLUSTER instacart.orders USING orders_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.72 / 9.76 / 3.00 | yellow |
| M12 | `ALTER TABLE instacart.order_products ADD COLUMN qty int NOT NULL DEFAULT 1` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 92 MB/sn | 40 MB/sn | 3 |
| index_build | 402 MB/sn | 50 MB/sn | 2 |
| scan | 1,414 MB/sn | 150 MB/sn | 3 |
| DML | 187,342 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 710
index_build_mb_per_s = 200
rewrite_mb_per_s = 50
dml_rows_per_s = 94000
```
