import html
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
import telebot
from telebot import types
from yt_dlp import YoutubeDL

TOKEN = os.environ["BOT_TOKEN"]
bot = telebot.TeleBot(TOKEN, parse_mode=None)

MAX_BYTES = 49 * 1024 * 1024
DL_SEMAPHORE = threading.Semaphore(1)
URL_CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_TTL = 1800

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

HELP_TEXT = (
    "Отправь ссылку, чтобы скачать:\n"
    "Видео: TikTok, YouTube\n"
    "Музыка: YouTube, SoundCloud, Spotify (трек)\n\n"
    "Для YouTube бот спросит формат: видео или аудио.\n"
    "Ограничение Telegram: до 50 МБ."
)


def cleanup_cache():
    now = time.time()
    with CACHE_LOCK:
        expired = [k for k, v in URL_CACHE.items() if now - v[1] > CACHE_TTL]
        for k in expired:
            URL_CACHE.pop(k, None)


def store_url(url: str) -> str:
    cleanup_cache()
    key = f"{int(time.time() * 1000) % 100000000:x}"
    with CACHE_LOCK:
        URL_CACHE[key] = (url, time.time())
    return key


def get_url(key: str):
    with CACHE_LOCK:
        item = URL_CACHE.get(key)
        return item[0] if item else None


def detect_platform(url: str):
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    if host in ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com") or host.endswith(".tiktok.com"):
        return "tiktok"
    if host in ("youtube.com", "youtu.be", "music.youtube.com") or host.endswith(".youtube.com"):
        if "music.youtube.com" in host:
            return "ytmusic"
        return "youtube"
    if host in ("soundcloud.com", "on.soundcloud.com") or host.endswith(".soundcloud.com"):
        return "soundcloud"
    if host == "open.spotify.com" or host == "spotify.link":
        return "spotify"
    return None


def resolve_spotify_query(url: str) -> str:
    # Follow redirects (e.g. spotify.link)
    resp = requests.get(
        url,
        timeout=15,
        allow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    final_url = resp.url
    if "/playlist/" in final_url or "/album/" in final_url or "/artist/" in final_url:
        raise ValueError("Поддерживаются только отдельные треки Spotify.")

    # Try oEmbed first
    try:
        oe = requests.get(
            "https://open.spotify.com/oembed",
            params={"url": final_url},
            timeout=10,
        )
        if oe.ok:
            title = oe.json().get("title", "").strip()
            if title:
                # Try og:description for artist name
                page_text = resp.text
                m_desc = re.search(
                    r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
                    page_text,
                    re.IGNORECASE,
                )
                if m_desc:
                    desc = html.unescape(m_desc.group(1))
                    artist = desc.split("·")[0].strip()
                    if artist and artist.lower() not in title.lower():
                        return f"{artist} - {title}"
                return title
    except Exception:
        pass

    # Fallback: og:title and og:description
    m_title = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        resp.text,
        re.IGNORECASE,
    )
    if m_title:
        title = html.unescape(m_title.group(1)).strip()
        m_desc = re.search(
            r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
            resp.text,
            re.IGNORECASE,
        )
        if m_desc:
            desc = html.unescape(m_desc.group(1))
            artist = desc.split("·")[0].strip()
            if artist and artist.lower() not in title.lower():
                return f"{artist} - {title}"
        return title

    raise ValueError("Не удалось получить название трека из Spotify.")


