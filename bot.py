import hashlib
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
from collections import deque
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import requests
import telebot
from telebot import types
from yt_dlp import YoutubeDL

try:
    import server_utils
except Exception as _su_err:
    print(f"failed to import server_utils: {_su_err}", flush=True)
    server_utils = None

TOKEN = os.environ["BOT_TOKEN"]
bot = telebot.TeleBot(TOKEN, parse_mode=None)

# Detect whether this version of pyTelegramBotAPI expects `thumbnail` or `thumb`
_SEND_AUDIO_PARAMS = inspect.signature(bot.send_audio).parameters
THUMB_PARAM = "thumbnail" if "thumbnail" in _SEND_AUDIO_PARAMS else "thumb"

ADMIN_ID = int(os.environ.get("ADMIN_ID", "7877332060"))
BOT_START_TIME = time.time()


def _get_bot_version() -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "unknown"


BOT_VERSION = _get_bot_version()

MAX_BYTES = 49 * 1024 * 1024
MAX_GET_FILE_BYTES = 19 * 1024 * 1024
MAX_THUMB_BYTES = 200 * 1024
MAX_PLAYLIST_ITEMS = 50
MAX_VIDEO_NOTE_SEC = 60
VIDEO_NOTE_SIZE = 480
MAX_CLIP_SEC = 600
PROGRESS_INTERVAL = 2.5

# In-memory cache for inline button callbacks
ACTION_CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_TTL = 1800

# In-memory state for multi-step prompts (e.g. timecode input, whitelist add)
USER_STATES = {}
STATE_LOCK = threading.Lock()
STATE_TTL = 300
MAX_GIF_SEC = 15
_SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ["DATA_DIR"]).resolve() if os.environ.get("DATA_DIR", "").strip() else _SCRIPT_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
QUEUE_STATE_PATH = DATA_DIR / "queue_state.json"
try:
    MAX_USER_QUEUE = max(1, int(os.environ.get("MAX_USER_QUEUE", "2")))
except ValueError:
    MAX_USER_QUEUE = 2

# Persistent SQLite cache for Telegram file_id, whitelist, settings, users
CACHE_DB_PATH = DATA_DIR / "cache.db"
DB_LOCK = threading.Lock()

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
TIMECODE_RANGE_RE = re.compile(
    r"(\d+(?::\d{1,2}){0,2})\s*[-–—]\s*(\d+(?::\d{1,2}){0,2})"
)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
YOUTUBE_FALLBACK_CLIENTS = ("android", "web_safari", "ios", "tv_samsung")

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
    "Видео: TikTok, Instagram (Reels/Stories/посты), YouTube, Shorts, X/Twitter, Reddit, Pinterest, VK, Twitch Clips\n"
    "Музыка: YouTube, YouTube Music, SoundCloud, Spotify\n"
    "Форматы: видео (360p/720p/1080p), аудио (MP3), кружочек (1:1 до 60с), голосовое (ogg/opus), GIF (без звука до 15с)\n"
    "Плейлисты: YouTube и Spotify (до 50 треков)\n"
    "Поиск музыки: напиши название трека (в ЛС) или /music <запрос>\n"
    "Обрезка: /clip <ссылка> 0:30-1:00 или кнопка «Обрезать» под ссылкой\n"
    "Текст песни: кнопка «Текст песни» под отправленным треком\n"
    "Inline-режим: @имя_бота запрос (отправка треков/видео в любом чате)\n"
    "Группы: бот реагирует на ссылки и команды в групповых чатах\n"
    "Настройки: /settings (качество, автоскачивание, подписи и обложки)\n"
    "Конвертер файлов (в ЛС): отправь фото, видео, GIF или аудио — получишь кнопки (в PDF, сжать, JPG, кружочек, голосовое, MP3, GIF)\n"
    "Склейка фото в PDF: /pdf (отправь несколько фото → «Собрать PDF»)\n"
    "Статистика: /stats\n\n"
    "Повторные запросы отправляются мгновенно из кэша.\n"
    "Ограничение Telegram: до 50 МБ на отправку и до 20 МБ на загрузку файла."
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Cache & SQLite helpers (file_id cache, settings, whitelist, users)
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS whitelist (
                    user_id INTEGER PRIMARY KEY,
                    note TEXT,
                    added_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_seen INTEGER NOT NULL,
                    requests_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    yt_quality TEXT NOT NULL DEFAULT '720',
                    auto_mode TEXT NOT NULL DEFAULT 'ask',
                    show_captions INTEGER NOT NULL DEFAULT 1,
                    show_covers INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    platform TEXT,
                    error_code TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
            conn.commit()


USER_SETTINGS_DEFAULTS = {
    "yt_quality": "720",
    "auto_mode": "ask",
    "show_captions": True,
    "show_covers": True,
}


def db_get_user_settings(user_id) -> dict:
    res = dict(USER_SETTINGS_DEFAULTS)
    if user_id is None:
        return res
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return res
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute(
                "SELECT yt_quality, auto_mode, show_captions, show_covers FROM user_settings WHERE user_id = ?",
                (uid,),
            ).fetchone()
    if row:
        res["yt_quality"] = row[0] if row[0] in ("360", "720", "1080") else "720"
        res["auto_mode"] = row[1] if row[1] in ("ask", "video", "audio") else "ask"
        res["show_captions"] = bool(row[2])
        res["show_covers"] = bool(row[3])
    return res


def db_set_user_setting(user_id: int, field: str, value):
    allowed = ("yt_quality", "auto_mode", "show_captions", "show_covers")
    if field not in allowed:
        return
    cur = db_get_user_settings(user_id)
    if field == "yt_quality" and value in ("360", "720", "1080"):
        cur["yt_quality"] = value
    elif field == "auto_mode" and value in ("ask", "video", "audio"):
        cur["auto_mode"] = value
    elif field in ("show_captions", "show_covers"):
        cur[field] = bool(value)
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO user_settings
                    (user_id, yt_quality, auto_mode, show_captions, show_covers)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    cur["yt_quality"],
                    cur["auto_mode"],
                    1 if cur["show_captions"] else 0,
                    1 if cur["show_covers"] else 0,
                ),
            )
            conn.commit()


def classify_error(err) -> str:
    msg = strip_ansi(str(err or "")).lower()
    if "403" in msg or "forbidden" in msg:
        return "http_403"
    if "larger than max-filesize" in msg or "50 мб" in msg or "too large" in msg:
        return "too_large"
    if "private" in msg or "sign in" in msg or "login" in msg or "age" in msg or "cookies" in msg:
        return "auth_or_private"
    if "not found" in msg or "404" in msg or "unavailable" in msg or "removed" in msg or "deleted" in msg:
        return "unavailable"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    if "unsupported url" in msg:
        return "unsupported"
    if "ffmpeg" in msg:
        return "ffmpeg"
    return "other"


ERROR_LABELS = {
    "http_403": "HTTP 403 / блок YouTube",
    "too_large": "Файл > 50 МБ",
    "auth_or_private": "Приватное / нужен логин",
    "unavailable": "Недоступно / удалено",
    "timeout": "Таймаут сети",
    "unsupported": "Неподдерживаемая ссылка",
    "ffmpeg": "Ошибка ffmpeg",
    "other": "Прочие",
}

_EVENTS_PRUNE_COUNTER = 0


def db_log_event(kind: str, platform: str = None, error_code: str = None):
    global _EVENTS_PRUNE_COUNTER
    now = int(time.time())
    plat = (platform or "unknown").lower()[:32]
    err_c = error_code[:32] if error_code else None
    try:
        with DB_LOCK:
            with sqlite3.connect(CACHE_DB_PATH) as conn:
                conn.execute(
                    "INSERT INTO events (ts, kind, platform, error_code) VALUES (?, ?, ?, ?)",
                    (now, kind, plat, err_c),
                )
                _EVENTS_PRUNE_COUNTER += 1
                if _EVENTS_PRUNE_COUNTER >= 200:
                    _EVENTS_PRUNE_COUNTER = 0
                    conn.execute("DELETE FROM events WHERE ts < ?", (now - 30 * 86400,))
                conn.commit()
    except Exception:
        pass


def db_analytics() -> dict:
    now = int(time.time())
    t24 = now - 86400
    t7d = now - 7 * 86400
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            def _by_plat(since_ts=None):
                if since_ts is not None:
                    rows = conn.execute(
                        "SELECT platform, COUNT(*) FROM events WHERE kind IN ('dl_ok','cache_hit') AND ts >= ? GROUP BY platform ORDER BY COUNT(*) DESC",
                        (since_ts,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT platform, COUNT(*) FROM events WHERE kind IN ('dl_ok','cache_hit') GROUP BY platform ORDER BY COUNT(*) DESC"
                    ).fetchall()
                return [(r[0] or "unknown", r[1]) for r in rows]

            def _hits_vs_total(since_ts=None):
                if since_ts is not None:
                    rows = conn.execute(
                        "SELECT kind, COUNT(*) FROM events WHERE ts >= ? GROUP BY kind",
                        (since_ts,),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT kind, COUNT(*) FROM events GROUP BY kind").fetchall()
                m = {r[0]: r[1] for r in rows}
                return m.get("cache_hit", 0), m.get("dl_ok", 0), m.get("dl_err", 0)

            top_errors = conn.execute(
                "SELECT error_code, COUNT(*) FROM events WHERE kind = 'dl_err' AND ts >= ? GROUP BY error_code ORDER BY COUNT(*) DESC LIMIT 5",
                (t7d,),
            ).fetchall()

    h24, ok24, err24 = _hits_vs_total(t24)
    h7, ok7, err7 = _hits_vs_total(t7d)
    hall, okall, errall = _hits_vs_total(None)
    return {
        "platforms_24h": _by_plat(t24),
        "platforms_7d": _by_plat(t7d),
        "platforms_all": _by_plat(None),
        "rate_24h": (h24, ok24, err24),
        "rate_7d": (h7, ok7, err7),
        "rate_all": (hall, okall, errall),
        "top_errors": [(r[0] or "other", r[1]) for r in top_errors],
    }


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


def db_search_cache(query: str, limit: int = 25, offset: int = 0):
    q = (query or "").strip()
    lim = max(1, int(limit))
    off = max(0, int(offset))
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT cache_key, kind, file_id, title, performer, duration
                    FROM file_cache
                    WHERE kind IN ('audio', 'video', 'voice')
                      AND (
                          COALESCE(title, '') LIKE ?
                          OR COALESCE(performer, '') LIKE ?
                          OR cache_key LIKE ?
                      )
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (like, like, like, lim, off),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT cache_key, kind, file_id, title, performer, duration
                    FROM file_cache
                    WHERE kind IN ('audio', 'video', 'voice')
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (lim, off),
                ).fetchall()
    return [
        {
            "cache_key": r[0],
            "kind": r[1],
            "file_id": r[2],
            "title": r[3] or "Без названия",
            "performer": r[4] or "",
            "duration": r[5],
        }
        for r in rows
    ]


def db_get_setting(key: str, default: str = "") -> str:
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def db_set_setting(key: str, value: str):
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            conn.commit()


def db_inc_counter(key: str, delta: int = 1):
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            cur = 0
            if row:
                try:
                    cur = int(row[0])
                except ValueError:
                    cur = 0
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, str(cur + delta)),
            )
            conn.commit()


def db_get_counter(key: str) -> int:
    try:
        return int(db_get_setting(key, "0"))
    except ValueError:
        return 0


def is_whitelist_enabled() -> bool:
    return db_get_setting("whitelist_enabled", "0") == "1"


def set_whitelist_enabled(enabled: bool):
    db_set_setting("whitelist_enabled", "1" if enabled else "0")


def db_whitelist_add(user_id: int, note: str = ""):
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO whitelist (user_id, note, added_at) VALUES (?, ?, ?)",
                (int(user_id), (note or "").strip()[:64], int(time.time())),
            )
            conn.commit()


def db_whitelist_remove(user_id: int) -> bool:
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            cur = conn.execute("DELETE FROM whitelist WHERE user_id = ?", (int(user_id),))
            conn.commit()
            return cur.rowcount > 0


def db_whitelist_contains(user_id: int) -> bool:
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute("SELECT 1 FROM whitelist WHERE user_id = ?", (int(user_id),)).fetchone()
    return row is not None


def db_whitelist_list():
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            rows = conn.execute(
                """
                SELECT w.user_id, w.note, w.added_at, u.username, u.first_name
                FROM whitelist w
                LEFT JOIN users u ON u.user_id = w.user_id
                ORDER BY w.added_at DESC
                """
            ).fetchall()
    return [
        {
            "user_id": r[0],
            "note": r[1] or "",
            "added_at": r[2],
            "username": r[3] or "",
            "first_name": r[4] or "",
        }
        for r in rows
    ]


def db_touch_user(user):
    if not user or not getattr(user, "id", None):
        return
    uid = int(user.id)
    username = (getattr(user, "username", None) or "")[:64]
    first_name = (getattr(user, "first_name", None) or "")[:64]
    now = int(time.time())
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, last_seen, requests_count)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    last_seen = excluded.last_seen,
                    requests_count = users.requests_count + 1
                """,
                (uid, username, first_name, now),
            )
            conn.commit()


def db_recent_users(limit: int = 10):
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            rows = conn.execute(
                """
                SELECT user_id, username, first_name, last_seen, requests_count
                FROM users
                ORDER BY last_seen DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
    return [
        {
            "user_id": r[0],
            "username": r[1] or "",
            "first_name": r[2] or "",
            "last_seen": r[3],
            "requests_count": r[4],
        }
        for r in rows
    ]


def db_all_user_ids(exclude_id=None):
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            if exclude_id is not None:
                rows = conn.execute(
                    "SELECT user_id FROM users WHERE user_id != ? ORDER BY last_seen DESC",
                    (int(exclude_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT user_id FROM users ORDER BY last_seen DESC"
                ).fetchall()
    return [int(r[0]) for r in rows]


def get_db_size_bytes() -> int:
    total = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{CACHE_DB_PATH}{suffix}")
        if p.exists():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def db_stats() -> dict:
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            kind_rows = conn.execute(
                "SELECT kind, COUNT(*) FROM file_cache GROUP BY kind"
            ).fetchall()
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            whitelist_count = conn.execute("SELECT COUNT(*) FROM whitelist").fetchone()[0]
    counts = {k: v for k, v in kind_rows}
    total_cached = sum(counts.values())
    return {
        "counts": counts,
        "total_cached": total_cached,
        "db_size": get_db_size_bytes(),
        "total_users": total_users,
        "whitelist_count": whitelist_count,
        "whitelist_enabled": is_whitelist_enabled(),
        "cache_hits": db_get_counter("cache_hits"),
        "downloads_ok": db_get_counter("downloads_ok"),
        "downloads_err": db_get_counter("downloads_err"),
        "clips_ok": db_get_counter("clips_ok"),
        "lyrics_requests": db_get_counter("lyrics_requests"),
    }


def db_clear_cache() -> int:
    with DB_LOCK:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            count = conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()[0]
            conn.execute("DELETE FROM file_cache")
            conn.commit()
            conn.execute("VACUUM")
    return count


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


def set_user_state(user_id: int, state: dict):
    now = time.time()
    with STATE_LOCK:
        expired = [k for k, v in USER_STATES.items() if now - v[1] > STATE_TTL]
        for k in expired:
            USER_STATES.pop(k, None)
        USER_STATES[int(user_id)] = (state, now)


def get_user_state(user_id: int):
    now = time.time()
    with STATE_LOCK:
        item = USER_STATES.get(int(user_id))
        if not item:
            return None
        if now - item[1] > STATE_TTL:
            USER_STATES.pop(int(user_id), None)
            return None
        return item[0]


def pop_user_state(user_id: int):
    with STATE_LOCK:
        item = USER_STATES.pop(int(user_id), None)
        if not item:
            return None
        if time.time() - item[1] > STATE_TTL:
            return None
        return item[0]


def cleanup_stale_tempdirs():
    tmp_root = Path(tempfile.gettempdir())
    now = time.time()
    for p in tmp_root.glob("tgdl_*"):
        if p.is_dir():
            try:
                if now - p.stat().st_mtime > 300:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Access control helpers
# ---------------------------------------------------------------------------

def is_admin(user_id) -> bool:
    try:
        return user_id is not None and int(user_id) == ADMIN_ID
    except (ValueError, TypeError):
        return False


def is_allowed(user_id) -> bool:
    if is_admin(user_id):
        return True
    if not is_whitelist_enabled():
        return True
    try:
        return db_whitelist_contains(int(user_id))
    except (ValueError, TypeError):
        return False


def is_group_chat(chat) -> bool:
    return getattr(chat, "type", "") in ("group", "supergroup")


def check_message_access(m, notify_in_group: bool = False) -> bool:
    user = getattr(m, "from_user", None)
    if user:
        db_touch_user(user)
    uid = user.id if user else None
    if is_allowed(uid):
        return True
    if not is_group_chat(m.chat) or notify_in_group:
        bot.reply_to(
            m,
            f"Доступ к боту ограничен (включён вайтлист).\nВаш ID: {uid}",
        )
    return False


def check_callback_access(c) -> bool:
    user = getattr(c, "from_user", None)
    if user:
        db_touch_user(user)
    uid = user.id if user else None
    if is_allowed(uid):
        return True
    try:
        bot.answer_callback_query(
            c.id,
            f"Доступ ограничен (вайтлист). Ваш ID: {uid}",
            show_alert=True,
        )
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# URL cleaning, platform detection & timecode parsing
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
    if host in ("instagram.com", "instagr.am") or host.endswith(".instagram.com"):
        return urlunparse((parsed.scheme.lower(), "instagram.com", parsed.path.rstrip("/"), "", "", ""))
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
    if host in ("instagram.com", "instagr.am") or host.endswith(".instagram.com"):
        return "instagram"
    if host in ("youtube.com", "youtu.be", "music.youtube.com") or host.endswith(".youtube.com"):
        if "music.youtube.com" in host:
            return "ytmusic"
        if parsed.path.startswith("/shorts/"):
            return "ytshorts"
        return "youtube"
    if host in ("soundcloud.com", "on.soundcloud.com") or host.endswith(".soundcloud.com"):
        return "soundcloud"
    if host in ("open.spotify.com", "spotify.link"):
        return "spotify"
    if host in ("x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com") or host.endswith(".twitter.com"):
        return "twitter"
    if host in ("reddit.com", "v.redd.it", "redd.it") or host.endswith(".reddit.com"):
        return "reddit"
    if host in ("pin.it", "pinterest.com") or host.endswith(".pinterest.com") or ".pinterest." in host:
        return "pinterest"
    if host in ("vk.com", "vkvideo.ru", "vk.ru") or host.endswith((".vk.com", ".vkvideo.ru")):
        return "vk"
    if host == "clips.twitch.tv" or (host in ("twitch.tv",) and "/clip/" in parsed.path.lower()):
        return "twitch"
    return None


def get_youtube_list_id(url: str):
    parsed = urlparse(url)
    qs = dict(parse_qsl(parsed.query))
    return qs.get("list")


def is_youtube_playlist_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.path.rstrip("/") == "/playlist" and bool(get_youtube_list_id(url))


def parse_timecode(s: str):
    s = (s or "").strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        return float(nums[0])
    if len(nums) == 2:
        if nums[1] >= 60:
            return None
        return float(nums[0] * 60 + nums[1])
    if len(nums) == 3:
        if nums[1] >= 60 or nums[2] >= 60:
            return None
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return None


def parse_time_range(text: str):
    m = TIMECODE_RANGE_RE.search(text or "")
    if not m:
        return None
    start = parse_timecode(m.group(1))
    end = parse_timecode(m.group(2))
    if start is None or end is None:
        return None
    if start < 0 or end <= start:
        return None
    return (start, end)


def format_duration(seconds) -> str:
    if seconds is None:
        return ""
    try:
        total = int(seconds)
    except Exception:
        return ""
    if total < 0:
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


def format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}д")
    if hours or parts:
        parts.append(f"{hours}ч")
    if mins or parts:
        parts.append(f"{mins}м")
    parts.append(f"{secs}с")
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Telegram UI helpers & progress bar updater
# ---------------------------------------------------------------------------

def safe_edit_text(chat_id: int, message_id: int, text: str, reply_markup=None):
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=reply_markup)
    except Exception as e:
        msg = str(e).lower()
        if "message is not modified" in msg:
            return
        print(f"safe_edit_text error: {e}", flush=True)


