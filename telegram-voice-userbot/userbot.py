import array
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

import edge_tts
from telethon import TelegramClient, events
from telethon.errors import (
    ChatWriteForbiddenError,
    FloodWaitError,
    PeerIdInvalidError,
    RPCError,
    UserIsBlockedError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeAudio

API_ID = 38597481
API_HASH = "0afc16958e2bbbe9ca0eae00fa198b05"

# ElevenLabs Ayarları (Render Environment'tan okunur)
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "").strip()
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "").strip()
ELEVENLABS_MODEL_ID = os.getenv("ELEVENLABS_MODEL_ID", "eleven_v3").strip()

# İnsani dalgalanma ve doğallık ayarları (Render Env'den değiştirilebilir)
ELEVENLABS_SPEED = float(os.getenv("ELEVENLABS_SPEED", "0.94"))
ELEVENLABS_STABILITY = float(os.getenv("ELEVENLABS_STABILITY", "0.32"))
ELEVENLABS_STYLE = float(os.getenv("ELEVENLABS_STYLE", "0.35"))
ELEVENLABS_AUTO_TAGS = os.getenv("ELEVENLABS_AUTO_TAGS", "true").strip().lower() in ("1", "true", "yes", "on")

# Hızlı ve doğal Türkçe çeviri için Resmi Gemini API Ayarları
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

GEMINI_MODELS = list(dict.fromkeys([
    "gemini-3.5-flash-lite",
    GEMINI_MODEL,
    "gemini-3.8-flash",
]))

TTS_VOICE = os.getenv("TTS_VOICE", "tr-TR-EmelNeural")
TARGET_LANG = os.getenv("TARGET_LANG", "tr").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("voice-userbot")

_RECENT_TTS: dict[str, float] = {}
_RECENT_TTS_TTL = 60.0


def _is_tag_capable_model(model_id: str) -> bool:
    m = model_id.lower()
    return ("v3" in m) or ("v4" in m)


def _is_duplicate_tts(text: str) -> bool:
    now = time.monotonic()
    expired = [k for k, ts in _RECENT_TTS.items() if now - ts > _RECENT_TTS_TTL]
    for k in expired:
        _RECENT_TTS.pop(k, None)
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    if key in _RECENT_TTS:
        return True
    _RECENT_TTS[key] = now
    return False


def _naturalize_for_tts(text: str) -> str:
    """Metni ElevenLabs modeline göre doğal okuma ve doğru para birimi telaffuzuna hazırlar."""
    text = text.strip()
    replacements = {
        r"\bTL\b": "lira",
        r"\bvb\.\b": "vesaire",
        r"\bvs\.\b": "vesaire",
        r"\börn\.\b": "örneğin",
        r"\bdr\.\b": "doktor",
        r"\bdk\.\b": "dakika",
        r"\bsn\.\b": "saniye",
    }
    for pattern, repl in replacements.items():
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)

    # Fazla üç noktaları temizle
    text = re.sub(r"\.{3,}", ".", text)

    if _is_tag_capable_model(ELEVENLABS_MODEL_ID) and ELEVENLABS_AUTO_TAGS:
        # v3 / v4 modellerde köşeli parantez auto-tag'leri korunur
        text = re.sub(r"\s+", " ", text).strip()
        return text

    # v2 vb. modellerde köşeli parantez etiketleri sesli okunmasın diye temizle
    text = re.sub(r"\[[^\]]+\]", "", text)
    text = re.sub(r"\.\s+", '. <break time="0.45s" /> ', text)
    text = re.sub(r"\?\s+", '? <break time="0.5s" /> ', text)
    text = re.sub(r"!\s+", '! <break time="0.4s" /> ', text)
    return re.sub(r"\s+", " ", text).strip()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server() -> None:
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info("HTTP sağlık sunucusu 0.0.0.0:%s üzerinde dinlemede.", port)


def _check_environment() -> str:
    session_str = os.getenv("TG_SESSION", "").strip()
    if not session_str:
        logger.error("TG_SESSION ortam değişkeni tanımlı değil.")
        sys.exit(1)

    if shutil.which("ffmpeg") is None:
        logger.error("ffmpeg sistemde bulunamadı.")
        sys.exit(1)

    return session_str


def _is_convertible_media(message) -> bool:
    if not message or not message.media:
        return False

    if message.voice or message.audio or message.video or message.video_note:
        return True

    if message.file and message.file.mime_type:
        mime = message.file.mime_type.lower()
        if mime.startswith("audio/") or mime.startswith("video/"):
            return True

    return False


