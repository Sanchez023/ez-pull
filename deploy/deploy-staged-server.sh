#!/usr/bin/env bash
set -euo pipefail

STAGE="${1:?staged release directory is required}"
TARGET="/opt/ez-pull"
SERVICE="ez-pull.service"
STAMP="$(date +%Y%m%d%H%M%S)"

python3 -m py_compile "$STAGE/ez_pull.py"
python3 -m compileall -q "$STAGE/ez_pull"

python3 - "$TARGET/data/server.db" "$TARGET/server.db.bak.$STAMP" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1])
backup = sqlite3.connect(sys.argv[2])
source.backup(backup)
backup.close()
source.close()
PY

cp -a "$TARGET/ez_pull.py" "$TARGET/ez_pull.py.bak.$STAMP"
if [[ -d "$TARGET/ez_pull" ]]; then
  mv "$TARGET/ez_pull" "$TARGET/ez_pull.bak.$STAMP"
fi

install -o root -g root -m 0755 "$STAGE/ez_pull.py" "$TARGET/ez_pull.py"
cp -a "$STAGE/ez_pull" "$TARGET/ez_pull"

if ! systemctl restart "$SERVICE"; then
  cp -a "$TARGET/ez_pull.py.bak.$STAMP" "$TARGET/ez_pull.py"
  rm -rf "$TARGET/ez_pull"
  if [[ -d "$TARGET/ez_pull.bak.$STAMP" ]]; then
    mv "$TARGET/ez_pull.bak.$STAMP" "$TARGET/ez_pull"
  fi
  systemctl restart "$SERVICE" || true
  exit 1
fi

sleep 2
systemctl is-active --quiet "$SERVICE"
curl -fsS http://127.0.0.1:7401/healthz
echo

set -a
. /etc/ez-pull-server.env
set +a
TOKEN="${EZ_PULL_TOKEN:-}"
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:7401/api/v1/capabilities
echo
curl -fsS http://127.0.0.1:7401/readyz
echo
echo "DEPLOY_OK_$STAMP"
