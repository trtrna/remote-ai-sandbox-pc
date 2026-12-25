#!/bin/bash
# Raspberry Piのサービスの設定を、systemd-analyze verify で検証する。
# 必要なファイルを一時ディレクトリに配置して検証する。実際の環境には書き込まない。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT

# プログラムの本体は、空の実行ファイルで代用する
install -D -m 0755 /dev/null "$root/opt/sbx/venv/bin/sbx-dispatch"
install -D -m 0755 /dev/null "$root/opt/sbx/venv/bin/sbx-frontend"
install -D -m 0644 -t "$root/etc/systemd/system" "$here"/systemd/*.service
# 標準のサービスの設定は、実行環境のものを使う
mkdir -p "$root/usr/lib/systemd"
cp -a /usr/lib/systemd/system "$root/usr/lib/systemd/"

cd "$root/etc/systemd/system"
if ! out="$(SYSTEMD_LOG_LEVEL=notice systemd-analyze verify --root="$root" --man=no \
  dispatch.service frontend.service 2>&1)"; then
  printf '%s\n' "$out" >&2
  exit 1
fi
if [ -n "$out" ]; then
  printf '%s\n' "$out" >&2
  echo "systemd-analyze verify printed warnings" >&2
  exit 1
fi
echo "systemd-analyze verify: ok"
