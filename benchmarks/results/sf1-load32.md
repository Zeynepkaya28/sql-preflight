# Benchmark sonuçları — TPC-H biçimli veri, SF 1 — 32 eşzamanlı istemci yükü

Tarih: 2026-12-21 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 16 CPU, 15 GB (Docker) · veri yükleme 116 sn · snapshot 0.1 sn · gölge kurulum 5.9 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| lineitem | 5,995,148 | 799 MB | 1,131 MB |
| orders | 1,514,600 | 312 MB | 420 MB |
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
| D1 | tarih aralığı (histogram) | 19,535 | 19,173 | 1.02 | 19,173 | 1.02 | — | 0.96 / 2.40 / 1.20 / 0.76 | yellow | — |
| D2 | aralığın ucu (histogram kenarı) | 36,570 | 44,345 | 1.21 | 44,345 | 1.21 | — | 2.22 / 3.02 / 1.51 / 0.74 | yellow | — |
| D3 | iki bağımsız koşul (MCV + histogram) | 85,561 | 85,768 | 1.00 | 85,768 | 1.00 | — | 9.62 / 9.95 / 4.98 / 6.53 | yellow | CORRELATED_PREDICATES |
| D4 | eşitlik (n_distinct) + küçük cascade | 19 | 11 | 1.73 | 11 | 1.73 | 44 / 68 | 0.00 / 0.01 / 0.00 / 0.01 | green | — |
| D5 | aralık + büyük cascade | 19,399 | 19,331 | 1.00 | 19,331 | 1.00 | 76,517 / 77,603 | 4.79 / 11.99 / 5.99 / 1.60 | yellow | — |
| D6 | join'li UPDATE | 5,924 | 6,000 | 1.01 | 6,000 | 1.01 | — | 0.30 / 0.42 / 0.21 / 0.15 | green | — |
| D7 | ilişkili kolonlar (planlayıcı bağımsızlık varsayar) | 3,021,340 | 666,128 | 4.54 | 666,128 | 4.54 | — | 38.63 / 49.47 / 24.74 / 101.35 | yellow | COLUMN_COMPARISON_ESTIMATE, ESTIMATE_MAY_BE_LOW |
| D8 | aralık | 7,884 | 7,671 | 1.03 | 7,671 | 1.03 | — | 0.73 / 0.79 / 0.40 / 0.14 | green | — |
| D9 | LIKE '%…' (varsayılan seçicilik) | 40,004 | 41,746 | 1.04 | 41,746 | 1.04 | — | 2.26 / 2.97 / 1.49 / 0.71 | yellow | — |
| D10 | IN (alt sorgu) / semi-join | 10,965 | 11,046 | 1.01 | 11,046 | 1.01 | — | 7.96 / 4.86 / 2.43 / 4.12 | yellow | CORRELATED_PREDICATES |
| D11 | MCV + histogram kuyruğu | 2,644 | 2,758 | 1.04 | 2,758 | 1.04 | — | 0.26 / 0.28 / 0.14 / 0.14 | green | CORRELATED_PREDICATES |
| D12 | birincil anahtar öneki | 3 | 5 | 1.67 | 5 | 1.67 | — | 0.00 / 0.00 / 0.00 / 0.01 | green | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.04 | 1.72 | 4.54 | 92% | 100% |
| DML satır (canlı EXPLAIN) | 12 | 1.04 | 1.72 | 4.54 | 92% | 100% |
| Cascade satır | 2 | 1.29 | 1.51 | 1.56 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 9 | 1.00 | 3.80 | 5.00 | 78% | 100% |
| DML süre oranı | 12 | 2.81 | 4.90 | 5.06 | 42% | 100% |
| DDL süre oranı | 7 | 2.49 | 4.42 | 5.32 | 14% | 100% |
| DML süre oranı (kalibre) | 12 | 2.95 | 5.43 | 7.49 | 25% | 100% |
| DDL süre oranı (kalibre) | 7 | 3.46 | 7.01 | 8.89 | 14% | 100% |
| DML süre oranı (beklenen) | 12 | 2.07 | 4.06 | 5.05 | 42% | 100% |
| DDL süre oranı (beklenen) | 6 | 1.60 | 2.16 | 2.22 | 67% | 100% |

Süre oranı: tahmin ile gerçeğin büyüğünün küçüğüne oranı. Kalibre: her ifade, diğer ifadelerin pg_stat_statements geçmişinden ölçülen hızlarla tahmin edildi (kendi çalışması hariç). Kalibre tahminin gerçeğin altında kaldığı ifadeler: D7. Beklenen: aynı ölçümlerin medyanı, paysız; bir üst sınır değil, tipik değerdir (gerçeğin altında: D3, D7, D10, M2, M6, M8, M12).

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / kalibre / beklenen / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE tpch.orders ADD COLUMN o_note text DEFAULT 'x'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M2 | `ALTER TABLE tpch.orders ADD COLUMN o_uuid uuid DEFAULT gen_random_uuid()` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 16.03 / 4.01 / 6.36 | red |
| M3 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_quantity TYPE numeric(16,2)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M4 | `ALTER TABLE tpch.orders ALTER COLUMN o_shippriority TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 21.11 / 5.28 / 3.66 | red |
| M5 | `CREATE INDEX lineitem_receipt ON tpch.lineitem (l_receiptdate)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 12.95 / 11.73 / — / 3.39 | red |
| M6 | `ALTER TABLE tpch.customer ADD CONSTRAINT c_bal CHECK (c_acctbal > -10000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.12 / 0.12 / 0.03 / 0.05 | yellow |
| M7 | `ALTER TABLE tpch.orders ALTER COLUMN o_comment SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 2.08 / 3.48 / 0.87 / 0.39 | yellow |
| M8 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_part_fk FOREIGN KEY (l_partkey) REFERENCES tpch.part` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 5.33 / 5.06 / 1.26 / 2.64 | yellow |
| M9 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_disc CHECK (l_discount >= 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M10 | `ALTER TABLE tpch.customer ALTER COLUMN c_comment TYPE varchar(200)` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M11 | `ALTER TABLE tpch.orders ADD CONSTRAINT o_cmt_nn NOT NULL o_comment NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |
| M12 | `CLUSTER tpch.part USING part_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.75 / 1.34 / 0.33 / 0.35 | yellow |
| M13 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_comment TYPE text` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 / — / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **100%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 87 MB/sn | 40 MB/sn | 3 |
| index_key | 34 MB/sn | 15 MB/sn | 1 |
| scan | 550 MB/sn | 150 MB/sn | 2 |
| DML | 34,401 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 280
index_key_mb_per_s = 20
rewrite_mb_per_s = 40
dml_rows_per_s = 17000
```
