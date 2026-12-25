import html
import inspect
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
import telebot
from telebot import types
from yt_dlp import YoutubeDL

TOKEN = os.environ["BOT_TOKEN"]
bot = telebot.TeleBot(TOKEN, parse_mode=None)

# Detect whether this version of pyTelegramBotAPI expects `thumbnail` or `thumb`
_SEND_AUDIO_PARAMS = inspect.signature(bot.send_audio).parameters
THUMB_PARAM = "thumbnail" if "thumbnail" in _SEND_AUDIO_PARAMS else "thumb"

MAX_BYTES = 49 * 1024 * 1024
MAX_THUMB_BYTES = 200 * 1024
MAX_PLAYLIST_ITEMS = 50
PROGRESS_INTERVAL = 2.5

DL_SEMAPHORE = threading.Semaphore(1)

# In-memory cache for inline button callbacks
ACTION_CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_TTL = 1800

# Persistent SQLite cache for Telegram file_id
CACHE_DB_PATH = Path(__file__).with_name("cache.db")
DB_LOCK = threading.Lock()

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

TRACKING_PARAMS = {
    "si",
    "feature",
    "pp",
    "fbclid",
    "gclid",
    "igsh",
    "igshid",
    "ref",
    "ref_src",
    "ref_url",
    "s",
    "t_id",
    "_r",
    "_t",
    "checksum",
    "sec_uid",
    "sender_device",
    "sender_web_id",
    "is_from_webapp",
    "is_copy_url",
    "share_app_id",
    "share_author_id",
    "share_link_id",
    "share_item_id",
    "u_code",
    "social_sharing",
    "web_id",
}

HELP_TEXT = (
    "Отправь ссылку или название трека:\n\n"
    "Видео: TikTok (видео/аудио), YouTube (360p / 720p / 1080p / аудио)\n"
    "Музыка: YouTube, YouTube Music, SoundCloud, Spotify\n"
    "Плейлисты: YouTube и Spotify (до 50 треков)\n"
    "Поиск музыки: просто напиши название трека или /music <запрос>\n\n"
    "Повторные запросы отправляются мгновенно из кэша.\n"
    "Ограничение Telegram: до 50 МБ на файл."
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Cache helpers (in-memory callback cache + SQLite Telegram file_id cache)
# ---------------------------------------------------------------------------

def init_cache_db():
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_cache (
                    cache_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    title TEXT,
                    performer TEXT,
                    duration INTEGER,
                    created_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()


def db_get_file(cache_key: str):
    if not cache_key:
        return None
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute(
                "SELECT kind, file_id, title, performer, duration FROM file_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
    if not row:
        return None
    return {
        "kind": row[0],
        "file_id": row[1],
        "title": row[2],
        "performer": row[3],
        "duration": row[4],
    }


def db_set_file(cache_key: str, kind: str, file_id: str, title=None, performer=None, duration=None):
    if not cache_key or not file_id:
        return
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cache
                    (cache_key, kind, file_id, title, performer, duration, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    kind,
                    file_id,
                    title,
                    performer,
                    int(duration) if duration else None,
                    int(time.time()),
                ),
            )
            conn.commit()


def db_delete_file(cache_key: str):
    if not cache_key:
        return
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute("DELETE FROM file_cache WHERE cache_key = ?", (cache_key,))
            conn.commit()


def cleanup_cache():
    now = time.time()
    with CACHE_LOCK:
        expired = [k for k, v in ACTION_CACHE.items() if now - v[1] > CACHE_TTL]
        for k in expired:
            ACTION_CACHE.pop(k, None)


def store_action(payload) -> str:
    cleanup_cache()
    key = secrets.token_hex(4)
    with CACHE_LOCK:
        ACTION_CACHE[key] = (payload, time.time())
    return key


def get_action(key: str):
    with CACHE_LOCK:
        item = ACTION_CACHE.get(key)
        return item[0] if item else None


# ---------------------------------------------------------------------------
# URL cleaning & platform detection
# ---------------------------------------------------------------------------

def clean_url(url: str) -> str:
    url = url.strip().rstrip(".,;:!?)\"]>'")
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        return url
    filtered_q = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl.startswith("utm_") or kl in TRACKING_PARAMS:
            continue
        filtered_q.append((k, v))
    new_query = urlencode(filtered_q, doseq=True)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, ""))


