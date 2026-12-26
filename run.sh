#!/data/data/com.termux/files/usr/bin/sh
# Keeps bot alive. Reads ~/bot/.env on every loop iteration.
REPO_DIR="$HOME/bot"
RUN_FILE="$REPO_DIR/.running_commit"
cd "$REPO_DIR" || exit 1

while true; do
    if [ -f "$REPO_DIR/.env" ]; then
        set -a
        . "$REPO_DIR/.env"
        set +a
    fi

    if [ -z "$BOT_TOKEN" ]; then
        echo "[$(date '+%F %T')] BOT_TOKEN not set; configure via Web Panel or ~/bot/.env"
        sleep 15
        continue
    fi

    git rev-parse HEAD > "$RUN_FILE" 2>/dev/null
    python -u bot.py
    echo "[$(date '+%F %T')] bot exited (code $?), restarting in 5s..."
    sleep 5
done
