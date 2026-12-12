# Benchmark: çarpık veri ve yük altında DDL

Tarih: 2026-12-12 · PostgreSQL 18.7 (Debian 18.7-1.pgdg13+5) · 100,000 müşteri, 1,000,000 sipariş · 8 eşzamanlı iş parçacığı · veri yükleme 6 sn

Dağılım: en çok siparişi olan müşteriler #1 (60,509), #2 (35,595), #3 (24,835); müşteri başına medyan 2 sipariş; siparişi olmayan müşteri 17,975.

## A. Çarpık ve ilişkili veri

| # | Durum | Gerçek | Gölge tahmini | q-error | Canlı EXPLAIN | q-error | Cascade tahmin / gerçek | Risk | Notlar |
|---|---|---:|---:|---:|---:|---:|---:|:---:|---|
| S1 | en sıcak anahtar (MCV) | 60,509 | 60,900 | 1.01 | 60,900 | 1.01 | — | yellow | — |
| S2 | sıcak anahtar (MCV) | 4,280 | 4,800 | 1.12 | 4,800 | 1.12 | — | green | — |
| S3 | ılık anahtar (MCV dışı) | 34 | 42 | 1.24 | 42 | 1.24 | — | green | — |
| S4 | soğuk anahtar (kuyruk) | 0 | 42 | 42.00 | 42 | 42.00 | — | green | — |
| S5 | IN, sıcak anahtarlar | 120,939 | 120,833 | 1.00 | 120,833 | 1.00 | — | yellow | — |
| S6 | çarpık kolonda aralık | 340,263 | 340,860 | 1.00 | 343,758 | 1.01 | — | yellow | — |
| S7 | ilişkili eşitlikler (city -> country) | 3,672 | 747 | 4.92 | 747 | 4.92 | — | green | CORRELATED_PREDICATES |
| S8 | ilişkili eşitlik + aralık | 24,939 | 687 | 36.30 | 687 | 36.30 | — | green | CORRELATED_PREDICATES |
| S9 | iki kolonun karşılaştırılması | 1,000,000 | 333,333 | 3.00 | 333,333 | 3.00 | — | yellow | COLUMN_COMPARISON_ESTIMATE |
| S10 | sıcak ebeveyn, büyük cascade | 1 | 1 | 1.00 | 1 | 1.00 | 60,900 / 60,509 | yellow | — |
| S11 | soğuk ebeveyn, küçük cascade | 1 | 1 | 1.00 | 1 | 1.00 | 42 / 0 | green | — |
| S12 | çarpık kolon + cascade | 18,332 | 18,513 | 1.01 | 18,513 | 1.01 | 1,000,000 / 206,533 | red | — |

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde | 10× içinde |
|---|---:|---:|---:|---:|---:|---:|
| DML satır (gölge) | 12 | 1.07 | 33.16 | 42.00 | 67% | 83% |
| DML satır (canlı EXPLAIN) | 12 | 1.07 | 33.16 | 42.00 | 67% | 83% |
| Cascade satır | 3 | 4.84 | 34.57 | 42.00 | 33% | 67% |

## B. Yük altında DDL

| # | İfade | Kilit (tahmin) | Süre tahmini | Boşta | Yük altında | İş parçacığı en uzun bekleme | Normal p99 | Risk |
|---|---|---|---:|---:|---:|---:|---:|:---:|
| L1 | `ALTER TABLE skew.orders ADD COLUMN extra text DEFAULT 'x'` | ACCESS EXCLUSIVE | 0.00 | 0.00 | 0.00 | 0.00 | 0.0031 | yellow |
| L2 | `ALTER TABLE skew.orders ALTER COLUMN qty TYPE bigint` | ACCESS EXCLUSIVE | 2.55 (üst sınır) | 0.99 | 1.04 | 1.07 | 0.0051 | yellow |
| L3 | `CREATE INDEX orders_amount ON skew.orders (amount)` | SHARE | 1.30 (üst sınır) | 0.25 | 0.24 | 0.27 | 0.0027 | yellow |

### Kilit kuyruğu: açık bir işlemin arkasında metadata DDL (3 sn)

| lock_timeout | DDL süresi | DDL sonucu | İş parçacığı en uzun bekleme | Aracın uyarısı |
|---|---:|---|---:|---|
| yok | 3.00 | tamamlandı | 3.00 | LOCK_TIMEOUT_MISSING, LOCK_QUEUE |
| 500 ms | 0.56 | 55P03 | 0.56 | LOCK_TIMEOUT_MISSING, LOCK_QUEUE |
