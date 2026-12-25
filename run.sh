#!/data/data/com.termux/files/usr/bin/sh
# Keeps bot alive. Needs ~/bot/.env with BOT_TOKEN=...
cd "$HOME/bot" || exit 1
set -a; . ./.env; set +a
while true; do python bot.py; sleep 5; done
