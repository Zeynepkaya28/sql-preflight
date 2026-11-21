# Benchmark sonuçları — TPC-H biçimli veri, SF 1.0

Tarih: 2026-11-20 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+2) · 16 CPU, 15 GB (Docker) · veri yükleme 87 sn · snapshot 0.1 sn · gölge kurulum 5.0 sn

| Tablo | Satır | Heap | Toplam |
|---|---:|---:|---:|
| lineitem | 5,995,408 | 799 MB | 1,131 MB |
| orders | 1,502,500 | 312 MB | 420 MB |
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

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Süre tahmin / gerçek (sn) | Risk |
|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|
| D1 | tarih aralığı (histogram) | 19,535 | 18,521 | 1.05 | 18,521 | 1.05 | — | 0.93 / 0.19 | yellow |
| D2 | aralığın ucu (histogram kenarı) | 36,570 | 43,073 | 1.18 | 43,427 | 1.19 | — | 2.15 / 0.17 | yellow |
| D3 | iki bağımsız koşul (MCV + histogram) | 85,561 | 84,379 | 1.01 | 84,379 | 1.01 | — | 4.22 / 1.93 | yellow |
| D4 | eşitlik (n_distinct) + küçük cascade | 19 | 11 | 1.73 | 11 | 1.73 | 55 / 68 | 0.00 / 0.00 | green |
| D5 | aralık + büyük cascade | 19,399 | 18,469 | 1.05 | 18,469 | 1.05 | 92,226 / 77,603 | 5.53 / 0.53 | yellow |
| D6 | join'li UPDATE | 5,924 | 6,000 | 1.01 | 6,000 | 1.01 | — | 0.30 / 0.05 | green |
| D7 | ilişkili kolonlar (planlayıcı bağımsızlık varsayar) | 3,021,340 | 666,156 | 4.54 | 666,156 | 4.54 | — | 33.31 / 36.51 | yellow |
| D8 | aralık | 7,884 | 7,658 | 1.03 | 7,658 | 1.03 | — | 0.38 / 0.10 | green |
| D9 | LIKE '%…' (varsayılan seçicilik) | 40,004 | 37,545 | 1.07 | 37,545 | 1.07 | — | 1.88 / 0.28 | yellow |
| D10 | IN (alt sorgu) / semi-join | 10,965 | 10,939 | 1.00 | 10,939 | 1.00 | — | 0.55 / 0.93 | yellow |
| D11 | MCV + histogram kuyruğu | 2,644 | 2,722 | 1.03 | 2,722 | 1.03 | — | 0.14 / 0.04 | green |
| D12 | birincil anahtar öneki | 3 | 5 | 1.67 | 5 | 1.67 | — | 0.00 / 0.00 | green |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.05 | 1.72 | 4.54 | 92% | 100% |
| DML satır (canlı EXPLAIN) | 12 | 1.05 | 1.72 | 4.54 | 92% | 100% |
| Cascade satır | 2 | 1.21 | 1.23 | 1.24 | 100% | 100% |
| Planlayıcı (EXPLAIN ANALYZE) | 9 | 1.00 | 3.80 | 5.00 | 78% | 100% |
| DML süre oranı | 12 | 3.46 | 9.98 | 12.62 | 25% | 83% |
| DDL süre oranı | 7 | 6.69 | 13.29 | 14.84 | 0% | 71% |

## DDL: yapılan iş, kilit ve süre

| # | İfade | Gerçek iş | Gölge ölçümü | Kurallar | Kilit tahmin / gerçek | Süre tahmin / gerçek (sn) | Risk |
|---|---|---|---|---|---|---:|:---:|
| M1 | `ALTER TABLE tpch.orders ADD COLUMN o_note text DEFAULT 'x'` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |
| M2 | `ALTER TABLE tpch.orders ADD COLUMN o_uuid uuid DEFAULT gen_random_uuid()` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 2.77 | red |
| M3 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_quantity TYPE numeric(16,2)` | metadata | ✅ metadata | ❌ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |
| M4 | `ALTER TABLE tpch.orders ALTER COLUMN o_shippriority TYPE bigint` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 10.51 / 1.90 | red |
| M5 | `CREATE INDEX lineitem_receipt ON tpch.lineitem (l_receiptdate)` | index_build | ✅ index_build | ✅ index_build | ✅ SHARE / SHARE | 15.98 / 1.30 | red |
| M6 | `ALTER TABLE tpch.customer ADD CONSTRAINT c_bal CHECK (c_acctbal > -10000)` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.12 / 0.02 | yellow |
| M7 | `ALTER TABLE tpch.orders ALTER COLUMN o_comment SET NOT NULL` | scan | ✅ scan | ✅ scan | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 2.08 / 0.14 | yellow |
| M8 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_part_fk FOREIGN KEY (l_partkey) REFERENCES tpch.part` | scan | ✅ scan | ✅ scan | ✅ SHARE ROW EXCLUSIVE / SHARE ROW EXCLUSIVE | 5.33 / 0.80 | yellow |
| M9 | `ALTER TABLE tpch.lineitem ADD CONSTRAINT l_disc CHECK (l_discount >= 0) NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |
| M10 | `ALTER TABLE tpch.customer ALTER COLUMN c_comment TYPE varchar(200)` | metadata | ✅ metadata | ❌ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |
| M11 | `ALTER TABLE tpch.orders ADD CONSTRAINT o_cmt_nn NOT NULL o_comment NOT VALID` | metadata | ✅ metadata | ✅ metadata | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |
| M12 | `CLUSTER tpch.part USING part_pkey` | rewrite | ✅ rewrite | ✅ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.75 / 0.15 | yellow |
| M13 | `ALTER TABLE tpch.lineitem ALTER COLUMN l_comment TYPE text` | metadata | ✅ metadata | ❌ rewrite | ✅ ACCESS EXCLUSIVE / ACCESS EXCLUSIVE | 0.00 / 0.00 | yellow |

Gölge ölçümü doğruluğu: **100%** · kurallar: **77%** · kilit seviyesi: **100%**

## Kalibrasyon (bu makinede ölçülen hızlar)

| İş türü | Ölçülen (medyan) | Varsayılan | Örnek |
|---|---:|---:|---:|
| rewrite | 202 MB/sn | 40 MB/sn | 3 |
| index_build | 613 MB/sn | 50 MB/sn | 1 |
| scan | 1,615 MB/sn | 150 MB/sn | 2 |
| DML | 92,816 satır/sn | 20,000 satır/sn | 10 |

Bu makine için önerilen ayar (ölçülenin %50'i: ölçümler sıcak önbellekte ve eşzamanlı yük olmadan yapıldı). `.preflight.toml` dosyasına ekleyin:

```toml
[throughput]
scan_mb_per_s = 810
index_build_mb_per_s = 310
rewrite_mb_per_s = 100
dml_rows_per_s = 46000
```
