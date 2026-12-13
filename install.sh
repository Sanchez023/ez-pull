#!/usr/bin/env bash
set -euo pipefail

ROLE="${1:-}"
if [[ -z "$ROLE" || "$ROLE" == "-h" || "$ROLE" == "--help" ]]; then
  echo "Usage: $0 {server|relay|edge} [options]"
  exit 0
fi
shift || true

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Ez Pull installer requires Linux with systemd." >&2
  exit 1
fi

ROOT=/opt/ez-pull
BINARY_SOURCE="$(cd "$(dirname "$0")" && pwd)/ez-pull"
USE_BINARY=0
if [[ "$ROLE" != "server" ]]; then
  if [[ ! -f "$BINARY_SOURCE" ]]; then
    echo "relay/edge must be installed with the compiled ez-pull binary next to this script; Python execution is only kept for the server role." >&2
    exit 1
  fi
  USE_BINARY=1
fi

if [[ "$USE_BINARY" == "0" ]]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required when installing from source; use the compiled ez-pull binary for relay/edge." >&2
    exit 1
  fi
  if ! python3 -c 'import cryptography' >/dev/null 2>&1; then
    echo "python3-cryptography is required when installing from source; use the compiled ez-pull binary for relay/edge." >&2
    exit 1
  fi
fi
if [[ "$ROLE" == "edge" ]]; then
  if ! command -v docker >/dev/null 2>&1; then
    echo "Docker Engine is required on edge nodes." >&2
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    echo "Docker Compose v2 plugin is required on edge nodes." >&2
    exit 1
  fi
fi

mkdir -p "$ROOT" "$ROOT/data" "$ROOT/packages" "$ROOT/files"

PROGRAM_ENV=""
if [[ "$USE_BINARY" == "1" ]]; then
  install -m 0755 "$BINARY_SOURCE" "$ROOT/ez-pull"
  PROGRAM="$ROOT/ez-pull"
  PROGRAM_ENV="Environment=EZ_PULL_PROGRAM=$ROOT/ez-pull"$'\n'
else
  cp "$(dirname "$0")/ez_pull.py" "$ROOT/ez_pull.py"
  cp -a "$(dirname "$0")/ez_pull" "$ROOT/ez_pull"
  chmod 0755 "$ROOT/ez_pull.py"
  PROGRAM="/usr/bin/python3 $ROOT/ez_pull.py"
fi

case "$ROLE" in
  server) CMD="server --db $ROOT/data/server.db --files $ROOT/files --host 0.0.0.0 --port 8080 $*" ;;
  relay) CMD="relay --db $ROOT/data/relay.db --packages $ROOT/packages --host 0.0.0.0 --port 8080 $*" ;;
  edge) CMD="edge --data $ROOT/data/edge $*" ;;
  *) echo "Unknown role: $ROLE" >&2; exit 2 ;;
esac

TOKEN="${EZ_PULL_TOKEN:-change-me}"
SECRET_KEY="${EZ_PULL_SECRET_KEY:-change-this-secret}"
REGISTER_TOKEN="${EZ_PULL_REGISTER_TOKEN:-}"
RELAY_TOKEN="${EZ_PULL_RELAY_TOKEN:-}"

EXTRA_ENV=""
if [[ -n "$REGISTER_TOKEN" ]]; then
  EXTRA_ENV+="Environment=EZ_PULL_REGISTER_TOKEN=${REGISTER_TOKEN}"$'\n'
fi
if [[ -n "$RELAY_TOKEN" ]]; then
  EXTRA_ENV+="Environment=EZ_PULL_RELAY_TOKEN=${RELAY_TOKEN}"$'\n'
fi

cat > /etc/systemd/system/ez-pull.service <<EOF
[Unit]
Description=Ez Pull $ROLE
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$ROOT
Environment=EZ_PULL_TOKEN=${TOKEN}
Environment=EZ_PULL_SECRET_KEY=${SECRET_KEY}
${PROGRAM_ENV}${EXTRA_ENV}ExecStart=${PROGRAM} ${CMD}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now ez-pull.service
echo "Ez Pull $ROLE started ($([[ "$USE_BINARY" == "1" ]] && echo compiled || echo python)). Logs: journalctl -u ez-pull.service -f"
