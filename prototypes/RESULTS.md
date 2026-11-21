# Prototip: İstatistik aktarımıyla gölge veritabanı canlıyla aynı planı üretiyor mu?

Tarih: 2026-11-18 · PostgreSQL 18.7 (iki ayrı `postgres:18` container)

## Kurulum

- **Canlı:** `schema.sql` + `data.sql` (400.000 sipariş, 50.000 müşteri, eğik dağılımlar,
  enum, dizi kolon, partial ve ifade indeksi), ardından `VACUUM ANALYZE`.
- **Gölge:** Aynı şema, **veri yok**. İstatistikler canlıdan PostgreSQL 18'in
  `pg_restore_relation_stats` / `pg_restore_attribute_stats` fonksiyonlarıyla aktarıldı
  ([dokümantasyon](https://www.postgresql.org/docs/18/functions-admin.html#FUNCTIONS-ADMIN-STATSMOD)).
  Gölgede `autovacuum = off` (dokümantasyona göre autovacuum/ANALYZE aktarılan istatistiklerin
  üzerine yazar).
- 13 sorgu (seçici/seçici olmayan filtreler, join, aggregate, ifade indeksi, dizi operatörü,
  `ORDER BY ... LIMIT`, `DELETE`, alt sorgulu `UPDATE`) iki tarafta `EXPLAIN` ile planlandı;
  plan şekli (düğüm tipi, join tipi, tablo, indeks, strateji) karşılaştırıldı.

Betik: [`stats_transfer_prototype.py`](stats_transfer_prototype.py)

## Sonuçlar

| Mod | Aynı plan | Satır tahminleri |
|---|---|---|
| A: yalnızca istatistik aktarımı | **2 / 13** | Neredeyse hepsi `1` |
| B: istatistik + tablo/indeks dosyaları canlı boyutuna (sparse) genişletildi | **13 / 13** | 13 / 13 birebir aynı; maliyetler bir sorgu hariç aynı (#7: %0,6) |

### Mod A neden başarısız?

Planlayıcı tablo boyutunu `pg_class.relpages`'ten değil, dosyanın **o anki** blok sayısından
alır ve satır sayısını `reltuples / relpages × güncel_blok_sayısı` olarak ölçekler
(`table_block_relation_estimate_size()`). Boş gölge tabloda dosya 0 blok olduğu için tahmin
0'a (ekranda 1'e) düşer. İstatistik aktarma fonksiyonları `pg_upgrade` gibi verinin zaten
var olduğu senaryolar için tasarlanmıştır.

### Mod B nasıl çalışıyor?

Gölgedeki her tablo ve indeks dosyası, canlıdaki boyuta `truncate -s` ile **sparse** olarak
genişletilir (1 GB üstü için segment dosyaları `.1`, `.2` …). Böylece:

- 38 MB görünen dosya diskte **0 KB** yer kaplar.
- Eklenen sayfalar tamamen sıfırdır; PostgreSQL bunları geçerli "yeni" sayfa sayar. Gölgede
  `SELECT count(*)` hatasız 0 döner.
- B-tree metasayfası (blok 0) korunur, sonrası genişletilir.

### Ek bulgular

1. **Genişletme hedefi `relpages` değil, güncel `pg_relation_size` olmalı.** Canlıda ANALYZE'dan
   sonra 40.000 satır eklendiğinde canlı planlayıcı büyüyen dosyayla tahmini ölçekler. Gölge
   dosyası snapshot anındaki gerçek boyuta genişletilince bu sorgular da eşleşti (500 / 500).
2. **Histogram dışındaki aralıklar taklit edilemez.** `created_at > '2024-01-01'` gibi, son
   ANALYZE'dan sonra eklenen değerlere denk gelen aralıklarda canlı planlayıcı indeksin gerçek
   uç değerini okur (`get_actual_variable_range`); canlı 1085, gölge 43 satır tahmin etti. Bu,
   satır verisi okumadan yapılamaz. Araç bu durumu **bilinen sınır** olarak raporlar: tabloda
   son ANALYZE'dan beri değişiklik varsa aralık koşullu tahminlerde güven düşürülür.
3. **Küçük maliyet farkları** (#7, ve bir Bitmap Heap Scan'de 39,46 / 39,21): Boş B-tree'nin kök
   seviyesi canlıdakinden farklı olduğu için indeks iniş maliyeti birkaç birim değişir. Plan
   seçimini bu örneklerde etkilemedi.
4. **Genişletilmiş istatistikler** (`CREATE STATISTICS`) PG18'de geri yüklenemez
   (`pg_restore_extended_stats` yok). Bu nesnelerin etkilediği sorgularda plan farklı olabilir.
5. Gölge DDL için gereken bazı katalog fonksiyonları kilit alır (`pg_get_viewdef`,
   `pg_get_partkeydef`, bölüm sınırları için `pg_get_expr`); snapshot bunları da kilit toleranslı
   alır.

## Karar

Gölge veritabanı **Mod B** ile kurulur: snapshot'tan DDL üretimi → istatistik aktarımı →
planlayıcı ayarları → dosyaların snapshot'taki güncel boyuta sparse genişletilmesi. Gölge
veritabanında autovacuum kapalıdır ve asla ANALYZE çalıştırılmaz.