def safe_delete_message(chat_id: int, message_id: int):
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def build_video_actions_markup(url: str = None, platform: str = None, file_id: str = None, cache_key: str = None):
    key = store_action(
        {
            "url": url,
            "platform": platform or "video",
            "file_id": file_id,
            "cache_key": cache_key,
        }
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Как кружочек", callback_data=f"vc:{key}"),
        types.InlineKeyboardButton("Как голосовое", callback_data=f"vv:{key}"),
    )
    kb.add(types.InlineKeyboardButton("В GIF (без звука)", callback_data=f"vg:{key}"))
    return kb


def build_audio_actions_markup(
    title: str = None,
    performer: str = None,
    url: str = None,
    file_id: str = None,
    cache_key: str = None,
):
    key = store_action(
        {
            "title": title or "",
            "performer": performer or "",
            "url": url,
            "file_id": file_id,
            "cache_key": cache_key,
        }
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    buttons = [types.InlineKeyboardButton("Текст песни", callback_data=f"ly:{key}")]
    if file_id or url:
        buttons.append(types.InlineKeyboardButton("Как голосовое", callback_data=f"av:{key}"))
    kb.add(*buttons)
    return kb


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
        artist = subtitle.split(",")[0].strip() if subtitle else ""
        query = f"{artist} - {t_name}" if artist and artist.lower() not in t_name.lower() else t_name
        tracks.append(query)
        if len(tracks) >= MAX_PLAYLIST_ITEMS:
            break

    if not tracks:
        raise ValueError("В этом плейлисте/альбоме не найдено доступных треков.")
    return {"title": title, "tracks": tracks, "truncated": len(track_list) > MAX_PLAYLIST_ITEMS}


def resolve_spotify_url(url: str) -> dict:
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
# Lyrics lookup (lrclib.net + lyrics.ovh fallback, zero extra deps)
# ---------------------------------------------------------------------------

def clean_track_title(title: str) -> str:
    t = (title or "").strip()
    t = re.sub(
        r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|mv|lyric\s*video)?|lyrics?|audio|video|hd|4k|hq|mv|live|prod\.?[^\)\]]*|feat\.?[^\)\]]*|ft\.?[^\)\]]*)[\)\]]",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\s+", " ", t).strip(" -–—")
    return t or (title or "").strip()


def split_artist_title(title: str, performer: str = ""):
    cleaned = clean_track_title(title)
    perf = (performer or "").strip()
    if " - " in cleaned:
        left, right = cleaned.split(" - ", 1)
        if left.strip() and right.strip():
            return left.strip(), right.strip()
    # Ignore generic YouTube channel suffixes when searching lyrics
    perf = re.sub(r"\s*-\s*Topic$", "", perf, flags=re.IGNORECASE).strip()
    perf = re.sub(r"VEVO$", "", perf, flags=re.IGNORECASE).strip()
    return perf, cleaned


def fetch_lyrics(title: str, performer: str = ""):
    artist, track = split_artist_title(title, performer)
    headers = {"User-Agent": "tg-media-bot/1.0"}

    # 1. Exact lookup on lrclib.net
    if artist and track:
        try:
            r = requests.get(
                "https://lrclib.net/api/get",
                params={"artist_name": artist, "track_name": track},
                timeout=10,
                headers=headers,
            )
            if r.ok:
                data = r.json()
                lyrics = (data.get("plainLyrics") or "").strip()
                if lyrics:
                    label = f"{data.get('artistName') or artist} — {data.get('trackName') or track}"
                    return lyrics, label
        except Exception:
            pass

    # 2. Search on lrclib.net
    queries = []
    if artist and track:
        queries.append(f"{artist} {track}")
    if track:
        queries.append(track)
    for q in queries:
        try:
            r = requests.get(
                "https://lrclib.net/api/search",
                params={"q": q},
                timeout=10,
                headers=headers,
            )
            if r.ok:
                items = r.json()
                if isinstance(items, list):
                    for item in items:
                        lyrics = (item.get("plainLyrics") or "").strip()
                        if lyrics:
                            a = (item.get("artistName") or artist or "").strip()
                            t = (item.get("trackName") or track or "").strip()
                            label = f"{a} — {t}" if a else t
                            return lyrics, label
        except Exception:
            pass

    # 3. Fallback: lyrics.ovh
    if artist and track:
        try:
            url = f"https://api.lyrics.ovh/v1/{quote(artist)}/{quote(track)}"
            r = requests.get(url, timeout=10, headers=headers)
            if r.ok:
                lyrics = (r.json().get("lyrics") or "").strip()
                if lyrics:
                    return lyrics, f"{artist} — {track}"
        except Exception:
            pass

    return None, None


def send_long_text(chat_id: int, text: str, reply_to_message_id: int = None):
    chunk_size = 3900
    parts = []
    cur = text
    while len(cur) > chunk_size:
        split_at = cur.rfind("\n", 0, chunk_size)
        if split_at <= 0:
            split_at = chunk_size
        parts.append(cur[:split_at].strip())
        cur = cur[split_at:].strip()
    if cur:
        parts.append(cur)

    for idx, part in enumerate(parts):
        if idx == 0 and reply_to_message_id:
            try:
                bot.send_message(chat_id, part, reply_to_message_id=reply_to_message_id)
                continue
            except Exception:
                pass
        bot.send_message(chat_id, part)


# ---------------------------------------------------------------------------
# Search & YouTube playlist helpers
# ---------------------------------------------------------------------------

def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text or "").strip()


def format_ytdlp_error(err) -> str:
    msg = strip_ansi(str(err))
    msg = re.sub(r"\s+", " ", msg).strip()
    if "403" in msg and "forbidden" in msg.lower():
        return (
            "HTTP Error 403: Forbidden. "
            "YouTube отклонил запрос — попробуй позже или обнови yt-dlp (/admin → Сервер)."
        )
    return msg[:200]


def _is_403_error(err: Exception) -> bool:
    msg = strip_ansi(str(err)).lower()
    return "http error 403" in msg or ("403" in msg and "forbidden" in msg)


def _is_youtube_query(query: str) -> bool:
    q = (query or "").strip().lower()
    return q.startswith("ytsearch") or "youtube.com" in q or "youtu.be" in q


def _get_cookies_file() -> str:
    env_path = os.environ.get("YTDLP_COOKIES", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path
    space_path = DATA_DIR / "cookies.txt"
    if space_path.is_file():
        return str(space_path)
    default_path = _SCRIPT_DIR / "cookies.txt"
    if default_path.is_file():
        return str(default_path)
    return ""


def build_ydl_opts(base_opts: dict, player_client: str = None, disable_cache: bool = False) -> dict:
    opts = dict(base_opts)
    opts.setdefault("no_color", True)
    cookies = _get_cookies_file()
    if cookies and "cookiefile" not in opts:
        opts["cookiefile"] = cookies
    if disable_cache:
        opts["cachedir"] = False
    if player_client:
        ea = dict(opts.get("extractor_args") or {})
        yt_args = dict(ea.get("youtube") or {})
        yt_args["player_client"] = [player_client]
        ea["youtube"] = yt_args
        opts["extractor_args"] = ea
    return opts


def _clear_tmpdir_files(tmpdir: str):
    if not tmpdir or not os.path.isdir(tmpdir):
        return
    for name in os.listdir(tmpdir):
        path = os.path.join(tmpdir, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except Exception:
            pass


def ydl_extract_info_with_fallback(query: str, ydl_opts: dict, download: bool = True, tmpdir: str = None):
    try:
        opts = build_ydl_opts(ydl_opts)
        with YoutubeDL(opts) as ydl:
            return ydl.extract_info(query, download=download)
    except Exception as first_err:
        if not (_is_403_error(first_err) and _is_youtube_query(query)):
            raise
        last_err = first_err
        for client in YOUTUBE_FALLBACK_CLIENTS:
            try:
                _clear_tmpdir_files(tmpdir)
                retry_opts = build_ydl_opts(ydl_opts, player_client=client, disable_cache=True)
                with YoutubeDL(retry_opts) as ydl:
                    return ydl.extract_info(query, download=download)
            except Exception as retry_err:
                if _is_403_error(retry_err):
                    last_err = retry_err
                print(f"yt-dlp fallback client={client} failed: {strip_ansi(str(retry_err))[:160]}", flush=True)
                continue
        raise last_err


def search_music(query: str, limit: int = 5):
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "socket_timeout": 20,
    }
    info = ydl_extract_info_with_fallback(f"ytsearch{limit}:{query}", ydl_opts, download=False)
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
    info = ydl_extract_info_with_fallback(target, ydl_opts, download=False)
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
# File, thumbnail & ffmpeg conversion helpers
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


def probe_duration(fpath: Path):
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(fpath),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return float(res.stdout.strip())
    except Exception:
        return None


def prepare_thumbnail(tmpdir: str, info: dict):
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

    if src.suffix.lower() in (".jpg", ".jpeg") and 0 < src.stat().st_size <= MAX_THUMB_BYTES:
        return src
    return None


def convert_to_video_note(src: Path, out: Path, start: float = None, end: float = None):
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", str(src)]

    dur = MAX_VIDEO_NOTE_SEC
    if start is not None and end is not None:
        dur = min(MAX_VIDEO_NOTE_SEC, max(0.5, end - start))
    cmd += ["-t", f"{dur:.2f}"]

    cmd += [
        "-vf",
        f"crop='min(iw,ih)':'min(iw,ih)',scale={VIDEO_NOTE_SIZE}:{VIDEO_NOTE_SIZE}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "27",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=180)
    actual_dur = probe_duration(out) or dur
    return min(int(round(actual_dur)), MAX_VIDEO_NOTE_SEC)


def convert_to_voice(src: Path, out: Path, start: float = None, end: float = None):
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += ["-i", str(src)]
    if start is not None and end is not None:
        dur = max(0.5, end - start)
        cmd += ["-t", f"{dur:.2f}"]
    cmd += [
        "-vn",
        "-c:a",
        "libopus",
        "-b:a",
        "64k",
        "-vbr",
        "on",
        "-compression_level",
        "6",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=120)
    return probe_duration(out)


def convert_to_gif(src: Path, out: Path, start: float = None, end: float = None):
    dur = MAX_GIF_SEC
    if start is not None and end is not None:
        dur = min(MAX_GIF_SEC, max(0.5, end - start))
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if start is not None and start > 0:
        cmd += ["-ss", f"{start:.2f}"]
    cmd += [
        "-i",
        str(src),
        "-t",
        f"{dur:.2f}",
        "-an",
        "-vf",
        "fps=15,scale='min(480,iw)':-2:flags=lanczos",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=180)
    actual_dur = probe_duration(out) or dur
    return min(int(round(actual_dur)), MAX_GIF_SEC)


def clip_video_file(src: Path, out: Path, start: float, end: float):
    dur = max(0.5, end - start)
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{start:.2f}",
        "-i",
        str(src),
        "-t",
        f"{dur:.2f}",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "25",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=240)
    return probe_duration(out) or dur


def clip_audio_file(src: Path, out: Path, start: float, end: float):
    dur = max(0.5, end - start)
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-ss",
        f"{start:.2f}",
        "-i",
        str(src),
        "-t",
        f"{dur:.2f}",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=120)
    return probe_duration(out) or dur


# ---------------------------------------------------------------------------
# File converter helpers (2.1: PDF, JPG, compression, MP3, GIF/video)
# ---------------------------------------------------------------------------

MAX_PDF_PAGES = 30
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif", ".avif", ".tif", ".tiff", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp"}
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".ogg", ".opus", ".flac", ".aac", ".wma"}


def _parse_jpeg_info(data: bytes):
    """Return (width, height, components) for a baseline/progressive JPEG, or None."""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    i = 2
    n = len(data)
    while i < n:
        while i < n and data[i] != 0xFF:
            i += 1
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(data[i:i + 2], "big")
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2):
            if seg_len < 8:
                return None
            h = int.from_bytes(data[i + 3:i + 5], "big")
            w = int.from_bytes(data[i + 5:i + 7], "big")
            comp = data[i + 7]
            if w > 0 and h > 0 and comp in (1, 3, 4):
                return w, h, comp
            return None
        i += seg_len
    return None


def build_pdf_from_jpegs(jpegs: list) -> bytes:
    """Build a valid PDF 1.4 containing one JPEG image per page (stdlib only)."""
    objects = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    pages_placeholder_idx = add_obj(b"")  # 1-based id = 1
    page_ids = []

    for img_bytes in jpegs:
        info = _parse_jpeg_info(img_bytes)
        if not info:
            continue
        img_w, img_h, comp = info
        # Fit page nicely within A4 portrait/landscape bounds (points)
        max_w, max_h = (842.0, 595.0) if img_w > img_h else (595.0, 842.0)
        scale = min(max_w / img_w, max_h / img_h, 1.0)
        page_w = round(img_w * scale, 2)
        page_h = round(img_h * scale, 2)

        if comp == 1:
            cs = b"/DeviceGray"
        elif comp == 4:
            cs = b"/DeviceCMYK"
        else:
            cs = b"/DeviceRGB"

        img_header = (
            f"<< /Type /XObject /Subtype /Image /Width {img_w} /Height {img_h} "
            f"/ColorSpace {cs.decode('ascii')} /BitsPerComponent 8 "
            f"/Filter /DCTDecode /Length {len(img_bytes)} >>\nstream\n"
        ).encode("ascii")
        img_obj_id = add_obj(img_header + img_bytes + b"\nendstream")

        content = f"q {page_w} 0 0 {page_h} 0 0 cm /Im0 Do Q\n".encode("ascii")
        content_obj_id = add_obj(
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream"
        )

        page_obj_id = add_obj(
            (
                f"<< /Type /Page /Parent {pages_placeholder_idx} 0 R "
                f"/MediaBox [0 0 {page_w} {page_h}] "
                f"/Resources << /XObject << /Im0 {img_obj_id} 0 R >> >> "
                f"/Contents {content_obj_id} 0 R >>"
            ).encode("ascii")
        )
        page_ids.append(page_obj_id)

    if not page_ids:
        raise ValueError("Не удалось распознать ни одного изображения для PDF.")

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[pages_placeholder_idx - 1] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>"
    ).encode("ascii")
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder_idx} 0 R >>".encode("ascii"))

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def convert_image_to_jpg(src: Path, out: Path, quality: int = 3, max_side: int = 0):
    """Convert any ffmpeg-supported image (JPG/PNG/WEBP/HEIC/AVIF/BMP/GIF) to baseline JPG."""
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-frames:v", "1"]
    if max_side > 0:
        cmd += ["-vf", f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease"]
    cmd += ["-pix_fmt", "yuvj420p", "-q:v", str(quality), str(out)]
    subprocess.run(cmd, check=True, timeout=60)


def convert_to_mp3(src: Path, out: Path, bitrate: str = "192k"):
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src),
        "-vn",
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=180)
    return probe_duration(out)


