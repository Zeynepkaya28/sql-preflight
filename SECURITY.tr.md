# Güvenlik politikası

[English](SECURITY.md) · **Türkçe**

## Açık bildirme

Bir güvenlik açığı bulduysanız **herkese açık bir issue açmayın**. Deponun *Security* sekmesindeki
**Report a vulnerability** düğmesiyle özel olarak bildirin. Bildirimde şunlar yardımcı olur:

- etkilenen sürüm (`preflight --version`) ve komut (`check`, `ci`, `snapshot`, `rollback`, Action),
- açığı yeniden üreten en küçük örnek (SQL, yapılandırma, iş akışı),
- olası etki (ör. canlıya yazma, satır verisi okuma, CI'da kod çalıştırma, sır sızması).

Bildirimlere bir hafta içinde yanıt verilmesi hedeflenir. Düzeltme yayınlanana kadar ayrıntılar
gizli tutulur.

## Desteklenen sürümler

Yalnızca en son `0.x` sürümü (`v0` etiketi) güvenlik düzeltmesi alır.

## Kapsam

Özellikle şu güvenceler kapsam içindedir; bunları bozan her durum bir güvenlik açığıdır:

- Araç canlı veritabanına **hiçbir koşulda yazmaz**; bağlantılar salt-okunurdur.
- Canlıdan **satır verisi okunmaz**. Tek istisna, açık onayla çalışan `rollback` komutudur.
- Gölge veritabanında analiz edilen SQL, superuser olmayan bir rolle ve kısıtlı bir container'da çalışır.
- GitHub Action'da girdiler betiklere enjekte edilemez. PR yorumu güvenilmeyen girdiyi temizler.

Ayrıntılar: [README — Güvenlik modeli](README.tr.md#güvenlik-modeli) ([English](README.md#security-model)).

## Tedarik zinciri

- Action ve iş akışlarındaki tüm üçüncü taraf action'lar commit SHA'sına sabitlenmiştir.
- Action'ın Python bağımlılıkları, build aracı dahil, hash'leriyle kurulur (`requirements/`).
  Çalışma anında PyPI'dan çözümleme yapılmaz.
- Sürümler etiketten otomatik derlenir ve Sigstore ile imzalı derleme kaynağı (build provenance)
  kaydı eklenir. Bir wheel'i doğrulamak için:
  `gh attestation verify sql_preflight-<sürüm>-py3-none-any.whl --repo Zeynepkaya28/sql-preflight`
- PyPI'a yalnızca bir release yayınlandığında, release'teki wheel'in derleme kaydı doğrulandıktan sonra,
  token'sız (trusted publishing, OIDC) yükleme yapılır. Container imajı (`ghcr.io`) da imzalı derleme
  kaydıyla yayınlanır; temel imajlar digest ile sabitlenmiştir ve imaj root olmayan bir kullanıcıyla çalışır.
- Dependabot sabitlenmiş sürümleri günceller. CodeQL her push'ta kodu tarar.
