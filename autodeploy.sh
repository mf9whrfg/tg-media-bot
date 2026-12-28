#!/data/data/com.termux/files/usr/bin/sh
# Polls GitHub origin/main and auto-restarts bot/panel on new commits.
REPO_DIR="$HOME/bot"
LOG="$REPO_DIR/deploy.log"
RUN_FILE="$REPO_DIR/.running_commit"
PAUSED_FILE="$REPO_DIR/.bot_paused"
INTERVAL=30
export GIT_TERMINAL_PROMPT=0

trim_log() {
    if [ -f "$LOG" ]; then
        LOG_SIZE=$(wc -c < "$LOG" 2>/dev/null || echo 0)
        if [ "$LOG_SIZE" -gt 524288 ]; then
            tail -n 300 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG"
        fi
    fi
}

restart_bot() {
    REASON="$1"
    for p in $(tmux list-panes -t bot -F '#{pane_pid}' 2>/dev/null); do
        pkill -P "$p" 2>/dev/null
    done
    tmux kill-session -t bot 2>/dev/null
    sleep 1
    tmux new -d -s bot "sh $REPO_DIR/run.sh"
    echo "[$(date '+%F %T')] restarted bot ($REASON)" >> "$LOG"
}

restart_panel() {
    REASON="$1"
    tmux kill-session -t panel 2>/dev/null
    pkill -f "python.*panel\.py" 2>/dev/null
    sleep 1
    tmux new -d -s panel "sh $REPO_DIR/run-panel.sh"
    echo "[$(date '+%F %T')] restarted panel ($REASON)" >> "$LOG"
}

cd "$REPO_DIR" || exit 1
echo "[$(date '+%F %T')] autodeploy started (interval ${INTERVAL}s)" >> "$LOG"

while true; do
    trim_log
    RESTARTED=0
    if git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 fetch origin main --quiet 2>> "$LOG"; then
        LOCAL=$(git rev-parse HEAD 2>/dev/null)
        REMOTE=$(git rev-parse origin/main 2>/dev/null)
        if [ -n "$LOCAL" ] && [ -n "$REMOTE" ] && [ "$LOCAL" != "$REMOTE" ]; then
            echo "[$(date '+%F %T')] updating $LOCAL -> $REMOTE" >> "$LOG"
            CHANGED_FILES=$(git diff --name-only "$LOCAL" "$REMOTE")
            REQ_CHANGED=0
            BOOT_CHANGED=0
            SELF_CHANGED=0
            PANEL_CHANGED=0
            echo "$CHANGED_FILES" | grep -qx "requirements.txt" && REQ_CHANGED=1
            echo "$CHANGED_FILES" | grep -qx "start-bot.sh" && BOOT_CHANGED=1
            echo "$CHANGED_FILES" | grep -qx "autodeploy.sh" && SELF_CHANGED=1
            echo "$CHANGED_FILES" | grep -qE "^(panel\.py|server_utils\.py|run-panel\.sh|panel_ui/)" && PANEL_CHANGED=1

            if git reset --hard "$REMOTE" >> "$LOG" 2>&1; then
                chmod +x "$REPO_DIR"/*.sh 2>/dev/null
                if [ "$REQ_CHANGED" -eq 1 ]; then
                    echo "[$(date '+%F %T')] installing requirements..." >> "$LOG"
                    pip install -q -U -r "$REPO_DIR/requirements.txt" >> "$LOG" 2>&1
                fi
                if [ "$BOOT_CHANGED" -eq 1 ]; then
                    mkdir -p "$HOME/.termux/boot"
                    cp "$REPO_DIR/start-bot.sh" "$HOME/.termux/boot/start-bot.sh"
                    chmod +x "$HOME/.termux/boot/start-bot.sh"
                fi
                if [ ! -f "$PAUSED_FILE" ]; then
                    restart_bot "updated to $REMOTE"
                    RESTARTED=1
                else
                    echo "[$(date '+%F %T')] bot paused, skipped bot restart" >> "$LOG"
                fi
                if [ "$PANEL_CHANGED" -eq 1 ]; then
                    restart_panel "updated to $REMOTE"
                fi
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

    if ! tmux has-session -t panel 2>/dev/null; then
        restart_panel "panel session missing"
    fi

    if [ "$RESTARTED" -eq 0 ] && [ ! -f "$PAUSED_FILE" ]; then
        LOCAL=$(git rev-parse HEAD 2>/dev/null)
        RUNNING=$(cat "$RUN_FILE" 2>/dev/null)
        if ! tmux has-session -t bot 2>/dev/null; then
            restart_bot "bot session missing"
        elif [ -n "$LOCAL" ] && [ "$RUNNING" != "$LOCAL" ]; then
            restart_bot "running ${RUNNING:-unknown} != HEAD $LOCAL"
        fi
    fi
    sleep "$INTERVAL"
done