def normalize_cache_url(url: str) -> str:
    cleaned = clean_url(url)
    parsed = urlparse(cleaned)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    # Canonicalize YouTube watch / shorts / youtu.be video links
    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
        if vid:
            return f"https://youtube.com/watch?v={vid}"
    if host in ("youtube.com", "music.youtube.com") or host.endswith(".youtube.com"):
        qs = dict(parse_qsl(parsed.query))
        if parsed.path == "/watch" and qs.get("v"):
            return f"https://youtube.com/watch?v={qs['v']}"
        if parsed.path.startswith("/shorts/"):
            parts = parsed.path.split("/")
            if len(parts) >= 3 and parts[2]:
                return f"https://youtube.com/watch?v={parts[2]}"
    return urlunparse((parsed.scheme.lower(), host, parsed.path.rstrip("/"), "", parsed.query, ""))


def detect_platform(url: str):
    parsed = urlparse(url)
    host = parsed.netloc.lower()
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
    if host in ("open.spotify.com", "spotify.link"):
        return "spotify"
    return None


def get_youtube_list_id(url: str):
    parsed = urlparse(url)
    qs = dict(parse_qsl(parsed.query))
    return qs.get("list")


def is_youtube_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.path.rstrip("/") == "/playlist" and bool(get_youtube_list_id(url))


def format_duration(seconds) -> str:
    if not seconds:
        return ""
    try:
        total = int(seconds)
    except Exception:
        return ""
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_bytes(num) -> str:
    if not num or num <= 0:
        return "0 МБ"
    mb = num / (1024 * 1024)
    if mb >= 10:
        return f"{mb:.1f} МБ"
    return f"{mb:.2f} МБ"


# ---------------------------------------------------------------------------
# Telegram progress bar updater (throttled to avoid flood limits)
# ---------------------------------------------------------------------------

def safe_edit_text(chat_id: int, message_id: int, text: str, reply_markup=None):
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=reply_markup)
    except Exception as e:
        msg = str(e).lower()
        if "message is not modified" in msg:
            return
        # Ignore transient Telegram API errors during progress updates


def safe_delete_message(chat_id: int, message_id: int):
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


class ProgressUpdater:
    def __init__(self, chat_id: int, status_id: int, prefix: str = "Скачиваю..."):
        self.chat_id = chat_id
        self.status_id = status_id
        self.prefix = prefix
        self.last_edit = 0.0
        self.last_text = ""
        self.stopped = False
        self.lock = threading.Lock()

    def stop(self):
        with self.lock:
            self.stopped = True

    def set_text(self, text: str, force: bool = False):
        now = time.time()
        with self.lock:
            if self.stopped:
                return
            if not force and (now - self.last_edit < PROGRESS_INTERVAL):
                return
            if text == self.last_text:
                return
            self.last_edit = now
            self.last_text = text
        safe_edit_text(self.chat_id, self.status_id, text)

    def hook(self, d: dict):
        if self.stopped:
            return
        status = d.get("status")
        if status == "downloading":
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            speed = d.get("speed") or 0
            speed_str = f"{speed / (1024 * 1024):.1f} МБ/с" if speed > 0 else ""

            if total > 0:
                pct = max(0.0, min(100.0, downloaded * 100.0 / total))
                filled = int(pct // 10)
                bar = "█" * filled + "░" * (10 - filled)
                detail = f"{format_bytes(downloaded)} / {format_bytes(total)}"
                if speed_str:
                    detail += f" • {speed_str}"
                text = f"{self.prefix}\n[{bar}] {int(pct)}%\n{detail}"
            else:
                detail = format_bytes(downloaded)
                if speed_str:
                    detail += f" • {speed_str}"
                text = f"{self.prefix}\nСкачано: {detail}"
            self.set_text(text, force=False)
        elif status == "finished":
            self.set_text(f"{self.prefix}\nОбрабатываю файл...", force=True)


# ---------------------------------------------------------------------------
# Spotify resolving (single track + playlist/album up to 50)
# ---------------------------------------------------------------------------

def _extract_meta(page_text: str, prop: str) -> str:
    m = re.search(
        rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        page_text,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']{re.escape(prop)}["\']',
            page_text,
            re.IGNORECASE,
        )
    return html.unescape(m.group(1)).strip() if m else ""


def _parse_spotify_collection_embed(kind: str, item_id: str):
    embed_url = f"https://open.spotify.com/embed/{kind}/{item_id}"
    resp = requests.get(embed_url, timeout=15, headers={"User-Agent": USER_AGENT})
    if not resp.ok:
        raise ValueError("Не удалось загрузить страницу плейлиста/альбома Spotify.")

    m = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        resp.text,
        re.DOTALL | re.IGNORECASE,
    )
    if not m:
        raise ValueError("Не удалось разобрать треки Spotify (страница не содержит данных).")

    data = json.loads(m.group(1))
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    title = (entity.get("name") or entity.get("title") or "Spotify").strip()
    track_list = entity.get("trackList") or []
    tracks = []
    for item in track_list:
        t_name = (item.get("title") or item.get("name") or "").strip()
        if not t_name:
            continue
        subtitle = (item.get("subtitle") or "").replace("\xa0", " ").strip()
        # Multiple artists are separated by comma or bullet
        artist = subtitle.split(",")[0].strip() if subtitle else ""
        query = f"{artist} - {t_name}" if artist and artist.lower() not in t_name.lower() else t_name
        tracks.append(query)
        if len(tracks) >= MAX_PLAYLIST_ITEMS:
            break

    if not tracks:
        raise ValueError("В этом плейлисте/альбоме не найдено доступных треков.")
    return {"title": title, "tracks": tracks, "truncated": len(track_list) > MAX_PLAYLIST_ITEMS}