def compress_video_file(src: Path, out: Path):
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src),
        "-vf", "scale='min(1280,iw)':-2",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "28",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "96k",
        "-movflags", "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=300)
    return probe_duration(out)


def convert_animation_to_mp4(src: Path, out: Path):
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(src),
        "-vf", "scale='trunc(iw/2)*2':'trunc(ih/2)*2'",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True, timeout=180)
    return probe_duration(out)


def _download_tg_file_to(file_id: str, dest_dir: str, stem: str = "src", fallback_ext: str = ".bin"):
    tg_file = bot.get_file(file_id)
    fsize = getattr(tg_file, "file_size", None) or 0
    if fsize and fsize > MAX_GET_FILE_BYTES:
        raise ValueError("Файл больше 20 МБ (лимит загрузки Telegram Bot API).")
    data = bot.download_file(tg_file.file_path)
    ext = Path(tg_file.file_path).suffix.lower() or fallback_ext
    out = Path(dest_dir) / f"{stem}{ext}"
    out.write_bytes(data)
    return out


def _pdf_collect_keyboard(count: int):
    kb = types.InlineKeyboardMarkup(row_width=2)
    if count > 0:
        kb.row(types.InlineKeyboardButton(f"📄 Собрать PDF ({count})", callback_data="pdf:build"))
        kb.row(
            types.InlineKeyboardButton("🗑 Очистить", callback_data="pdf:clear"),
            types.InlineKeyboardButton("✖ Отмена", callback_data="pdf:cancel"),
        )
    else:
        kb.row(types.InlineKeyboardButton("✖ Отмена", callback_data="pdf:cancel"))
    return kb


def convert_and_send_pdf(chat_id: int, status_msg_id: int, file_ids: list, filename: str = "document.pdf"):
    if not file_ids:
        safe_edit_text(chat_id, status_msg_id, "Нет изображений для сборки PDF.")
        return
    updater = ProgressUpdater(chat_id, status_msg_id)
    try:
        with tempfile.TemporaryDirectory(prefix="tgpdf_") as tmpdir:
            jpegs = []
            total = len(file_ids)
            for idx, fid in enumerate(file_ids, start=1):
                updater.set_text(f"Скачиваю и готовлю фото {idx}/{total}...", force=(idx == 1))
                src = _download_tg_file_to(fid, tmpdir, stem=f"in_{idx}", fallback_ext=".jpg")
                data = src.read_bytes()
                if _parse_jpeg_info(data):
                    jpegs.append(data)
                else:
                    jpg_path = Path(tmpdir) / f"conv_{idx}.jpg"
                    convert_image_to_jpg(src, jpg_path, quality=3, max_side=2000)
                    jpegs.append(jpg_path.read_bytes())

            updater.set_text("Собираю PDF...", force=True)
            pdf_bytes = build_pdf_from_jpegs(jpegs)
            if len(pdf_bytes) > MAX_BYTES:
                jpegs_small = []
                for idx, fid in enumerate(file_ids, start=1):
                    src = _download_tg_file_to(fid, tmpdir, stem=f"sm_{idx}", fallback_ext=".jpg")
                    jpg_path = Path(tmpdir) / f"sm_conv_{idx}.jpg"
                    convert_image_to_jpg(src, jpg_path, quality=7, max_side=1400)
                    jpegs_small.append(jpg_path.read_bytes())
                pdf_bytes = build_pdf_from_jpegs(jpegs_small)
            if len(pdf_bytes) > MAX_BYTES:
                safe_edit_text(chat_id, status_msg_id, "PDF получился больше 50 МБ — уменьши количество фото.")
                return

            out_path = Path(tmpdir) / filename
            out_path.write_bytes(pdf_bytes)
            updater.set_text("Отправляю PDF в Telegram...", force=True)
            with open(out_path, "rb") as f:
                bot.send_document(
                    chat_id,
                    f,
                    visible_file_name=filename,
                    caption=f"Готово: {len(jpegs)} стр. • {format_bytes(len(pdf_bytes))}",
                    timeout=180,
                )
            safe_delete_message(chat_id, status_msg_id)
            db_log_event("download", "converter")
    except Exception as e:
        db_log_event("error", "converter", str(e))
        safe_edit_text(chat_id, status_msg_id, f"Не удалось собрать PDF: {str(e)[:200]}")


def convert_and_send_jpg(chat_id: int, status_msg_id: int, file_id: str, compress: bool = False):
    updater = ProgressUpdater(chat_id, status_msg_id)
    try:
        with tempfile.TemporaryDirectory(prefix="tgimg_") as tmpdir:
            updater.set_text("Скачиваю изображение...", force=True)
            src = _download_tg_file_to(file_id, tmpdir, stem="img", fallback_ext=".bin")
            orig_size = src.stat().st_size
            out = Path(tmpdir) / ("compressed.jpg" if compress else "converted.jpg")
            updater.set_text("Сжимаю изображение..." if compress else "Конвертирую в JPG...", force=True)
            convert_image_to_jpg(src, out, quality=7 if compress else 2, max_side=1280 if compress else 0)
            new_size = out.stat().st_size
            if new_size > MAX_BYTES:
                safe_edit_text(chat_id, status_msg_id, "Файл после обработки превышает 50 МБ.")
                return
            if compress and orig_size > 0:
                saved = max(0, int(round((1 - new_size / orig_size) * 100)))
                caption = f"Сжато: {format_bytes(orig_size)} → {format_bytes(new_size)} (−{saved}%)"
            else:
                caption = f"JPG • {format_bytes(new_size)}"
            updater.set_text("Отправляю фото...", force=True)
            with open(out, "rb") as f:
                bot.send_photo(chat_id, f, caption=caption, timeout=120)
            safe_delete_message(chat_id, status_msg_id)
            db_log_event("download", "converter")
    except Exception as e:
        db_log_event("error", "converter", str(e))
        safe_edit_text(chat_id, status_msg_id, f"Не удалось обработать изображение: {str(e)[:200]}")


def convert_and_send_mp3(chat_id: int, status_msg_id: int, file_id: str, filename: str = ""):
    updater = ProgressUpdater(chat_id, status_msg_id)
    try:
        with tempfile.TemporaryDirectory(prefix="tgmp3_") as tmpdir:
            updater.set_text("Скачиваю файл...", force=True)
            src = _download_tg_file_to(file_id, tmpdir, stem="media", fallback_ext=".mp4")
            out = Path(tmpdir) / "audio.mp3"
            updater.set_text("Конвертирую в MP3...", force=True)
            dur = convert_to_mp3(src, out, bitrate="192k")
            if out.stat().st_size > MAX_BYTES:
                convert_to_mp3(src, out, bitrate="128k")
            if out.stat().st_size > MAX_BYTES:
                safe_edit_text(chat_id, status_msg_id, "MP3 получился больше 50 МБ.")
                return
            title = Path(filename).stem if filename else "audio"
            updater.set_text("Отправляю MP3...", force=True)
            with open(out, "rb") as f:
                bot.send_audio(
                    chat_id,
                    f,
                    title=title[:64],
                    duration=int(round(dur)) if dur else None,
                    caption=f"MP3 • {format_bytes(out.stat().st_size)}",
                    timeout=180,
                )
            safe_delete_message(chat_id, status_msg_id)
            db_log_event("download", "converter")
    except Exception as e:
        db_log_event("error", "converter", str(e))
        safe_edit_text(chat_id, status_msg_id, f"Не удалось конвертировать в MP3: {str(e)[:200]}")


def convert_and_send_compressed_video(chat_id: int, status_msg_id: int, file_id: str):
    updater = ProgressUpdater(chat_id, status_msg_id)
    try:
        with tempfile.TemporaryDirectory(prefix="tgcvid_") as tmpdir:
            updater.set_text("Скачиваю видео...", force=True)
            src = _download_tg_file_to(file_id, tmpdir, stem="vid", fallback_ext=".mp4")
            orig_size = src.stat().st_size
            out = Path(tmpdir) / "compressed.mp4"
            updater.set_text("Сжимаю видео (это может занять время)...", force=True)
            dur = compress_video_file(src, out)
            new_size = out.stat().st_size
            if new_size > MAX_BYTES:
                safe_edit_text(chat_id, status_msg_id, "Видео после сжатия всё равно больше 50 МБ.")
                return
            saved = max(0, int(round((1 - new_size / orig_size) * 100))) if orig_size > 0 else 0
            caption = f"Сжато: {format_bytes(orig_size)} → {format_bytes(new_size)}" + (f" (−{saved}%)" if saved > 0 else "")
            updater.set_text("Отправляю видео...", force=True)
            with open(out, "rb") as f:
                bot.send_video(
                    chat_id,
                    f,
                    duration=int(round(dur)) if dur else None,
                    supports_streaming=True,
                    caption=caption,
                    timeout=240,
                )
            safe_delete_message(chat_id, status_msg_id)
            db_log_event("download", "converter")
    except Exception as e:
        db_log_event("error", "converter", str(e))
        safe_edit_text(chat_id, status_msg_id, f"Не удалось сжать видео: {str(e)[:200]}")


def convert_and_send_mp4_from_gif(chat_id: int, status_msg_id: int, file_id: str):
    updater = ProgressUpdater(chat_id, status_msg_id)
    try:
        with tempfile.TemporaryDirectory(prefix="tgg2m_") as tmpdir:
            updater.set_text("Скачиваю GIF...", force=True)
            src = _download_tg_file_to(file_id, tmpdir, stem="anim", fallback_ext=".mp4")
            out = Path(tmpdir) / "video.mp4"
            updater.set_text("Конвертирую в MP4...", force=True)
            dur = convert_animation_to_mp4(src, out)
            if out.stat().st_size > MAX_BYTES:
                safe_edit_text(chat_id, status_msg_id, "Файл после конвертации больше 50 МБ.")
                return
            updater.set_text("Отправляю видео...", force=True)
            with open(out, "rb") as f:
                bot.send_video(
                    chat_id,
                    f,
                    duration=int(round(dur)) if dur else None,
                    supports_streaming=True,
                    caption=f"MP4 • {format_bytes(out.stat().st_size)}",
                    timeout=180,
                )
            safe_delete_message(chat_id, status_msg_id)
            db_log_event("download", "converter")
    except Exception as e:
        db_log_event("error", "converter", str(e))
        safe_edit_text(chat_id, status_msg_id, f"Не удалось конвертировать GIF: {str(e)[:200]}")


def youtube_video_format(quality: str) -> str:
    h = quality if quality in ("360", "720", "1080") else "720"
    return (
        f"bestvideo[ext=mp4][vcodec^=avc1][height<={h}]+bestaudio[ext=m4a]"
        f"/best[ext=mp4][height<={h}]"
        f"/bestvideo[height<={h}]+bestaudio"
        f"/best[height<={h}]/best"
    )


def platform_video_format(platform: str, quality: str = "720") -> str:
    if platform in ("tiktok", "instagram"):
        return "best[ext=mp4]/best"
    return youtube_video_format(quality)


def fetch_source_file(tmpdir: str, url: str = None, platform: str = None, file_id: str = None, prefer_audio: bool = False, updater: ProgressUpdater = None):
    """Download source media either from Telegram file_id (<=19MB) or via yt-dlp."""
    if file_id:
        try:
            tg_file = bot.get_file(file_id)
            fsize = getattr(tg_file, "file_size", None) or 0
            if fsize and fsize <= MAX_GET_FILE_BYTES:
                if updater:
                    updater.set_text("Получаю файл из Telegram...", force=True)
                data = bot.download_file(tg_file.file_path)
                ext = Path(tg_file.file_path).suffix or (".mp3" if prefer_audio else ".mp4")
                out = Path(tmpdir) / f"tg_src{ext}"
                out.write_bytes(data)
                if out.stat().st_size > 0:
                    return out, {}
        except Exception:
            pass

    if not url:
        return None, {}

    outtmpl = os.path.join(tmpdir, "src_%(id)s.%(ext)s")
    if prefer_audio:
        fmt = "bestaudio/best"
    else:
        fmt = platform_video_format(platform or detect_platform(url) or "youtube", "720")

    ydl_opts = {
        "outtmpl": outtmpl,
        "format": fmt,
        "merge_output_format": "mp4" if not prefer_audio else None,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
        "max_filesize": MAX_BYTES,
    }
    if prefer_audio:
        ydl_opts.pop("merge_output_format", None)
    if updater:
        ydl_opts["progress_hooks"] = [updater.hook]

    info = ydl_extract_info_with_fallback(url, ydl_opts, download=True, tmpdir=tmpdir)
    if info and "entries" in info and info["entries"]:
        info = info["entries"][0]

    preferred = (".mp3", ".m4a", ".opus", ".ogg", ".webm") if prefer_audio else (".mp4", ".mkv", ".webm", ".mov")
    fpath = find_downloaded_file(tmpdir, preferred)
    return fpath, (info or {})


def send_cached_if_available(
    chat_id: int,
    status_id: int,
    cache_key: str,
    url: str = None,
    platform: str = None,
    show_captions: bool = True,
) -> bool:
    cached = db_get_file(cache_key)
    if not cached:
        return False
    try:
        kind = cached["kind"]
        cap = (cached["title"] or None) if show_captions else None
        if kind == "video":
            bot.send_chat_action(chat_id, "upload_video")
            kb = build_video_actions_markup(url=url, platform=platform, file_id=cached["file_id"], cache_key=cache_key)
            bot.send_video(
                chat_id,
                cached["file_id"],
                caption=cap,
                duration=cached["duration"] or None,
                supports_streaming=True,
                reply_markup=kb,
                timeout=120,
            )
        elif kind == "animation":
            bot.send_chat_action(chat_id, "upload_video")
            bot.send_animation(
                chat_id,
                cached["file_id"],
                caption=cap,
                duration=cached["duration"] or None,
                timeout=120,
            )
        elif kind == "video_note":
            bot.send_chat_action(chat_id, "record_video_note")
            bot.send_video_note(
                chat_id,
                cached["file_id"],
                duration=cached["duration"] or None,
                length=VIDEO_NOTE_SIZE,
                timeout=120,
            )
        elif kind == "voice":
            bot.send_chat_action(chat_id, "upload_voice")
            bot.send_voice(
                chat_id,
                cached["file_id"],
                caption=cap,
                duration=cached["duration"] or None,
                timeout=120,
            )
        else:
            bot.send_chat_action(chat_id, "upload_audio")
            kb = build_audio_actions_markup(
                title=cached["title"],
                performer=cached["performer"],
                url=url,
                file_id=cached["file_id"],
                cache_key=cache_key,
            )
            bot.send_audio(
                chat_id,
                cached["file_id"],
                title=cached["title"] or None,
                performer=cached["performer"] or None,
                duration=cached["duration"] or None,
                reply_markup=kb,
                timeout=120,
            )
        db_inc_counter("cache_hits")
        db_log_event("cache_hit", platform or (detect_platform(url) if url else "cache"))
        if status_id:
            safe_delete_message(chat_id, status_id)
        return True
    except Exception:
        db_delete_file(cache_key)
        return False


# ---------------------------------------------------------------------------
# Downloaders & converters
# ---------------------------------------------------------------------------

