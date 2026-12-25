# SQL PreFlight — VS Code eklentisi

[English](https://github.com/Zeynepkaya28/sql-preflight/blob/main/vscode-extension/README.md) · **Türkçe**

PostgreSQL 18 sorgularının ve migration'larının canlıdaki etkisini, **çalıştırmadan önce**
editörde gösterir. Tüm analizi `preflight` CLI'si yapar; eklenti onu çalıştırır ve sonucu gösterir.

Komutlar ve mesajlar VS Code Türkçeyken Türkçe, diğer dillerde İngilizcedir. Rapor mesajları `sql-preflight`
0.4.42'den itibaren editörün dilini izler; `PREFLIGHT_LANG` ya da `.preflight.toml` içindeki `lang` bunu değiştirir.

## Ne gösterir?

- **CodeLens** (her ifadenin üstünde): risk seviyesi, tahmini satır sayısı, en güçlü kilit ve süresi,
  güvenli alternatif sayısı. Tıklayınca ayrıntı paneli açılır.
- **Sorunlar paneli**: 🔴 ifadeler hata, 🟡 ifadeler uyarı olarak görünür; sözdizimi hataları doğru
  satır ve sütunda gösterilir.
- **Hızlı düzeltme** (💡): güvenli alternatifi olan ifadeleri tek tıkla dönüştürür; örneğin
  `CREATE INDEX` → `CREATE INDEX CONCURRENTLY`, `ADD CONSTRAINT` → `NOT VALID` + `VALIDATE`.
- **Ayrıntı paneli**: gerekçeler, kilitler, ölçülen iş, alternatifler, kabul edilen riskler ve
  analiz sınırları.
- **Durum çubuğu**: dosyanın genel risk seviyesi.
- **Geri alma betiği** (sağ tık → *Geri alma betiği oluştur*): `UPDATE` / `DELETE` ifadesinin
  değiştireceği satırları canlıdan salt-okunur okur, FK cascade ile etkilenecek alt tabloları da
  yedekler ve geri alma betiğini açar. Betik **çalıştırılmaz**; siz inceleyip çalıştırırsınız.

## Kurulum

1. CLI'yi kurun: `pip install sql-preflight` (veya depoyu klonlayıp `pip install -e .`).
2. Eklentiyi derleyin: `npm install && npm run compile`. VS Code'da *Run Extension* ile çalıştırın veya
   `npx @vscode/vsce package` ile `.vsix` üretip kurun.

## Ayarlar

| Ayar | Açıklama |
|---|---|
| `sqlPreflight.cliPath` | `preflight` komutunun yolu |
| `sqlPreflight.snapshot` | `preflight snapshot` ile alınmış snapshot (önerilen) |
| `sqlPreflight.estimateSource` | `none` (en hızlı) · `shadow` (gölge veritabanı, Docker gerekir) · `live` (canlıda düz EXPLAIN) |
| `sqlPreflight.searchPath` | Nitelenmemiş tablo adları için şema sırası |
| `sqlPreflight.analyzeOnSave` | Kaydedince analiz et |
| `sqlPreflight.maxRollbackRows` | Geri alma için ifade başına satır sınırı |

## Güvenlik

- **Canlı bağlantı** *SQL PreFlight: Canlı bağlantıyı ayarla* komutuyla girilir ve VS Code'un
  güvenli deposunda (SecretStorage) saklanır; ayar dosyalarına yazılmaz. CLI'ye komut satırında
  değil ortam değişkeniyle (`SQL_PREFLIGHT_DSN`) aktarılır, bu yüzden işlem listesinde görünmez.
  Yazma yetkisi olmayan bir rol kullanın.
- **CLI kabuk olmadan çağrılır** (`execFile`); dosya adları ve ayarlar komut olarak yorumlanamaz.
- **Ayrıntı paneli** betik çalıştırmaz (`enableScripts: false`, sıkı CSP); SQL'den gelen her şey
  kaçışlanır.
- **Geri alma** canlıdan satır okuyan tek özelliktir. Her seferinde onay ister; yedek çalışma
  alanındaki `.preflight-rollback/` dizinine yazılır ve bu dizine otomatik `.gitignore` eklenir.

## Geliştirme

```bash
npm install
npm test        # derler ve node:test birim testlerini çalıştırır
```

Birim testleri, CLI'nin gerçek JSON çıktılarını (`test/fixtures/`) kullanır. Eklentinin okuduğu alanlar
`src/contract.json` dosyasındadır. Python tarafındaki `tests/test_vscode_contract.py`, CLI'nin bu alanları
ürettiğini doğrular ve `UPDATE_VSCODE_FIXTURES=1` ile fixture'ları yeniler.