def resolve_spotify_url(url: str) -> dict:
    """Returns dict:
    - {"type": "track", "query": str, "canonical_url": str}
    - {"type": "playlist", "title": str, "tracks": [str, ...], "truncated": bool, "canonical_url": str}
    """
    resp = requests.get(
        url,
        timeout=15,
        allow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )
    final_url = clean_url(resp.url)
    parsed = urlparse(final_url)

    m_col = re.match(r"^/(?:intl-[a-z-]+/)?(playlist|album)/([A-Za-z0-9]+)", parsed.path)
    if m_col:
        col_kind, col_id = m_col.group(1), m_col.group(2)
        info = _parse_spotify_collection_embed(col_kind, col_id)
        info["type"] = "playlist"
        info["canonical_url"] = f"https://open.spotify.com/{col_kind}/{col_id}"
        return info

    if "/artist/" in parsed.path:
        raise ValueError("Ссылки на артистов не поддерживаются. Пришли трек, альбом или плейлист.")

    # Single track
    title = ""
    try:
        oe = requests.get(
            "https://open.spotify.com/oembed",
            params={"url": final_url},
            timeout=10,
            headers={"User-Agent": USER_AGENT},
        )
        if oe.ok:
            title = (oe.json().get("title") or "").strip()
    except Exception:
        pass

    if not title:
        title = _extract_meta(resp.text, "og:title")

    if not title:
        raise ValueError("Не удалось получить название трека из Spotify.")

    desc = _extract_meta(resp.text, "og:description")
    artist = desc.split("·")[0].strip() if desc else ""
    if artist and artist.lower() not in title.lower():
        query = f"{artist} - {title}"
    else:
        query = title

    return {"type": "track", "query": query, "canonical_url": final_url}


# ---------------------------------------------------------------------------
# Search & YouTube playlist helpers
# ---------------------------------------------------------------------------

def search_music(query: str, limit: int = 5):
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "socket_timeout": 20,
    }
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    entries = (info or {}).get("entries") or []
    results = []
    for entry in entries:
        if not entry:
            continue
        vid = entry.get("id")
        url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        if not url:
            continue
        if not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={url}"
        title = (entry.get("title") or "Без названия").strip()
        channel = (entry.get("channel") or entry.get("uploader") or "").strip()
        duration = entry.get("duration")
        results.append(
            {
                "url": clean_url(url),
                "title": title,
                "channel": channel,
                "duration": duration,
            }
        )
    return results


