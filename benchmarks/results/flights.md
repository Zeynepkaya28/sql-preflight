# Benchmark sonuçları — 2015 ABD uçuş gecikmeleri (Kaggle) gerçek veri

Tarih: 2026-12-19 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 27 sn · snapshot 0.1 sn · gölge kurulum 2.3 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| flights | 5,819,506 | 902 MB | 1,184 MB |
| airports | 322 | 0 MB | 0 MB |
| airlines | 14 | 0 MB | 0 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 14 | 14 | 14.0 | 1.00 |
| Q2 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q3 | ✅ | 766 | 766 | 48,851.0 | 63.77 |
| Q4 | ✅ | 2,249 | 2,249 | 101,955.0 | 45.33 |
| P1 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P2 | ✅ | 12 | 12 | 365.0 | 30.42 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | bağımlı kolonlar: havayolu ve merkez havalimanı | 40,455 | 4,366 | 9.27 | 4,366 | 9.27 | — | 0.22 / 0.17 / 0.09 / 1.78 | green | CORRELATED_PREDICATES |
| D2 | bağımlı kolonlar: iptal nedeni yalnızca iptallerde | 48,851 | 766 | 63.77 | 766 | 63.77 | — | 6.05 / 1.85 / 0.47 / 0.63 | green | CORRELATED_PREDICATES |
| D3 | bağımlı kolonlar: iki gecikme birlikte | 101,955 | 2,249 | 45.33 | 2,249 | 45.33 | — | 6.13 / 1.90 / 0.50 / 3.11 | yellow | CORRELATED_PREDICATES |
| D4 | tek satır + büyük cascade | 1 | 1 | 1.00 | 1 | 1.00 | 60,523 / 61,903 | 3.03 / 2.40 / 1.20 / 0.35 | yellow | — |
| D5 | birbirini dışlayan koşullar | 2 | 323,949 | 161,974.50 | 323,949 | 161,974.50 | — | 22.21 / 14.66 / 6.88 / 0.47 | yellow | CORRELATED_PREDICATES |
| D6 | tarih aralığı, indeksli, fiziksel sırada | 113,087 | 116,453 | 1.03 | 116,453 | 1.03 | — | 5.82 / 4.62 / 2.31 / 2.08 | yellow | — |
| D7 | nadir değer (MCV) | 15,187 | 15,325 | 1.01 | 15,325 | 1.01 | — | 6.78 / 2.42 / 0.76 / 0.56 | yellow | — |
| D8 | en sık değer, büyük UPDATE | 346,836 | 348,200 | 1.00 | 348,200 | 1.00 | — | 17.41 / 13.81 / 6.90 / 7.28 | yellow | — |
| D9 | IN (alt sorgu) | 33,300 | 213,457 | 6.41 | 213,457 | 6.41 | — | 16.69 / 10.28 / 4.69 / 0.57 | yellow | — |
| D10 | bağımsız iki koşul (kontrol) | 62,591 | 68,193 | 1.09 | 68,193 | 1.09 | — | 9.42 / 4.52 / 1.81 / 1.26 | yellow | CORRELATED_PREDICATES |
| D11 | eşitlik, indeksli kolon | 3,768 | 2,910 | 1.29 | 2,910 | 1.29 | — | 0.15 / 0.12 / 0.06 / 0.10 | green | — |
| D12 | bağımlı kolonlar: Ekim'de sayısal havalimanı kodu | 486,165 | 38,364 | 12.67 | 38,364 | 12.67 | — | 7.93 / 3.34 / 1.21 / 1.15 | yellow | CORRELATED_PREDICATES |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 3.85 | 61.93 | 161974.50 | 50% | 67% |
| DML satır (canlı EXPLAIN) | 12 | 3.85 | 61.93 | 161974.50 | 50% | 67% |
| Cascade satır | 1 | 1.02 | 1.02 | 1.02 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 6 | 15.71 | 54.55 | 63.77 | 50% | 50% |
| DML süre oranı | 12 | 7.80 | 27.65 | 47.06 | 17% | 75% |
| DDL süre oranı | 10 | 5.50 | 26.08 | 55.86 | 10% | 60% |
| DML süre oranı (kalibre) | 12 | 3.25 | 17.31 | 31.06 | 25% | 75% |
| DDL süre oranı (kalibre) | 10 | 3.80 | 10.71 | 45.22 | 30% | 90% |
| DML süre oranı (beklenen) | 12 | 1.61 | 13.94 | 20.53 | 58% | 83% |
| DDL süre oranı (beklenen) | 9 | 1.30 | 5.39 | 11.31 | 67% | 89% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D1, D3. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D1, D2, D3, D8, D11, M1, M6, M7, M8, M9).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `CREATE INDEX flights_dest ON flights.flights (destination_airport)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 13.41 / 3.53 / 0.88 / 1.93 | red |
| M2 | `CREATE INDEX flights_date_brin ON flights.flights USING brin (flight_date)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 6.01 / 1.82 / 0.45 / 0.26 | yellow |
| M3 | `CREATE INDEX flights_tail_hash ON flights.flights USING hash (tail_number)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 18.04 / 18.04 / — / 9.11 | red |
| M4 | `ALTER TABLE flights.flights ALTER COLUMN distance TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 29.60 / 55.83 / 13.96 / 13.71 | red |
| M5 | `ALTER TABLE flights.flights ADD CONSTRAINT distance_positive CHECK (distance > 0)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.01 / 2.05 / 0.51 / 0.42 | yellow |
| M6 | `ALTER TABLE flights.flights ALTER COLUMN origin_airport SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 6.01 / 1.63 / 0.41 / 0.53 | yellow |
| M7 | `CREATE INDEX flights_airline_origin_delay ON flights.flights (airline, origin_airport, departure_delay)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 16.00 / 4.05 / 1.01 / 3.96 | red |
| M8 | `ALTER TABLE flights.flights ADD COLUMN late boolean GENERATED ALWAYS AS (arrival_delay > 15) STORED` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 29.60 / 54.97 / 13.74 / 14.10 | red |
| M9 | `CLUSTER flights.flights USING flights_origin` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 29.60 / 54.08 / 13.52 / 14.61 | red |
| M10 | `CREATE INDEX flights_cancelled ON flights.flights (flight_date) WHERE cancelled = 1` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 13.41 / 10.86 / 2.71 / 0.24 | red |
| M11 | `ALTER TABLE flights.flights ADD CONSTRAINT flights_dest_fk FOREIGN KEY (destination_airport) REFERENCES flights.airports NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | green |
| M12 | `ALTER TABLE flights.flights ALTER COLUMN cancellation_reason TYPE varchar` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| index_key | 58 MB/sn | 15 MB/sn | 3 |
| index_build | 99 MB/sn | 50 MB/sn | 1 |
| rewrite | 84 MB/sn | 40 MB/sn | 3 |
| scan | 1,923 MB/sn | 150 MB/sn | 2 |
| DML | 48,620 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 960
index_key_mb_per_s = 30
index_build_mb_per_s = 50
rewrite_mb_per_s = 40
dml_rows_per_s = 24000
```
