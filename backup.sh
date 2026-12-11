#!/usr/bin/env bash
set -Eeuo pipefail
if [[ $EUID -ne 0 ]]; then echo 'Запустите от root.' >&2; exit 1; fi
DEST=${1:-/var/backups/vless-manager}
install -d -m 0700 "$DEST"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
install -d -m 0700 /run/vless-manager-backup
python3 - <<PY
import sqlite3
src = sqlite3.connect('/var/lib/vless-manager/state.sqlite3')
dst = sqlite3.connect('/run/vless-manager-backup/state-$STAMP.sqlite3')
src.backup(dst)
dst.close()
src.close()
PY
install -m 0600 "/run/vless-manager-backup/state-$STAMP.sqlite3" "$DEST/state-$STAMP.sqlite3"
rm -f "/run/vless-manager-backup/state-$STAMP.sqlite3"
rmdir /run/vless-manager-backup 2>/dev/null || true
echo "$DEST/state-$STAMP.sqlite3"
