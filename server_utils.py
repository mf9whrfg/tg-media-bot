"""Zero-dependency telemetry and control layer for Termux (Redmi 9A) server."""

import base64
import getpass
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
ENV_PATH = REPO_DIR / ".env"
DB_PATH = REPO_DIR / "cache.db"
DEPLOY_LOG = REPO_DIR / "deploy.log"
PANEL_LOG = REPO_DIR / "panel.log"
BOT_LOG = REPO_DIR / "bot.log"
RUN_COMMIT_FILE = REPO_DIR / ".running_commit"
BOT_PAUSED_FILE = REPO_DIR / ".bot_paused"
SPACES_DIR = REPO_DIR / "spaces"

SPACE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_SPACE_IDS = {"default", "bot", "panel", "deploy", "all"}

EDITABLE_ENV_KEYS = ("BOT_TOKEN", "ADMIN_ID", "PANEL_PORT", "PANEL_PIN")
SECRET_ENV_KEYS = ("BOT_TOKEN", "PANEL_PIN")

_DB_WRITE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_TTL_CACHE = {}  # key -> (expires_at, value)
_DB_STATS_CACHE = {"sig": None, "data": None, "ts": 0.0}
_HISTORY_LOCK = threading.Lock()
_HISTORY = deque(maxlen=60)
_HISTORY_MIN_INTERVAL = 10.0
_LAST_HISTORY_TS = 0.0

_TERMUX_API_BACKOFF = {}  # cmd -> monotonic timestamp until skip
_TERMUX_API_BACKOFF_SEC = 300
_SYSFS_BATTERY_UNAVAILABLE = False


def _cache_get(key: str):
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _TTL_CACHE.get(key)
        if entry and entry[0] > now:
            return True, entry[1]
    return False, None


def _cache_set(key: str, value, ttl: float):
    with _CACHE_LOCK:
        _TTL_CACHE[key] = (time.monotonic() + ttl, value)


def invalidate_caches(*keys: str):
    with _CACHE_LOCK:
        if not keys:
            _TTL_CACHE.clear()
            _DB_STATS_CACHE["sig"] = None
            _DB_STATS_CACHE["data"] = None
            return
        for k in keys:
            _TTL_CACHE.pop(k, None)
            if k == "db":
                _DB_STATS_CACHE["sig"] = None
                _DB_STATS_CACHE["data"] = None


