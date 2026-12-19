# Benchmark sonuçları — TPC-H biçimli veri, SF 1.0

Tarih: 2026-12-19 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 79 sn · snapshot 0.1 sn · gölge kurulum 4.6 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| lineitem | 5,995,022 | 799 MB | 1,131 MB |
| orders | 1,497,600 | 312 MB | 420 MB |
| partsupp | 800,000 | 52 MB | 78 MB |
| part | 200,000 | 26 MB | 30 MB |
| customer | 150,000 | 18 MB | 22 MB |
| supplier | 10,000 | 1 MB | 1 MB |
| nation | 25 | 0 MB | 0 MB |
| region | 5 | 0 MB | 0 MB |

## Planlar: gölge ve canlı

| Sorgu | Aynı plan | Canlı tahmin | Gölge tahmin | Gerçek satır | Planlayıcı q-error |
|---|:---:|---:|---:|---:|---:|
| Q1 | ✅ | 6 | 6 | 3.0 | 2.00 |
| Q3 | ✅ | 10 | 10 | 10.0 | 1.00 |
| Q5 | ✅ | 25 | 25 | 5.0 | 5.00 |
| Q6 | ✅ | 1 | 1 | 1.0 | 1.00 |
| Q10 | ✅ | 20 | 20 | 20.0 | 1.00 |
| Q12 | ✅ | 7 | 7 | 2.0 | 3.50 |
| Q14 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P1 | ✅ | 1 | 1 | 1.0 | 1.00 |
| P2 | ✅ | 1 | 1 | 0.0 | 1.00 |

## DML: tahmin edilen ve gerçekleşen satırlar

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk | Tahmin notları |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|
| D1 | tarih aralığı (histogram) | 19,535 | 19,043 | 1.03 | 19,043 | 1.03 | — | 0.95 / 0.77 / 0.39 / 0.20 | yellow | — |
| D2 | aralığın ucu (histogram kenarı) | 36,570 | 42,735 | 1.17 | 43,270 | 1.18 | — | 2.14 / 0.94 / 0.47 / 0.17 | yellow | — |
| D3 | iki bağımsız koşul (MCV + histogram) | 85,561 | 87,163 | 1.02 | 87,163 | 1.02 | — | 9.68 / 3.07 / 1.54 / 2.00 | yellow | CORRELATED_PREDICATES |
| D4 | eşitlik (n_distinct) + küçük cascade | 19 | 11 | 1.73 | 11 | 1.73 | 44 / 68 | 0.00 / 0.00 / 0.00 / 0.00 | green | — |
| D5 | aralık + büyük cascade | 19,399 | 19,405 | 1.00 | 19,405 | 1.00 | 77,680 / 77,603 | 4.85 / 3.93 / 1.96 / 0.52 | yellow | — |
| D6 | join'li UPDATE | 5,924 | 6,000 | 1.01 | 6,000 | 1.01 | — | 0.30 / 0.13 / 0.07 / 0.05 | green | — |
| D7 | ilişkili kolonlar (planlayıcı bağımsızlık varsayar) | 3,021,340 | 666,114 | 4.54 | 666,114 | 4.54 | — | 38.63 / 15.69 / 7.85 / 33.29 | yellow | COLUMN_COMPARISON_ESTIMATE, ESTIMATE_MAY_BE_LOW |
| D8 | aralık | 7,884 | 8,436 | 1.07 | 8,436 | 1.07 | — | 0.77 / 0.26 / 0.13 / 0.09 | green | — |
| D9 | LIKE '%…' (varsayılan seçicilik) | 40,004 | 36,797 | 1.09 | 36,797 | 1.09 | — | 2.01 / 0.84 / 0.42 / 0.27 | yellow | — |
| D10 | IN (alt sorgu) / semi-join | 10,965 | 10,637 | 1.03 | 10,637 | 1.03 | — | 7.94 / 1.41 / 0.70 / 1.39 | yellow | — |
| D11 | MCV + histogram kuyruğu | 2,644 | 2,742 | 1.04 | 2,742 | 1.04 | — | 0.26 / 0.09 / 0.04 / 0.05 | green | CORRELATED_PREDICATES |
| D12 | birincil anahtar öneki | 3 | 5 | 1.67 | 5 | 1.67 | — | 0.00 / 0.00 / 0.00 / 0.00 | green | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.05 | 1.72 | 4.54 | 92% | 100% |
| DML satır (canlı EXPLAIN) | 12 | 1.05 | 1.72 | 4.54 | 92% | 100% |
| Cascade satır | 2 | 1.27 | 1.49 | 1.54 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 9 | 1.00 | 3.80 | 5.00 | 78% | 100% |
| DML süre oranı | 12 | 5.38 | 9.25 | 12.42 | 17% | 92% |
| DDL süre oranı | 7 | 6.53 | 12.21 | 15.37 | 0% | 71% |
| DML süre oranı (kalibre) | 12 | 2.31 | 5.31 | 7.58 | 33% | 100% |
| DDL süre oranı (kalibre) | 7 | 4.58 | 7.23 | 7.77 | 0% | 100% |
| DML süre oranı (beklenen) | 12 | 1.94 | 3.69 | 4.24 | 58% | 100% |
| DDL süre oranı (beklenen) | 6 | 1.52 | 1.93 | 1.94 | 100% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D7. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D3, D7, D10, D11, M2, M6, M8).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE tpch.orders ADD COLUMN o_note text DEFAULT 'x'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M2 | `ALTER TABLE tpch.orders ADD COLUMN o_uuid uuid DEFAULT gen_random_uuid()` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 6.73 / 1.68 / 2.67 | red |
| M3 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_quantity TYPE numeric(16,2)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.05 | yellow |
| M4 | `ALTER TABLE tpch.orders ALTER COLUMN o_shippriority TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 8.08 / 2.02 / 1.76 | red |
| M5 | `CREATE INDEX lineitem_receipt ON tpch.lineitem (l_receiptdate)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 12.95 / 8.80 / — / 1.28 | red |
| M6 | `ALTER TABLE tpch.customer ADD CONSTRAINT c_bal CHECK (c_acctbal > -10000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.12 / 0.04 / 0.01 / 0.02 | yellow |
| M7 | `ALTER TABLE tpch.orders ALTER COLUMN o_comment SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 2.08 / 1.05 / 0.26 / 0.14 | yellow |
| M8 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_part_fk FOREIGN KEY (l_partkey) REFERENCES tpch.part` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 5.33 / 1.70 / 0.43 / 0.82 | yellow |
| M9 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_disc CHECK (l_discount >= 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M10 | `ALTER TABLE tpch.customer ALTER COLUMN c_comment TYPE varchar(200)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M11 | `ALTER TABLE tpch.orders ADD CONSTRAINT o_cmt_nn NOT NULL o_comment NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M12 | `CLUSTER tpch.part USING part_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.75 / 0.59 / 0.15 / 0.12 | yellow |
| M13 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_comment TYPE text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 238 MB/sn | 40 MB/sn | 3 |
| index_key | 89 MB/sn | 15 MB/sn | 1 |
| scan | 1,642 MB/sn | 150 MB/sn | 2 |
| DML | 93,497 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 820
index_key_mb_per_s = 40
rewrite_mb_per_s = 120
dml_rows_per_s = 47000
```