def download_and_send_video(
    chat_id: int,
    status_id: int,
    url: str,
    platform: str,
    quality: str = "720",
    show_captions: bool = True,
):
    norm_url = normalize_cache_url(url)
    cache_key = f"v:{platform}:{quality}:{norm_url}"
    if send_cached_if_available(
        chat_id, status_id, cache_key, url=url, platform=platform, show_captions=show_captions
    ):
        return

    label = f"Скачиваю видео ({quality}p)..." if platform == "youtube" else "Скачиваю видео..."
    updater = ProgressUpdater(chat_id, status_id, prefix=label)
    tmpdir = tempfile.mkdtemp(prefix="tgdl_v_")
    try:
        outtmpl = os.path.join(tmpdir, "%(title).60s.%(ext)s")
        fmt = platform_video_format(platform, quality)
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
        info = ydl_extract_info_with_fallback(url, ydl_opts, download=True, tmpdir=tmpdir)
        if info and "entries" in info and info["entries"]:
            info = info["entries"][0]

        fpath = find_downloaded_file(tmpdir, (".mp4", ".mkv", ".webm", ".mov"))
        if not fpath:
            updater.stop()
            db_inc_counter("downloads_err")
            db_log_event("dl_err", platform, "other")
            safe_edit_text(chat_id, status_id, "Не удалось скачать видео.")
            return

        if fpath.stat().st_size > MAX_BYTES:
            updater.stop()
            db_inc_counter("downloads_err")
            db_log_event("dl_err", platform, "too_large")
            hint = " Попробуй выбрать качество ниже (360p/720p) или аудио." if platform == "youtube" else ""
            safe_edit_text(
                chat_id,
                status_id,
                f"Файл больше 50 МБ, Telegram не позволит отправить его ботом.{hint}",
            )
            return

        title = ((info or {}).get("title") or "").strip()[:200]
        duration = (info or {}).get("duration")
        width = (info or {}).get("width")
        height = (info or {}).get("height")

        updater.set_text("Отправляю видео в Telegram...", force=True)
        updater.stop()
        bot.send_chat_action(chat_id, "upload_video")
        kb = build_video_actions_markup(url=url, platform=platform, cache_key=cache_key)
        with open(fpath, "rb") as f:
            sent = bot.send_video(
                chat_id,
                f,
                caption=(title or None) if show_captions else None,
                duration=int(duration) if duration else None,
                width=int(width) if width else None,
                height=int(height) if height else None,
                supports_streaming=True,
                reply_markup=kb,
                timeout=180,
            )
        if sent and getattr(sent, "video", None) and sent.video.file_id:
            fid = sent.video.file_id
            db_set_file(cache_key, "video", fid, title=title or None, duration=duration)
            # Update inline buttons with file_id so conversions can avoid re-downloading
            try:
                kb_with_fid = build_video_actions_markup(
                    url=url, platform=platform, file_id=fid, cache_key=cache_key
                )
                bot.edit_message_reply_markup(chat_id, sent.message_id, reply_markup=kb_with_fid)
            except Exception:
                pass
        db_inc_counter("downloads_ok")
        db_log_event("dl_ok", platform)
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        db_inc_counter("downloads_err")
        db_log_event("dl_err", platform, classify_error(e))
        msg = strip_ansi(str(e))
        if "File is larger than max-filesize" in msg:
            hint = " Попробуй выбрать качество ниже (360p/720p) или аудио." if platform == "youtube" else ""
            text = f"Файл больше 50 МБ, Telegram не позволит отправить его ботом.{hint}"
        else:
            text = f"Ошибка при скачивании видео: {format_ytdlp_error(e)}"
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
    add_buttons: bool = True,
    show_covers: bool = True,
) -> bool:
    if not cache_key:
        if is_search:
            cache_key = f"a:search:{target.strip().lower()}"
        else:
            cache_key = f"a:url:{normalize_cache_url(target)}"

    plat = "search" if is_search else (detect_platform(target) or "audio")
    cached = db_get_file(cache_key)
    if cached:
        try:
            bot.send_chat_action(chat_id, "upload_audio")
            kb = (
                build_audio_actions_markup(
                    title=cached["title"],
                    performer=cached["performer"],
                    url=None if is_search else target,
                    file_id=cached["file_id"],
                    cache_key=cache_key,
                )
                if add_buttons
                else None
            )
            bot.send_audio(
                chat_id,
                cached["file_id"],
                title=cached["title"] or None,
                performer=cached["performer"] or None,
                duration=cached["duration"] or None,
                reply_markup=kb,
                timeout=120,
            )
            db_inc_counter("cache_hits")
            db_log_event("cache_hit", plat)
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
            "writethumbnail": bool(show_covers),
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
        info = ydl_extract_info_with_fallback(query, ydl_opts, download=True, tmpdir=tmpdir)
        if info and "entries" in info and info["entries"]:
            info = info["entries"][0]

        fpath = find_downloaded_file(tmpdir, (".mp3", ".m4a", ".opus", ".ogg", ".webm"))
        if not fpath:
            db_inc_counter("downloads_err")
            db_log_event("dl_err", plat, "other")
            if updater:
                updater.stop()
                safe_edit_text(chat_id, status_id, "Не удалось скачать аудио.")
            return False

        if fpath.stat().st_size > MAX_BYTES:
            db_inc_counter("downloads_err")
            db_log_event("dl_err", plat, "too_large")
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

        thumb_path = prepare_thumbnail(tmpdir, info) if show_covers else None

        if updater:
            updater.set_text("Отправляю аудио в Telegram...", force=True)
            updater.stop()

        bot.send_chat_action(chat_id, "upload_audio")
        kb = (
            build_audio_actions_markup(
                title=title,
                performer=performer,
                url=None if is_search else target,
                cache_key=cache_key,
            )
            if add_buttons
            else None
        )
        with open(fpath, "rb") as af:
            kwargs = {
                "title": title or None,
                "performer": performer or None,
                "duration": int(duration) if duration else None,
                "reply_markup": kb,
                "timeout": 180,
            }
            if thumb_path and thumb_path.exists():
                with open(thumb_path, "rb") as tf:
                    kwargs[THUMB_PARAM] = tf
                    sent = bot.send_audio(chat_id, af, **kwargs)
            else:
                sent = bot.send_audio(chat_id, af, **kwargs)

        if sent and getattr(sent, "audio", None) and sent.audio.file_id:
            fid = sent.audio.file_id
            db_set_file(
                cache_key,
                "audio",
                fid,
                title=title or None,
                performer=performer or None,
                duration=duration,
            )
            if add_buttons:
                try:
                    kb_with_fid = build_audio_actions_markup(
                        title=title,
                        performer=performer,
                        url=None if is_search else target,
                        file_id=fid,
                        cache_key=cache_key,
                    )
                    bot.edit_message_reply_markup(chat_id, sent.message_id, reply_markup=kb_with_fid)
                except Exception:
                    pass

        db_inc_counter("downloads_ok")
        db_log_event("dl_ok", plat)
        if delete_status and status_id:
            safe_delete_message(chat_id, status_id)
        return True
    except Exception as e:
        db_inc_counter("downloads_err")
        db_log_event("dl_err", plat, classify_error(e))
        if updater:
            updater.stop()
            safe_edit_text(chat_id, status_id, f"Ошибка при скачивании аудио: {format_ytdlp_error(e)}")
        return False
    finally:
        if updater:
            updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_video_note(
    chat_id: int,
    status_id: int,
    url: str = None,
    platform: str = None,
    file_id: str = None,
    start: float = None,
    end: float = None,
):
    is_clip = start is not None and end is not None
    cache_key = None
    if url and not is_clip:
        cache_key = f"vn:{normalize_cache_url(url)}"
        if send_cached_if_available(chat_id, status_id, cache_key, url=url, platform=platform):
            return

    updater = ProgressUpdater(chat_id, status_id, prefix="Готовлю кружочек...")
    tmpdir = tempfile.mkdtemp(prefix="tgdl_vn_")
    try:
        src, info = fetch_source_file(
            tmpdir, url=url, platform=platform, file_id=file_id, prefer_audio=False, updater=updater
        )
        if not src or not src.exists():
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Не удалось получить видео для кружочка.")
            return

        updater.set_text("Обрезаю 1:1 и конвертирую в кружочек...", force=True)
        out = Path(tmpdir) / "video_note.mp4"
        dur = convert_to_video_note(src, out, start=start, end=end)

        if not out.exists() or out.stat().st_size == 0:
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Не удалось конвертировать видео в кружочек.")
            return

        if out.stat().st_size > MAX_BYTES:
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Кружочек получился больше 50 МБ.")
            return

        updater.set_text("Отправляю кружочек...", force=True)
        updater.stop()
        bot.send_chat_action(chat_id, "record_video_note")
        with open(out, "rb") as f:
            sent = bot.send_video_note(
                chat_id,
                f,
                duration=int(dur) if dur else None,
                length=VIDEO_NOTE_SIZE,
                timeout=180,
            )
        if cache_key and sent and getattr(sent, "video_note", None) and sent.video_note.file_id:
            db_set_file(
                cache_key,
                "video_note",
                sent.video_note.file_id,
                title=((info or {}).get("title") or "")[:100] or None,
                duration=dur,
            )
        db_inc_counter("clips_ok" if is_clip else "downloads_ok")
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        db_inc_counter("downloads_err")
        safe_edit_text(chat_id, status_id, f"Ошибка при создании кружочка: {format_ytdlp_error(e)}")
    finally:
        updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_voice(
    chat_id: int,
    status_id: int,
    url: str = None,
    platform: str = None,
    file_id: str = None,
    start: float = None,
    end: float = None,
    prefer_audio: bool = True,
):
    is_clip = start is not None and end is not None
    cache_key = None
    if url and not is_clip:
        cache_key = f"vo:{normalize_cache_url(url)}"
        if send_cached_if_available(chat_id, status_id, cache_key, url=url, platform=platform):
            return

    updater = ProgressUpdater(chat_id, status_id, prefix="Готовлю голосовое...")
    tmpdir = tempfile.mkdtemp(prefix="tgdl_vo_")
    try:
        src, info = fetch_source_file(
            tmpdir, url=url, platform=platform, file_id=file_id, prefer_audio=prefer_audio, updater=updater
        )
        if not src or not src.exists():
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Не удалось получить аудио для голосового.")
            return

        updater.set_text("Конвертирую в голосовое (OGG/Opus)...", force=True)
        out = Path(tmpdir) / "voice.ogg"
        dur = convert_to_voice(src, out, start=start, end=end)

        if not out.exists() or out.stat().st_size == 0:
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Не удалось конвертировать в голосовое.")
            return

        if out.stat().st_size > MAX_BYTES:
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Голосовое получилось больше 50 МБ.")
            return

        title = ((info or {}).get("title") or "").strip()[:100]
        updater.set_text("Отправляю голосовое...", force=True)
        updater.stop()
        bot.send_chat_action(chat_id, "upload_voice")
        with open(out, "rb") as f:
            sent = bot.send_voice(
                chat_id,
                f,
                duration=int(dur) if dur else None,
                timeout=180,
            )
        if cache_key and sent and getattr(sent, "voice", None) and sent.voice.file_id:
            db_set_file(cache_key, "voice", sent.voice.file_id, title=title or None, duration=dur)
        db_inc_counter("clips_ok" if is_clip else "downloads_ok")
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        db_inc_counter("downloads_err")
        safe_edit_text(chat_id, status_id, f"Ошибка при создании голосового: {format_ytdlp_error(e)}")
    finally:
        updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_gif(
    chat_id: int,
    status_id: int,
    url: str = None,
    platform: str = None,
    file_id: str = None,
    start: float = None,
    end: float = None,
):
    is_clip = start is not None and end is not None
    cache_key = None
    plat = platform or (detect_platform(url) if url else "gif")
    if url and not is_clip:
        cache_key = f"g:{plat}:{normalize_cache_url(url)}"
        if send_cached_if_available(chat_id, status_id, cache_key, url=url, platform=plat):
            return

    updater = ProgressUpdater(chat_id, status_id, prefix="Готовлю GIF...")
    tmpdir = tempfile.mkdtemp(prefix="tgdl_g_")
    try:
        src, info = fetch_source_file(
            tmpdir, url=url, platform=platform, file_id=file_id, prefer_audio=False, updater=updater
        )
        if not src or not src.exists():
            updater.stop()
            db_inc_counter("downloads_err")
            db_log_event("dl_err", plat, "other")
            safe_edit_text(chat_id, status_id, "Не удалось получить видео для GIF.")
            return

        updater.set_text(f"Конвертирую в GIF (без звука, до {MAX_GIF_SEC}с)...", force=True)
        out = Path(tmpdir) / "anim.mp4"
        dur = convert_to_gif(src, out, start=start, end=end)
        if not out.exists() or out.stat().st_size > MAX_BYTES:
            updater.stop()
            db_inc_counter("downloads_err")
            db_log_event("dl_err", plat, "too_large")
            safe_edit_text(chat_id, status_id, "Не удалось создать GIF (или файл > 50 МБ).")
            return

        updater.set_text("Отправляю GIF в Telegram...", force=True)
        updater.stop()
        bot.send_chat_action(chat_id, "upload_video")
        title = ((info or {}).get("title") or "").strip()[:120]
        with open(out, "rb") as f:
            sent = bot.send_animation(
                chat_id,
                f,
                duration=dur,
                timeout=180,
            )
        if cache_key and sent and getattr(sent, "animation", None) and sent.animation.file_id:
            db_set_file(cache_key, "animation", sent.animation.file_id, title=title or None, duration=dur)
        db_inc_counter("downloads_ok")
        db_log_event("dl_ok", plat)
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        db_inc_counter("downloads_err")
        db_log_event("dl_err", plat, classify_error(e))
        safe_edit_text(chat_id, status_id, f"Ошибка при создании GIF: {format_ytdlp_error(e)}")
    finally:
        updater.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


def download_and_send_clip(
    chat_id: int,
    status_id: int,
    url: str,
    platform: str,
    start: float,
    end: float,
    mode: str = "video",
):
    if mode == "vnote":
        download_and_send_video_note(chat_id, status_id, url=url, platform=platform, start=start, end=end)
        return
    if mode == "voice":
        download_and_send_voice(
            chat_id, status_id, url=url, platform=platform, start=start, end=end, prefer_audio=True
        )
        return
    if mode == "gif":
        download_and_send_gif(chat_id, status_id, url=url, platform=platform, start=start, end=end)
        return

    is_audio = mode == "audio"
    label = f"Вырезаю {'аудио' if is_audio else 'видео'} {format_duration(start)}–{format_duration(end)}..."
    updater = ProgressUpdater(chat_id, status_id, prefix=label)
    tmpdir = tempfile.mkdtemp(prefix="tgdl_cl_")
    try:
        src, info = fetch_source_file(
            tmpdir, url=url, platform=platform, prefer_audio=is_audio, updater=updater
        )
        if not src or not src.exists():
            updater.stop()
            db_inc_counter("downloads_err")
            safe_edit_text(chat_id, status_id, "Не удалось скачать исходный файл для обрезки.")
            return

        updater.set_text(f"Обрезаю {format_duration(start)}–{format_duration(end)}...", force=True)
        title = ((info or {}).get("title") or "clip").strip()[:100]
        caption = f"{title} ({format_duration(start)}–{format_duration(end)})"

        if is_audio:
            out = Path(tmpdir) / "clip.mp3"
            dur = clip_audio_file(src, out, start, end)
            if not out.exists() or out.stat().st_size > MAX_BYTES:
                updater.stop()
                db_inc_counter("downloads_err")
                safe_edit_text(chat_id, status_id, "Не удалось сохранить фрагмент аудио (возможно > 50 МБ).")
                return
            updater.set_text("Отправляю аудио-фрагмент...", force=True)
            updater.stop()
            bot.send_chat_action(chat_id, "upload_audio")
            with open(out, "rb") as f:
                bot.send_audio(
                    chat_id,
                    f,
                    title=caption,
                    performer=((info or {}).get("artist") or (info or {}).get("uploader") or "")[:100] or None,
                    duration=int(dur) if dur else None,
                    timeout=180,
                )
        else:
            out = Path(tmpdir) / "clip.mp4"
            dur = clip_video_file(src, out, start, end)
            if not out.exists() or out.stat().st_size > MAX_BYTES:
                updater.stop()
                db_inc_counter("downloads_err")
                safe_edit_text(chat_id, status_id, "Не удалось сохранить фрагмент видео (возможно > 50 МБ).")
                return
            updater.set_text("Отправляю видео-фрагмент...", force=True)
            updater.stop()
            bot.send_chat_action(chat_id, "upload_video")
            with open(out, "rb") as f:
                bot.send_video(
                    chat_id,
                    f,
                    caption=caption,
                    duration=int(dur) if dur else None,
                    supports_streaming=True,
                    timeout=180,
                )
        db_inc_counter("clips_ok")
        safe_delete_message(chat_id, status_id)
    except Exception as e:
        updater.stop()
        db_inc_counter("downloads_err")
        safe_edit_text(chat_id, status_id, f"Ошибка при обрезке: {format_ytdlp_error(e)}")
    finally:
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
            add_buttons=False,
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
# FIFO Download Queue with real-time position notifications (Termux friendly)
# ---------------------------------------------------------------------------

