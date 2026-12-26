#!/data/data/com.termux/files/usr/bin/sh
# Keeps the Web Control Panel (PWA) alive. Logs to ~/bot/panel.log.
REPO_DIR="$HOME/bot"
LOG="$REPO_DIR/panel.log"
cd "$REPO_DIR" || exit 1

while true; do
    if [ -f "$REPO_DIR/.env" ]; then
        set -a
        . "$REPO_DIR/.env"
        set +a
    fi

    if [ -f "$LOG" ]; then
        LOG_SIZE=$(wc -c < "$LOG" 2>/dev/null || echo 0)
        if [ "$LOG_SIZE" -gt 1048576 ]; then
            tail -n 300 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG"
        fi
    fi

    echo "[$(date '+%F %T')] starting panel.py" >> "$LOG"
    python -u panel.py >> "$LOG" 2>&1
    echo "[$(date '+%F %T')] panel exited (code $?), restarting in 3s..." >> "$LOG"
    sleep 3
done
