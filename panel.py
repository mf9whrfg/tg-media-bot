"""Zero-dependency HTTP Web Control Panel (PWA) for Redmi 9A Termux server."""

import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import signal
import sys
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import server_utils

UI_DIR = Path(__file__).resolve().parent / "panel_ui"

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}

SESSION_COOKIE = "panel_session"
SESSION_TTL = 7 * 24 * 3600
MAX_LOGIN_FAILURES = 5
LOGIN_COOLDOWN_SEC = 30
GZIP_MIN_BYTES = 256
HISTORY_COLLECT_INTERVAL = 60

_SESSIONS = {}  # token -> created_at
_SESSIONS_LOCK = threading.Lock()
_LOGIN_ATTEMPTS = {}  # ip -> (fail_count, locked_until)
_LOGIN_LOCK = threading.Lock()
_STATIC_CACHE = {}  # resolved path -> (mtime_ns, raw, gz, etag)
_STATIC_LOCK = threading.Lock()


def _load_static_cached(fpath: Path):
    """Return (raw_bytes, gz_bytes_or_none, etag_str) cached in memory by mtime_ns."""
    st = fpath.stat()
    key = str(fpath)
    with _STATIC_LOCK:
        entry = _STATIC_CACHE.get(key)
        if entry and entry[0] == st.st_mtime_ns:
            return entry[1], entry[2], entry[3]
    raw = fpath.read_bytes()
    gz = gzip.compress(raw, compresslevel=6) if len(raw) >= GZIP_MIN_BYTES else None
    etag = '"' + hashlib.blake2b(raw, digest_size=6).hexdigest() + '"'
    with _STATIC_LOCK:
        _STATIC_CACHE[key] = (st.st_mtime_ns, raw, gz, etag)
    return raw, gz, etag


def _get_panel_pin() -> str:
    env = server_utils.read_env_file()
    if "PANEL_PIN" in env:
        return env.get("PANEL_PIN", "").strip()
    return os.environ.get("PANEL_PIN", "").strip()


def _get_panel_port() -> int:
    env = server_utils.read_env_file()
    raw = os.environ.get("PANEL_PORT") or env.get("PANEL_PORT") or "8080"
    try:
        port = int(str(raw).strip())
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    return 8080


def _create_session() -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _SESSIONS_LOCK:
        expired = [k for k, ts in _SESSIONS.items() if now - ts > SESSION_TTL]
        for k in expired:
            _SESSIONS.pop(k, None)
        _SESSIONS[token] = now
    return token


def _is_valid_session(token: str) -> bool:
    if not token:
        return False
    now = time.time()
    with _SESSIONS_LOCK:
        ts = _SESSIONS.get(token)
        if ts is None:
            return False
        if now - ts > SESSION_TTL:
            _SESSIONS.pop(token, None)
            return False
        return True


def _revoke_session(token: str):
    if not token:
        return
    with _SESSIONS_LOCK:
        _SESSIONS.pop(token, None)


def _clear_other_sessions(keep_token: str = None):
    with _SESSIONS_LOCK:
        if keep_token and keep_token in _SESSIONS:
            ts = _SESSIONS[keep_token]
            _SESSIONS.clear()
            _SESSIONS[keep_token] = ts
        else:
            _SESSIONS.clear()


def _check_rate_limit(ip: str):
    now = time.time()
    with _LOGIN_LOCK:
        rec = _LOGIN_ATTEMPTS.get(ip)
        if not rec:
            return 0
        fails, locked_until = rec
        if locked_until > now:
            return int(locked_until - now) + 1
        if locked_until and locked_until <= now:
            _LOGIN_ATTEMPTS.pop(ip, None)
        return 0


def _record_login_failure(ip: str) -> int:
    now = time.time()
    with _LOGIN_LOCK:
        fails, _ = _LOGIN_ATTEMPTS.get(ip, (0, 0))
        fails += 1
        if fails >= MAX_LOGIN_FAILURES:
            _LOGIN_ATTEMPTS[ip] = (0, now + LOGIN_COOLDOWN_SEC)
            return LOGIN_COOLDOWN_SEC
        _LOGIN_ATTEMPTS[ip] = (fails, 0)
        return 0


def _reset_login_failures(ip: str):
    with _LOGIN_LOCK:
        _LOGIN_ATTEMPTS.pop(ip, None)


class PanelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_port_ref = 8080

    def log_message(self, fmt, *args):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{ts}] {self.address_string()} {fmt % args}\n")
        sys.stdout.flush()

    def _get_cookie_token(self) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except cookies.CookieError:
            return ""
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _is_authenticated(self) -> bool:
        pin = _get_panel_pin()
        if not pin:
            return True
        return _is_valid_session(self._get_cookie_token())

    def _accepts_gzip(self) -> bool:
        return "gzip" in self.headers.get("Accept-Encoding", "").lower()

    def _send_bytes(self, code: int, body: bytes, content_type: str, extra_headers=None, gz_body=None, cache_control="no-store"):
        use_gz = False
        out = body
        if self._accepts_gzip():
            if gz_body is not None:
                out = gz_body
                use_gz = True
            elif len(body) >= GZIP_MIN_BYTES:
                compressed = gzip.compress(body, compresslevel=5)
                if len(compressed) < len(body):
                    out = compressed
                    use_gz = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(out)

    def _send_json(self, code: int, payload: dict, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _serve_static(self, fpath: Path, ctype: str):
        if not fpath.exists():
            self._send_json(404, {"ok": False, "error": "Файл интерфейса не найден"})
            return
        try:
            raw, gz, etag = _load_static_cached(fpath)
        except OSError:
            self._send_json(500, {"ok": False, "error": "Ошибка чтения файла"})
            return
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self._send_bytes(
            200,
            raw,
            ctype,
            extra_headers={"ETag": etag},
            gz_body=gz,
            cache_control="no-cache",
        )

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return {}
        if length <= 0 or length > 1024 * 1024:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_json(401, {"ok": False, "error": "Требуется вход по PIN-коду"})
        return False

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in STATIC_FILES:
            fname, ctype = STATIC_FILES[path]
            self._serve_static(UI_DIR / fname, ctype)
            return

        if path == "/api/auth/status":
            pin = _get_panel_pin()
            self._send_json(
                200,
                {
                    "ok": True,
                    "auth_required": bool(pin),
                    "authenticated": self._is_authenticated(),
                },
            )
            return

        if path == "/api/status":
            if not self._require_auth():
                return
            qs = parse_qs(parsed.query)
            include_history = qs.get("history", ["1"])[0] != "0"
            force = qs.get("force", ["0"])[0] == "1"
            status = server_utils.get_full_status(
                self.server_port_ref,
                include_history=include_history,
                force=force,
            )
            self._send_json(200, status)
            return

        if path == "/api/history":
            if not self._require_auth():
                return
            self._send_json(200, {"ok": True, "history": server_utils.get_history()})
            return

        if path == "/api/logs":
            if not self._require_auth():
                return
            qs = parse_qs(parsed.query)
            source = qs.get("source", ["bot"])[0]
            if qs.get("download", ["0"])[0] == "1":
                safe_src = source if source in ("bot", "deploy", "panel") else "bot"
                lpath = server_utils.get_log_file_path(safe_src)
                if lpath.exists() and lpath.is_file():
                    data = lpath.read_bytes()
                else:
                    res = server_utils.get_logs(source=safe_src, lines=1000)
                    data = (res.get("text") or "").encode("utf-8", errors="replace")
                self._send_bytes(
                    200,
                    data,
                    "text/plain; charset=utf-8",
                    extra_headers={"Content-Disposition": f'attachment; filename="{safe_src}.log"'},
                )
                return
            since_sig = qs.get("since", [""])[0]
            try:
                lines = int(qs.get("lines", ["200"])[0])
            except ValueError:
                lines = 200
            self._send_json(200, server_utils.get_logs(source=source, lines=lines, since_sig=since_sig))
            return

        if path == "/api/env":
            if not self._require_auth():
                return
            self._send_json(200, {"ok": True, "env": server_utils.read_env_masked()})
            return

        if path == "/api/whitelist":
            if not self._require_auth():
                return
            self._send_json(200, server_utils.manage_whitelist("list"))
            return

        if path == "/api/queue":
            if not self._require_auth():
                return
            self._send_json(200, server_utils.get_queue_status())
            return

        if path == "/api/cache":
            if not self._require_auth():
                return
            qs = parse_qs(parsed.query)
            q = qs.get("q", [""])[0]
            try:
                limit = int(qs.get("limit", ["50"])[0])
            except ValueError:
                limit = 50
            self._send_json(200, server_utils.manage_cache("list", query=q, limit=limit))
            return

        if path == "/api/spaces":
            if not self._require_auth():
                return
            self._send_json(200, {"ok": True, "spaces": server_utils.list_spaces()})
            return

        if path == "/api/spaces/logs":
            if not self._require_auth():
                return
            qs = parse_qs(parsed.query)
            sid = qs.get("id", ["default"])[0]
            since_sig = qs.get("since", [""])[0]
            try:
                lines = int(qs.get("lines", ["200"])[0])
            except ValueError:
                lines = 200
            self._send_json(200, server_utils.get_space_logs(sid, lines=lines, since_sig=since_sig))
            return

        if path == "/api/backup/db":
            if not self._require_auth():
                return
            try:
                data = server_utils.create_db_backup_bytes()
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
                return
            if not data:
                self._send_json(404, {"ok": False, "error": "База cache.db не найдена"})
                return
            ts = time.strftime("%Y%m%d-%H%M")
            self._send_bytes(
                200,
                data,
                "application/octet-stream",
                extra_headers={"Content-Disposition": f'attachment; filename="cache-backup-{ts}.db"'},
            )
            return

        if path == "/api/backup/env":
            if not self._require_auth():
                return
            if not server_utils.ENV_PATH.exists():
                self._send_json(404, {"ok": False, "error": "Файл .env не найден"})
                return
            data = server_utils.ENV_PATH.read_bytes()
            ts = time.strftime("%Y%m%d-%H%M")
            self._send_bytes(
                200,
                data,
                "text/plain; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="env-backup-{ts}.txt"'},
            )
            return

        if path == "/api/backup/full":
            if not self._require_auth():
                return
            try:
                data = server_utils.create_full_backup_tar_gz()
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})
                return
            ts = time.strftime("%Y%m%d-%H%M")
            self._send_bytes(
                200,
                data,
                "application/gzip",
                extra_headers={"Content-Disposition": f'attachment; filename="tg-media-bot-backup-{ts}.tar.gz"'},
            )
            return

        # Unknown static asset fallback inside UI_DIR (guarded against traversal)
        if not path.startswith("/api/"):
            rel = path.lstrip("/")
            if rel and ".." not in rel:
                candidate = (UI_DIR / rel).resolve()
                if UI_DIR.resolve() in candidate.parents and candidate.is_file():
                    ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
                    self._serve_static(candidate, ctype)
                    return

        self._send_json(404, {"ok": False, "error": "Маршрут не найден"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._read_json()

        if path == "/api/login":
            pin = _get_panel_pin()
            if not pin:
                self._send_json(200, {"ok": True, "auth_required": False})
                return
            ip = self.client_address[0] if self.client_address else "unknown"
            wait = _check_rate_limit(ip)
            if wait > 0:
                self._send_json(
                    429,
                    {"ok": False, "error": f"Слишком много попыток. Подожди {wait} сек."},
                )
                return
            candidate = str(body.get("pin", "")).strip()
            if hmac.compare_digest(candidate, pin):
                _reset_login_failures(ip)
                token = _create_session()
                cookie_hdr = f"{SESSION_COOKIE}={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax"
                self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_hdr})
                return
            cooldown = _record_login_failure(ip)
            if cooldown:
                msg = f"Неверный PIN. Блокировка на {cooldown} сек."
            else:
                msg = "Неверный PIN-код"
            self._send_json(401, {"ok": False, "error": msg})
            return

        if path == "/api/logout":
            _revoke_session(self._get_cookie_token())
            cookie_hdr = f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie_hdr})
            return

        if path == "/api/action":
            if not self._require_auth():
                return
            action = str(body.get("action", "")).strip()
            if not action:
                self._send_json(400, {"ok": False, "error": "Не указано действие"})
                return
            res = server_utils.run_server_action(action, detached=(action == "restart_panel"))
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/env":
            if not self._require_auth():
                return
            res = server_utils.write_env_updates(body)
            if not res.get("ok"):
                self._send_json(400, res)
                return
            changed = res.get("changed_keys", [])
            notes = ["Настройки сохранены"]
            extra_headers = {}

            if "PANEL_PIN" in changed:
                new_pin = _get_panel_pin()
                if new_pin:
                    cur_tok = self._get_cookie_token()
                    if not _is_valid_session(cur_tok):
                        cur_tok = _create_session()
                        extra_headers["Set-Cookie"] = (
                            f"{SESSION_COOKIE}={cur_tok}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax"
                        )
                    _clear_other_sessions(keep_token=cur_tok)
                    notes.append("PIN обновлён (другие сессии сброшены)")
                else:
                    _clear_other_sessions()
                    notes.append("вход без PIN")

            if any(k in changed for k in ("BOT_TOKEN", "ADMIN_ID")):
                if not server_utils.BOT_PAUSED_FILE.exists():
                    bot_res = server_utils.run_server_action("restart_bot", detached=False)
                    if bot_res.get("ok"):
                        notes.append("бот перезапущен")
                    else:
                        notes.append("перезапусти бота вручную")

            if "PANEL_PORT" in changed:
                notes.append("для смены порта перезапусти панель")

            res["message"] = "; ".join(notes)
            self._send_json(200, res, extra_headers=extra_headers or None)
            return

        if path == "/api/whitelist":
            if not self._require_auth():
                return
            action = str(body.get("action", "list")).strip()
            user_id = body.get("user_id")
            note = str(body.get("note", ""))
            res = server_utils.manage_whitelist(action, user_id=user_id, note=note)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/cache":
            if not self._require_auth():
                return
            action = str(body.get("action", "list")).strip()
            cache_key = str(body.get("cache_key", "")).strip()
            query = str(body.get("query", "")).strip()
            res = server_utils.manage_cache(action, query=query, cache_key=cache_key)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/spaces/create":
            if not self._require_auth():
                return
            extra_env = body.get("extra_env") if isinstance(body.get("extra_env"), dict) else None
            res = server_utils.create_space(
                name=str(body.get("name", "")),
                space_id=str(body.get("id", "")),
                kind=str(body.get("kind", "media-bot")),
                command=str(body.get("command", "")),
                git_url=str(body.get("git_url", "")),
                git_branch=str(body.get("git_branch", "")),
                git_token=str(body.get("git_token", "")),
                auto_update=bool(body.get("auto_update", False)),
                bot_token=str(body.get("bot_token", "")),
                admin_id=str(body.get("admin_id", "")),
                extra_env=extra_env,
                auto_start=bool(body.get("auto_start", False)),
            )
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/spaces/update":
            if not self._require_auth():
                return
            extra_env = body.get("extra_env") if isinstance(body.get("extra_env"), dict) else None
            del_keys = body.get("delete_env_keys") if isinstance(body.get("delete_env_keys"), list) else None
            res = server_utils.update_space(
                space_id=str(body.get("id", "")),
                name=body.get("name"),
                command=body.get("command"),
                git_url=body.get("git_url"),
                git_branch=body.get("git_branch"),
                git_token=body.get("git_token"),
                auto_update=body.get("auto_update"),
                bot_token=body.get("bot_token"),
                admin_id=body.get("admin_id"),
                extra_env=extra_env,
                delete_env_keys=del_keys,
                restart_if_running=bool(body.get("restart_if_running", True)),
            )
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/spaces/action":
            if not self._require_auth():
                return
            sid = str(body.get("id", "")).strip()
            action = str(body.get("action", "")).strip()
            if not sid or not action:
                self._send_json(400, {"ok": False, "error": "Не указан ID пространства или действие"})
                return
            res = server_utils.space_action(sid, action)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        if path == "/api/exec":
            if not self._require_auth():
                return
            cmd = str(body.get("cmd", ""))
            res = server_utils.run_shell_command(cmd)
            self._send_json(200, res)
            return

        self._send_json(404, {"ok": False, "error": "Маршрут не найден"})


def _start_history_collector():
    def _loop():
        while True:
            try:
                server_utils.record_history_sample(force=False)
            except Exception:
                pass
            time.sleep(HISTORY_COLLECT_INTERVAL)

    t = threading.Thread(target=_loop, name="history-sampler", daemon=True)
    t.start()


def main():
    port = _get_panel_port()
    PanelHandler.server_port_ref = port
    _start_history_collector()
    httpd = ThreadingHTTPServer(("0.0.0.0", port), PanelHandler)
    httpd.daemon_threads = True

    def _shutdown(signum, frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _shutdown)
    except (AttributeError, ValueError):
        pass

    pin_state = "PIN enabled" if _get_panel_pin() else "no PIN"
    print(f"panel listening on 0.0.0.0:{port} ({pin_state})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
