#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

if [[ $EUID -ne 0 ]]; then echo "Запустите: sudo bash install.sh" >&2; exit 1; fi
source /etc/os-release
[[ ${ID:-} == ubuntu && ( ${VERSION_ID:-} == 22.04 || ${VERSION_ID:-} == 24.04 ) ]] || { echo "Поддерживается Ubuntu 22.04 и 24.04." >&2; exit 1; }
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE=/etc/vless-manager.env
APP_DIR=/opt/vless-manager
DATA_DIR=/var/lib/vless-manager
[[ -f $ENV_FILE ]] && { echo "$ENV_FILE уже существует. Обновляйте конфигурацию отдельно." >&2; exit 1; }

read -rp 'Telegram bot token: ' BOT_TOKEN
[[ $BOT_TOKEN =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo 'Неверный формат токена.' >&2; exit 1; }
read -rp 'Telegram ID администраторов (через запятую): ' ADMIN_IDS
[[ $ADMIN_IDS =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo 'Нужны числовые Telegram ID через запятую.' >&2; exit 1; }
read -rp 'Домен для Happ-подписок (DNS A/AAAA должен указывать сюда): ' DOMAIN
[[ $DOMAIN =~ ^[A-Za-z0-9.-]+$ ]] || { echo 'Неверный домен.' >&2; exit 1; }
read -rp 'Email для сертификата Let’s Encrypt: ' CERT_EMAIL
[[ $CERT_EMAIL == *@*.* ]] || { echo 'Неверный email.' >&2; exit 1; }
read -rp 'Логин панели 3x-ui: ' PANEL_USERNAME
read -rsp 'Пароль панели 3x-ui: ' PANEL_PASSWORD; echo
[[ -n $PANEL_USERNAME && -n $PANEL_PASSWORD ]] || { echo 'Логин и пароль обязательны.' >&2; exit 1; }
read -rp 'ID подготовленного VLESS Reality inbound: ' INBOUND_ID
[[ $INBOUND_ID =~ ^[1-9][0-9]*$ ]] || { echo 'Укажите числовой ID inbound.' >&2; exit 1; }
read -rp 'Базовая квота новых пользователей, ГБ (0 = безлимит, по умолчанию 20): ' DEFAULT_QUOTA_GB
DEFAULT_QUOTA_GB=${DEFAULT_QUOTA_GB:-20}
read -rp 'Срок подписки в днях (по умолчанию 30): ' DEFAULT_DAYS
DEFAULT_DAYS=${DEFAULT_DAYS:-30}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl python3 python3-venv nginx certbot python3-certbot-nginx

if ! systemctl is-active --quiet x-ui; then
  echo 'Устанавливаю официальный 3x-ui (неинтерактивный режим)…'
  XUI_NONINTERACTIVE=1 bash <(curl -fsSL https://raw.githubusercontent.com/MHSanaei/3x-ui/master/install.sh)
fi

id vlessmgr >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin vlessmgr
install -d -o vlessmgr -g vlessmgr -m 0750 "$APP_DIR" "$DATA_DIR"
install -m 0640 -o vlessmgr -g vlessmgr "$ROOT_DIR/bot.py" "$APP_DIR/bot.py"
install -m 0640 -o vlessmgr -g vlessmgr "$ROOT_DIR/requirements.txt" "$APP_DIR/requirements.txt"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --disable-pip-version-check -r "$APP_DIR/requirements.txt"

cat > "$ENV_FILE" <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
PUBLIC_BASE_URL=https://$DOMAIN
SUB_PATH=sub
PANEL_API_BASE=http://127.0.0.1:2053
PANEL_USERNAME=$PANEL_USERNAME
PANEL_PASSWORD=$PANEL_PASSWORD
INBOUND_ID=$INBOUND_ID
DATABASE_PATH=$DATA_DIR/state.sqlite3
DEFAULT_QUOTA_GB=$DEFAULT_QUOTA_GB
DEFAULT_DAYS=$DEFAULT_DAYS
PANEL_TLS_VERIFY=true
EOF
chown root:vlessmgr "$ENV_FILE"; chmod 0640 "$ENV_FILE"

cat > /etc/nginx/sites-available/vless-manager <<EOF
server {
    listen 80;
    server_name $DOMAIN;
    location / { return 301 https://\$host\$request_uri; }
}
server {
    listen 443 ssl;
    http2 on;
    server_name $DOMAIN;
    ssl_certificate /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    add_header Strict-Transport-Security "max-age=31536000" always;
    location /sub/ {
        proxy_pass http://127.0.0.1:2096/sub/;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_buffering off;
    }
    location / { return 404; }
}
EOF
ln -s /etc/nginx/sites-available/vless-manager /etc/nginx/sites-enabled/vless-manager
rm -f /etc/nginx/sites-enabled/default
certbot certonly --nginx --non-interactive --agree-tos -m "$CERT_EMAIL" -d "$DOMAIN"
nginx -t

cat > /etc/systemd/system/vless-manager.service <<EOF
[Unit]
Description=VLESS Telegram subscription manager
After=network-online.target x-ui.service
Wants=network-online.target

[Service]
Type=simple
User=vlessmgr
Group=vlessmgr
EnvironmentFile=$ENV_FILE
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/bot.py
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
ReadWritePaths=$DATA_DIR

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now nginx vless-manager
sleep 3
if ! systemctl is-active --quiet vless-manager; then
  echo 'Сервис не запустился. Последние логи:' >&2
  journalctl -u vless-manager -n 80 --no-pager >&2 || true
  exit 1
fi
if command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then ufw allow OpenSSH; ufw allow 80/tcp; ufw allow 443/tcp; fi

cat <<EOF

Установлено. Далее выполните в 3x-ui:
  1. Проверьте inbound ID=$INBOUND_ID: VLESS + TCP + REALITY, корректные flow и домены/SNI.
  2. Settings → Subscription: включите сервер, порт 2096, subPath = sub, subEncrypt = true.
  3. Оставьте subscription server доступным локально, если версия панели позволяет задать bind 127.0.0.1.
  4. Включите Subscription-Userinfo, чтобы Happ показывал расход и квоту.
  5. Проверьте что панель API доступна локально по $PANEL_API_BASE; панельный порт не открывайте в интернет.

Проверка: systemctl status vless-manager; journalctl -u vless-manager -f
Резервная копия состояния: bash $ROOT_DIR/backup.sh
Настройки/секреты: $ENV_FILE (root:vlessmgr, 0640)
EOF