def fetch_youtube_playlist(url: str):
    list_id = get_youtube_list_id(url)
    target = f"https://www.youtube.com/playlist?list={list_id}" if list_id else url
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": MAX_PLAYLIST_ITEMS,
        "socket_timeout": 25,
    }
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target, download=False)
    if not info:
        raise ValueError("Не удалось получить данные плейлиста.")
    title = (info.get("title") or "Плейлист YouTube").strip()
    total_reported = info.get("playlist_count") or 0
    entries = info.get("entries") or []
    items = []
    for entry in entries:
        if not entry:
            continue
        vid = entry.get("id")
        e_url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        if not e_url:
            continue
        if not e_url.startswith("http"):
            e_url = f"https://www.youtube.com/watch?v={e_url}"
        e_title = (entry.get("title") or "Трек").strip()
        if e_title in ("[Deleted video]", "[Private video]"):
            continue
        items.append({"url": clean_url(e_url), "title": e_title})
        if len(items) >= MAX_PLAYLIST_ITEMS:
            break
    if not items:
        raise ValueError("Плейлист пуст или недоступен.")
    return {
        "title": title,
        "items": items,
        "truncated": bool(total_reported and total_reported > MAX_PLAYLIST_ITEMS),
    }


# ---------------------------------------------------------------------------
# File & thumbnail helpers
# ---------------------------------------------------------------------------

def find_downloaded_file(tmpdir: str, preferred_exts=None):
    files = [
        p
        for p in Path(tmpdir).iterdir()
        if p.is_file() and not p.name.endswith(".part") and not p.name.endswith(".ytdl")
    ]
    if not files:
        return None
    if preferred_exts:
        for ext in preferred_exts:
            for f in files:
                if f.suffix.lower() == ext:
                    return f
    return max(files, key=lambda p: p.stat().st_size)


def prepare_thumbnail(tmpdir: str, info: dict):
    """Find or fetch audio cover art and convert it to a Telegram-ready JPEG (<=320x320, <=200KB)."""
    src = None
    for p in Path(tmpdir).iterdir():
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
            src = p
            break

    if src is None:
        thumb_url = (info or {}).get("thumbnail")
        if thumb_url:
            try:
                r = requests.get(thumb_url, timeout=10, headers={"User-Agent": USER_AGENT})
                if r.ok and r.content:
                    tmp_src = Path(tmpdir) / "cover_raw.img"
                    tmp_src.write_bytes(r.content)
                    src = tmp_src
            except Exception:
                src = None

    if src is None:
        return None

    out_path = Path(tmpdir) / "cover_thumb.jpg"
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vf",
                "scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(out_path),
            ],
            check=True,
            timeout=20,
        )
        if out_path.exists() and 0 < out_path.stat().st_size <= MAX_THUMB_BYTES:
            return out_path
    except Exception:
        pass

    # Fallback: use raw JPEG if it already fits
    if src.suffix.lower() in (".jpg", ".jpeg") and 0 < src.stat().st_size <= MAX_THUMB_BYTES:
        return src
    return None


def youtube_video_format(quality: str) -> str:
    h = quality if quality in ("360", "720", "1080") else "720"
    return (
        f"bestvideo[ext=mp4][vcodec^=avc1][height<={h}]+bestaudio[ext=m4a]"
        f"/best[ext=mp4][height<={h}]"
        f"/bestvideo[height<={h}]+bestaudio"
        f"/best[height<={h}]/best"
    )


def send_cached_if_available(chat_id: int, status_id: int, cache_key: str) -> bool:
    cached = db_get_file(cache_key)
    if not cached:
        return False
    try:
        if cached["kind"] == "video":
            bot.send_chat_action(chat_id, "upload_video")
            bot.send_video(
                chat_id,
                cached["file_id"],
                caption=cached["title"] or None,
                duration=cached["duration"] or None,
                supports_streaming=True,
                timeout=120,
            )
        else:
            bot.send_chat_action(chat_id, "upload_audio")
            bot.send_audio(
                chat_id,
                cached["file_id"],
                title=cached["title"] or None,
                performer=cached["performer"] or None,
                duration=cached["duration"] or None,
                timeout=120,
            )
        if status_id:
            safe_delete_message(chat_id, status_id)
        return True
    except Exception:
        # Stale/invalid file_id — remove from cache and re-download
        db_delete_file(cache_key)
        return False


# ---------------------------------------------------------------------------
# Downloaders
# ---------------------------------------------------------------------------

