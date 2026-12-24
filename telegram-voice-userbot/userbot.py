import array
import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import threading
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

# Türkçe doğal ses seçeneği (Erkek: tr-TR-AhmetNeural | Kadın: tr-TR-EmelNeural)
TTS_VOICE = os.getenv("TTS_VOICE", "tr-TR-AhmetNeural")

# Ses istendiğini anlayacak anahtar kelimeler
SES_ISTEK_REGEX = re.compile(
    r"(sesli\s*çeviri|ses\s*kaydı|ses\s*dosyası|sesli\s*at|sesli\s*anlat|sesle\s*anlat)",
    re.IGNORECASE,
)

# Sohbet bazlı son metin hafızası
son_metin: dict[int, str] = {}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("voice-userbot")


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
    """Başlangıçta gerekli ortam değişkenini ve ffmpeg kurulumunu doğrular."""
    session_str = os.getenv("TG_SESSION", "").strip()
    if not session_str:
        logger.error(
            "TG_SESSION ortam değişkeni tanımlı değil. "
            "Önce yerel makinede 'python gen_session.py' çalıştırıp "
            "çıktıyı Railway/Render ortam değişkenlerine TG_SESSION olarak ekleyin."
        )
        sys.exit(1)

    if shutil.which("ffmpeg") is None:
        logger.error("ffmpeg sistemde bulunamadı. Lütfen ffmpeg kurulu ortam kullanın.")
        sys.exit(1)

    return session_str


def _is_convertible_media(message) -> bool:
    """Yanıtlanan mesajın sese dönüştürülebilir bir medya içerip içermediğini kontrol eder."""
    if not message or not message.media:
        return False

    if message.voice or message.audio or message.video or message.video_note:
        return True

    if message.file and message.file.mime_type:
        mime = message.file.mime_type.lower()
        if mime.startswith("audio/") or mime.startswith("video/"):
            return True

    return False


async def text_to_mp3(text: str, output_mp3: Path) -> Path:
    """Metni edge-tts ile doğal Türkçe MP3 ses dosyasına dönüştürür."""
    communicate = edge_tts.Communicate(text, TTS_VOICE)
    await communicate.save(str(output_mp3))
    return output_mp3


async def convert_to_ogg_opus(input_path: Path, output_path: Path) -> Path:
    """
    Gelen ses/medya dosyasını ffmpeg ile Telegram sesli mesaj formatına
    (.ogg / libopus, 48k, VBR açık, VoIP uygulaması) dönüştürür.
    """
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vn",
        "-c:a",
        "libopus",
        "-b:a",
        "48k",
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
    """ffprobe ile ses süresini tam saniye olarak döndürür."""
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
    """Telegram'ın beklediği 5-bit paketlenmiş dalga formu bayt dizisini üretir."""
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
    """ffmpeg ile sesin genlik verisinden Telegram uyumlu dalga formu üretir."""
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
    """Hedef parametresini ('me', '@kullanici' veya sayısal ID) Telegram varlığına çevirir."""
    target = raw_target.strip()
    if target.lower() == "me":
        return "me"

    if target.lstrip("-").isdigit():
        return await client.get_input_entity(int(target))

    return await client.get_input_entity(target)


async def _report_error(event: events.NewMessage.Event, message: str) -> None:
    """Komut mesajını hata bilgisiyle günceller; düzenlenemezse yanıt gönderir."""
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
        logger.error(
            "TG_SESSION biçimi geçersiz. Lütfen gen_session.py çıktısını eksiksiz kopyalayın."
        )
        sys.exit(1)

    client = TelegramClient(
        session,
        API_ID,
        API_HASH,
        auto_reconnect=True,
        connection_retries=20,
        retry_delay=3,
    )

    # 1) OTOMATİK SESLENDİRME (Hem gelen mesajlar hem senin Kayıtlı Mesajlar'a ilettiklerin için)
    # "sesli çeviri / ses kaydı / ses dosyası" geçtiğinde bir önceki metni seslendirip
    # her zaman kendi balonunda Kayıtlı Mesajlar ("me") kutuna gönderir.
    @client.on(events.NewMessage())
    async def auto_tts_on_request(event: events.NewMessage.Event) -> None:
        if event.is_channel and not event.is_group:
            return
        metin = (event.raw_text or "").strip()
        if not metin or metin.startswith("/voice"):
            return

        if SES_ISTEK_REGEX.search(metin):
            onceki_metin = son_metin.get(event.chat_id)
            if not onceki_metin:
                return

            try:
                with tempfile.TemporaryDirectory(prefix="tg_tts_") as tmp_dir:
                    tmp_path = Path(tmp_dir)
                    mp3_file = tmp_path / "tts.mp3"
                    ogg_file = tmp_path / "voice.ogg"

                    await text_to_mp3(onceki_metin, mp3_file)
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
                    logger.info("Otomatik sesli mesaj Kayıtlı Mesajlar'a gönderildi.")
            except Exception as exc:
                logger.exception("Otomatik TTS hatası: %s", exc)
        else:
            son_metin[event.chat_id] = metin

    # 2) MANUEL /voice KOMUTU: Yanıtlanan ses/medya dosyasını iletildi etiketi olmadan gönderir.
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
            await _report_error(
                event,
                f"Hedef bulunamadı veya geçersiz: `{target_arg}`",
            )
            return
        except RPCError as exc:
            logger.exception("Hedef çözümlenirken RPC hatası oluştu.")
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
            logger.warning("Telegram FloodWait: %s saniye", exc.seconds)
            await _report_error(
                event,
                f"Telegram hız sınırına takıldı. {exc.seconds} saniye sonra tekrar deneyin.",
            )
        except ChatWriteForbiddenError:
            await _report_error(event, f"`{target_arg}` sohbetine yazma izniniz yok.")
        except UserIsBlockedError:
            await _report_error(event, f"`{target_arg}` kullanıcısı sizi engellemiş veya siz engellemişsiniz.")
        except RuntimeError as exc:
            logger.error("Dönüştürme hatası: %s", exc)
            await _report_error(event, str(exc))
        except Exception as exc:
            logger.exception("Beklenmeyen hata oluştu.")
            await _report_error(event, f"Beklenmeyen hata: {exc}")

    await client.connect()
    if not await client.is_user_authorized():
        logger.error(
            "TG_SESSION geçersiz veya oturum süresi dolmuş. "
            "Lütfen gen_session.py ile yeni bir StringSession üretin."
        )
        await client.disconnect()
        sys.exit(1)

    me = await client.get_me()
    username = f"@{me.username}" if getattr(me, "username", None) else str(me.id)
    logger.info("Userbot aktif! Hesap: %s | Komutlar: /voice me, /voice @hedef", username)

    try:
        await client.run_until_disconnected()
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Userbot kullanıcı tarafından durduruldu.")
