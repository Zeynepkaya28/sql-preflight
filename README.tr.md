# SQL PreFlight

**Türkçe** · [English](README.md)

Bir SQL ifadesi canlı (production) PostgreSQL veritabanına ulaşmadan **önce**, canlıdaki
etkisini canlı veriye dokunmadan simüle eden araç.

- **IDE modu:** Geliştirici canlıya elle sorgu çalıştırmadan önce etki raporu alır.
- **CI modu:** Pull request'teki yeni sorgular ve migration'lar analiz edilir, riskli
  değişiklikler engellenir.

## Hızlı başlangıç: GitHub Action

Her pull request'teki SQL dosyalarını kontrol eder, raporu PR'a yorum olarak yazar ve 🔴 riskte kontrolü
düşürür. Başlamak için veritabanı erişimi ya da gizli değişken gerekmez. `.github/workflows/sql-preflight.yml` olarak kaydedin:

```yaml
name: SQL PreFlight
on:
  pull_request:
    paths: ["**.sql"]
permissions:
  contents: read
  pull-requests: write   # rapor yorumu
jobs:
  preflight:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0   # PR'ın değiştirdiği dosyaları bulmak için
      - uses: Zeynepkaya28/sql-preflight@v0
        with:
          lang: tr         # Action'ın varsayılanı İngilizcedir
```