def download_and_send_video(
    chat_id: int,
    status_id: int,
    url: str,
    platform: str,
    quality: str = "720",
):
    norm_url = normalize_cache_url(url)
    cache_key = f"v:{platform}:{quality}:{norm_url}"
    if send_cached_if_available(chat_id, status_id, cache_key):
        return

    label = f"Скачиваю видео ({quality}p)..." if platform == "youtube" else "Скачиваю видео..."
    updater = ProgressUpdater(chat_id, status_id, prefix=label)
    tmpdir = tempfile.mkdtemp(prefix="tgdl_v_")
    try:
        outtmpl = os.path.join(tmpdir, "%(title).60s.%(ext)s")
        fmt = "best[ext=mp4]/best" if platform == "tiktok" else youtube_video_format(quality)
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
            "progress_hooks": [updater.hook],
        }
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        fpath = find_downloaded_file(tmpdir, (".mp4", ".mkv", ".webm"))
        if not fpath:
            updater.stop()
            safe_edit_text(chat_id, status_id, "Не удалось скачать видео.")
            return

        if fpath.stat().st_size > MAX_BYTES:
            updater.stop()
            hint = " Попробуй выбрать качество ниже (360p/720p) или аудио." if platform == "youtube" else ""
            safe_edit_text(
                chat_id,
                status_id,
                f"Файл больше 50 МБ, Telegram не позволит отправить его ботом.{hint}",
            )
            return

        title = (info.get("title") or "").strip()[:200]
        duration = info.get("duration")
        width = info.get("width")
        height = info.get("height")

        updater.set_text("Отправляю видео в Telegram...", force=True)
        updater.stop()
        bot.send_chat_action(chat_id, "upload_video")
        with open(fpath, "rb") as f:
            sent = bot.send_video(
                chat_id,
                f,
                caption=title or None,
                duration=int(duration) if duration else None,
                width=int(width) if width else None,
                height=int(height) if height else None,
                supports_streaming=True,
                timeout=180,
            )
        if sent and getattr(sent, "video", None) and sent.video.file_id:
            db_set_file(cache_key, "video", sent.video.file_id, title=title or None, duration=duration)
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        msg = str(e)
        if "File is larger than max-filesize" in msg:
            hint = " Попробуй выбрать качество ниже (360p/720p) или аудио." if platform == "youtube" else ""
            text = f"Файл больше 50 МБ, Telegram не позволит отправить его ботом.{hint}"
        else:
            text = f"Ошибка при скачивании видео: {msg[:200]}"
        safe_edit_text(chat_id, status_id, text)
    finally:
        updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_audio(
    chat_id: int,
    status_id: int,
    target: str,
    is_search: bool = False,
    cache_key: str = None,
    show_progress: bool = True,
    delete_status: bool = True,
) -> bool:
    if not cache_key:
        if is_search:
            cache_key = f"a:search:{target.strip().lower()}"
        else:
            cache_key = f"a:url:{normalize_cache_url(target)}"

    # Check cache first
    cached = db_get_file(cache_key)
    if cached:
        try:
            bot.send_chat_action(chat_id, "upload_audio")
            bot.send_audio(
                chat_id,
                cached["file_id"],
                title=cached["title"] or None,
                performer=cached["performer"] or None,
                duration=cached["duration"] or None,
                timeout=120,
            )
            if delete_status and status_id:
                safe_delete_message(chat_id, status_id)
            return True
        except Exception:
            db_delete_file(cache_key)

    updater = ProgressUpdater(chat_id, status_id, prefix="Скачиваю аудио...") if (show_progress and status_id) else None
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
            "writethumbnail": True,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        if updater:
            ydl_opts["progress_hooks"] = [updater.hook]

        query = f"ytsearch1:{target}" if is_search else target
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(query, download=True)
            if "entries" in info and info["entries"]:
                info = info["entries"][0]

        fpath = find_downloaded_file(tmpdir, (".mp3", ".m4a", ".opus", ".ogg", ".webm"))
        if not fpath:
            if updater:
                updater.stop()
                safe_edit_text(chat_id, status_id, "Не удалось скачать аудио.")
            return False

        if fpath.stat().st_size > MAX_BYTES:
            if updater:
                updater.stop()
                safe_edit_text(
                    chat_id,
                    status_id,
                    "Аудио больше 50 МБ, Telegram не позволит отправить его ботом.",
                )
            return False

        title = (info.get("track") or info.get("title") or "").strip()[:100]
        performer = (info.get("artist") or info.get("uploader") or "").strip()[:100]
        duration = info.get("duration")

        thumb_path = prepare_thumbnail(tmpdir, info)

        if updater:
            updater.set_text("Отправляю аудио в Telegram...", force=True)
            updater.stop()

        bot.send_chat_action(chat_id, "upload_audio")
        with open(fpath, "rb") as af:
            kwargs = {
                "title": title or None,
                "performer": performer or None,
                "duration": int(duration) if duration else None,
                "timeout": 180,
            }
            if thumb_path and thumb_path.exists():
                with open(thumb_path, "rb") as tf:
                    kwargs[THUMB_PARAM] = tf
                    sent = bot.send_audio(chat_id, af, **kwargs)
            else:
                sent = bot.send_audio(chat_id, af, **kwargs)

        if sent and getattr(sent, "audio", None) and sent.audio.file_id:
            db_set_file(
                cache_key,
                "audio",
                sent.audio.file_id,
                title=title or None,
                performer=performer or None,
                duration=duration,
            )

        if delete_status and status_id:
            safe_delete_message(chat_id, status_id)
        return True
    except Exception as e:
        if updater:
            updater.stop()
            safe_edit_text(chat_id, status_id, f"Ошибка при скачивании аудио: {str(e)[:200]}")
        return False
    finally:
        if updater:
            updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_playlist_tracks(chat_id: int, status_id: int, title: str, tracks: list, is_search: bool):
    total = len(tracks)
    ok_count = 0
    fail_count = 0
    for idx, item in enumerate(tracks, start=1):
        label = item if is_search else item["title"]
        target = item if is_search else item["url"]
        safe_edit_text(
            chat_id,
            status_id,
            f"Плейлист: {title}\nТрек {idx}/{total}: {label[:80]}\nГотово: {ok_count} • Ошибок: {fail_count}",
        )
        ok = download_and_send_audio(
            chat_id,
            status_id,
            target,
            is_search=is_search,
            show_progress=False,
            delete_status=False,
        )
        if ok:
            ok_count += 1
        else:
            fail_count += 1

    safe_edit_text(
        chat_id,
        status_id,
        f"Плейлист готов: {title}\nОтправлено: {ok_count}/{total}"
        + (f" (ошибок: {fail_count})" if fail_count else ""),
    )


