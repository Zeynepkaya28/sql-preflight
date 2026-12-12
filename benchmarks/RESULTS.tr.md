# SQL PreFlight değerlendirmesi — TPC-H biçimli veri, SF 1

[English](RESULTS.md) · **Türkçe**

Ham sonuçlar: [results/sf1.md](results/sf1.md) (tablolar) ve [results/sf1.json](results/sf1.json) (tüm ölçümler).
Yeniden üretmek için:

```bash
python benchmarks/run_benchmark.py --sf 1
```

Ortam: PostgreSQL 18.7, Docker (WSL2), 16 CPU, 15 GB bellek. Veri yükleme 87 sn sürdü. Toplam veri
1,7 GB; `lineitem` tablosu 6,0 milyon satır ve 1,1 GB.

## Yöntem

İki geçici PostgreSQL 18 container'ı kullanıldı: biri "canlı", biri gölge sunucusu.

1. **Veri.** Canlıya TPC-H şemasını ve kardinalitelerini izleyen veri yüklendi, ardından `VACUUM ANALYZE`
   çalıştırıldı. Veri PostgreSQL içinde, `hashint4` ile deterministik olarak üretildi. **Resmi `dbgen`
   çıktısı değildir**; dağılımlar benzer şekilde büyük ölçüde üniformdur. `lineitem → orders` FK'si,
   cascade ölçümü için `ON DELETE CASCADE` yapıldı.
2. **Snapshot ve gölge.** Araç canlıdan snapshot aldı ve gölge veritabanını bu snapshot'tan kurdu.
3. **Planlar.** 9 sorgu (TPC-H Q1, Q3, Q5, Q6, Q10, Q12, Q14 ve 2 nokta sorgusu) canlıda ve gölgede
   `EXPLAIN` ile planlandı. Planlayıcının kendi hatasını görmek için canlıda `EXPLAIN ANALYZE` de çalıştırıldı.
4. **DML.** 12 ifade için önce tahmin alındı; tahmin kaynağı hem gölge hem canlı EXPLAIN'di. Ardından ifade
   canlıda gerçekten çalıştırıldı ve transaction geri alındı. Gerçekleşen satır sayısı `rowcount`'tan,
   cascade ile silinen satırlar alt tablodaki sayım farkından ölçüldü.
5. **DDL.** 13 ifadenin her biri için iki tahmin alındı: biri yeni bir gölge veritabanında ölçülerek, biri
   yalnızca kurallarla. Ardından ifade canlıda geri alınan bir transaction'da çalıştırıldı. Gerçekte yapılan
   iş, relfilenode değişimi, yeni indeks ve tarama sayaçlarından sınıflandırıldı. Gerçek kilit `pg_locks`'tan
   okundu.

**Ölçüt.** Satır tahminleri için **q-error** kullanıldı: `max(tahmin/gerçek, gerçek/tahmin)`, iki değer de
en az 1'e yuvarlanarak. 1 kusursuz tahmindir, 2 en fazla 2 kat sapmadır.

Ölçümlerin temiz kalması için sıralama ayarlandı. Tahminler bozulmamış veride alındı. DDL'ler DML'den önce
çalıştırıldı; hepsi geri alındığı için tablolar büyümedi. Her DML'den sonra tablo VACUUM'landı. Canlıda
autovacuum kapalıydı, böylece çalışma boyunca istatistikler değişmedi.

## Sonuçlar

### 1. Gölge veritabanı canlıyla aynı planı üretiyor

| | Sonuç |
|---|---|
| Aynı plan şekli | **9 / 9** sorgu |
| Aynı satır tahmini | **9 / 9** sorgu; DML'de **12 / 12** (gölge ve canlı EXPLAIN tahminleri birebir aynı) |
| Gölge kurulum süresi | 5 sn (1,7 GB veri için; dosyalar sparse olduğu için boyuttan bağımsız) |

Bu, Aşama 3'teki prototip bulgusunu (13/13) gerçekçi boyutta doğruluyor. Gölge veritabanı canlıya
bağlanmadan canlının planlayıcısıyla aynı kararları veriyor.

