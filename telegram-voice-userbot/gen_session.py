"""
Tek seferlik Telethon StringSession oluşturucu.

Bu scripti yalnızca kendi bilgisayarınızda (ofis ağı engeli olmayan bir bağlantıda)
bir kez çalıştırın ve üretilen TG_SESSION değerini Railway/Render ortam değişkenine ekleyin.
"""

from telethon.sessions import StringSession
from telethon.sync import TelegramClient

API_ID = 38597481
API_HASH = "0afc16958e2bbbe9ca0eae00fa198b05"


def main() -> None:
    print("=" * 64)
    print("Telethon StringSession Oluşturucu")
    print("Telefon numaranızı (+90...) ve Telegram'a gelen kodu girin.")
    print("=" * 64)

    with TelegramClient(StringSession(), API_ID, API_HASH) as client:
        session_string = client.session.save()

    print("\n" + "=" * 64)
    print("TG_SESSION değeriniz başarıyla oluşturuldu:\n")
    print(session_string)
    print("\n" + "=" * 64)
    print("GÜVENLİK UYARISI:")
    print("- Bu metin Telegram hesabınıza TAM ERİŞİM verir; KESİNLİKLE GİZLİ TUTUN.")
    print("- Hiçbir dosyaya kaydetmeyin, GitHub'a yüklemeyin ve kimseyle paylaşmayın.")
    print("- Yalnızca Railway veya Render panelindeki 'TG_SESSION' env alanına yapıştırın.")
    print("=" * 64)


if __name__ == "__main__":
    main()