def _gemini_translate_sync(text: str) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError(
            "Render Environment'ta GEMINI_API_KEY tanımlı değil! "
            "Lütfen GEMINI_API_KEY ekleyin."
        )

    use_tags = _is_tag_capable_model(ELEVENLABS_MODEL_ID) and ELEVENLABS_AUTO_TAGS
    tag_instruction = (
        "- ElevenLabs v3/v4 ses efektleri için cümle içinde gerçekten doğal duran 1-2 yere "
        "ölçülü şekilde [short pause], [sighs], [softly] veya [chuckles] gibi İngilizce köşeli parantez etiketleri ekle. Abartma.\n"
        if use_tags
        else "- Köşeli parantez ([...]) etiketi ekleme; sadece normal noktalama kullan.\n"
    )

    prompt = (
        "Sen Telegram'da sesli mesaj gönderen, çok sıcakkanlı, güven veren ve doğal konuşan bir "
        "müşteri hizmetleri yetkilisisin. Aşağıdaki metni analiz et:\n"
        "- Kelime kelime çeviri YAPMA. Cümleyi istediğin gibi yeniden kurgula; yeter ki asıl "
        "anlatılmak istenen mesaj, bilgi veya rica birebir korunsun.\n"
        "- Üslubun kesinlikle 'siz'li bizli, saygılı ama soğuk/resmi olmayan; sanki karşındakiyle "
        "telefonda güler yüzlü, samimi ve yardımcı olmaya odaklı konuşuyormuşsun gibi sıcak ve doğal olsun.\n"
        "- Spiker gibi kusursuz okunmasın; bir insan telefonda konuşurken araya bazen doğal duraksamalar, "
        "'yani', 'şey', 'bakın', 'ee' gibi hafif ve abartısız geçişler ekleyebilirsin.\n"
        "- Robotik veya kitabi müşteri hizmetleri klişeleri (örn. 'Size yardımcı olmaktan memnuniyet duyarım') "
        "yerine günlük konuşmada gerçekten kullanılan akıcı ve sıcak ifadeler seç.\n"
        "- Para birimlerini asla 'tele' yazma; 'TL' geçiyorsa 'lira' olarak yaz (örn. 1000 TL -> bin lira).\n"
        f"{tag_instruction}"
        "- Sadece sesli okunacak nihai Türkçe metni döndür. Açıklama, tırnak işareti veya ön ek yazma.\n\n"
        f"Metin:\n{text}"
    )
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.45},
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }

    last_err = None
    for model in GEMINI_MODELS:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={GEMINI_API_KEY}"
        )
        for attempt in range(2):
            req = urllib.request.Request(
                url,
                data=payload,
                headers=headers,
                method="POST",
            )
            try:
                logger.info("Gemini çeviri deneniyor -> %s (deneme %d)", model, attempt + 1)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                result = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                if result:
                    logger.info("Gemini çeviri başarılı -> %s", model)
                    return result.strip('"').strip("'")
                last_err = f"Gemini ({model}) boş yanıt döndürdü."
                break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode("utf-8", errors="ignore")
                last_err = f"Gemini ({model}) {e.code}: {err_body[:200]}"
                logger.warning("Model başarısız (%s), tekrar deneniyor: %s", model, last_err)
                if e.code not in (429, 500, 502, 503, 504):
                    break
                time.sleep(0.5)
            except Exception as exc:
                last_err = f"Gemini ({model}) hatası: {exc}"
                logger.warning("Model başarısız (%s), tekrar deneniyor: %s", model, last_err)
                time.sleep(0.5)

    raise RuntimeError(f"Tüm Gemini modelleri başarısız: {last_err}")


async def translate_to_target(text: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _gemini_translate_sync, text)


def _elevenlabs_tts_sync(text: str, output_mp3: Path) -> Path:
    ready_text = _naturalize_for_tts(text)
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
    headers = {
        "xi-api-key": ELEVENLABS_API_KEY,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }
    payload = json.dumps({
        "text": ready_text,
        "model_id": ELEVENLABS_MODEL_ID,
        "voice_settings": {
            "stability": ELEVENLABS_STABILITY,
            "similarity_boost": 0.72,
            "style": ELEVENLABS_STYLE,
            "use_speaker_boost": False,  # Stüdyo/spiker netliğini kırar
            "speed": ELEVENLABS_SPEED,
        },
    }).encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            output_mp3.write_bytes(resp.read())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"ElevenLabs {e.code}: {err_body}")
    return output_mp3


async def text_to_mp3(text: str, output_mp3: Path) -> Path:
    if ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _elevenlabs_tts_sync, text, output_mp3)

    clean_text = re.sub(r"<break[^>]*/>|\[[^\]]+\]", "", _naturalize_for_tts(text))
    communicate = edge_tts.Communicate(clean_text, TTS_VOICE, rate="-6%")
    await communicate.save(str(output_mp3))
    return output_mp3