class DownloadQueue:
    def __init__(self):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue = deque()
        self._active = None
        self._next_id = 1
        self._worker_started = False

    def _ensure_worker(self):
        if not self._worker_started:
            self._worker_started = True
            t = threading.Thread(target=self._loop, daemon=True)
            t.start()

    def _describe_task(self, task: dict) -> dict:
        fn_name = getattr(task["fn"], "__name__", "task")
        label_map = {
            "download_and_send_video": "Видео",
            "download_and_send_audio": "Аудио (MP3)",
            "download_and_send_video_note": "Кружочек",
            "download_and_send_voice": "Голосовое",
            "download_and_send_gif": "GIF",
            "download_and_send_clip": "Обрезка",
            "download_playlist_tracks": "Плейлист",
        }
        target = ""
        if task["args"]:
            first = task["args"][0]
            if isinstance(first, str):
                target = first[:80]
        return {
            "id": task["id"],
            "kind": label_map.get(fn_name, fn_name),
            "target": target,
            "user_id": task.get("user_id"),
            "chat_id": task.get("chat_id"),
            "enqueued_at": task.get("enqueued_at", int(time.time())),
        }

    def _write_state_snapshot(self):
        """Must be called while holding self._lock."""
        data = {
            "updated_at": int(time.time()),
            "active": self._describe_task(self._active) if self._active else None,
            "waiting_count": len(self._queue),
            "waiting": [self._describe_task(t) for t in list(self._queue)[:20]],
        }
        try:
            tmp = QUEUE_STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(QUEUE_STATE_PATH)
        except Exception:
            pass

    def user_pending_count(self, user_id) -> int:
        if user_id is None:
            return 0
        count = 0
        if self._active and self._active.get("user_id") == user_id:
            count += 1
        for t in self._queue:
            if t.get("user_id") == user_id:
                count += 1
        return count

    def enqueue(self, chat_id: int, status_id: int, fn, *args, user_id=None) -> int:
        with self._cond:
            self._ensure_worker()
            if user_id is not None and not is_admin(user_id):
                pending = self.user_pending_count(user_id)
                if pending >= MAX_USER_QUEUE:
                    safe_edit_text(
                        chat_id,
                        status_id,
                        f"У тебя уже {pending} задач(и) в очереди (лимит: {MAX_USER_QUEUE}).\n"
                        "Дождись завершения текущей загрузки и попробуй снова.",
                    )
                    return -1

            task = {
                "id": self._next_id,
                "chat_id": chat_id,
                "status_id": status_id,
                "user_id": user_id,
                "fn": fn,
                "args": args,
                "enqueued_at": int(time.time()),
            }
            self._next_id += 1
            self._queue.append(task)
            pos = len(self._queue)
            busy = self._active is not None
            self._write_state_snapshot()
            self._cond.notify()

        if busy or pos > 1:
            safe_edit_text(
                chat_id,
                status_id,
                f"Очередь занята.\nВаша позиция в очереди: #{pos}\nПожалуйста, подождите...",
            )
        return pos

    def _notify_positions(self, items):
        for idx, item in enumerate(items, start=1):
            safe_edit_text(
                item["chat_id"],
                item["status_id"],
                f"Очередь продвинулась.\nВаша позиция в очереди: #{idx}\nПожалуйста, подождите...",
            )

    def _loop(self):
        while True:
            with self._cond:
                while not self._queue:
                    self._active = None
                    self._write_state_snapshot()
                    self._cond.wait()
                task = self._queue.popleft()
                self._active = task
                self._write_state_snapshot()
                remaining = list(self._queue)
            if remaining:
                threading.Thread(
                    target=self._notify_positions,
                    args=(remaining,),
                    daemon=True,
                ).start()
            try:
                task["fn"](task["chat_id"], task["status_id"], *task["args"])
            except Exception as e:
                print(f"queue task error: {e}", flush=True)
            finally:
                with self._cond:
                    self._active = None
                    self._write_state_snapshot()

    def size(self):
        with self._lock:
            return len(self._queue), self._active is not None


DL_QUEUE = DownloadQueue()


def run_task(chat_id: int, status_id: int, fn, *args, user_id=None):
    return DL_QUEUE.enqueue(chat_id, status_id, fn, *args, user_id=user_id)


# ---------------------------------------------------------------------------
# Async non-download handlers (Spotify, playlists, search, lyrics)
# ---------------------------------------------------------------------------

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


def handle_lyrics_request(chat_id: int, reply_to_message_id: int, title: str, performer: str):
    db_inc_counter("lyrics_requests")
    lyrics, label = fetch_lyrics(title, performer)
    if not lyrics:
        try:
            bot.send_message(
                chat_id,
                f"Текст песни не найден: {clean_track_title(title)}",
                reply_to_message_id=reply_to_message_id,
            )
        except Exception:
            bot.send_message(chat_id, f"Текст песни не найден: {clean_track_title(title)}")
        return
    header = f"Текст песни: {label}\n\n"
    send_long_text(chat_id, header + lyrics, reply_to_message_id=reply_to_message_id)


# ---------------------------------------------------------------------------
# Menus (link options, clip options, stats, admin panel)
# ---------------------------------------------------------------------------

