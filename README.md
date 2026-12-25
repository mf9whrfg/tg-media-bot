# tg-media-bot

Telegram-бот для скачивания видео (TikTok, YouTube) и музыки (YouTube, SoundCloud, Spotify) в Termux.

Возможности:
- TikTok: видео или только аудио (inline-кнопки)
- YouTube: выбор качества `360p / 720p / 1080p` или аудио MP3
- Spotify / YouTube Music / SoundCloud: треки с обложкой и метаданными
- Плейлисты YouTube и Spotify (альбомы/плейлисты, до 50 треков)
- Поиск музыки по тексту или `/music <запрос>` (топ-5 кнопками)
- Очистка tracking-параметров в ссылках
- Прогресс-бар скачивания (обновляется раз в ~2.5 сек)
- Локальный SQLite-кэш `file_id` (`cache.db`) для мгновенной повторной отправки

Зависимости на телефоне:
- `pkg install python ffmpeg git tmux openssh`
- `pip install -r requirements.txt`

Запуск:
Создать `.env` с `BOT_TOKEN=...` и запустить `sh start-bot.sh`.

Автодеплой:
`autodeploy.sh` каждые 30 секунд проверяет `origin/main` и при новых коммитах делает `git reset --hard`, при необходимости обновляет `requirements.txt` и перезапускает tmux-сессию `bot`.
Лог обновлений: `~/bot/deploy.log`.