# ---------------------------------------------------------------------------
# Queue runner
# ---------------------------------------------------------------------------

def run_task(chat_id: int, status_id: int, fn, *args):
    def worker():
        acquired = DL_SEMAPHORE.acquire(blocking=False)
        if not acquired:
            safe_edit_text(
                chat_id,
                status_id,
                "Очередь занята, жду завершения предыдущей загрузки...",
            )
            DL_SEMAPHORE.acquire()
            safe_edit_text(chat_id, status_id, "Скачиваю...")
        try:
            fn(chat_id, status_id, *args)
        finally:
            DL_SEMAPHORE.release()

    threading.Thread(target=worker, daemon=True).start()


def handle_spotify(chat_id: int, status_id: int, url: str):
    try:
        data = resolve_spotify_url(url)
    except Exception as e:
        safe_edit_text(chat_id, status_id, f"Spotify: {str(e)[:200]}")
        return

    if data["type"] == "track":
        query = data["query"]
        cache_key = f"a:sp:{data['canonical_url']}"
        safe_edit_text(chat_id, status_id, f"Ищу и скачиваю: {query}")
        download_and_send_audio(chat_id, status_id, query, is_search=True, cache_key=cache_key)
        return

    # Playlist or album
    tracks = data["tracks"]
    title = data["title"]
    truncated = data.get("truncated", False)
    key = store_action({"type": "sp_playlist", "title": title, "tracks": tracks})
    note = f"\n(Ограничено до первых {MAX_PLAYLIST_ITEMS} треков.)" if truncated else ""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(f"Скачать ({len(tracks)})", callback_data=f"sp:{key}"),
        types.InlineKeyboardButton("Отмена", callback_data="cancel"),
    )
    safe_edit_text(
        chat_id,
        status_id,
        f"Spotify: {title}\nТреков: {len(tracks)}{note}",
        reply_markup=kb,
    )


