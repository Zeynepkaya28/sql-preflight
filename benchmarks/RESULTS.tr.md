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
| DML | 12 | 5,65 | 9,78 | 12,49 |
| DDL (metadata hariç) | 7 | 6,00 | 12,28 | 12,45 |

- Süreler neredeyse her zaman **fazla** tahmin edildi; yön güvenli. Örnek: `CREATE INDEX` 16 sn tahmin
  edildi ve 🔴 verildi, gerçekte 1,3 sn sürdü. Bu fazla temkin gereksiz alarmlara yol açar.
- Ölçülen hızlar en iyi durumu gösteriyor. Veri tamamen bellekteydi (sıcak önbellek), eşzamanlı yük yoktu,
  replikasyona WAL gönderimi yoktu ve disk yerel bir NVMe idi. Gerçek bir canlı sistemde süreler daha uzun
  olur.
- **Canlının geçmişiyle kalibre edilince** (bu çalıştırma, bir-dışarıda: her ifade, diğer ifadelerin
  `pg_stat_statements` girdilerinden ölçülen hızlarla, snapshot'ın uyguladığı biçimde tahmin edildi):

  | Süre oranı (iki yönde) | Varsayılan: medyan | Kalibre: medyan | Kalibre: p90 | 3 kat içinde (varsayılan → kalibre) |
  |---|---:|---:|---:|---:|
  | DML (12) | 5,65 | 2,32 | 5,27 | %83 → %100 |
  | DDL (7, yalnızca katalog değişikliği hariç) | 6,00 | 4,20 | 8,75 | %71 → %86 |

  Gerçek süresinin altında tahmin edilen tek ifade D7 (15,6 sn, gerçek 35,1 sn): planlayıcı satırlarını 4,5 kat
  az tahmin ediyor ve rapor bunu söylüyor (`CORRELATED_PREDICATES`). DDL daha uzak kalıyor: canlı her türden
  yalnızca 1–3 ifade çalıştırmıştı, bu hızlara ek pay uygulanıyor; M5 (`CREATE INDEX`) için öğrenilecek başka
  indeks oluşturma yoktu, varsayılanda kaldı (16 sn, gerçek 1,3 sn). Tarama artı girdiler indeks modeliyle (aşağıda StackSample;
  `results/sf1.*` yeniden çalıştırıldı) M5 varsayılanla 13,0 sn, kalibre 8,8 sn; tarama kısmı ölçülen tarama
  hızını kullanıyor. En kötü kalibre DDL oranı 13,6 kattan 7,8 kata indi.
- **Beklenen değer** (0.4.32'den beri; aynı benchmark'ın yeniden çalıştırılması, `expected_seconds`): aynı
  leave-one-out hızları paysız, yani diğer ifadelerin çalışmalarının medyanı.

  | Süre oranı (iki yönde) | Temkinli: medyan | Beklenen: medyan | Beklenen: p90 | 2× içinde (temkinli → beklenen) |
  |---|---:|---:|---:|---:|
  | DML (12) | 2,39 | 1,92 | 4,14 | %25 → %50 |
  | DDL (6–7, yalnızca katalog değişikliği hariç) | 3,98 | 1,65 | 1,95 | %14 → %83 |
  | Olist DML (14) | 2,82 | 1,19 | 3,88 | %21 → %79 |
  | Olist DDL (8) | 3,05 | 1,37 | 2,11 | %12 → %88 |
  | Instacart DML (12) | 2,09 | 1,47 | 3,49 | %50 → %75 |
  | Instacart DDL (8) | 3,53 | 1,29 | 2,59 | %12 → %75 |

  Beklenen değer bir sınır değil, tipik bir değerdir: 16 ifadenin 7'sinde gerçek sürenin altında kaldı (D3, D7,
  D10, M2, M4, M6, M8), çoğunda 2 kattan az. Temkinli değer önceki gibi yalnızca D7'de altında kaldı; risk
  seviyesi onu kullanmaya devam ediyor. D7'nin beklenen değeri gerçeğin 0,22 katı: satırları 4,5 kat düşük
  tahmin ediliyor; bunu `CORRELATED_PREDICATES` notu ve 0.4.31'deki yüksek değer karşılıyor. M5'in ölçülmüş
  indeks oluşturma hızı olmadığı için beklenen değeri yok.

  Olist ve Instacart satırları bu benchmark'ların yeniden çalıştırılmasından gelir (`benchmarks/results/olist.*`,
  `instacart.*`); aşağıdaki bölümler önceki çalıştırmaları aktarır. Olist'te temkinli değer hiçbir ifadede
  gerçeğin altında kalmadı, beklenen değer 22 ifadenin 8'inde kaldı. Instacart'ta temkinli değer D6'da (satırlar
  16 kat düşük, işaretli) ve D2'de (7,9 sn, gerçek 8,7 sn; aynı ifade önceki çalıştırmada 6,7 sn sürmüştü, yani bu
  uygun bir tahmin etrafındaki ölçüm oynaması) altında kaldı, beklenen değer 20 ifadenin 11'inde.
