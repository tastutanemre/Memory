# mem — Yapay Zekâ Ajanları İçin Yerel İkinci Beyin (MCP) Motoru

**`mem`**, yapay zekâ kodlama ajanları ve masaüstü asistanları için geliştirilmiş **sıfır harici bağımlılıklı**, **yerel öncelikli (local-first)**, **çok ajanlı eşzamanlılığa dayanıklı** ve **Obsidian uyumlu** bir mühendislik hafızası motorudur.

Projelerinizde alınan mimari kararları (**ADR**), kullanıcı düzeltmelerinden doğan kalıcı kuralları, oturumlar arası devir özetlerini ve açık iş kalemlerini doğrudan bilgisayarınızdaki **düz Markdown (`.md`)** dosyalarında saklar; **Model Context Protocol (MCP)** üzerinden kullandığınız tüm yapay zekâ araçlarının (**Claude Code, Claude Desktop, OpenAI Codex / ChatGPT, Google Antigravity, Devin**) tek ve tutarlı bir hafızayı paylaşmasını sağlar.

---

## İçindekiler

1. [Neden `mem`? Hangi Problemleri Çözer?](#1-neden-mem-hangi-problemleri-çözer)
2. [Temel Tasarım İlkeleri](#2-temel-tasarım-ilkeleri)
3. [Nasıl Çalışır? (Derinlemesine Mimari)](#3-nasıl-çalışır-derinlemesine-mimari)
4. [Adım Adım Kurulum Rehberi](#4-adım-adım-kurulum-rehberi)
5. [Günlük Kullanım Akışı (Yaşam Döngüsü)](#5-günlük-kullanım-akışı-yaşam-döngüsü)
6. [MCP Araçları ve Prompt'lar (Tam Referans)](#6-mcp-araçları-ve-promptlar-tam-referans)
7. [Komut Satırı (CLI) Tam Referansı](#7-komut-satırı-cli-tam-referansı)
8. [Güvenlik Modeli ve Hassas Veri Kalkanı (DLP)](#8-güvenlik-modeli-ve-hassas-veri-kalkanı-dlp)
9. [Opsiyonel: Gemini Decisions Danışmanı (`personal` Profil)](#9-opsiyonel-gemini-decisions-danışmanı-personal-profil)
10. [Kasa Yapısı, Obsidian Uyumu ve Bakım (`compact` & Git Yedeği)](#10-kasa-yapısı-obsidian-uyumu-ve-bakım-compact--git-yedeği)
11. [Ortam Değişkenleri ve Veri Dizinleri](#11-ortam-değişkenleri-ve-veri-dizinleri)
12. [Bilinen Sınırlar ve Sorun Giderme (SSS)](#12-bilinen-sınırlar-ve-sorun-giderme-sss)
13. [Test Paketi ve Katkı](#13-test-paketi-ve-katkı)

---

## 1. Neden `mem`? Hangi Problemleri Çözer?

Modern yazılım geliştirmede tek bir yapay zekâ aracı veya tek bir sohbet penceresi kullanılmıyor; aynı gün içinde bir araçta mimari planlama yapılırken diğerinde kod yazılıyor, bir başkasında test ve inceleme yürütülüyor. Bu çalışma biçimi beş temel soruna yol açar:

### 1.1. Oturumlar ve Araçlar Arası Hafıza Kaybı (Bağlam Amnezisi)
Her yeni sohbet sıfır hafızayla başlar. Projenizin kurallarını, kodlama standartlarını, dün gece yarım kalan işleri ve dikkat edilmesi gereken tuzakları her seferinde farklı araçlara tekrar anlatmak hem zaman hem de ciddi token kotası yakar. `mem`, oturum başında tek bir `memory_bootstrap` çağrısıyla kimliğinizi, kurallarınızı, son oturum devir kartını ve açık konuları ajana otomatik yükler.

### 1.2. "Buna Neden Böyle Karar Vermiştik?" Erozyonu
Bir projede haftalar önce somut bir nedenle reddedilmiş bir mimari yaklaşım (örneğin *"Neden WebSocket yerine SSE seçildi?"* veya *"Neden bu uçta önbellek kapalı?"*), bağlamı bilmeyen yeni bir ajan tarafından tekrar "iyileştirme" diye önerilebilir. `mem`, kararları gerekçesi ve alternatifleriyle birlikte **ADR (Architecture Decision Record)** olarak kaydeder; bir karar değiştiğinde eski kararı silmek yerine `supersedes` (yerine geçme) bağıyla tarihçeyi korur ve aramalarda yalnızca yürürlükteki kararı öne çıkarır.

### 1.3. Manuel Not Tutma Yükü ("Notion Mezarlığı" Sorunu)
Geliştiriciler kod yazarken ayrıca bir dokümantasyon aracına geçip düzenli not tutmakta zorlanır; klasör yapıları karmaşıklaştıkça not sistemi terk edilir. **`mem`'de notları insan değil, işi yapan ajanlar yazar.** Siz normal şekilde çalışırsınız; ajanlar karar alındığında ADR yazar, onları düzelttiğinizde kalıcı kural ekler, iş bittiğinde devir kartını bırakır. Siz yalnızca istediğinizde klasörü Obsidian veya herhangi bir editörde açıp okursunuz.

### 1.4. Kurumsal Güvenlik, EDR/DLP ve Bulut Gizliliği Engeli
Pek çok "AI hafıza" aracı; kaynak kodunuzu dış bulut sunucularına gönderir, arka planda sürekli çalışan servisler (daemon) kurar, gizli kabuk betikleri çalıştırır ya da onlarca üçüncü parti Python/C++ bağımlılığı (`pip install`) gerektirir. Kurumsal iş bilgisayarlarında bu araçlar EDR/DLP güvenlik yazılımlarına takılır veya şirket verisini dışarı sızdırma riski taşır.
- **`mem` çekirdeği (`src/mem/`) %100 çevrimdışıdır:** İçinde tek bir ağ modülü (`http`, `urllib`, `socket`, `ssl`) veya alt süreç (`subprocess`) çağrısı dahi bulunmaz; yalnızca Python 3.11+ standart kütüphanesiyle çalışır.

### 1.5. Çok Ajanlı Çalışmada Birbirini Ezen Notlar (Yarış Koşulları)
Aynı projede aynı anda hem bir planlama ajanı (ör. Claude) hem bir uygulama ajanı (ör. Antigravity veya Codex) çalıştığında düz dosyaya yazan basit sistemler birbirinin açık konularını ve notlarını ezer. `mem`; işletim sistemi dosya kilitleri, atomik dosya değişimi, `sha256` iyimser kilitleme ve **ajan (`harness`) bazlı açık konu sahipliği** ile çok ajanlı yarış koşullarını güvenli biçimde yönetir.

---

## 2. Temel Tasarım İlkeleri

| İlke | Uygulama Biçimi |
|---|---|
| **Kalıcı notlar Markdown dosyalarındadır** | Kararlar, kurallar ve oturum kartları kasada okunabilir. `mem sync` arama indeksini bu dosyalardan yeniden kurabilir. SQLite içindeki yerel kullanım sayaçları yalnız o veritabanında saklanır. |
| **Sıfır Harici Bağımlılık** | Sanal ortam (`venv`), `pip install`, Docker veya harici veritabanı sunucusu gerektirmez. Python 3.11+ kurulu her makinede doğrudan `python mem.py` ile çalışır. |
| **Sıfır Arka Plan Servisi** | Sistem açılışına yerleşen gizli bir daemon yoktur. MCP sunucusu yalnızca IDE/asistan açıkken standart girdi/çıktı (`stdio`) üzerinden konuşur ve istemci kapandığında sonlanır. |
| **Önce Beyaz Liste (`projects.json`)** | Proje kapsamındaki istemcilerde kayıtlı olmayan bir klasörde (`cwd`) açılan ajan kasadan tek bir karakter bile okuyamaz ve kasaya hiçbir şey yazamaz (`status: unregistered_workspace`). *(Yalnızca `--vault-scope` ile bağlanan masaüstü sohbet istemcileri tüm kasayı kapsayacak şekilde yapılandırılır.)* |
| **Varsayılan Açık Sır Kalkanı (DLP)** | API anahtarları, JWT'ler, özel anahtarlar (`PEM`/`PGP`), veritabanı bağlantı dizeleri, TCKN ve IBAN verileri diske inmeden önce yakalanır (`work` profilinde yazma reddedilir, `personal` profilinde maskelenir). |
| **Kasa ve Durum İzolasyonu** | Durum dizini (`state_dir`) arama indeksini ve kullanım sayaçlarını (`index.sqlite3`), yazar kilidini (`writer.lock`), oturum yazım günlüğünü (`writelog.jsonl`) ve otomatik yedekleri (`backups/`) kasanın dışında tutar. |

---

## 3. Nasıl Çalışır? (Derinlemesine Mimari)

```mermaid
flowchart LR
    subgraph Clients["Yapay Zekâ İstemcileri"]
        CC["Claude Code\n(--harness claude)"]
        AG["Antigravity\n(--harness antigravity)"]
        CX["Codex / ChatGPT\n(--harness codex)"]
        DV["Devin / Claude Desktop"]
    end

    subgraph Engine["mem Çekirdeği (src/mem/ — %100 Çevrimdışı)"]
        MCP["MCP Stdio Sunucusu\n(JSON-RPC 2.0)"]
        SCOPE["Kapsam & Beyaz Liste\n(resolve_scope)"]
        DLP["DLP Sır Kalkanı\n(block / redact)"]
        LOCK["VaultLock + Atomik Yazma\n(fsync + os.replace)"]
        FTS["Türkçe FTS5 BM25\n+ WikiLink Graf Motoru"]
    end

    subgraph Storage["Yerel Disk"]
        VAULT["Markdown Kasası (vault_root)\nCore · Kurallar · ADR · Devir"]
        STATE["Durum Dizini (state_dir)\nindex.sqlite3 · writer.lock · writelog.jsonl · backups/"]
    end

    subgraph Optional["Opsiyonel Yan Paket (src/mem_advisor/)"]
        ADV["Gemini Decisions API\n(Yalnız personal / redact profilde)"]
    end

    Clients <-->|"stdio"| MCP
    MCP --> SCOPE --> DLP --> LOCK
    LOCK --> VAULT
    LOCK --> STATE
    MCP --> FTS <--> STATE
    FTS -.->|"yalnız izinli profilde\nDLP temiz özet"| ADV
    MCP -.->|"kilit dışında\nçelişki kontrolü"| ADV
```

### 3.1. Kapsam ve Proje Beyaz Listesi (`config.py` & `vault.py`)
Her MCP çağrısı aktif çalışma alanı yolunu (`cwd`) gönderir. `mem`, bu yolu `norm_path` (`realpath` + küçük harf normalizasyonu) ile çözer ve `projects.json` içindeki kayıtlı proje kökleriyle karşılaştırır:
- İç içe (monorepo) dizinlerde **en uzun eşleşen kök dizin** kazanır.
- Çalışma alanı beyaz listede değilse anında `unregistered_workspace` döner; hiçbir kasa verisi dışarı sızmaz.
- Proje kapsamında çalışan bir ajan başka bir projenin özel notlarını okuyamaz ve yamayamaz (`projects/<diğer>/...` erişimi reddedilir); yalnızca kendi projesine ve `knowledge/` altındaki ortak bilgi notlarına erişebilir. *(Masaüstü genel sohbet için `--vault-scope` ile bağlanan `claude-desktop` ise bilerek tam kasa kapsamında çalışır.)*

### 3.2. Artımlı İndeksleme ve Başlık Duyarlı Pasajlama (`store.py`)
Arama veya `bootstrap` çağrıldığında `sync_vault` çalışır:
1. Kasa içindeki `.md` dosyalarının `(mtime_ns, size_bytes)` değerlerini `documents` tablosuyla karşılaştırır. Değişmemiş dosyalar diskten **hiç okunmaz** (~750 notluk bir kasada değişiklik yokken senkronizasyon ~100 ms mertebesinde tamamlanır). Sembolik linkler ve `.git`, `.obsidian`, `node_modules` dizinleri güvenlik gereği atlanır.
2. Yeni veya değişmiş dosyalar kod bloklarını (` ``` ` / ` ~~~ `) ortadan bölmeden, Markdown başlık hiyerarşisini (`Servis Mimarisi > Önbellek > TTL`) koruyarak ~900 karakterlik anlamlı pasajlara (`passages`) ayrılır.
3. Gövdedeki tüm `[[WikiLink]]` bağlantıları `links` tablosuna, karar geçersiz kılma ilişkileri `supersedes` tablosuna işlenir.

### 3.3. Türkçe Kök/Ek Duyarlı Arama ve Graf Sıralaması (`turkish.py` & `search.py`)
Standart tam metin arama motorları Türkçe sondan eklemeli kelimelerde başarısız olur (`"önbellek"` notunu `"önbellekteki"` veya `"önbelleklerimizden"` sorgusuyla bulamaz). `mem` bunu harici kütüphane kullanmadan çift katmanlı indekslemeyle çözer:
- **Çift Katmanlı FTS5:** Pasajın orijinal metni `unicode61` ile indekslenirken, `shadow_terms` sütununa Türkçe karakterleri katlanmış (`ğ→g, ü→u, ş→s, ı→i, ö→o, ç→c`) ve yaygın çekim/iyelik/hal ekleri kontrollü olarak soyulmuş gölge kökler yazılır (`bağlantılarından` → `baglant`). Minimum kök uzunluğu koruması sayesinde `PostgreSQL`, `OAuth2`, `Redis` gibi teknik terimler bozulmaz.
- **Çok Katmanlı Puanlama:**
  1. FTS5 BM25 ağırlıkları: `başlık (8.0) > başlık_yolu (4.0) > gövde (2.0) > gölge_kök (1.5)`.
  2. Aktif projeye ait belgelere `×1.25` proje çarpanı; `decision` ve `rule` belgelerine `×1.15` öncelik çarpanı; ham oturum makbuzlarına (`receipt`) gürültüyü azaltmak için `×0.65` ağırlık uygulanır.
  3. **1-Hop `[[WikiLink]]` Graf Yakınlığı:** En yüksek puanlı ilk 3 sonuca doğrudan `[[WikiLink]]` ile bağlı olan komşu notlara `+0.10 × tepe_puan` bağlam bonusu verilir.
- **İsteğe Bağlı Çevrimdışı Eşanlamlılar (`synonyms.json`):** Kasa köküne `{"groups": [["önbellek", "cache", "redis"], ["zamanlanmış", "cron"]]}` biçiminde bir `synonyms.json` dosyası koyduğunuzda sorgu zamanında hem tek kelimeler (Türkçe kök duyarlı) hem çok kelimeli deyimler (`"yapay zeka"` ↔ `"llm"`) FTS5 ifadesine genişletilir; yeniden indeksleme gerekmez ve %100 çevrimdışı çalışır.

### 3.4. `bootstrap` Bağlam Bütçesi ve Taban Pay Algoritması (`vault.py`)
`memory_bootstrap` çağrıldığında ajanın bağlam penceresini şişirmeden en kritik bilgileri sırasıyla birleştirir:
1. **Zorunlu kurallar** her zaman `Core.md` içeriğiyle birlikte gelir. `Kurallar.md` ve `projects/<slug>/Kurallar.md` içindeki istemci etiketleri hem araç ailesini hem tam istemci adını destekler. Örneğin `harness-claude` Claude Code ve Claude Desktop ile, `harness-claude-desktop` yalnız Claude Desktop ile eşleşir. Proje kuralları konuya göre ancak çağrıda açıkça `tags` verildiğinde süzülür.
2. **Garantili Devir Katmanı (`Açık konular` → `Son oturum`):** Oturum devri, arama ipucundan daha kritiktir. `Açık konular` bölümü üstte yer aldığında `Son oturum` kartlarındaki tekrarlanan `**Açık konular:**` blokları yalnızca bootstrap çıktısından elenir (diskteki `Son-Oturum.md` korunur). Hedef karakter bütçesi şu öncelik sırasıyla çözülür: çağrıdaki `budget_chars` → projedeki `bootstrap_budget_chars` (`projects.json` / `mem project add --budget`) → kasadaki `bootstrap_budget_chars` (`.mem-vault.json` içine `"bootstrap_budget_chars": 16000` eklenerek ayarlanır) → varsayılan `12000`. Zorunlu kurallar bu sınırı doldursa veya aşsa bile `Açık konular` ve `Son oturum` bölümlerinin her birine **en az 1.200 karakter kaynak içerik taban payı** garanti edilir ve bütçe aşımı varsa çıktıya açık bir uyarı notu düşülür.
3. **Görev İpucu Katmanı (`İlgili notlar` / `Bilgi haritası`):** Varsayılan `full` modunda `task_hint` verilmişse makbuzlar dışlanarak (`decision`, `rule`, `knowledge`, `note`, `overview`) en ilgili 4 not kalan bütçeye sığdığı ölçüde eklenir. İsteğe bağlı `map` modu (çağrıda `mode="map"`, projede `mem project add --bootstrap-mode map` veya `.mem-vault.json` içinde `"bootstrap_mode": "map"`) zorunlu kurallara dokunmaz; son oturumun en son kartını tam tutup eski kartları ve uzun serbest açık-konu notlarını tek satırlık işaretçiye indirger ve altına mevcut veriden otomatik üretilen bilgi haritasını (görev ipucu varsa başlık + etiketler + `memory_read` hedefinden oluşan en fazla 8 satır; görev ipucu yoksa etiketlere göre gruplanmış kapsam konu dizini) ekler.

### 3.5. Çok Ajanlı `Acik-Konular.md` Sahipliği ve Serbest Metin Korunumu
Gerçek projelerde `Acik-Konular.md` hem insan/mimari notlarını (alt başlıklar, düz maddeler, paragraflar) hem de ajanların takip ettiği `- [ ]` görev kutularını barındırabilir:
- **Sıfır Satır Kaybı:** `- [ ]` görev kutuları dışındaki tüm başlıklar, paragraflar, düz maddeler (`- **Not:** ...`), tamamlanmış `- [x]` satırları ve kod blokları (` ``` `) karakteri karakterine korunur; ajan görevleri bu serbest metnin altında `## Ajan Açık Konuları` başlığı altında yönetilir.
- **Ajan (`harness`) Sahipliği:** Her görev `- [ ] Görev metni <!-- t:a1b2c3 h:claude -->` biçiminde 6 haneli deterministik kimlik ve onu oluşturan istemci (`h:claude`, `h:antigravity`, `h:codex`, `h:devin`) etiketiyle saklanır. Önceden kalma etiketsiz maddeler otomatik olarak `h:legacy` sahibine atanır.
- **Güvenli Birleştirme (`merge`) ve Çapraz Kapatma (`close_threads`):**
  - Varsayılan `threads_mode='merge'` modunda `claude` ajanı `open_threads=["Yeni iş"]` gönderdiğinde yalnızca `h:claude` maddeleri güncellenir (listeden düşen eski `h:claude` maddeleri kayıpsız olarak `archive/YYYY-MM.md`'ye taşınır); `h:antigravity`, `h:codex` ve `h:legacy` maddelerine **dokunulmaz**.
  - Bir ajanın açtığı işi başka bir ajan tamamladığında `close_threads=["t:a1b2c3"]` (veya maddenin tam metni) ile maddeyi kapatıp arşive taşıyabilir.
  - **Yalnız ekleme (`add_threads`, önerilen):** `add_threads=["Yeni iş"]` hiçbir mevcut maddeyi kapatmadan yeni madde ekler (aynı metin zaten açıksa tekrar eklemez) ve yanıtta `added_threads` kimliklerini döner. Aynı aracın paralel pencereleri bu yolla birbirinin maddesini ezmez; biten iş `close_threads` ile kapatılır. `open_threads` veya `threads_mode='replace'` ile birlikte verilemez (`VaultError`).
  - Değişiklik olmayan çağrılarda dosya yeniden yazılmaz; gereksiz yedek ve Git farkı oluşmaz.

### 3.6. Eşzamanlılık, Atomik Yazma ve Kurtarılabilirlik (`lock.py`)
- Yazma işlemleri `state_dir/writer.lock` üzerinde işletim sistemi kilidi (`msvcrt` / `fcntl`) alır; harici danışman ağ çağrıları diğer ajanları bloklamamak için **kilit dışında** yürütülür ve kilit tekrar alındığında çift-`supersedes` (TOCTOU) ile DLP kontrolleri yeniden doğrulanır.
- Dosyalar doğrudan hedef üzerine yazılmaz; aynı dizinde geçici dosyaya yazılıp `os.fsync` ile diske indirildikten sonra `os.replace` ile atomik olarak değiştirilir.
- Değişen her dosyanın önceki hali `state_dir/backups/` altında zaman damgalı `.bak` olarak saklanır (dosya başına son 20 sürüm otomatik rotasyonla tutulur).

---

## 4. Adım Adım Kurulum Rehberi

### 4.0. Yapay Zekâ Ajanı ile Otonom Kurulum ve Güncelleme (`mem setup`)

Herhangi bir kodlama ajanına (`Devin Desktop`, `Claude Code`, `Codex`, `Antigravity`) bu bölümdeki adımları izlemesini söyleyerek kurulumu veya güncellemeyi devredebilirsiniz:

- **İlk kurulum istemi:** *"https://github.com/tastutanemre/Memory reposundaki README §4.0 adımlarını izleyerek bu aracı çalışma ortamıma kur."*
- **Güncelleme istemi:** *"Bende kurulu olan mem motorunu README §4.0 adımlarını izleyerek son sürüme güncelle."*

#### Ajanlar İçin Deterministik Kurulum / Güncelleme Protokolü
1. **Önce Mevcut Kurulumu Keşfet (İkinci Klon Açma):**
   - Profil kaydına (`%LOCALAPPDATA%\mem-engine\profiles.json` veya `~/.local/share/mem-engine/profiles.json`) ve istemci MCP ayar dosyalarındaki mevcut `mem.py` yoluna bak:
     - **Devin Desktop:** `%APPDATA%\devin\mcp_config.json` *(POSIX: `~/.config/devin/mcp_config.json`)*
     - **Claude Code:** `~/.claude.json`
     - **Claude Desktop:** `%LOCALAPPDATA%\Claude-Data\claude_*\claude_desktop_config.json` veya `%APPDATA%\Claude\claude_desktop_config.json` *(macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`)*
     - **Codex:** `~/.codex/config.toml`
     - **Antigravity:** `~/.gemini/config/mcp_config.json`
   - Mevcut bir `mem.py` klonu tanımlıysa yeni klasöre klonlama; doğrudan mevcut repo dizinine geç.
2. **Kurulu Ortamı Güncelleme:**
   - Mevcut repo dizininde çalışma ağacının temiz olduğunu (`git status --porcelain` boş) **ve** aktif dalın `main` olduğunu (`git rev-parse --abbrev-ref HEAD` çıktısı `main`) doğrula; başka bir dalda veya kirli durumdaysa **işlem yapmadan kullanıcıya sor**.
   - Güncel kodu çek ve yalnızca halihazırda bağlı olan istemcileri + `SKILL.md` kopyalarını yenile:
     ```bash
     git pull --ff-only origin main
     python mem.py setup
     python mem.py doctor
     ```
     *(Varsayılan dışındaki bir profili güncelliyorsan hem `setup` hem `doctor` komutuna aynı `--profile <ad>` değerini geçir.)*
   - Güncellemeden sonra açık bir istemcide yeni bir `memory_*` aracı görünmüyorsa o istemcinin MCP bağlantısını yeniden başlat.
3. **Sıfırdan İlk Kurulum:**
   - Repo henüz diskte yoksa uygun bir araç dizinine klonla (kasayı asla repo içine kurma).
   - **Tahmin etme, sor:** Kullanıcının cümlesinde açıkça belirtilmemişse hangi profili (`work` [`dlp: block`] veya `personal` [`dlp: redact`]) ve algılanan kurulu istemcilerden hangilerini bağlamak istediğini sor (`python mem.py setup --profile <work|personal> --dry-run` çıktısındaki `unconnected_detected` listesini göster).
   - Yalnızca onaylanan istemcileri `--harness <ad>` (veya kullanıcı tümünü isterse `--all-harnesses`) ile bağla ve doğrula *(proje slug'ı otomatik olarak küçük harfe normalize edilir)*:
     ```bash
     python mem.py setup --profile work --vault ~/MemVault/work --project order-service=/dev/repos/order-service --harness devin
     python mem.py doctor --profile work
     ```
   - Son olarak kullanıcıya açık olan istemci uygulamalarını bir kez yeniden başlatmasını bildir.

### 4.1. Gereksinimler ve İndirme
- **Python 3.11 veya üzeri** (Windows, macOS veya Linux; standart SQLite FTS5 desteğiyle gelir).
- Harici paket kurulumu (`pip install`) **gerekmez**.

```bash
git clone https://github.com/tastutanemre/Memory.git
cd Memory
```

### 4.2. Kasa ve Profil Oluşturma (`init`)

Kullanım senaryonuza göre iki temel profil yaklaşımı vardır (aynı makinede ikisini birden ayrı kasalarla kullanabilirsiniz):

#### Seçenek A: Kişisel Bilgisayar (`personal` profili — önerilen)
Hassas verileri otomatik maskeler (`dlp: redact`) ve istenirse kişisel danışman entegrasyonuna izin verir:

```powershell
# Windows (PowerShell)
python mem.py init --profile personal --vault C:\Users\<Kullanici>\MemVault\personal
```
```bash
# macOS / Linux
python3 mem.py init --profile personal --vault ~/MemVault/personal
```

#### Seçenek B: Kurumsal / İş Bilgisayarı (`work` profili — hava boşluklu)
Hassas veri yakalandığında yazmayı tamamen reddeder (`dlp: block`) ve her türlü harici danışman çağrısını kesin olarak kapatır:

```powershell
python mem.py init --profile work --vault C:\Users\<Kullanici>\MemVault\work
```

> **Önemli Kurulum Notları:**
> - `--profile` belirtilmezse güvenlik gereği varsayılan profil `work` (`dlp: block`) olarak açılır.
> - `--vault` belirtilmezse kasa otomatik olarak `~/MemVault/<profil>` altında oluşturulur. **Kasayı `Memory` kod reposunun içine kurmayın;** her zaman repo dışında bağımsız bir dizin seçin.
> - `Core.md` dosyasını bir kez açıp kendinizi, çalışma tarzınızı ve ajanlardan kalıcı beklentilerinizi (ör. *"Kısa cevap ver"*, *"Hatalı fikrime doğrudan itiraz et"*) yazmanız tüm ajanların davranış kalitesini doğrudan yükseltir.

### 4.3. Projelerinizi Beyaz Listeye Ekleyin (`project add`)

Hafızanın aktif olmasını istediğiniz her yazılım projesini kaydedin:

```bash
# Tek kök dizinli ve etiketli proje kaydı (--profile alt komuttan sonra verilir)
python mem.py project add order-service \
  --profile personal \
  --root /dev/repos/order-service \
  --name "Order Service" \
  --description "Sipariş ve stok mikroservisi" \
  --tag python --tag fastapi

# Birden fazla klasörü (ör. web + mobil) aynı projeye bağlama
python mem.py project add commerce-app \
  --profile personal \
  --root /dev/repos/commerce-web \
  --root /dev/repos/commerce-mobile \
  --name "Commerce App" \
  --tag typescript --tag react-native

# Kayıtlı projeleri görüntüleme
python mem.py project list --profile personal
```

### 4.4. Yapay Zekâ Araçlarına Bağlayın (`connect`)

Kullandığınız tüm araçlar için `connect` komutunu çalıştırın. Bu komut mevcut ayarlarınızı bozmaz, ilk değişiklikten önce `.bak` yedeği alır ve her araca kendi `--harness <ad>` kimliğini yazar:

```bash
python mem.py connect claude --profile personal
python mem.py connect claude-desktop --profile personal
python mem.py connect codex --profile personal
python mem.py connect antigravity --profile personal
python mem.py connect devin --profile personal
```

| Hedef (`harness`) | Yazılan MCP Yapılandırması | Yazılan Global Kural Bloğu | Açıklama |
|---|---|---|---|
| `claude` | `~/.claude.json` | `~/.claude/CLAUDE.md` | Claude Code CLI ve IDE eklentisi |
| `claude-desktop` | `claude_desktop_config.json` *(AppData / MSIX / macOS Application Support)* | — | Masaüstü sohbet için `--vault-scope` ile bağlanır |
| `codex` | `~/.codex/config.toml` | `~/.codex/AGENTS.md` | OpenAI Codex CLI ve ChatGPT/Codex Desktop |
| `antigravity` | `~/.gemini/config/mcp_config.json` | `~/.gemini/config/GEMINI.md` | Google Antigravity IDE |
| `devin` | `%APPDATA%\devin\mcp_config.json` *(POSIX: `~/.config/devin/mcp_config.json`)* | `.../devin/AGENTS.md` | Devin Desktop |

- **Önizleme ve Kaldırma:** Dosyalara dokunmadan ne değişeceğini görmek için `--dry-run`, yalnızca `mem` kayıtlarını temiz biçimde kaldırmak için `--uninstall` ekleyin.
- **Skill Dosyası:** `connect` komutuna `--with-skill` ekleyerek `skills/memory/SKILL.md` dosyasını aracınızın global `skills/memory/SKILL.md` klasörüne de kurabilirsiniz (`mem setup` komutu `--no-skill` verilmedikçe bunu otomatik yapar).
- **İstemci Yeniden Başlatma:** `connect` çalıştırdıktan sonra açık olan IDE/masaüstü istemcilerini (Windows'ta sistem tepsisinde çalışan Claude Desktop dahil) bir kez yeniden başlatın.

### 4.5. Kurulumu Doğrulayın (`doctor`)

```bash
python mem.py doctor --profile personal
```

`doctor` Python ve SQLite FTS5 kurulumunu, kasa ile durum dizininin ayrılığını, DLP ayarını, yazar kilidini, indeks bütünlüğünü ve kayıtlı proje köklerini denetler. Ayrıca proje başına zorunlu kural bütçesini, sıkıştırılabilecek makbuzları ve 14 gündür güncellenmeyen açık konuları gösterir.

Kullanım özeti, son 30 günde kaç etkin notun arama sonucunda döndüğünü, bağlamda gösterildiğini veya doğrudan okunduğunu bildirir. Kasa dışındaki SQLite tablosunda bunlar sırasıyla `search_hits`, `bootstrap_hits` ve `read_hits` olarak izlenir. Düşük kullanım tek başına bir notu silmek için gerekçe oluşturmaz.

---

## 5. Günlük Kullanım Akışı (Yaşam Döngüsü)

Kurulumdan sonra günlük kullanımda sizin özel bir komut yazmanıza gerek yoktur; bağlanan global kural bloğu sayesinde ajanlar aşağıdaki döngüyü kendiliğinden yürütür:

```mermaid
sequenceDiagram
    actor User as Geliştirici
    participant Agent as Yapay Zekâ Ajanı
    participant Mem as mem MCP Sunucusu

    User->>Agent: Yeni görev verir ("Sipariş iptal akışını ekle")
    Agent->>Mem: 1. memory_bootstrap(cwd, task_hint="sipariş iptal")
    Mem-->>Agent: Core + Etiketli Kurallar + Açık Konular + Son Oturum + İlgili ADR'ler
    Agent->>Mem: 2. memory_search(cwd, query="iptal iade stok")
    Mem-->>Agent: Önceki ilgili kararlar ve bilgi notları
    User->>Agent: "İptalde stok düşümünü senkron değil olay kuyruğuyla yapalım"
    Agent->>Mem: 3. memory_decide(cwd, title=..., decision=..., session_id="iade-01")
    User->>Agent: "Düzeltme: Servisler arası HTTP çağrısında timeout her zaman 3 sn olsun"
    Agent->>Mem: 4. memory_rule(cwd, rule=..., reason=..., tags=["python"], session_id="iade-01")
    Agent->>Mem: 5. memory_finish(cwd, summary=..., add_threads=["Yük testi"], close_threads=[...], session_id="iade-01")
    Mem-->>Agent: Makbuz + Son-Oturum kartı + Acik-Konular güncellendi
```

### Siz Doğrudan Neler Yapabilirsiniz?
- **Sorular Sorun:** Herhangi bir araçta *"Ödeme servisinde neden iki aşamalı onay seçmiştik?"* veya *"Geçen oturumda hangi açık konular kalmıştı?"* diye sorun; ajan hafızadan kanıtıyla yanıtlar.
- **Obsidian'da Açın:** Kasa klasörünü doğrudan Obsidian'da bir Vault olarak açın. Hazır gelen `.obsidian/graph.json` sayesinde tüm projelerinizi, mimari karar ağınızı ve ortak bilgi notlarınızı renk kodlu bir bilgi grafiği olarak izleyebilirsiniz.
- **Elle Not Ekleyin / Düzenleyin:** `knowledge/` veya `projects/<slug>/` altına istediğiniz `.md` dosyasını elle ekleyebilirsiniz; bir sonraki `memory_bootstrap` veya `memory_search` çağrısında otomatik indekslenir.

---

## 6. MCP Araçları ve Prompt'lar (Tam Referans)

Her proje çağrısında etkin çalışma alanının yolunu `cwd` ile gönderin. İsteğe bağlı `project`, bu yoldan bulunan proje kimliğini doğrular. Aynı oturumdaki `memory_decide`, `memory_rule`, `memory_patch` ve `memory_finish` çağrılarına aynı `session_id` değerini verin. Böylece yazım dökümü, makbuz ve devir kartı aynı oturuma bağlanır. Kimliği belirtmezseniz MCP sunucusu süreç içinde bir kimlik üretir ve açık kimlik verilmeden yapılan başarılı `memory_finish` çağrısından sonra yenisini kullanır.

### `memory_bootstrap`

Oturum başında bağlamı yükler.

- `cwd` etkin çalışma alanını belirtir. `task_hint` görev metnini, `tags` proje kuralı konu etiketlerini ve `harness` istemciyi belirtir. Sunucu `--harness` ile başlatıldıysa bu kimlik önceliklidir. `project` ile proje doğrulanabilir.
- `budget_chars` 500–50000 arası bir hedef bütçedir. `mode`, `full` veya `map` olabilir. Her iki seçimde de öncelik sırası çağrı, proje ayarı ve kasa ayarıdır. Hiçbiri verilmezse 12000 karakter ve `full` kullanılır.
- **Davranış:** Zorunlu kurallar asla kesilmez; `Açık konular` ve `Son oturum` bölümleri her biri en az `1200` karakter taban pay alır (bu nedenle zorunlu kurallar büyükse toplam metin `budget_chars` değerini ~`2400+` karakter aşabilir). Kayıtsız dizinde `status: unregistered_workspace` döner.

### `memory_search`

Türkçe kök/ek duyarlı FTS5 BM25 + `[[WikiLink]]` graf yakınlığıyla arama yapar.

- `query` ile metin arayın veya yalnız `tags` ile not listeleyin. İkisini birlikte verdiğinizde sonuçlar istenen etiketlerin tamamını taşır. Örneğin `memory_search(cwd=..., tags=["python", "api"])` iki etiketi de taşıyan notları getirir. Her sonuçta `doc_id`, `heading_path` ve tam dosyanın `sha256` değeri bulunur.
- Diğer parametreler `limit` (1–30, varsayılan 8), `include_superseded`, `include_archived` (ikisi de varsayılan olarak kapalı) ve `project`tir.
- **Davranış:** Proje kapsamında arama yapılırken başka projelerin notları ve projesiz (`project: null`) ham makbuzlar sonuçlara sızmaz; ortak `knowledge/` notları dahil edilir. `include_archived=true` ile proje kapsamında projenin arşivlenmiş notları (ör. `compact` ile sıkıştırılmış makbuzlar) ve `archive/YYYY-MM.md` içinde yalnız o projenin işaretli bölümleri (`<!-- proje: <slug> -->`, `<!-- kurallar: projects/<slug>/Kurallar.md -->`) gelir; başka projelerin ve genel kuralların arşiv bölümleri gelmez. Arşiv notunun tamamı yine yalnız kasa kapsamında `memory_read` ile okunabilir.

### `memory_search_miss`

Arama beklenen notu kaçırdığında `cwd`, `query` ve `expected` ile çağırın. `expected`, kapsamdan erişilebilen mevcut notun kasa içi yoludur. İsteğe bağlı `note` ve sorgu DLP denetiminden geçer. Aynı sorgu ve hedef çifti bir kez kaydedilir. Kayıt dosyası projede `projects/<slug>/olcum/kacan-aramalar.jsonl`, kasa kapsamında `olcum/kacan-aramalar.jsonl` yolundadır ve kasa yedeğine girer.

CLI'da `miss` kaçan aramaları kaydeder veya listeler. `eval` bunları ve isteğe bağlı ayrı soru setini ölçer. Her test vakasında `expected` ilk üçte bulunması gereken notu, `forbidden` (`yasak`) sonuçlarda görünmemesi gereken yolları, `expect_empty` (`bos_bekle`) boş sonuç beklentisini belirtir. `canary` (`kanarya`) ile verilen dizeler hem görünen yanıtta (`canary_leaks`) hem dönen belgelerin tam metninde (`canary_in_returned_doc`) aranır. §7'de çalıştırılabilir bir örnek ve `--strict` çıkış kodları bulunur.

### `memory_read`
Belirtilen notun tam içeriğini (veya isteğe bağlı `heading` / `start_line`–`end_line` ile yalnızca ilgili bölüm/satır aralığını), ayrıştırılmış frontmatter bilgisini ve güncel tam dosya `sha256` özetini döndürür.
- **Parametreler:** `path` *(zorunlu, kasa içi göreli yol)*, `heading` *(isteğe bağlı — `memory_search` sonucundaki `heading_path`, alt başlıklar dahil)*, `start_line` / `end_line` *(isteğe bağlı, 1-tabanlı)*, `cwd`, `project`.
- **Davranış:** Kısmi okumada tam `content`/`body` dönmez, yalnız `section`, satır aralığı ve tam dosyanın `sha256`'sı döner (`memory_search` de `sha256` döndürdüğü için arada değişiklik olup olmadığı kıyaslanabilir). Proje kapsamında `archive/YYYY-MM.md` dosyası yalnızca `heading` ile ve yalnızca o projeye ait işaretli bölümler için okunabilir; tam okuma, satır aralığı ve başka projenin bölümleri reddedilir.

### `memory_decide`
Mimari veya ürün kararını `projects/<slug>/kararlar/YYYY-MM-DD-<baslik>.md` (veya `shared=true` ise `knowledge/kararlar/`) altına ADR olarak yazar ve proje merkez dosyasındaki `[[WikiLink]]` indeksini günceller.
- **Parametreler:** `title` *(zorunlu)*, `decision` *(zorunlu)*, `cwd`, `context`, `alternatives`, `rationale`, `supersedes` *(string listesi — eski ADR yolları veya dosya adları)*, `sources` *(string listesi)*, `tags` *(string listesi)*, `shared` *(bool)*, `force` *(bool)*, `session_id`, `harness`.
- **Uyarı Kapıları:**
  - Benzer aktif bir karar zaten varsa yazmaz ve `status: "duplicate_warning"` döndürür.
  - Opsiyonel danışman açıksa ve karar önceki bir ADR ile çelişiyor veya henüz kesinleşmemiş ("belki/düşünüyoruz") görünüyorsa `status: "advisor_warning"` döndürür.
  - Eski kararın yerine geçmek için `supersedes` verilir (zaten geçersiz kılınmış bir karar tekrar `supersedes` yapılamaz); kullanıcı onayıyla uyarıyı aşmak için `force=true` kullanılır.

### `memory_rule`
Kullanıcı düzeltmesinden çıkan kalıcı kuralları ekler, günceller veya kaldırır.
- **Parametreler:** `rule` *(zorunlu)*, `cwd`, `reason` *(gerekçe)*, `scope` *(`'global'` veya proje slug'ı)*, `tags` *(string listesi — ör. `["android", "gradle"]`)*, `supersedes` *(değiştirilecek eski kural metni)*, `remove` *(bool — `true` ise eşleşen kuralı kaldırır)*, `session_id`, `harness`.
- **Davranış:** Mükerrer kuralları engeller (`status: "duplicate"`). `supersedes` veya `remove=true` kullanıldığında eski kural silinmeden önce kayıpsız ve idempotent biçimde `archive/YYYY-MM.md` dosyasına arşivlenir; böylece `Kurallar.md` şişmez.

### `memory_patch`
Mevcut bir notu `sha256` iyimser kilidiyle cerrahi olarak günceller.
- **Parametreler:** `path` *(zorunlu)*, `expected_sha256` *(zorunlu)*, `edits` *(zorunlu, `[{"old": "...", "new": "..."}]`)*, `cwd`, `project`, `session_id`, `harness`.
- **Davranış:** Dosya başka bir ajan tarafından değiştirilmişse `ConcurrencyConflictError` döner. Her `old` metni dosyada tam olarak **1 kez** geçmelidir.

### `memory_finish`
Anlamlı bir iş tamamlandığında oturum makbuzu (`receipts/YYYY-MM/<hash>.md`), `Son-Oturum.md` devir kartı (son 3–5 kart aktif tutulur, eskiler `archive/YYYY-MM.md`'ye kayar) ve `Acik-Konular.md` güncellemesini tek yazar kilidi (`VaultLock`) altında, her dosya için ayrı atomik yazımla (`fsync` + `os.replace`) yürütür.
- **Parametreler:** `summary` *(zorunlu)*, `cwd`, `add_threads` *(string listesi — yalnız ekler; önerilen)*, `open_threads` *(string listesi — kendi listesini baştan yazar)*, `close_threads` *(string listesi — `t:<id>` veya tam metin)*, `threads_mode` *(`'merge'` varsayılan | `'replace'`)*, `refs` *(string listesi)*, `session_id` *(string)*, `harness` *(string — sunucuda `--harness` yapılandırılmışsa sunucu kimliği her zaman önceliklidir)*.
- **Atomik Ön Doğrulama:** `close_threads` içinde belirsiz (birden fazla maddeyle eşleşen) bir seçici varsa hiçbir makbuz, oturum kartı veya arşiv yazılmadan önce `VaultError` döner.

### `memory_session_writes` ve `memory_session_undo` (Salt Okunur)
Bir oturumun hangi notları değiştirdiğini ve geri alma önizlemesini dosyalara dokunmadan raporlar (`state_dir/writelog.jsonl`, 30 gün saklama; `index.sqlite3` silinip yeniden kurulsa da korunur).
- **`memory_session_writes`:** `cwd`, isteğe bağlı `session_id`, `harness`, `limit`, `project`. Oturum verilmezse son oturumları özetler; verilirse her notun yedek durumunu ve sonradan başka oturum/dış değişiklik olup olmadığını gösterir.
- **`memory_session_undo`:** `cwd`, `session_id` *(zorunlu)*, isteğe bağlı `harness`, `project`. Yalnız geri alma planı üretir (`applied: false`), hiçbir dosyaya dokunmaz.

### `memory_audit` (İsteğe Bağlı, Salt Okunur)
Kullanıcı istediğinde kırık `[[WikiLink]]` ve yerel Markdown bağlantılarını raporlar. Açık bir iş veya PR için aynı kimlikle daha sonraki bir tamamlanma kaydı bulursa maddeyi `eskimiş adayı` olarak işaretler. Yeterli yerel kanıt bulamadığı maddeleri `doğrulanamadı` olarak listeler. Kullanıcı kanıtı inceleyip kapatmayı onayladığında `memory_finish` çağrısında `close_threads` verin.

### Hazır MCP Prompt'ları
`prompts/list` ve `prompts/get` destekleyen istemcilerde (ör. Devin `/mcp__mem__*`, Claude):
- **`start`** (`task`): Oturumu `memory_bootstrap` ile başlatır.
- **`decide`** (`title`): Alınan kararı mükerrer kontrolü yaparak ADR olarak kaydeder.
- **`wrapup`** (`summary`): Oturumu `memory_finish` ile kapatır.

---

## 7. Komut Satırı (CLI) Tam Referansı

Komutu `mem.py` dosyasının bulunduğu dizinden çalıştırın. Örneklerdeki `/dev/repos/order-service` yolunu kendi proje kökünüzle değiştirin. Kasa seçmek için alt komuttan sonra `--profile <ad>` veya `--vault <yol>` verin. Yapılandırılmış çıktı sunan komutlarda `--json` kullanabilirsiniz.

```bash
# Kasa, profil ve proje kaydı
python mem.py init --profile personal --vault ~/MemVault/personal
python mem.py profiles
python mem.py project add order-service --root /dev/repos/order-service --name "Order Service" --description "Sipariş ve stok mikroservisi" --tag python --budget 12000 --bootstrap-mode full
python mem.py project list
python mem.py doctor --profile personal

# Karar, kural ve yazım günlüğü için ortak oturum kimliği
python mem.py decide --cwd /dev/repos/order-service --title "Önbellek katmanı" --decision "Redis kullanılacak" --tag python --tag performans --session oturum-01
python mem.py rule "Şema değişikliğine geri alma adımını ekle" --cwd /dev/repos/order-service --reason "Sürüm geçişini geri alabilmek için" --session oturum-01

# Çağrıya özel bilgi haritası, metin araması ve yalnız etiketle arama
python mem.py bootstrap --cwd /dev/repos/order-service --task "Önbellek katmanı" --mode map
python mem.py search --cwd /dev/repos/order-service "önbellek kararları" --limit 10
python mem.py search --cwd /dev/repos/order-service --tag python --tag performans --json

# Proje merkezini başlık veya satır aralığıyla okuma
python mem.py read --cwd /dev/repos/order-service "projects/order-service/Order Service.md" --heading "Bağlantılar"
python mem.py read --cwd /dev/repos/order-service "projects/order-service/Order Service.md" --start-line 1 --end-line 5
# <sha256> yerine read --json çıktısındaki güncel dosya özetini yazın.
python mem.py patch --cwd /dev/repos/order-service "projects/order-service/Order Service.md" --sha256 "<sha256>" --old "Sipariş ve stok mikroservisi" --new "Sipariş, stok ve iade mikroservisi" --session oturum-01

# Yeni iş ekleme, oturumdaki değişiklikleri inceleme ve geri alma önizlemesi
python mem.py finish --cwd /dev/repos/order-service --summary "Önbellek kararı kaydedildi" --add-thread "Yük testi yapılacak" --session oturum-01
python mem.py session-writes --cwd /dev/repos/order-service --session oturum-01
python mem.py session-undo --cwd /dev/repos/order-service --session oturum-01
# Sonraki oturumda tamamlanan işi tam metniyle veya t:<id> ile kapatın.
python mem.py finish --cwd /dev/repos/order-service --summary "Yük testi tamamlandı" --close-thread "Yük testi yapılacak" --session oturum-02

# Kaçan aramayı kaydetme, listeleme ve ayrı bir soru setiyle ölçme
python mem.py miss --cwd /dev/repos/order-service --query "depo hareketleri" --expected "projects/order-service/Order Service.md"
python mem.py miss --cwd /dev/repos/order-service --list
python mem.py eval --cwd /dev/repos/order-service --holdout holdout.json --strict

# Bakım ve isteğe bağlı denetimler
python mem.py audit --cwd /dev/repos/order-service
python mem.py compact --profile personal --project order-service --days 14 --dry-run
python mem.py sync --profile personal
python mem.py advisor status --profile personal

# Kurulumu, istemci bağlantısını ve eski kasa aktarımını önizleme (§4)
python mem.py setup --profile personal --dry-run
python mem.py connect claude --profile personal --with-skill --dry-run
python mem.py import-v3 /eski/kasa/yolu --profile personal --dry-run

# MCP istemcisinin stdio ile başlattığı sunucu
python mem.py mcp --profile personal --harness claude
```

Ölçüm örneği için aşağıdaki içeriği `holdout.json` olarak kaydedin. Beklenen yol kasaya göre yazılır. `eval` ayrı bir soru seti verilmezse yalnız kaydedilmiş kaçan aramaları değerlendirir.

```json
{"cases": [{"query": "Order Service genel bakış", "expected": "projects/order-service/Order Service.md"}]}
```

Tüm seçenekleri görmek için ilgili komuta `--help` ekleyin. `search --include-archived` arşivlenmiş notları, `--include-superseded` yerini daha yeni bir karara bırakmış notları aramaya katar. `decide --shared` ortak karar yazar. `rule --supersedes` veya `--remove` eski kuralı arşivler. `session-writes` oturum belirtilmezse son oturumları listeler. `session-undo` salt okunur bir plan döndürür (`applied: false`).

### CLI Çıkış Kodları (Exit Codes)

| Kod | Anlamı |
|---|---|
| `0` | İşlem başarılı |
| `1` | `doctor` bir `FAIL` bulgusu verdi. `eval --strict` ayrı soru setinde başarısız veya geçersiz vaka buldu ya da hiçbir geçerli vaka bulamadı. Ayrı set verilmediyse en az bir kayıtlı aramanın hedefi hâlâ ilk üç sonucun dışında. |
| `2` | Kullanım, doğrulama, yol güvenliği (`PathTraversalError`) veya kilit zaman aşımı hatası |
| `3` | DLP engeli (`DLPBlockedError` — `block` modunda hassas veri yakalandı) |
| `4` | Eşzamanlı değişiklik çakışması (`ConcurrencyConflictError` — `sha256` uyuşmazlığı) |
| `5` | Kayıtsız çalışma alanı (`unregistered_workspace`) |

---

## 8. Güvenlik Modeli ve Hassas Veri Kalkanı (DLP)

### 8.1. Otomatik Yakalanan Hassas Veri Kategorileri (`dlp.py`)
1. **`api_token`:** GitHub (`ghp_`, `gho_`, `github_pat_`), OpenAI/Anthropic (`sk-`), Google (`AIza`), AWS (`AKIA`, `ASIA`), HuggingFace (`hf_`), Slack (`xox...`), Stripe (`sk_live_`, `rk_live_`, `pk_live_`), npm (`npm_`), SendGrid (`SG.`), Discord token'ları, HashiCorp Vault (`hvs.`) ve Azure SAS imzaları.
2. **`private_key`:** Tam veya yarıda kesilmiş `-----BEGIN ... PRIVATE KEY-----` (`RSA`, `EC`, `OPENSSH`, `PGP`) blokları.
3. **`jwt_bearer`:** Standart 3 parçalı JWT ve 5 parçalı JWE (`eyJ...`) dizeleri, geçerli şemalı veya yüksek entropili `Authorization:` başlıkları (`Bearer`, `Basic`, `Token`, `ApiKey`, `Digest`, `OAuth` vb.), `Bearer ...`, `Cookie:` ve `Set-Cookie:` başlıkları.
4. **`connection_string`:** `postgres://`, `mysql://`, `mongodb+srv://`, `redis://`, `amqps://`, `sqlserver://` bağlantı URI'leri *(kimlik bilgisi ve gizli sorgu parametresi içermeyen yerel `localhost` / `127.0.0.1` / `[::1]` bağlantıları yanlış alarm vermemek için muaf tutulur)*, kimlik bilgili `https://[kullanici]:parola@...` adresleri ve sıra bağımsız ADO.NET `Server=...;Password=...` dizeleri.
5. **`generic_secret_assignment`:** `.env`, JSON, YAML veya JS/TS biçimindeki ayraçlı ve camelCase/birleşik atamalar (`TOKEN=...`, `API_TOKEN=...`, `GITHUB_TOKEN=...`, `api_key=...`, `accessToken: "..."`, `dbPassword=...`, `clientSecret: "..."`, `JWT_SECRET=...`) ve URL sorgu/fragment parametrelerindeki (`?token=...`, `&api_key=...`, `#access_token=...`) gizli değerler *(sayfalama/sayaç anahtarları `max_tokens`, `page_token`, `nextPageToken` vb. hariç)*.
6. **`pii_tr`:** Resmi 10. ve 11. hane algoritmasından geçen **T.C. Kimlik Numaraları** ve resmi **ISO 7064 Mod-97** kontrol hanesi doğrulamasından geçen **TR IBAN** numaraları.
7. **`custom_pattern` (`dlp-patterns.txt`):** Kasa kökündeki `dlp-patterns.txt` dosyasına eklediğiniz şirket içi alan adları, IP blokları veya özel token önekleri (ör. `regex:\bsirket_[A-Za-z0-9]{16,}`). Regex desenleri ReDoS saldırılarına karşı uzunluk (`<=200`) ve iç içe nicelik denetiminden geçirilir.

> **Dürüst Sınır:** Bilinen bir öneki olmayan **ve** başında `token=` / `secret=` gibi bir anahtar adı bulunmadan düz cümlenin içine çıplak yapıştırılmış özel rastgele dizeleri hiçbir desen tarayıcısı tek başına %100 bilemez. Özel iç anahtar biçimleriniz varsa `dlp-patterns.txt` içine tek satırlık önek eklemeniz önerilir.

### 8.2. AST ile Kilitlenmiş Güvenlik Değişmezleri (`tests/test_security_invariants.py`)
Her test koşusunda kaynak kodun soyut sözdizimi ağacı (AST) taranarak şu kurallar zorunlu tutulur:
- `src/mem/` altında `urllib`, `http`, `socket`, `ssl`, `subprocess`, `ctypes`, `winreg`, `pickle`, `base64`, `asyncio` ve üçüncü parti paketlerin import edilmesi **yasaktır**.
- `eval`, `exec`, `__import__`, `os.system`, `os.popen` çağrıları **yasaktır**.
- Windows karakter kodlaması (`cp1254`) hatalarını önlemek için metin modundaki her `open()`, `read_text()` ve `write_text()` çağrısında açık `encoding="utf-8"` parametresi zorunludur.
- `mcp_server.py` içinde protokol akışını bozabilecek `stdout` yönlü `print()` çağrısı yapılamaz.

---

## 9. Opsiyonel: Gemini Decisions Danışmanı (`personal` Profil)

`mem` varsayılan olarak **sıfır ağ** ile çalışır. Dilerseniz **yalnızca `work` olmayan ve `dlp_mode != block` olan** profillerde (ör. `personal`) Google Gemini Decisions API (`gemini-decision-1`) tabanlı izole yan paketi (`src/mem_advisor/`) etkinleştirebilirsiniz:

1. **Anlamsal Yeniden Sıralama (`search` & `bootstrap`):** Kelime örtüşmesi olmasa bile anlamca ilgili notları bulur (ör. *"önbellek ne zaman bayatlar"* sorgusu *"Redis TTL 300 saniye"* kararını yakalar). Ağ hatası veya zaman aşımında sessizce yerel FTS5 sonuçlarına döner (fail-open).
2. **Karar Danışmanı (`decide`):** Yeni karar taslağını yürürlükteki önceki ADR'lerle karşılaştırır; çelişki, tekrar veya henüz kesinleşmemiş ifade yakalarsa `advisor_warning` döndürür. Çağrı `VaultLock` **dışında** yapılır; diğer ajanları bloklamaz.

```bash
# Profilde açma / kapatma
python mem.py advisor enable --profile personal
python mem.py advisor disable --profile personal   # profil ayarını izleyen çalışan MCP sunucusunda anında kapanır (--advisor veya MEM_ADVISOR üst-yazması varsa bunlar kaldırılıp sunucu yeniden başlatılmalıdır)

# API anahtarını kabuk geçmişinde iz bırakmadan kaydetme (MEM_HOME/advisor.json içine 0600 izinle yazılır)
printf '%s' "$GEMINI_API_KEY" | python mem.py advisor set-key --stdin
python mem.py advisor set-key --from-env GEMINI_API_KEY
python mem.py advisor set-key --clear

# Durum kontrolü (anahtarın kendisi asla ekrana basılmaz)
python mem.py advisor status --profile personal
```

---

## 10. Kasa Yapısı, Obsidian Uyumu ve Bakım (`compact` & Git Yedeği)

### 10.1. Kasa Dizin Ağacı

```text
<vault_root>/
├── .mem-vault.json                # Kasa kimliği ve DLP modu
├── .obsidian/graph.json           # Hazır Obsidian renk grupları ve gürültü filtresi
├── projects.json                  # Beyaz listedeki projeler, repo kökleri ve etiketler
├── synonyms.json                  # (İsteğe bağlı) Çevrimdışı arama eşanlamlı grupları
├── dlp-patterns.txt               # Kullanıcıya/kuruma özel ek DLP desenleri
├── Core.md                        # Kullanıcı kimliği, çalışma biçimi ve kalıcı tercihler
├── Kurallar.md                    # Genel kurallar (isteğe bağlı {tags: ...} etiketli)
├── projects/
│   └── <slug>/
│       ├── <ProjeAdı>.md          # Proje genel bakışı ve otomatik ADR WikiLink merkezi
│       ├── Kurallar.md            # Projeye özel kurallar
│       ├── Acik-Konular.md        # Serbest notlar + ajan sahipli (- [ ]) açık konular
│       ├── Son-Oturum.md          # Son 3–5 oturumun devir kartları
│       ├── olcum/kacan-aramalar.jsonl  # Proje kapsamında kaydedilen kaçan aramalar
│       └── kararlar/              # YYYY-MM-DD-baslik.md (ADR kayıtları)
├── knowledge/                     # Projeler arası ortak bilgi ve shared ADR'ler
├── olcum/kacan-aramalar.jsonl      # Kasa kapsamında kaydedilen kaçan aramalar
├── receipts/                      # YYYY-MM/<hash>.md oturum makbuzları ve *-ozet.md özetleri
└── archive/                       # YYYY-MM.md aylık arşiv (eski kartlar, kapanan konular, eski kurallar)
```

### 10.2. Eski Makbuzları Sıkıştırma (`mem compact`)
Yoğun kullanımda yüzlerce küçük oturum makbuzu birikebilir. `mem compact`, belirli bir günden (varsayılan `14`) eski aktif ve güvenilir (`trusted`) makbuzları ay + proje bazında `receipts/YYYY-MM/<proje>-ozet.md` (projesiz kasa makbuzlarını `_vault-ozet.md`) dosyasında özetler ve orijinal makbuzları diskten silmeden `status: archived` yapar (böylece hiçbir `[[WikiLink]]` kırılmaz ama arama gürültüsü temizlenir):

```bash
python mem.py compact --profile personal --days 14 --dry-run
python mem.py compact --profile personal --days 14
```

### 10.3. Kasayı Özel (Private) Git Deposuyla Yedekleme
Kasanız düz metin Markdown dosyalarından oluştuğu için en sağlam yedekleme yöntemi kasa dizinini ayrı bir **Private (Özel)** Git deposuna bağlamaktır:

```bash
cd ~/MemVault/personal
git init -b main
git config core.autocrlf false
printf ".mem-tmp-*\n.obsidian/workspace*.json\n" > .gitignore
git add -A && git commit -m "chore(vault): initial snapshot"
# Yalnızca PRIVATE bir uzak depoya bağlayın:
gh repo create kullanici/mem-vault-private --private --source . --remote origin --push
```

> **Uyarı:** Kişisel/proje notlarınızı içeren kasa klasörünü asla herkese açık (`public`) bir Git deposuna göndermeyin; kurumsal `work` kasalarını kişisel bulut hesaplarına senkronize etmeyin.

---

## 11. Ortam Değişkenleri ve Veri Dizinleri

| Değişken / Dizin | Varsayılan Değer | Açıklama |
|---|---|---|
| `MEM_HOME` | Windows: `%LOCALAPPDATA%\mem-engine`<br>macOS/Linux: `~/.local/share/mem-engine` | Profil kayıtlarını ve danışman ayarlarını içerir. Profilin varsayılan durum dizini `state/<profil>/` altında `index.sqlite3`, `writer.lock`, 30 günlük `writelog.jsonl` ve `backups/` bulunur. |
| `MEM_PROFILE` | Kayıtlı varsayılan profil | `--profile` bayrağı verilmediğinde seçilecek profil adı. |
| `MEM_SESSION_ID` | *(tanımsız)* | CLI'da `decide`, `rule`, `patch` ve `finish` için oturum kimliği sağlar. Komutta verilen `--session` önceliklidir. Belirli bir oturumun yazım dökümü veya geri alma önizlemesi için `--session` değerini ayrıca verin. |
| `MEM_ADVISOR` | *(tanımsız)* | `gemini` veya `off` (`work` ve `dlp_mode=block` kasalarda güvenlik gereği yok sayılır). |
| `MEM_GEMINI_API_KEY` | *(tanımsız)* | Opsiyonel danışman için en yüksek öncelikli API anahtarı (`MEM_GEMINI_API_KEY` → `GEMINI_API_KEY` → `GOOGLE_API_KEY` → `MEM_HOME/advisor.json` sırasıyla aranır). |
| `MEM_ADVISOR_DEBUG` | `0` | `1` yapıldığında danışman ağ hatalarında gizli veri içermeyen tek satır `stderr` tanı mesajı yazar. |

---

## 12. Bilinen Sınırlar ve Sorun Giderme (SSS)

### Bilinen Mimari Sınırlar
- **Aynı `harness` Altında Eşzamanlı İki Pencere:** `Acik-Konular.md` sahipliği istemci türü (`claude`, `antigravity`, `codex`, `devin`) düzeyindedir. Farklı araçlar birbirinin maddesini asla ezmez; ancak **aynı projede, aynı anda iki ayrı `claude` penceresi** paralel çalışıp ikisi de `open_threads` gönderirse aynı `h:claude` sahipliğini paylaştıkları için son biten pencere diğerinin listesinde olmayan `h:claude` maddesini arşive kaldırabilir. Bunu önlemek için `open_threads` yerine `add_threads` + `close_threads` kullanın (CLI: `--add-thread`, `--close-thread`).
- **Oturum kimliği.** Makbuz, devir kartı ve yazım günlüğü aynı `session_tag` değerini kullanır. Araç adı tek önek olacak biçimde normalleştirilir ve kimliğin tamamı korunur. Örneğin aynı araç altında ilk 24 karakteri aynı, son ekleri farklı iki kimlik ayrı oturumlarda kalır.
- **`bootstrap` Bütçe Esnemesi:** Zorunlu kurallar kesilmediği ve `Açık konular` + `Son oturum` bölümlerine 1.200'er karakter taban pay korunduğu için zorunlu kurallar büyüdüğünde çıktı `budget_chars` değerini ~`2.400+` karakter aşabilir.

### Sık Karşılaşılan Sorunlar ve Çözümleri

- **`Could not find platform independent libraries` (Windows Python hatası):**
  `mem` kaynaklı değildir; sisteminizde bozuk bir `PYTHONHOME` veya `PYTHONPATH` ortam değişkeni tanımlıdır ya da proje klasörünüzün adı Python kurulum diziniyle çakışıyordur. Ortam değişkenlerinden `PYTHONHOME`'u temizleyin veya tam Python yorumlayıcı yolunu kullanın.
- **`connect` çalıştırdım ama ajan hâlâ `harness: mcp` olarak yazıyor (veya Claude Desktop ayarında `--harness` siliniyor):**
  1. Açık olan IDE veya CLI oturumu eski MCP alt sürecini bellekte tutuyordur; uygulamayı yeniden başlatın.
  2. **Claude Desktop özel durumu:** Claude Desktop çalışırken `claude_desktop_config.json` dosyasını bellekte tutar ve uygulamadan çıkarken bellekteki eski kopyayı diske yazarak dışarıdan yapılan değişiklikleri ezebilir *(Windows'ta pencereyi `X` ile kapatmak uygulamayı sistem tepsisine küçültür)*. Bu nedenle **önce** sağ alt sistem tepsisinden **Quit** seçerek Claude Desktop'ı tamamen kapatın, **sonra** `python mem.py connect claude-desktop --profile personal` komutunu çalıştırın ve uygulamayı ardından açın.
- **`doctor` çıktısında `[WARN] Bootstrap kural bütçesi` uyarısı alıyorum:**
  `Core.md`, `Kurallar.md` veya ilgili projenin `projects/<slug>/Kurallar.md` dosyası büyümüştür. Yalnızca belirli teknolojileri ilgilendiren genel kurallara `--tag` ekleyin ve eskiyen kuralları `memory_rule(..., supersedes=...)` veya `--remove` ile arşive taşıyın.
- **`ConcurrencyConflictError` (`sha256` uyuşmazlığı) hatası:**
  Siz notu okuduktan sonra başka bir ajan aynı dosyayı güncellemiştir. `memory_read` ile güncel içeriği ve yeni `sha256` değerini alıp `memory_patch` işlemini tekrarlayın.

---

## 13. Test Paketi ve Katkı

Birim testleri, çoklu iş parçacığı/süreç eşzamanlılık testleri, gerçek `stdio` alt süreç MCP yaşam döngüsü testleri ve AST güvenlik değişmezi testlerinin tamamı geçici dizin izolasyonunda (`tempfile`) çalışır; bilgisayarınızdaki gerçek kasalara veya istemci ayarlarına dokunmaz:

```bash
python -m unittest discover -s tests -v
```

Arama kalitesini tek başına denemek için `python -m unittest discover -s tests -p "test_eval_quality_suite.py" -v` çalıştırın. Sentetik kasa üzerinde beklenen not, yasak sonuç, kanarya ve boş cevap kontrollerini sınar. GitHub Actions tüm test paketini Ubuntu ve Windows üzerinde Python 3.11, 3.12 ve 3.13 ile çalıştırır.

---

## Lisans

Bu proje [MIT Lisansı](./LICENSE) altında lisanslanmıştır.
