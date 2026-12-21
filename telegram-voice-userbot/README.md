# Telegram Voice Userbot (7/24 Bulut)

Telegram'da gelen veya elinizde bulunan ses kayıtlarını/dosyalarını, **"İletildi" (Forwarded) etiketi olmadan**, birebir **kendi kullanıcı balonunuzda** dalga formlu sesli mesaj (`voice_note=True`) olarak gönderen Telethon userbot projesi.

Docker tabanlıdır; ofis ağı kısıtlamalarına (`WinError 121`) takılmadan Railway veya Render üzerinde 7/24 çalışır.

## Dosya Yapısı

- `Dockerfile` — `python:3.12-slim` + `ffmpeg` tabanlı konteyner tanımı
- `requirements.txt` — Python bağımlılığı (`telethon`)
- `userbot.py` — `/voice` komutunu dinleyen, `ffmpeg` (`libopus`, `48k`, `vbr on`, `application voip`) ile `.ogg` dönüştürüp dalga formlu sesli mesaj gönderen ana bot
- `gen_session.py` — Tek seferlik `TG_SESSION` üretmek için yerel yardımcı script

---

## 1. Tek Seferlik `TG_SESSION` Oluşturma

> **Not:** Bu adımı ofis ağı yerine Telegram'a doğrudan erişebilen bir bağlantıda (ev interneti / telefon hotspot) yapın.

```bash
pip install -r requirements.txt
python gen_session.py
```

1. Telefon numaranızı uluslararası formatta (`+905xxxxxxxxx`) girin.
2. Telegram uygulamasına gelen doğrulama kodunu (ve varsa 2FA şifrenizi) girin.
3. Ekrana basılan uzun `TG_SESSION` metnini kopyalayın.

> **Güvenlik Uyarısı:** `TG_SESSION` değeri hesabınıza tam erişim sağlar. Hiçbir dosyaya yazmayın, GitHub'a yüklemeyin ve kimseyle paylaşmayın.

---

## 2. Projeyi GitHub'a Yükleme

GitHub'da yeni (tercihen **Private**) bir repo oluşturun ve proje klasöründe şu komutları çalıştırın:

```bash
git init
git add Dockerfile requirements.txt userbot.py gen_session.py README.md .gitignore .dockerignore
git commit -m "Initial Telegram voice userbot"
git branch -M main
git remote add origin https://github.com/KULLANICI_ADINIZ/REPO_ADINIZ.git
git push -u origin main
```

---

## 3. Buluta Deploy (Railway veya Render)

### Seçenek A: Railway (Önerilen)

1. [Railway](https://railway.app) üzerinden **New Project → Deploy from GitHub repo** seçin ve reponuzu bağlayın.
2. Railway, dizindeki `Dockerfile` dosyasını otomatik algılar.
3. Proje ayarlarında **Variables** sekmesine girin ve şu değişkeni ekleyin:
   - **Key:** `TG_SESSION`
   - **Value:** `gen_session.py` çıktısı
4. Deploy tamamlandığında **Logs** ekranında `Userbot aktif!` satırını görüyorsanız bot hazırdır.

### Seçenek B: Render

1. [Render](https://render.com) panelinde **New → Background Worker** seçin (Web Service değil, port dinlemediği için Worker olmalıdır).
2. GitHub reponuzu bağlayın; **Runtime / Language** olarak **Docker** seçin.
3. **Environment** sekmesinde şu değişkeni ekleyin:
   - **Key:** `TG_SESSION`
   - **Value:** `gen_session.py` çıktısı
4. **Create Background Worker** ile başlatın ve loglarda `Userbot aktif!` mesajını doğrulayın.

---

## 4. iOS Telegram'dan Kullanım

1. iOS Telegram'da dönüştürmek istediğiniz herhangi bir **ses mesajını** veya **ses dosyasını** (MP3, M4A, WAV, OGG vb.) açın (örneğin **Kayıtlı Mesajlar / Saved Messages** içinde veya herhangi bir sohbette).
2. Mesajın üzerine basılı tutup **Yanıtla (Reply)** seçeneğine dokunun.
3. Yanıt olarak şu komutlardan birini gönderin:
   - `/voice me` — Sesi kendi **Kayıtlı Mesajlar** sohbetinize sesli mesaj olarak gönderir.
   - `/voice @hedef` — Sesi doğrudan `@hedef` kullanıcısına/sohbetine **iletildi etiketi olmadan**, kendi ses balonunuzla gönderir.
4. İşlem tamamlandığında yazdığınız `/voice ...` komut mesajı otomatik silinir. Bir hata oluşursa bot sessiz kalmaz ve komut mesajında kısa hata açıklaması gösterir.