- **Hızlı sunucu değeri** (0.4.63'ten beri, `fast_seconds`): canlıda hiçbir hız ölçülmediyse rapor bu makinedeki
  hızların verdiği süreyi de gösterir. Hızlar `benchmarks/results/` altındaki yüksüz yedi çalıştırmadan gelir. Medyana
  yakın olanlar: tarama 1.500 MB/sn, B-tree girdileri 75, diğer indeksler 250, yeniden yazım 140 MB/sn. GIN yalnızca iki
  kez ölçüldü (30 ve 258 MB/sn), düşük olanı kullanılıyor. DML 17.000 ile 171.000 satır/sn arasında değişti (medyan
  49.000); sürelere en iyi uyan değer 70.000 oldu. Kayıtlı sonuçlardan yeniden hesaplandı, 50 ms ve daha uzun süren ifadeler:

  | Süre oranı (iki yönde) | Üst sınır: medyan | Hızlı sunucu: medyan | 2 kat içinde (üst sınır → hızlı) | Gerçek süre hızlı değerin üstünde |
  |---|---:|---:|---:|---:|
  | DDL (57) | 6,76 | 1,54 | %3 → %73 | 34 |
  | DML (72) | 6,28 | 2,06 | %20 → %45 | 37 |

  Hızlar aynı çalıştırmalara bakılarak seçildi; yalnızca *diğer* altı veri setinin medyanları kullanılırsa oranlar 1,71 ve 2,53 olur. Hepsi tek bir makineden, yani bu
  değer yavaş bir disk hakkında bir şey söylemez; risk seviyesi üst sınıra göre belirlenmeye devam eder. Üst sınır 129
  ifadenin 4'ünde düşük kaldı (satırlar az tahmin edilmişti).
- D10'da (`IN (alt sorgu)`) süre az tahmin ediliyordu, çünkü satırları bulan tarama modelde yoktu. Tahmin artık
  planın sıralı taradığı her tablonun tam okunmasını ekliyor: 1,47 sn, gerçek 1,26 sn (kalibre).
- D7'de 4,5 kat az satır tahmini ile temkinli varsayılan hız birbirini götürdü (39 sn, gerçek 35 sn). Bu bir
  tesadüf; kalibre hızlarla az tahmin görünüyor.

## Değerlendirme

| İddia | Durum |
|---|---|
| Gölge veritabanı canlıya bağlanmadan canlıyla aynı planları üretir | ✅ 9/9 plan, 12/12 DML tahmini aynı |
| Satır tahmini doğruluğu planlayıcınınkine eşittir | ✅ q-error medyan 1,05 · en kötü 4,5 (ilişkili kolonlar) |
| DDL'in tabloyu yeniden yazıp yazmayacağı / tarayacağı doğru belirlenir | ✅ gölgeyle 13/13 (kurallarla 10/13) |
| Kilit seviyeleri doğrudur | ✅ 13/13 (Aşama 2'de 66 ifadede `pg_locks` ile de doğrulandı) |
| Süre tahminleri doğrudur | ⚠️ Varsayılanlarla 3–15 kat fazla; canlının geçmişiyle kalibre edilince medyan 2,3 kat (DML) / 4,2 kat (DDL) |

## Çarpık veri ve eşzamanlı yük

Yukarıdaki TPC-H biçimli veri üniformdur ve başka oturum yokken ölçüldü. İkinci bir benchmark ikisini de
ölçer: [results/skew_load.md](results/skew_load.md) ([json](results/skew_load.json)).

```bash
python benchmarks/run_skew_load.py            # 100 bin müşteri, 1 milyon sipariş, 8 iş parçacığı
```

**Veri.** `orders.customer_id` Zipf benzeri dağılır (*k*. müşteri ~1/*k* olasılıkla seçilir): 1 numaralı
müşterinin 60.509 siparişi var, medyan müşterinin 2, 17.975 müşterinin hiç yok. `customer.city`, `country`'yi
belirler, `orders.status` `created`'a bağlıdır ve `shipped` her zaman `created`'dan sonradır.

**Satırlar (12 ifade).** Medyan q-error 1,07 (gölge ve canlı EXPLAIN aynı sayıları verdi).
- Sıcak, ılık ve soğuk anahtarlar, `IN` listeleri ve çarpık kolondaki aralıklar 1,2 kat içinde doğru tahmin
  edildi. Sıcak anahtarlar planlayıcının en sık değerler (MCV) listesinde.
- Iskalar, planlayıcının kolonlar arasındaki ilişkiye dair istatistiğinin olmadığı yerlerde. Araç her birinde
  bunu söylüyor:
  - S7, iki ilişkili eşitlik: 4,9 kat düşük (`CORRELATED_PREDICATES`, `(dependencies)` önerir).
  - S8, ilişkili bir eşitlik ve aralık: 36 kat düşük (`CORRELATED_PREDICATES`, `(mcv)` önerir).
  - S9, `shipped > created`: 3 kat düşük (`COLUMN_COMPARISON_ESTIMATE`).
- En kötü q-error olan 42 fazla tahmin: hiç satırı olmayan bir anahtar (S4, S11), planlayıcının MCV listesi
  dışındaki anahtarlar için ortalamasını alıyor.

**Cascade'ler.** Bu çalıştırma gerçek bir hata buldu; hata aynı değişiklikte düzeltildi. 1 numaralı
müşterinin silinmesi `ON DELETE CASCADE` ile 60.509 siparişi siliyor, ama araç **24** tahmin ediyordu. Her
ebeveynin ortalama sayıda çocuğu olduğunu (n_distinct) varsayıyordu. Artık ifade ebeveyn anahtarlarını
belirtiyorsa (`WHERE id = 1`, `WHERE id IN (...)`), doğrudan çocuklar planlayıcıyla tam o anahtarlar için
tahmin ediliyor. Tahmin 60.900 oldu. Başka bir kolonla seçilen ebeveynlerde (S12, `country = 'C1'`) anahtarlar
bilinmiyor; ortalama kullanılmaya devam ediyor ve 4,8 kat yüksek çıktı (1.000.000 tahmin, tablo boyutuyla
sınırlı; gerçek 206.533).

**Yük altında DDL.** Sekiz iş parçacığı `orders` (1 milyon satır) üzerinde tekil okuma ve güncelleme yaptı.
Her DDL bir kez boştayken, bir kez bu yük altında çalıştırıldı.

| İfade | Kilit | Tahmin | Boşta | Yük altında | En uzun iş parçacığı beklemesi |
|---|---|---:|---:|---:|---:|
| `ADD COLUMN ... DEFAULT 'x'` | ACCESS EXCLUSIVE | 0 sn | 0,00 sn | 0,00 sn | 0,003 sn |
| `ALTER COLUMN qty TYPE bigint` (rewrite) | ACCESS EXCLUSIVE | ≤ 2,55 sn | 0,99 sn | 1,04 sn | 1,07 sn |
| `CREATE INDEX` | SHARE | ≤ 1,30 sn | 0,25 sn | 0,24 sn | 0,27 sn |

- İş parçacıkları kilit tutulduğu sürece bekledi, daha fazla değil.
- Süre üst sınırı (varsayılan hızlar) gerçek sürenin 2,5–5 katıydı; her durumda gerçek sürenin üstünde kaldı.
- Hafif eşzamanlı yük DDL'in kendisini yavaşlatmadı.

**Kilit kuyruğu.** Bir oturum `orders` üzerinde 3 sn boyunca açık bir işlem tuttu. Ardından yalnızca metadata
değiştiren `ADD COLUMN` başladı.

| `lock_timeout` | DDL | En uzun iş parçacığı beklemesi |
|---|---|---:|
| yok | 3,00 sn bekledi, sonra çalıştı | **3,00 sn** |
| 500 ms | 0,56 sn sonra vazgeçti (`55P03`) | **0,56 sn** |

- İfadenin kendisi hiç süre almıyor; yine de `lock_timeout` yokken bütün iş parçacıkları, diğer işlem açık
  kaldığı sürece onun arkasında bekledi.
- Zaman aşımıyla kesinti sınırlı kaldı; ifade yeniden denenebilir.
- Araç bu ifade için tam olarak bu riski bildiriyor: `LOCK_TIMEOUT_MISSING` ve `LOCK_QUEUE` 🟡.

## Gerçek veri: Olist e-ticaret

Aynı benchmark gerçek veriyle: herkese açık
[Olist Brazilian E-Commerce](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) veri seti (CC BY-NC-SA
4.0; 9 tablo, 1,6 milyon satır, 190 MB; gerçek verideki çarpıklık, ilişkili kolonlar, NULL'lar ve serbest
metinle birlikte). Veri bu depoda yok; Kaggle'dan indirip CSV dosyalarını bir klasöre açın ve
`python benchmarks/run_benchmark.py --dataset olist --data-dir <klasör>` çalıştırın. Şema
([olist_schema.sql](olist_schema.sql)) ile 14 DML, 14 DDL ve 7 sorgu ([olist_workload.py](olist_workload.py))
bizim: bu mağazayı işleten bir ekibin yazacağı türden migration'lar ve veri düzeltmeleri. Tüm sonuçlar:
[results/olist.md](results/olist.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 7/7 |
| DML satır, medyan q-error | 1,05 (en kötü 4,23; %71'i 2 kat içinde) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 14/14, 14/14, 14/14 |
| Cascade satırları (D2, D10, D13) | 2.020 / 1.815 · 2.505 / 1.862 · 3 / 5 |
| Süre, medyan oran: varsayılan → kalibre | DML 10,7 → 2,5 kat, DDL 6,3 → 2,9 kat; hiçbir kalibre tahmin gerçeğin altında değil |

- **Dört büyük satır hatasının dördü de planlayıcının, araç her birini işaretliyor.** D8 (`state = 'SP' AND
  city = 'sao paulo'`: şehir eyaleti belirliyor) ve D9 (`payment_type = 'voucher' AND installments = 1`)
  2,4 ve 2,0 kat düşük, D5 (`review_score = 1 AND message IS NULL`) 2,5 kat yüksek tahmin edildi; üçü de
  `CORRELATED_PREDICATES` aldı. D7 (`delivered > estimated`, planlayıcının sabit 1/3'ü) 4,2 kat yüksekti ve
  `COLUMN_COMPARISON_ESTIMATE` aldı. Güven seviyeleri `high` kaldı: güven istatistiklerin ne kadar taze
  olduğunu, notlar koşulun türünü anlatır.
- **Cascade, ebeveyn başına ortalama çocuk satır sayısından tahmin ediliyor.** D13, ortalaması yaklaşık 3 iken
  5 çocuk satırı olan tek bir siparişi siliyor; 3 tahmin edildi. D10 `unavailable` siparişlerin müşterilerini
  siliyor; bu siparişlerin kalemi yok, bunu bir ortalama bilemez, tahmin 1,3 kat yüksek çıktı.
- **Buradaki süreler milisaniye düzeyinde** (en büyük tablo 68 MB), bu yüzden süre oranları TPC-H'dekinden
  daha gürültülü; ama aynı yönü gösteriyor: varsayılanlar bu makinede çok temkinli, `pg_stat_statements`
  ile kalibre edilen hızlar tahmini yaklaşık 3 kat içine getiriyor.

## Büyük gerçek veri: Instacart

[Instacart Market Basket](https://www.kaggle.com/datasets/psparks/instacart-market-basket-analysis) veri seti
aynı şeyleri büyük bir tabloda sınıyor: `order_products` 33,8 milyon satır (heap 1,4 GB, indekslerle 2,1 GB),
`orders` 3,4 milyon. Süreler burada milisaniye değil saniye. Veri bu depoda yok;
`python benchmarks/run_benchmark.py --dataset instacart --data-dir <klasör>` çalıştırın. Şema
([instacart_schema.sql](instacart_schema.sql)) ile 12 DML, 12 DDL ve 6 sorguluk iş yükü
([instacart_workload.py](instacart_workload.py)) bizim. Tüm sonuçlar: [results/instacart.md](results/instacart.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 6/6 |
| DML satır, medyan q-error | 1,07 (en kötü 16,1, D6, işaretli) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 12/12, 12/12, 12/12 |
| Süre, medyan oran: varsayılan → kalibre | DML 11,8 → 2,4 kat, DDL 5,1 → 3,7 kat |

**Cascade tahmininde gerçek bir hata buldu; düzeltildi.** Üst satır başına alt satır sayısı, alt satırların alt
kolonun `n_distinct` değerine bölünmesiyle bulunuyordu. Bu tabloda ANALYZE `n_distinct(order_id)`'yi örnekten
374–394 bin tahmin ediyor (PostgreSQL 18'de üç çalıştırma), gerçek değer 3.346.083; istatistik hedefi 1000'de
2,20 milyon, 10000'de 2,57 milyon. Yani her siparişin 9,9 değil 87 kalemi olduğu varsayılıyordu:

| İfade | Cascade satırları: önce → şimdi | Gerçek |
|---|---:|---:|
| D11 `DELETE FROM orders WHERE order_id BETWEEN 1 AND 20000` | 2.014.922 → 189.460 | 198.113 |
| D4 `DELETE FROM orders WHERE user_id = 1` | 2.707 → 306 | 70 |
| D1 `DELETE FROM orders WHERE eval_set = 'test'` | 6.960.711 → 711.385 | 0 |

Tahmin artık, planlayıcının kendi join tahmini gibi, alt kolonun `n_distinct` değeri ile üst tablonun satır
sayısından büyük olana bölüyor (bu 20.000 sipariş için planlayıcının tahmini 191.698 alt satır). D1 ve D11
🔴'dan 🟡'ya indi. D1 hâlâ çok uzak ve istatistikle düzeltilemez: `test` siparişlerinin hiç kalemi yok.
Eski, yüksek değer yalnızca alt satırı olan üst satırlar etkileniyorsa doğrudur; bu yüzden ikisi 2 kattan fazla
farklıysa `CASCADE_FANOUT_RANGE` notu onu `ALTER TABLE ... SET (n_distinct = ...)` düzeltmesiyle birlikte verir,
yüksek risk eşiğini aşıyorsa `CASCADE_MAY_BE_HIGHER` 🟡 verir.

- **D6** (`order_number = 1 AND days_since_prior_order IS NULL`: ikisi de "ilk sipariş" demek) 16 kat düşük
  tahmin edildi ve `CORRELATED_PREDICATES` aldı. Kalibre süresi (0,38 sn) gerçeğin (0,78 sn) altında kalan tek
  süre oldu, çünkü satır sayısı düşüktü.
- **D3** (MCV listesinde olmayan nadir bir ürün) 7 kat yüksek: planlayıcı MCV dışındaki bir değeri diğerlerinin
  ortalamasıyla tahmin eder.

## Uzun metinli gerçek veri: StackSample

[StackSample](https://www.kaggle.com/datasets/stackoverflow/stacksample) veri seti (Stack Overflow soru ve
cevaplarının %10'u) uzun metin içerir: `questions` 1,27 milyon satır (1.244 MB heap, gövdeler TOAST'ta),
`answers` 2,0 milyon (1.363 MB), `tags` 3,8 milyon. Veri bu depoda yok; `python benchmarks/run_benchmark.py
--dataset stacksample --data-dir <klasör>` ile çalıştırın. Şema ([stacksample_schema.sql](stacksample_schema.sql))
ve 10 DML, 10 DDL, 5 sorgudan oluşan iş yükü ([stacksample_workload.py](stacksample_workload.py)) bizimdir. Tüm
sonuçlar: [results/stacksample.md](results/stacksample.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 5/5 |
| DML satırları, medyan q-error | 1,04 (en kötü 1,66, D5 `ILIKE '%…%'`) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 10/10, 10/10, 10/10 |
| TOAST güncellemeleri (D2, D9) ve yeniden yazımlar (M4, M6) | her temkinli değer gerçeğin üstünde |

**İndeks oluşturma süresinde gerçek bir hata buldu, düzeltildi.** İndeks oluşturma yalnızca tablo boyutuyla
hesaplanıyordu; bu yüzden aynı tablodaki her indeks, neyi indekslerse indekslesin, aynı değeri alıyordu:

| İfade | Gerçek | Önce: varsayılan / kalibre | Şimdi: varsayılan / kalibre / beklenen |
|---|---:|---:|---:|
| M2 `questions` üzerinde GIN `to_tsvector('english', body)` | 78,7 sn | 24,9 / **6,9** | 425,7 / 246,0 / 61,5 |
| M1 `questions` üzerinde GIN `to_tsvector('english', title)` | 3,8 sn | 24,9 / 23,5 | 33,4 / 20,1 / 5,0 |
| M3 B-tree `tags (tag)` | 1,8 sn | 3,2 / **0,9** | 6,8 / 3,5 / 0,9 |
| M9 B-tree `answers (parent_id, score)` | 0,46 sn | 27,3 / 25,8 | 12,2 / 5,6 / 1,4 |

Önceden iki temkinli değer gerçek sürenin altındaydı (kalın): M2'ninki 11 kat, çünkü 1,4 KB'lık gövdeleri
tsvector'a ayrıştırmak bu işin çoğunu oluşturuyor (yalnızca kolon üzerinde `to_tsvector` 47 sn sürdü). Artık
indeks oluşturma, tablo taraması artı indekslenen değerler üzerindeki iştir (B-tree: satır × (anahtar genişliği +
16 bayt); GIN: satır × kolonların `avg_width` değerinin iki katı) ve her birinin kendi hızı vardır: bu makinede
B-tree girdileri 74 MB/sn, GIN değerleri 30 MB/sn. Artık her varsayılan ve kalibre değer gerçek sürenin
üstünde. Bu iş yükünün dışında `questions (score)` üzerindeki bir hash indeksi (50 farklı değer) 69 sn sürdü;
hash ve diğer türler tablo boyutuna dayalı değeri korur ve modellenmediklerini söyler. Instacart ve Olist'in
indeks oluşturmaları yeniden çalıştırılmadı (verileri silinmişti); Instacart'ın M3'ünde yeni varsayılan değer
gerçek 6,7 sn'ye karşı ~52 sn (önce: 28,6 sn).

M10 (`ALTER COLUMN body TYPE varchar`) iş yükümüzde yeniden yazım olarak etiketlenmişti; araç metadata dedi ve
haklıydı (uzunluksuz text → varchar ikili uyumludur). Q3'ün 140.553'lük q-error'ü planlayıcınındır (`GROUP BY`
içinde `date_trunc`), gölgede ve canlıda aynıdır.

## İlişkili kolonlu gerçek veri: 2015 ABD uçuş gecikmeleri

[2015 Flight Delays and Cancellations](https://www.kaggle.com/datasets/usdot/flight-delays) veri seti 5,8 milyon
uçuş içerir (902 MB heap) ve kolonları birbirine bağlıdır: iptal nedeni yalnızca iptal edilen uçuşlarda vardır,
kalkış ve varış gecikmeleri birlikte hareket eder, bir havayolu çoğunlukla kendi merkezlerinden uçar. Veri bu
depoda yok; `python benchmarks/run_benchmark.py --dataset flights --data-dir <klasör>` ile çalıştırın. Şema
([flights_schema.sql](flights_schema.sql)) ve 12 DML, 12 DDL, 6 sorgudan oluşan iş yükü
([flights_workload.py](flights_workload.py)) bizimdir. Tüm sonuçlar: [results/flights.md](results/flights.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 6/6 |
| DML satırları, medyan q-error | 3,85 (planlayıcının kendisi: ilişkili kolonlar) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 12/12, 12/12, 12/12 |
| Süre, medyan oran: varsayılan → kalibre | DML 7,8 → 3,3 kat, DDL 5,5 → 3,8 kat |

**İki gerçek hata buldu, düzeltildi.**

1. *İlişkili bir tahminin ne kadar düşük olabileceği.* Planlayıcı koşulların seçiciliklerini çarpar; araç tahminin
   en çok 5 kat düşük olabileceğini söylüyordu. Burada çok daha fazlaydı: 5 kat bu satır sayılarının hiçbirine
   ulaşmadı ve D1'in üst süre değeri gerçek sürenin altında kaldı:

   | İfade | Tahmin → gerçek satır | Kalibre / üst değer / gerçek (sn), önce → şimdi |
   |---|---:|---:|
   | D1 `origin_airport = 'JFK' AND airline = 'B6'` | 4.366 → 40.455 (9 kat) | 0,18 / 0,9 → 0,17 / 3,8 / 1,78 |
   | D2 `cancelled = 1 AND cancellation_reason = 'B'` | 766 → 48.851 (64 kat) | 1,90 / 9,5 → 1,85 / 3,7 / 0,63 |
   | D3 `arrival_delay > 120 AND departure_delay > 120` | 2.249 → 101.955 (45 kat) | 1,97 / 9,9 → 1,90 / 6,3 / 3,11 |
   | D12 `month = 10 AND origin_airport ~ '^[0-9]'` | 38.364 → 486.165 (13 kat) | 3,6 / 18 → 3,3 / 20,5 / 1,15 |

   Tüm koşulları sağlayan satırlar, en seçici koşulu tek başına sağlayanlardan fazla olamaz; planlayıcı tek bir
   koşulu o kolonun istatistiğinden iyi tahmin eder. Artık her eşitlik ya da aralık koşulu tek başına `EXPLAIN`
   edilir ve en küçük tahmin üst değer olur. Üst süre değeri artık yalnızca satırlarla büyüyen kısmı çarpar:
   satırları bulan tam tarama dahil tüm değeri çarpmak D2'ye gerçek 0,63 sn için 122 sn vermişti.
2. *BRIN ve hash aynı hızı paylaşıyordu.* İkisi de diğer indeks türlerinin hızını kullanıyordu. BRIN 902 MB'ı
   0,27 sn'de, hash 9,3 sn'de oluşturdu; BRIN çalışmasından kalibre edilen hash değeri 1,1 sn çıktı, yani 9 kat
   düşük. BRIN oluşturma artık bir tablo taramasıdır ve kalibrasyon örneği vermez (her satırı kontrol eden bir
   taramadan hızlı okur: tarama örneği olarak kalibre M7 indeks değerini gerçeğin altına düşürdü). Öğrenecek başka hash
   oluşturma olmadığından hash varsayılan değerde kalır: 9,1 sn için 18 sn.

Her temkinli DDL değeri gerçek sürenin üstünde. Planlayıcının fazla tahmin ettiği yerlerde fazla tahmin kalıyor:
D5 (`distance > 2000 AND air_time < 200`: 323.949 tahmin, 2 gerçek), D9 (`IN (SELECT ...)`: 6 kat yüksek) ve
değeri tablonun tüm satırlarını sayan kısmi indeks M10 (0,24 sn için 10,9 sn).

## Bağımlı sayılar ve zaman damgaları içeren gerçek veri: NYC taksi yolculukları

[NYC sarı taksi yolculuklarının](https://www.kaggle.com/datasets/elemento/nyc-yellow-taxi-trip-data) Ocak ve Şubat
2016 bölümü: 22,3 milyon yolculuk, 3,3 GB heap (indekslerle 4,2 GB). Ücretler mesafeyi ve tarife kodunu izler (JFK
yolculuğunun sabit ücreti 52 dolar), bırakış zamanı alış zamanını dakikalarla izler, GPS'i olmayan yolculuklarda
iki koordinat da 0'dır. Veri bu depoda yok; iki aylık CSV ile
`python benchmarks/run_benchmark.py --dataset taxi --data-dir <klasör>` çalıştırın. Şema
([taxi_schema.sql](taxi_schema.sql)) ve 12 DML, 12 DDL, 6 sorgudan oluşan iş yükü
([taxi_workload.py](taxi_workload.py)) bizimdir. Tüm sonuçlar: [results/taxi.md](results/taxi.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 6/6 |
| DML satırları, medyan q-error | 29 (planlayıcının kendisi: bağımlı koşullarda 56, 57 ve 60 kat) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 12/12, 12/12, 12/12 |
| Süre, medyan oran: varsayılan → kalibre | DML 6,3 → 4,8 kat, DDL 8,3 → 3,6 kat |

**İki gerçek hata buldu, düzeltildi.**

1. *Tek bir sık değerdeki hash indeksi.* M9 önce `CREATE INDEX ... USING hash (ratecode_id)` idi: yolculukların
   %97'sinin tarife kodu 1. 2,5 saat sonra `pg_stat_progress_create_index` 22.288.907 satırdan 1.988.358'ini
   işlenmiş gösteriyordu ve ifade iptal edildi. Tablo boyutuna dayalı değer ~66 sn idi. Hash indeksi eşit
   anahtarları tek kovaya koyar ve her ekleme, bir sayfada yer bulana kadar o kovanın taşma zincirini birincil
   sayfadan başlayarak yürür (`_hash_doinsert`, src/backend/access/hash/hashinsert.c); belgeler hash indekslerini
   en çok "unique, nearly unique data or data with a low number of rows per hash bucket" için uygun sayar
   ([hash-index.html](https://www.postgresql.org/docs/18/hash-index.html)). PostgreSQL 18'de 6 değerli tek kolonla
   ölçüldü: 160 bin satır 0,94 sn, 320 bin 2,8 sn, 640 bin 12,2 sn; 1.000 değer 640 bin satırda 0,7 sn sürdü. Model
   artık `pg_stats`'tan (bir değerin satırları)² başına ~2·10⁻¹⁰ sn ekliyor ve bunu alt sınır olarak veriyor:
   burada ~26 saat (gerçek oluşturma daha da yavaştı, 430 MB'lık kova zinciri shared buffers'a sığmadı). Dayanak
   B-tree ya da sık değeri dışlayan kısmi indeks öneriyor. M9 artık alış zamanı üzerinde bir hash indeksi (değer
   başına az satır): gerçek 23,9 sn, tahmin 66,8 sn.
2. *Tek kolondaki aralığın uçları ayrı ayrı sınırlanıyordu.* D6'da `pickup >= '08:00' AND pickup < '09:00' AND
   dropoff < '09:00'` var. Her uç tek başına tablonun yaklaşık yarısını tutuyor; bu yüzden ilişkili koşul sınırı
   5.802 tahmin için 10 milyon satır oldu (gerçek: 15.592): 0,15 sn için 1.323 sn üst süre ve yanlış bir
   `ESTIMATE_MAY_BE_LOW`. Bir kolonun koşulları artık birlikte tahmin ediliyor: üst değer 1,3 sn.

Sınır bağımlı koşullarda tuttu: D1 (`ratecode_id = 2 AND fare_amount = 52`, 56 kat düşük), D2 (57 kat) ve D11
(`pickup_longitude = 0 AND pickup_latitude = 0`, 60 kat) kalibre değerleri gerçek sürenin altındaydı (D1: 12,4 sn
için 10,3 sn), üst değerleri üstündeydi (56,9 sn).

Kalanlar:

- M3, iki `numeric` kolon üzerinde B-tree, kalibre değerini aşmıştı (gerçek 29,3 sn, kalibre 22,3 sn): numeric
  karşılaştırmak, hızın öğrenildiği zaman damgalarından daha çok CPU harcıyor. **Sonradan düzeltildi:** model her
  `numeric` ve metin anahtar kolonu için bayt ekliyor. Yeniden çalıştırmada M3 18,0 sn sürdü, kalibre değer
  42,2 sn (tipik 17,7 sn). O çalıştırmada M4 sırasında bilgisayar uykuya geçti; sonraki süreler kullanılmadı,
  buradaki tablolar ilk çalıştırmadandır.

  | B-tree anahtarı, 8 milyon satır, PostgreSQL 18 | Saniye (iki ölçüm) |
  |---|---:|
  | integer / bigint / timestamp | 1,2-1,4 |
  | numeric (rastgele / az farklı değer) | 2,5-2,7 / 3,2-3,3 |
  | iki numeric, az farklı değer | 5,5-5,6 |
  | 12 karakterlik metin, en_US.utf8 | 6,4-6,6 |
  | aynısı, `COLLATE "C"` | 1,7-1,8 |
- Güvenli yöndeki fazla tahminler: `dropoff < pickup` (D8) planlayıcının sabit 1/3'ünü alıyor, 67 satır için
  7,4 milyon; `payment_type IN (SELECT ... 'Dispute')` (D12) bir ödeme türünün ortalama payını, 27.792 için
  3,7 milyon. 23 Ocak kar fırtınasında (D5) histogramın beklediği 160.953 yerine 78.133 yolculuk vardı.

## Uzun metin ve jsonb içeren gerçek veri: Yelp

[Yelp Open Dataset](https://www.kaggle.com/datasets/yelp-dataset/yelp-dataset) 7 milyon yorum (4,5 GB heap,
indeksler ve TOAST ile 5,3 GB), 2 milyon kullanıcı ve jsonb nitelikli 150.000 işletme içerir. JSON dosyaları önce
CSV'ye çevrilir; `users.friends` (3 GB kullanıcı kimliği) yerine yalnızca sayısı yüklenir. Veri bu depoda yok;
`python benchmarks/run_benchmark.py --dataset yelp --data-dir <klasör>` ile çalıştırın. Şema
([yelp_schema.sql](yelp_schema.sql)) ve 12 DML, 12 DDL, 6 sorgudan oluşan iş yükü
([yelp_workload.py](yelp_workload.py)) bizimdir. Tüm sonuçlar: [results/yelp.md](results/yelp.md).

| Ölçüt | Sonuç |
|---|---|
| Gölgede ve canlıda aynı plan | 6/6 |
| DML satırları, medyan q-error | 1,12 (en kötüsü planlayıcının kendisi: ilişkili iki aralıkta 302 kat) |
| DDL işi (gölge / kurallar) ve kilit seviyesi | 12/12, 12/12, 12/12 |
| Süre, medyan oran: varsayılan → kalibre | DML 1,9 → 2,4 kat, DDL 15,7 → 3,9 kat |

**Bir gerçek hata buldu, düzeltildi.** D1,
`IN (SELECT business_id FROM yelp.business WHERE city = 'Philadelphia' AND state = 'PA')` içindeki işletmelerin
yorumlarını günceller. Şehir eyaleti belirler; planlayıcı iki seçiciliği çarptı ve alt sorgunun 3.347 işletmesi
gerçekte 14.567 çıktı: UPDATE'in tahmini 967.517 satır için 151.115 oldu. Hiçbir not bunu söylemedi, çünkü ilişkili
koşullar ifadenin kendi WHERE'inde değil alt sorgudaydı; süre varsayılan hızlarla bile gerçeğin altında kaldı
(49,2 sn için 37,4 sn; kalibre 16,8 sn). Alt sorgunun koşulları artık ifadeninkiler gibi sınırlanıyor:
`CORRELATED_PREDICATES` onları adlandırıyor ve üst değer gerçek 46,7 sn için 64 sn.

İfade düzeyindeki sınır diğerlerinde tuttu: D3 (`review_count > 1000 AND fans > 100`) 302 kat düşüktü ve kalibre
değeri 0,34 sn için 0,22 sn idi, ama üst değer (0,42 sn) kapsadı; D2 (tek yıldızla bir LIKE, 8 kat düşük: 23 sn için
100 sn) ve D9 da öyle.

Kalanlar:

- D11 (`user_id IN (SELECT user_id FROM yelp.users WHERE review_count > 3000)`): birkaç kullanıcı binlerce yorum
  yazıyor, planlayıcı kullanıcı başına yorumu ortalama sayıyor. Tahmin 16.646 satır için 554 oldu ve not çıkmadı;
  varsayılan değer (2,0 sn) gerçek 0,31 sn'yi kapsadı, kalibre değer (0,27 sn) kapsamadı.
- M3, tam metin GIN indeksi (`to_tsvector('english', text)`), modelin kolon genişliği olarak saydığı bir CPU işi:
  tahminden 55 kat hızlı oluşan bir jsonb GIN indeksinden öğrenilen kalibre değer 3,2 sn için 1,0 sn oldu.
  Varsayılan değer (23 sn) kapsadı.
- Fazla tahminler: `md5(text)` ifade indeksi 32 baytlık özet yerine metnin genişliğiyle sayılıyor (10,5 sn için
  267 sn), jsonb GIN indeksi jsonb'nin genişliğiyle (0,24 sn için 23 sn). Bu tablonun heap'i sıcak önbellekte
  yaklaşık 5 GB/sn okunuyor; varsayılan tarama hızı (150 MB/sn) burada 30 kat yavaş, kalibrasyon bunu 4 kata indiriyor.

## Eşzamanlı yük altında: TPC-H SF 1

`run_benchmark.py --load N`, her ifade ölçülürken canlı sunucunun ayrı bir veritabanında N pgbench istemcisi
çalıştırır (yerleşik TPC-B benzeri betik: okuma, güncelleme, ekleme;
[pgbench](https://www.postgresql.org/docs/18/pgbench.html)); veri ölçek 50'de 750 MB. İstemciler sunucunun 16
CPU'sunu, diskini, WAL'ını ve 1 GB shared buffers'ını paylaşır, tablolarını değil. Snapshot ve tahminler yük
başlamadan alınır. Aynı gün, aynı makine: [sf1-load0.md](results/sf1-load0.md) (yüksüz), [sf1-load8.md](results/sf1-load8.md),
[sf1-load32.md](results/sf1-load32.md).

| Arka plan | İşlem hızı | Yüksüze göre yavaşlama: medyan | p90 | En kötü | Varsayılan değer ≥ gerçek | Sessiz geçmişten kalibre değer ≥ gerçek | Sessiz geçmişten kalibre üst değer ≥ gerçek |
|---|---:|---:|---:|---:|---:|---:|---:|
| 8 istemci | 1.749 tps | 1,2 kat | 1,6 kat | 1,8 kat (D11) | 15/16 | 15/16 | 16/16 |
| 32 istemci | 4.965 tps | 1,6 kat | 2,0 kat | 2,9 kat (D10) | 15/16 | 13/16 | 16/16 |

50 ms ve daha uzun ifadeler; yalnızca metadata değiştiren DDL'ler dışarıda.

- **Üst değer tuttu, ana değer her zaman tutmadı.** Sessiz bir sunucunun geçmişinden, snapshot'ın uyguladığı payla
  kalibre edilen ana değer 32 istemcide üç ifadede gerçek sürenin altında kaldı: D3 (6,5 sn için 5,8 sn), D7
  (101,4 sn için 28,9 sn) ve D10 (4,1 sn için 2,8 sn). D3 ve D10 yüksüzken kapsanıyordu; paylarını yük tüketti.
  Üçünü de kapsayan üst değer (26,2 sn, 241,7 sn, 7,2 sn), o da yük için değil, belirsiz satır tahminleri için
  var. Üst değeri olmayan bir ifadenin yalnızca hız payı var: bir tarama olan M8'de 1,2 kat kaldı. Modele yük
  çarpanı eklenmedi.
- **En çok DML ve taramalar yavaşladı.** 32 istemcide, pgbench ile WAL ve buffer için yarışan UPDATE ve DELETE'ler
  yüksüz sürelerinin 0,9–2,9 katı (medyan 1,8), tablo taramaları 1,6–1,7 katı, indeks oluşturma ve yeniden
  yazmalar 1,1–1,3 katı sürdü.
- **D7'nin ıskası yükten değil.** Yüksüzken de hem varsayılan hem kalibre ana değerin üstünde (sessizde 65,8 sn;
  tahminler 38,6 sn ve 28,9 sn).
- **Her yük düzeyi bir kez ölçüldü.** 8 istemcide 16 ifadenin 5'i yüksüz halinden hızlıydı (D8 0,6 kat); küçük
  farklar gürültüdür.
- Ölçülmeyenler: makinenin CPU sayısını aşan yük (en ağırı 16 CPU'da 32 istemci), başka makinelerle paylaşılan
  disk ve uzun işlemlerin arkasında kilit beklemeleri (yukarıdaki kilit benchmark'ına bakın).

## Soğuk önbellek: Instacart (kısmi)

Yukarıdaki tüm çalıştırmalar sıcak önbellekteydi. Bu çalıştırma her ölçülen ifadeden önce önbellekleri boşalttı:
PostgreSQL'in shared buffers'ını `pg_buffercache_evict_all()` ile, Docker makinesinin sayfa önbelleğini
`drop_caches` ile (`run_benchmark.py --cold`). Yalnızca shared buffers'ı boşaltmak yetmez: 1,5 milyon satırlık
bir tarama ondan sonra 31 ms, ikisinden sonra 242 ms sürdü. Disk yine yerel NVMe'ydi; Docker Desktop disk hızını
güvenilir biçimde kısamıyor, yavaş bir bulut diski süreleri daha da uzatır.

**Çalıştırma tamamlanmadı.** D10'da (büyük bir `UPDATE ... FROM`) Docker'ın sanal makinesi kapandı ve makinedeki
tüm container'lar onunla birlikte durdu. Nedeni bilinmiyor: her ifadeden önceki ayrıcalıklı önbellek boşaltma ya
da D10'un bellek baskısı. Sonuç dosyası yazılmadı; aşağıdaki 17 ifade (50 ms'den uzun, yalnızca katalog
değişikliği olmayan) çalıştırmanın günlüğünden alındı ve sıcak çalıştırmanın tahminleriyle
(`results/instacart.json`) karşılaştırıldı. Önemli olan da bu durum: hızlar sıcak bir geçmişten öğrenilmiş,
deploy soğuk bir sunucuda.

| # | Soğuk (sn) | Sıcak (sn) | Yavaşlama | Temkinli / soğuk | Beklenen / soğuk |
|---|---:|---:|---:|---:|---:|
| D1 | 7,95 | 7,86 | 1,0× | 1,35 | 0,67 |
| D2 | 7,81 | 8,73 | 0,9× | 1,01 | 0,50 |
| D3 | 1,36 | 0,66 | 2,1× | 1,44 | 0,72 |
| D4 | 0,17 | 0,21 | 0,8× | 1,58 | 0,79 |
| D5 | 2,23 | 1,13 | 2,0× | 1,26 | 0,63 |
| D6 | 2,08 | 0,81 | 2,6× | 0,20 | 0,10 |
| D7 | 5,69 | 2,91 | 2,0× | 1,38 | 0,69 |
| D8 | 1,90 | 0,47 | 4,1× | 0,45 | 0,23 |
| D9 | 0,07 | 0,03 | 2,3× | 0,97 | 0,49 |
| M2 | 2,91 | 3,05 | 1,0× | 3,40 | 0,85 |
| M3 | 6,69 | 6,70 | 1,0× | 1,34 | 0,33 |
| M4 | 2,16 | 1,67 | 1,3× | 1,60 | 0,40 |
| M5 | 0,19 | 0,15 | 1,3× | 2,96 | 0,74 |
| M6 | 22,32 | 19,99 | 1,1× | 3,95 | 0,99 |
| M7 | 0,25 | 0,12 | 2,1× | 2,57 | 0,64 |
| M9 | 0,45 | 0,34 | 1,3× | 7,33 | 1,83 |
| M11 | 5,15 | 3,07 | 1,7× | 1,92 | 0,48 |

- Soğuk önbellek medyanda 1,3 kat, en fazla 4,1 kat (D8) yavaştı. Büyük yeniden yazımlar ve indeks oluşturma
  (M3, M6) neredeyse değişmedi: bunları okuma değil yazma sınırlıyor.
- **Temkinli değer 17 ifadenin 14'ünde tuttu.** Altında kalanlar: D6 (satırlar 16 kat düşük, işaretli), D9 (0,97;
  70 ms) ve D8 (0,45). D8 gerçek bir kaçırma: soğukta 4 kat yavaş, payın karşıladığından fazla.
- **D8 neden kaçtı, düzeltme.** Önbellekler bir kez boşaltıldıktan sonra PostgreSQL 18'de `EXPLAIN (ANALYZE,
  BUFFERS)`: bir Nested Loop `orders`'ı (196 MB, 25.024 sayfa) tarıyor ve `order_products`'ı indeksle 5.474 kez
  arıyor. Sıralı tarama okumalar için 4 ms bekledi; indeks aramaları 11.221 sayfayı tek tek okudu ve 6,9 sn'nin
  5.954 ms'sini bekledi (okuma başına 0,53 ms). Sıcakken aynı ifade 0,45 sn sürdü. Süre modelinde bu okumaların
  maliyeti yoktu. Artık bir soğuk önbellek değeri ekleniyor: planlayıcının 6.272 araması × (1 indeks sayfası +
  satırlar sıralı durduğu için 1 tablo sayfası) = 12.544 okuma; okuma başına 0,53–1 ms ile 11–17 sn.
- **Beklenen değer 17 ifadenin 1'inde tuttu** (soğuk sürenin 0,10–0,99'u). Sıcak bir geçmişten öğrenildiği için
  ifadenin sıcak önbellekte süreceği zamandır. Soğuk bir sunucuda alt değer olarak okuyun; risk seviyesi bu yüzden
  temkinli değeri kullanır.
- Ölçülmeyenler: D10–D12 ve soğuk hızlarla leave-one-out kalibrasyon.

## Sınırlar

- **Veri dbgen değil ve üniform.** Gerçek veritabanlarında eğik dağılımlar ve ilişkili kolonlar daha sık
  görülür. D7, bu durumda hatanın planlayıcının hatası kadar büyüyebileceğini gösteriyor. Araç planlayıcıyı
  düzeltmiyor; yalnızca onun tahminini canlıya dokunmadan alıyor. Çarpık ve ilişkili veri ayrıca ölçüldü
  (yukarıda) ve altı gerçek veri setinde: Olist (190 MB), Instacart (2,4 GB), StackSample (3,2 GB), 2015 ABD uçuş
  gecikmeleri (1,2 GB), Yelp (6,2 GB) ve NYC taksi yolculukları (4,2 GB).
- **Tek makine.** Süreler tek makinede ölçüldü. Eşzamanlı yük altında (pgbench, 16 CPU'da en çok 32 istemci)
  ifadeler en çok 2,9 kat yavaşladı; kalibre üst değerler tuttu, ana değerler her zaman tutmadı; soğuk önbellek Instacart'ın bir bölümünde
  ölçüldü. İkisi de gerçek bir canlı iş yükü değil.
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
scan_mb_per_s = 820
index_key_mb_per_s = 40
rewrite_mb_per_s = 120
dml_rows_per_s = 47000
```

Bu değerlerle süre tahminleri bu makinede yaklaşık 2 kat fazla tahmin yönünde kalır. Değerleri canlıya benzer
bir donanımda ölçmek en doğrusudur; benchmark'ı bir canlı kopyasında (staging) çalıştırmak önerilir.
