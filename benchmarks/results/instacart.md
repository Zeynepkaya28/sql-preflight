# Benchmark sonuçları — Instacart (Kaggle) gerçek market sepeti verisi

Tarih: 2026-12-12 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 26 sn · snapshot 0.1 sn · gölge kurulum 2.7 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| order_products | 33,818,284 | 1,428 MB | 2,153 MB |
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
| Q4 | ✅ | 26 | 26 | 11.0 | 2.36 |
| P1 | ✅ | 87 | 87 | 9.0 | 9.67 |
| P2 | ✅ | 1 | 1 | 1.0 | 1.00 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | MCV + cascade (bu siparişlerin satırı yok) | 75,000 | 76,176 | 1.02 | 76,176 | 1.02 | 753,019 / 0 | 42.76 / 10.70 / 5.35 / 7.86 | yellow | — |
| D2 | çarpık eşitlik (en popüler ürün) | 491,291 | 472,329 | 1.04 | 472,329 | 1.04 | — | 33.14 / 7.88 / 3.94 / 8.73 | yellow | — |
| D3 | eşitlik, MCV dışı (n_distinct) | 351 | 2,441 | 6.95 | 2,441 | 6.95 | — | 9.64 / 1.96 / 0.98 / 0.66 | green | — |
| D4 | eşitlik + küçük cascade | 11 | 30 | 2.73 | 30 | 2.73 | 297 / 70 | 1.32 / 0.27 / 0.13 / 0.21 | green | — |
| D5 | IS NULL (null_frac) | 206,209 | 202,528 | 1.02 | 202,528 | 1.02 | — | 11.43 / 2.81 / 1.41 / 1.13 | yellow | — |
| D6 | tam ilişkili kolonlar (ilk sipariş ⇔ NULL) | 206,209 | 11,990 | 17.20 | 11,990 | 17.20 | — | 1.90 / 0.41 / 0.21 / 0.81 | yellow | CORRELATED_PREDICATES |
| D7 | histogram kuyruğu | 483,892 | 471,159 | 1.03 | 471,159 | 1.03 | — | 33.08 / 7.86 / 3.93 / 2.91 | yellow | — |
| D8 | IN (alt sorgu) / semi-join | 53,759 | 47,350 | 1.14 | 47,350 | 1.14 | — | 3.67 / 0.86 / 0.43 / 0.47 | yellow | — |
| D9 | LIKE '%…' | 5,035 | 5,019 | 1.00 | 5,019 | 1.00 | — | 0.28 / 0.07 / 0.03 / 0.03 | green | — |
| D10 | join'li büyük UPDATE | 2,804,175 | 2,932,080 | 1.05 | 2,932,080 | 1.05 | — | 156.15 / 38.85 / 19.42 / 11.17 | red | — |
| D11 | birincil anahtar aralığı + cascade | 20,000 | 19,734 | 1.01 | 20,138 | 1.01 | 195,076 / 198,113 | 10.74 / 2.76 / 1.38 / 0.38 | yellow | — |
| D12 | iki bağımsız koşul | 140,298 | 142,380 | 1.01 | 142,380 | 1.01 | — | 8.42 / 2.06 / 1.03 / 1.27 | yellow | CORRELATED_PREDICATES |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.03 | 6.53 | 17.20 | 75% | 92% |
| DML satır (canlı EXPLAIN) | 12 | 1.03 | 6.53 | 17.20 | 75% | 92% |
| Cascade satır | 3 | 4.24 | 602416.31 | 753019.32 | 33% | 67% |
| Planlayıcı (EXPLAIN ANALYZE) | 6 | 1.00 | 6.02 | 9.67 | 67% | 100% |
| DML süre oranı | 12 | 8.43 | 14.50 | 28.25 | 0% | 58% |
| DDL süre oranı | 8 | 4.98 | 11.08 | 11.47 | 0% | 75% |
| DML süre oranı (kalibre) | 12 | 2.09 | 3.43 | 7.26 | 50% | 100% |
| DDL süre oranı (kalibre) | 8 | 3.53 | 6.67 | 9.68 | 12% | 100% |
| DML süre oranı (beklenen) | 12 | 1.47 | 3.49 | 3.90 | 75% | 100% |
| DDL süre oranı (beklenen) | 8 | 1.29 | 2.59 | 3.00 | 75% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D2, D6. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D1, D2, D4, D6, D8, D12, M2, M3, M4, M5, M11).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE instacart.order_products ADD COLUMN note text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M2 | `ALTER TABLE instacart.orders ALTER COLUMN days_since_prior_order TYPE numeric(4,1)` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.72 / 9.91 / 2.48 / 3.05 | yellow |
| M3 | `CREATE INDEX order_products_product ON instacart.order_products (product_id)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 28.57 / 8.95 / 2.24 / 6.70 | red |
| M4 | `ALTER TABLE instacart.order_products ADD CONSTRAINT order_products_product_fk FOREIGN KEY (product_id) REFERENCES instacart.products` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 9.52 / 3.45 / 0.86 / 1.67 | yellow |
| M5 | `ALTER TABLE instacart.orders ALTER COLUMN eval_set SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 1.30 / 0.56 / 0.14 / 0.15 | yellow |
| M6 | `ALTER TABLE instacart.order_products ALTER COLUMN add_to_cart_order TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 53.83 / 88.11 / 22.03 / 19.99 | red |
| M7 | `ALTER TABLE instacart.orders ADD CONSTRAINT hour_range CHECK (order_hour_of_day BETWEEN 0 AND 23)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 1.30 / 0.64 / 0.16 / 0.12 | yellow |
| M8 | `ALTER TABLE instacart.order_products ADD CONSTRAINT cart_pos CHECK (add_to_cart_order > 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M9 | `CREATE INDEX orders_user ON instacart.orders (user_id)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 3.91 / 3.30 / 0.83 / 0.34 | yellow |
| M10 | `ALTER TABLE instacart.orders ADD COLUMN created_at timestamptz DEFAULT now()` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M11 | `CLUSTER instacart.orders USING orders_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.72 / 9.88 / 2.47 / 3.07 | yellow |
| M12 | `ALTER TABLE instacart.order_products ADD COLUMN qty int NOT NULL DEFAULT 1` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 88 MB/sn | 40 MB/sn | 3 |
| index_build | 393 MB/sn | 50 MB/sn | 2 |
| scan | 1,325 MB/sn | 150 MB/sn | 3 |
| DML | 165,603 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 660
index_build_mb_per_s = 200
rewrite_mb_per_s = 40
dml_rows_per_s = 83000
```