async def convert_to_ogg_opus(input_path: Path, output_path: Path) -> Path:
    # Stüdyo netliğini kırıp gerçek telefon/Telegram mikrofonu hissi veren filtre
    audio_filter = (
        "highpass=f=120,"
        "lowpass=f=6800,"
        "acompressor=threshold=-18dB:ratio=3:attack=15:release=120,"
        "volume=1.05"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-af",
        audio_filter,
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        "-vbr",
        "on",
        "-application",
        "voip",
        "-ar",
        "48000",
        "-ac",
        "1",
        str(output_path),
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()

    if process.returncode != 0:
        err_text = stderr.decode("utf-8", errors="ignore").strip().splitlines()
        last_line = err_text[-1] if err_text else "Bilinmeyen ffmpeg hatası"
        raise RuntimeError(f"Ses dönüştürme başarısız: {last_line}")

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("Dönüştürülen .ogg dosyası oluşturulamadı veya boş.")

    return output_path


async def _probe_duration(audio_path: Path) -> int:
    if shutil.which("ffprobe") is None:
        return 0

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(audio_path),
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    if process.returncode != 0:
        return 0

    try:
        seconds = float(stdout.decode("utf-8", errors="ignore").strip())
        return max(1, round(seconds))
    except ValueError:
        return 0


def _pack_5bit_waveform(bars: list[int]) -> bytes:
    bit_buffer = 0
    bit_count = 0
    out = bytearray()

    for value in bars:
        clamped = max(0, min(31, int(value)))
        bit_buffer |= clamped << bit_count
        bit_count += 5
        while bit_count >= 8:
            out.append(bit_buffer & 0xFF)
            bit_buffer >>= 8
            bit_count -= 8

    if bit_count > 0:
        out.append(bit_buffer & 0xFF)

    return bytes(out)


async def _build_waveform(audio_path: Path, num_bars: int = 100) -> Optional[bytes]:
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(audio_path),
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "-",
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    if process.returncode != 0 or len(stdout) < 2:
        return None

    usable_len = len(stdout) - (len(stdout) % 2)
    samples = array.array("h")
    samples.frombytes(stdout[:usable_len])
    if sys.byteorder != "little":
        samples.byteswap()

    total = len(samples)
    if total == 0:
        return None

    chunk_size = max(1, total // num_bars)
    amplitudes: list[float] = []
    for i in range(num_bars):
        start = i * chunk_size
        if start >= total:
            amplitudes.append(0.0)
            continue
        end = total if i == num_bars - 1 else min(total, start + chunk_size)
        chunk = samples[start:end]
        if not chunk:
            amplitudes.append(0.0)
            continue
        rms = math.sqrt(sum(s * s for s in chunk) / len(chunk))
        amplitudes.append(rms)

    peak = max(amplitudes) if amplitudes else 0.0
    if peak <= 0:
        return _pack_5bit_waveform([1] * num_bars)

    bars = [max(1, round((amp / peak) * 31)) if amp > 0 else 0 for amp in amplitudes]
    return _pack_5bit_waveform(bars)


async def _resolve_target(client: TelegramClient, raw_target: str):
    target = raw_target.strip()
    if target.lower() == "me":
        return "me"

    if target.lstrip("-").isdigit():
        return await client.get_input_entity(int(target))

    return await client.get_input_entity(target)


async def _report_error(event: events.NewMessage.Event, message: str) -> None:
    text = f"❌ {message}"
    try:
        await event.edit(text)
    except Exception:
        try:
            await event.respond(text)
        except Exception:
            logger.exception("Hata mesajı Telegram'a iletilemedi.")


async def main() -> None:
    start_health_server()
    session_str = _check_environment()

    try:
        session = StringSession(session_str)
    except ValueError:
        logger.error("TG_SESSION biçimi geçersiz.")
        sys.exit(1)

    client = TelegramClient(
        session,
        API_ID,
        API_HASH,
        auto_reconnect=True,
        connection_retries=20,
        retry_delay=3,
    )

    await client.connect()
    if not await client.is_user_authorized():
        logger.error("TG_SESSION geçersiz veya oturum süresi dolmuş.")
        await client.disconnect()
        sys.exit(1)

    me = await client.get_me()
    my_id = me.id
    username = f"@{me.username}" if getattr(me, "username", None) else str(me.id)

    # 1) KAYITLI MESAJLAR OTOMATİK ÇEVİRİ + SESLENDİRME
    @client.on(events.NewMessage())
    async def auto_tts_saved_messages(event: events.NewMessage.Event) -> None:
        if event.chat_id != my_id:
            return
        if event.voice:
            return

        metin = (event.raw_text or "").strip()
        if not metin or metin.startswith("/voice") or metin.startswith("❌"):
            return

        if _is_duplicate_tts(metin):
            logger.info("Yinelenen Kayıtlı Mesajlar metni atlandı.")
            return

        try:
            seslendirilecek_metin = await translate_to_target(metin)

            with tempfile.TemporaryDirectory(prefix="tg_tts_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                mp3_file = tmp_path / "tts.mp3"
                ogg_file = tmp_path / "voice.ogg"

                await text_to_mp3(seslendirilecek_metin, mp3_file)
                await convert_to_ogg_opus(mp3_file, ogg_file)

                duration = await _probe_duration(ogg_file)
                waveform = await _build_waveform(ogg_file)

                attributes = [
                    DocumentAttributeAudio(
                        duration=duration,
                        voice=True,
                        waveform=waveform,
                    )
                ]

                await client.send_file(
                    "me",
                    str(ogg_file),
                    voice_note=True,
                    attributes=attributes,
                )
                logger.info("Kayıtlı Mesajlar metni doğal Türkçe olarak seslendirildi.")
        except Exception as exc:
            logger.exception("Otomatik TTS hatası: %s", exc)
            await client.send_message("me", f"❌ Seslendirme hatası: {exc}")

    # 2) MANUEL /voice KOMUTU
    @client.on(events.NewMessage(outgoing=True, pattern=r"(?i)^/voice(?:\s+(.*))?$"))
    async def handle_voice_command(event: events.NewMessage.Event) -> None:
        raw_arg = (event.pattern_match.group(1) or "").strip()
        if not raw_arg:
            await _report_error(
                event,
                "Kullanım: Bir ses mesajına yanıt verip `/voice me` veya `/voice @hedef` yazın.",
            )
            return

        target_arg = raw_arg.split()[0]

        if not event.is_reply:
            await _report_error(
                event,
                "Lütfen dönüştürmek istediğiniz ses mesajına veya ses dosyasına yanıt verin.",
            )
            return

        replied = await event.get_reply_message()
        if not _is_convertible_media(replied):
            await _report_error(
                event,
                "Yanıtlanan mesajda dönüştürülebilir bir ses/medya dosyası bulunamadı.",
            )
            return

        try:
            await event.edit("⏳ Ses indiriliyor ve dönüştürülüyor...")
        except Exception:
            pass

        try:
            target_entity = await _resolve_target(client, target_arg)
        except (UsernameNotOccupiedError, UsernameInvalidError, PeerIdInvalidError, ValueError):
            await _report_error(event, f"Hedef bulunamadı veya geçersiz: `{target_arg}`")
            return
        except RPCError as exc:
            await _report_error(event, f"Hedefe erişilemedi: {exc.message}")
            return

        try:
            with tempfile.TemporaryDirectory(prefix="tg_voice_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                downloaded = await replied.download_media(file=str(tmp_path / "input"))
                if not downloaded:
                    await _report_error(event, "Ses dosyası indirilemedi.")
                    return

                input_file = Path(downloaded)
                output_file = tmp_path / "voice.ogg"

                await convert_to_ogg_opus(input_file, output_file)

                duration = await _probe_duration(output_file)
                waveform = await _build_waveform(output_file)

                attributes = [
                    DocumentAttributeAudio(
                        duration=duration,
                        voice=True,
                        waveform=waveform,
                    )
                ]

                await client.send_file(
                    target_entity,
                    str(output_file),
                    voice_note=True,
                    attributes=attributes,
                )

            try:
                await event.delete()
            except Exception as del_exc:
                logger.warning("Komut mesajı silinemedi: %s", del_exc)

            logger.info("Sesli mesaj başarıyla gönderildi -> %s", target_arg)

        except FloodWaitError as exc:
            await _report_error(event, f"Telegram hız sınırına takıldı. {exc.seconds} saniye sonra tekrar deneyin.")
        except ChatWriteForbiddenError:
            await _report_error(event, f"`{target_arg}` sohbetine yazma izniniz yok.")
        except UserIsBlockedError:
            await _report_error(event, f"`{target_arg}` kullanıcısı sizi engellemiş.")
        except RuntimeError as exc:
            await _report_error(event, str(exc))
        except Exception as exc:
            await _report_error(event, f"Beklenmeyen hata: {exc}")

    logger.info(
        "Userbot aktif! Hesap: %s | Mod: %s (speed=%.2f, stability=%.2f, style=%.2f, auto_tags=%s) | Gemini Modelleri: %s",
        username,
        f"ElevenLabs ({ELEVENLABS_MODEL_ID})" if (ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID) else TTS_VOICE,
        ELEVENLABS_SPEED,
        ELEVENLABS_STABILITY,
        ELEVENLABS_STYLE,
        ELEVENLABS_AUTO_TAGS,
        ", ".join(GEMINI_MODELS),
    )

    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Userbot kullanıcı tarafından durduruldu.")
