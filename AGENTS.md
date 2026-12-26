# AGENTS.md

Правила и контекст репозитория `tg-media-bot` для AI-агентов.

## Обзор проекта
- Telegram-бот на Python (`pyTelegramBotAPI`, `yt-dlp`, `requests`, `ffmpeg`).
- Основной файл бота: `bot.py`.
- Общий модуль телеметрии и управления сервером (stdlib only): `server_utils.py`.
- Веб-панель управления сервером (PWA, stdlib only): `panel.py` + `panel_ui/` (`index.html`, `style.css`, `app.js`, `manifest.json`, `sw.js`, `icon.svg`).
- Скрипты Termux: `setup.sh` (однокомандная установка), `start-bot.sh`, `run.sh`, `run-panel.sh`, `autodeploy.sh`. Все `.sh` файлы должны быть строго с **LF** (`\n`).
- Целевое окружение: **Termux** на Android (Redmi 9A, 2 GB RAM, MIUI). `autodeploy.sh` каждые 30 секунд проверяет `origin/main`, делает `git reset --hard`, при изменении `requirements.txt` запускает `pip install`, перезапускает tmux-сессию `bot` (если нет `.bot_paused`) и `panel` (если менялись файлы панели).
- Зависимости: стараться не добавлять тяжёлые pip-пакеты (особенно с нативной сборкой), чтобы не ломать автодеплой в Termux. Для обработки обложек/медиа использовать `ffmpeg`.

## Командное меню Telegram (обязательно)
- При добавлении, переименовании или удалении **любой** команды бота (`/command`) обязательно обновляй:
  1. `BOT_COMMANDS` в `bot.py` (регистрируется автоматически при старте через `register_bot_commands()` → `bot.set_my_commands(BOT_COMMANDS)`).
  2. `HELP_TEXT` в `bot.py`.
  3. Список возможностей в `README.md`, если изменение заметно пользователю.

## Текущие команды
- `/start` — Обновить меню и показать возможности
- `/help` — Справка по боту
- `/music` — Поиск музыки по названию
- `/audio` — Скачать аудио по ссылке (MP3)
- `/clip` — Обрезать по таймкоду (`0:30-1:00`)
- `/stats` — Статистика и размер кэша

Скрытые команды (только для `ADMIN_ID` через `BotCommandScopeChat(ADMIN_ID)`, **не** добавлять в общий `BOT_COMMANDS` и `HELP_TEXT`):
- `/admin` — Админ-панель (вайтлист, пользователи, кэш, статистика, рассылка, управление сервером)
- `/broadcast` — Рассылка сообщения всем пользователям (админ)
- `/clearcache` — Очистить кэш (админ)

## Архитектурные детали
- Очередь загрузок: `DL_QUEUE = DownloadQueue()` (строго FIFO, 1 активная загрузка, уведомление о позиции в очереди).
- Кэш `file_id`, вайтлист, настройки и пользователи: SQLite-база `cache.db` (в `.gitignore`).
  - Таблицы: `file_cache`, `settings`, `whitelist`, `users`.
- Inline-кнопки: короткие ключи в `ACTION_CACHE` через `secrets.token_hex(4)` с TTL 30 минут.
- Прогресс-бар: `ProgressUpdater` с троттлингом `PROGRESS_INTERVAL = 2.5` сек, чтобы не ловить flood-лимиты Telegram.
- Лимиты: `MAX_BYTES = 49 * 1024 * 1024` (ограничение Telegram Bot API — 50 МБ), `MAX_PLAYLIST_ITEMS = 50`.
- Ошибки `bot.edit_message_text` с `"message is not modified"` безопасно игнорируются.
- Веб-панель: `panel.py` слушает `0.0.0.0:${PANEL_PORT:-8080}`, авторизация через `PANEL_PIN` (cookie-сессии с rate limit). Файл `.bot_paused` ставит автозапуск бота на паузу при ручной остановке из панели.

## Проверка перед коммитом
- Проверять синтаксис: `python3 -m py_compile bot.py server_utils.py panel.py`.
- Проверять LF в `*.sh`.
- Не коммитить `.env`, `deploy.log`, `panel.log`, `bot.log`, `cache.db`, `cache.db-*`, `.running_commit`, `.bot_paused`.
- Делать коммиты напрямую в `main` (если пользователь не просил ветку/PR), т.к. `autodeploy.sh` следит за `origin/main`.
