---
name: memory
description: İkinci Beyin (`mem`) hafızası — oturum başında bağlam yükle (memory_bootstrap), mimari kararları ADR olarak kaydet (memory_decide), kullanıcı düzeltmelerini kalıcı kural yap (memory_rule), anlamlı iş bitince makbuz ve devir kartı yaz (memory_finish). Bir "neden böyle yaptık?" sorusunda veya geçmiş karar/kural gerektiğinde memory_search ile ara; `mem` kurulumu veya güncellemesi istendiğinde de bu kılavuzu aç. Çalışma alanı hafıza beyaz listesinde değilse (status=unregistered_workspace) hafızayı hiç kullanma.
---

# Hafıza (`mem`) kullanım kılavuzu

`mem` MCP sunucusu bağlıysa (araçlar `memory_*` adıyla görünür; Devin Desktop'ta slash komutları `/mcp__mem__start`, `/mcp__mem__decide`, `/mcp__mem__wrapup`):

1. **Oturum başında** `memory_bootstrap` çağır. Etkin çalışma alanının yolunu `cwd` olarak ver ve dönen kuralları oturum boyunca uygula. Sonraki her `memory_*` çağrısında da aynı `cwd` değerini gönder.
   - Görevi `task_hint` ile belirt. `tags` proje kurallarını konuya göre süzer. `harness` araç ailesine ve istemciye özel kuralları seçer. `mode="map"` zorunlu kuralları, son devri ve notları bulmak için bir bilgi haritasını getirir.
   - `budget_chars` için proje ve kasa ayarı yoksa hedef 12000 karakterdir. Zorunlu kurallar tam döner. Açık konular ve son oturum için ayrıca 1200'er karakterlik taban payı korunduğundan çıktı hedefi aşabilir.
   - Yanıt `status: unregistered_workspace` ise bu repo beyaz listede değildir: **hafızaya hiçbir şey yazma, hafızadan bilgi aktarma.** Kullanıcı isterse `mem project add <slug> --root <repo>` ile kaydedebilir.
2. **Geçmişi sorgula.** Karar, kural ve gerekçe sorularında `memory_search` çağır. `cwd` ile birlikte metin (`query`), etiket listesi (`tags`) veya her ikisini ver. Örneğin `memory_search(cwd=..., tags=["python", "api"])` her iki etiketi taşıyan notları getirir. Gerekirse `limit`, `include_superseded` ve `include_archived` kullan.
   - Sonuçtaki `doc_id` ve `heading_path` ile `memory_read(cwd=..., path=..., heading=...)` çağır. Satır aralığı için `start_line` ve `end_line` kullan. Kısmi okumada da tam dosyanın `sha256` değeri döner. Proje kapsamında aylık arşivden yalnız o projenin bölümleri `heading` ile okunabilir.
   - Beklenen notu bulamazsan `memory_search_miss` ile `cwd`, `query`, beklenen kasa içi yol (`expected`) ve gerekirse kısa bir `note` gönder. CLI'da `miss --list` kayıtları gösterir. `eval` ilk üç sonuçtaki isabeti ölçer ve eşanlamlı adaylarını listeler.
3. **Karar verilince** `memory_decide` ile `cwd`, `title` ve `decision` gönder. İsteğe bağlı alanlar `context`, `alternatives`, `rationale`, `supersedes`, `sources`, `tags`, `shared`, `force`, `session_id` ve `harness`.
   - Projeler arası ortak kararlar için `shared=true` ver (`knowledge/kararlar/` altına yazar).
   - Yanıt `duplicate_warning` veya `advisor_warning` dönerse mevcut kararı ve uyarıyı kullanıcıya göster; eski kararın yerine geçiyorsa `supersedes` ver, kullanıcı açıkça onaylarsa `force=true` kullan, aksi halde yazma.
4. **Düzeltme alınca** `memory_rule` ile `cwd` ve tek satırlık `rule` gönder. Gerekçeyi `reason` ile belirt. `scope` için `global` veya proje kimliğini kullanabilirsin. Değiştirilen kuralı `supersedes` ile belirt, kaldırılacak kural için `remove=true` ver. Eski metin arşivlenir. Araç ailesi için `tags=["harness-claude"]`, yalnız Claude Desktop için `tags=["harness-claude-desktop"]` kullan. Yazımı `session_id` ve gerekirse `harness` ile oturuma bağla.
5. **Anlamlı bir iş bitince** `memory_finish` ile `cwd`, kısa bir `summary` ve varsa kaynakları (`refs`) gönder. Her istemciyi `mem connect <harness>` ile kendi kimliğine bağla. Sunucu `--harness` olmadan başlatıldıysa çağrıda `harness` ver. Aksi durumda `mcp` varsayılanını kullanan istemciler açık konuların sahipliğini paylaşır.
   - Aynı oturumun `memory_decide`, `memory_rule`, `memory_patch` ve `memory_finish` çağrılarına aynı kararlı `session_id` değerini ver. Tekrarlanan araç önekleri temizlenir ve normalleştirilmiş kimliğin tamamı korunur. Makbuz, devir kartı ve yazım günlüğünde aynı kimliği bulursun.
   - Açılan işi `add_threads` ile ekle. Aynı metin zaten açıksa ikinci kez eklenmez. Yeni maddelerin kimlikleri `added_threads` alanında döner. Örneğin yanıtta `a1b2c3` varsa iş bitince `close_threads=["t:a1b2c3"]` veya maddenin tam metnini gönder. Paralel pencerelerde bu iki alanı kullan. `add_threads` ile birlikte `open_threads` veya `threads_mode='replace'` verilemez.
   - `threads_mode='merge'` (varsayılan) modunda `open_threads` yalnızca kendi aracının (`harness`) açık konularını günceller ve diğer ajanların açtığı maddeleri korur. `threads_mode='replace'` modunda ise `open_threads` listesi açıkça verildiğinde tüm açık konular (sahibine bakılmaksızın) yenisiyle değiştirilir ve listede olmayan tüm eski maddeler arşive kaldırılır. Başka bir ajanın tamamladığı maddeyi kapatmak için `close_threads` içine madde kimliğini (`t:<id>`) veya tam metnini ver.
6. **Notu düzenlerken** `memory_patch` çağrısında `cwd`, `path`, `expected_sha256` ve `edits=[{"old": "...", "new": "..."}]` ver. Her `old` metni dosyada tam bir kez geçmeli. `ConcurrencyConflictError` alırsan notu yeniden oku. Yazımı aynı `session_id` ve gerekirse `harness` ile ilişkilendir.
   - Bir oturumda hangi notların değiştiği sorulduğunda `memory_session_writes(cwd=..., session_id=...)` çağır. Oturum kimliği verilmezse son oturumları listeler. Geri alma etkisini görmek için `memory_session_undo(cwd=..., session_id=...)` çağır. İkisi de kasa dışındaki 30 günlük yazım günlüğünü okur. Geri alma önizlemesi adayları, yedek durumunu ve çakışmaları bildirir (`applied: false`).
7. **Hafıza doğruluk denetimi.** Kullanıcı istediğinde `memory_audit(cwd=...)` çağır. Kırık bağlantıları, aynı iş veya PR için daha sonraki tamamlanma kanıtı bulunan açık konuları (`eskimiş adayı`) ve kanıtı yetersiz olanları (`doğrulanamadı`) raporlar. Raporu kullanıcıya göster. Yalnız onaylanan düzeltmeleri `memory_patch` veya `memory_finish(close_threads=...)` ile uygula. Denetim raporunu hafızaya kaydetme.

## Yasaklar

- Parola, token, API anahtarı, bağlantı dizesi, TCKN/IBAN gibi kişisel veri yazma. DLP kalkanı `work` profilinde isteği **reddeder** (`DLPBlockedError`), `personal` profilinde maskeler (`[REDACTED:...]`). Reddedilince hassas kısmı çıkarıp tekrar dene; kalkanı atlatmaya çalışma.
- Başka projenin notunu okuma/yazma; kasa dışına çıkan yol verme.
- Çalışma alanı git reposuna hafıza dosyası yazma.

## CLI karşılıkları ve Kurulum / Güncelleme

Komutları `python mem.py` ile çalıştır. Tam örnekler repo README'sinin §7 bölümünde yer alır.

- Kurulum ve kapsam için `setup`, `init`, `profiles`, `project`, `connect` ve `mcp`.
- Bağlam ve arama için `bootstrap`, `search`, `read`, `miss` ve `eval`. Ayrı bir soru setiyle kalite kontrolü için `eval --cwd <repo> --holdout holdout.json --strict` kullan.
- Oturum çalışması için `decide`, `rule`, `patch` ve `finish`. Ortak kimliği `--session` ile veya `MEM_SESSION_ID` üzerinden ver.
- İnceleme ve bakım için `session-writes`, `session-undo`, `audit`, `doctor`, `sync`, `compact`, `import-v3` ve `advisor`. `compact --days 14 --dry-run` sıkıştırılacak eski makbuzları önizler.

**Kurulum veya güncelleme istendiğinde** istemcinin MCP ayarındaki `mem.py` yolundan mevcut Memory deposunu bul. O depodaki README §4.0 adımlarını uygula. Güncellemede temiz `main` dalını doğrula, ardından aynı profille sırayla `git pull --ff-only origin main`, `python mem.py setup` ve `python mem.py doctor` çalıştır. Açık bir istemcide yeni araçlar görünmüyorsa o istemcinin MCP bağlantısını yeniden başlat.
