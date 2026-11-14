#!/bin/bash
# Установка сторожа: bash /opt/watchdog/setup.sh
set -e
APP=/opt/watchdog
mkdir -p /var/lib/watchdog

if [ ! -f "$APP/.env" ]; then
  echo
  read -rsp "Вставь токен бота-сторожа от BotFather (символы не видны) и нажми Enter: " TOKEN; echo
  [ -n "$TOKEN" ] || { echo "Токен пустой, запусти ещё раз"; exit 1; }
  printf 'BOT_TOKEN=%s\nSERVICES=budget-bot french-bot nice-news dnevnik caddy\nSITE_URL=https://dnevnik.ivansereda.fr/login\n' "$TOKEN" > "$APP/.env"
  chmod 600 "$APP/.env"
fi

cat > /etc/systemd/system/watchdog-bot.service <<EOF
[Unit]
Description=Server watchdog (Telegram)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP
EnvironmentFile=$APP/.env
ExecStart=/usr/bin/python3 $APP/watchdog.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable watchdog-bot >/dev/null 2>&1
systemctl restart watchdog-bot
sleep 2
systemctl is-active watchdog-bot
echo
echo "Готово. Напиши боту-сторожу /start — он запомнит тебя как хозяина."