def handle_youtube_playlist(chat_id: int, status_id: int, url: str):
    try:
        data = fetch_youtube_playlist(url)
    except Exception as e:
        safe_edit_text(chat_id, status_id, f"Плейлист YouTube: {str(e)[:200]}")
        return

    items = data["items"]
    title = data["title"]
    truncated = data.get("truncated", False)
    key = store_action({"type": "yt_playlist", "title": title, "items": items})
    note = f"\n(Ограничено до первых {MAX_PLAYLIST_ITEMS} треков.)" if truncated else ""
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(f"Скачать аудио ({len(items)})", callback_data=f"yp:{key}"),
        types.InlineKeyboardButton("Отмена", callback_data="cancel"),
    )
    safe_edit_text(
        chat_id,
        status_id,
        f"YouTube плейлист: {title}\nТреков: {len(items)}{note}",
        reply_markup=kb,
    )


def handle_music_search(chat_id: int, status_id: int, query: str):
    try:
        results = search_music(query, limit=5)
    except Exception as e:
        safe_edit_text(chat_id, status_id, f"Ошибка поиска: {str(e)[:200]}")
        return

    if not results:
        safe_edit_text(chat_id, status_id, f"Ничего не найдено по запросу: {query}")
        return

    lines = [f"Результаты поиска: {query}\n"]
    kb = types.InlineKeyboardMarkup(row_width=1)
    for idx, item in enumerate(results, start=1):
        dur = format_duration(item["duration"])
        dur_str = f" ({dur})" if dur else ""
        ch_str = f" — {item['channel']}" if item["channel"] else ""
        lines.append(f"{idx}. {item['title']}{ch_str}{dur_str}")
        key = store_action(item["url"])
        btn_label = f"{idx}. {item['title'][:36]}{dur_str}"
        kb.add(types.InlineKeyboardButton(btn_label, callback_data=f"sr:{key}"))
    kb.add(types.InlineKeyboardButton("Отмена", callback_data="cancel"))
    safe_edit_text(chat_id, status_id, "\n".join(lines)[:4000], reply_markup=kb)


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------

def send_youtube_options(m, url: str):
    key = store_action(url)
    list_id = get_youtube_list_id(url)
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        types.InlineKeyboardButton("360p", callback_data=f"yv:360:{key}"),
        types.InlineKeyboardButton("720p", callback_data=f"yv:720:{key}"),
        types.InlineKeyboardButton("1080p", callback_data=f"yv:1080:{key}"),
    )
    kb.add(types.InlineKeyboardButton("Аудио (MP3)", callback_data=f"ya:{key}"))
    if list_id:
        kb.add(types.InlineKeyboardButton(f"Весь плейлист (до {MAX_PLAYLIST_ITEMS})", callback_data=f"ypl:{key}"))
    bot.reply_to(m, "Выбери формат и качество:", reply_markup=kb)


@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    bot.reply_to(m, HELP_TEXT)


@bot.message_handler(commands=["audio"])
def cmd_audio(m):
    match = URL_RE.search(m.text or "")
    if not match:
        bot.reply_to(m, "Использование: /audio <ссылка>")
        return
    url = clean_url(match.group(0))
    platform = detect_platform(url)
    if not platform:
        bot.reply_to(m, "Эта ссылка не поддерживается.")
        return
    status = bot.reply_to(m, "Скачиваю аудио...")
    if platform == "spotify":
        run_task(m.chat.id, status.message_id, handle_spotify, url)
    elif platform == "youtube" and is_youtube_playlist_url(url):
        run_task(m.chat.id, status.message_id, handle_youtube_playlist, url)
    else:
        run_task(m.chat.id, status.message_id, download_and_send_audio, url, False)


@bot.message_handler(commands=["music"])
def cmd_music(m):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(m, "Использование: /music <название трека или исполнитель>")
        return
    query = parts[1].strip()[:120]
    status = bot.reply_to(m, f"Ищу: {query}...")
    threading.Thread(
        target=handle_music_search,
        args=(m.chat.id, status.message_id, query),
        daemon=True,
    ).start()


@bot.callback_query_handler(func=lambda c: c.data == "cancel")
def on_cancel(c):
    bot.answer_callback_query(c.id, "Отменено")
    safe_delete_message(c.message.chat.id, c.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("tv:", "ta:", "yv:", "ya:", "ypl:", "yp:", "sp:", "sr:")))
