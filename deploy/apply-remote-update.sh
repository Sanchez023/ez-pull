#!/usr/bin/env bash
set -euo pipefail

SOURCE_ROOT="/home/lyobin/ez-pull"
SOURCE="$SOURCE_ROOT/ez_pull.py"
TARGET="/opt/ez-pull/ez_pull.py"
TARGET_ROOT="/opt/ez-pull"
SERVICE="ez-pull.service"

if [[ "$(id -u)" != "0" ]]; then
  echo "请使用 sudo 执行此脚本。" >&2
  exit 1
fi
if [[ ! -s "$SOURCE" ]]; then
  echo "找不到更新文件: $SOURCE" >&2
  exit 1
fi

python3 -m py_compile "$SOURCE"
python3 -m compileall -q "$SOURCE_ROOT/ez_pull"
timestamp="$(date +%Y%m%d%H%M%S)"
cp -p "$TARGET" "$TARGET.bak.$timestamp"
if [[ -d "$TARGET_ROOT/ez_pull" ]]; then
  mv "$TARGET_ROOT/ez_pull" "$TARGET_ROOT/ez_pull.bak.$timestamp"
fi
install -o root -g root -m 0755 "$SOURCE" "$TARGET"
cp -a "$SOURCE_ROOT/ez_pull" "$TARGET_ROOT/ez_pull"
systemctl restart "$SERVICE"
sleep 1
if ! systemctl is-active --quiet "$SERVICE"; then
  echo "服务重启失败，正在恢复备份。" >&2
  cp -p "$TARGET.bak.$timestamp" "$TARGET"
  rm -rf "$TARGET_ROOT/ez_pull"
  if [[ -d "$TARGET_ROOT/ez_pull.bak.$timestamp" ]]; then
    mv "$TARGET_ROOT/ez_pull.bak.$timestamp" "$TARGET_ROOT/ez_pull"
  fi
  systemctl restart "$SERVICE" || true
  exit 1
fi

echo "服务已更新并重启。"
curl -fsS http://127.0.0.1:8080/healthz
echo
ready_code="$(curl -sS -o /tmp/ez-pull-readyz.$$ -w '%{http_code}' http://127.0.0.1:8080/readyz || true)"
cat "/tmp/ez-pull-readyz.$$"
echo
rm -f "/tmp/ez-pull-readyz.$$"
if [[ "$ready_code" != "200" && "$ready_code" != "503" ]]; then
  echo "readyz 返回异常 HTTP $ready_code" >&2
  exit 1
fi
if [[ "$ready_code" == "503" ]]; then
  echo "警告：readyz 未就绪，通常表示仍在使用默认 token/secret；请随后配置生产密钥。" >&2
fi
