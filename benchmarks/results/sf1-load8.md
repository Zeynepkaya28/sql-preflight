# Benchmark sonuçları — TPC-H biçimli veri, SF 1 — 8 eşzamanlı istemci yükü

Tarih: 2026-12-21 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 117 sn · snapshot 0.1 sn · gölge kurulum 5.8 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| lineitem | 5,995,046 | 799 MB | 1,131 MB |
| orders | 1,497,200 | 312 MB | 420 MB |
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
| D1 | tarih aralığı (histogram) | 19,535 | 18,265 | 1.07 | 18,265 | 1.07 | — | 0.91 / 1.79 / 0.90 / 0.59 | yellow | — |
| D2 | aralığın ucu (histogram kenarı) | 36,570 | 43,243 | 1.18 | 43,597 | 1.19 | — | 2.16 / 2.30 / 1.15 / 0.54 | yellow | — |
| D3 | iki bağımsız koşul (MCV + histogram) | 85,561 | 81,913 | 1.04 | 81,913 | 1.04 | — | 9.42 / 7.47 / 3.73 / 4.70 | yellow | CORRELATED_PREDICATES |
| D4 | eşitlik (n_distinct) + küçük cascade | 19 | 11 | 1.73 | 11 | 1.73 | 44 / 68 | 0.00 / 0.01 / 0.00 / 0.00 | green | — |
| D5 | aralık + büyük cascade | 19,399 | 18,215 | 1.07 | 18,215 | 1.07 | 72,936 / 77,603 | 4.56 / 8.94 / 4.47 / 1.44 | yellow | — |
| D6 | join'li UPDATE | 5,924 | 6,000 | 1.01 | 6,000 | 1.01 | — | 0.30 / 0.32 / 0.16 / 0.14 | green | — |
| D7 | ilişkili kolonlar (planlayıcı bağımsızlık varsayar) | 3,021,340 | 666,116 | 4.54 | 666,116 | 4.54 | — | 38.63 / 38.32 / 19.16 / 73.58 | yellow | COLUMN_COMPARISON_ESTIMATE, ESTIMATE_MAY_BE_LOW |
| D8 | aralık | 7,884 | 8,067 | 1.02 | 8,067 | 1.02 | — | 0.75 / 0.63 / 0.32 / 0.10 | green | — |
| D9 | LIKE '%…' (varsayılan seçicilik) | 40,004 | 40,757 | 1.02 | 40,757 | 1.02 | — | 2.21 / 2.25 / 1.13 / 0.48 | yellow | — |
| D10 | IN (alt sorgu) / semi-join | 10,965 | 10,202 | 1.07 | 10,202 | 1.07 | — | 7.92 / 3.68 / 1.84 / 1.74 | yellow | CORRELATED_PREDICATES |
| D11 | MCV + histogram kuyruğu | 2,644 | 2,704 | 1.02 | 2,704 | 1.02 | — | 0.25 / 0.22 / 0.11 / 0.15 | green | CORRELATED_PREDICATES |
| D12 | birincil anahtar öneki | 3 | 5 | 1.67 | 5 | 1.67 | — | 0.00 / 0.00 / 0.00 / 0.01 | green | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.07 | 1.72 | 4.54 | 92% | 100% |
| DML satır (canlı EXPLAIN) | 12 | 1.07 | 1.72 | 4.54 | 92% | 100% |
| Cascade satır | 2 | 1.30 | 1.50 | 1.54 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 9 | 1.00 | 3.80 | 5.00 | 78% | 100% |
| DML süre oranı | 12 | 2.64 | 6.66 | 7.45 | 33% | 100% |
| DDL süre oranı | 7 | 3.24 | 5.53 | 7.16 | 0% | 100% |
| DML süre oranı (kalibre) | 12 | 2.67 | 6.25 | 6.89 | 33% | 100% |
| DDL süre oranı (kalibre) | 7 | 3.70 | 7.17 | 9.33 | 0% | 100% |
| DML süre oranı (beklenen) | 12 | 1.86 | 3.77 | 6.89 | 50% | 100% |
| DDL süre oranı (beklenen) | 6 | 1.51 | 2.13 | 2.33 | 83% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D7. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D3, D7, D11, M2, M6, M8, M12).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE tpch.orders ADD COLUMN o_note text DEFAULT 'x'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M2 | `ALTER TABLE tpch.orders ADD COLUMN o_uuid uuid DEFAULT gen_random_uuid()` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 13.70 / 3.43 / 5.06 | red |
| M3 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_quantity TYPE numeric(16,2)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M4 | `ALTER TABLE tpch.orders ALTER COLUMN o_shippriority TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 17.57 / 4.39 / 3.07 | red |
| M5 | `CREATE INDEX lineitem_receipt ON tpch.lineitem (l_receiptdate)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 12.95 / 10.76 / — / 2.91 | red |
| M6 | `ALTER TABLE tpch.customer ADD CONSTRAINT c_bal CHECK (c_acctbal > -10000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.12 / 0.10 / 0.02 / 0.04 | yellow |
| M7 | `ALTER TABLE tpch.orders ALTER COLUMN o_comment SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 2.08 / 2.71 / 0.68 / 0.29 | yellow |
| M8 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_part_fk FOREIGN KEY (l_partkey) REFERENCES tpch.part` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 5.33 / 4.02 / 1.00 / 1.94 | yellow |
| M9 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_disc CHECK (l_discount >= 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M10 | `ALTER TABLE tpch.customer ALTER COLUMN c_comment TYPE varchar(200)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M11 | `ALTER TABLE tpch.orders ADD CONSTRAINT o_cmt_nn NOT NULL o_comment NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M12 | `CLUSTER tpch.part USING part_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.75 / 1.09 / 0.27 / 0.28 | yellow |
| M13 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_comment TYPE text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 107 MB/sn | 40 MB/sn | 3 |
| index_key | 39 MB/sn | 15 MB/sn | 1 |
| scan | 743 MB/sn | 150 MB/sn | 2 |
| DML | 41,424 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 370
index_key_mb_per_s = 20
rewrite_mb_per_s = 50
dml_rows_per_s = 21000
```
