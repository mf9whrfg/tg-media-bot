#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sshd
tmux kill-session -t bot 2>/dev/null
tmux kill-session -t deploy 2>/dev/null
tmux new -d -s bot "sh $HOME/bot/run.sh"
tmux new -d -s deploy "sh $HOME/bot/autodeploy.sh"
