#!/data/data/com.termux/files/usr/bin/sh
# Starts Termux server services: wake-lock, sshd, autodeploy, web panel, and bot.
REPO_DIR="$HOME/bot"
cd "$REPO_DIR" || exit 1

command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock
command -v sshd >/dev/null 2>&1 && sshd

chmod +x "$REPO_DIR"/*.sh 2>/dev/null

tmux kill-session -t bot 2>/dev/null
tmux kill-session -t deploy 2>/dev/null
tmux kill-session -t panel 2>/dev/null
pkill -f "python.*bot\.py" 2>/dev/null
pkill -f "python.*panel\.py" 2>/dev/null
sleep 1

tmux new -d -s deploy "sh $REPO_DIR/autodeploy.sh"
tmux new -d -s panel "sh $REPO_DIR/run-panel.sh"

if [ ! -f "$REPO_DIR/.bot_paused" ]; then
    tmux new -d -s bot "sh $REPO_DIR/run.sh"
fi
