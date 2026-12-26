#!/data/data/com.termux/files/usr/bin/sh
# One-command setup for tg-media-bot + Web Control Panel (PWA) on Redmi 9A (Termux).
set -e

REPO_URL="https://github.com/mf9whrfg/tg-media-bot.git"
REPO_DIR="$HOME/bot"

echo "=== Установка tg-media-bot + Web Control Panel (Redmi 9A) ==="

echo "[1/6] Обновление пакетов Termux..."
pkg update -y
pkg upgrade -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold"

echo "[2/6] Установка зависимостей (python, ffmpeg, git, tmux, openssh, curl, termux-api)..."
pkg install -y python ffmpeg git tmux openssh curl termux-api

echo "[3/6] Загрузка репозитория в $REPO_DIR..."
if [ -d "$REPO_DIR/.git" ]; then
    cd "$REPO_DIR"
    git fetch origin main
    git reset --hard origin/main
else
    rm -rf "$REPO_DIR"
    git clone "$REPO_URL" "$REPO_DIR"
    cd "$REPO_DIR"
fi
chmod +x "$REPO_DIR"/*.sh

echo "[4/6] Установка Python-зависимостей..."
pip install -U -r "$REPO_DIR/requirements.txt"

read_tty() {
    if [ -t 0 ]; then
        read -r "$1"
    elif [ -r /dev/tty ]; then
        read -r "$1" < /dev/tty
    else
        eval "$1=''"
    fi
}

echo "[5/6] Настройка .env..."
CONFIGURE_ENV=1
if [ -f "$REPO_DIR/.env" ]; then
    printf "Файл .env уже существует. Перенастроить его? [y/N]: "
    read_tty ANS
    case "$ANS" in
        y|Y|д|Д) CONFIGURE_ENV=1 ;;
        *) CONFIGURE_ENV=0 ;;
    esac
fi

if [ "$CONFIGURE_ENV" -eq 1 ]; then
    echo ""
    printf "BOT_TOKEN от @BotFather (Enter — пропустить и вставить потом в веб-панели с ПК): "
    read_tty INPUT_TOKEN
    printf "ADMIN_ID твой Telegram ID [7877332060]: "
    read_tty INPUT_ADMIN
    [ -z "$INPUT_ADMIN" ] && INPUT_ADMIN="7877332060"

    printf "PANEL_PORT порт веб-панели [8080]: "
    read_tty INPUT_PORT
    [ -z "$INPUT_PORT" ] && INPUT_PORT="8080"

    printf "PANEL_PIN пароль для входа в веб-панель (Enter — сгенерировать 6 цифр): "
    read_tty INPUT_PIN
    if [ -z "$INPUT_PIN" ]; then
        INPUT_PIN=$(python -c "import secrets; print(f'{secrets.randbelow(900000)+100000}')")
    fi

    umask 077
    cat > "$REPO_DIR/.env" <<EOF
BOT_TOKEN=$INPUT_TOKEN
ADMIN_ID=$INPUT_ADMIN
PANEL_PORT=$INPUT_PORT
PANEL_PIN=$INPUT_PIN
EOF
    chmod 600 "$REPO_DIR/.env"
    SAVED_PIN="$INPUT_PIN"
    SAVED_PORT="$INPUT_PORT"
else
    SAVED_PIN=$(grep '^PANEL_PIN=' "$REPO_DIR/.env" 2>/dev/null | cut -d= -f2-)
    SAVED_PORT=$(grep '^PANEL_PORT=' "$REPO_DIR/.env" 2>/dev/null | cut -d= -f2-)
    [ -z "$SAVED_PORT" ] && SAVED_PORT="8080"
fi

echo "[6/6] Автозапуск и старт сервисов..."
mkdir -p "$HOME/.termux/boot"
cp "$REPO_DIR/start-bot.sh" "$HOME/.termux/boot/start-bot.sh"
chmod +x "$HOME/.termux/boot/start-bot.sh"

printf "Задать пароль для SSH доступа (passwd)? [y/N]: "
read_tty SSH_ANS
case "$SSH_ANS" in
    y|Y|д|Д)
        if [ -r /dev/tty ]; then
            passwd < /dev/tty
        else
            passwd
        fi
        ;;
esac

sh "$REPO_DIR/start-bot.sh"

LAN_IP=$(python -c "import socket; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(('8.8.8.8',80)); print(s.getsockname()[0]); s.close()" 2>/dev/null || echo "<IP-ТЕЛЕФОНА>")
USER_NAME=$(whoami 2>/dev/null || echo "termux")

echo ""
echo "=========================================="
echo "Готово! Сервер запущен в фоне."
echo "Веб-панель (с ПК/телефона): http://$LAN_IP:$SAVED_PORT"
[ -n "$SAVED_PIN" ] && echo "PIN-код панели:             $SAVED_PIN"
echo "SSH:                        ssh $USER_NAME@$LAN_IP -p 8022"
echo "Статус tmux:                tmux ls"
echo "=========================================="
echo ""
echo "Чтобы MIUI (Redmi 9A) не убивал сервер:"
echo "1. Настройки -> Приложения -> Termux -> Контроль активности -> Нет ограничений"
echo "2. То же самое для Termux:Boot (если установлен из F-Droid)"
echo "3. Открой список запущенных приложений и поставь замок на Termux"
echo "4. Можно закрыть экран — termux-wake-lock не даст процессору уснуть."
echo ""