### 2. Satır tahminleri planlayıcı kadar iyi, ondan iyi değil

| Ölçüt | n | Medyan | p90 | En kötü | 2× içinde |
|---|---:|---:|---:|---:|---:|
| DML etkilenen satır | 12 | **1,05** | 1,72 | 4,54 | 92 % |
| FK cascade satır | 2 | **1,21** | 1,23 | 1,24 | 100 % |
| Planlayıcının kendisi (EXPLAIN ANALYZE, sorgular) | 9 | 1,00 | 3,80 | 5,00 | 78 % |

- Tahminler doğrudan PostgreSQL planlayıcısından geldiği için, aracın doğruluğu **planlayıcının doğruluğuna
  eşit**. Gölge ve canlı EXPLAIN her ifadede aynı sayıyı verdi.
- En kötü sonuç (**D7, 4,5 kat düşük tahmin**) beklenen yerde çıktı: `l_receiptdate > l_commitdate AND
  l_shipdate > l_commitdate` ilişkili koşullar. Her koşul iki kolonu karşılaştırıyor ve planlayıcı bunu sabit
  1/3 ile tahmin ediyor (genişletilmiş olsun olmasın hiçbir istatistik bunu kapsamıyor); gerçekte 3,0 milyon
  satır etkilenirken 666 bin tahmin edildi. Risk skoru bu ifadeyi yine de 🟡 olarak işaretledi, çünkü tahmin
  bile eşiğin üstündeydi. Yanıltıcı bir 🟢 vermedi.
- Cascade tahmini (`n_distinct` ve üniform dağılım varsayımı) 1,2 kat içinde kaldı. TPC-H'de sipariş başına
  satır sayısı üniform olduğu için bu iyimser bir koşul; eğik dağılımlarda sapma artar.

### 3. DDL'in yapacağı iş: gölge ölçümü %100, kurallar %77

| | Doğru |
|---|---|
| Gölgede ölçülen iş (metadata / scan / index_build / rewrite) | **13 / 13** |
| Yalnızca kurallar | 10 / 13 |
| Kilit seviyesi | **13 / 13** |

Kuralların yanıldığı üç ifade (`numeric(15,2) → numeric(16,2)`, `varchar(117) → varchar(200)`,
`varchar → text`) tip değişikliğinin yeniden yazım gerektirmediği durumlar. Kurallar bunlara "yeniden
yazar" diyor, gölge ölçümü ise PostgreSQL'in gerçek davranışını görüyor. Hatalar güvenli yönde: kurallar
riski abartıyor, gizlemiyor. Yine de gölgenin neden varsayılan olması gerektiğini gösteriyorlar.

**Bu çalışmadan sonra düzeltildi.** Kurallar artık kolonun snapshot'taki tipini yeni tiple karşılaştırıyor ve
PostgreSQL 18'in hangi tip değişikliklerini yeniden yazmadan yaptığını biliyor (bkz. CHANGELOG, Unreleased).
Düzeltmeden sonra SF 0.1'de yeniden çalıştırıldı: kurallar **13 / 13**; M3, M10 ve M13 artık `metadata`.
Yukarıdaki SF 1 tabloları önceki çalışmaya aittir.

### 4. Süre tahminleri fazla temkinli: 3–15 kat fazla

| İş türü | Varsayılan hız | Ölçülen (medyan) | Oran |
|---|---:|---:|---:|
| Tablo yeniden yazımı | 40 MB/sn | 202 MB/sn | 5× |
| İndeks oluşturma | 50 MB/sn | 613 MB/sn | 12× |
| Tam tarama | 150 MB/sn | 1.615 MB/sn | 11× |
| DML | 20.000 satır/sn | 92.816 satır/sn | 4,6× |

| Süre oranı (tahmin/gerçek, yönsüz) | n | Medyan | p90 | En kötü |
|---|---:|---:|---:|---:|
| DML | 12 | 3,46 | 9,98 | 12,62 |
| DDL (metadata hariç) | 7 | 6,69 | 13,29 | 14,84 |

