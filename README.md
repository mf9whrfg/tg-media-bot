# tg-media-bot

Telegram-бот для скачивания видео (TikTok, YouTube) и музыки (YouTube, SoundCloud, Spotify) в Termux.

Зависимости на телефоне:
- `pkg install python ffmpeg git tmux openssh`
- `pip install -r requirements.txt`

Запуск:
Создать `.env` с `BOT_TOKEN=...` и запустить `sh start-bot.sh`.

Автодеплой:
`autodeploy.sh` каждые 30 секунд проверяет `origin/main` и при новых коммитах делает `git reset --hard`, при необходимости обновляет `requirements.txt` и перезапускает tmux-сессию `bot`.
Лог обновлений: `~/bot/deploy.log`.