def find_downloaded_file(tmpdir: str, preferred_exts=None):
    files = [p for p in Path(tmpdir).iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        return None
    if preferred_exts:
        for ext in preferred_exts:
            for f in files:
                if f.suffix.lower() == ext:
                    return f
    return max(files, key=lambda p: p.stat().st_size)


def download_and_send_video(chat_id: int, status_id: int, url: str, platform: str):
    tmpdir = tempfile.mkdtemp(prefix="tgdl_v_")
    try:
        outtmpl = os.path.join(tmpdir, "%(title).60s.%(ext)s")
        if platform == "tiktok":
            fmt = "best[ext=mp4]/best"
        else:
            fmt = (
                "bestvideo[ext=mp4][vcodec^=avc1][height<=720]+bestaudio[ext=m4a]"
                "/best[ext=mp4][height<=720]"
                "/bestvideo[height<=720]+bestaudio"
                "/best[height<=720]/best"
            )
        ydl_opts = {
            "outtmpl": outtmpl,
            "format": fmt,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "retries": 2,
            "max_filesize": MAX_BYTES,
        }
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        fpath = find_downloaded_file(tmpdir, (".mp4", ".mkv", ".webm"))
        if not fpath:
            bot.edit_message_text("Не удалось скачать видео.", chat_id, status_id)
            return

        size = fpath.stat().st_size
        if size > MAX_BYTES:
            bot.edit_message_text("Файл больше 50 МБ, Telegram не позволит отправить его ботом.", chat_id, status_id)
            return

        title = (info.get("title") or "").strip()[:200]
        duration = info.get("duration")
        width = info.get("width")
        height = info.get("height")

        bot.send_chat_action(chat_id, "upload_video")
        with open(fpath, "rb") as f:
            bot.send_video(
                chat_id,
                f,
                caption=title or None,
                duration=int(duration) if duration else None,
                width=int(width) if width else None,
                height=int(height) if height else None,
                supports_streaming=True,
                timeout=180,
            )
        try:
            bot.delete_message(chat_id, status_id)
        except Exception:
            pass
    except Exception as e:
        msg = str(e)
        if "File is larger than max-filesize" in msg:
            text = "Файл больше 50 МБ, Telegram не позволит отправить его ботом."
        else:
            text = f"Ошибка при скачивании видео: {msg[:180]}"
        try:
            bot.edit_message_text(text, chat_id, status_id)
        except Exception:
            bot.send_message(chat_id, text)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_audio(chat_id: int, status_id: int, target: str, is_search: bool = False):
    tmpdir = tempfile.mkdtemp(prefix="tgdl_a_")
    try:
        outtmpl = os.path.join(tmpdir, "%(title).60s.%(ext)s")
        ydl_opts = {
            "outtmpl": outtmpl,
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 30,
            "retries": 2,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        query = f"ytsearch1:{target}" if is_search else target
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(query, download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

        fpath = find_downloaded_file(tmpdir, (".mp3", ".m4a", ".opus", ".ogg", ".webm"))
        if not fpath:
            bot.edit_message_text("Не удалось скачать аудио.", chat_id, status_id)
            return

        size = fpath.stat().st_size
        if size > MAX_BYTES:
            bot.edit_message_text("Аудио больше 50 МБ, Telegram не позволит отправить его ботом.", chat_id, status_id)
            return

        title = (info.get("track") or info.get("title") or "").strip()[:100]
        performer = (info.get("artist") or info.get("uploader") or "").strip()[:100]
        duration = info.get("duration")

        bot.send_chat_action(chat_id, "upload_audio")
        with open(fpath, "rb") as f:
            bot.send_audio(
                chat_id,
                f,
                title=title or None,
                performer=performer or None,
                duration=int(duration) if duration else None,
                timeout=180,
            )
        try:
            bot.delete_message(chat_id, status_id)
        except Exception:
            pass
    except Exception as e:
        text = f"Ошибка при скачивании аудио: {str(e)[:180]}"
        try:
            bot.edit_message_text(text, chat_id, status_id)
        except Exception:
            bot.send_message(chat_id, text)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def run_task(chat_id: int, status_id: int, fn, *args):
    def worker():
        acquired = DL_SEMAPHORE.acquire(blocking=False)
        if not acquired:
            try:
                bot.edit_message_text("Очередь занята, жду завершения предыдущей загрузки...", chat_id, status_id)
            except Exception:
                pass
            DL_SEMAPHORE.acquire()
            try:
                bot.edit_message_text("Скачиваю...", chat_id, status_id)
            except Exception:
                pass
        try:
            fn(chat_id, status_id, *args)
        finally:
            DL_SEMAPHORE.release()

    threading.Thread(target=worker, daemon=True).start()


def handle_spotify(chat_id: int, status_id: int, url: str):
    try:
        query = resolve_spotify_query(url)
    except Exception as e:
        try:
            bot.edit_message_text(f"Spotify: {str(e)[:180]}", chat_id, status_id)
        except Exception:
            pass
        return
    try:
        bot.edit_message_text(f"Ищу и скачиваю: {query}", chat_id, status_id)
    except Exception:
        pass
    download_and_send_audio(chat_id, status_id, query, is_search=True)


@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    bot.reply_to(m, HELP_TEXT)


@bot.message_handler(commands=["audio"])
def cmd_audio(m):
    match = URL_RE.search(m.text or "")
    if not match:
        bot.reply_to(m, "Использование: /audio ссылка")
        return
    url = match.group(0)
    platform = detect_platform(url)
    if not platform:
        bot.reply_to(m, "Эта ссылка не поддерживается.")
        return
    status = bot.reply_to(m, "Скачиваю аудио...")
    if platform == "spotify":
        run_task(m.chat.id, status.message_id, handle_spotify, url)
    else:
        run_task(m.chat.id, status.message_id, download_and_send_audio, url, False)


@bot.callback_query_handler(func=lambda c: c.data and (c.data.startswith("v:") or c.data.startswith("a:")))
def on_choice(c):
    mode, key = c.data.split(":", 1)
    url = get_url(key)
    if not url:
        bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
        return
    bot.answer_callback_query(c.id)
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    if mode == "v":
        bot.edit_message_text("Скачиваю видео...", chat_id, msg_id)
        run_task(chat_id, msg_id, download_and_send_video, url, "youtube")
    else:
        bot.edit_message_text("Скачиваю аудио...", chat_id, msg_id)
        run_task(chat_id, msg_id, download_and_send_audio, url, False)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    match = URL_RE.search(m.text or "")
    if not match:
        bot.reply_to(m, "Отправь ссылку на TikTok, YouTube, SoundCloud или Spotify.")
        return

    url = match.group(0)
    platform = detect_platform(url)
    if not platform:
        bot.reply_to(m, "Поддерживаются только TikTok, YouTube, SoundCloud и Spotify.")
        return

    if platform == "tiktok":
        status = bot.reply_to(m, "Скачиваю видео...")
        run_task(m.chat.id, status.message_id, download_and_send_video, url, "tiktok")
    elif platform == "youtube":
        key = store_url(url)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Видео", callback_data=f"v:{key}"),
            types.InlineKeyboardButton("Аудио", callback_data=f"a:{key}"),
        )
        bot.reply_to(m, "Выбери формат:", reply_markup=kb)
    elif platform in ("ytmusic", "soundcloud"):
        status = bot.reply_to(m, "Скачиваю аудио...")
        run_task(m.chat.id, status.message_id, download_and_send_audio, url, False)
    elif platform == "spotify":
        status = bot.reply_to(m, "Получаю данные трека...")
        run_task(m.chat.id, status.message_id, handle_spotify, url)


if __name__ == "__main__":
    print("media bot started", flush=True)
    bot.infinity_polling(skip_pending=True)