def send_short_video_options(m, url: str, platform: str, title: str):
    key = store_action({"url": url, "platform": platform})
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Видео", callback_data=f"mv:{key}"),
        types.InlineKeyboardButton("Аудио", callback_data=f"ma:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton("Кружочек", callback_data=f"mn:{key}"),
        types.InlineKeyboardButton("Голосовое", callback_data=f"mo:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton("GIF (без звука)", callback_data=f"mg:{key}"),
        types.InlineKeyboardButton("Обрезать (таймкод)", callback_data=f"mc:{key}"),
    )
    bot.reply_to(m, f"{title} — что сделать?", reply_markup=kb)


def send_youtube_options(m, url: str):
    key = store_action({"url": url, "platform": "youtube"})
    list_id = get_youtube_list_id(url)
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        types.InlineKeyboardButton("360p", callback_data=f"yv:360:{key}"),
        types.InlineKeyboardButton("720p", callback_data=f"yv:720:{key}"),
        types.InlineKeyboardButton("1080p", callback_data=f"yv:1080:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton("Аудио (MP3)", callback_data=f"ya:{key}"),
        types.InlineKeyboardButton("Голосовое", callback_data=f"mo:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton("Кружочек", callback_data=f"mn:{key}"),
        types.InlineKeyboardButton("GIF (без звука)", callback_data=f"mg:{key}"),
    )
    kb.add(types.InlineKeyboardButton("Обрезать (таймкод)", callback_data=f"mc:{key}"))
    if list_id:
        kb.add(types.InlineKeyboardButton(f"Весь плейлист (до {MAX_PLAYLIST_ITEMS})", callback_data=f"ypl:{key}"))
    bot.reply_to(m, "YouTube — выбери формат и качество:", reply_markup=kb)


def send_clip_options(chat_id: int, url: str, platform: str, start: float, end: float, reply_to_message_id: int = None):
    dur = end - start
    key = store_action({"url": url, "platform": platform, "start": start, "end": end})
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Видео", callback_data=f"cl:video:{key}"),
        types.InlineKeyboardButton("Аудио (MP3)", callback_data=f"cl:audio:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton("Кружочек (до 60с)", callback_data=f"cl:vnote:{key}"),
        types.InlineKeyboardButton("Голосовое", callback_data=f"cl:voice:{key}"),
    )
    kb.add(
        types.InlineKeyboardButton(f"GIF (до {MAX_GIF_SEC}с)", callback_data=f"cl:gif:{key}"),
        types.InlineKeyboardButton("Отмена", callback_data="cancel"),
    )
    note = "\n(Кружочек будет обрезан до 60 сек.)" if dur > MAX_VIDEO_NOTE_SEC else ""
    text = f"Отрезок: {format_duration(start)}–{format_duration(end)} ({format_duration(dur)}){note}\nВыбери формат:"
    if reply_to_message_id:
        bot.send_message(chat_id, text, reply_to_message_id=reply_to_message_id, reply_markup=kb)
    else:
        bot.send_message(chat_id, text, reply_markup=kb)


def build_settings_view(user_id: int):
    us = db_get_user_settings(user_id)
    q = us["yt_quality"]
    mode_labels = {"ask": "Спрашивать", "video": "Сразу видео", "audio": "Сразу MP3"}
    mode_label = mode_labels.get(us["auto_mode"], "Спрашивать")
    cap_label = "ВКЛ" if us["show_captions"] else "ВЫКЛ"
    cov_label = "ВКЛ" if us["show_covers"] else "ВЫКЛ"
    text = (
        "Личные настройки\n\n"
        f"Качество YouTube по умолчанию: {q}p\n"
        f"При отправке ссылки: {mode_label}\n"
        f"Подписи к видео: {cap_label}\n"
        f"Обложки у MP3: {cov_label}"
    )
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.add(
        types.InlineKeyboardButton(f"{'✓ ' if q == '360' else ''}360p", callback_data="set:q:360"),
        types.InlineKeyboardButton(f"{'✓ ' if q == '720' else ''}720p", callback_data="set:q:720"),
        types.InlineKeyboardButton(f"{'✓ ' if q == '1080' else ''}1080p", callback_data="set:q:1080"),
    )
    kb.add(
        types.InlineKeyboardButton(f"{'✓ ' if us['auto_mode'] == 'ask' else ''}Меню", callback_data="set:m:ask"),
        types.InlineKeyboardButton(f"{'✓ ' if us['auto_mode'] == 'video' else ''}Авто видео", callback_data="set:m:video"),
        types.InlineKeyboardButton(f"{'✓ ' if us['auto_mode'] == 'audio' else ''}Авто MP3", callback_data="set:m:audio"),
    )
    kb.add(
        types.InlineKeyboardButton(f"Подписи: {cap_label}", callback_data="set:t:cap"),
        types.InlineKeyboardButton(f"Обложки: {cov_label}", callback_data="set:t:cov"),
    )
    kb.add(types.InlineKeyboardButton("Закрыть", callback_data="cancel"))
    return text, kb


def _fmt_hit_rate(hits: int, ok: int, err: int) -> str:
    total = hits + ok
    pct = (hits / total * 100.0) if total > 0 else 0.0
    return f"{hits} кэш / {ok} загр / {err} ош (hit rate: {pct:.0f}%)"


def format_analytics_text() -> str:
    an = db_analytics()
    lines = [
        "Аналитика бота",
        "",
        f"За 24 ч: {_fmt_hit_rate(*an['rate_24h'])}",
        f"За 7 дн: {_fmt_hit_rate(*an['rate_7d'])}",
        f"Всего:   {_fmt_hit_rate(*an['rate_all'])}",
    ]
    if an["platforms_24h"]:
        lines.append("")
        lines.append("Платформы (24 ч):")
        for plat, cnt in an["platforms_24h"][:8]:
            lines.append(f"  • {plat}: {cnt}")
    if an["platforms_all"]:
        lines.append("")
        lines.append("Платформы (всего):")
        for plat, cnt in an["platforms_all"][:8]:
            lines.append(f"  • {plat}: {cnt}")
    if an["top_errors"]:
        lines.append("")
        lines.append("Топ ошибок (7 дн):")
        for code, cnt in an["top_errors"]:
            lines.append(f"  • {ERROR_LABELS.get(code, code)}: {cnt}")
    elif not an["platforms_all"]:
        lines.append("")
        lines.append("События начнут собираться после новых загрузок.")
    return "\n".join(lines)


def is_alerts_enabled() -> bool:
    return db_get_setting("admin_alerts", "1") == "1"


def set_alerts_enabled(enabled: bool):
    db_set_setting("admin_alerts", "1" if enabled else "0")


def format_stats_text(detailed: bool = False) -> str:
    st = db_stats()
    q_len, active = DL_QUEUE.size()
    counts = st["counts"]
    lines = [
        "Статистика бота",
        "",
        f"Кэш (cache.db): {st['total_cached']} записей ({format_bytes(st['db_size'])})",
        f"  • Аудио: {counts.get('audio', 0)}",
        f"  • Видео: {counts.get('video', 0)}",
        f"  • GIF: {counts.get('animation', 0)}",
        f"  • Кружочки: {counts.get('video_note', 0)}",
        f"  • Голосовые: {counts.get('voice', 0)}",
        f"Очередь: {q_len} в ожидании" + (" • идёт загрузка" if active else " • свободна"),
    ]
    if detailed:
        wl_state = "ВКЛ" if st["whitelist_enabled"] else "ВЫКЛ"
        al_state = "ВКЛ" if is_alerts_enabled() else "ВЫКЛ"
        hits_all = st["cache_hits"]
        ok_all = st["downloads_ok"]
        hit_rate = (hits_all / (hits_all + ok_all) * 100.0) if (hits_all + ok_all) > 0 else 0.0
        lines += [
            "",
            f"Аптайм: {format_uptime(time.time() - BOT_START_TIME)}",
            f"Вайтлист: {wl_state} (пользователей: {st['whitelist_count']})",
            f"Алерты админу: {al_state}",
            f"Уникальных пользователей: {st['total_users']}",
            f"Попаданий в кэш: {hits_all} (hit rate: {hit_rate:.0f}%)",
            f"Успешных загрузок: {ok_all} (ошибок: {st['downloads_err']})",
            f"Обрезок/клипов: {st['clips_ok']}",
            f"Запросов текстов: {st['lyrics_requests']}",
        ]
    return "\n".join(lines)


def build_admin_panel():
    wl_on = is_whitelist_enabled()
    al_on = is_alerts_enabled()
    st = db_stats()
    q_len, active = DL_QUEUE.size()
    text = (
        "Админ-панель\n\n"
        f"Вайтлист: {'ВКЛ' if wl_on else 'ВЫКЛ'} ({st['whitelist_count']} чел.)\n"
        f"Алерты: {'ВКЛ' if al_on else 'ВЫКЛ'}\n"
        f"Кэш: {st['total_cached']} ({format_bytes(st['db_size'])})\n"
        f"Очередь: {q_len}" + (" (активна)" if active else "") + f" • лимит/юзер: {MAX_USER_QUEUE}\n"
        f"Пользователей: {st['total_users']}\n"
        f"Аптайм: {format_uptime(time.time() - BOT_START_TIME)}\n"
        f"Версия: {BOT_VERSION}"
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton(
            f"Вайтлист: {'ВЫКЛ' if wl_on else 'ВКЛ'}",
            callback_data="adm:wl_toggle",
        ),
        types.InlineKeyboardButton(
            f"Алерты: {'ВЫКЛ' if al_on else 'ВКЛ'}",
            callback_data="adm:alerts_toggle",
        ),
    )
    kb.add(
        types.InlineKeyboardButton("Статистика", callback_data="adm:stats"),
        types.InlineKeyboardButton("Аналитика", callback_data="adm:analytics"),
    )
    kb.add(
        types.InlineKeyboardButton("+ В вайтлист", callback_data="adm:wl_add"),
        types.InlineKeyboardButton("Список вайтлиста", callback_data="adm:wl_list"),
    )
    kb.add(
        types.InlineKeyboardButton("Последние юзеры", callback_data="adm:users"),
        types.InlineKeyboardButton("Очистить кэш", callback_data="adm:clear_confirm"),
    )
    kb.add(
        types.InlineKeyboardButton("Рассылка всем", callback_data="adm:broadcast"),
        types.InlineKeyboardButton("Сервер (телефон)", callback_data="adm:server"),
    )
    kb.add(
        types.InlineKeyboardButton("Обновить", callback_data="adm:home"),
        types.InlineKeyboardButton("Закрыть", callback_data="cancel"),
    )
    return text, kb


def build_server_panel():
    kb = types.InlineKeyboardMarkup(row_width=2)
    if server_utils is None:
        kb.add(types.InlineKeyboardButton("Назад", callback_data="adm:home"))
        return "Модуль server_utils.py не найден.", kb

    port_raw = os.environ.get("PANEL_PORT") or server_utils.read_env_file().get("PANEL_PORT") or "8080"
    try:
        panel_port = int(str(port_raw).strip())
    except ValueError:
        panel_port = 8080

    st = server_utils.get_full_status(panel_port)
    dev = st.get("device", {})
    bat = st.get("battery", {})
    mem = st.get("memory", {})
    disk = st.get("disk", {})
    sys_info = st.get("system", {})
    net = st.get("network", {})
    git = st.get("git", {})
    svc = st.get("services", {})

    lines = [
        f"Сервер: {dev.get('model', 'Redmi 9A')} ({dev.get('os', 'Android')})",
        "",
    ]

    if bat.get("available"):
        bat_line = f"Батарея: {bat.get('percentage', '?')}%"
        bat_status = bat.get("status", "")
        if bat_status:
            status_map = {
                "CHARGING": "заряжается",
                "FULL": "заряжена",
                "DISCHARGING": "от батареи",
                "NOT_CHARGING": "не заряжается",
            }
            bat_line += f" ({status_map.get(bat_status, bat_status.lower())})"
        if bat.get("temperature") is not None:
            bat_line += f", {bat['temperature']} °C"
        lines.append(bat_line)

    if mem.get("available"):
        lines.append(
            f"RAM: {format_bytes(mem.get('used_bytes', 0))} / {format_bytes(mem.get('total_bytes', 0))} ({mem.get('percent', 0)}%)"
        )

    lines.append(
        f"Диск свободно: {format_bytes(disk.get('free_bytes', 0))} из {format_bytes(disk.get('total_bytes', 0))}"
    )

    if sys_info.get("uptime_sec") is not None:
        lines.append(f"Аптайм системы: {format_uptime(sys_info['uptime_sec'])}")

    lines += [
        "",
        f"Веб-панель: {net.get('panel_url', 'неизвестно')}",
        f"SSH: {net.get('ssh_cmd', 'неизвестно')}",
        "",
        "Сервисы:",
        f"  bot: {'OK' if svc.get('bot') else ('ПАУЗА' if svc.get('bot_paused') else 'ВЫКЛ')}",
        f"  deploy: {'OK' if svc.get('deploy') else 'ВЫКЛ'}",
        f"  panel: {'OK' if svc.get('panel') else 'ВЫКЛ'}",
        f"  sshd: {'OK' if svc.get('sshd') else 'ВЫКЛ'}",
        "",
        f"Код: HEAD {git.get('commit', '?')} / работает {git.get('running_commit', '?')}",
    ]

    kb.add(
        types.InlineKeyboardButton("Перезапустить бота", callback_data="adm:srv_restart"),
        types.InlineKeyboardButton("Обновить с GitHub", callback_data="adm:srv_update"),
    )
    kb.add(
        types.InlineKeyboardButton("Обновить yt-dlp", callback_data="adm:srv_ytdlp"),
    )
    kb.add(
        types.InlineKeyboardButton("Логи бота", callback_data="adm:srv_logs:bot"),
        types.InlineKeyboardButton("Логи деплоя", callback_data="adm:srv_logs:deploy"),
    )
    kb.add(
        types.InlineKeyboardButton("Обновить", callback_data="adm:server"),
        types.InlineKeyboardButton("Назад", callback_data="adm:home"),
    )
    return "\n".join(lines), kb


def build_whitelist_view():
    rows = db_whitelist_list()
    kb = types.InlineKeyboardMarkup(row_width=1)
    if not rows:
        text = "Вайтлист пуст.\nАдмин всегда имеет доступ."
    else:
        lines = [f"Вайтлист ({len(rows)}):"]
        for r in rows[:20]:
            uid = r["user_id"]
            label_parts = [str(uid)]
            if r["username"]:
                label_parts.append(f"@{r['username']}")
            elif r["first_name"]:
                label_parts.append(r["first_name"])
            if r["note"]:
                label_parts.append(f"({r['note']})")
            label = " ".join(label_parts)
            lines.append(f"• {label}")
            kb.add(types.InlineKeyboardButton(f"Удалить {uid}", callback_data=f"adm:wl_del:{uid}"))
        text = "\n".join(lines)
    kb.add(
        types.InlineKeyboardButton("+ Добавить ID", callback_data="adm:wl_add"),
        types.InlineKeyboardButton("Назад", callback_data="adm:home"),
    )
    return text, kb


def build_recent_users_view():
    users = db_recent_users(10)
    kb = types.InlineKeyboardMarkup(row_width=1)
    if not users:
        text = "Пока нет пользователей."
    else:
        lines = ["Последние пользователи:"]
        for u in users:
            uid = u["user_id"]
            in_wl = db_whitelist_contains(uid)
            mark = " [WL]" if in_wl else (" [ADMIN]" if is_admin(uid) else "")
            name = f"@{u['username']}" if u["username"] else (u["first_name"] or str(uid))
            lines.append(f"• {name} (id {uid}) — {u['requests_count']} запр.{mark}")
            if not is_admin(uid):
                if in_wl:
                    kb.add(
                        types.InlineKeyboardButton(
                            f"Убрать из WL: {uid}",
                            callback_data=f"adm:wl_del:{uid}",
                        )
                    )
                else:
                    kb.add(
                        types.InlineKeyboardButton(
                            f"Добавить в WL: {uid}",
                            callback_data=f"adm:wl_quick_add:{uid}",
                        )
                    )
        text = "\n".join(lines)
    kb.add(types.InlineKeyboardButton("Назад", callback_data="adm:home"))
    return text, kb


def prompt_broadcast_confirm(chat_id: int, from_chat_id=None, source_msg_id=None, text_body=None, reply_to_message_id=None):
    recipients = db_all_user_ids(exclude_id=ADMIN_ID)
    if not recipients:
        bot.send_message(chat_id, "Нет пользователей для рассылки (кроме тебя).", reply_to_message_id=reply_to_message_id)
        return
    payload = {}
    if text_body is not None:
        payload["text"] = text_body
    else:
        payload["from_chat_id"] = from_chat_id
        payload["message_id"] = source_msg_id
    key = store_action(payload)
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("Отправить всем", callback_data=f"adm:bc_send:{key}"),
        types.InlineKeyboardButton("Отмена", callback_data="cancel"),
    )
    preview = f"Отправить это сообщение всем пользователям ({len(recipients)} чел., кроме тебя)?"
    if text_body is not None:
        snippet = text_body if len(text_body) <= 500 else text_body[:500] + "…"
        preview = f"{preview}\n\nТекст:\n{snippet}"
    bot.send_message(chat_id, preview, reply_markup=kb, reply_to_message_id=reply_to_message_id)


def _send_broadcast_item(target_id: int, payload: dict):
    if "text" in payload:
        bot.send_message(target_id, payload["text"])
    else:
        bot.copy_message(target_id, payload["from_chat_id"], payload["message_id"])


def run_broadcast(admin_chat_id: int, status_msg_id: int, payload: dict):
    recipients = db_all_user_ids(exclude_id=ADMIN_ID)
    total = len(recipients)
    if total == 0:
        safe_edit_text(admin_chat_id, status_msg_id, "Нет пользователей для рассылки (кроме тебя).")
        return

    sent = 0
    blocked = 0
    failed = 0
    last_update = time.time()

    for idx, target_id in enumerate(recipients, start=1):
        try:
            _send_broadcast_item(target_id, payload)
            sent += 1
        except telebot.apihelper.ApiTelegramException as e:
            if e.error_code == 429:
                retry_after = 3
                try:
                    params = (e.result_json or {}).get("parameters") or {}
                    retry_after = int(params.get("retry_after", 3))
                except Exception:
                    pass
                time.sleep(max(1, min(retry_after, 60)))
                try:
                    _send_broadcast_item(target_id, payload)
                    sent += 1
                except Exception:
                    failed += 1
            elif e.error_code == 403:
                blocked += 1
            else:
                desc = str(e).lower()
                if "chat not found" in desc or "blocked" in desc or "deactivated" in desc:
                    blocked += 1
                else:
                    failed += 1
        except Exception:
            failed += 1

        now = time.time()
        if idx < total and (now - last_update) >= PROGRESS_INTERVAL:
            safe_edit_text(
                admin_chat_id,
                status_msg_id,
                f"Рассылка: {idx}/{total}\nДоставлено: {sent} | Недоступны: {blocked} | Ошибки: {failed}",
            )
            last_update = now

        time.sleep(0.05)

    safe_edit_text(
        admin_chat_id,
        status_msg_id,
        (
            f"Рассылка завершена ({total} чел.).\n"
            f"Доставлено: {sent}\n"
            f"Заблокировали/недоступны: {blocked}\n"
            f"Ошибки: {failed}"
        ),
    )


# ---------------------------------------------------------------------------
# Telegram command & message handlers
# ---------------------------------------------------------------------------

@bot.message_handler(commands=["start", "help"])
def cmd_start(m):
    if m.from_user:
        db_touch_user(m.from_user)
    if not is_allowed(m.from_user.id if m.from_user else None) and not is_group_chat(m.chat):
        bot.reply_to(
            m,
            f"Доступ к боту ограничен (включён вайтлист).\nВаш ID: {m.from_user.id if m.from_user else '?'}",
        )
        return
    bot.reply_to(m, HELP_TEXT)


@bot.message_handler(commands=["stats"])
def cmd_stats(m):
    if not check_message_access(m, notify_in_group=True):
        return
    detailed = is_admin(m.from_user.id if m.from_user else None)
    bot.reply_to(m, format_stats_text(detailed=detailed))


@bot.message_handler(commands=["settings"])
def cmd_settings(m):
    if not check_message_access(m, notify_in_group=True):
        return
    uid = m.from_user.id if m.from_user else None
    if uid is None:
        return
    text, kb = build_settings_view(uid)
    bot.reply_to(m, text, reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("set:"))
def on_settings_callback(c):
    if not check_callback_access(c):
        return
    uid = c.from_user.id if c.from_user else None
    if uid is None:
        bot.answer_callback_query(c.id)
        return
    parts = c.data.split(":", 2)
    if len(parts) == 3:
        _, kind, val = parts
        us = db_get_user_settings(uid)
        if kind == "q" and val in ("360", "720", "1080"):
            db_set_user_setting(uid, "yt_quality", val)
        elif kind == "m" and val in ("ask", "video", "audio"):
            db_set_user_setting(uid, "auto_mode", val)
        elif kind == "t" and val == "cap":
            db_set_user_setting(uid, "show_captions", not us["show_captions"])
        elif kind == "t" and val == "cov":
            db_set_user_setting(uid, "show_covers", not us["show_covers"])
    bot.answer_callback_query(c.id, "Сохранено")
    text, kb = build_settings_view(uid)
    safe_edit_text(c.message.chat.id, c.message.message_id, text, reply_markup=kb)


@bot.message_handler(commands=["clearcache"])
def cmd_clearcache(m):
    uid = m.from_user.id if m.from_user else None
    if not is_admin(uid):
        if not is_group_chat(m.chat):
            bot.reply_to(m, "Неизвестная команда. Напиши /help для списка возможностей.")
        return
    deleted = db_clear_cache()
    bot.reply_to(m, f"Кэш очищен. Удалено записей: {deleted}.\nТекущий размер cache.db: {format_bytes(get_db_size_bytes())}")


@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    uid = m.from_user.id if m.from_user else None
    if not is_admin(uid):
        if not is_group_chat(m.chat):
            bot.reply_to(m, "Неизвестная команда. Напиши /help для списка возможностей.")
        return
    text, kb = build_admin_panel()
    bot.reply_to(m, text, reply_markup=kb)


@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(m):
    uid = m.from_user.id if m.from_user else None
    if not is_admin(uid):
        if not is_group_chat(m.chat):
            bot.reply_to(m, "Неизвестная команда. Напиши /help для списка возможностей.")
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        prompt_broadcast_confirm(m.chat.id, text_body=parts[1].strip(), reply_to_message_id=m.message_id)
        return
    if m.reply_to_message:
        prompt_broadcast_confirm(
            m.chat.id,
            from_chat_id=m.chat.id,
            source_msg_id=m.reply_to_message.message_id,
            reply_to_message_id=m.reply_to_message.message_id,
        )
        return
    set_user_state(uid, {"type": "broadcast", "chat_id": m.chat.id})
    bot.send_message(
        m.chat.id,
        "Отправь сообщение для рассылки всем пользователям (текст, фото, видео, голосовое и т.д.).\nДля отмены отправь /cancel",
        reply_markup=types.ForceReply(selective=True),
    )


@bot.message_handler(commands=["audio"])
def cmd_audio(m):
    if not check_message_access(m, notify_in_group=True):
        return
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


@bot.message_handler(commands=["clip"])
def cmd_clip(m):
    if not check_message_access(m, notify_in_group=True):
        return
    text = m.text or ""
    match = URL_RE.search(text)
    if not match:
        bot.reply_to(m, "Использование: /clip <ссылка> 0:30-1:00")
        return
    url = clean_url(match.group(0))
    platform = detect_platform(url)
    if not platform:
        bot.reply_to(m, "Эта ссылка не поддерживается.")
        return

    rest = text.replace(match.group(0), " ")
    rng = parse_time_range(rest)
    if not rng:
        bot.reply_to(
            m,
            "Укажи отрезок времени, например:\n/clip <ссылка> 0:30-1:00",
        )
        return
    start, end = rng
    if end - start > MAX_CLIP_SEC:
        bot.reply_to(m, f"Максимальная длина обрезки: {format_duration(MAX_CLIP_SEC)}.")
        return
    send_clip_options(m.chat.id, url, platform, start, end, reply_to_message_id=m.message_id)


@bot.message_handler(commands=["music"])
def cmd_music(m):
    if not check_message_access(m, notify_in_group=True):
        return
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


# ---------------------------------------------------------------------------
# Callback handlers
# ---------------------------------------------------------------------------

@bot.callback_query_handler(func=lambda c: c.data == "cancel")
def on_cancel(c):
    bot.answer_callback_query(c.id, "Отменено")
    safe_delete_message(c.message.chat.id, c.message.message_id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("adm:"))
def on_admin_callback(c):
    uid = c.from_user.id if c.from_user else None
    if not is_admin(uid):
        bot.answer_callback_query(c.id)
        return
    data = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id

    if data == "adm:home":
        bot.answer_callback_query(c.id)
        text, kb = build_admin_panel()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:wl_toggle":
        new_state = not is_whitelist_enabled()
        set_whitelist_enabled(new_state)
        bot.answer_callback_query(c.id, f"Вайтлист {'включён' if new_state else 'выключен'}")
        text, kb = build_admin_panel()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:alerts_toggle":
        new_state = not is_alerts_enabled()
        set_alerts_enabled(new_state)
        bot.answer_callback_query(c.id, f"Алерты {'включены' if new_state else 'выключены'}")
        text, kb = build_admin_panel()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:analytics":
        bot.answer_callback_query(c.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Обновить", callback_data="adm:analytics"),
            types.InlineKeyboardButton("Назад", callback_data="adm:home"),
        )
        safe_edit_text(chat_id, msg_id, format_analytics_text(), reply_markup=kb)
    elif data == "adm:stats":
        bot.answer_callback_query(c.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Обновить", callback_data="adm:stats"),
            types.InlineKeyboardButton("Назад", callback_data="adm:home"),
        )
        safe_edit_text(chat_id, msg_id, format_stats_text(detailed=True), reply_markup=kb)
    elif data == "adm:wl_list":
        bot.answer_callback_query(c.id)
        text, kb = build_whitelist_view()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:wl_add":
        bot.answer_callback_query(c.id)
        set_user_state(uid, {"type": "wl_add", "panel_msg_id": msg_id, "chat_id": chat_id})
        bot.send_message(
            chat_id,
            "Отправь Telegram ID пользователя для добавления в вайтлист (можно с заметкой: `123456789 Друг`).\nДля отмены отправь /cancel",
            reply_markup=types.ForceReply(selective=True),
        )
    elif data.startswith("adm:wl_del:"):
        target_id = int(data.split(":", 2)[2])
        removed = db_whitelist_remove(target_id)
        bot.answer_callback_query(c.id, "Удалён из вайтлиста" if removed else "Не найден")
        text, kb = build_whitelist_view()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data.startswith("adm:wl_quick_add:"):
        target_id = int(data.split(":", 2)[2])
        db_whitelist_add(target_id)
        bot.answer_callback_query(c.id, f"{target_id} добавлен в вайтлист")
        text, kb = build_recent_users_view()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:users":
        bot.answer_callback_query(c.id)
        text, kb = build_recent_users_view()
        safe_edit_text(chat_id, msg_id, text, reply_markup=kb)
    elif data == "adm:clear_confirm":
        bot.answer_callback_query(c.id)
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Да, очистить", callback_data="adm:clear_do"),
            types.InlineKeyboardButton("Отмена", callback_data="adm:home"),
        )
        safe_edit_text(chat_id, msg_id, "Точно очистить весь cache.db?", reply_markup=kb)
    elif data == "adm:clear_do":
        deleted = db_clear_cache()
        bot.answer_callback_query(c.id, f"Удалено: {deleted}")
        text, kb = build_admin_panel()
        safe_edit_text(chat_id, msg_id, f"Кэш очищен (удалено {deleted}).\n\n{text}", reply_markup=kb)
    elif data == "adm:broadcast":
        bot.answer_callback_query(c.id)
        set_user_state(uid, {"type": "broadcast", "chat_id": chat_id})
        bot.send_message(
            chat_id,
            "Отправь сообщение для рассылки всем пользователям (текст, фото, видео, голосовое и т.д.).\nДля отмены отправь /cancel",
            reply_markup=types.ForceReply(selective=True),
        )
    elif data == "adm:server":
        bot.answer_callback_query(c.id, "Загружаю статус...")

        def _show_server():
            try:
                text, kb = build_server_panel()
            except Exception as e:
                print(f"build_server_panel error: {e}", flush=True)
                text = f"Ошибка получения статуса сервера:\n{e}"
                kb = types.InlineKeyboardMarkup(row_width=1)
                kb.add(types.InlineKeyboardButton("Назад", callback_data="adm:home"))
            safe_edit_text(chat_id, msg_id, text, reply_markup=kb)

        threading.Thread(target=_show_server, daemon=True).start()
    elif data == "adm:srv_restart":
        if server_utils is None:
            bot.answer_callback_query(c.id, "server_utils.py не найден")
            return
        bot.answer_callback_query(c.id, "Перезапускаю бота...")
        safe_edit_text(chat_id, msg_id, "Перезапускаю бота (2-3 сек)...")
        server_utils.run_server_action("restart_bot", detached=True)
    elif data == "adm:srv_update":
        if server_utils is None:
            bot.answer_callback_query(c.id, "server_utils.py не найден")
            return
        bot.answer_callback_query(c.id, "Проверяю обновления...")
        safe_edit_text(chat_id, msg_id, "Проверяю обновления на GitHub...")

        def _do_update():
            res = server_utils.run_server_action("force_update", detached=True)
            msg_text = res.get("message") if res.get("ok") else f"Ошибка: {res.get('error', 'неизвестно')}"
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("Сервер", callback_data="adm:server"),
                types.InlineKeyboardButton("Админ-панель", callback_data="adm:home"),
            )
            safe_edit_text(chat_id, msg_id, msg_text, reply_markup=kb)

        threading.Thread(target=_do_update, daemon=True).start()
    elif data == "adm:srv_ytdlp":
        if server_utils is None:
            bot.answer_callback_query(c.id, "server_utils.py не найден")
            return
        bot.answer_callback_query(c.id, "Обновляю yt-dlp...")
        safe_edit_text(chat_id, msg_id, "Обновляю yt-dlp (может занять до минуты)...")

        def _do_ytdlp():
            res = server_utils.run_server_action("update_ytdlp", detached=True)
            msg_text = res.get("message") if res.get("ok") else f"Ошибка: {res.get('error', 'неизвестно')}"
            kb = types.InlineKeyboardMarkup(row_width=2)
            kb.add(
                types.InlineKeyboardButton("Сервер", callback_data="adm:server"),
                types.InlineKeyboardButton("Админ-панель", callback_data="adm:home"),
            )
            safe_edit_text(chat_id, msg_id, msg_text, reply_markup=kb)

        threading.Thread(target=_do_ytdlp, daemon=True).start()
    elif data.startswith("adm:srv_logs:"):
        if server_utils is None:
            bot.answer_callback_query(c.id, "server_utils.py не найден")
            return
        src = data.split(":", 2)[2]
        if src not in ("bot", "deploy", "panel"):
            src = "bot"
        bot.answer_callback_query(c.id)
        res = server_utils.get_logs(source=src, lines=40)
        log_text = (res.get("text") or "(пусто)").strip()
        if len(log_text) > 3500:
            log_text = "...\n" + log_text[-3490:]
        title = {"bot": "Логи бота", "deploy": "Логи деплоя", "panel": "Логи панели"}.get(src, "Логи")
        kb = types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            types.InlineKeyboardButton("Обновить", callback_data=f"adm:srv_logs:{src}"),
            types.InlineKeyboardButton("Назад", callback_data="adm:server"),
        )
        safe_edit_text(chat_id, msg_id, f"{title}:\n\n{log_text}", reply_markup=kb)
    elif data.startswith("adm:bc_send:"):
        key = data.split(":", 2)[2]
        payload = get_action(key)
        if not payload:
            bot.answer_callback_query(c.id, "Запрос устарел, создай рассылку заново.")
            safe_edit_text(chat_id, msg_id, "Запрос на рассылку устарел.")
            return
        with CACHE_LOCK:
            ACTION_CACHE.pop(key, None)
        bot.answer_callback_query(c.id, "Рассылка запущена")
        safe_edit_text(chat_id, msg_id, "Рассылка запущена...")
        threading.Thread(
            target=run_broadcast,
            args=(chat_id, msg_id, payload),
            daemon=True,
        ).start()


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith(("pdf:", "fc:")))
def on_converter_callback(c):
    if not check_callback_access(c):
        return
    data = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    uid = c.from_user.id if c.from_user else None

    if data.startswith("pdf:"):
        action = data.split(":", 1)[1]
        state = get_user_state(uid) if uid is not None else None
        items = list(state.get("items") or []) if state and state.get("type") == "pdf_collect" else []
        if action == "cancel":
            if uid is not None:
                pop_user_state(uid)
            bot.answer_callback_query(c.id, "Отменено")
            safe_edit_text(chat_id, msg_id, "Сборка PDF отменена.")
            return
        if action == "clear":
            if uid is not None and state and state.get("type") == "pdf_collect":
                state["items"] = []
                set_user_state(uid, state)
            bot.answer_callback_query(c.id, "Список очищен")
            safe_edit_text(
                chat_id,
                msg_id,
                "Список очищен. Отправь фото (до 30 шт.) и нажми «Собрать PDF».",
                reply_markup=_pdf_collect_keyboard(0),
            )
            return
        if action == "build":
            if not items:
                bot.answer_callback_query(c.id, "Сначала отправь хотя бы одно фото.")
                return
            if uid is not None:
                pop_user_state(uid)
            bot.answer_callback_query(c.id, "Собираю PDF...")
            safe_edit_text(chat_id, msg_id, f"Собираю PDF из {len(items)} фото...")
            run_task(chat_id, msg_id, convert_and_send_pdf, items, "photos.pdf", user_id=uid)
            return
        bot.answer_callback_query(c.id)
        return

    # File converter actions: fc:<op>:<key>
    parts = data.split(":", 2)
    if len(parts) != 3:
        bot.answer_callback_query(c.id, "Некорректная кнопка.")
        return
    _, op, key = parts
    payload = get_action(key)
    if not payload or not isinstance(payload, dict):
        bot.answer_callback_query(c.id, "Кнопка устарела, отправь файл снова.")
        return
    fid = payload.get("file_id")
    fname = payload.get("filename") or ""
    if not fid:
        bot.answer_callback_query(c.id, "Файл недоступен.")
        return

    if op == "pdf_add":
        if uid is None:
            bot.answer_callback_query(c.id)
            return
        state = get_user_state(uid)
        if not state or state.get("type") != "pdf_collect" or state.get("chat_id") != chat_id:
            state = {"type": "pdf_collect", "chat_id": chat_id, "items": []}
        items = state.setdefault("items", [])
        if len(items) >= MAX_PDF_PAGES:
            bot.answer_callback_query(c.id, f"Максимум {MAX_PDF_PAGES} фото в одном PDF.")
            return
        items.append(fid)
        set_user_state(uid, state)
        bot.answer_callback_query(c.id, f"Добавлено в PDF ({len(items)})")
        bot.send_message(
            chat_id,
            f"Добавлено фото #{len(items)} в альбом PDF.\nОтправь ещё фото (до {MAX_PDF_PAGES} шт.) или нажми «Собрать PDF».",
            reply_markup=_pdf_collect_keyboard(len(items)),
        )
        return

    bot.answer_callback_query(c.id)
    if op == "pdf":
        safe_edit_text(chat_id, msg_id, "Готовлю PDF...")
        run_task(chat_id, msg_id, convert_and_send_pdf, [fid], f"{Path(fname).stem or 'photo'}.pdf", user_id=uid)
    elif op == "img_comp":
        safe_edit_text(chat_id, msg_id, "Сжимаю изображение...")
        run_task(chat_id, msg_id, convert_and_send_jpg, fid, True, user_id=uid)
    elif op == "img_jpg":
        safe_edit_text(chat_id, msg_id, "Конвертирую в JPG...")
        run_task(chat_id, msg_id, convert_and_send_jpg, fid, False, user_id=uid)
    elif op == "vid_note":
        safe_edit_text(chat_id, msg_id, "Готовлю кружочек...")
        run_task(chat_id, msg_id, download_and_send_video_note, None, None, fid, user_id=uid)
    elif op == "vid_voice":
        safe_edit_text(chat_id, msg_id, "Готовлю голосовое...")
        run_task(chat_id, msg_id, download_and_send_voice, None, None, fid, None, None, False, user_id=uid)
    elif op == "aud_voice":
        safe_edit_text(chat_id, msg_id, "Готовлю голосовое...")
        run_task(chat_id, msg_id, download_and_send_voice, None, None, fid, None, None, True, user_id=uid)
    elif op == "vid_gif":
        safe_edit_text(chat_id, msg_id, "Готовлю GIF (без звука)...")
        run_task(chat_id, msg_id, download_and_send_gif, None, None, fid, user_id=uid)
    elif op == "vid_mp3":
        safe_edit_text(chat_id, msg_id, "Извлекаю MP3...")
        run_task(chat_id, msg_id, convert_and_send_mp3, fid, fname, user_id=uid)
    elif op == "vid_comp":
        safe_edit_text(chat_id, msg_id, "Ставлю сжатие видео в очередь...")
        run_task(chat_id, msg_id, convert_and_send_compressed_video, fid, user_id=uid)
    elif op == "gif_mp4":
        safe_edit_text(chat_id, msg_id, "Конвертирую GIF в MP4...")
        run_task(chat_id, msg_id, convert_and_send_mp4_from_gif, fid, user_id=uid)