- Süreler neredeyse her zaman **fazla** tahmin edildi; yön güvenli. Örnek: `CREATE INDEX` 16 sn tahmin
  edildi ve 🔴 verildi, gerçekte 1,3 sn sürdü. Bu fazla temkin gereksiz alarmlara yol açar.
- Ölçülen hızlar en iyi durumu gösteriyor. Veri tamamen bellekteydi (sıcak önbellek), eşzamanlı yük yoktu,
  replikasyona WAL gönderimi yoktu ve disk yerel bir NVMe idi. Gerçek bir canlı sistemde süreler daha uzun
  olur.
- Satır başına model, sorgunun kendi maliyetini hesaba katmıyor. D10'da (`IN (alt sorgu)`) süre
  **az** tahmin edildi: 0,55 sn tahmin, 0,93 sn gerçek. Bunun nedeni, satırları bulmak için yapılan join'in
  maliyetinin modelde yer almaması.
- D7'de 4,5 kat az satır tahmini ile temkinli hız birbirini götürdü: 33 sn tahmin, 37 sn gerçek. Bu bir
  tesadüf; modelin doğru olduğu anlamına gelmez.

## Değerlendirme

| İddia | Durum |
|---|---|
| Gölge veritabanı canlıya bağlanmadan canlıyla aynı planları üretir | ✅ 9/9 plan, 12/12 DML tahmini aynı |
| Satır tahmini doğruluğu planlayıcınınkine eşittir | ✅ q-error medyan 1,05 · en kötü 4,5 (ilişkili kolonlar) |
| DDL'in tabloyu yeniden yazıp yazmayacağı / tarayacağı doğru belirlenir | ✅ gölgeyle 13/13 (kurallarla 10/13) |
| Kilit seviyeleri doğrudur | ✅ 13/13 (Aşama 2'de 66 ifadede `pg_locks` ile de doğrulandı) |
| Süre tahminleri doğrudur | ⚠️ Varsayılanlarla güvenli yönde ama 3–15 kat fazla; `[throughput]` ile kalibre edilir |

## Sınırlar

- **Veri dbgen değil ve üniform.** Gerçek veritabanlarında eğik dağılımlar ve ilişkili kolonlar daha sık
  görülür. D7, bu durumda hatanın planlayıcının hatası kadar büyüyebileceğini gösteriyor. Araç planlayıcıyı
  düzeltmiyor; yalnızca onun tahminini canlıya dokunmadan alıyor.
- **Tek makine ve sıcak önbellek.** Süre ölçümleri eşzamanlı yük, kilit beklemesi ve soğuk önbellek
  içermiyor. Kilit kuyruğunda bekleme süresi ölçülmedi; yalnızca kilidin tutulma süresi ölçüldü.
- **Küçük örneklem.** 12 DML, 13 DDL ve 9 sorgu, yönü göstermek için yeterli ama istatistiksel güven aralığı
  vermek için değil.
- **Geri alınan transaction'lar.** DML ve DDL ölçümleri geri alınan transaction'larda yapıldı. Yapılan iş
  aynıdır, ancak COMMIT sırasındaki fsync süresi ölçüme dahil değil.

## Kalibrasyon

Hız değerleri `.preflight.toml` içindeki `[throughput]` bölümüyle ayarlanır. Varsayılanlar bilerek temkinli
bırakıldı: bir ekibin donanımı bilinmeden fazla tahmin, az tahminden daha güvenlidir. Benchmark her
çalıştırmada o makine için bir öneri üretir; öneri, ölçülen hızların yarısıdır, çünkü ölçümler sıcak önbellekte
ve eşzamanlı yük olmadan yapılır. Bu çalıştırmanın önerisi:

```toml
[throughput]
scan_mb_per_s = 810
index_build_mb_per_s = 310
rewrite_mb_per_s = 100
dml_rows_per_s = 46000
```

Bu değerlerle süre tahminleri bu makinede yaklaşık 2 kat fazla tahmin yönünde kalır. Değerleri canlıya benzer
bir donanımda ölçmek en doğrusudur; benchmark'ı bir canlı kopyasında (staging) çalıştırmak önerilir.
