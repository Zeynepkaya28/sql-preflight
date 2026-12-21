# Benchmark sonuçları — NYC sarı taksi yolculukları 2016 (Kaggle) gerçek veri

Tarih: 2026-12-21 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 188 sn · snapshot 0.2 sn · gölge kurulum 3.1 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| trips | 22,290,196 | 3,326 MB | 4,205 MB |
| payment_types | 6 | 0 MB | 0 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 4 | 4 | 5.0 | 1.25 |
| Q2 | ✅ | 7,906 | 7,906 | 440,850.0 | 55.76 |
| Q3 | ✅ | 543 | 543 | 31,008.0 | 57.10 |
| Q4 | ✅ | 5,826 | 5,826 | 347,046.0 | 59.57 |
| P1 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P2 | ✅ | 299 | 299 | 318.0 | 1.06 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | bağımlı eşitlikler: JFK sabit ücreti | 440,850 | 7,906 | 55.76 | 7,906 | 55.76 | — | 22.57 / 10.33 / 2.81 / 12.37 | yellow | CORRELATED_PREDICATES |
| D2 | bağımlı aralıklar: uzun yol ve yüksek ücret | 31,008 | 543 | 57.10 | 543 | 57.10 | — | 22.20 / 9.50 / 2.39 / 3.21 | yellow | CORRELATED_PREDICATES |
| D3 | bağımlı koşullar: bahşiş yalnızca kartla kaydedilir | 15,834 | 16,629 | 1.05 | 16,629 | 1.05 | — | 23.00 / 11.32 / 3.30 / 4.08 | yellow | CORRELATED_PREDICATES |
| D4 | tek satır + büyük cascade | 1 | 1 | 1.00 | 1 | 1.00 | 69,843 / 78,593 | 3.49 / 7.94 / 3.97 / 0.83 | yellow | — |
| D5 | histogramın göremediği gün (kar fırtınası) | 78,133 | 160,953 | 2.06 | 160,953 | 2.06 | — | 8.05 / 18.29 / 9.14 / 0.77 | yellow | — |
| D6 | bağımlı aralıklar: iki zaman damgası | 15,592 | 5,802 | 2.69 | 5,802 | 2.69 | — | 0.29 / 0.66 / 0.33 / 0.15 | green | CORRELATED_PREDICATES |
| D7 | nadir değer | 1,041 | 2,972 | 2.85 | 2,972 | 2.85 | — | 22.32 / 9.77 / 2.53 / 1.96 | yellow | — |
| D8 | iki kolonun karşılaştırılması | 67 | 7,430,065 | 110,896.49 | 7,430,065 | 110,896.49 | — | 393.68 / 853.75 / 424.52 / 1.88 | red | COLUMN_COMPARISON_ESTIMATE |
| D9 | nadir değer (MCV) | 128,755 | 135,227 | 1.05 | 135,227 | 1.05 | — | 28.93 / 24.80 / 10.04 / 5.49 | yellow | — |
| D10 | iki koşul (kontrol) | 2,818 | 335,543 | 119.07 | 335,543 | 119.07 | — | 38.95 / 47.56 / 21.42 / 2.18 | yellow | CORRELATED_PREDICATES |
| D11 | bağımlı eşitlikler: GPS yok | 347,046 | 5,826 | 59.57 | 5,826 | 59.57 | — | 22.46 / 10.10 / 2.69 / 5.22 | yellow | CORRELATED_PREDICATES |
| D12 | IN (alt sorgu), tek koşul | 27,792 | 3,715,033 | 133.67 | 3,715,033 | 133.67 | — | 207.93 / 431.59 / 213.44 / 3.38 | red | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 29.31 | 132.21 | 110896.49 | 25% | 50% |
| DML satır (canlı EXPLAIN) | 12 | 29.31 | 132.21 | 110896.49 | 25% | 50% |
| Cascade satır | 1 | 1.13 | 1.13 | 1.13 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 6 | 28.51 | 58.34 | 59.57 | 50% | 50% |
| DML süre oranı | 12 | 6.28 | 57.22 | 209.78 | 17% | 58% |
| DDL süre oranı | 10 | 8.25 | 16.69 | 39.77 | 0% | 80% |
| DML süre oranı (kalibre) | 12 | 4.76 | 117.42 | 454.94 | 17% | 67% |
| DDL süre oranı (kalibre) | 10 | 3.61 | 6.97 | 15.56 | 10% | 90% |
| DML süre oranı (beklenen) | 12 | 3.28 | 58.08 | 226.21 | 42% | 75% |
| DDL süre oranı (beklenen) | 9 | 1.30 | 3.89 | 6.11 | 78% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D1, M3. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D1, D2, D3, D11, M3, M5, M7).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `CREATE INDEX trips_dropoff ON taxi.trips (tpep_dropoff_datetime)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 56.19 / 21.98 / 8.63 / 5.93 | red |
| M2 | `CREATE INDEX trips_pickup_brin ON taxi.trips USING brin (tpep_pickup_datetime)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 22.17 / 9.43 / 2.36 / 1.57 | red |
| M3 | `CREATE INDEX trips_fare_total ON taxi.trips (fare_amount, total_amount)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 60.44 / 22.30 / 8.79 / 29.27 | red |
| M4 | `ALTER TABLE taxi.trips ALTER COLUMN passenger_count TYPE int` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 105.12 / 173.21 / 43.30 / 42.06 | red |
| M5 | `ALTER TABLE taxi.trips ADD CONSTRAINT fare_sane CHECK (fare_amount > -1000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 22.17 / 8.53 / 2.13 / 2.78 | red |
| M6 | `ALTER TABLE taxi.trips ALTER COLUMN tpep_pickup_datetime SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 22.17 / 10.56 / 2.64 / 2.25 | red |
| M7 | `ALTER TABLE taxi.trips ADD COLUMN duration interval GENERATED ALWAYS AS (tpep_dropoff_datetime - tpep_pickup_datetime) STORED` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 105.12 / 159.87 / 39.97 / 45.56 | red |
| M8 | `CREATE INDEX trips_no_charge ON taxi.trips (tpep_pickup_datetime) WHERE payment_type = 3` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 56.19 / 21.98 / 8.63 / 1.41 | red |
| M9 | `CREATE INDEX trips_pickup_hash ON taxi.trips USING hash (tpep_pickup_datetime)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 66.80 / 66.80 / — / 23.88 | red |
| M10 | `CREATE INDEX trips_pickup_hour ON taxi.trips (date_trunc('hour', tpep_pickup_datetime))` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 56.19 / 20.87 / 8.08 / 6.59 | red |
| M11 | `ALTER TABLE taxi.trips ADD COLUMN note text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M12 | `ALTER TABLE taxi.trips ALTER COLUMN store_and_fwd_flag TYPE varchar` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| index_key | 82 MB/sn | 15 MB/sn | 4 |
| rewrite | 96 MB/sn | 40 MB/sn | 2 |
| scan | 1,339 MB/sn | 150 MB/sn | 2 |
| index_build | 139 MB/sn | 50 MB/sn | 1 |
| DML | 16,566 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 670
index_key_mb_per_s = 40
index_build_mb_per_s = 70
rewrite_mb_per_s = 50
dml_rows_per_s = 8000
```
