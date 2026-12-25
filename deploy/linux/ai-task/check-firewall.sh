#!/bin/bash
# /usr/local/lib/ai-task/check-firewall.sh（root:root 0755）
# ファイアウォールが有効でない場合に、AIの作業を開始しないようにする。
# ai-task.service の起動前に、root として実行される。
#
# SBX_TEST_ROOT はテスト専用の変数で、コマンドの場所を差し替える。通常の動作では設定しない。
set -euo pipefail
export PATH=/usr/bin:/bin

if [ -n "${SBX_TEST_ROOT:-}" ]; then
  NFT="$SBX_TEST_ROOT/bin/nft"
else
  NFT="/usr/bin/nft"
fi

if ! chain="$("$NFT" list chain inet sandbox output 2>/dev/null)"; then
  echo "check-firewall.sh: the sandbox firewall is not loaded" >&2
  exit 1
fi
if ! grep -Eq 'type filter hook output priority filter; policy drop;' <<<"$chain"; then
  echo "check-firewall.sh: the output policy is not drop" >&2
  exit 1
fi