Bu en küçük kurulum SQL'i yalnızca ayrıştırır: sözdizimi hatalarını ve `WHERE` içermeyen `DELETE` gibi ifadeleri
yakalar, neyi analiz edemediğini raporda söyler. **Kilitler, etkilenen satırlar, süreler ve güvenli alternatifler
için** canlının şema ve istatistiklerinden alınmış bir
[snapshot](#preflight-snapshot--canlıdan-şema--istatistik-al) gerekir (`snapshot: yol/snapshot.json`); tam iş
akışları onun nasıl güncel tutulacağını gösterir. Tüm girdiler ve tam iş akışları: [GitHub Action](#github-action).

Komut satırında: `pip install sql-preflight`, ardından `preflight check migration.sql`.

## Canlıya erişim ve doğruluk

> **Canlıdan ne okunur?** Bağlantı her zaman salt-okunurdur, araç yazma yapmaz. Varsayılan olarak yalnızca
> katalog ve istatistikler okunur, tablo satırları okunmaz. Bunun ötesine geçen üç özellik var, hepsi de
> ancak siz seçerseniz çalışır:
> - `--dsn` ile (`--shadow` olmadan) `check` ve `ci`, bir de `shadow-verify`, canlıda düz `EXPLAIN` çalıştırır. EXPLAIN ifadeyi çalıştırmaz, ama planlama sırasında ifadenin tablo
>   kilitlerini alır ve bazı fonksiyonları değerlendirebilir ([ayrıntılar](#--dsn-ile-explain-canlıda-ne-olur)).
> - `preflight rollback`, yedeklemek için ifadenin değiştireceği satırları okur
>   ([ayrıntılar](#preflight-rollback--geri-alma-betiği)).
> - `check --verify-data`, verinin yeni kısıta uyup uymadığını (NULL, tekrar eden değer, ebeveyni olmayan
>   satır) canlıda sayar. Yalnızca sayı döner, satır değeri dönmez; ama tabloyu baştan sona okur
>   ([ayrıntılar](#canlıda-saymak---verify-data)).
>
> Snapshot, `pg_stats`'ın tablolardan örneklediği değerleri içerir. Adı **ya da örneklenen değerleri** kişisel
> veri gibi görünen kolonlar (e-posta, telefon, TC kimlik, IBAN, kart numarası, IP adresi, adres, password,
> token, ...) otomatik ayıklanır; diğerlerini `--redact` ayıklar. Parola vb. içeriyor gibi görünen fonksiyon,
> view ve trigger tanımları raporlanır. Bkz.
> [güvenlik modeli](#güvenlik-modeli).

> **Durum: 7 / 7 aşama tamamlandı.** Ayrıştırma, metadata snapshot'ı, etki ve kilit analizi, gölge
> veritabanı, plan karşılaştırma, migration analizi, 🟢 / 🟡 / 🔴 risk skoru, CI entegrasyonu, VS Code
> eklentisi, geri alma betiği ve **değerlendirme benchmark'ı** ([benchmarks/RESULTS.tr.md](benchmarks/RESULTS.tr.md)).

**Değerlendirme özeti** (tek bir sentetik TPC-H biçimli veri seti, SF 1, 6 milyon satır, tek makine; sınırlar
[benchmarks/RESULTS.tr.md](benchmarks/RESULTS.tr.md#sınırlar) içinde):

- Gölge veritabanı 9/9 sorguda canlıyla aynı planı üretti.
- Çarpık (Zipf) veride satır tahminlerinin medyan q-error'u 1,07 oldu. Eşzamanlı yük altında iş parçacıkları
  tam olarak DDL kilidi tuttuğu kadar bekledi. Yalnızca metadata değiştiren bir DDL'in önündeki açık bir işlem
  onları `lock_timeout` olmadan 3,0 sn, `lock_timeout` ile 0,56 sn bekletti
  ([ayrıntılar](benchmarks/RESULTS.tr.md#çarpık-veri-ve-eşzamanlı-yük)).
- Satır tahmini q-error medyanı 1,05, en kötü değeri 4,5; en kötü sonuç, planlayıcının da yanıldığı ilişkili
  kolonlarda çıktı. Gerçek veride (herkese açık Olist e-ticaret veri seti) medyan 1,05 oldu; 2 kat ve daha fazla
  sapan dört tahminin her biri nedenini söyleyen bir not taşıyordu
  ([ayrıntılar](benchmarks/RESULTS.tr.md#gerçek-veri-olist-e-ticaret)). 34 milyon satırlık Instacart tablosunda da
  medyan 1,07 oldu; büyük tablolarda cascade tahminlerinin 10 kat yüksek çıktığını gösterdi, bu düzeltildi
  ([ayrıntılar](benchmarks/RESULTS.tr.md#büyük-gerçek-veri-instacart)).
- DDL'in yapacağı iş gölgeyle 13/13 doğru belirlendi (kurallarla 10/13); kilit seviyeleri de 13/13 doğru.
- Gölgede başarılı olmak, ifadenin canlı veride de başarılı olacağını kanıtlamaz: gölge tablolar boştur,
  veriye bağlı hatalar (NULL, tekrar eden değer) istatistikten tahmin edilir; `check --verify-data` ile
  canlıda sayılabilir.
- Süre tahminleri yerleşik varsayılanlarla güvenli yönde ama 3–15 kat fazla. Bu yüzden snapshot, mümkünse
  canlının kendi hızlarını `pg_stat_statements`'tan ölçer (orada yeterli örnek yoksa tarama hızını
  `pg_stat_io`'dan) ve tahminler bu hızlarla yapılır. Benchmark'ta bu, DML tahmininin medyanını gerçek
  sürenin 5,7 katından 2,3 katına indirdi (DDL 6,0 → 4,2 kat).

Yalnızca **PostgreSQL 18** desteklenir.

## Dil

Mesajlar, raporlar ve üretilen SQL yorumları Türkçe ve İngilizcedir. Komut satırı, dili Türkçe olan bir bilgisayarda
Türkçe, diğerlerinde İngilizce çıkar (0.4.62'ye kadar hep Türkçeydi). Seçmek için:

```bash
preflight --lang en check migration.sql        # tek komut için
export PREFLIGHT_LANG=en                       # ortam değişkeni (--help metinleri de bununla değişir)
```

ya da `.preflight.toml` içinde `lang = "en"`; GitHub Action'da `lang` girdisi. Öncelik: `--lang` >
`PREFLIGHT_LANG` > `lang` > varsayılan. Varsayılan, komut satırında bilgisayarın dilidir (Windows'ta görüntüleme dili,
diğerlerinde `LC_ALL`, `LC_MESSAGES`, `LANG`); GitHub Action'da İngilizce, VS Code eklentisinde editörün dilidir. Not kodları (ör. `LONG_BLOCKING_LOCK`), JSON alan adları ve rapor yapısı
iki dilde de aynıdır.

## Kurulum

Python 3.12+ gerekir.

```bash
pip install sql-preflight
```

Paket 0.4.40'tan itibaren [PyPI'da](https://pypi.org/project/sql-preflight/); derleme kaydı doğrulanabilir
(aşağıda). Komutun adı `preflight`.

ya da container imajı (linux/amd64, linux/arm64):

```bash
docker run --rm -v "$PWD:/work" ghcr.io/zeynepkaya28/sql-preflight check migration.sql --snapshot snapshot.json
```

Gölge veritabanı (`--shadow`) için imaj, ana makinenin Docker'ı üzerinden kardeş container başlatır.
Bunun için Docker soketini bağlayın ve soketin grubunu ekleyin. İmaj root olmayan bir kullanıcıyla
çalışır.

> ⚠️ **Docker soketini bağlamak container'a ana makinede root'a eşdeğer yetki verir:** sokete erişebilen her
> şey ayrıcalıklı bir container başlatabilir. Bunu yalnızca güvendiğiniz bir imajla (digest ile sabitleyin,
> derleme kaydını doğrulayın) ve bunun kabul edilebilir olduğu bir makinede ya da CI runner'ında yapın.
> `--shadow` olmadan imajın sokete ihtiyacı yoktur.

```bash
docker run --rm -v "$PWD:/work"   -v /var/run/docker.sock:/var/run/docker.sock --group-add "$(stat -c %g /var/run/docker.sock)"   ghcr.io/zeynepkaya28/sql-preflight check migration.sql --snapshot snapshot.json --shadow
```

İmaj bir container içinde çalıştığını algılar ve gölgeye container IP'si üzerinden bağlanır (ana makinenin
`127.0.0.1`'i container'dan görünmez). Uzak bir Docker'da (`DOCKER_HOST=tcp://docker:2375`) o adres
kullanılır.

**Doğrulama:** PyPI paketi ve imaj, sürüm etiketinden GitHub Actions'ta derlenir ve Sigstore ile imzalı
derleme kaydı taşır:

```bash
gh attestation verify sql_preflight-0.4.65-py3-none-any.whl --repo Zeynepkaya28/sql-preflight
gh attestation verify oci://ghcr.io/zeynepkaya28/sql-preflight:0.4.65 --repo Zeynepkaya28/sql-preflight
```

Geliştirme için: `pip install -e ".[dev]"`.

Yerelde hiçbir şey kurmadan denemek için depoyu **GitHub Codespaces**'te (*Code* → *Codespaces*) ya da bir
VS Code dev container'ında açın: `.devcontainer/` CLI'yi geliştirme bağımlılıklarıyla ve bir Docker sunucusuyla
kurar; `--shadow` ve tüm testler orada çalışır.

> **Windows notu:** `psycopg-binary` DLL'leri uzun yollarda yüklenemiyor
> (`DLL load failed ... çok uzun`). Sanal ortamı kısa bir yola kurun
> (ör. `C:\venvs\preflight`) ya da Windows'ta uzun yol desteğini açın.

## Kullanım

### `preflight check` — SQL dosyasını analiz et

```bash
preflight check sorgu.sql                                   # yalnızca ayrıştırma
preflight check sorgu.sql --snapshot snapshot.json          # + etki ve kilit analizi (canlıya bağlanmaz)
preflight check sorgu.sql --dsn "postgresql://preflight_ro@db/prod"   # + EXPLAIN satır tahminleri
preflight check sorgu.sql --snapshot snapshot.json --search-path app,public --json
cat sorgu.sql | preflight check -                           # standart girdiden
```

| Girdi | Ne yapılır |
|---|---|
| yalnızca dosya | Ayrıştırma |
| `--snapshot` | + FK cascade ağacı, trigger'lar, kilitler, DDL süre tahmini. WHERE'li DML için satır sayısı **bilinmiyor** olarak raporlanır |
| `--dsn` | + canlıda düz `EXPLAIN` ile satır tahmini (snapshot verilmezse canlıdan alınır) |
| `--snapshot` + `--shadow` | + satır tahmini **gölge veritabanında** (canlıya hiç bağlanmaz; Docker gerekir). Script'teki DDL'ler sırayla gölgeye uygulanır, **gerçekte ne yaptıkları ölçülür** ve sonraki ifadeler yeni şemaya göre tahmin edilir |
| `--shadow --queries kritik.sql` | + verilen sorguların planları script öncesi / sonrası karşılaştırılır; gerilemeler risk skoruna katılır |

Önerilen CI / migration kontrolü:

```bash
preflight check migration.sql --snapshot snapshot.json --shadow --queries kritik_sorgular.sql
```

Her ifade için raporlanan alanlar:

| Alan | Açıklama |
|---|---|
| `statement_type`, `category` | `UPDATE` / `dml`, `ALTER TABLE` / `ddl`, `SELECT` / `query` … |
| `tables_read`, `tables_written` | Alt sorgular, JOIN'ler, CTE'ler ve CTE içindeki yazma işlemleri dahil |
| `where`, `has_where` | WHERE koşulu, en üst seviyedeki `AND` parçalarına bölünmüş, kullanılan kolonlarla |
| `ddl` | İşlem türü, hedef tablo, `ALTER TABLE` alt komutları (tip, default, `NOT VALID`, FK aksiyonu …), indeks seçenekleri (`CONCURRENTLY`, partial …) |
| `row_locking` | `FOR UPDATE SKIP LOCKED` gibi satır kilidi ifadeleri |
| `notes` | Aracın **tam analiz edemediği** veya dikkat gerektiren durumlar |

`notes` içindeki her kayıt makine tarafından okunabilir bir `code` ve seçili dilde bir `message`
içerir. Örnekler:

| Kod | Ne zaman |
|---|---|
| `NO_WHERE_CLAUSE` | `UPDATE`/`DELETE` (CTE içinde olsa bile) WHERE içermiyor |
| `DATA_MODIFYING_CTE` | Ana ifadenin yanında `WITH` içinde başka yazma işlemleri var |
| `DYNAMIC_CODE` | `DO` bloğu — okunabilen kilitleri listelenir, etkilediği satır sayısı ve süresi tahmin edilmez |
| `FUNCTION_BODIES_NOT_ANALYZED` | Kullanıcı tanımlı fonksiyon çağrısı — okunabilen kilitleri listelenir, etkilediği satır sayısı ve süresi tahmin edilmez |
| `EXPLAIN_ANALYZE_EXECUTES` | `EXPLAIN ANALYZE` ifadeyi gerçekten çalıştırır |
| `PARAMETERS_PRESENT` | `$1` gibi parametreler: seçicilik genel varsayımlarla tahmin edilecek |
| `UNCLASSIFIED_STATEMENT` | Bu sürümün ayrıntılı tanımadığı ifade türü |

### Etki analizi (`impact`)

- **Etkilenecek satırlar:** Planlayıcının tahmini (`EXPLAIN`, parametreli sorgularda
  `GENERIC_PLAN`), tablo büyüklüğüne oranı, erişim yolu (Seq Scan / Index Scan) ve bir
  **güven seviyesi** (`high` / `medium` / `low` / `unknown`) gerekçeleriyle birlikte verilir.
  Gerekçe örnekleri: istatistikler eski (son ANALYZE'dan beri %20'den fazla satır değişmiş),
  tablo hiç ANALYZE edilmemiş, WHERE kolonu için istatistik yok, parametre değerleri bilinmiyor.
- **FK cascade ağacı:** `ON DELETE/UPDATE CASCADE / SET NULL / SET DEFAULT` zincirleri özyinelemeli
  izlenir. Alt satır sayısı, planlayıcının join tahmini gibi üniform dağılım varsayılarak tahmin edilir: alt
  satırlar, alt kolonun `n_distinct` değeri ile üst tablonun satır sayısından büyük olana bölünür. Büyük tablolarda
  ANALYZE örnekten `n_distinct`'i eksik sayar (34 milyon satır: gerçek 3,35 milyon, tahmin ~0,39 milyon) ve
  yalnızca ona bölmek cascade'leri 10 kat yüksek çıkarıyordu. İkisi 2 kattan fazla farklıysa
  `CASCADE_FANOUT_RANGE` yüksek değeri (yalnızca alt satırı olan üst satırlar etkileniyorsa doğrudur) ve gerçek
  `n_distinct`'in nasıl verileceğini söyler; bu değer yüksek risk eşiğini aşıyorsa `CASCADE_MAY_BE_HIGHER` 🟡
  verir. İfade üst anahtarları belirtiyorsa (`WHERE id = 1`, `IN (...)`) doğrudan alt satırlar planlayıcıyla tam o
  anahtarlar için tahmin edilir, böylece çarpık veride sıcak bir üst satır doğru sayılır.
  `NO ACTION/RESTRICT` referansları **hata riski** olarak raporlanır (`FK_RESTRICT`).
  FK kolonunda indeks yoksa her silinen satır için alt tablonun tamamen tarandığı belirtilir
  (`FK_NOT_INDEXED`). PG18 `NOT ENFORCED` FK'ler etkisiz olarak gösterilir.
- **Trigger'lar:** Olay ve `UPDATE OF` kolonlarına göre eşleştirilir. `WHEN` koşulu olanlar
  "koşullu" işaretlenir. PL/pgSQL gövdeleri PostgreSQL'in PL/pgSQL parser'ıyla çözülür ve
  trigger'ın yazdığı tablolar bulunur, çağırdığı fonksiyonlar da izlenir; zincir 3 seviyeye kadar izlenir. Metni sabit olmayan dinamik SQL
  (`EXECUTE`), C/plpython gibi diller ve `RAISE EXCEPTION` ayrıca belirtilir.
- **İlişkili kolonlar:** `WHERE` birden fazla kolonu `AND` ile koşulluyorsa planlayıcı bunları bağımsız
  sayar; kolonlar ilişkiliyse gerçek satır sayısı çok daha yüksek olabilir (benchmark'ta 4,5 kat).
  `CORRELATED_PREDICATES` notu bunu söyler ve bu koşullara yardım eden genişletilmiş istatistiği önerir
  (PostgreSQL 18'de ölçüldü): eşitlik ve `IN` listeleri için `(dependencies)` (ölçümde tam doğru), koşullar
  arasında aralık (`<`, `>`, `BETWEEN`) varsa `(mcv)` (dependencies aralıklara uygulanmaz ve hiçbir şeyi
  değiştirmedi; `mcv` yaklaşık 2 kat yakına getirdi), `LIKE` gibi diğer koşullar için hiçbiri. Tahminin ne kadar
  düşük olabileceği: tüm koşulları sağlayan satırlar, en seçici koşulu tek başına sağlayanlardan fazla olamaz;
  bu yüzden her eşitlik ya da aralık koşulu tek başına tahmin edilir (düz bir `EXPLAIN`) ve en küçük tahmin üst
  değer olur. Tahmin kaynağı yoksa ya da yalnızca `LIKE` benzeri koşullar varsa 5 kat kullanılır. 2015 ABD uçuş
  gecikmelerinde tahminler 9, 45 ve 64 kat düşüktü; üst değer her birini kapsadı. Aynısı bir
  `kolon IN (SELECT ... FROM t WHERE ...)` alt sorgusunun koşulları için de yapılır; ifadenin satırları alt sorgununkileri
  izler (Yelp yorumları: 6,4 kat düşük, kapsandı). Üst değer yüksek risk eşiğini aşacaksa `ESTIMATE_MAY_BE_LOW` 🟡 verilir. Öneride `mcv`
  yoktur; bunu PostgreSQL 18'de ölçtük. `dependencies` her kombinasyonu doğru tahmin ediyor. `mcv`
  eklenince sonuç `ANALYZE` örneklemine bağlı kalıyor: MCV listesine giren kombinasyonlar doğru, girmeyenler
  istatistik hiç yokmuş gibi tahmin ediliyor (gerçek ~286 satır için 3). Canlıda zaten
  genişletilmiş istatistik varsa gölge onu kullanamaz (PostgreSQL 18 aktaramıyor); bu
  `EXT_STATS_NOT_IN_SHADOW` 🟡 olarak belirtilir.
- **İki kolonun karşılaştırılması:** `received > committed` gibi bir koşulun (benchmark D7) hiç istatistiği
  yoktur: planlayıcı eşitsizliğe sabit 1/3 verir, `a = b` eşitliğini kolonlar bağımsızmış gibi tahmin eder.
  Bunu hiçbir genişletilmiş istatistik düzeltmez (dependencies, mcv, ndistinct ve ifade istatistiği ölçüldü).
  `COLUMN_COMPARISON_ESTIMATE` notu bunu söyler; k tane böyle koşulda tahmin 3^k kata kadar düşük olabilir ve
  bu yüksek risk eşiğini aşacaksa `ESTIMATE_MAY_BE_LOW` 🟡 verilir. Başka bir tablonun kolonuyla karşılaştırma
  (`UPDATE ... FROM`) bir join'dir ve işaretlenmez.
- **Süre de buna uyar:** bu notlardan biri satır sayısının düşük olabileceğini söylüyorsa kilit süresine de daha
  yüksek bir değer eklenir (aynı çarpan: ilişkili koşullarda en seçici koşulun kendi tahmini, k karşılaştırmada
  3^k kat, en çok tablonun tamamı) ve dayanağında gösterilir. Yalnızca satırlarla büyüyen kısım çarpılır;
  satırları bulan tam tarama her durumda aynı sürer; bu değer kırmızı kilit süresi eşiğini aşıyorsa `LONG_ROW_LOCKS` 🟡 verir.
  Instacart benchmark'ında kalibre süresi gerçeğin altında kalan tek ifade böyleydi (D6: satırlar 16 kat düşük).
- **Asla sessizce "güvenli" denmez:** Tam analiz edilemeyen her durum `notes` içinde
  belirtilir ve `complete: false` olur.

### Kilit analizi (`locks`)

- Her tablo için alınacak kilit seviyesi ve nedeni, cascade/trigger/FK kontrolü kaynaklı
  dolaylı kilitler dahil. Dolaylı kilitler yalnızca satır etkilenirse alınacağı için
  `conditional` olarak işaretlenir.
- Bu kilit tutulurken bekleyecek işlemler (PG dokümantasyonundaki çakışma matrisi), satır
  kilitleri (`FOR UPDATE` / `FOR NO KEY UPDATE`) ve tahmini süre.
- **Kilit seviyeleri ölçülerek doğrulandı.** 66 farklı ifade PostgreSQL 18'de bir transaction
  içinde çalıştırılıp `pg_locks` ile karşılaştırılıyor (`tests/test_lock_catalog.py`). Her
  kuralın kaynağı raporda yer alır: `pg_locks` (ölçüldü), `docs` (transaction içinde
  çalışamayan `CONCURRENTLY` / `VACUUM` gibi ifadeler için dokümantasyon) veya `default`
  (ölçülmemiş `ALTER TABLE` alt komutları için belgelenmiş ACCESS EXCLUSIVE varsayımı). Ayrıca 5.600 ifade ve kısa betik, hem kilitler
  hem PostgreSQL'in reddettikleri için aynı şekilde çalıştırılıyor (`tests/test_against_postgres.py`); kalan farklar nedenleriyle orada listeli.
- **`CASCADE`'in neleri düşürdüğü** ve `CASCADE` yazılmadığında `DROP`'u neyin engellediği: view'lar, materialized view'lar, FK'ler, kolonlar ve varsayılan
  değerler, fonksiyonlar, publication'lar. Snapshot bunları `pg_depend`'den okur; betiğin oluşturduğu, adını değiştirdiği ve düşürdüğü nesneler izlenir.
  0.4.51'den önceki snapshot'larda bu bilgi yoktur: rapor eskisi gibi `DEPENDENTS_UNKNOWN` der. Yeni bir snapshot alın.
- **PostgreSQL'in reddedeceği ifadeler** çalıştırılmadan önce hata (🔴) olarak bildirilir: zaten var olan ya da olmayan bir nesne, bir view'ın veya anahtarın
  kullandığı kolon, benzersiz anahtarı olmayan FK, `INSERT`'te fazla ya da eksik değer, olmayan bir rol, tip, fonksiyon, tablespace ya da policy,
  başka bir bölümünkiyle çakışan bölüm sınırı, birleştirilen tablo ve view'ların hiçbirinde olmayan kolon, `INSERT`'te atlanan `NOT NULL` kolon, kolonun tipinde olmayan
  sabit (`'2025-02-30'`), aralarında operatör olmayan tiplerin karşılaştırılması (`text = integer`), ne gruplanan ne de
  aggregate içinde olan kolon, boolean olmayan koşul, ifadesi `IMMUTABLE` olmayan generated kolon, eklendiği transaction içinde kullanılan yeni enum değeri,
  bu tipler için var olmayan bir fonksiyon, dönüşüm ya da operatör (`upper(5)`), erişim yönteminin kolonun tipi için operatör sınıfı olmayan indeks, olmayan bir depolama parametresi,
  bir ayara alamayacağı bir değer verilmesi (`SET lock_timeout = '5sec'`), `COPY` ya da `VACUUM`'da olmayan bir seçenek,
  `EXECUTE`'a yanlış sayıda değer verilmesi, bitmiş bir savepoint ya da cursor, açık bir cursor'ın okuduğu tablonun değiştirilmesi, `READ ONLY` transaction içinde yazma,
  miras alınan bir kolonun ya da kısıtın değiştirilmesi, unique indeksi olmayan bir materialized view için `REFRESH ... CONCURRENTLY`, `WITH NO DATA` ile oluşturulmuş bir
  materialized view'ın okunması, betikteki bir nesnenin kullandığı tipin ya da fonksiyonun düşürülmesi, yalnızca üst tabloda yapılabilen bir değişikliğin bölümde yapılması, ... Etkisi bilinmeyen bir ifadeden (`DO`, `CALL`, volatile fonksiyon) sonra
  bu yalnızca uyarıdır. Hata olmaması ifadenin başarılı olacağı anlamına gelmez. Denetlenmeyenler: satırlara bağlı her şey (yinelenen değerler, `NULL`'lar, FK değerleri),
  yetkiler, fonksiyonların gövdeleri, eklentilerin fonksiyonları, encoding adları, bir foreign server'a ya da collation'a bağlı nesneler, jsonpath'lerin içeriği, bir view'ın altındaki `NOT NULL`
  kolonlar, değeri metin olan ayarlar ve metin bölüm sınırlarının sırası. 0.4.54'ten önceki snapshot'larda rollerin, tiplerin, aggregate'lerin, tablespace'lerin ve policy'lerin adları ile view'ların
  kolonları yoktur; bunlar hakkında bir şey bildirilmez. 0.4.56'dan önceki snapshot'larda birbirine uymayan tipler
  (`TYPE_MISMATCH`) yalnızca uyarıdır. 0.4.63'ten önceki snapshot'larda bulunmayan bir tablo yalnızca uyarıdır (`TABLE_NOT_IN_SNAPSHOT`), bulunmayan bir şema bildirilmez. 0.4.64'ten önceki
  snapshot'larda collation, dil, foreign server ve wrapper, access method, extended statistics ve text search nesnelerinin adları yoktur. Yeni bir snapshot alın.
- **Betiğin hata vermeden bozduğu fonksiyonlar** (`FUNCTION_BREAKS`): PostgreSQL, metin olarak yazılmış bir gövdenin neleri kullandığını izlemez. Bir tabloyu,
  kolonu, sequence'i veya fonksiyonu düşürmek ya da adını değiştirmek başarılı olur, fonksiyon ise bir sonraki çağrısında hata verir. Rapor bu fonksiyonları ve onları
  trigger olarak çağıran tabloları adlandırır. Tam okunamayan bir gövde (dinamik SQL, başka diller) o adı içeriyorsa bildirilir (`FUNCTION_MAY_BREAK`).
  Görülmeyenler: alanları artık uymayan bir değişkene `SELECT *` ve çalışma anında oluşturulan adlar.
- **View üzerinden yazma**, alttaki tabloya kadar izlenir: satırları, trigger'ları, FK'leri ve kilitleri. View'ın `INSTEAD OF` trigger'ları ve rule'ları da izlenir;
  view'ın izin vermediği bir yazma hatadır (`VIEW_NOT_UPDATABLE`). 0.4.52'den önceki snapshot'larda gereken bilgi yoktur: yazma "belirlenemedi" kalır. Yeni bir
  snapshot alın. Betiğin kendisinin oluşturduğu ya da değiştirdiği view'lar için de böyledir.
- **Betiğin adını değiştirdiği ya da taşıdığı tip** de izlenir: eski adla oluşturulan yeni tipin kendi etiketleri vardır, henüz hiçbir kolonu yoktur.
- **Betiğin adını değiştirdiği ya da başka şemaya taşıdığı tablo**, raporda satırlarını, boyutunu, FK'lerini, trigger'larını, sequence'lerini ve publication'larını
  yeni adıyla korur; canlıdaki `EXPLAIN` ise canlıdaki adı kullanır. İfadenin kullandığı ad canlıda başka bir tablonunsa
  (`ALTER TABLE t RENAME TO t_old; ALTER TABLE t_new RENAME TO t`, `t_new`'i betik oluşturduysa) canlıya bir şey sorulmaz: satır sayısı "belirlenemedi" kalır.
- **İfadenin adını anmadan çalıştırdığı fonksiyonlar**, okudukları ve yazdıkları tablolara kadar izlenir: kolon varsayılanları, `CHECK` kısıtları, domain'ler, üretilmiş
  kolonlar, indeks ifadeleri, bölümleme anahtarları ve trigger'ların `WHEN` koşulları ile bunların çağırdığı fonksiyonlar. Kilitleri "koşullu" işaretlenir. Okunamayan bir gövde
  (dinamik SQL, başka diller) ifadenin kilitlerini bilinmez yapar (`FUNCTION_LOCKS_UNKNOWN`); gate o zaman "geçebilirsiniz" demez. Gövdede ağır kilit alan ifadeler
  (`TRUNCATE`, `LOCK TABLE`, `REFRESH MATERIALIZED VIEW`, DDL), kilitledikleri bütün tablolarla listelenir ve gate'te sayılır (`STRONG_LOCK_IN_FUNCTION`). Eklentilerin ve C dilindeki
  fonksiyonların tablo kilitlemediği varsayılır; rapor bunlardan `VOLATILE` olanları adlandırır. Listelenmeyenler: row-level security policy'lerindeki fonksiyonlar (ifadeyi çalıştıran role bağlıdır).
- **Event trigger'lar**: Fonksiyonlarının kilitlediği tablolar, onları çalıştıran DDL ifadelerinde listelenir; betiğin oluşturduğu, kapattığı ya da düşürdüğü
  event trigger'lar da hesaba katılır. Eklentilere ait olanlar (`pgaudit`, ...) yalnızca adlandırılır. 0.4.53'ten önceki snapshot'larda bu bilgi yoktur; ilk DDL ifadesine
  `EVENT_TRIGGERS_NOT_CAPTURED` notu eklenir. `DO` bloğunun içindeki DDL'in onları çalıştırdığı hesaba katılmaz.
- **`DO` blokları, `CALL` ve volatile fonksiyonlar** okunur: ifadelerinin kilitlediği tablolar, arkalarındaki trigger'lar ve foreign key'lerle birlikte listelenir.
  Hangi dalın çalışacağı bilinmediği için gövdedeki her şey listelenir. İçerideki bir şema değişikliği kilitleriyle listelenir, ama sonraki ifadeler
  değişiklikten önceki şemaya göre değerlendirilir (`CHANGES_NOT_FOLLOWED`). Dinamik SQL (bir değişkenin `EXECUTE` edilmesi), başka diller ve `search_path`'i ya da rolü değiştiren gövdeler okunamaz.
  Metni önceden belli olan bir `EXECUTE` ise herhangi bir ifade gibi okunur: bir sabit ya da sabitlerden `||`, `concat()`, `format()`, `quote_ident()` ve `quote_literal()` ile kurulan bir metin.
  `query_to_xml()`, `table_to_xml()` ve `ts_stat()` fonksiyonlarına metin olarak verilen sorgu da okunur; sabit değilse kilitler bilinmez sayılır.
- Ölçümle bulunan ve göz ardı edilmesi kolay bazı davranışlar:
  - Bir FK'yi kaldırmak (`DROP CONSTRAINT`, `DROP TABLE`) **referans verilen** tabloda da
    ACCESS EXCLUSIVE alır.
  - `ADD CONSTRAINT ... NOT VALID` tarama yapmaz ama yine ACCESS EXCLUSIVE alır (kısa süreli).
  - `CREATE TABLE ... PARTITION OF` ve `DETACH PARTITION` üst tabloda ACCESS EXCLUSIVE alır.
- **Script bağlamı:** `BEGIN … COMMIT` blokları izlenir; kilitler transaction sonuna kadar
  tutulduğu için blok bazında birleştirilir. `SET lock_timeout` yoksa ACCESS EXCLUSIVE
  kilitleri için kilit kuyruğu uyarısı verilir. `CREATE INDEX CONCURRENTLY` transaction
  içindeyse, `LOCK TABLE` dışındaysa hata olarak raporlanır.
- **Süre tahmini kabadır** (`confidence: low`). DDL için tablo boyutu bir throughput değerine bölünür,
  DML için satır sayısı bir satır/sn değerine bölünür; satırları bulmak için planın sıralı taradığı her
  tablonun tam okunması da eklenir. İndeks oluşturma, tablo taraması artı indekslenen değerler üzerindeki iştir:
  B-tree için satır × (anahtar genişliği + 16 bayt) indeks girdisi, ayrıca karşılaştırması
  daha yavaş olan her `numeric` anahtar kolonu için 32, her metin kolonu için 64 bayt (C sıralamasındaki metin
  hariç: `COLLATE "C"`, `text_pattern_ops`); GIN için satır × indekslenen kolonların
  genişliğinin iki katı (`pg_stats.avg_width` sıkıştırılmış boyuttur; oluşturma metni ayrıştırır). Bir ifade
  okuduğu kolonlarla sayılır. BRIN bir tablo taramasıdır. Tekrarlanan değerlerdeki hash indeksine bunların karesi
  de eklenir: her ekleme kovanın taşma zincirini yürür, n satırlı bir değer ~n² sayfa ziyareti tutar (NYC taksi
  yolculuklarında tek değerli 22 milyon satırda saatler sürdü); rapor bunu alt sınır olarak verir ve B-tree önerir.
  Diğer türler (hash, GiST, SP-GiST) tablo boyutuna dayalı değeri korur ve rapor
  bunların modellenmediğini söyler. StackSample'da 1,2 GB'lık bir tabloda iki tamsayı üzerindeki B-tree 0,44 sn,
  gövde üzerindeki GIN tam metin indeksi 72,6 sn sürdü; yalnızca tablo boyutu ikisine de aynı 25 sn'yi vermişti.
  Varsayılanlar bilerek temkinlidir: tarama 150 MB/sn, B-tree girdileri 15 MB/sn, GIN değerleri 5 MB/sn, diğer
  indeksler 50 MB/sn, yeniden yazım 40 MB/sn, DML 20.000 satır/sn. Benchmark'ta
  ([benchmarks/RESULTS.tr.md](benchmarks/RESULTS.tr.md)) gerçek süreler bu varsayımlara göre 3–15 kat daha kısa
  çıktı; ölçüm sıcak önbellekte ve eşzamanlı yük olmadan yapıldı. Bu yüzden varsayılan bir hızla hesaplanan süre
  üst sınır olarak gösterilir (`en çok ~…`); kilit riskinin gerekçesi de bunu ve canlının hızlarının nasıl
  verileceğini söyler. Risk seviyesi değişmez. Önünde benchmark'ta ölçülen hızların verdiği süre yazar: `hızlı bir
  sunucuda ~2 sn, en çok ~16 sn`. Bu değer (tarama 1.500 MB/sn, B-tree girdileri 75, GIN değerleri 30, diğer indeksler
  250, yeniden yazım 140 MB/sn, DML 70.000 satır/sn) NVMe diskli ve verisi bellekte olan bir sunucu içindir; tipik bir
  değerdir, alt sınır değildir: benchmark ifadelerinin yaklaşık yarısı daha uzun sürdü
  ([ayrıntılar](benchmarks/RESULTS.tr.md#4-süre-tahminleri-fazla-temkinli-315-kat-fazla)). Snapshot hızları canlının geçmişinden ölçtüyse rapor iki değer
  gösterir: `beklenen ~… (sıcak önbellekte)` geçmiş çalışmaların medyanıyla, `temkinli ~…` aşağıdaki paylarla hesaplanır
  (medyanın %50'si, yalnızca bir iki çalışma varsa %25'i). Beklenen değer bir sınır değil, tipik bir değerdir; risk
  seviyesi temkinli değere göre belirlenir. Beklenen değer, yoğun bir sunucuda genelde olduğu gibi verinin bellekte
  olduğunu varsayar: önbellekler boşken benchmark ifadeleri medyanda 1,3 kat, en fazla 4 kat uzun sürdü
  ([benchmarks/RESULTS.tr.md](benchmarks/RESULTS.tr.md), soğuk önbellek). 0.4.32'den önce alınmış snapshot'lar ve
  `.preflight.toml` değerleri tek değer verir.

  **Soğuk önbellek.** Plan satırları indeks aramalarıyla buluyorsa her arama bir indeks sayfasını ve satırların
  tablo sayfalarını tek tek okur. Veri bellekteyse bunun maliyeti yoktur; önbellek soğuksa her sayfa bir disk
  okumasıdır, sıralı tarama ise hızlı kalır (disk önceden okur). Rapor bu durumda `soğuk önbellekte ~N rastgele
  okuma × 1 ms: ~X sn'ye kadar` ekler. N, plandaki arama sayısıdır; satırlar indeks sırasıyla duruyorsa
  (`pg_stats.correlation`) arama başına bir tablo sayfası, değilse satır başına bir sayfa sayılır; tablo ve
  indeksin sayfa sayısını geçmez. Bir okumanın 1 ms sürdüğü varsayılır (`random_read_ms`; benchmark makinesinin NVMe
  diskinde 0,53 ms). Değer kırmızı kilit eşiğine ulaşırsa kilit gerekçesi bunu söyler (sarı); seviye değişmez.
  Benchmark'ta temkinli değerin soğuk süreyi kaçırdığı tek ifadeyi kapsadı (D8: soğukta 6,9 sn, temkinli 4,4 sn,
  soğuk önbellek değeri 11–17 sn).

  `preflight snapshot` canlının önbellek istatistiklerini de kaydeder; yetkisiz bir rol bunları okuyabilir. Her
  tablo ve indeksin bellekten okunma oranı `pg_statio_all_tables` / `pg_statio_all_indexes`'ten gelir (son
  istatistik sıfırlamasından beri, en az 1.000 blok isteği). Bunlarla rapor ikinci bir değer ekler: `geçmiş önbellek
  oranlarıyla (… 62%, … 83% bellekten) ~N okuma × 1 ms: ~X sn`. Yalnızca her tablonun geçmişte bellekte bulamayıp
  okuduğu sayfa payı sayılır (D8: 3.519 okuma, ~8 sn). Oradaki "okuma" işletim sisteminin önbelleğini de kapsadığı
  için değer temkinli tarafa kayar. `track_io_timing` açıksa `pg_stat_io`'dan ortalama okuma süresi de kaydedilir.
  Bu süre yalnızca `random_read_ms`'den yavaşsa kullanılır, çünkü işletim sistemi önbelleğinden ve önceden okumadan
  gelen okumaları da içerir (benchmark makinesinde 0,14 ms; rastgele bir okuma 0,53 ms). `track_io_timing` kapalıysa
  snapshot okuma süresinin varsayıldığını not eder.

  Kendi donanımınız için `.preflight.toml` içinde ayarlayın:

  ```toml
  [throughput]
  scan_mb_per_s = 800
  index_key_mb_per_s = 60       # B-tree: tablo taramasından sonra saniyede indeks girdisi (MB)
  gin_mb_per_s = 30             # GIN: saniyede indekslenen değer (MB)
  index_build_mb_per_s = 300    # diğer indeks türleri: saniyede tablo MB'ı
  rewrite_mb_per_s = 100
  dml_rows_per_s = 45000
  random_read_ms = 0.5
  ```

  **Otomatik ölçülür.** `pg_stat_statements` kuruluysa `preflight snapshot` (ve `--dsn`), bu hızları canlının
  geçmişteki `CREATE INDEX` / `ALTER TABLE` / büyük DML ifadelerinden `preflight calibrate` (aşağıda) ile aynı
  yöntemle ölçer ve snapshot'a yazar. En az 3 örnekli bir hız medyanın yarısı olarak kullanılır; yalnızca 1-2
  çalışmadan ölçülen hız (DDL'de sık görülür) medyanın dörtte biri olarak.
  Öncelik sırası: ayarlıysa `.preflight.toml` içindeki `[throughput]`, yoksa ölçülen hızlar, o da yoksa
  yukarıdaki varsayılanlar. Raporlarda her süre tahminin hangisine dayandığı yazar: `(canlıdan ölçüldü)`,
  `(.preflight.toml [throughput])` ya da `(varsayılan)`. `python benchmarks/run_benchmark.py --sf 1` de
  önerilen bir bölüm üretir. `check`, `ci` ve VS Code eklentisi aynı dosyayı okur. En az yetkili rolle ölçüm için
  `preflight setup-role --workload` gerekir (aşağıda); o olmadan snapshot'taki `THROUGHPUT_NOT_MEASURED` notu
  metinlerin görünmediğini söyler ve varsayılanlar kullanılır.

### Kilit kaç sorguyu bekletir? (`pg_stat_statements`)

Canlıda [`pg_stat_statements`](https://www.postgresql.org/docs/18/pgstatstatements.html) kuruluysa
snapshot, her tablo için saniyedeki okuma ve yazma sayısını da alır. Kilit analizi bunu kilit süresiyle
çarpar:

```
shop.users: ACCESS EXCLUSIVE kilidi ~40 sn boyunca saniyede ortalama 350 okuma ve yazma sorgusunu
bekletir: yaklaşık 14.000 sorgu (pg_stat_statements ortalaması, son 3 gün; yoğun saatlerde daha fazla).
```

- Hangi sorguların bekleyeceği kilit seviyesine göre belirlenir. `ACCESS EXCLUSIVE` okumaları ve
  yazmaları, `SHARE` (ör. `CREATE INDEX`) yalnızca yazmaları bekletir. `SHARE UPDATE EXCLUSIVE`
  (ör. `CREATE INDEX CONCURRENTLY`) ikisini de bekletmez.
- Bekleyecek sorgu sayısı riski etkiler: varsayılan olarak 500 ve üstü 🟡, 10.000 ve üstü 🔴.
  `.preflight.toml` içinde `[thresholds]` altında `blocked_queries_yellow` / `blocked_queries_red`
  ile ayarlanır. Kısa bir kilit bile çok yoğun bir tabloda 🔴 olabilir.
- **Sorgu metinleri saklanmaz.** Metinler yalnızca bellekte, hangi tablolara dokunduklarını bulmak için
  ayrıştırılır; snapshot'a yalnızca tablo başına sayılar yazılır. Testler, metindeki bir yorumun
  snapshot'a girmediğini doğrular.
- Hızlar `stats_since`'ten bu yana ortalamadır; yoğun saatlerde daha yüksektir. Sayaçlar yakın zamanda
  sıfırlandıysa `WORKLOAD_SHORT_WINDOW` notu eklenir. Kilit *alınmadan önce* uzun bir transaction'ın
  arkasında beklenen süre (kilit kuyruğu) istatistikten tahmin edilemez ve bu sayıya dahil değildir.
- `pg_stat_statements` yoksa `WORKLOAD_UNAVAILABLE` notu eklenir. Rol diğer kullanıcıların sorgularını
  göremiyorsa bu açıkça `WORKLOAD_HIDDEN` uyarısıyla belirtilir ve yük olduğundan düşük görünür.
  En az yetkili rol için `preflight setup-role --workload` kullanın (`preflight gate` için
  `--activity`). Bu seçenek iki fonksiyon ekler: biri yalnızca DML girdilerini (sorgu hızları), diğeri yalnızca
  geçmiş `CREATE INDEX` / `ALTER TABLE` / `VACUUM` / `CLUSTER` / `REINDEX` / `REFRESH` ve `UPDATE` / `DELETE`
  girdilerini süre ve satır sayılarıyla (ölçülen hızlar) döndürür. `pg_read_all_stats` vermez, böylece rol
  çalışan diğer sorguları (`pg_stat_activity`) göremez. Önceki bir sürümle kurulmuş rol, betik yeniden
  çalıştırılınca ikinci fonksiyonu da alır.

### Disk ve WAL

Her ifade için kaba bir ek disk ve WAL hacmi verilir (`RESOURCES` notu):

- **Tablo yeniden yazımı:** tablo ve indeksleri yeni dosyalara baştan yazılır; eski kopya COMMIT'e kadar
  silinmez. Ek disk ≈ tablonun toplam boyutu, WAL da aynı kadar (`wal_level` replica/logical ise).
- **İndeks oluşturma:** yeni indeksin boyutu (satır sayısı × indekslenen kolonların ortalama genişliği).
- **UPDATE:** her satırın yeni bir sürümü yazılır; eski sürümler VACUUM'a kadar yer kaplar.
  **DELETE:** yalnızca WAL.

WAL `max_wal_size`'ı aşacaksa `WAL_EXCEEDS_MAX_WAL_SIZE` uyarısı verilir: ek checkpoint'ler G/Ç yükünü
artırır ve replikalar geride kalır. Ek disk `[thresholds] disk_gb_yellow` (varsayılan 10 GB) değerini
aşarsa 🟡 verilir; boş alanı araç göremez, kontrol etmeniz gerekir. Tahminler testlerde gerçek WAL
ölçümünün (`pg_current_wal_insert_lsn` farkı) 4 katlık aralığında kaldı.

### `--dsn` ile EXPLAIN: canlıda ne olur?

`EXPLAIN` (ANALYZE **olmadan**) ifadeyi çalıştırmaz ve read-only transaction'da izin
verilir. Yine de canlı sunucuda şu yan etkileri vardır (PG18'de ölçüldü):

- Planlama sırasında ifadenin tablo kilitlerini alır; örneğin `EXPLAIN UPDATE` hedef tabloda
  ve indekslerinde ROW EXCLUSIVE alır. Her EXPLAIN ayrı ve kısa bir transaction'da çalışır, kilitler
  hemen bırakılır.
- EXPLAIN böyle bir kilidi beklerken (ör. tabloyu bir migration tutuyorsa), sonradan gelen çakışan kilit
  istekleri onun arkasında sıraya girer; tutulan kilitle çakışmayanlar bile (PG18'de test edildi). Bu yüzden
  EXPLAIN en fazla 100 ms bekler (`SET LOCAL lock_timeout`), 3 kez dener, sonra canlıdaki sorguları
  bekletmek yerine `ESTIMATE_FAILED` ("tablo meşgul") ile vazgeçer.
- Planlayıcı, sabit argümanlı IMMUTABLE fonksiyonları değerlendirebilir ve tahmini iyileştirmek
  için indeks uç değerlerini okuyabilir. Hiçbir satır istemciye dönmez.
- Yalnızca tek bir `SELECT/INSERT/UPDATE/DELETE/MERGE` ifadesi gönderilir; diğer her şey
  (çoklu ifade, DDL, `EXPLAIN ANALYZE`, `SELECT INTO`) reddedilir.

Bu yan etkileri istemiyorsanız `--dsn` yerine `--snapshot` kullanın. Aşama 3'teki gölge
veritabanı, satır tahminlerini canlıya hiç bağlanmadan yapacak.

### Migration analizi (`migration`)

Her DDL ifadesi için tabloda ne kadar iş yapıldığı (`metadata` / `scan` / `index_build` / `rewrite`)
belirlenir:

- **`--shadow` ile ölçülür.** İfade gölgede bir transaction içinde çalıştırılır. Yeni `relfilenode`
  oluşmuşsa tablo yeniden yazılmıştır, `pg_stat_xact_user_tables` sayaçları artmışsa tablo taranmıştır.
  Bu yöntemle PostgreSQL'in bu şemadaki **gerçek** davranışı görülür. Örneğin `varchar(50)→varchar(100)`,
  `varchar→text` ve `numeric(10,2)→numeric(12,2)` yeniden yazmaz; `int→bigint` ve ölçek değişimi yazar.
  Basit SQL fonksiyonları inline edildiği için VOLATILE işaretli olsalar bile DEFAULT'ta yeniden yazıma yol
  açmayabilir. Uygun bir `CHECK (x IS NOT NULL)` varsa `SET NOT NULL` taramayı atlar.
- **`--shadow` yoksa kurallarla tahmin edilir** ve rapor bunu `kurallarla tahmin` olarak belirtir.
  `ALTER COLUMN TYPE` için kurallar, kolonun snapshot'taki tipini yeni tiple karşılaştırır ve PostgreSQL 18'in
  tabloyu yeniden yazmadan yaptığı değişiklikleri bilir (ölçüldü): `varchar(n)`'den daha uzun bir
  `varchar`'a, `varchar`'a ya da `text`'e; `text`'ten `varchar`'a; `numeric(p,s)`'den `q ≥ p` olan
  `numeric(q,s)`'ye ya da `numeric`'e; `timestamp`, `timestamptz`, `time`, `timetz`, `interval`, `bit varying`
  için küçülmeyen bir hassasiyete ya da uzunluğa. Böyle bir değişiklik yine de uzun sürebilir: PostgreSQL, collation
  değişince kolonun indekslerini yeniden kurar (`COLLATE` yazılmazsa tipin varsayılanına döner); kolonu kullanan ifade
  indekslerini, kısmi indeksleri ve bölümlenmiş tabloların indekslerini her zaman yeniden kurar; kolonda CHECK kısıtı
  varsa tabloyu tarar. Bunlar indeks oluşturma ya da tarama olarak raporlanır. Kendi `COLLATE`'i olan bir indeks,
  PostgreSQL onu korusa da yeniden kurulacak sayılır; hangilerinin kurulduğunu `--shadow` ölçer.
  Tabloyu yeniden yazan bir değişiklik kolonun FK'lerini de iki yönde yeniden doğrular; süre, iki tablonun okunup
  eşleştirilmesini içerir (`FK_VERIFIED_AGAIN`). `ADD FOREIGN KEY` ve `VALIDATE CONSTRAINT` süresi de aynı şekilde
  hesaplanır; FK'yi ekleyen tablo küçükse süre indeks aramalarına göredir. Geri kalan her şey yeniden yazım sayılır: `USING` ifadesi,
  domain ya da dizi tipi, `timestamp → timestamptz` (yalnızca `TimeZone` UTC ise yeniden yazmaz) ve
  script'in daha önceki bir ifadesinin kolonlarını değiştirdiği (tip, ekleme, silme, yeniden adlandırma) bir
  tablodaki kolon.
- Kilit süresi tahmini ölçülen işe göre hesaplanır.

Bulgular ve **güvenli alternatifler**. Alternatif SQL'ler, ifadenin parse ağacı dönüştürülüp PostgreSQL'in
deparser'ıyla yeniden yazılarak üretilir; testlerde alternatiflerin kendileri de gölgede çalıştırılıp
gerçekten daha hafif oldukları doğrulanır:

| Kod | Sorun | Güvenli alternatif |
|---|---|---|
| `INDEX_NOT_CONCURRENT` | `CREATE INDEX` yazmaları bloklar | `CREATE INDEX CONCURRENTLY`; partition'lı tabloda `CREATE INDEX ... ON ONLY` + her partition'a `CONCURRENTLY` + `ALTER INDEX ... ATTACH PARTITION` |
| `DROP_INDEX_NOT_CONCURRENT` | `DROP INDEX` ACCESS EXCLUSIVE alır | `DROP INDEX CONCURRENTLY` |
| `FK_VALIDATION_SCAN`, `CHECK_VALIDATION_SCAN` | Kısıt eklerken tam tarama | `... NOT VALID` + `VALIDATE CONSTRAINT` (SHARE UPDATE EXCLUSIVE) |
| `NOT_NULL_SCAN` | `SET NOT NULL` tam tarama | PostgreSQL 18: `ADD CONSTRAINT ... NOT NULL col NOT VALID` + `VALIDATE CONSTRAINT` |
| `UNIQUE_INDEX_BUILD` | `ADD UNIQUE/PRIMARY KEY` indeksi kilit altında kurar | `CREATE UNIQUE INDEX CONCURRENTLY` + `... USING INDEX` |
| `TYPE_CHANGE_REWRITE` | Tip değişikliği tabloyu yeniden yazar | Expand/contract: yeni kolon, parça parça doldurma, kısa yeniden adlandırma |
| `TYPE_CHANGE_INDEX_REBUILD` | Tip değişikliği satırları korur ama indeksleri yeniden kurar (yeni collation, ifade / kısmi indeks, bölümlenmiş tablo) | Kolonun `COLLATE`'ini yazın ya da indeksleri değişikliğin dışında `CONCURRENTLY` kurun; indeks silinemiyorsa (kısıt, FK, replica identity, bölümlenmiş tablo) expand/contract |
| `TYPE_CHANGE_CHECK_SCAN` | Tip değişikliği kolonun CHECK kısıtlarını yeniden doğrular: tam tarama | Kısıtı aynı ifadede silip `NOT VALID` ekleyin + `VALIDATE CONSTRAINT` |
| `ADD_COLUMN_REWRITE` | Volatile default / STORED generated kolon | Varsayılansız ekle + `SET DEFAULT` + parça parça doldur; veya PG18 `VIRTUAL` generated kolon |
| `TABLE_REWRITE` | `VACUUM FULL`, `CLUSTER`, `SET LOGGED/TABLESPACE` | pg_repack / pg_squeeze veya bakım penceresi |
| `REFRESH_BLOCKS_READS`, `DETACH_BLOCKS`, `ATTACH_SCAN` | Materialized view / partition işlemleri | `CONCURRENTLY` varyantları, eşleşen CHECK kısıtı |
| `CASCADE_DROPS_FOREIGN_KEYS`, `CONSTRAINT_REFERENCED` 🔴 | FK'lerin dayandığı bir anahtarda `DROP CONSTRAINT`: `CASCADE` onları da düşürür ve tablolarını kilitler; `CASCADE` yoksa ifade hata verir | Önce FK'leri kısa bir `lock_timeout` ile tek tek düşürün |
| `DEPENDENTS_EXIST`, `COLUMN_IN_USE` 🔴 | Başka nesnelerin kullandığı bir şey `CASCADE` olmadan düşürülüyor ya da tipi değiştiriliyor: ifade hata verir | Adı verilen nesneleri önce, aynı transaction'da düşürün ya da değiştirin |
| `CASCADE_DROPS_DEPENDENTS` | `CASCADE`, adı verilen view, kolon ve diğer nesneleri de düşürür | Hâlâ gerekenleri yeniden oluşturun |
| `ALREADY_EXISTS`, `DOES_NOT_EXIST`, `WRONG_OBJECT_KIND`, `NO_UNIQUE_KEY`, `AMBIGUOUS_COLUMN`, `NOT_NULL_MISSING`, `INVALID_VALUE`, `TYPE_MISMATCH`, `PARTITION_BOUND`, `NOT_GROUPED`, `NOT_ALLOWED_HERE`, `COLUMN_STATE`, `NEW_ENUM_VALUE`, ... 🔴 | PostgreSQL bu şemayla ifadeyi reddeder | İfadeyi düzeltin; snapshot eskiyse yenisini alın |
| `DEFAULT_PARTITION_SCAN` | `ATTACH PARTITION` / `CREATE TABLE ... PARTITION OF` varsayılan partition'ı ACCESS EXCLUSIVE kilitler ve tarar | Varsayılan partition'a yeni aralığı dışlayan bir CHECK kısıtı |
| `ATTACH_BUILDS_INDEX`, `ATTACH_VERIFIES_FK` | `ATTACH PARTITION`, ebeveynin partition'da olmayan indekslerini kurar ve FK'lerini doğrular; bu sırada partition ACCESS EXCLUSIVE kilitlidir | Önce indeksleri `CONCURRENTLY` kurun ve aynı FK'yi partition'da doğrulayın |
| `CONCURRENT_INDEX_PARTITIONED`, `DETACH_CONCURRENTLY_DEFAULT` 🔴 | Partition'lı tabloda `CREATE INDEX CONCURRENTLY`; varsayılan partition varken `DETACH ... CONCURRENTLY` (ikisi de PostgreSQL'de hata verir) | Yukarıdaki `ON ONLY` adımları; kısa `lock_timeout` ile düz `DETACH` |
| `LOCK_TIMEOUT_MISSING` | `lock_timeout` olmadan ACCESS EXCLUSIVE | `SET lock_timeout = '5s'` + yeniden deneme |
| `BREAKING_CHANGE`, `DATA_LOSS` | Yeniden adlandırma, `DROP COLUMN/TABLE` | Expand/contract dağıtım sırası |

**Veriye bağlı hatalar.** Gölge tabloları boş olduğu için bu hatalar gölgede görünmez; bu yüzden
istatistiklerden tahmin edilir:

- `WILL_FAIL_NULLS`: `null_frac > 0` olan kolonda `SET NOT NULL` veya `PRIMARY KEY`.
- `WILL_FAIL_NOT_NULL`: Dolu tabloya varsayılansız `NOT NULL` kolon eklemek.
- `MAY_FAIL_NULLS`, `MAY_FAIL_NOT_NULL`: Aynı durumlar, tabloda satır olup olmadığı bilinmiyorsa (hiç analiz edilmemiş ya da betik daha önce değiştirmiş). Betiğin önce
  boşalttığı tablo (`TRUNCATE`, `WHERE`'siz `DELETE`) için ikisi de verilmez.
- `MAY_FAIL_DUPLICATES`: `n_distinct` değerine göre tekrar eden değerler varken `UNIQUE` eklemek.

#### Canlıda saymak (`--verify-data`)

İstatistikler bir örneklemdir. Kesin cevap için `check --dsn ... --verify-data`, ifade çalışmadan önce canlıda
sayar (`row_security = off` ile: bir row-level security politikası okuyan rolden satır gizleyecekse sayım eksik çıkmak
yerine hata verir ve bunu söyler; role `BYPASSRLS` verin ya da tablo sahibiyle çalıştırın):

| İfade | Sayılan |
|---|---|
| `SET NOT NULL`, `ADD PRIMARY KEY` | kolonun NULL olduğu satırlar |
| `ADD PRIMARY KEY`, `ADD UNIQUE`, `CREATE UNIQUE INDEX` | birden çok kez geçen anahtar değerleri; `NULLS NOT DISTINCT` ile tekrar eden NULL'lar da |
| `ADD FOREIGN KEY` (`NOT VALID` değilse) | `MATCH SIMPLE`: anahtarı tamamen dolu ve ebeveyni olmayan satırlar; `MATCH FULL`: ayrıca anahtarı kısmen NULL olan satırlar |
| `NOT VALID` bir yabancı anahtarın `VALIDATE CONSTRAINT`'i | aynısı; anahtarın kolonları, ebeveyni ve `MATCH` türü snapshot'tan |
| `ADD CONSTRAINT ad NOT NULL kolon` (PostgreSQL 18, `NOT VALID` değilse) | kolonun NULL olduğu satırlar, kalıtım alt tablolarınınkiler dahil |
| `NOT VALID` bir `NOT NULL` kısıtının `VALIDATE CONSTRAINT`'i | aynısı; kolon snapshot'taki kısıt tanımından |

Geleneksel kalıtım (`CREATE TABLE ... INHERITS`) PostgreSQL'in kontrol ettiği gibi sayılır: yabancı anahtar ebeveyn
tabloyu `ONLY` ile okur (yalnızca bir alt tabloda bulunan anahtar yok sayılır) ve yalnızca kendi tablosunun
satırlarını kontrol eder; alt tabloda tekrar eden bir `UNIQUE` / `PRIMARY KEY` değeri tekrar sayılmaz. `SET NOT
NULL` ve birincil anahtarın `NOT NULL`'u alt tablolara da uygulanır, bu yüzden onların satırları da sayılır;
ifade `ALTER TABLE ONLY` ise sayılmaz. Bölümlü tablonun kısıtları bölümlerini de kapsar. Bölümlü tabloda
`CREATE UNIQUE INDEX ... ON ONLY` satır okumayan, geçersiz bir indeks oluşturur: sayılmaz (`DATA_NO_CHECK`, bilgi);
veriyi her bölümün indeksi oluşturulurken kontrol eder.

- İhlal varsa `DATA_VIOLATES` 🔴 (ifade hata verir), yoksa `DATA_VERIFIED`.
- Script sayılan veriyi daha önce değiştiriyorsa (tabloda ya da yabancı anahtarda ebeveyn tabloda DML ya da
  `TRUNCATE`, FK cascade ve `TRUNCATE ... CASCADE` ile ulaşılan tablolar dahil; veriyi değiştiren bir
  `ALTER TABLE`; ebeveyne satır ekleyen ya da ebeveynden satır çıkaran `ATTACH` / `DETACH PARTITION` ve
  `INHERIT` / `NO INHERIT`; her yere yazabilen etkin bir trigger'ı
  ya da rule'u olan bir tabloya yazma, script'in oluşturduğu ya da açtığı trigger'lar dahil; herhangi bir ifadede,
  `SELECT fn()` dahil, `pg_catalog` dışındaki `VOLATILE` ya da volatility'si bilinmeyen bir fonksiyonun çağrılması
  (şemasız bir ad, `search_path`'teki herhangi bir şemada o adla `VOLATILE` bir fonksiyon varsa sayılır: burada
  bilinmeyen argüman tipleri onu yerleşik fonksiyona tercih ettirebilir);
  `SET session_replication_role`; bir `DO` bloğu, ...)
  sayım verinin şimdiki halini gösterir, ifadenin göreceği halini değil: ihlal yalnızca uyarıdır
  (`DATA_VIOLATES_NOW` 🟡), temiz sayım da `DATA_NOT_VERIFIED` 🟡 olur, asla `DATA_VERIFIED` değil.
- Aynı `ALTER TABLE`'ın tipini değiştirdiği bir kolondaki kontrol `DATA_NOT_VERIFIED` olur: PostgreSQL, yazılış
  sırası ne olursa olsun tip değişikliğini kısıttan önce uygular ve dönüşüm değerleri birleştirebilir (`numeric` →
  `integer` 1.2 ile 1.4'ü 1'e yuvarlar).
- **Sayım yalnızca yapıldığı anı anlatır.** Sonradan yazılan satırlar, migration çalışmadan önce kısıtı bozabilir;
  not, sayımın ne zaman yapıldığını söyler. Dağıtımdan hemen önce kontrolü yeniden çalıştırın ya da PostgreSQL'in
  kendisinin kontrol ettiği `NOT VALID` + `VALIDATE CONSTRAINT` yolunu kullanın.
- Yalnızca `count(*)` sonucu döner, satır değeri dönmez. Sorgular snapshot'taki (canlının kataloğundaki) tablo ve
  kolon adlarından, tanımlayıcı olarak tırnaklanıp kurulur; analiz edilen SQL'den hiçbir metin gönderilmez.
- Salt-okunur bağlantıda, her biri `lock_timeout=200ms` ve `--verify-timeout` (varsayılan 30 sn) ile çalışır.
  Zamanında bitmeyen kontrol `DATA_NOT_VERIFIED` 🟡 olur.
- Saymak tabloyu (ya da indeksi) baştan sona okur, canlıda I/O maliyeti vardır; bu yüzden varsayılan olarak kapalıdır.
  Aynı kontrol bir çalıştırmada bir kez sayılır ve bir çalıştırma en fazla `--verify-max-mb` (varsayılan 10 GB,
  snapshot'taki tablo boyutlarına göre) okur; bunu aşan kontroller çalıştırılmaz, `DATA_NOT_VERIFIED` olur.
- Sessizce geçmez: CHECK kısıtları, ifade ya da kısmi unique indeksler (analiz edilen script'teki ifadeleri canlıda
  çalıştırmak gerekirdi), kolon başına `COLLATE` ya da operatör sınıfı olan unique indeksler (eşitlikleri kolonun
  kendisinden farklı olabilir), `MATCH PARTIAL` ve snapshot'ta bulunmayan kolonlar `DATA_NOT_VERIFIED` 🟡 olarak
  raporlanır; betiğin adını değiştirdiği ya da yerine yenisini koyduğu tablolar, `EXCLUDE` kısıtları (operatörleri analiz edilen SQL'den gelir), diğer her kısıt türü, CHECK
  kısıtının ya da snapshot'ta olmayan (script'te daha önce eklenen) bir kısıtın `VALIDATE CONSTRAINT`'i
  ve domain'i kullanan bütün kolonları kontrol eden domain kısıtları (`NOT VALID` olmayan `ALTER DOMAIN ... ADD
  CONSTRAINT`, `VALIDATE CONSTRAINT`, `SET NOT NULL`) de öyle. Testler her cevabı PostgreSQL'in ifadeyle
  gerçekten yaptığıyla karşılaştırır; rastgele bir test (`tests/test_randomized_verify_data.py`) aynısını sabit
  tohumlarla rastgele tablolar (düz, kalıtım alt tablolu, bölümlenmiş), rastgele veri ve rastgele kısıtlar için yapar.
- En az yetkili rol sayamaz (tablolarda `SELECT` yetkisi yoktur): tabloları okuyabilen bir rol kullanın.

### Sequence taşması (integer anahtarlar)

Bir sequence ile beslenen kolon (`serial`, identity, `DEFAULT nextval(...)`), sequence'in `MAXVALUE` değeri ile
kolon tipinin sınırından (`integer`: 2.147.483.647) küçük olanına ulaşınca `INSERT` kabul etmez. Snapshot her
sequence'in sayacını okur (`pg_sequences.last_value`; satır verisi değil, sayaçtır). Böyle bir tabloya yazan ya
da onu değiştiren ifade şu bulguları alır:

- `SEQUENCE_OVERFLOW_RISK` 🔴 / `SEQUENCE_NEAR_LIMIT` 🟡: sequence sınırının `[thresholds]`
  `sequence_usage_red` (0.90) / `sequence_usage_yellow` (0.75) kadarını kullanmış; kalan değer sayısı ve çözüm
  (`bigint`'e geçiş; tabloyu yeniden yazar) gösterilir.
- `SEQUENCE_NOT_WIDENED` 🟡: **serial** bir kolonda `ALTER COLUMN id TYPE bigint` sequence'i `integer` bırakır
  (PostgreSQL 18.7'de doğrulandı), sınır değişmez; ayrıca `ALTER SEQUENCE ... AS bigint` gerekir. Identity
  kolonlarda sequence kolon tipini izler. Script'in herhangi bir yerindeki `ALTER SEQUENCE ... AS bigint` sayılır.
- `SEQUENCE_VALUE_UNKNOWN`: snapshot rolü sayacı okuyamadı (snapshot'ta `SEQUENCE_VALUES_NOT_VISIBLE`); analiz
  🟢 demek yerine bunu söyler. `setup-role` betiğindeki `preflight_stats.sequences()` fonksiyonu bunu çözer.

Analiz edilmeyenler: negatif artışlı sequence'ler, yalnızca uygulama kodundan kullanılan sequence'ler ve
snapshot ile deploy arasındaki büyüme.

### Mantıksal replikasyon (publication)

Snapshot publication'ları, tablolarını (`pg_publication_tables`) ve her tablonun replica identity'sini kaydeder.
[Dokümantasyona](https://www.postgresql.org/docs/18/logical-replication-publication.html) göre kullanılabilir
replica identity'si olmayan yayınlanan bir tablo, yayıncıda `UPDATE` / `DELETE`'i reddeder:

- `REPLICA_IDENTITY_MISSING` 🔴: böyle bir tabloda `UPDATE` / `DELETE` / `MERGE` **hata verir** (hiçbir satır
  eşleşmese bile; PostgreSQL 18.7'de doğrulandı). Script'te daha önce eklenen primary key ya da
  `REPLICA IDENTITY` hesaba katılır.
- `REPLICA_IDENTITY_REMOVED` 🔴: primary key'i / replica identity indeksini düşürmek ya da
  `REPLICA IDENTITY NOTHING`, tablodaki sonraki tüm `UPDATE` / `DELETE`'lerin hata vermesine yol açar.
- `PUBLISHED_TABLE_DDL` 🟡: yayınlanan tabloda kolon ekleme, silme, tip değiştirme, yeniden adlandırma (ya da
  tabloyu yeniden adlandırma). [DDL replike edilmez](https://www.postgresql.org/docs/18/logical-replication-restrictions.html):
  ekleyen değişiklikleri önce abonede, kaldıranları önce yayıncıda uygulayın.
- `REPLICA_IDENTITY_FULL`, `TRUNCATE_REPLICATED`: bilgi amaçlı.

`REPLICATION_LIMITS` analiz edilmeyenleri listeler: abone, script'teki `CREATE` / `ALTER PUBLICATION` ve FK
cascade / trigger ile başka tablolara yayılan `UPDATE` / `DELETE`'ler. Eski bir sürümle alınmış snapshot'ta bu
veriler yoktur (`OVERFLOW_REPLICATION_NOT_CAPTURED`).

### Transaction ID wraparound

Snapshot her tablonun ve veritabanının transaction ID / multixact yaşını (`age(relfrozenxid)`,
`mxid_age(relminmxid)`; katalog değerleri, her rol okuyabilir) ve tablo bazındaki `reloptions` dahil vacuum
freeze ayarlarını kaydeder. [Dokümantasyona](https://www.postgresql.org/docs/18/routine-vacuuming.html) göre:

- `ANTI_WRAPAROUND_VACUUM` 🟡: tablonun yaşı `autovacuum_freeze_max_age` (varsayılan 200M) ya da
  `autovacuum_multixact_freeze_max_age` (400M) değerini geçmiş. "To prevent wraparound" autovacuum çalışıyor ya
  da başlamak üzere ve çakışan bir kilit isteğiyle **kesilmez**. `SHARE UPDATE EXCLUSIVE` ya da daha güçlü kilit
  isteyen ifade (çoğu DDL, `CREATE INDEX CONCURRENTLY`) onu bekler; tablonun sorguları da ifadenin arkasında
  kuyruğa girer. Düz `INSERT` / `UPDATE` / `DELETE` çakışmaz ve işaretlenmez.
- `WRAPAROUND_FAILSAFE` 🔴: yaş `vacuum_failsafe_age` (1.6B) değerini geçmiş; VACUUM son çare modundadır.
- `WRAPAROUND_IMMINENT` 🔴 (tüm script): veritabanı wraparound noktasına 40M transaction'dan yakın; sunucu
  zaten uyarı veriyor ve 3M'nin altında yeni XID vermeyi reddeder.

Yaşlar snapshot anındakilerdir; deploy'a kadar artar. TOAST tabloları analiz edilmez. Eski bir sürümle alınmış
snapshot'ta yaşlar yoktur (`WRAPAROUND_NOT_CAPTURED`).

### Büyük UPDATE / DELETE: toplu çalıştırma

Etkilenecek satır sayısı `rows_yellow` eşiğini aşan bir `UPDATE` veya `DELETE` için, aynı işi
birincil anahtar sırasıyla 10.000 satırlık turlarla, her turu ayrı bir transaction'da yapan bir `DO`
bloğu önerilir (`BATCH_ALTERNATIVE`, VS Code'da hızlı düzeltme). Satır kilitleri yalnızca bir tur boyunca
tutulur, WAL parça parça üretilir ve yarıda kesilirse işlenen turlar kalıcıdır.

- Satırlar anahtar sırasıyla **tam bir kez** ziyaret edilir. Bu, `SET v = v + 1` gibi satırın koşulu
  sağlamaya devam ettiği durumlarda da geçerlidir; döngü sonsuz olmaz. İlk tur ve sonraki turlar ayrı
  sorgulardır, böylece her tur indeks aralığıyla başlar ve büyük tablolarda karesel yavaşlama olmaz.
- Yalnızca anlamı değişmeyecek ifadeler dönüştürülür. Hedef tek bir tablo olmalı; `FROM`, `USING`,
  `WITH`, `RETURNING` ya da `WHERE CURRENT OF` içermemeli; anahtarı değiştirmemeli. Tabloda tek kolonlu,
  NOT NULL bir benzersiz anahtar olmalı. Bunlardan biri sağlanmazsa öneri yapılmaz.
- Testler, toplu sürümün orijinal ifadeyle **birebir aynı sonucu** verdiğini gerçek PostgreSQL 18'de
  doğrular. Kapsanan durumlar: alias ve `OR` içeren koşul, `WHERE` içermeyen ifade, `v = v + 1` ve DELETE.
- Fark: toplu çalıştırma atomik değildir; turlar arasında diğer işlemler kısmi sonucu görebilir.
  Bir transaction bloğu içinde çalışmaz (PostgreSQL hata verir).

### Risk skoru (`risk`)

Her ifade ve script'in tamamı 🟢 **Düşük risk**, 🟡 **Dikkat** veya 🔴 **Yüksek risk** olarak
puanlanır. Her seviyenin yanında onu belirleyen gerekçeler yazılır. Kurallar:

- 🔴: ifade hata verecek (gölgede başarısız oldu, istatistiklere göre NULL veya tekrar var, transaction
  içinde `CONCURRENTLY`), `DROP TABLE` / `TRUNCATE`, 1 milyon üzeri satır (ya da en az 10 bin satırlık
  bir tablonun %50'sinden fazlası), güçlü kilidin 10 sn'den uzun sürmesi, sorgunun migration sonrası
  bozulması veya maliyetinin 10 kattan fazla artması.
- 🟡: 10 bin üzeri satır, 1 sn'den uzun güçlü kilit, `lock_timeout` eksikliği, güvenli alternatifi olan
  her migration bulgusu, FK riskleri, plan gerilemeleri.
- **Eksik analiz asla 🟢 değildir.** Bilinmeyen satır sayısı, analiz edilemeyen trigger, snapshot ya da
  tahmin kaynağı eksikliği en az 🟡 yapar.
- 🟢 sonucu da kapsamıyla birlikte verilir: "Yapılan analizlerde (parse, impact, locks, ...) belirgin bir
  risk bulunmadı."
- Eşikler `RiskThresholds` ile ayarlanabilir; CI'da yapılandırma Aşama 5'te eklenecek.

## IDE modu

### VS Code eklentisi

[vscode-extension/](vscode-extension/README.tr.md): Her ifadenin üstünde risk / satır / kilit özeti (CodeLens)
gösterir. 🔴/🟡 ifadeler Sorunlar panelinde görünür. Güvenli alternatifler tek tıkla uygulanır (hızlı
düzeltme), ayrıntılar bir panelde açılır ve geri alma betiği editörden üretilir. Analizin tamamını
`preflight` CLI'si yapar.

### `preflight gate` — dağıtımdan hemen önce: şimdi çalıştırmak güvenli mi?

Migration kesintilerinin en sık nedeni migration'ın kendi işi değil, **kilit kuyruğudur**. Bir
`ALTER TABLE`, çakışan kilidi tutan uzun bir transaction'ı bekler ve tabloya gelen her yeni sorgu
`ALTER`'ın arkasında sıraya girer. Bu, istatistikten tahmin edilemez; ancak dağıtım anında canlıya
bakılarak görülebilir:

```bash
preflight gate migrations/V42__add_column.sql --dsn-env PREFLIGHT_DSN && psql -f migrations/V42__add_column.sql
```

```
✖ BEKLEYİN  (1 tablo/indeks, 2 sn örneklendi)
  • pid 4711: shop.users üzerinde ACCESS SHARE; migration ACCESS EXCLUSIVE istiyor
    (report / report-job / idle in transaction, transaction 1.840 sn)
→ Migration'ı 'SET lock_timeout = '2s';' ile ve hata durumunda birkaç kez yeniden deneyerek çalıştırın …
```

- `pg_locks` birkaç kez örneklenir. Migration'ın alacağı kilitlerle çakışan bir kilidi her örnekte tutan
  oturumlar ve kuyrukta zaten bekleyenler engel sayılır. `pg_locks` her rol tarafından okunabilir.
- `CREATE INDEX CONCURRENTLY`, `REINDEX CONCURRENTLY` ve `DETACH PARTITION CONCURRENTLY` veritabanındaki
  **tüm** eski transaction'ları bekler. Bunlar da listelenir. Bu ifadeler metinden değil ayrıştırma ağacından
  tanınır: CONCURRENTLY yazan bir yorum sayılmaz (`REFRESH MATERIALIZED VIEW CONCURRENTLY` onları beklemez).
- Hazırlanmış transaction'lar (`PREPARE TRANSACTION`) biri commit ya da rollback edene kadar kilitlerini tutar;
  bu kilitlerin `pid`'i yoktur. `gid` ile (`pg_prepared_xacts`) raporlanır, her zaman engel sayılır ve
  `PREPARED_TRANSACTIONS` uyarısında listelenir.
- `ONLY` yazılmadığında bölümlenmiş tablodaki `CREATE INDEX`, `TRUNCATE`, `DROP TABLE` ve çoğu `ALTER TABLE`
  alt komutu tüm bölümleri de kilitler; gate snapshot'taki bölümleri de kontrol eder. Yalnızca üst tabloda
  kalan alt komutlar (`REPLICA IDENTITY`, `SET TABLESPACE`, `OWNER TO`, satır düzeyi güvenlik, kolon
  seçenekleri, ...) ve `CREATE INDEX ON ONLY` (yalnızca katalog, anlık) PostgreSQL 18'de `pg_locks` ile ölçüldü.
- Kalıtım alt tabloları (`CREATE TABLE ... INHERITS`), onlara ulaşan her ifadede listelenir: `ONLY` yazılmamış çoğu
  `ALTER TABLE` alt komutu, `TRUNCATE`, `LOCK TABLE`, `DROP TABLE ... CASCADE`, `VACUUM`, `ANALYZE`, `SELECT`, `UPDATE`,
  `DELETE` ve `MERGE`. Snapshot'ın kapsamadığı bir şemadaki alt tablo adıyla listelenir ve
  `INHERITANCE_CHILDREN_NOT_IN_SNAPSHOT` uyarısı verilir.
- **Kilitleri bilinemeyen bir ifadeye asla "çalıştırılabilir" denmez.** Dinamik SQL, bir `DO` bloğunun, `CALL`'un ya da fonksiyonun içinde şemayı değiştiren kod,
  betiğin oluşturduğu ya da değiştirdiği bir view'a yazma, 0.4.51'den önceki bir snapshot'la `... CASCADE` düşürme ve benzerleri `? TAM KONTROL EDİLEMEDİ` sonucunu verir ve
  nedeniyle listelenir. Bunlara kendiniz bakın, sonra `--allow-unknown` ile çalıştırın: bilinen kilitler yine denetlenir,
  ifadeler yine listelenir ve engel yoksa çıkış kodu 0 olur.
- `STATEMENTS_FAIL`, rapora göre kilitlerden bağımsız olarak hata verecek ifadeleri adlandırır. Kararı değiştirmez.
- Ne snapshot'ta ne betikte olan bir tablo, ifade ne olursa olsun aynı sonucu verir (`TABLE_NOT_IN_SNAPSHOT`): FK'leri ve bölümleri
  bilinmez. Snapshot'ı betiğin kullandığı bütün şemalarla alın. Snapshot'ın kapsadığı bir şemada olmayan tablo için `DROP ... IF EXISTS`
  bir şey yapmaz ve sayılmaz.
- **Şemasız adlar betiğin kendi `search_path`'ini izler**: `SET [LOCAL]`, `SET SCHEMA`, `RESET`, `DISCARD ALL`, `set_config()`, `SET ROLE`,
  transaction'lar ve savepoint'ler; `check`, `ci`, `gate` ve `rollback` için aynı şekilde. Yolda snapshot'ta olmayan bir şema varsa, yol bir `DO` bloğundan ya da sabit
  olmayan bir değerden geliyorsa veya transaction dışındaki bir `SET LOCAL`'e bağlıysa (psql'de etkisizdir, dosyayı tek transaction'da çalıştıran araçta
  etkilidir) ad tahmin edilmez, bilinmiyor sayılır. Görülmeyenler: çağrılan bir fonksiyonun içinde değişen yol ve oturumda betikten önce var olan geçici tablolar.
- `REINDEX`, tabloyu yalnızca okuyan oturumları da bekler: bir sorgu, okuduğu tablonun bütün indekslerini kilitler.
- Veriye bağlı kilitler (foreign key kontrolleri; bir trigger'ın, event trigger'ın ya da varsayılan veya kısıttaki bir fonksiyonun kullandığı tablolar) `check` raporundadır, ama gate bunları
  beklemez.
- Bölümlenmiş tabloda sorgular ile `INSERT`, `UPDATE`, `DELETE` ve `MERGE` için bütün bölümler listelenir. Gerçekte hangilerinin kilitleneceği
  bölüm elemeye (partition pruning) bağlıdır ve bu hesaplanmaz: `WHERE id = 5` yalnızca birini kilitleyebilir. Rapor onları "ifade o bölüme
  ulaşırsa" diye işaretler; böyle bir bölümü tutan bir oturum varsa gate, `PARTITION_MAY_BE_PRUNED` notuyla `✖ BEKLEYİN` der.
- Transaction yaşı, durum ve uygulama adı `setup-role --activity` fonksiyonundan alınır. Bu fonksiyon sorgu
  metni döndürmez. Yetkili bir rolde `pg_stat_activity` kullanılır. İkisi de yoksa `ACTIVITY_HIDDEN`
  notu eklenir.
- Bu veritabanında 8 ya da daha fazla oturum ifade çalıştırıyorsa (örneklerin medyanı) `SERVER_BUSY` uyarısı,
  migration'ın tahminden uzun sürebileceğini söyler: süreler diğer yükü içermez. 8,
  [benchmark'ın](benchmarks/RESULTS.tr.md) ölçtüğü en küçük yüktür; sunucunuza göre
  `.preflight.toml` (ya da `--config` ile verilen dosya) içinde `[thresholds]` altındaki `busy_sessions_yellow` ile
  değiştirin. Uyarı kararı ve çıkış kodunu değiştirmez; araç sunucuda kaç CPU bulunduğunu bilmez.
- Çıkış kodu: `0` şimdi çalıştırılabilir, `1` bekleyin ya da tam kontrol edilemedi. Salt-okunurdur; hiçbir oturuma dokunmaz.

### `preflight rollback` — geri alma betiği

```bash
preflight rollback sorgu.sql --dsn-env PREFLIGHT_DSN -o .preflight-rollback/
```

Bu, aracın **canlıdan satır verisi okuduğu tek komuttur** (IDE modu istisnası). Güvenlik önlemleri:

- **Onay ve sınır.** Okumadan önce onay istenir (`--yes` ile atlanır). Bağlantı salt-okunurdur. Tüm yedek
  tek bir `REPEATABLE READ READ ONLY` transaction'ında alınır, böylece ana ve alt tablo satırları aynı
  anlık görüntüden gelir. Her ifade kendi savepoint'inde çalışır; bir yedek sorgusunun hatası sonraki
  ifadeleri düşürmez. İfade başına satır sınırı (cascade seviyeleri dahil tüm yedek sorguları toplamı) `--max-rows`
  ile belirlenir (varsayılan 10.000). Yedek `row_security = off` ile alınır: okuyan rolden satır gizleyecek bir
  row-level security politikası, satırları yedeğin dışında bırakmak yerine planı reddettirir (`ROLLBACK_RLS`).
- **Yedeğin kaçırabilecekleri.** Her yedek, betik çalışmadan önceki veriyi okur. Aynı betikte önceki bir ifade
  bu ifadenin okuduğu bir tabloyu değiştiriyorsa, onun bu ifadeye uygun hale getirdiği satırlar yedekte yoktur
  (`ROLLBACK_EARLIER_CHANGE`). "Okuduğu" tablolar: hedef, FROM / USING / alt sorgulardaki tablolar, bir view'ın
  altındaki tablolar (view'ların view'ları dahil; view gövdesindeki adlar, `pg_get_viewdef` onları öyle yazdığı
  için snapshot'ı alan oturumun `search_path`'ine göre çözülür; ifadenin kendi adları betiğin `search_path`'ine göre çözülür ve hangi tablo olduğu
  belli değilse plan `ROLLBACK_SEARCH_PATH` ile, önceki bir ifade bu tablolardan birini düşürüyor ya da adını değiştiriyorsa `ROLLBACK_TABLE_REPLACED` ile reddedilir) ve FK cascade ile ulaşılan alt tablolar.
  "Değiştirdiği" tablolar: önceki ifadenin FK eylemleri, her biri alt tabloda yarattığı olayla: ON DELETE CASCADE
  orada siler, ON DELETE SET NULL / SET DEFAULT ve ON UPDATE eylemleri orada günceller ve bu güncelleme alt
  tabloya başvuran FK'lerin ON UPDATE eylemleriyle sürer. `TRUNCATE ... CASCADE`, FK eylemi ne olursa olsun
  başvuran her tabloyu boşaltır. Tanımı snapshot'ta olmayan view raporlanır (`ROLLBACK_VIEW_UNKNOWN`).
  Satırları seçen koşulda (WHERE, WITH, FROM / USING) değeri yedek ile ifade arasında değişebilen bir ifade
  uyarıdır (`ROLLBACK_VOLATILE_CONDITION`): VOLATILE bir fonksiyon (`random()`, `nextval()`,
  `uuid_generate_v4()` ...), STABLE bir yerleşik (`now()`, tek argümanlı `age()` / `mxid_age()`,
  `txid_current()`, `pg_stat_get_*()`, `current_user` ...), STABLE bir kullanıcı fonksiyonu, `current_date` ve
  benzerleri ya da `'now'::date`. Yalnızca sonucunun sadece oturum ayarlarına bağlı olduğu bilinen STABLE
  yerleşikler (`concat()`, `format()`, timestamptz alan `date_trunc()` / `extract()` / `to_char()`,
  `to_tsvector()` ...) uyarı yerine bilgi notu verir; not, yedeği ve ifadeyi aynı ayarlarla çalıştırmayı söyler
  (`ROLLBACK_SESSION_DEPENDENT`). Bu listede olmayan STABLE bir yerleşik uyarıdır, asla sessizce geçmez. Volatility, yerleşikler dahil her
  fonksiyonun argüman sayısına göre `pg_proc.provolatile` değerinden gelir; şema belirtilmemiş ad
  `search_path`'e göre, şema adları büyük/küçük harfiyle birebir çözülür.
- **Çıktı.** `rollback.sql` (geri alma betiği) ve `backup.json` (yedeklenen satırlar) üretilir. Çıktı
  dizinine `.gitignore` eklenir, dizin 0700 olur ve dosyalar yalnızca sahibine okunabilir yapılır;
  sembolik bağlantılara yazılmaz. **Betik
  çalıştırılmaz**; kullanıcı inceleyip çalıştırır.
- **DELETE.** Silinecek satırlar ve FK ile cascade silinecek tüm alt tablo satırları yedeklenir.
  `ON DELETE SET NULL / SET DEFAULT` ile değişecek alt satırların eski değerleri de saklanır: yalnızca eylemin
  değiştirdiği kolonlar (`SET NULL (kolon, ...)` dahil) ve yalnızca hâlâ eylemin yazdığı değerde olan satırlarda
  geri yüklenir (NULL ya da fonksiyon çağrısı içermeyen varsayılan; diğer varsayılanlar için
  `ROLLBACK_PARTIAL_GUARD` uyarısı). İfade çalışırken FK trigger'ları çalışmayabilecekse
  (`session_replication_role = replica`, ebeveynde `DISABLE TRIGGER ALL`, betikte ya da canlıda zaten), FK eylemi
  olan DELETE geri alınamaz olarak işaretlenir (`ROLLBACK_FK_TRIGGERS_OFF`). Betik kendisi `origin` yazmadıkça
  `ALTER DATABASE ... SET session_replication_role = replica` da aynı sayılır; aynı ayar tek tek roller için
  (`ALTER ROLE ... SET`) verilmişse, migration'ı hangi rolün çalıştıracağı bilinmediğinden uyarı verilir
  (`ROLLBACK_REPLICA_ROLE_SETTING`). İstemcinin verdiği ayar (`PGOPTIONS='-c session_replication_role=replica'`)
  hiç görülemez: FK eylemi olan bir migration'ı bu şekilde çalıştırmayın. Geri yükleme
  sırası önce ana tablo, sonra alt tablolardır. Cascade, kendine referans veren ağaçlar dahil seviye seviye en
  dibe kadar izlenir; birden çok FK ya da yoldan ulaşılan satır bir kez yedeklenir ve herhangi bir enforced FK ile
  işaret ettiği bütün silinen satırlardan sonra bir kez geri eklenir. Birbirine döngüsel bağlı satırlar tek
  INSERT'te tutulur (tek tablo), ya da döngünün DEFERRABLE FK'leri ertelenir, ya da NULL olabilen FK kolonları önce
  NULL eklenip UPDATE ile geri yazılır; bunların hiçbiriyle kırılamayan döngüde ifade geri alınamaz olarak
  işaretlenir (`ROLLBACK_CASCADE_CYCLE`). 5 seviyeden derinde yedek uyarıyla durur (`ROLLBACK_CASCADE_DEPTH`).
  `GENERATED ALWAYS` kimlik kolonları için
  `OVERRIDING SYSTEM VALUE`, generated kolonlar için atlama otomatik yapılır.
- **UPDATE.** Değişen kolonların eski değerleri yedeklenir. **Koruma:** SET ifadeleri deterministikse yeni
  değerler de hesaplanır. Geri alma yalnızca hâlâ bu değerde duran satırlara uygulanır; araya giren başka
  bir değişiklik ezilmez. `UPDATE ... FROM` bir satırı farklı yeni değer veren birden çok kaynak satırla
  eşleştirdiğinde PostgreSQL bunlardan hangisini yazacağını önceden söylemez: o kolon korumanın dışında bırakılır
  (`ROLLBACK_AMBIGUOUS_FROM`). Koruma metin biçimini karşılaştırır; bu yüzden `=` operatörü olmayan tiplerde de (`json`, `xml`, `point`) çalışır.
- **Değerleri satırdan satıra kayan UNIQUE kolonlar** (`SET pos = pos - 1`), hiç çakışmayan bir sırayla geri yazılır; ertelenebilir (deferrable) kısıtlar
  ertelenir. İfade indekslerinde ve EXCLUDE kısıtlarında sıra hesaplanmaz: plan, betiğin "duplicate key" hatası verip hiçbir şeyi değiştirmeyebileceği
  konusunda uyarır (`ROLLBACK_UNIQUE_ORDER`).
- **Betiğin kendisinin değiştirdiği kolonlar.** Önceki bir ifadenin eklediği, adını ya da tipini değiştirdiği veya düşürdüğü bir kolonu kullanan ifade
  reddedilir (`ROLLBACK_COLUMN_UNKNOWN`, `ROLLBACK_COLUMN_CHANGED`). Bunu sonraki bir ifade yapıyorsa uyarı verilir: önce o ifadeyi geri alın.
- **Değer biçimi.** Değerler PostgreSQL'in metin biçiminde (`'değer'::tip`) saklanır; bu, COPY'nin
  kullandığı gidiş-dönüş biçimidir ve her tipte çalışır.
- **Desteklenmeyenler** (nedeniyle raporlanır): INSERT (anahtarlar önceden bilinemez; `RETURNING` ile
  silin), MERGE, TRUNCATE, DDL, parametreli ifadeler, anahtar kolonu güncellemeleri (`ROLLBACK_KEY_UPDATE`) ve anahtarsız tablolar
  (birebir aynı satırlar güvenle eşleştirilemez). Kolon bazında COLLATE ya da operatör sınıfı olan unique indeks
  anahtar olarak kullanılmaz: eşitliği, geri almanın eşleştirmede kullandığı kolonun `=` eşitliğinden daha ince
  olabilir. Satırı yalnızca indeksin anahtar kolonları tanımlar; `INCLUDE` kolonları anahtara dahil değildir
  (NULL olabilir, güncellenebilir). Trigger'ların (script'in oluşturdukları dahil) ve ifadenin çağırdığı `VOLATILE`
  fonksiyonların yan etkileri geri alınmaz; bu da raporda belirtilir, `DO ALSO` rule'lar için de. Yedeklenen bir
  tabloda `DO INSTEAD` rule varsa ifade geri alınamaz olarak işaretlenir (`ROLLBACK_RULE_INSTEAD`): rule ifadeyi
  de geri alma betiğinin kendi `INSERT` / `UPDATE`'ini de yeniden yazar. Kalıtım (`CREATE TABLE ... INHERITS`) alt
  tabloları olan bir tabloda `ONLY`'siz `DELETE` / `UPDATE` alt tabloların satırlarını da değiştirir ve geri
  alınamaz olarak işaretlenir (`ROLLBACK_INHERITANCE`): bu satırlar ebeveyne, alt tablolara özgü kolonları
  olmadan geri eklenirdi. İfadeyi `ONLY` ile yazın; anahtar tablo başına tekil olduğu için betiğin `UPDATE`'leri
  de `ONLY` kullanır. Bölümlü tablolar etkilenmez. Döngü geçici NULL ile yalnızca kolonda bunu
  reddedecek bir CHECK kısıtı, `NULLS NOT DISTINCT` unique indeks, ifade içeren unique / exclusion tanımı ya da
  `NOT NULL` domain yoksa kırılır.

Testler gerçek PostgreSQL 18'de gidiş-dönüş yapar: yedek alınır → ifade çalıştırılır → betik çalıştırılır
→ cascade ile silinen alt tablolar dahil tüm satırların öncekiyle birebir aynı olduğu doğrulanır.

`check` ve `rollback` komutları `--dsn-env DEĞİŞKEN` seçeneğini de alır. Bu seçenek bağlantı dizesini
ortam değişkeninden okur, böylece parola komut satırında (işlem listesinde) görünmez.

## CI entegrasyonu

### `preflight ci`

```bash
preflight ci --base-ref origin/main --snapshot snapshot.json     # değişen SQL dosyaları
preflight ci migrations/V7__x.sql migrations/V8__y.sql --snapshot snapshot.json
preflight ci --base-ref origin/main --snapshot snapshot.json --json-out r.json --markdown-out r.md
```

- Dosyalar komut satırından alınır; verilmezse `git diff <base>...HEAD` ile değişenler bulunur ve
  yapılandırmadaki `include` / `exclude` glob'larıyla süzülür.
- Dosyalar sıralı (V1, V2, …) ve **aynı gölge veritabanında** analiz edilir. Böylece sonraki migration,
  öncekilerin oluşturduğu tabloları ve indeksleri görür.
- `queries` verilmişse kritik sorgular ilk dosyadan önce ve son dosyadan sonra planlanır; gerilemeler risk
  skoruna katılır.
- Snapshot `max_snapshot_age_days`'ten eskiyse 🟡 uyarı verilir.
- Çıkış kodu: genel risk `fail_on` eşiğine ulaşırsa `1`, aksi halde `0`. `check` komutu da
  `--fail-on red|yellow|never` alır (varsayılan `never`).
- `--github`: Job özeti (`GITHUB_STEP_SUMMARY`) ve step çıktıları (`risk-level`, `failed`) yazılır. PR'a
  rapor yorumu eklenir; sonraki her push'ta **aynı yorum güncellenir**. Yorum yazılamazsa (ör. fork'tan
  gelen PR'larda salt-okunur token) kontrol yine çalışır; sonuç job özetinde ve çıkış kodunda görünür.

### pre-commit

[pre-commit](https://pre-commit.com) ile, commit'e eklenen migration'lar her commit'ten önce kontrol edilir:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/Zeynepkaya28/sql-preflight
    rev: v0.4.65
    hooks:
      - id: sql-preflight
        args: [--snapshot, snapshot.json]   # isteğe bağlı; snapshot olmadan yalnızca ayrıştırma yapılır
```

Hook, commit'e eklenen `.sql` ve `.py` dosyalarında `preflight ci --filter` çalıştırır. `--filter` yalnızca
`.preflight.toml`'un seçtiği dosyaları (`include` / `exclude` / `[[generate]]`) tutar; böylece Django ve Alembic
migration'ları hazır ayarlarıyla kapsanır. Risk `fail_on` eşiğine ulaşırsa commit durdurulur. Hook canlıya hiç
bağlanmaz; gölge veritabanını atlamak için (Docker gerekmez) `--no-shadow` ekleyin.

### Yapılandırma: `.preflight.toml`

Örnek: [examples/.preflight.toml](examples/.preflight.toml). Ayarlar: `fail_on`, `lang`, `include`, `exclude`,
`queries`, `search_path`, `shadow`, `shadow_image`, `max_snapshot_age_days`, `[ignore]`, `[thresholds]`,
`[throughput]`, `[[generate]]`. `ci` dosyayı depo kökünden, `check` ve `gate` çalışılan dizinden okur (veya `--config` ile verilir);
`check` komutunun `--fail-on` değeri yapılandırmadan bağımsızdır.
Bilinmeyen ayarlar hata verir; böylece yazım hataları sessizce yok sayılmaz. `[thresholds]` ve `[throughput]`
değerleri pozitif sayı olmalıdır; `inf` bir eşiği kapatır.

### Migration araçları (`[[generate]]`)

`ci`, `.sql` dosyalarını olduğu gibi analiz eder. Migration'ları düz SQL olmayan araçlar için bir
`[[generate]]` kuralı, değişen dosyayı çalışacak SQL'e çevirir:

- **command** kuralları bir komutu kabuksuz olarak depo kökünde çalıştırır; standart çıktısındaki SQL analiz
  edilir. Komut hata verirse dosya 🔴 olarak raporlanır, atlanmaz. Satır numaraları üretilen SQL'e aittir
  (`GENERATED_SQL` notu). Komut canlının DSN'ini ve CI token'larını görmez (`PREFLIGHT_DSN`,
  `PREFLIGHT_SHADOW_DSN`, `GITHUB_TOKEN`, `GH_TOKEN`, `ACTIONS_*_TOKEN`); libpq'nun `PGPASSWORD`, `PGPASSFILE`,
  `PGSERVICEFILE`, `PGSSLKEY`, `PGSSLPASSWORD` değişkenlerini, `ci --dsn-env`'in verdiği değişkeni ve çalıştırmanın
  canlı ya da gölge sunucusuna, veritabanına ve kullanıcısına giden bağlantı dizesini tutan hiçbir değişkeni de
  görmez (ör. `DATABASE_URL`; `postgres://` ya da `postgresql://` URI'si ya da `key=value` biçiminde): PR'daki
  `.preflight.toml`'dan gelir, çoğu zaman PR'ın kendi kodunu import eder ve yalnızca SQL yazdırması gerekir.
  İşin diğer değişkenleri (ör. bulut kimlik bilgileri) aktarılır: üreticinin ihtiyaç duymadığı secret'ları `ci`'ı
  çalıştıran işe vermeyin.
- **section** kuralları (dbmate, goose) geri almayı da içeren bir dosyanın yalnızca ileri ("up") bölümünü alır;
  böylece geri alma bölümündeki `DROP`'lar risk olarak raporlanmaz. Satır numaraları dosyanınkilerle aynı kalır.
  Aracın kendi transaction'ı korunur (`BEGIN` … `COMMIT`), dosya bunu kapatmadıkça (`transaction:false`,
  `-- +goose NO TRANSACTION`). Bu yüzden onsuz yazılmış bir `CREATE INDEX CONCURRENTLY` yakalanır
  (`NOT_ALLOWED_IN_TRANSACTION`).

```toml
[[generate]]
preset = "alembic"      # ya da "django", "dbmate", "goose"

# Kendi aracınız: 'match' depo-göreli yol için bir düzenli ifade. Adlandırılmış grupları, 'content'in
# (dosyanın içinde aranır) adlandırılmış grupları, 'defaults' ve {path} / {stem} / {parent}
# 'command' argümanlarını doldurur.
[[generate]]
name = "aracim"
match = 'db/(?P<name>\w+)\.py$'
command = ["python", "scripts/print_sql.py", "{name}"]
```

| Araç | Yöntem |
|---|---|
| Django | `preset = "django"`: `python manage.py sqlmigrate <app> <name>` |
| Alembic | `preset = "alembic"`: `alembic upgrade <down_revision>:<revision> --sql` ([offline mod](https://alembic.sqlalchemy.org/en/latest/offline.html)); iki sürüm de dosyadan okunur, ilk sürüm `base`'den başlar. `alembic.ini` depo kökünde olmalı (ya da `command`'ı `-c` ile değiştirin). Birleştirme sürümleri (birden çok `down_revision`) tahmin edilmez, raporlanır |
| dbmate | `preset = "dbmate"` (`db/migrations/*.sql`; başka bir dizin için `match`'i değiştirin) |
| goose | `preset = "goose"` (`-- +goose Up` içeren her `.sql`; diğer `.sql` dosyaları düz SQL kalır) |
| golang-migrate | Düz SQL; geri almaları atlayın: `exclude = ["**/*.down.sql"]` |
| Flyway | Düz SQL; undo migration'ları atlayın: `exclude = ["**/U*__*.sql"]` |
| sqitch | Düz SQL; yalnızca deploy betikleri: `include = ["deploy/**/*.sql"]` |
| Prisma | Düz SQL (`migrations/*/migration.sql`): ek ayar gerekmez |
| Rails, Laravel, Knex, TypeORM, Liquibase (XML/YAML) | Bunlar SQL'i yalnızca veritabanı bağlantısıyla üretir, bu yüzden hazır ayar yok; SQL'i kendi `command`'ınızla üretin ya da `preflight check -` |

`check` de standart girdiden okur: `python manage.py sqlmigrate shop 0042 | preflight check -`.

> Komutlar depodaki `.preflight.toml`'dan gelir. Fork'tan gelen bir PR bu dosyayı da değiştirebilir, ama
> `pull_request` tetikleyicisinde bu, PR'ın kendi kodunu sır görmeyen bir runner'da çalıştırmakla aynıdır.

### Riskleri kabul etmek (gerekçe zorunlu)

```sql
-- preflight-ignore: INDEX_NOT_CONCURRENT -- tablo boş; gece bakım penceresinde çalışıyor
CREATE INDEX ...;
```

Ya da proje genelinde `.preflight.toml` içinde `[ignore] KOD = "gerekçe"`. Kabul edilen risk seviyeyi artık
etkilemez ama raporda **gerekçesiyle birlikte görünmeye devam eder**. Gerekçesiz bir `preflight-ignore`
reddedilir ve uyarı olarak raporlanır. Yorum, ifadenin hemen üstündeki satırlarda olmalıdır.

### GitHub Action

```yaml
- uses: Zeynepkaya28/sql-preflight@v0   # en sıkı güvenlik için bir commit SHA'sına sabitleyin
  with:
    snapshot: .preflight/snapshot.json
    queries: db/critical_queries.sql
    fail-on: red
    lang: tr            # varsayılan: en
```

Tam örnekler:

- [examples/github-actions/sql-preflight.yml](examples/github-actions/sql-preflight.yml) — PR kontrolü
- [examples/github-actions/preflight-snapshot.yml](examples/github-actions/preflight-snapshot.yml) —
  zamanlanmış snapshot

Girdiler: `snapshot`, `files`, `base-ref`, `config`, `queries`, `fail-on`, `shadow`, `comment`, `dsn`,
`github-token`, `comment-author`, `python-version`, `working-directory`, `lang`. Çıktılar: `risk-level`, `failed`, `report-json`,
`sarif` (dosya yalnızca rapor üretildiyse dolu; araç hatasında — çıkış kodu 2 ve üstü — boştur).

**Hangi yorum güncellenir:** yalnızca token'ın kendi hesabının yazdığı rapor yorumu. Varsayılan token'la
(`github.token`) action bu hesabı kendisi belirtir: `github-actions[bot]`. GitHub App token'ı kendi hesabını
sorgulayamaz; o durumda herhangi bir bot hesabının rapor yorumu kabul edilir, birden çok bot varsa uyarı verilir.
Yalnızca o hesabın yorumunun güncellenmesi için `comment-author: my-app[bot]` verin (CLI:
`PREFLIGHT_COMMENT_AUTHOR`); yanlış ad hata olarak bildirilir.

**Bulgular PR diff'inde:** `sarif` çıktısı `github/codeql-action/upload-sarif` ile yüklenince her bulgu
ilgili satırda ve deponun *Code scanning* sekmesinde görünür. Kabul edilen riskler gerekçesiyle
"suppressed" olarak kalır (örnek iş akışında hazır). `check --sarif` ve `ci --sarif-out` aynı çıktıyı
üretir.

### GitLab CI

[examples/gitlab/.gitlab-ci.yml](examples/gitlab/.gitlab-ci.yml): zamanlanmış snapshot işi ve merge request
kontrolü. Bulgular MR'daki **Code Quality** bölümünde görünür (`ci --codequality-out`). Markdown rapor
artifact olarak eklenir. Gölge veritabanı `docker:dind` servisinde çalışır: `DOCKER_HOST=tcp://docker:2375`
verildiğinde araç container'a `docker` adresinden bağlanır.

**Sürümler:** `@v0` en son 0.x sürümünü izler; belirli bir sürüm için `@v0.4.65`, en sıkı güvenlik için
bir commit SHA'sı kullanın.

**Güvenlik tasarımı**

- **`pull_request` kullanın, asla `pull_request_target` değil.** Action, PR'daki DDL'i ölçmek için gölge
  veritabanında çalıştırır. Bu SQL yetkisiz bir rolle ve kısıtlı bir container'da çalışır (bkz.
  [Güvenlik modeli](#güvenlik-modeli)), ama yine de güvenilmez koddur. `pull_request` tetikleyicisinde
  sır görmeyen, geçici bir runner'da kalır. `pull_request_target` ise fork'tan gelen kodu sırlara ve
  yazma yetkili token'a erişen bir ortamda çalıştırır.
- **PR iş akışları canlıya bağlanmaz.** Canlı bağlantı bilgisi yalnızca zamanlanmış snapshot iş akışında,
  korumalı bir `environment` içinde tutulur. PR'daki (fork'tan gelenler dahil) kod bu sırra erişemez.
  Snapshot artifact olarak aktarılır; PR iş akışı onu `actions: read` izniyle indirir.
- **Tedarik zinciri sabitlenmiştir.** Action'daki üçüncü taraf action'lar commit SHA'sına, Python
  bağımlılıkları (build aracı dahil) hash'lerine sabitlenmiştir (`requirements/`). Çalışma anında PyPI'dan
  sürüm çözümlenmez. Dependabot sürümleri günceller, CodeQL kodu tarar, sürümlere Sigstore ile imzalı
  derleme kaydı eklenir. Ayrıntılar ve açık bildirme: [SECURITY.tr.md](SECURITY.tr.md).
- **Bağlantı dizesi komut satırına yazılmaz.** `dsn` girdisi CLI'ye ortam değişkeniyle
  (`--dsn-env`) aktarılır, işlem listesinde görünmez.
- **Script enjeksiyonu yok.** Action içinde girdiler betiğe `${{ }}` ile gömülmez, yalnızca ortam
  değişkenleriyle aktarılır. Testler bunu hem statik olarak hem de zararlı bir girdiyle betiği çalıştırarak
  doğrular.
- **PR yorumu temizlenir.** SQL ve tablo adları PR'dan geldiği için güvenilmeyen girdi sayılır. `@`
  etiketlemeleri kırılır, HTML kaçışlanır, tablo hücreleri ve kod blokları dışarı taşamaz. Yorum GitHub
  sınırına göre kısaltılır, tam rapor JSON'dadır.
- **Snapshot gerçek veri örnekleri içerebilir.** `pg_stats`'taki `most_common_vals` ve `histogram_bounds`
  tablodan örneklenmiş değerlerdir (ör. e-posta adresleri). `preflight snapshot`, adı kişisel ya da gizli veri
  çağrıştıran kolonlarda (email, telefon, tc_kimlik, iban, adres, password, token, doğum tarihi, maaş, ...) ve
  bu kolonları kullanan ifade indekslerinde bunları otomatik çıkarır; `--no-auto-redact` bunu kapatır. Adlar her
  şeyi yakalamaz, diğer hassas kolonları kendiniz ayıklayın:

  ```bash
  preflight snapshot -o snapshot.json --redact '*.users.email' --redact '*.*.phone'
  ```

  Ayıklanan kolonlarda `null_frac`, `n_distinct` ve `correlation` korunur. Bu kolonlardaki eşitlik koşulları
  `n_distinct` ile, aralık koşulları planlayıcının varsayılanlarıyla tahmin edilir, bu yüzden planlar
  canlıdan farklı olabilir. Snapshot ayrıca fonksiyon ve view tanımlarını içerir; bunlarda gizli bilgi
  varsa artifact erişimini ve saklama süresini kısıtlayın.

## Gölge veritabanı

Canlıya bağlanmadan, canlıyla **aynı planları** üreten boş bir PostgreSQL 18 veritabanı.
Docker'da geçici bir `postgres:18` container'ı içinde kurulur, iş bitince silinir; Docker olmadan da sizin
verdiğiniz bir sunucuda kurulabilir ([`--shadow-dsn`](#dockersız---shadow-dsn)).

1. Şema snapshot'tan yeniden üretilir: şemalar, extension'lar, enum/domain/composite tipler,
   sequence'lar, fonksiyonlar, tablolar (partition, generated/identity kolon, collation,
   storage parametreleri), kısıtlar, indeksler, FK'ler, view'lar ve materialized view'lar.
2. İstatistikler PostgreSQL 18'in `pg_restore_relation_stats` / `pg_restore_attribute_stats`
   fonksiyonlarıyla aktarılır; canlının planlayıcı ayarları uygulanır. Gölgede autovacuum kapalıdır
   ve asla ANALYZE çalıştırılmaz (aktarılan istatistiklerin üzerine yazar).
3. **Tablo ve indeks dosyaları canlıdaki boyuta sparse (seyrek) olarak genişletilir.** Planlayıcı
   satır sayısını dosyanın o anki blok sayısıyla ölçekler; bu adım olmadan boş tablolar için tahmin
   0'a düşer. Sparse dosyalar diskte yer kaplamaz (100 GB'lık tablo ≈ 0 KB) ve hiç satır içermez.

**Doğrulama:** Bu yaklaşım önce bir prototiple doğrulandı. Yalnızca istatistik aktarımıyla 13 sorgunun
2'sinde, dosya genişletmeyle 13'ünde canlıyla aynı plan elde edildi
([prototypes/RESULTS.md](prototypes/RESULTS.md)). Testler artık 19 sorguda (partition, view,
materialized view, fonksiyon indeksi, FK join dahil) aynı plan ve satır tahminini her çalıştırmada
doğruluyor. Kendi veritabanınız için:

```bash
preflight shadow-verify sorgular.sql --dsn "postgresql://preflight_ro@db/prod" -s app
```

**Bilinen sınırlar** (raporda açıkça belirtilir):

- Son ANALYZE'dan sonra eklenen, **histogram dışındaki** değerlere denk gelen aralık koşullarında canlı
  planlayıcı indeksin gerçek uç değerini okur; bu, satır verisi okumadan taklit edilemez.
- **GIN indeksleri** maliyetlerini kendi metasayfalarındaki istatistiklerle hesaplar; bunlar veri
  olmadan aktarılamaz (`GIN_COSTS_APPROXIMATE`). Satır tahminleri etkilenmez.
- **Genişletilmiş istatistikler** (`CREATE STATISTICS`) PostgreSQL 18'de geri yüklenemez.
- **B-tree yüksekliği:** planlayıcı indeksin yüksekliğini metasayfasından okur; gölgedeki indeksler boştur
  (yükseklik 0). Bu yüzden her indeks inişi gölgede biraz daha ucuzdur. Nested loop'ta bu her dış satır için
  ödenir (ölçüm: 50.000 satırlık bir join'de ~%3 daha ucuz); canlıdaki join stratejilerinin maliyetleri
  birbirine yüzde birkaç kadar yakınsa gölge nested loop'u seçebilir.
- Foreign table'lar ve C dilindeki fonksiyonlar gölgede oluşturulmaz.

### Docker'sız (`--shadow-dsn`)

```bash
PREFLIGHT_SHADOW_DSN="postgresql://postgres:...@shadow-host/postgres" preflight check migration.sql --snapshot snapshot.json
```

`check`, `ci`, `plan-diff` ve `shadow-verify`, `--shadow-dsn` seçeneğini (ya da `PREFLIGHT_SHADOW_DSN` ortam
değişkenini) kabul eder ve gölgeyi container yerine o sunucuda kurar. Testler, Docker gölgesiyle aynı planları
ürettiğini doğrular.

- **Yalnızca bu iş için ayrılmış, boş bir PostgreSQL 18 sunucusu** olmalı, asla canlı değil: gölge analiz edilen
  SQL'i çalıştırır ve veri dosyalarını boyutlandırır. Araç; PostgreSQL 18 olmayan, standby olan, `postgres` /
  `template0` / `template1` dışında veritabanı ya da herhangi bir kullanıcı tablosu bulunan sunucuyu ve süper
  kullanıcı olmayan bağlantıyı reddeder.
- Dosya boyutları `COPY ... TO PROGRAM 'truncate -s ...'` ile ayarlanır; komut sunucu makinesinde PostgreSQL'i
  çalıştıran işletim sistemi kullanıcısıyla çalışır ([COPY](https://www.postgresql.org/docs/18/sql-copy.html)).
  Sunucu Linux ya da macOS üzerinde olmalı.
- Sunucuyu `autovacuum=off` ile çalıştırın; yoksa rapor, ANALYZE'ın aktarılan istatistikleri ezebileceğini
  söyler (`SHADOW_AUTOVACUUM_ON`).
- Gölge veritabanları `template0`'dan oluşturulur; sunucunun `template1`'ine eklenen nesneler gölgeye geçmez.
- Her çalıştırma kendi runner rolünü (`preflight_runner_<rastgele>`) oluşturur, sonunda veritabanlarını ve bu
  rolü siler. Container kısıtları (Linux yetkileri, süreç sınırı) burada geçerli değildir: sunucuyu siz
  yalıtın.

## `preflight plan-diff` — baz plan ile yeni planı karşılaştır

```bash
# Migration'ın mevcut sorgulara etkisi: planla → migration'ı gölgeye uygula → tekrar planla
preflight plan-diff sorgular.sql --migration migration.sql --snapshot snapshot.json

# Sorgunun eski ve yeni sürümü
preflight plan-diff eski.sql --after yeni.sql --snapshot snapshot.json --show-plans --json
```

Her sorgu için karar (`regression` / `improvement` / `unchanged` / `changed` / `broken`) ve
gerekçeler raporlanır:

| Kod | Anlamı |
|---|---|
| `INDEX_SCAN_LOST` | İndeks kullanımı tam tablo taramasına döndü; indeksi kaldıran migration adımı belirtilir |
| `INDEX_NOW_USED` | Migration'ın eklediği indeks kullanılmaya başlandı |
| `COST_REGRESSION` / `COST_IMPROVEMENT` | Tahmini maliyet 1,5 kattan fazla değişti |
| `SORT_ADDED` | Sıralamayı sağlayan indeks kaybolduğu için Sort adımı eklendi |
| `JOIN_STRATEGY_CHANGED`, `PARALLELISM_CHANGED`, `ESTIMATE_CHANGED` | Plan yapısı / tahmin değişikliği |
| `QUERY_BREAKS` | Sorgu migration sonrası hata veriyor (ör. yeniden adlandırılan kolon) |
| `MIGRATION_STEP_FAILED` | Migration adımı gölgede hata verdi; şema canlıyla aynı olduğu için canlıda da büyük olasılıkla hata verir (ör. view'a bağlı kolonun tipi değişmez) |
| `STATS_LOST_AFTER_MIGRATION` | Kolon tipi değişince istatistikleri silinir; ANALYZE çalışana kadar planlar bozulabilir |

Maliyetler planlayıcının soyut birimleridir; yalnızca aynı sunucu ve ayarlardaki iki plan arasında
karşılaştırılabilir.

Çıkış kodları: `0` başarılı, `1` risk eşiği aşıldı (`--fail-on`), `2` dosya okunamadı / sözdizimi hatası / geçersiz snapshot, `3` bağlantı
hatası, `4` gölge veritabanı başlatılamadı.

### `preflight calibrate` — süre tahminlerini canlının geçmişinden ayarla

```bash
preflight calibrate --dsn-env PREFLIGHT_DSN
```

```
  index_key_mb_per_s: 6 örnek (app.orders, app.events) → önerilen 40 (varsayılan 15)
  rewrite_mb_per_s: 2 örnek (app.users) → önerilen 85 (varsayılan 40)
  dml_rows_per_s: 11 örnek (app.events, app.orders) → önerilen 38.000 (varsayılan 20.000)
  scan_mb_per_s: örnek yok (varsayılan 150 kalır)
```

`pg_stat_statements` geçmiş DDL'leri de kaydeder (`track_utility`). Bu komut, daha önce çalışmış
`CREATE INDEX` / `ALTER TABLE` ifadelerinin yaptığı işi kilit analiziyle aynı kurallarla sınıflandırır
ve MB/sn hesaplar. Büyük `UPDATE` / `DELETE`'lerden satır/sn hesaplar. Öneri, medyan hızın yarısıdır
(`--safety-factor`).

- DDL için `min_exec_time` kullanılır; ortalama, kilit için beklenen süreyi de içerir.
- `CONCURRENTLY` ifadeleri ve 10 MB'tan küçük tablolar sayılmaz.
- Tablo boyutları bugünküdür. Bir tip değişikliği zaten uygulanmışsa kurallar onu artık yeniden yazım
  olarak görmez; en güvenilir örnekler `CREATE INDEX` ve büyük DML'dir.
- Sorgu metinleri yalnızca bellekte ayrıştırılır; çıktıya yalnızca tablo adları ve sayılar yazılır.
  Diğer kullanıcıların metinlerini görmek için superuser ya da `pg_read_all_stats` gerekir; görünmeyenler
  `WORKLOAD_HIDDEN` ile belirtilir.

### `preflight snapshot` — canlıdan şema + istatistik al

```bash
preflight snapshot --dsn "postgresql://preflight_ro@db.example.com/prod" -o snapshot.json
PREFLIGHT_DSN="postgresql://..." preflight snapshot -o snapshot.json --schema public --schema billing
```

Bağlanan rol için `preflight setup-role` ile oluşturulan en az yetkili rol önerilir (bkz.
[Güvenlik modeli](#güvenlik-modeli)).

Snapshot (JSON) şunları içerir: sunucu sürümü, planlayıcıyı etkileyen ayarlar
(`random_page_cost`, `work_mem`, `enable_*` …), tablolar (`reltuples`, `relpages`,
`relallvisible`, `relallfrozen`, boyut), kolonlar, indeksler, kısıtlar, yabancı anahtarlar
(`ON DELETE` aksiyonu, PG18 `NOT ENFORCED`), trigger'lar (fonksiyon kaynağıyla), event trigger'lar, rule'lar,
`pg_stats` satırları, genişletilmiş istatistik tanımları ve gölge veritabanı için tipler, sequence'lar,
fonksiyonlar, view'lar ve partition tanımları. Snapshot biçimi sürümlüdür (`format_version: 2`); eski
bir snapshot yüklenmek istenirse yeniden alınması istenir. 0.4.14 ve öncesiyle alınan snapshot'larda indekslerin
anahtar kolon sayısı (`n_key_columns`) yoktur; bu durumda indeks tanımından okunur, tanımı olmayan indeks anahtar
olarak kullanılmaz.

**Hızlar.** `pg_stat_statements`'ta tarama hızı için 3'ten az örnek varsa ve `track_io_timing` açıksa, tarama
hızı `pg_stat_io`'dan alınır: client backend'lerin ilişki okumaları (`read_bytes` / `read_time`,
[pg_stat_io](https://www.postgresql.org/docs/18/monitoring-stats.html#MONITORING-PG-STAT-IO-VIEW)), en az 1 GB,
aynı %50 payla. Bu hız CPU süresini içermez ve çekirdeğin sayfa önbelleğinden gelen okumaları da sayar, yani bir
üst sınırdır: yalnızca varsayılandan **yavaşsa** kullanılır (`THROUGHPUT_FROM_IO`), böylece tahminleri ancak daha
temkinli yapabilir. Yalnızca tarama hızını ölçer.

**Kişisel veri.** Snapshot kaydedilmeden önce her kolon için örneklenen değerler (`most_common_vals`,
`histogram_bounds`, `most_common_elems`) e-posta, telefon, IBAN (mod 97), TC kimlik no (sağlama), kart numarası
(Luhn) ve IP adresine karşı kontrol edilir. Bir kolonun değerlerinin çoğu tek bir türe uyuyorsa, kolonun adı ne
olursa olsun değerleri hassas adlı kolonlar gibi silinir (`PII_BY_CONTENT` notu). Serbest metin (ör. bir `note`
kolonundaki isimler) tanınmaz; onun için `--redact` kullanın. Fonksiyon, view ve trigger tanımları parola,
parolalı bağlantı dizesi, API anahtarı, AWS anahtarı ve özel anahtar için taranır: adlarıyla listelenir
(`SECRETS_IN_DEFINITIONS`) ama silinmez, çünkü gölgenin onlara ihtiyacı var.

## Güvenlik modeli

**Canlıdan satır verisi okunmaz.** Yalnızca sistem katalogları ve istatistik görünümleri
sorgulanır (`pg_class`, `pg_attribute`, `pg_index`, `pg_constraint`, `pg_trigger`, `pg_event_trigger`,
`pg_stats`, `pg_stat_all_tables`, `pg_settings`). Testlerde bu, snapshot öncesi ve sonrası
tablo tarama sayaçlarının (`seq_scan`, `idx_scan`) değişmediği doğrulanarak kontrol edilir.
İki istisna var, ikisi de ancak siz seçerseniz çalışır: `rollback` (IDE modu) yedeklediği satırları okur,
`check --verify-data` satır sayar (yalnızca sayı, [ayrıntılar](#canlıda-saymak---verify-data)).

**Bağlantı her zaman salt-okunur.** Her bağlantıda:

1. `default_transaction_read_only=on` başlangıç seçeneği olarak verilir ve
   `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY` ile tekrarlanır;
2. ardından `transaction_read_only` gerçekten `on` mu diye kontrol edilir, değilse bağlantı
   reddedilir (bkz. [SET TRANSACTION](https://www.postgresql.org/docs/18/sql-set-transaction.html)).

Bu, araçtaki hatalara karşı bir güvenlik ağıdır, **yetki sınırı değildir**. Gerçek izolasyonu
veritabanı yetkileri sağlar.

**En az yetkili snapshot rolü (önerilen).** `pg_stats` yalnızca kullanıcının okuma yetkisi olan
kolonların istatistiklerini gösterir ([dokümantasyon](https://www.postgresql.org/docs/18/view-pg-stats.html)).
Bu yüzden sıradan bir snapshot rolünün tablolarda `SELECT` yetkisi olması gerekirdi; yani rol isterse
satır okuyabilirdi. `preflight setup-role` bunun yerine şu SQL'i üretir:

```bash
preflight setup-role --role preflight_ro --schema app -o preflight-role.sql
psql -d prod -v ON_ERROR_STOP=1 -f preflight-role.sql      # bir yönetici, inceledikten sonra
psql -d prod -c "ALTER ROLE preflight_ro PASSWORD '...'"
```

- `preflight_stats.pg_stats()`: bir `SECURITY DEFINER` fonksiyon. Sahibi script'i çalıştıran
  yöneticidir (superuser ya da `pg_read_all_data` üyesi; ikisi de test edildi). `pg_stats`
  satırlarını yalnızca belirtilen şemalar için döndürür. `search_path` sabitlenmiştir
  ([neden](https://www.postgresql.org/docs/18/sql-createfunction.html#SQL-CREATEFUNCTION-SECURITY)).
- `preflight_stats.sequences()`: overflow analizi için belirtilen şemalardaki sequence sayaçlarını
  (`pg_sequences.last_value`) döndürür; satır verisi döndürmez.
- `preflight_ro` rolü yalnızca bu fonksiyonları çalıştırabilir. **Hiçbir tabloda `SELECT` yetkisi,
  hatta şemalarda `USAGE` yetkisi yoktur.** Satır okuması veritabanı tarafından reddedilir.
  Varsayılan olarak salt-okunurdur.
- Snapshot bu fonksiyonu otomatik bulur ve kullanır (`STATS_VIA_FUNCTION` notu). Elde edilen
  istatistikler superuser'ın gördükleriyle birebir aynıdır; testler bunu karşılaştırarak doğrular.
- Araç bu SQL'i **kendisi çalıştırmaz**: canlıya hiçbir koşulda yazmaz.

Fonksiyonun kapsamı dışındaki tablolar snapshot'ta `STATS_NOT_VISIBLE` uyarısıyla açıkça belirtilir.

> `pg_stats`'taki `most_common_vals` ve `histogram_bounds` tablodan örneklenmiş değerlerdir. Bu rol de
> onları görür; hassas görünen kolonlar otomatik ayıklanır, diğerleri için `snapshot --redact` kullanın.
>
> Canlıda düz EXPLAIN (`--dsn`) ve geri alma (`rollback`) bu rolle çalışmaz. EXPLAIN, ifadenin
> kendisiyle aynı tablo yetkilerini ister; geri alma ise satır okur. Önerilen akış
> snapshot + gölge veritabanıdır; o akış bu rolle tam çalışır.

**Canlıdaki işlemleri bloklamamak için:**

- Her katalog sorgusu ayrı ve kısa bir transaction'dır (autocommit). Böylece alınan
  `AccessShareLock`'lar snapshot boyunca tutulmaz.
- `lock_timeout=1s` ve `statement_timeout=30s` kullanılır; düz EXPLAIN `lock_timeout=100ms` kullanır (yukarıda).
- Bazı katalog fonksiyonları (`pg_relation_size`, `pg_get_indexdef`, `pg_get_expr`, CHECK
  için `pg_get_constraintdef`) tabloda kilit alır. Bunu PostgreSQL 18 üzerinde test ederek
  doğruladık. O an kilitli olan bir tablo (ör. çalışan bir migration) snapshot'ı durdurmaz.
  Bu tablonun boyutu `relpages × block_size` ile tahmin edilir, tanım metinleri `null`
  bırakılır, ve rapora `SIZE_ESTIMATED` / `DEFINITIONS_INCOMPLETE` uyarıları eklenir.

**Gölge veritabanı analiz edilen SQL'i güvenilmez kabul eder.** `--shadow` ile script'teki DDL
ölçülmek için gölgede gerçekten çalıştırılır. CI'da bu SQL bir PR'dan gelir, bu yüzden:

- Analiz edilen her ifade ve her EXPLAIN, superuser olmayan ayrı bir **login rolüyle**
  (`preflight_runner`) çalışır. Bu rolle `COPY ... PROGRAM`, sunucu dosyası okuma
  (`pg_read_file`) ve C ya da untrusted dillerde fonksiyon tanımlama mümkün değildir
  ([önceden tanımlı roller](https://www.postgresql.org/docs/18/predefined-roles.html)).
  Superuser bağlantısında `SET ROLE` kullanmak yetmezdi, çünkü SQL `RESET ROLE` ile geri
  dönebilirdi. Gölgedeki nesnelerin sahibi bu roldür; sıradan migration'lar çalışmaya devam eder.
- Superuser bağlantısı yalnızca gölgeyi kurmak için kullanılır: şema, istatistik aktarma ve
  dosya boyutları. Nesneler (eklentiler hariç) yine runner rolüyle oluşturulur.
- **Snapshot'ı kod gibi koruyun.** Gölgedeki tanımlar snapshot dosyasından gelir; dosyayı değiştirebilen,
  gölgede çalışacak SQL'i seçer. Eklentiler ve runner rolünün oluşturamadığı nadir nesneler (ör. LEAKPROOF
  fonksiyon) yalnızca atılabilir Docker konteynerinde superuser ile oluşturulur. `--shadow-dsn` sunucusunda
  her şey runner rolüyle çalışır: yalnızca PostgreSQL'in trusted saydığı eklentiler kurulabilir (`dblink`,
  `postgres_fdw` ya da untrusted diller kurulamaz), gerisi "oluşturulamadı" olarak raporlanır. Değiştirilmiş
  bir snapshot o sunucuda superuser SQL'i (`COPY ... TO PROGRAM`) çalıştıramaz. PostGIS gibi trusted olmayan
  bir eklentiye ihtiyacınız varsa adını verin: `--shadow-allow-extension postgis` (birden çok kez verilebilir).
  Yalnızca bu adlar superuser ile kurulur; PostgreSQL eklentinin sunucudaki kendi kurulum betiğini çalıştırır. Snapshot'ı CI artifact'i olarak paylaşıyorsanız erişimi kısıtlayın;
  herkese açık depolarda `--redact '*'` kullanın. Snapshot ve rollback dosyaları yalnızca sahibinin
  okuyabileceği izinle (0600) yazılır.
- Her ifade **120 sn sonra dışarıdan iptal edilir.** İptal, superuser oturumundan
  `pg_cancel_backend` ile yapılır. Analiz edilen SQL kendi `statement_timeout` değerini
  değiştirebilir, ama bu iptali engelleyemez.
- Container Linux yetkileri olmadan çalışır (`--cap-drop ALL`). Yalnızca resmi imajın
  açılışta veri dizinini `postgres` kullanıcısına devretmesi için gereken birkaç yetki
  geri verilir. Ayrıca `no-new-privileges` ve süreç sınırı (`--pids-limit 512`) uygulanır.

Testler bu sınırları gerçek PostgreSQL 18 üzerinde doğrular (`tests/test_shadow.py`). `--shadow-dsn` ile runner
rolü, dışarıdan iptal ve yalnızca kurulumda süper kullanıcı aynı kalır; container kısıtları ise size kalır.

## Mimari

```
preflight/
  parser/      SQL'i PostgreSQL'in kendi parser'ıyla (pglast / libpg_query, PG 18) ayrıştırır
  metadata/    Salt-okunur bağlantı + şema/istatistik snapshot'ı (JSON)
  shadow/      server.py (Docker container), ddl.py (snapshot → DDL), database.py (istatistik
               aktarımı, ayarlar, sparse dosyalar, script DDL'inin uygulanması)
  analyzers/   impact.py (satır, cascade, trigger), locks.py + lock_catalog.py (kilitler),
               triggers.py (PL/pgSQL analizi), estimates.py (EXPLAIN), pipeline.py;
               plan_diff.py + plan_compare.py (plan karşılaştırma);
               migration.py (ölçülen iş, bulgular, güvenli alternatifler);
               sequences.py (sequence taşması); replication.py (publication'lar); wraparound.py;
               (Aşama 6) rollback
prototypes/    İstatistik aktarımı prototipi ve sonuç raporu
  scoring/     risk.py: 🟢 / 🟡 / 🔴 risk skoru, gerekçeler ve eşikler
  output.py    JSON ve rich terminal çıktısı
  ci.py        CI modu (dosya bulma, çok dosyalı analiz, karar)
  analyzers/rollback.py  IDE modu geri alma: yedek + ters betik
  report_md.py PR yorumu / job özeti (Markdown)
  github.py    GitHub API (yapışkan PR yorumu), job özeti, step çıktıları
  config.py    .preflight.toml
  i18n.py      mesaj dili (tr / en)
  cli.py       typer CLI
action.yml     GitHub Action (composite)
examples/      Örnek iş akışları ve yapılandırma
vscode-extension/  VS Code eklentisi (TypeScript; CLI'yi çağırır)
benchmarks/    TPC-H biçimli benchmark (run_benchmark.py) ve sonuç raporu (RESULTS.tr.md)
```

## Geri bildirim: tahmin doğru muydu?

Süre modeli tek makinede, birkaç veri setiyle ölçüldü. Kontrol ettiğiniz bir ifadeyi sonra çalıştırdıysanız tahmin
edilen ve gerçek süreyi [bu formla](https://github.com/Zeynepkaya28/sql-preflight/issues/new?template=estimate.yml) bildirin.
Tutan tahminler de işe yarar. Kayıtlar herkese açıktır: tablo ve kolon adlarını değiştirin, snapshot eklemeyin.

## Testler

```bash
pytest
```

Veritabanı testleri `testcontainers` ile Docker'da gerçek bir **PostgreSQL 18** başlatır.
Docker erişilemiyorsa bu testler atlanır (`skip`) ve bu durum açıkça raporlanır.
Yalnızca DB'siz testler için: `pytest -m "not postgres"`.
