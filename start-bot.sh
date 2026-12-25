#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
sshd
tmux new -d -s bot "sh $HOME/bot/run.sh"
