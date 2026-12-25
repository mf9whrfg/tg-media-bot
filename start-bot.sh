#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sshd
tmux kill-session -t bot 2>/dev/null
tmux kill-session -t deploy 2>/dev/null
pkill -f "python.*bot\.py" 2>/dev/null
sleep 1
tmux new -d -s bot "sh $HOME/bot/run.sh"
tmux new -d -s deploy "sh $HOME/bot/autodeploy.sh"
