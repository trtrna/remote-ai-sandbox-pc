#!/bin/bash
# 作業用Linuxのサービスの設定を、systemd-analyze verify で検証する。
# 必要なファイルを一時ディレクトリに配置して検証する。実際の環境には書き込まない。
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(mktemp -d)"
trap 'rm -rf "$root"' EXIT

install -D -m 0755 "$here/ai-task/run.sh" "$root/usr/local/lib/ai-task/run.sh"
install -D -m 0755 "$here/ai-task/check-firewall.sh" "$root/usr/local/lib/ai-task/check-firewall.sh"
install -D -m 0755 "$here/ai-task/cleanup.sh" "$root/usr/local/lib/ai-task/cleanup.sh"
install -D -m 0755 "$here/sbx/boot-windows.sh" "$root/usr/local/lib/sbx/boot-windows.sh"
# 管理プログラムの本体は、空の実行ファイルで代用する
install -D -m 0755 /dev/null "$root/opt/supervisor/venv/bin/sbx-supervisor"
for command in chgrp chmod ip true; do
  install -D -m 0755 "$(type -P "$command")" "$root/usr/bin/$command"
done
install -D -m 0644 -t "$root/etc/systemd/system" "$here"/systemd/*.service
# 標準のサービスの設定は、実行環境のものを使う
mkdir -p "$root/usr/lib/systemd"
cp -a /usr/lib/systemd/system "$root/usr/lib/systemd/"

cd "$root/etc/systemd/system"
# 項目名の誤りは警告だけで終了コードが0になるため、出力があれば失敗とする
if ! out="$(SYSTEMD_LOG_LEVEL=notice systemd-analyze verify --root="$root" --man=no \
  supervisor.service ai-task.service sbx-boot-windows.service sbx-wol-link.service 2>&1)"; then
  printf '%s\n' "$out" >&2
  exit 1
fi
if [ -n "$out" ]; then
  printf '%s\n' "$out" >&2
  echo "systemd-analyze verify printed warnings" >&2
  exit 1
fi
echo "systemd-analyze verify: ok"