def _run_cmd(args, timeout: int = 5, cwd=None):
    cmd_name = args[0] if args else ""
    if cmd_name.startswith("termux-"):
        skip_until = _TERMUX_API_BACKOFF.get(cmd_name, 0)
        if skip_until and time.monotonic() < skip_until:
            return None, "", ""
    try:
        res = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if cmd_name.startswith("termux-") and res.returncode == 0:
            _TERMUX_API_BACKOFF.pop(cmd_name, None)
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        if cmd_name.startswith("termux-"):
            _TERMUX_API_BACKOFF[cmd_name] = time.monotonic() + _TERMUX_API_BACKOFF_SEC
        return None, "", ""
    except (FileNotFoundError, OSError):
        if cmd_name.startswith("termux-"):
            _TERMUX_API_BACKOFF[cmd_name] = time.monotonic() + _TERMUX_API_BACKOFF_SEC
        return None, "", ""


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _safe_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _mask_value(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 6:
        return "*" * len(val)
    if ":" in val and len(val) > 16:
        head, tail = val.split(":", 1)
        return f"{head}:{tail[:2]}...{tail[-4:]}"
    return f"{val[:2]}...{val[-2:]}"


def read_env_file() -> dict:
    data = {}
    if not ENV_PATH.exists():
        return data
    try:
        for raw_line in ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            data[key] = val
    except OSError:
        pass
    return data


def read_env_masked() -> dict:
    env = read_env_file()
    token = env.get("BOT_TOKEN", "")
    pin = env.get("PANEL_PIN", "")
    return {
        "BOT_TOKEN": {
            "configured": bool(token),
            "preview": _mask_value(token),
        },
        "ADMIN_ID": env.get("ADMIN_ID", ""),
        "PANEL_PORT": env.get("PANEL_PORT", "8080") or "8080",
        "PANEL_PIN": {
            "configured": bool(pin),
            "preview": _mask_value(pin),
        },
    }


def write_env_updates(updates: dict) -> dict:
    filtered = {}
    for key in EDITABLE_ENV_KEYS:
        if key not in updates:
            continue
        raw = updates[key]
        if raw is None:
            continue
        val = str(raw).strip()
        if "\n" in val or "\r" in val:
            return {"ok": False, "error": f"Недопустимый символ перевода строки в {key}"}
        if key == "PANEL_PORT" and val:
            try:
                port = int(val)
                if not (1 <= port <= 65535):
                    raise ValueError
                val = str(port)
            except ValueError:
                return {"ok": False, "error": "Порт должен быть числом от 1 до 65535"}
        if key == "ADMIN_ID" and val:
            try:
                int(val)
            except ValueError:
                return {"ok": False, "error": "ADMIN_ID должен быть числом (Telegram ID)"}
        # Empty secret field preserves existing value unless explicitly cleared
        if key in SECRET_ENV_KEYS and val == "":
            continue
        filtered[key] = val

    if updates.get("CLEAR_PANEL_PIN"):
        filtered["PANEL_PIN"] = ""

    existing_lines = []
    if ENV_PATH.exists():
        try:
            existing_lines = ENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            existing_lines = []

    current_env = read_env_file()
    changed_keys = [k for k, v in filtered.items() if current_env.get(k, "") != v]

    seen = set()
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in filtered:
                if k not in seen:
                    new_lines.append(f"{k}={filtered[k]}")
                    seen.add(k)
                continue
        new_lines.append(line)

    for k, v in filtered.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    content = "\n".join(new_lines).rstrip("\n") + "\n"
    REPO_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.tmp.", dir=str(REPO_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        if os.name == "posix":
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
        os.replace(tmp_name, ENV_PATH)
    except Exception as e:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return {"ok": False, "error": f"Не удалось записать .env: {e}"}

    return {
        "ok": True,
        "changed_keys": changed_keys,
        "env": read_env_masked(),
    }


def get_battery_info(force: bool = False) -> dict:
    global _SYSFS_BATTERY_UNAVAILABLE
    if not force:
        hit, val = _cache_get("battery")
        if hit:
            return val

    if not _SYSFS_BATTERY_UNAVAILABLE:
        base = Path("/sys/class/power_supply/battery")
        if _safe_exists(base):
            cap = _read_text(base / "capacity")
            if cap:
                status = _read_text(base / "status") or "UNKNOWN"
                temp_raw = _read_text(base / "temp")
                try:
                    pct = int(cap)
                except ValueError:
                    pct = None
                temp = None
                if temp_raw:
                    try:
                        t_val = float(temp_raw)
                        temp = round(t_val / 10.0, 1) if abs(t_val) > 100 else round(t_val, 1)
                    except ValueError:
                        temp = None
                info = {
                    "available": True,
                    "percentage": pct,
                    "status": status.upper(),
                    "temperature": temp,
                    "plugged": "",
                    "health": "",
                    "source": "sysfs",
                }
                _cache_set("battery", info, 10.0)
                return info
        _SYSFS_BATTERY_UNAVAILABLE = True

    rc, out, _ = _run_cmd(["termux-battery-status"], timeout=2)
    if rc == 0 and out:
        try:
            data = json.loads(out)
            temp = data.get("temperature")
            info = {
                "available": True,
                "percentage": data.get("percentage"),
                "status": data.get("status", "UNKNOWN"),
                "temperature": round(float(temp), 1) if temp is not None else None,
                "plugged": data.get("plugged", ""),
                "health": data.get("health", ""),
                "source": "termux-api",
            }
            _cache_set("battery", info, 25.0)
            return info
        except (ValueError, TypeError):
            pass

    info = {"available": False}
    _cache_set("battery", info, 60.0)
    return info


def get_memory_info() -> dict:
    meminfo = Path("/proc/meminfo")
    if _safe_exists(meminfo):
        vals = {}
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    key = parts[0][:-1]
                    try:
                        vals[key] = int(parts[1]) * 1024
                    except ValueError:
                        pass
            total = vals.get("MemTotal", 0)
            avail = vals.get("MemAvailable", vals.get("MemFree", 0))
            if total > 0:
                used = max(0, total - avail)
                return {
                    "available": True,
                    "total_bytes": total,
                    "used_bytes": used,
                    "free_bytes": avail,
                    "percent": round(used * 100.0 / total, 1),
                }
        except OSError:
            pass
    return {
        "available": False,
        "total_bytes": 0,
        "used_bytes": 0,
        "free_bytes": 0,
        "percent": 0.0,
    }


def get_disk_info() -> dict:
    try:
        usage = shutil.disk_usage(REPO_DIR)
        pct = round(usage.used * 100.0 / usage.total, 1) if usage.total > 0 else 0.0
        return {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "percent": pct,
        }
    except OSError:
        return {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0, "percent": 0.0}


def get_uptime_and_load() -> dict:
    uptime_sec = None
    load_avg = None
    up_file = Path("/proc/uptime")
    if _safe_exists(up_file):
        raw = _read_text(up_file)
        if raw:
            try:
                uptime_sec = float(raw.split()[0])
            except (ValueError, IndexError):
                pass
    load_file = Path("/proc/loadavg")
    if _safe_exists(load_file):
        raw = _read_text(load_file)
        if raw:
            parts = raw.split()
            if len(parts) >= 3:
                load_avg = " ".join(parts[:3])
    return {
        "uptime_sec": uptime_sec,
        "load_avg": load_avg,
    }


def _detect_local_ip() -> str:
    hit, val = _cache_get("local_ip")
    if hit:
        return val
    ip = "127.0.0.1"
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        cand = sock.getsockname()[0]
        if cand:
            ip = cand
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "127.0.0.1"
    finally:
        sock.close()
    _cache_set("local_ip", ip, 60.0)
    return ip


def get_network_info(panel_port: int = 8080) -> dict:
    ip = _detect_local_ip()
    try:
        user = os.environ.get("USER") or getpass.getuser()
    except Exception:
        user = "termux"
    hit, wifi = _cache_get("wifi")
    if not hit:
        wifi = None
        rc, out, _ = _run_cmd(["termux-wifi-connectioninfo"], timeout=1.5)
        if rc == 0 and out:
            try:
                data = json.loads(out)
                if isinstance(data, dict) and data.get("supplicant_state") not in (None, "DISCONNECTED"):
                    ssid = data.get("ssid", "")
                    if isinstance(ssid, str):
                        ssid = ssid.strip('"')
                    if ssid == "<unknown ssid>":
                        ssid = ""
                    wifi = {
                        "ssid": ssid,
                        "rssi": data.get("rssi"),
                        "link_speed_mbps": data.get("link_speed_mbps"),
                    }
            except (ValueError, TypeError):
                pass
        _cache_set("wifi", wifi, 30.0)
    return {
        "ip": ip,
        "panel_url": f"http://{ip}:{panel_port}",
        "ssh_cmd": f"ssh {user}@{ip} -p 8022",
        "wifi": wifi,
    }


def get_device_info() -> dict:
    hit, val = _cache_get("device")
    if hit:
        return val
    rc_m, model, _ = _run_cmd(["getprop", "ro.product.model"], timeout=2)
    rc_v, android_ver, _ = _run_cmd(["getprop", "ro.build.version.release"], timeout=2)
    if rc_m == 0 and model:
        val = {
            "model": model,
            "os": f"Android {android_ver}" if (rc_v == 0 and android_ver) else "Android",
            "is_android": True,
        }
    else:
        val = {
            "model": platform.node() or "Server",
            "os": f"{platform.system()} {platform.release()}",
            "is_android": False,
        }
    _cache_set("device", val, 86400.0)
    return val


def _read_git_branch() -> str:
    head = _read_text(REPO_DIR / ".git" / "HEAD")
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/"):].strip()
    return "main"


def get_git_info(force: bool = False) -> dict:
    if not force:
        hit, val = _cache_get("git")
        if hit:
            running_raw = _read_text(RUN_COMMIT_FILE)
            running_short = running_raw[:7] if running_raw else ""
            if running_short != val.get("running_commit"):
                val = dict(val)
                val["running_commit"] = running_short
                commit = val.get("commit", "")
                val["up_to_sync"] = bool(commit and running_short and commit.startswith(running_short[:7])) or bool(
                    commit and running_short and running_short.startswith(commit[:7])
                )
            return val

    _, out, _ = _run_cmd(
        ["git", "log", "-1", "--pretty=%h%x1f%s%x1f%ci"],
        timeout=3,
        cwd=REPO_DIR,
    )
    parts = out.split("\x1f") if out else []
    commit = parts[0].strip() if len(parts) >= 1 and parts[0].strip() else "unknown"
    subject = parts[1].strip() if len(parts) >= 2 else ""
    date_iso = parts[2].strip() if len(parts) >= 3 else ""
    branch = _read_git_branch()
    running_raw = _read_text(RUN_COMMIT_FILE)
    running_short = running_raw[:7] if running_raw else ""
    info = {
        "commit": commit,
        "subject": subject,
        "date": date_iso,
        "branch": branch,
        "running_commit": running_short,
        "up_to_sync": bool(commit and running_short and commit.startswith(running_short[:7]))
        or bool(commit and running_short and running_short.startswith(commit[:7])),
    }
    _cache_set("git", info, 30.0)
    return info


def _tmux_sessions() -> set:
    rc, out, _ = _run_cmd(["tmux", "list-sessions", "-F", "#S"], timeout=2)
    if rc != 0 or not out:
        return set()
    return {line.strip() for line in out.splitlines() if line.strip()}


def _tmux_has(session: str) -> bool:
    return session in _tmux_sessions()


def _pgrep_exact(name: str) -> bool:
    rc, _, _ = _run_cmd(["pgrep", "-x", name], timeout=2)
    return rc == 0


def get_services_status(force: bool = False) -> dict:
    if not force:
        hit, val = _cache_get("services")
        if hit:
            return val
    env = read_env_file()
    token = env.get("BOT_TOKEN") or os.environ.get("BOT_TOKEN", "")
    sessions = _tmux_sessions()
    val = {
        "bot": "bot" in sessions,
        "deploy": "deploy" in sessions,
        "panel": "panel" in sessions,
        "sshd": _pgrep_exact("sshd"),
        "bot_paused": BOT_PAUSED_FILE.exists(),
        "bot_token_configured": bool(token.strip()),
    }
    _cache_set("services", val, 3.0)
    return val


def _get_db_size_bytes() -> int:
    total = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{DB_PATH}{suffix}")
        if p.exists():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _ensure_db_tables(conn: sqlite3.Connection):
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


def _db_signature():
    parts = []
    for suffix in ("", "-wal"):
        p = Path(f"{DB_PATH}{suffix}")
        try:
            st = p.stat()
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append(None)
    return tuple(parts)


def get_bot_db_stats(include_whitelist: bool = False, force: bool = False) -> dict:
    db_exists = DB_PATH.exists()
    sig = _db_signature() if db_exists else None
    now = time.monotonic()

    if not force and not include_whitelist:
        with _CACHE_LOCK:
            cached = _DB_STATS_CACHE["data"]
            if cached is not None and _DB_STATS_CACHE["sig"] == sig and (now - _DB_STATS_CACHE["ts"]) < 15.0:
                return cached

    base = {
        "db_exists": db_exists,
        "db_size": _get_db_size_bytes() if db_exists else 0,
        "total_cached": 0,
        "counts": {},
        "total_users": 0,
        "whitelist_enabled": False,
        "whitelist_count": 0,
        "cache_hits": 0,
        "downloads_ok": 0,
        "downloads_err": 0,
        "clips_ok": 0,
        "lyrics_requests": 0,
    }
    if include_whitelist:
        base["whitelist"] = []
    if not db_exists:
        if not include_whitelist:
            with _CACHE_LOCK:
                _DB_STATS_CACHE["sig"] = sig
                _DB_STATS_CACHE["data"] = base
                _DB_STATS_CACHE["ts"] = now
        return base

    try:
        uri = f"file:{DB_PATH.as_posix()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "file_cache" in tables:
                rows = conn.execute("SELECT kind, COUNT(*) FROM file_cache GROUP BY kind").fetchall()
                counts = {k: v for k, v in rows}
                base["counts"] = counts
                base["total_cached"] = sum(counts.values())
            if "users" in tables:
                base["total_users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if "settings" in tables:
                settings = dict(conn.execute("SELECT key, value FROM settings").fetchall())
                base["whitelist_enabled"] = settings.get("whitelist_enabled", "0") == "1"
                for k in ("cache_hits", "downloads_ok", "downloads_err", "clips_ok", "lyrics_requests"):
                    try:
                        base[k] = int(settings.get(k, "0"))
                    except ValueError:
                        base[k] = 0
            if "whitelist" in tables:
                base["whitelist_count"] = conn.execute("SELECT COUNT(*) FROM whitelist").fetchone()[0]
                if include_whitelist:
                    if "users" in tables:
                        wl_rows = conn.execute(
                            """
                            SELECT w.user_id, w.note, w.added_at, u.username, u.first_name
                            FROM whitelist w
                            LEFT JOIN users u ON u.user_id = w.user_id
                            ORDER BY w.added_at DESC
                            """
                        ).fetchall()
                    else:
                        wl_rows = conn.execute(
                            "SELECT user_id, note, added_at, '', '' FROM whitelist ORDER BY added_at DESC"
                        ).fetchall()
                    base["whitelist"] = [
                        {
                            "user_id": r[0],
                            "note": r[1] or "",
                            "added_at": r[2],
                            "username": r[3] or "",
                            "first_name": r[4] or "",
                        }
                        for r in wl_rows
                    ]
    except sqlite3.Error:
        pass

    if not include_whitelist:
        with _CACHE_LOCK:
            _DB_STATS_CACHE["sig"] = sig
            _DB_STATS_CACHE["data"] = base
            _DB_STATS_CACHE["ts"] = now
    return base


def manage_whitelist(action: str, user_id=None, note: str = "") -> dict:
    with _DB_WRITE_LOCK:
        try:
            with sqlite3.connect(DB_PATH, timeout=5) as conn:
                _ensure_db_tables(conn)
                if action == "toggle":
                    row = conn.execute("SELECT value FROM settings WHERE key='whitelist_enabled'").fetchone()
                    cur = row[0] == "1" if row else False
                    new_val = not cur
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES ('whitelist_enabled', ?)",
                        ("1" if new_val else "0",),
                    )
                    conn.commit()
                    msg = "Вайтлист включён" if new_val else "Вайтлист выключен"
                elif action == "add":
                    if user_id is None:
                        return {"ok": False, "error": "Не указан Telegram ID"}
                    uid = int(user_id)
                    conn.execute(
                        "INSERT OR REPLACE INTO whitelist (user_id, note, added_at) VALUES (?, ?, ?)",
                        (uid, (note or "").strip()[:64], int(time.time())),
                    )
                    conn.commit()
                    msg = f"Пользователь {uid} добавлен в вайтлист"
                elif action == "remove":
                    if user_id is None:
                        return {"ok": False, "error": "Не указан Telegram ID"}
                    uid = int(user_id)
                    cur = conn.execute("DELETE FROM whitelist WHERE user_id = ?", (uid,))
                    conn.commit()
                    msg = (
                        f"Пользователь {uid} удалён из вайтлиста"
                        if cur.rowcount > 0
                        else f"Пользователь {uid} не найден"
                    )
                elif action == "list":
                    msg = ""
                else:
                    return {"ok": False, "error": f"Неизвестное действие: {action}"}
        except (ValueError, sqlite3.Error) as e:
            return {"ok": False, "error": f"Ошибка базы данных: {e}"}

    if action != "list":
        invalidate_caches("db")
    st = get_bot_db_stats(include_whitelist=True, force=True)
    return {
        "ok": True,
        "message": msg,
        "enabled": st["whitelist_enabled"],
        "items": st["whitelist"],
    }


def record_history_sample(mem: dict = None, bat: dict = None, force: bool = False):
    global _LAST_HISTORY_TS
    now_mono = time.monotonic()
    with _HISTORY_LOCK:
        if not force and (now_mono - _LAST_HISTORY_TS) < _HISTORY_MIN_INTERVAL and _HISTORY:
            return
    if mem is None:
        mem = get_memory_info()
    if bat is None:
        bat = get_battery_info()

    sample = (
        int(time.time()),
        round(float(mem.get("percent", 0.0)), 1) if mem.get("available") else None,
        int(bat["percentage"]) if bat.get("available") and bat.get("percentage") is not None else None,
        round(float(bat["temperature"]), 1) if bat.get("available") and bat.get("temperature") is not None else None,
    )
    with _HISTORY_LOCK:
        _HISTORY.append(sample)
        _LAST_HISTORY_TS = now_mono


def get_history() -> dict:
    with _HISTORY_LOCK:
        items = list(_HISTORY)
    return {
        "ts": [x[0] for x in items],
        "ram": [x[1] for x in items],
        "bat": [x[2] for x in items],
        "temp": [x[3] for x in items],
    }


def get_full_status(panel_port: int = 8080, include_history: bool = True, force: bool = False) -> dict:
    if force:
        invalidate_caches("battery", "git", "services", "wifi", "db")
    mem = get_memory_info()
    bat = get_battery_info(force=force)
    record_history_sample(mem=mem, bat=bat)
    payload = {
        "timestamp": int(time.time()),
        "device": get_device_info(),
        "battery": bat,
        "memory": mem,
        "disk": get_disk_info(),
        "system": get_uptime_and_load(),
        "network": get_network_info(panel_port),
        "git": get_git_info(force=force),
        "services": get_services_status(force=force),
        "bot": get_bot_db_stats(include_whitelist=False, force=force),
    }
    if include_history:
        payload["history"] = get_history()
    return payload


def _tail_file(path: Path, lines: int) -> tuple:
    """Return (text, file_size_bytes) reading only the tail of the file."""
    if not path.exists():
        return "", 0
    try:
        file_size = path.stat().st_size
        if file_size == 0:
            return "", 0
        chunk_size = 65536
        data = bytearray()
        with path.open("rb") as f:
            pos = file_size
            nl_count = 0
            while pos > 0 and nl_count <= lines:
                read_len = min(chunk_size, pos)
                pos -= read_len
                f.seek(pos)
                chunk = f.read(read_len)
                data[:0] = chunk
                nl_count += chunk.count(b"\n")
                if len(data) >= 512 * 1024:
                    break
        decoded = data.decode("utf-8", errors="replace").splitlines()
        return "\n".join(decoded[-lines:]), file_size
    except OSError:
        return "", 0


def _log_sig(text: str) -> str:
    return hashlib.blake2b(text.encode("utf-8", errors="replace"), digest_size=6).hexdigest()


def get_logs(source: str = "bot", lines: int = 200, since_sig: str = "") -> dict:
    lines = max(10, min(1000, int(lines)))
    src = (source or "bot").lower()
    size_bytes = 0
    if src == "bot":
        rc, out, _ = _run_cmd(["tmux", "capture-pane", "-pt", "bot", "-S", f"-{lines}"], timeout=3)
        if rc == 0:
            text = "\n".join(out.splitlines()[-lines:]).rstrip() or "Сессия bot запущена, вывод пока пуст."
            size_bytes = len(text.encode("utf-8", errors="replace"))
        else:
            fallback, size_bytes = _tail_file(BOT_LOG, lines)
            if fallback:
                text = fallback
            elif BOT_PAUSED_FILE.exists():
                text = "Бот остановлен вручную (нажми «Запустить» в панели)."
            else:
                text = "tmux-сессия bot не найдена."
    elif src == "deploy":
        text, size_bytes = _tail_file(DEPLOY_LOG, lines)
        text = text or "Лог автодеплоя пока пуст."
    elif src == "panel":
        text, size_bytes = _tail_file(PANEL_LOG, lines)
        text = text or "Лог веб-панели пока пуст."
    else:
        return {"ok": False, "source": src, "text": f"Неизвестный источник логов: {src}", "sig": ""}

    sig = _log_sig(text)
    if since_sig and since_sig == sig:
        return {"ok": True, "source": src, "unchanged": True, "sig": sig, "size_bytes": size_bytes}
    return {
        "ok": True,
        "source": src,
        "text": text,
        "sig": sig,
        "line_count": len(text.splitlines()) if text else 0,
        "size_bytes": size_bytes,
    }


def get_log_file_path(source: str) -> Path:
    src = (source or "bot").lower()
    if src == "deploy":
        return DEPLOY_LOG
    if src == "panel":
        return PANEL_LOG
    return BOT_LOG


def _spawn_detached_sh(script: str):
    subprocess.Popen(
        ["nohup", "sh", "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _kill_tmux_session_script(session: str) -> str:
    s_q = shlex.quote(session)
    return (
        f"for p in $(tmux list-panes -t {s_q} -F '#{{pane_pid}}' 2>/dev/null); do "
        "pkill -P \"$p\" 2>/dev/null; "
        "done; "
        f"tmux kill-session -t {s_q} 2>/dev/null"
    )


def _restart_bot_sync():
    repo_q = shlex.quote(str(REPO_DIR))
    script = (
        f"{_kill_tmux_session_script('bot')}; "
        "sleep 1; "
        f"tmux new -d -s bot 'sh {repo_q}/run.sh'"
    )
    return _run_cmd(["sh", "-c", script], timeout=10)


def _restart_bot_detached():
    repo_q = shlex.quote(str(REPO_DIR))
    script = (
        "sleep 1; "
        f"{_kill_tmux_session_script('bot')}; "
        "sleep 1; "
        f"tmux new -d -s bot 'sh {repo_q}/run.sh'"
    )
    _spawn_detached_sh(script)


def _restart_panel_detached():
    repo_q = shlex.quote(str(REPO_DIR))
    script = (
        "sleep 1; "
        "tmux kill-session -t panel 2>/dev/null; "
        "pkill -f 'python.*panel\\.py' 2>/dev/null; "
        "sleep 1; "
        f"tmux new -d -s panel 'sh {repo_q}/run-panel.sh'"
    )
    _spawn_detached_sh(script)


def _sync_boot_script():
    src = REPO_DIR / "start-bot.sh"
    if not src.exists():
        return
    boot_dir = Path.home() / ".termux" / "boot"
    try:
        boot_dir.mkdir(parents=True, exist_ok=True)
        dst = boot_dir / "start-bot.sh"
        shutil.copy2(src, dst)
        if os.name == "posix":
            os.chmod(dst, 0o755)
    except OSError:
        pass


def _chmod_scripts():
    if os.name != "posix":
        return
    for sh_file in REPO_DIR.glob("*.sh"):
        try:
            os.chmod(sh_file, 0o755)
        except OSError:
            pass


def _clear_cache_db() -> int:
    if not DB_PATH.exists():
        return 0
    with _DB_WRITE_LOCK:
        with sqlite3.connect(DB_PATH, timeout=5) as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "file_cache" not in tables:
                return 0
            count = conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()[0]
            conn.execute("DELETE FROM file_cache")
            conn.commit()
            conn.execute("VACUUM")
            return count


def _log_deploy(msg: str):
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with DEPLOY_LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def run_server_action(action: str, detached: bool = False) -> dict:
    act = (action or "").strip().lower()
    repo_q = shlex.quote(str(REPO_DIR))

    if act == "start_bot":
        if BOT_PAUSED_FILE.exists():
            try:
                BOT_PAUSED_FILE.unlink()
            except OSError:
                pass
        invalidate_caches("services")
        if _tmux_has("bot"):
            return {"ok": True, "message": "Бот уже запущен"}
        rc, _, err = _run_cmd(["tmux", "new", "-d", "-s", "bot", f"sh {repo_q}/run.sh"], timeout=6)
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": "Бот запущен"}
        return {"ok": False, "error": err or "Не удалось запустить tmux-сессию bot"}

    if act == "stop_bot":
        try:
            BOT_PAUSED_FILE.write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            pass
        _run_cmd(["sh", "-c", _kill_tmux_session_script("bot")], timeout=6)
        invalidate_caches("services")
        return {"ok": True, "message": "Бот остановлен (автозапуск на паузе до следующего запуска)"}

    if act == "restart_bot":
        if BOT_PAUSED_FILE.exists():
            try:
                BOT_PAUSED_FILE.unlink()
            except OSError:
                pass
        invalidate_caches("services")
        if detached:
            _restart_bot_detached()
            return {"ok": True, "message": "Бот перезапускается (2-3 сек)"}
        rc, _, err = _restart_bot_sync()
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": "Бот перезапущен"}
        return {"ok": False, "error": err or "Не удалось перезапустить бота"}

    if act == "restart_panel":
        _restart_panel_detached()
        return {"ok": True, "message": "Веб-панель перезапускается..."}

    if act == "restart_deploy":
        script = (
            "tmux kill-session -t deploy 2>/dev/null; "
            "sleep 1; "
            f"tmux new -d -s deploy 'sh {repo_q}/autodeploy.sh'"
        )
        rc, _, err = _run_cmd(["sh", "-c", script], timeout=8)
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": "Автодеплой перезапущен"}
        return {"ok": False, "error": err or "Не удалось перезапустить autodeploy"}

    if act == "start_sshd":
        rc, _, err = _run_cmd(["sshd"], timeout=5)
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": "SSH-сервер запущен (порт 8022)"}
        if _pgrep_exact("sshd"):
            return {"ok": True, "message": "SSH-сервер уже работает"}
        return {"ok": False, "error": err or "Не удалось запустить sshd"}

    if act == "wakelock":
        rc, _, err = _run_cmd(["termux-wake-lock"], timeout=5)
        if rc == 0:
            return {"ok": True, "message": "Wake-Lock активирован (CPU не уснёт)"}
        return {"ok": False, "error": err or "Команда termux-wake-lock недоступна"}

    if act == "clear_cache":
        try:
            deleted = _clear_cache_db()
            invalidate_caches("db")
            return {"ok": True, "message": f"Кэш очищен (удалено записей: {deleted})"}
        except sqlite3.Error as e:
            return {"ok": False, "error": f"Ошибка очистки кэша: {e}"}

    if act == "force_update":
        rc, _, err = _run_cmd(
            ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=15", "fetch", "origin", "main"],
            timeout=30,
            cwd=REPO_DIR,
        )
        if rc != 0:
            return {"ok": False, "error": f"Ошибка git fetch: {err or 'нет связи с GitHub'}"}

        _, local_sha, _ = _run_cmd(["git", "rev-parse", "HEAD"], timeout=5, cwd=REPO_DIR)
        _, remote_sha, _ = _run_cmd(["git", "rev-parse", "origin/main"], timeout=5, cwd=REPO_DIR)
        if not remote_sha:
            return {"ok": False, "error": "Не удалось определить origin/main"}
        if local_sha == remote_sha:
            return {"ok": True, "message": f"Уже последняя версия ({local_sha[:7]})"}

        _, diff_out, _ = _run_cmd(["git", "diff", "--name-only", local_sha, remote_sha], timeout=5, cwd=REPO_DIR)
        changed = [line.strip() for line in diff_out.splitlines() if line.strip()]
        req_changed = "requirements.txt" in changed
        boot_changed = "start-bot.sh" in changed
        panel_changed = any(
            p in ("panel.py", "server_utils.py", "run-panel.sh") or p.startswith("panel_ui/")
            for p in changed
        )
        deploy_changed = "autodeploy.sh" in changed

        rc_r, _, err_r = _run_cmd(["git", "reset", "--hard", remote_sha], timeout=15, cwd=REPO_DIR)
        if rc_r != 0:
            return {"ok": False, "error": f"Ошибка git reset: {err_r}"}

        invalidate_caches("git", "services")
        _chmod_scripts()
        notes = [f"Обновлено: {local_sha[:7]} -> {remote_sha[:7]}"]
        _log_deploy(f"manual update {local_sha[:7]} -> {remote_sha[:7]}")

        if req_changed:
            rc_p, _, err_p = _run_cmd(
                [sys.executable, "-m", "pip", "install", "-q", "-U", "-r", str(REPO_DIR / "requirements.txt")],
                timeout=180,
                cwd=REPO_DIR,
            )
            notes.append("зависимости обновлены" if rc_p == 0 else f"ошибка pip: {err_p[:120]}")

        if boot_changed:
            _sync_boot_script()
            notes.append("boot-скрипт обновлён")

        if deploy_changed:
            _run_cmd(
                ["sh", "-c", f"tmux kill-session -t deploy 2>/dev/null; sleep 1; tmux new -d -s deploy 'sh {repo_q}/autodeploy.sh'"],
                timeout=8,
            )
            notes.append("autodeploy перезапущен")

        if not BOT_PAUSED_FILE.exists():
            if detached:
                _restart_bot_detached()
            else:
                _restart_bot_sync()
            notes.append("бот перезапускается" if detached else "бот перезапущен")
        else:
            notes.append("бот на паузе, не перезапущен")

        if panel_changed:
            _restart_panel_detached()
            notes.append("панель перезапускается")

        return {"ok": True, "message": "; ".join(notes)}

    if act == "update_ytdlp":
        rc, out, err = _run_cmd(
            [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
            timeout=180,
            cwd=REPO_DIR,
        )
        if rc != 0:
            return {"ok": False, "error": f"Ошибка обновления yt-dlp: {(err or out)[:200]}"}
        _, ver, _ = _run_cmd([sys.executable, "-m", "yt_dlp", "--version"], timeout=10, cwd=REPO_DIR)
        ver_str = ver.strip() or "обновлён"
        if not BOT_PAUSED_FILE.exists():
            if detached:
                _restart_bot_detached()
            else:
                _restart_bot_sync()
            return {"ok": True, "message": f"yt-dlp обновлён ({ver_str}), бот перезапущен"}
        return {"ok": True, "message": f"yt-dlp обновлён ({ver_str})"}

    return {"ok": False, "error": f"Неизвестное действие: {act}"}


def run_shell_command(cmd: str, timeout: int = 15) -> dict:
    cmd = (cmd or "").strip()
    if not cmd:
        return {"ok": False, "returncode": -1, "output": "Пустая команда"}
    if os.name == "nt":
        args = ["cmd", "/c", cmd]
    else:
        args = ["sh", "-c", cmd]
    try:
        res = subprocess.run(
            args,
            cwd=str(REPO_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined = (res.stdout or "") + (res.stderr or "")
        if len(combined) > 16000:
            combined = combined[:16000] + "\n... [вывод обрезан]"
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "output": combined.rstrip() or "(пустой вывод)",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": -1, "output": f"Превышен таймаут ({timeout} сек)"}
    except Exception as e:
        return {"ok": False, "returncode": -1, "output": f"Ошибка запуска: {e}"}


QUEUE_STATE_PATH = REPO_DIR / "queue_state.json"


def get_queue_status() -> dict:
    if not QUEUE_STATE_PATH.exists():
        return {"ok": True, "available": False, "active": None, "waiting_count": 0, "waiting": [], "updated_at": 0}
    try:
        data = json.loads(QUEUE_STATE_PATH.read_text(encoding="utf-8"))
        data["ok"] = True
        data["available"] = True
        return data
    except Exception as e:
        return {"ok": False, "error": str(e), "active": None, "waiting_count": 0, "waiting": []}


def manage_cache(action: str = "list", query: str = "", cache_key: str = "", limit: int = 50) -> dict:
    act = (action or "list").strip().lower()
    if act == "clear":
        try:
            deleted = _clear_cache_db()
            invalidate_caches("db_stats")
            return {"ok": True, "deleted": deleted, "message": f"Кэш очищен (удалено {deleted})"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    if act == "delete":
        key = (cache_key or "").strip()
        if not key:
            return {"ok": False, "error": "Не указан cache_key"}
        if not DB_PATH.exists():
            return {"ok": False, "error": "База cache.db не найдена"}
        try:
            with _DB_WRITE_LOCK:
                with sqlite3.connect(str(DB_PATH), timeout=5) as conn:
                    _ensure_db_tables(conn)
                    cur = conn.execute("DELETE FROM file_cache WHERE cache_key = ?", (key,))
                    conn.commit()
            invalidate_caches("db_stats")
            return {"ok": True, "deleted": cur.rowcount, "message": "Запись удалена"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # Default: list / search
    if not DB_PATH.exists():
        return {"ok": True, "items": [], "total": 0, "db_size": 0}
    q = (query or "").strip()
    lim = max(1, min(int(limit or 50), 200))
    try:
        with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5) as conn:
            total = conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()[0]
            if q:
                pat = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT cache_key, kind, title, performer, duration, created_at
                    FROM file_cache
                    WHERE title LIKE ? OR performer LIKE ? OR cache_key LIKE ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (pat, pat, pat, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT cache_key, kind, title, performer, duration, created_at
                    FROM file_cache
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        items = [
            {
                "cache_key": r[0],
                "kind": r[1],
                "title": r[2] or "",
                "performer": r[3] or "",
                "duration": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]
        return {"ok": True, "items": items, "total": total, "db_size": _get_db_size_bytes()}
    except sqlite3.OperationalError:
        return {"ok": True, "items": [], "total": 0, "db_size": _get_db_size_bytes()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def create_db_backup_bytes() -> bytes:
    """Create a consistent SQLite backup snapshot in memory via a temp file."""
    if not DB_PATH.exists():
        return b""
    fd, tmp_name = tempfile.mkstemp(prefix="cache_bak_", suffix=".db")
    os.close(fd)
    try:
        with sqlite3.connect(str(DB_PATH), timeout=10) as src:
            with sqlite3.connect(tmp_name) as dst:
                src.backup(dst)
        return Path(tmp_name).read_bytes()
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def create_full_backup_tar_gz() -> bytes:
    """Create a .tar.gz containing consistent cache.db backup and .env (if present)."""
    import io
    import tarfile

    buf = io.BytesIO()
    now = time.time()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if DB_PATH.exists():
            db_bytes = create_db_backup_bytes()
            if db_bytes:
                ti = tarfile.TarInfo(name="cache.db")
                ti.size = len(db_bytes)
                ti.mtime = int(now)
                tar.addfile(ti, io.BytesIO(db_bytes))
        if ENV_PATH.exists():
            env_bytes = ENV_PATH.read_bytes()
            ti = tarfile.TarInfo(name=".env")
            ti.size = len(env_bytes)
            ti.mtime = int(now)
            ti.mode = 0o600
            tar.addfile(ti, io.BytesIO(env_bytes))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Multi-bot Spaces (изолированные пространства для запуска нескольких ботов)
# ---------------------------------------------------------------------------

def _validate_space_id(raw: str) -> str:
    sid = (raw or "").strip().lower()
    if not sid:
        return ""
    if sid in RESERVED_SPACE_IDS:
        return ""
    if not SPACE_ID_RE.match(sid):
        return ""
    return sid


def _slugify_space_id(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (name or "").lower()).strip("-_")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:24]
    if not cleaned or cleaned in RESERVED_SPACE_IDS:
        cleaned = f"bot-{int(time.time()) % 10000}"
    if not cleaned[0].isalnum():
        cleaned = "b-" + cleaned
    return cleaned[:32]


def _space_dir(space_id: str) -> Path:
    return (SPACES_DIR / space_id).resolve()


def _space_tmux_name(space_id: str) -> str:
    return "bot" if space_id == "default" else f"bot-{space_id}"


def _read_env_at(path: Path) -> dict:
    data = {}
    if not path.exists():
        return data
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            data[key] = val
    except OSError:
        pass
    return data


def _write_env_at(path: Path, updates: dict, delete_keys=None) -> tuple:
    """Atomically update a .env file. Returns (ok, error_or_empty, changed_keys)."""
    delete_set = {str(k).strip() for k in (delete_keys or []) if str(k).strip()}
    clean_updates = {}
    for k, v in (updates or {}).items():
        key = str(k).strip()
        if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            return False, f"Недопустимое имя переменной: {key}", []
        if v is None:
            continue
        val = str(v).strip()
        if "\n" in val or "\r" in val:
            return False, f"Недопустимый перевод строки в {key}", []
        clean_updates[key] = val

    existing_lines = []
    if path.exists():
        try:
            existing_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            existing_lines = []

    current_env = _read_env_at(path)
    changed_keys = [k for k, v in clean_updates.items() if current_env.get(k, "") != v]
    for k in delete_set:
        if k in current_env:
            changed_keys.append(k)

    seen = set()
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in delete_set and k not in clean_updates:
                continue
            if k in clean_updates:
                if k not in seen:
                    new_lines.append(f"{k}={clean_updates[k]}")
                    seen.add(k)
                continue
        new_lines.append(line)

    for k, v in clean_updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    content = ("\n".join(new_lines).rstrip("\n") + "\n") if new_lines else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.tmp.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        if os.name == "posix":
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception as e:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        return False, f"Не удалось записать .env: {e}", []
    return True, "", changed_keys


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{path}{suffix}")
        if p.exists():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/\-]{1,64}$")
GITHUB_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _normalize_git_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if any(ch in url for ch in ("\n", "\r", "\t", " ")) or url.startswith("-"):
        return ""
    if GITHUB_SLUG_RE.match(url):
        return f"https://github.com/{url}.git"
    if re.match(r"^(https?://|git@|ssh://)", url):
        return url
    return ""


def _validate_git_branch(raw: str) -> str:
    br = (raw or "").strip()
    if not br:
        return ""
    if br.startswith("-") or ".." in br or not GIT_BRANCH_RE.match(br):
        return ""
    return br


def _git_repo_slug(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", url.strip())
    if m:
        return m.group(1)
    return ""


def _run_git_cmd(args, timeout: int = 60, cwd=None, git_token: str = ""):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    cmd = ["git"]
    tok = (git_token or "").strip()
    if tok:
        b64 = base64.b64encode(f"x-access-token:{tok}".encode("utf-8")).decode("ascii")
        cmd.extend([
            "-c",
            f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64}",
        ])
    cmd.extend(args)
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = res.stdout.strip()
        err = res.stderr.strip()
        if tok:
            out = out.replace(tok, "***")
            err = err.replace(tok, "***")
        return res.returncode, out, err
    except subprocess.TimeoutExpired:
        return None, "", "Таймаут выполнения git"
    except (FileNotFoundError, OSError) as e:
        return None, "", f"git недоступен: {e}"


def _detect_space_entrypoint(app_dir: Path) -> str:
    if not app_dir.is_dir():
        return "python -u main.py"
    for candidate in ("bot.py", "main.py", "app.py", "run.py", "server.py"):
        if (app_dir / candidate).is_file():
            return f"python -u {candidate}"
    if (app_dir / "start.sh").is_file():
        return "sh start.sh"
    if (app_dir / "index.js").is_file():
        return "node index.js"
    return "python -u main.py"


def _get_space_git_info(app_dir: Path, meta: dict) -> dict:
    info = {
        "has_repo": False,
        "branch": (meta.get("git_branch") or "").strip(),
        "commit": "",
        "commit_msg": "",
        "commit_time": 0,
        "remote_url": (meta.get("git_url") or "").strip(),
        "slug": _git_repo_slug(meta.get("git_url") or ""),
        "has_requirements": (app_dir / "requirements.txt").is_file(),
    }
    if not (app_dir / ".git").is_dir():
        return info
    info["has_repo"] = True
    rc, br, _ = _run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"], timeout=3, cwd=app_dir)
    if rc == 0 and br and br != "HEAD":
        info["branch"] = br
    rc, log_out, _ = _run_git_cmd(
        ["log", "-1", "--format=%h%x1f%ct%x1f%s"],
        timeout=3,
        cwd=app_dir,
    )
    if rc == 0 and log_out:
        parts = log_out.split("\x1f", 2)
        if len(parts) == 3:
            info["commit"] = parts[0].strip()
            try:
                info["commit_time"] = int(parts[1].strip())
            except ValueError:
                info["commit_time"] = 0
            info["commit_msg"] = parts[2].strip()[:80]
    if not info["remote_url"]:
        rc, rem, _ = _run_git_cmd(["config", "--get", "remote.origin.url"], timeout=3, cwd=app_dir)
        if rc == 0 and rem:
            info["remote_url"] = rem.strip()
            info["slug"] = _git_repo_slug(info["remote_url"])
    return info


def _install_space_requirements(app_dir: Path) -> tuple:
    req_file = app_dir / "requirements.txt"
    if not req_file.is_file():
        return True, ""
    rc, out, err = _run_cmd(
        [sys.executable, "-m", "pip", "install", "-q", "-r", str(req_file)],
        timeout=180,
        cwd=app_dir,
    )
    if rc == 0:
        return True, "зависимости установлены"
    return False, (err or out or "ошибка pip install")[:180]


def _clone_space_repo(sdir: Path, git_url: str, git_branch: str = "", git_token: str = "") -> tuple:
    """Clone git_url safely into spaces/<id>/app via staging dir. Returns (ok, err_or_note)."""
    tmp_dir = sdir / ".app_tmp"
    app_dir = sdir / "app"
    old_dir = sdir / ".app_old"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)

    args = ["clone", "--depth", "1"]
    if git_branch:
        args.extend(["--branch", git_branch, "--single-branch"])
    args.extend([git_url, str(tmp_dir)])

    rc, out, err = _run_git_cmd(args, timeout=120, cwd=sdir, git_token=git_token)
    if rc != 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False, f"Ошибка git clone: {(err or out or 'не удалось клонировать')[:200]}"

    if app_dir.exists():
        app_dir.rename(old_dir)
    try:
        tmp_dir.rename(app_dir)
    except OSError as e:
        if old_dir.exists() and not app_dir.exists():
            old_dir.rename(app_dir)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False, f"Не удалось сохранить папку app/: {e}"
    if old_dir.exists():
        shutil.rmtree(old_dir, ignore_errors=True)

    note = ""
    if (app_dir / "requirements.txt").is_file():
        pip_ok, pip_msg = _install_space_requirements(app_dir)
        note = pip_msg if pip_ok else f"внимание: {pip_msg}"
    return True, note


def _write_space_run_script(meta: dict) -> Path:
    sid = meta["id"]
    sdir = _space_dir(sid)
    sdir.mkdir(parents=True, exist_ok=True)
    kind = meta.get("kind", "media-bot")
    cmd = (meta.get("command") or "").strip()
    app_dir = sdir / "app"
    work_dir = app_dir if (kind == "custom" and app_dir.is_dir()) else sdir

    sdir_q = shlex.quote(str(sdir))
    repo_q = shlex.quote(str(REPO_DIR))
    work_q = shlex.quote(str(work_dir))

    if kind == "media-bot":
        run_block = f"""    if [ -z "$BOT_TOKEN" ]; then
        echo "[$(date '+%F %T')] BOT_TOKEN не задан для пространства {sid}"
        sleep 15
        continue
    fi
    DATA_DIR={sdir_q} python -u {repo_q}/bot.py"""
    else:
        exec_cmd = cmd or "python -u main.py"
        run_block = f"""    {exec_cmd}"""

    script = f"""#!/bin/sh
# Auto-generated runner for space: {sid}
SPACE_DIR={sdir_q}
WORK_DIR={work_q}
cd "$WORK_DIR" || exit 1

while true; do
    if [ -f "$SPACE_DIR/.env" ]; then
        set -a
        . "$SPACE_DIR/.env"
        set +a
    fi

{run_block}
    EXIT_CODE=$?
    echo "[$(date '+%F %T')] process exited (code $EXIT_CODE), restarting in 5s..."
    sleep 5
done
"""
    run_path = sdir / "run.sh"
    run_path.write_text(script, encoding="utf-8", newline="\n")
    if os.name == "posix":
        try:
            os.chmod(run_path, 0o755)
        except OSError:
            pass
    return run_path


def _load_space_meta(space_id: str):
    sdir = _space_dir(space_id)
    meta_file = sdir / "space.json"
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data["id"] = space_id
            return data
    except (OSError, ValueError):
        pass
    return None


def _save_space_meta(meta: dict):
    sdir = _space_dir(meta["id"])
    sdir.mkdir(parents=True, exist_ok=True)
    meta_file = sdir / "space.json"
    meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _mask_env_dict(env: dict) -> list:
    items = []
    for k, v in env.items():
        is_secret = any(s in k.upper() for s in ("TOKEN", "SECRET", "KEY", "PASS", "PIN"))
        items.append({
            "key": k,
            "is_secret": is_secret,
            "configured": bool(v),
            "value": "" if is_secret else v,
            "preview": _mask_value(v) if is_secret else v,
        })
    return items


def _build_space_summary(meta: dict, sessions: set) -> dict:
    sid = meta["id"]
    is_default = sid == "default"
    if is_default:
        sdir = REPO_DIR
        tmux_name = "bot"
        env = read_env_file()
        paused = BOT_PAUSED_FILE.exists()
        db_path = DB_PATH
        kind = "media-bot"
        app_dir = REPO_DIR
    else:
        sdir = _space_dir(sid)
        tmux_name = _space_tmux_name(sid)
        env = _read_env_at(sdir / ".env")
        paused = (sdir / ".paused").exists()
        db_path = sdir / "cache.db"
        kind = meta.get("kind", "media-bot")
        app_dir = sdir / "app"

    token = env.get("BOT_TOKEN", "")
    gh_token = env.get("GITHUB_TOKEN", "")
    git_info = _get_space_git_info(app_dir, meta)
    return {
        "id": sid,
        "name": meta.get("name", sid),
        "kind": kind,
        "is_default": is_default,
        "tmux_session": tmux_name,
        "running": tmux_name in sessions,
        "paused": paused,
        "command": meta.get("command", ""),
        "git_url": git_info["remote_url"] or meta.get("git_url", ""),
        "git_slug": git_info["slug"],
        "git_branch": git_info["branch"],
        "git_commit": git_info["commit"],
        "git_commit_msg": git_info["commit_msg"],
        "git_commit_time": git_info["commit_time"],
        "git_token_configured": bool(gh_token.strip()),
        "has_app_repo": git_info["has_repo"],
        "has_requirements": git_info["has_requirements"],
        "auto_update": bool(meta.get("auto_update", False)),
        "token_configured": bool(token.strip()),
        "token_preview": _mask_value(token),
        "admin_id": env.get("ADMIN_ID", ""),
        "env_count": len(env),
        "env_items": _mask_env_dict(env),
        "db_size": _dir_size_bytes(db_path) if db_path.exists() else 0,
        "created_at": meta.get("created_at", 0),
        "path": str(sdir),
    }


def list_spaces(force: bool = False) -> list:
    sessions = _tmux_sessions()
    result = [
        _build_space_summary(
            {
                "id": "default",
                "name": "Основной бот (tg-media-bot)",
                "kind": "media-bot",
                "command": "python -u bot.py",
                "git_url": "",
                "created_at": 0,
            },
            sessions,
        )
    ]
    if SPACES_DIR.is_dir():
        for entry in sorted(SPACES_DIR.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            sid = _validate_space_id(entry.name)
            if not sid:
                continue
            meta = _load_space_meta(sid)
            if meta is None:
                continue
            result.append(_build_space_summary(meta, sessions))
    return result


def create_space(
    name: str,
    space_id: str = "",
    kind: str = "media-bot",
    command: str = "",
    git_url: str = "",
    git_branch: str = "",
    git_token: str = "",
    auto_update: bool = False,
    bot_token: str = "",
    admin_id: str = "",
    extra_env: dict = None,
    auto_start: bool = False,
) -> dict:
    clean_name = (name or "").strip()[:64]
    if not clean_name:
        return {"ok": False, "error": "Укажи название пространства"}

    sid = _validate_space_id(space_id) if space_id else _slugify_space_id(clean_name)
    if not sid:
        return {
            "ok": False,
            "error": "ID должен содержать только латиницу (a-z), цифры, «-» и «_» (не default/bot/panel/deploy)",
        }

    sdir = _space_dir(sid)
    if sdir.exists():
        return {"ok": False, "error": f"Пространство «{sid}» уже существует"}

    sp_kind = "custom" if kind == "custom" else "media-bot"
    clean_cmd = (command or "").strip()
    raw_git = (git_url or "").strip()
    clean_git = _normalize_git_url(raw_git) if raw_git else ""
    clean_branch = _validate_git_branch(git_branch)
    clean_gh_token = (git_token or "").strip()

    if raw_git and not clean_git:
        return {
            "ok": False,
            "error": "Некорректный Git URL (поддерживается owner/repo, https://, ssh:// или git@)",
        }
    if (git_branch or "").strip() and not clean_branch:
        return {"ok": False, "error": "Некорректное имя ветки"}

    if admin_id and str(admin_id).strip():
        try:
            int(str(admin_id).strip())
        except ValueError:
            return {"ok": False, "error": "ADMIN_ID должен быть числом"}

    SPACES_DIR.mkdir(parents=True, exist_ok=True)
    sdir.mkdir(parents=True, exist_ok=True)

    clone_note = ""
    if sp_kind == "custom" and clean_git:
        ok_clone, clone_note = _clone_space_repo(
            sdir,
            clean_git,
            git_branch=clean_branch,
            git_token=clean_gh_token,
        )
        if not ok_clone:
            shutil.rmtree(sdir, ignore_errors=True)
            return {"ok": False, "error": clone_note}
        if not clean_cmd:
            clean_cmd = _detect_space_entrypoint(sdir / "app")

    if sp_kind == "custom" and not clean_cmd:
        clean_cmd = "python -u main.py"

    meta = {
        "id": sid,
        "name": clean_name,
        "kind": sp_kind,
        "command": clean_cmd if sp_kind == "custom" else "python -u bot.py",
        "git_url": clean_git if sp_kind == "custom" else "",
        "git_branch": clean_branch if sp_kind == "custom" else "",
        "auto_update": bool(auto_update) if (sp_kind == "custom" and clean_git) else False,
        "created_at": int(time.time()),
    }
    _save_space_meta(meta)

    env_data = {}
    if bot_token and str(bot_token).strip():
        env_data["BOT_TOKEN"] = str(bot_token).strip()
    if admin_id and str(admin_id).strip():
        env_data["ADMIN_ID"] = str(admin_id).strip()
    if clean_gh_token and sp_kind == "custom":
        env_data["GITHUB_TOKEN"] = clean_gh_token
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if str(k).strip() and v is not None:
                env_data[str(k).strip()] = str(v).strip()

    ok, err, _ = _write_env_at(sdir / ".env", env_data)
    if not ok:
        shutil.rmtree(sdir, ignore_errors=True)
        return {"ok": False, "error": err}

    _write_space_run_script(meta)

    msg = f"Пространство «{clean_name}» ({sid}) создано"
    if clone_note:
        msg += f" ({clone_note})"
    if auto_start:
        st_res = space_action(sid, "start")
        if st_res.get("ok"):
            msg += " и запущено"
        else:
            msg += f", но не запустилось: {st_res.get('error', '')}"

    return {
        "ok": True,
        "message": msg,
        "space": _build_space_summary(meta, _tmux_sessions()),
        "spaces": list_spaces(force=True),
    }


def update_space(
    space_id: str,
    name: str = None,
    command: str = None,
    git_url: str = None,
    git_branch: str = None,
    git_token: str = None,
    auto_update=None,
    bot_token: str = None,
    admin_id: str = None,
    extra_env: dict = None,
    delete_env_keys=None,
    restart_if_running: bool = True,
) -> dict:
    sid = _validate_space_id(space_id)
    if not sid:
        return {"ok": False, "error": "Нельзя изменять это пространство здесь"}
    meta = _load_space_meta(sid)
    if meta is None:
        return {"ok": False, "error": f"Пространство «{sid}» не найдено"}

    if name is not None and str(name).strip():
        meta["name"] = str(name).strip()[:64]
    if command is not None and meta.get("kind") == "custom":
        cmd = str(command).strip()
        if cmd:
            meta["command"] = cmd

    if admin_id is not None and str(admin_id).strip():
        try:
            int(str(admin_id).strip())
        except ValueError:
            return {"ok": False, "error": "ADMIN_ID должен быть числом"}

    sdir = _space_dir(sid)
    current_env = _read_env_at(sdir / ".env")
    env_updates = {}
    if bot_token is not None and str(bot_token).strip():
        env_updates["BOT_TOKEN"] = str(bot_token).strip()
    if admin_id is not None and str(admin_id).strip():
        env_updates["ADMIN_ID"] = str(admin_id).strip()
    if git_token is not None and str(git_token).strip() and meta.get("kind") == "custom":
        env_updates["GITHUB_TOKEN"] = str(git_token).strip()
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            key = str(k).strip()
            if not key or v is None:
                continue
            val = str(v).strip()
            if val == "" and any(s in key.upper() for s in ("TOKEN", "SECRET", "KEY", "PASS", "PIN")):
                continue
            env_updates[key] = val

    git_recloned = False
    clone_note = ""
    if meta.get("kind") == "custom":
        new_git_url = meta.get("git_url", "")
        new_branch = meta.get("git_branch", "")
        url_provided = git_url is not None and str(git_url).strip() != ""
        br_provided = git_branch is not None
        if url_provided:
            norm = _normalize_git_url(str(git_url))
            if not norm:
                return {
                    "ok": False,
                    "error": "Некорректный Git URL (поддерживается owner/repo, https://, ssh:// или git@)",
                }
            new_git_url = norm
        if br_provided:
            br_raw = str(git_branch).strip()
            br_val = _validate_git_branch(br_raw)
            if br_raw and not br_val:
                return {"ok": False, "error": "Некорректное имя ветки"}
            new_branch = br_val

        need_clone = bool(new_git_url) and (
            new_git_url != meta.get("git_url", "")
            or (br_provided and new_branch != meta.get("git_branch", ""))
            or (url_provided and not (sdir / "app" / ".git").is_dir())
        )
        if need_clone:
            eff_gh_token = env_updates.get("GITHUB_TOKEN") or current_env.get("GITHUB_TOKEN", "")
            ok_clone, clone_note = _clone_space_repo(
                sdir,
                new_git_url,
                git_branch=new_branch,
                git_token=eff_gh_token,
            )
            if not ok_clone:
                return {"ok": False, "error": clone_note}
            meta["git_url"] = new_git_url
            meta["git_branch"] = new_branch
            if command is None or not str(command).strip():
                meta["command"] = _detect_space_entrypoint(sdir / "app")
            git_recloned = True
        elif br_provided:
            meta["git_branch"] = new_branch

        if auto_update is not None:
            meta["auto_update"] = bool(auto_update) and bool(meta.get("git_url") or (sdir / "app" / ".git").is_dir())

    if env_updates or delete_env_keys:
        ok, err, changed = _write_env_at(sdir / ".env", env_updates, delete_keys=delete_env_keys)
        if not ok:
            return {"ok": False, "error": err}
    else:
        changed = []

    _save_space_meta(meta)
    _write_space_run_script(meta)

    tmux_name = _space_tmux_name(sid)
    msg = "Настройки пространства сохранены"
    if git_recloned:
        msg += f", репозиторий подключён ({clone_note})" if clone_note else ", репозиторий подключён"
    if restart_if_running and _tmux_has(tmux_name) and (changed or command is not None or git_recloned):
        r = space_action(sid, "restart")
        if r.get("ok"):
            msg += ", бот перезапущен"

    return {
        "ok": True,
        "message": msg,
        "space": _build_space_summary(meta, _tmux_sessions()),
        "spaces": list_spaces(force=True),
    }


def _pull_space_repo(sid: str, meta: dict, restart_if_running: bool = True) -> dict:
    sdir = _space_dir(sid)
    app_dir = sdir / "app"
    tmux_name = _space_tmux_name(sid)
    if not (app_dir / ".git").is_dir():
        return {"ok": False, "error": "У этого пространства нет git-репозитория в папке app/"}

    env = _read_env_at(sdir / ".env")
    gh_token = env.get("GITHUB_TOKEN", "")
    rc_br, cur_br, _ = _run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"], timeout=5, cwd=app_dir)
    branch = (meta.get("git_branch") or "").strip() or (cur_br if rc_br == 0 and cur_br != "HEAD" else "")

    fetch_args = ["fetch", "--quiet", "origin"]
    if branch:
        fetch_args.append(branch)
    rc, out, err = _run_git_cmd(fetch_args, timeout=60, cwd=app_dir, git_token=gh_token)
    if rc != 0:
        return {"ok": False, "error": f"Ошибка git fetch: {(err or out or 'не удалось получить обновления')[:200]}"}

    rc_h, old_head, _ = _run_git_cmd(["rev-parse", "HEAD"], timeout=5, cwd=app_dir)
    target_ref = "FETCH_HEAD"
    rc_r, new_head, _ = _run_git_cmd(["rev-parse", target_ref], timeout=5, cwd=app_dir)
    if rc_h == 0 and rc_r == 0 and old_head == new_head:
        return {
            "ok": True,
            "updated": False,
            "message": f"Уже актуальная версия ({old_head[:7]})",
            "spaces": list_spaces(force=True),
        }

    req_changed = False
    if rc_h == 0 and rc_r == 0:
        rc_d, diff_out, _ = _run_git_cmd(
            ["diff", "--name-only", old_head, new_head],
            timeout=5,
            cwd=app_dir,
        )
        if rc_d == 0 and "requirements.txt" in diff_out.splitlines():
            req_changed = True

    rc, out, err = _run_git_cmd(["merge", "--ff-only", target_ref], timeout=30, cwd=app_dir)
    if rc != 0:
        return {"ok": False, "error": f"Ошибка git pull: {(err or out)[:200]}"}

    parts = [f"Код обновлён: {old_head[:7]} → {new_head[:7]}" if (old_head and new_head) else "Код обновлён"]
    if req_changed:
        pip_ok, pip_msg = _install_space_requirements(app_dir)
        parts.append(pip_msg if pip_ok else f"ошибка pip: {pip_msg}")
    if restart_if_running and _tmux_has(tmux_name):
        space_action(sid, "restart")
        parts.append("бот перезапущен")
    return {"ok": True, "updated": True, "message": ", ".join(parts), "spaces": list_spaces(force=True)}


def auto_update_spaces() -> list:
    """Pull updates for custom spaces with auto_update enabled. Safe to run periodically."""
    results = []
    if not SPACES_DIR.is_dir():
        return results
    for entry in sorted(SPACES_DIR.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        sid = _validate_space_id(entry.name)
        if not sid:
            continue
        meta = _load_space_meta(sid)
        if not meta or meta.get("kind") != "custom" or not meta.get("auto_update"):
            continue
        if not ((entry / "app" / ".git").is_dir()):
            continue
        res = _pull_space_repo(sid, meta, restart_if_running=True)
        results.append({"id": sid, "ok": res.get("ok"), "updated": res.get("updated", False), "message": res.get("message") or res.get("error", "")})
    return results


def space_action(space_id: str, action: str) -> dict:
    raw_id = (space_id or "").strip().lower()
    act = (action or "").strip().lower()

    if raw_id == "default":
        if act == "start":
            res = run_server_action("start_bot")
        elif act == "stop":
            res = run_server_action("stop_bot")
        elif act == "restart":
            res = run_server_action("restart_bot")
        else:
            return {"ok": False, "error": "Для основного бота доступны только start / stop / restart"}
        res["spaces"] = list_spaces(force=True)
        return res

    sid = _validate_space_id(raw_id)
    if not sid:
        return {"ok": False, "error": "Некорректный ID пространства"}
    meta = _load_space_meta(sid)
    if meta is None:
        return {"ok": False, "error": f"Пространство «{sid}» не найдено"}

    sdir = _space_dir(sid)
    tmux_name = _space_tmux_name(sid)
    paused_file = sdir / ".paused"

    if act == "start":
        if paused_file.exists():
            try:
                paused_file.unlink()
            except OSError:
                pass
        if _tmux_has(tmux_name):
            return {"ok": True, "message": f"{meta['name']} уже запущен", "spaces": list_spaces(force=True)}
        run_path = _write_space_run_script(meta)
        rc, _, err = _run_cmd(
            ["tmux", "new", "-d", "-s", tmux_name, f"sh {shlex.quote(str(run_path))}"],
            timeout=6,
        )
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": f"Пространство «{meta['name']}» запущено", "spaces": list_spaces(force=True)}
        return {"ok": False, "error": err or f"Не удалось запустить tmux-сессию {tmux_name}"}

    if act == "stop":
        try:
            paused_file.write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            pass
        _run_cmd(["sh", "-c", _kill_tmux_session_script(tmux_name)], timeout=6)
        invalidate_caches("services")
        return {"ok": True, "message": f"Пространство «{meta['name']}» остановлено", "spaces": list_spaces(force=True)}

    if act == "restart":
        if paused_file.exists():
            try:
                paused_file.unlink()
            except OSError:
                pass
        run_path = _write_space_run_script(meta)
        script = (
            f"{_kill_tmux_session_script(tmux_name)}; "
            "sleep 1; "
            f"tmux new -d -s {shlex.quote(tmux_name)} 'sh {shlex.quote(str(run_path))}'"
        )
        rc, _, err = _run_cmd(["sh", "-c", script], timeout=10)
        invalidate_caches("services")
        if rc == 0:
            return {"ok": True, "message": f"Пространство «{meta['name']}» перезапущено", "spaces": list_spaces(force=True)}
        return {"ok": False, "error": err or f"Не удалось перезапустить {tmux_name}"}

    if act == "git_pull":
        return _pull_space_repo(sid, meta, restart_if_running=True)

    if act == "git_check":
        app_dir = sdir / "app"
        if not (app_dir / ".git").is_dir():
            return {"ok": False, "error": "У этого пространства нет git-репозитория в папке app/"}
        env = _read_env_at(sdir / ".env")
        gh_token = env.get("GITHUB_TOKEN", "")
        rc_br, cur_br, _ = _run_git_cmd(["rev-parse", "--abbrev-ref", "HEAD"], timeout=5, cwd=app_dir)
        branch = (meta.get("git_branch") or "").strip() or (cur_br if rc_br == 0 and cur_br != "HEAD" else "")
        fetch_args = ["fetch", "--quiet", "origin"]
        if branch:
            fetch_args.append(branch)
        rc, out, err = _run_git_cmd(fetch_args, timeout=45, cwd=app_dir, git_token=gh_token)
        if rc != 0:
            return {"ok": False, "error": f"Ошибка проверки: {(err or out)[:200]}"}
        rc_h, cur_h, _ = _run_git_cmd(["rev-parse", "--short", "HEAD"], timeout=5, cwd=app_dir)
        rc_f, rem_h, _ = _run_git_cmd(["rev-parse", "--short", "FETCH_HEAD"], timeout=5, cwd=app_dir)
        if rc_h == 0 and rc_f == 0 and cur_h == rem_h:
            return {
                "ok": True,
                "has_update": False,
                "message": f"Обновлений нет (коммит {cur_h})",
                "spaces": list_spaces(force=True),
            }
        rc_l, rem_msg, _ = _run_git_cmd(["log", "-1", "--format=%s", "FETCH_HEAD"], timeout=5, cwd=app_dir)
        summary = f" ({rem_msg[:60]})" if (rc_l == 0 and rem_msg) else ""
        return {
            "ok": True,
            "has_update": True,
            "message": f"Доступно обновление: {cur_h} → {rem_h}{summary}",
            "spaces": list_spaces(force=True),
        }

    if act == "pip_install":
        app_dir = sdir / "app"
        if not (app_dir / "requirements.txt").is_file():
            return {"ok": False, "error": "Файл requirements.txt не найден в папке app/"}
        pip_ok, pip_msg = _install_space_requirements(app_dir)
        if pip_ok:
            return {"ok": True, "message": f"Готово: {pip_msg}", "spaces": list_spaces(force=True)}
        return {"ok": False, "error": f"Ошибка pip install: {pip_msg}"}

    if act == "delete":
        _run_cmd(["sh", "-c", _kill_tmux_session_script(tmux_name)], timeout=6)
        try:
            shutil.rmtree(sdir)
        except OSError as e:
            return {"ok": False, "error": f"Не удалось удалить папку: {e}"}
        invalidate_caches("services")
        return {"ok": True, "message": f"Пространство «{meta['name']}» ({sid}) удалено", "spaces": list_spaces(force=True)}

    return {"ok": False, "error": f"Неизвестное действие: {act}"}


def get_space_logs(space_id: str, lines: int = 200, since_sig: str = "") -> dict:
    raw_id = (space_id or "default").strip().lower()
    if raw_id == "default":
        return get_logs(source="bot", lines=lines, since_sig=since_sig)

    sid = _validate_space_id(raw_id)
    if not sid:
        return {"ok": False, "source": raw_id, "text": "Некорректный ID пространства", "sig": ""}
    meta = _load_space_meta(sid)
    if meta is None:
        return {"ok": False, "source": sid, "text": f"Пространство «{sid}» не найдено", "sig": ""}

    lines = max(10, min(1000, int(lines)))
    tmux_name = _space_tmux_name(sid)
    sdir = _space_dir(sid)
    size_bytes = 0
    rc, out, _ = _run_cmd(["tmux", "capture-pane", "-pt", tmux_name, "-S", f"-{lines}"], timeout=3)
    if rc == 0:
        text = "\n".join(out.splitlines()[-lines:]).rstrip() or f"Сессия {tmux_name} запущена, вывод пока пуст."
        size_bytes = len(text.encode("utf-8", errors="replace"))
    else:
        fallback, size_bytes = _tail_file(sdir / "bot.log", lines)
        if fallback:
            text = fallback
        elif (sdir / ".paused").exists():
            text = "Бот остановлен вручную (нажми «Старт» в пространстве)."
        else:
            text = f"tmux-сессия {tmux_name} не найдена."

    sig = _log_sig(text)
    if since_sig and since_sig == sig:
        return {"ok": True, "source": sid, "unchanged": True, "sig": sig, "size_bytes": size_bytes}
    return {
        "ok": True,
        "source": sid,
        "text": text,
        "sig": sig,
        "line_count": len(text.splitlines()) if text else 0,
        "size_bytes": size_bytes,
    }


