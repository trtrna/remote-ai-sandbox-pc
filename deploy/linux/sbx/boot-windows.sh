#!/bin/bash
# /usr/local/lib/sbx/boot-windows.sh（root:root 0755）
# 起動先がWindowsであることを確認し、次回の起動先に設定する。再起動は行わない。
# 確認できない場合は何も変更せず、0以外の終了コードで終了する。
# 起動番号（ENTRY）は、使用する環境に合わせて変更する。efibootmgr -v で確認できる。
# sbx-boot-windows.service から、root として実行される。
#
# SBX_TEST_ROOT はテスト専用の変数で、コマンドの場所を差し替える。通常の動作では設定しない。
set -euo pipefail
export PATH=/usr/bin:/bin

ENTRY="0001"
if [ -n "${SBX_TEST_ROOT:-}" ]; then
  EFIBOOTMGR="$SBX_TEST_ROOT/bin/efibootmgr"
else
  EFIBOOTMGR="/usr/bin/efibootmgr"
fi

listing="$("$EFIBOOTMGR" -v)"
line="$(grep -E "^Boot${ENTRY}\\*? " <<<"$listing" || true)"
if [ -z "$line" ]; then
  echo "boot-windows.sh: Boot${ENTRY} is not found" >&2
  exit 1
fi
if ! grep -Eq "^Boot${ENTRY}\\*? Windows Boot Manager[[:space:]]" <<<"$line"; then
  echo "boot-windows.sh: Boot${ENTRY} is not Windows Boot Manager" >&2
  exit 1
fi
if ! grep -Fqi '\EFI\Microsoft\Boot\bootmgfw.efi' <<<"$line"; then
  echo "boot-windows.sh: Boot${ENTRY} does not point to bootmgfw.efi" >&2
  exit 1
fi
"$EFIBOOTMGR" --bootnext "$ENTRY" >/dev/null