def on_callback(c):
    data = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id

    if data.startswith("yv:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            bot.answer_callback_query(c.id, "Некорректная кнопка.")
            return
        _, quality, key = parts
        url = get_action(key)
        if not url:
            bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
            return
        bot.answer_callback_query(c.id)
        safe_edit_text(chat_id, msg_id, f"Скачиваю видео ({quality}p)...")
        run_task(chat_id, msg_id, download_and_send_video, url, "youtube", quality)
        return

    mode, key = data.split(":", 1)
    payload = get_action(key)
    if not payload:
        bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
        return

    bot.answer_callback_query(c.id)

    if mode == "tv":
        safe_edit_text(chat_id, msg_id, "Скачиваю видео TikTok...")
        run_task(chat_id, msg_id, download_and_send_video, payload, "tiktok", "720")
    elif mode == "ta":
        safe_edit_text(chat_id, msg_id, "Скачиваю аудио из TikTok...")
        run_task(chat_id, msg_id, download_and_send_audio, payload, False)
    elif mode in ("ya", "sr"):
        safe_edit_text(chat_id, msg_id, "Скачиваю аудио...")
        run_task(chat_id, msg_id, download_and_send_audio, payload, False)
    elif mode == "ypl":
        safe_edit_text(chat_id, msg_id, "Получаю список треков плейлиста...")
        threading.Thread(
            target=handle_youtube_playlist,
            args=(chat_id, msg_id, payload),
            daemon=True,
        ).start()
    elif mode == "yp":
        safe_edit_text(chat_id, msg_id, f"Запускаю загрузку плейлиста ({len(payload['items'])})...")
        run_task(chat_id, msg_id, download_playlist_tracks, payload["title"], payload["items"], False)
    elif mode == "sp":
        safe_edit_text(chat_id, msg_id, f"Запускаю загрузку Spotify ({len(payload['tracks'])})...")
        run_task(chat_id, msg_id, download_playlist_tracks, payload["title"], payload["tracks"], True)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    text = (m.text or "").strip()
    if not text:
        return

    match = URL_RE.search(text)
    if not match:
        if text.startswith("/"):
            bot.reply_to(m, "Неизвестная команда. Напиши /help для списка возможностей.")
            return
        if len(text) < 2:
            bot.reply_to(m, "Отправь ссылку или название трека для поиска.")
            return
        query = text[:120]
        status = bot.reply_to(m, f"Ищу: {query}...")
        threading.Thread(
            target=handle_music_search,
            args=(m.chat.id, status.message_id, query),
            daemon=True,
        ).start()
        return

    url = clean_url(match.group(0))
    platform = detect_platform(url)
    if not platform:
        bot.reply_to(m, "Поддерживаются TikTok, YouTube, SoundCloud и Spotify.")
        return

    if platform == "tiktok":
        key = store_action(url)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Видео", callback_data=f"tv:{key}"),
            types.InlineKeyboardButton("Аудио", callback_data=f"ta:{key}"),
        )
        bot.reply_to(m, "TikTok — что скачать?", reply_markup=kb)
    elif platform == "youtube":
        if is_youtube_playlist_url(url):
            status = bot.reply_to(m, "Получаю данные плейлиста...")
            threading.Thread(
                target=handle_youtube_playlist,
                args=(m.chat.id, status.message_id, url),
                daemon=True,
            ).start()
        else:
            send_youtube_options(m, url)
    elif platform in ("ytmusic", "soundcloud"):
        status = bot.reply_to(m, "Скачиваю аудио...")
        run_task(m.chat.id, status.message_id, download_and_send_audio, url, False)
    elif platform == "spotify":
        status = bot.reply_to(m, "Получаю данные Spotify...")
        threading.Thread(
            target=handle_spotify,
            args=(m.chat.id, status.message_id, url),
            daemon=True,
        ).start()


BOT_COMMANDS = [
    types.BotCommand("start", "Обновить меню и показать возможности"),
    types.BotCommand("help", "Справка по боту"),
    types.BotCommand("music", "Поиск музыки по названию"),
    types.BotCommand("audio", "Скачать аудио по ссылке (MP3)"),
]


def register_bot_commands():
    try:
        bot.set_my_commands(BOT_COMMANDS)
    except Exception as e:
        print(f"failed to register bot commands: {e}", flush=True)


if __name__ == "__main__":
    init_cache_db()
    register_bot_commands()
    print("media bot started", flush=True)
    bot.infinity_polling(skip_pending=True)