@bot.callback_query_handler(
    func=lambda c: c.data
    and c.data.startswith(("mv:", "ma:", "mn:", "mo:", "mg:", "mc:", "tv:", "ta:", "yv:", "ya:", "ypl:", "yp:", "sp:", "sr:", "vc:", "vv:", "vg:", "av:", "ly:", "cl:"))
)
def on_callback(c):
    if not check_callback_access(c):
        return
    data = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    uid = c.from_user.id if c.from_user else None
    us = db_get_user_settings(uid)

    # YouTube quality selector: yv:<quality>:<key>
    if data.startswith("yv:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            bot.answer_callback_query(c.id, "Некорректная кнопка.")
            return
        _, quality, key = parts
        payload = get_action(key)
        if not payload:
            bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
            return
        url = payload["url"] if isinstance(payload, dict) else payload
        bot.answer_callback_query(c.id)
        safe_edit_text(chat_id, msg_id, f"Скачиваю видео ({quality}p)...")
        run_task(chat_id, msg_id, download_and_send_video, url, "youtube", quality, us["show_captions"], user_id=uid)
        return

    # Clip format selector: cl:<mode>:<key>
    if data.startswith("cl:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            bot.answer_callback_query(c.id, "Некорректная кнопка.")
            return
        _, clip_mode, key = parts
        payload = get_action(key)
        if not payload:
            bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
            return
        bot.answer_callback_query(c.id)
        safe_edit_text(chat_id, msg_id, "Ставлю обрезку в очередь...")
        run_task(
            chat_id,
            msg_id,
            download_and_send_clip,
            payload["url"],
            payload["platform"],
            payload["start"],
            payload["end"],
            clip_mode,
            user_id=uid,
        )
        return

    mode, key = data.split(":", 1)
    payload = get_action(key)
    if not payload:
        bot.answer_callback_query(c.id, "Ссылка устарела, отправь снова.")
        return

    bot.answer_callback_query(c.id)

    # Post-video / post-audio actions (do NOT delete/edit the media message!)
    if mode == "ly":
        title = payload.get("title") or ""
        performer = payload.get("performer") or ""
        threading.Thread(
            target=handle_lyrics_request,
            args=(chat_id, msg_id, title, performer),
            daemon=True,
        ).start()
        return

    if mode == "vc":
        status = bot.send_message(chat_id, "Готовлю кружочек...", reply_to_message_id=msg_id)
        run_task(
            chat_id,
            status.message_id,
            download_and_send_video_note,
            payload.get("url"),
            payload.get("platform"),
            payload.get("file_id"),
            user_id=uid,
        )
        return

    if mode == "vg":
        status = bot.send_message(chat_id, "Готовлю GIF (без звука)...", reply_to_message_id=msg_id)
        run_task(
            chat_id,
            status.message_id,
            download_and_send_gif,
            payload.get("url"),
            payload.get("platform"),
            payload.get("file_id"),
            user_id=uid,
        )
        return

    if mode == "vv":
        status = bot.send_message(chat_id, "Готовлю голосовое...", reply_to_message_id=msg_id)
        run_task(
            chat_id,
            status.message_id,
            download_and_send_voice,
            payload.get("url"),
            payload.get("platform"),
            payload.get("file_id"),
            None,
            None,
            False,
            user_id=uid,
        )
        return

    if mode == "av":
        status = bot.send_message(chat_id, "Готовлю голосовое...", reply_to_message_id=msg_id)
        run_task(
            chat_id,
            status.message_id,
            download_and_send_voice,
            payload.get("url"),
            None,
            payload.get("file_id"),
            None,
            None,
            True,
            user_id=uid,
        )
        return

    # Link menu actions
    url = payload["url"] if isinstance(payload, dict) and "url" in payload else payload
    platform = payload.get("platform") if isinstance(payload, dict) else None

    if mode == "mc":
        if uid is None:
            return
        set_user_state(
            uid,
            {
                "type": "clip_range",
                "url": url,
                "platform": platform or detect_platform(url) or "youtube",
                "chat_id": chat_id,
            },
        )
        bot.send_message(
            chat_id,
            "Отправь отрезок времени в формате `0:30-1:00` (например `0:15-0:45`).\nДля отмены отправь /cancel",
            reply_to_message_id=msg_id,
            reply_markup=types.ForceReply(selective=True),
        )
        return

    if mode == "mv":
        plat = platform or detect_platform(url) or "youtube"
        safe_edit_text(chat_id, msg_id, "Скачиваю видео...")
        run_task(chat_id, msg_id, download_and_send_video, url, plat, us["yt_quality"], us["show_captions"], user_id=uid)
    elif mode == "ma":
        safe_edit_text(chat_id, msg_id, "Скачиваю аудио...")
        run_task(chat_id, msg_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
    elif mode == "mn":
        plat = platform or detect_platform(url) or "youtube"
        safe_edit_text(chat_id, msg_id, "Готовлю кружочек...")
        run_task(chat_id, msg_id, download_and_send_video_note, url, plat, user_id=uid)
    elif mode == "mg":
        plat = platform or detect_platform(url) or "youtube"
        safe_edit_text(chat_id, msg_id, "Готовлю GIF (без звука)...")
        run_task(chat_id, msg_id, download_and_send_gif, url, plat, user_id=uid)
    elif mode == "mo":
        plat = platform or detect_platform(url) or "youtube"
        safe_edit_text(chat_id, msg_id, "Готовлю голосовое...")
        run_task(chat_id, msg_id, download_and_send_voice, url, plat, user_id=uid)
    elif mode == "tv":
        safe_edit_text(chat_id, msg_id, "Скачиваю видео TikTok...")
        run_task(chat_id, msg_id, download_and_send_video, url, "tiktok", "720", us["show_captions"], user_id=uid)
    elif mode == "ta":
        safe_edit_text(chat_id, msg_id, "Скачиваю аудио из TikTok...")
        run_task(chat_id, msg_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
    elif mode in ("ya", "sr"):
        safe_edit_text(chat_id, msg_id, "Скачиваю аудио...")
        run_task(chat_id, msg_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
    elif mode == "ypl":
        safe_edit_text(chat_id, msg_id, "Получаю список треков плейлиста...")
        threading.Thread(
            target=handle_youtube_playlist,
            args=(chat_id, msg_id, url),
            daemon=True,
        ).start()
    elif mode == "yp":
        safe_edit_text(chat_id, msg_id, f"Запускаю загрузку плейлиста ({len(payload['items'])})...")
        run_task(chat_id, msg_id, download_playlist_tracks, payload["title"], payload["items"], False, user_id=uid)
    elif mode == "sp":
        safe_edit_text(chat_id, msg_id, f"Запускаю загрузку Spotify ({len(payload['tracks'])})...")
        run_task(chat_id, msg_id, download_playlist_tracks, payload["title"], payload["tracks"], True, user_id=uid)


# ---------------------------------------------------------------------------
# Inline mode (@bot_name query)
# ---------------------------------------------------------------------------

@bot.inline_handler(func=lambda q: True)
def on_inline_query(q):
    uid = q.from_user.id if q.from_user else None
    if not is_allowed(uid):
        bot.answer_inline_query(q.id, [], cache_time=5, is_personal=True)
        return
    if q.from_user:
        db_touch_user(q.from_user)

    query = (q.query or "").strip()
    try:
        offset = max(0, int(q.offset)) if q.offset else 0
    except ValueError:
        offset = 0

    page_size = 25
    cached_items = db_search_cache(query, limit=page_size + 1, offset=offset)
    has_more = len(cached_items) > page_size
    cached_items = cached_items[:page_size]
    next_offset = str(offset + page_size) if has_more else ""

    results = []
    for item in cached_items:
        rid = hashlib.md5(f"{item['cache_key']}:{item['file_id']}".encode("utf-8")).hexdigest()[:32]
        kind = item["kind"]
        title = item["title"]
        dur = format_duration(item.get("duration"))
        try:
            if kind == "audio":
                results.append(
                    types.InlineQueryResultCachedAudio(
                        id=rid,
                        audio_file_id=item["file_id"],
                    )
                )
            elif kind == "video":
                desc = f"{dur} • Видео" if dur else "Видео из кэша"
                results.append(
                    types.InlineQueryResultCachedVideo(
                        id=rid,
                        video_file_id=item["file_id"],
                        title=title[:64] or "Видео",
                        description=desc,
                    )
                )
            elif kind == "voice":
                results.append(
                    types.InlineQueryResultCachedVoice(
                        id=rid,
                        voice_file_id=item["file_id"],
                        title=title[:64] or "Голосовое",
                    )
                )
        except Exception:
            continue

    # If cache has no matches on first page and user typed a search query, search YouTube
    if not results and offset == 0 and len(query) >= 2:
        try:
            found = search_music(query, limit=10)
            for idx, item in enumerate(found):
                dur = format_duration(item["duration"])
                desc = f"{item['channel']} • {dur}".strip(" •") if item["channel"] or dur else "YouTube"
                rid = hashlib.md5(f"yt:{idx}:{item['url']}".encode("utf-8")).hexdigest()[:32]
                results.append(
                    types.InlineQueryResultArticle(
                        id=rid,
                        title=item["title"][:64],
                        description=desc[:100],
                        input_message_content=types.InputTextMessageContent(
                            f"{item['title']}\n{item['url']}"
                        ),
                    )
                )
        except Exception:
            pass

    try:
        bot.answer_inline_query(
            q.id,
            results[:50],
            cache_time=10,
            is_personal=is_whitelist_enabled(),
            next_offset=next_offset,
        )
    except Exception as e:
        print(f"inline query error: {e}", flush=True)


# ---------------------------------------------------------------------------
# Text & URL handler (private chats + groups)
# ---------------------------------------------------------------------------

@bot.message_handler(commands=["cancel"])
def cmd_cancel(m):
    if m.from_user and pop_user_state(m.from_user.id):
        bot.reply_to(m, "Действие отменено.")
    elif not is_group_chat(m.chat):
        bot.reply_to(m, "Нет активного действия для отмены.")


BOT_USERNAME = ""


def get_bot_username() -> str:
    global BOT_USERNAME
    if not BOT_USERNAME:
        try:
            me = bot.get_me()
            if me and getattr(me, "username", None):
                BOT_USERNAME = me.username.strip()
        except Exception as e:
            print(f"failed to fetch bot username: {e}", flush=True)
    return BOT_USERNAME


def strip_leading_bot_mention(text: str):
    """If text starts with @<bot_username>, strip it and return (True, rest)."""
    uname = get_bot_username()
    if not uname:
        return False, text
    m = re.match(rf"^@{re.escape(uname)}(?:\s+(.*)|$)", text, flags=re.IGNORECASE | re.DOTALL)
    if m:
        return True, (m.group(1) or "").strip()
    return False, text


@bot.message_handler(commands=["pdf"])
def cmd_pdf(m):
    if not check_message_access(m, notify_in_group=True):
        return
    uid = m.from_user.id if m.from_user else None
    if uid is None:
        return
    parts = (m.text or "").split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg in ("done", "build", "ok", "готово"):
        state = get_user_state(uid)
        items = list(state.get("items") or []) if state and state.get("type") == "pdf_collect" else []
        if not items:
            bot.reply_to(m, "Список пуст. Сначала отправь /pdf и пришли фото.")
            return
        pop_user_state(uid)
        status = bot.reply_to(m, f"Собираю PDF из {len(items)} фото...")
        run_task(m.chat.id, status.message_id, convert_and_send_pdf, items, "photos.pdf", user_id=uid)
        return
    set_user_state(uid, {"type": "pdf_collect", "chat_id": m.chat.id, "items": []})
    bot.reply_to(
        m,
        f"Режим сборки PDF включён.\nОтправь фото или картинки файлами (до {MAX_PDF_PAGES} шт.), затем нажми «Собрать PDF».\nДля отмены: /cancel",
        reply_markup=_pdf_collect_keyboard(0),
    )


def _classify_incoming_media(m):
    """Return (kind, file_id, filename, file_size) or None."""
    if m.photo:
        ph = m.photo[-1]
        return "photo", ph.file_id, "photo.jpg", getattr(ph, "file_size", 0) or 0
    if m.video:
        v = m.video
        return "video", v.file_id, getattr(v, "file_name", None) or "video.mp4", getattr(v, "file_size", 0) or 0
    if m.animation:
        a = m.animation
        return "animation", a.file_id, getattr(a, "file_name", None) or "anim.mp4", getattr(a, "file_size", 0) or 0
    if m.audio:
        a = m.audio
        return "audio", a.file_id, getattr(a, "file_name", None) or getattr(a, "title", None) or "audio.mp3", getattr(a, "file_size", 0) or 0
    if m.document:
        d = m.document
        fname = getattr(d, "file_name", None) or "file"
        ext = Path(fname).suffix.lower()
        mime = (getattr(d, "mime_type", None) or "").lower()
        fsize = getattr(d, "file_size", 0) or 0
        if mime.startswith("image/") or ext in IMAGE_EXTS:
            return "image_doc", d.file_id, fname, fsize
        if mime.startswith("video/") or ext in VIDEO_EXTS:
            return "video", d.file_id, fname, fsize
        if mime.startswith("audio/") or ext in AUDIO_EXTS:
            return "audio", d.file_id, fname, fsize
    return None


@bot.message_handler(
    func=lambda m: True,
    content_types=["photo", "video", "animation", "document", "audio", "voice", "video_note", "sticker"],
)
def on_incoming_media(m):
    uid = m.from_user.id if m.from_user else None
    state = get_user_state(uid) if uid is not None else None

    # Keep admin broadcast flow untouched
    if uid is not None and is_admin(uid) and state and state.get("chat_id") == m.chat.id and state.get("type") == "broadcast":
        pop_user_state(uid)
        prompt_broadcast_confirm(
            m.chat.id,
            from_chat_id=m.chat.id,
            source_msg_id=m.message_id,
            reply_to_message_id=m.message_id,
        )
        return

    media = _classify_incoming_media(m)
    if not media:
        return

    # In groups only react if the user explicitly started /pdf in that chat
    in_group = is_group_chat(m.chat)
    if in_group and not (state and state.get("type") == "pdf_collect" and state.get("chat_id") == m.chat.id):
        return

    if not is_allowed(uid):
        if not in_group:
            bot.reply_to(m, "Доступ ограничен.")
        return

    if m.from_user:
        db_touch_user(m.from_user)

    kind, fid, fname, fsize = media

    # Active multi-photo PDF collection
    if state and state.get("type") == "pdf_collect" and state.get("chat_id") == m.chat.id:
        if kind in ("photo", "image_doc"):
            if fsize and fsize > MAX_GET_FILE_BYTES:
                bot.reply_to(m, "Этот файл больше 20 МБ (лимит загрузки Telegram). Скинь его обычным фото.")
                return
            items = state.setdefault("items", [])
            if len(items) >= MAX_PDF_PAGES:
                bot.reply_to(
                    m,
                    f"Достигнут лимит: {MAX_PDF_PAGES} фото. Нажми «Собрать PDF».",
                    reply_markup=_pdf_collect_keyboard(len(items)),
                )
                return
            items.append(fid)
            set_user_state(uid, state)
            bot.reply_to(
                m,
                f"Добавлено фото #{len(items)}. Можно отправить ещё или собрать PDF.",
                reply_markup=_pdf_collect_keyboard(len(items)),
            )
            return

    if fsize and fsize > MAX_GET_FILE_BYTES:
        bot.reply_to(m, "Файл больше 20 МБ — Telegram Bot API не даёт скачать файлы крупнее 20 МБ.")
        return

    key = store_action({"file_id": fid, "filename": fname, "kind": kind})
    kb = types.InlineKeyboardMarkup(row_width=2)

    if kind == "photo":
        kb.row(
            types.InlineKeyboardButton("📄 В PDF", callback_data=f"fc:pdf:{key}"),
            types.InlineKeyboardButton("🗜 Сжать фото", callback_data=f"fc:img_comp:{key}"),
        )
        kb.row(types.InlineKeyboardButton("➕ Добавить в альбом PDF", callback_data=f"fc:pdf_add:{key}"))
        bot.reply_to(m, "Что сделать с фото?", reply_markup=kb)
    elif kind == "image_doc":
        kb.row(
            types.InlineKeyboardButton("🖼 В JPG", callback_data=f"fc:img_jpg:{key}"),
            types.InlineKeyboardButton("🗜 Сжать JPG", callback_data=f"fc:img_comp:{key}"),
        )
        kb.row(
            types.InlineKeyboardButton("📄 В PDF", callback_data=f"fc:pdf:{key}"),
            types.InlineKeyboardButton("➕ В альбом PDF", callback_data=f"fc:pdf_add:{key}"),
        )
        bot.reply_to(m, f"Файл: {fname}\nЧто сделать?", reply_markup=kb)
    elif kind == "video":
        kb.row(
            types.InlineKeyboardButton("⭕️ Кружочек", callback_data=f"fc:vid_note:{key}"),
            types.InlineKeyboardButton("🎤 Голосовое", callback_data=f"fc:vid_voice:{key}"),
        )
        kb.row(
            types.InlineKeyboardButton("🎵 В MP3", callback_data=f"fc:vid_mp3:{key}"),
            types.InlineKeyboardButton("🎬 В GIF", callback_data=f"fc:vid_gif:{key}"),
        )
        kb.row(types.InlineKeyboardButton("🗜 Сжать видео", callback_data=f"fc:vid_comp:{key}"))
        bot.reply_to(m, "Что сделать с видео?", reply_markup=kb)
    elif kind == "animation":
        kb.row(
            types.InlineKeyboardButton("📹 В видео (MP4)", callback_data=f"fc:gif_mp4:{key}"),
            types.InlineKeyboardButton("⭕️ Кружочек", callback_data=f"fc:vid_note:{key}"),
        )
        bot.reply_to(m, "Что сделать с GIF?", reply_markup=kb)
    elif kind == "audio":
        kb.row(
            types.InlineKeyboardButton("🎤 В голосовое", callback_data=f"fc:aud_voice:{key}"),
            types.InlineKeyboardButton("🎵 В MP3", callback_data=f"fc:vid_mp3:{key}"),
        )
        bot.reply_to(m, "Что сделать с аудио?", reply_markup=kb)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def on_text(m):
    text = (m.text or "").strip()
    if not text:
        return
    uid = m.from_user.id if m.from_user else None
    in_group = is_group_chat(m.chat)

    # Check multi-step user state first
    if uid is not None:
        state = get_user_state(uid)
        if state and state.get("chat_id") == m.chat.id:
            if state["type"] == "wl_add" and is_admin(uid):
                pop_user_state(uid)
                parts = text.split(maxsplit=1)
                if not parts or not parts[0].isdigit():
                    bot.reply_to(m, "Ожидался числовой Telegram ID. Попробуй снова через /admin.")
                    return
                new_uid = int(parts[0])
                note = parts[1].strip() if len(parts) > 1 else ""
                db_whitelist_add(new_uid, note)
                bot.reply_to(m, f"Пользователь {new_uid} добавлен в вайтлист." + (f" ({note})" if note else ""))
                return

            if state["type"] == "broadcast" and is_admin(uid):
                pop_user_state(uid)
                prompt_broadcast_confirm(
                    m.chat.id,
                    from_chat_id=m.chat.id,
                    source_msg_id=m.message_id,
                    reply_to_message_id=m.message_id,
                )
                return

            if state["type"] == "clip_range":
                rng = parse_time_range(text)
                if not rng:
                    bot.reply_to(m, "Неверный формат. Введи например `0:30-1:00` или /cancel для отмены.")
                    return
                start, end = rng
                if end - start > MAX_CLIP_SEC:
                    bot.reply_to(m, f"Максимальная длина обрезки: {format_duration(MAX_CLIP_SEC)}.")
                    return
                pop_user_state(uid)
                send_clip_options(m.chat.id, state["url"], state["platform"], start, end, reply_to_message_id=m.message_id)
                return

    # Support explicit @bot_username prefix (e.g. "@T00LYbot /music" or "@T00LYbot query")
    mentioned, rest = strip_leading_bot_mention(text)
    if mentioned:
        text = rest
        if not text:
            if check_message_access(m, notify_in_group=True):
                bot.reply_to(m, HELP_TEXT)
            return
        if text.startswith("/"):
            cmd_token = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
            m.text = text
            cmd_map = {
                "/start": cmd_start,
                "/help": cmd_start,
                "/music": cmd_music,
                "/audio": cmd_audio,
                "/clip": cmd_clip,
                "/pdf": cmd_pdf,
                "/settings": cmd_settings,
                "/stats": cmd_stats,
                "/admin": cmd_admin,
                "/broadcast": cmd_broadcast,
                "/clearcache": cmd_clearcache,
                "/cancel": cmd_cancel,
            }
            handler = cmd_map.get(cmd_token)
            if handler:
                handler(m)
                return
            if check_message_access(m, notify_in_group=True):
                bot.reply_to(m, "Неизвестная команда. Напиши /help для списка возможностей.")
            return

    match = URL_RE.search(text)
    if not match:
        # In groups, ignore regular chat messages unless the bot was explicitly mentioned
        if in_group and not mentioned:
            return
        if not check_message_access(m, notify_in_group=mentioned):
            return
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
        if (not in_group or mentioned) and check_message_access(m, notify_in_group=mentioned):
            bot.reply_to(
                m,
                "Поддерживаются TikTok, Instagram, YouTube (вкл. Shorts), X/Twitter, Reddit, Pinterest, VK, Twitch Clips, SoundCloud и Spotify.",
            )
        return

    if not check_message_access(m, notify_in_group=False):
        return

    us = db_get_user_settings(uid)
    short_labels = {
        "tiktok": "TikTok",
        "instagram": "Instagram",
        "ytshorts": "YouTube Shorts",
        "twitter": "X / Twitter",
        "reddit": "Reddit",
        "pinterest": "Pinterest",
        "vk": "VK",
        "twitch": "Twitch Clips",
    }

    if platform in short_labels:
        if us["auto_mode"] == "video":
            status = bot.reply_to(m, "Скачиваю видео...")
            run_task(m.chat.id, status.message_id, download_and_send_video, url, platform, us["yt_quality"], us["show_captions"], user_id=uid)
        elif us["auto_mode"] == "audio":
            status = bot.reply_to(m, "Скачиваю аудио...")
            run_task(m.chat.id, status.message_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
        else:
            send_short_video_options(m, url, platform, short_labels[platform])
    elif platform == "youtube":
        if is_youtube_playlist_url(url):
            status = bot.reply_to(m, "Получаю данные плейлиста...")
            threading.Thread(
                target=handle_youtube_playlist,
                args=(m.chat.id, status.message_id, url),
                daemon=True,
            ).start()
        elif us["auto_mode"] == "video":
            q = us["yt_quality"]
            status = bot.reply_to(m, f"Скачиваю видео ({q}p)...")
            run_task(m.chat.id, status.message_id, download_and_send_video, url, "youtube", q, us["show_captions"], user_id=uid)
        elif us["auto_mode"] == "audio":
            status = bot.reply_to(m, "Скачиваю аудио...")
            run_task(m.chat.id, status.message_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
        else:
            send_youtube_options(m, url)
    elif platform in ("ytmusic", "soundcloud"):
        status = bot.reply_to(m, "Скачиваю аудио...")
        run_task(m.chat.id, status.message_id, download_and_send_audio, url, False, None, True, True, True, us["show_covers"], user_id=uid)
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
    types.BotCommand("clip", "Обрезать по таймкоду (0:30-1:00)"),
    types.BotCommand("pdf", "Собрать фото в PDF"),
    types.BotCommand("settings", "Личные настройки"),
    types.BotCommand("stats", "Статистика и размер кэша"),
]

ADMIN_COMMANDS = BOT_COMMANDS + [
    types.BotCommand("admin", "Админ-панель"),
    types.BotCommand("broadcast", "Рассылка всем пользователям"),
    types.BotCommand("clearcache", "Очистить кэш"),
]


def register_bot_commands():
    try:
        bot.set_my_commands(BOT_COMMANDS)
    except Exception as e:
        print(f"failed to register bot commands: {e}", flush=True)
    try:
        bot.set_my_commands(ADMIN_COMMANDS, scope=types.BotCommandScopeChat(chat_id=ADMIN_ID))
    except Exception as e:
        print(f"failed to register admin commands: {e}", flush=True)


def _send_admin_alert(text: str):
    if not ADMIN_ID or not is_alerts_enabled():
        return
    try:
        bot.send_message(ADMIN_ID, text)
    except Exception as e:
        print(f"admin alert send failed: {e}", flush=True)


def _notify_deploy_update():
    if not ADMIN_ID or not BOT_VERSION or BOT_VERSION == "unknown":
        return
    prev = db_get_setting("last_notified_commit", "")
    if prev == BOT_VERSION:
        return
    db_set_setting("last_notified_commit", BOT_VERSION)
    if not prev:
        return
    subject = ""
    try:
        out = subprocess.check_output(
            ["git", "log", "-1", "--pretty=%s"],
            cwd=str(Path(__file__).resolve().parent),
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        subject = out.decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    msg = f"Бот обновлён и перезапущен\nВерсия: {prev} → {BOT_VERSION}"
    if subject:
        msg += f"\nИзменения: {subject[:200]}"
    _send_admin_alert(msg)


def _start_admin_alerts_loop():
    if server_utils is None or not ADMIN_ID:
        return

    def _loop():
        time.sleep(30)
        last_sent = {}
        prev_charging = None
        while True:
            try:
                if is_alerts_enabled():
                    now = time.time()
                    bat = server_utils.get_battery_info() or {}
                    pct = bat.get("percentage")
                    plugged = bat.get("plugged")
                    status = (bat.get("status") or "").upper()
                    charging = bool(plugged and plugged != "UNPLUGGED") or status in ("CHARGING", "FULL")
                    if prev_charging is True and not charging and (now - last_sent.get("unplugged", 0) > 900):
                        last_sent["unplugged"] = now
                        pct_str = f" ({pct}%)" if isinstance(pct, (int, float)) else ""
                        _send_admin_alert(f"Внимание: телефон отключился от зарядки{pct_str}.")
                    prev_charging = charging

                    if isinstance(pct, (int, float)):
                        if pct <= 15 and not charging and (now - last_sent.get("low_bat", 0) > 3600):
                            last_sent["low_bat"] = now
                            _send_admin_alert(f"Низкий заряд батареи: {pct}% (не заряжается).")
                        elif pct >= 25:
                            last_sent.pop("low_bat", None)

                    temp = bat.get("temperature")
                    if isinstance(temp, (int, float)):
                        if temp >= 43.0 and (now - last_sent.get("temp", 0) > 1800):
                            last_sent["temp"] = now
                            _send_admin_alert(f"Высокая температура батареи: {temp:.1f} °C.")
                        elif temp <= 39.0:
                            last_sent.pop("temp", None)

                    disk = server_utils.get_disk_info() or {}
                    free_b = disk.get("free_bytes")
                    if isinstance(free_b, (int, float)) and free_b < 500 * 1024 * 1024:
                        if now - last_sent.get("disk", 0) > 7200:
                            last_sent["disk"] = now
                            _send_admin_alert(f"Мало свободного места на диске: {format_bytes(free_b)}.")
            except Exception as e:
                print(f"admin alerts loop error: {e}", flush=True)
            time.sleep(120)

    threading.Thread(target=_loop, daemon=True).start()


if __name__ == "__main__":
    cleanup_stale_tempdirs()
    init_cache_db()
    get_bot_username()
    register_bot_commands()
    threading.Thread(target=_notify_deploy_update, daemon=True).start()
    _start_admin_alerts_loop()
    print("media bot started", flush=True)
    bot.infinity_polling(skip_pending=True)
