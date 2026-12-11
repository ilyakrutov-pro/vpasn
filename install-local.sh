#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# Local/LAN functional test installer. HTTPS uses a private self-signed cert.
if [[ $EUID -ne 0 ]]; then echo "Запустите: sudo bash install-local.sh" >&2; exit 1; fi
source /etc/os-release
[[ ${ID:-} == ubuntu && ( ${VERSION_ID:-} == 22.04 || ${VERSION_ID:-} == 24.04 ) ]] || { echo "Поддерживается Ubuntu 22.04/24.04." >&2; exit 1; }
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE=/etc/vless-manager.env
APP_DIR=/opt/vless-manager
DATA_DIR=/var/lib/vless-manager
[[ -f $ENV_FILE ]] && { echo "$ENV_FILE уже существует. Удалять конфигурацию автоматически небезопасно." >&2; exit 1; }

read -rp 'Telegram bot token: ' BOT_TOKEN
[[ $BOT_TOKEN =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo 'Неверный формат токена.' >&2; exit 1; }
read -rp 'Telegram ID администраторов (через запятую): ' ADMIN_IDS
[[ $ADMIN_IDS =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo 'Нужны числовые Telegram ID через запятую.' >&2; exit 1; }
read -rp 'LAN IP сервера (например 192.168.1.20): ' LAN_IP
python3 - "$LAN_IP" <<'PY' || { echo 'Некорректный IPv4/IPv6 адрес.' >&2; exit 1; }
import ipaddress,sys
ipaddress.ip_address(sys.argv[1])
PY
read -rp 'Логин панели 3x-ui: ' PANEL_USERNAME
read -rsp 'Пароль панели 3x-ui: ' PANEL_PASSWORD; echo
[[ -n $PANEL_USERNAME && -n $PANEL_PASSWORD ]] || { echo 'Логин и пароль обязательны.' >&2; exit 1; }
read -rp 'ID подготовленного VLESS Reality inbound: ' INBOUND_ID
[[ $INBOUND_ID =~ ^[1-9][0-9]*$ ]] || { echo 'Укажите числовой ID inbound.' >&2; exit 1; }
read -rp 'Квота по умолчанию, ГБ (0 = безлимит, по умолчанию 20): ' DEFAULT_QUOTA_GB
DEFAULT_QUOTA_GB=${DEFAULT_QUOTA_GB:-20}
read -rp 'Срок подписки, дней (по умолчанию 30): ' DEFAULT_DAYS
DEFAULT_DAYS=${DEFAULT_DAYS:-30}

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl python3 python3-venv nginx openssl
if ! systemctl is-active --quiet x-ui; then
  echo 'Устанавливаю официальный 3x-ui…'
  XUI_NONINTERACTIVE=1 bash <(curl -fsSL https://raw.githubusercontent.com/MHSanaei/3x-ui/master/install.sh)
fi

id vlessmgr >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin vlessmgr
install -d -o vlessmgr -g vlessmgr -m 0750 "$APP_DIR" "$DATA_DIR"
install -m 0640 -o vlessmgr -g vlessmgr "$ROOT_DIR/bot.py" "$APP_DIR/bot.py"
install -m 0640 -o vlessmgr -g vlessmgr "$ROOT_DIR/requirements.txt" "$APP_DIR/requirements.txt"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --disable-pip-version-check -r "$APP_DIR/requirements.txt"

CERT_DIR=/etc/ssl/vless-manager
install -d -m 0750 "$CERT_DIR"
openssl req -x509 -nodes -newkey rsa:3072 -days 365 -sha256 \
  -keyout "$CERT_DIR/lan.key" -out "$CERT_DIR/lan.crt" \
  -subj "/CN=$LAN_IP" -addext "subjectAltName=IP:$LAN_IP,DNS:localhost" >/dev/null 2>&1
chmod 0640 "$CERT_DIR/lan.key" "$CERT_DIR/lan.crt"

cat > "$ENV_FILE" <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
PUBLIC_BASE_URL=https://$LAN_IP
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
    server_name $LAN_IP;
    location / { return 301 https://\$host\$request_uri; }
}
server {
    listen 443 ssl;
    http2 on;
    server_name $LAN_IP;
    ssl_certificate $CERT_DIR/lan.crt;
    ssl_certificate_key $CERT_DIR/lan.key;
    ssl_protocols TLSv1.2 TLSv1.3;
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
nginx -t

cat > /etc/systemd/system/vless-manager.service <<EOF
[Unit]
Description=VLESS Telegram subscription manager (LAN test)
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
if ! systemctl is-active --quiet vless-manager; then journalctl -u vless-manager -n 80 --no-pager >&2 || true; exit 1; fi
if command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then ufw allow 80/tcp; ufw allow 443/tcp; fi

cat <<EOF

Локальный тестовый режим установлен.
Подписка будет вида: https://$LAN_IP/sub/<subId>
Далее настройте 3x-ui: inbound ID=$INBOUND_ID должен быть VLESS+TCP+REALITY;
Settings → Subscription: включить, порт 2096, subPath=sub, subEncrypt=true, Subscription-Userinfo включен.
Сервер подписок привяжите к localhost, если доступна такая настройка.

Самоподписанный сертификат: $CERT_DIR/lan.crt
Для проверки добавьте его в доверенные сертификаты тестового устройства или используйте клиент, позволяющий доверять этому сертификату.
Режим предназначен только для локального тестирования; для публичного сервера используйте install.sh с доменом и доверенным TLS-сертификатом.
Логи: journalctl -u vless-manager -f
EOF
