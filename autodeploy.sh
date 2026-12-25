#!/data/data/com.termux/files/usr/bin/sh
# Polls GitHub origin/main and auto-restarts the bot on new commits.
REPO_DIR="$HOME/bot"
LOG="$REPO_DIR/deploy.log"
INTERVAL=30
export GIT_TERMINAL_PROMPT=0

cd "$REPO_DIR" || exit 1
echo "[$(date '+%F %T')] autodeploy started (interval ${INTERVAL}s)" >> "$LOG"

while true; do
    if git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 fetch origin main --quiet 2>> "$LOG"; then
        LOCAL=$(git rev-parse HEAD 2>/dev/null)
        REMOTE=$(git rev-parse origin/main 2>/dev/null)
        if [ -n "$LOCAL" ] && [ -n "$REMOTE" ] && [ "$LOCAL" != "$REMOTE" ]; then
            echo "[$(date '+%F %T')] updating $LOCAL -> $REMOTE" >> "$LOG"
            REQ_CHANGED=0
            if git diff --name-only "$LOCAL" "$REMOTE" | grep -qx "requirements.txt"; then
                REQ_CHANGED=1
            fi
            BOOT_CHANGED=0
            if git diff --name-only "$LOCAL" "$REMOTE" | grep -qx "start-bot.sh"; then
                BOOT_CHANGED=1
            fi
            SELF_CHANGED=0
            if git diff --name-only "$LOCAL" "$REMOTE" | grep -qx "autodeploy.sh"; then
                SELF_CHANGED=1
            fi
            if git reset --hard "$REMOTE" >> "$LOG" 2>&1; then
                chmod +x "$REPO_DIR/run.sh" "$REPO_DIR/start-bot.sh" "$REPO_DIR/autodeploy.sh" 2>/dev/null
                if [ "$REQ_CHANGED" -eq 1 ]; then
                    echo "[$(date '+%F %T')] installing requirements..." >> "$LOG"
                    pip install -q -U -r "$REPO_DIR/requirements.txt" >> "$LOG" 2>&1
                fi
                if [ "$BOOT_CHANGED" -eq 1 ]; then
                    cp "$REPO_DIR/start-bot.sh" "$HOME/.termux/boot/start-bot.sh"
                    chmod +x "$HOME/.termux/boot/start-bot.sh"
                fi
                tmux kill-session -t bot 2>/dev/null
                sleep 1
                tmux new -d -s bot "sh $REPO_DIR/run.sh"
                echo "[$(date '+%F %T')] restarted bot on $REMOTE" >> "$LOG"
                if [ "$SELF_CHANGED" -eq 1 ]; then
                    echo "[$(date '+%F %T')] reloading autodeploy.sh" >> "$LOG"
                    exec sh "$REPO_DIR/autodeploy.sh"
                fi
            else
                echo "[$(date '+%F %T')] git reset failed" >> "$LOG"
            fi
        fi
    else
        echo "[$(date '+%F %T')] git fetch failed" >> "$LOG"
    fi
    sleep "$INTERVAL"
done
