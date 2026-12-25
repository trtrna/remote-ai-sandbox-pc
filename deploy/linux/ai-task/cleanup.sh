#!/bin/bash
# /usr/local/lib/ai-task/cleanup.sh（root:root 0755）
# 古い作業のディレクトリを削除し、新しいものから AI_TASK_KEEP_RUNS 個（初期値は3）を残す。
# 対象は /home/ai/runs/ と /srv/ai-outbox/ で、名前が作業IDの形式のものだけを扱う。
# ai-task.service の起動前に、root として実行される。
#
# SBX_TEST_ROOT はテスト専用の変数で、パスを差し替える。通常の動作では設定しない。
set -euo pipefail
export PATH=/usr/bin:/bin

ROOT="${SBX_TEST_ROOT:-}"
KEEP="${AI_TASK_KEEP_RUNS-3}"

fail() {
  echo "cleanup.sh: $*" >&2
  exit 1
}

[[ "$KEEP" =~ ^[0-9]+$ ]] || fail "AI_TASK_KEEP_RUNS must be a number"

clean() {
  local base="$1"
  if [ -L "$base" ]; then
    fail "$base is a link"
  fi
  if [ ! -d "$base" ]; then
    return 0
  fi
  local names=()
  local path name
  for path in "$base"/t-*; do
    name="${path##*/}"
    if [[ "$name" =~ ^t-[0-9]{8}-[0-9]{4}$ ]]; then
      names+=("$name")
    fi
  done
  local count="${#names[@]}"
  if [ "$count" -le "$KEEP" ]; then
    return 0
  fi
  local sorted
  mapfile -t sorted < <(printf '%s\n' "${names[@]}" | sort)
  local i
  for ((i = 0; i < count - KEEP; i++)); do
    # rm -r はシンボリックリンクをたどらず、リンク自体を削除する
    rm -rf --one-file-system -- "${base:?}/${sorted[i]}"
  done
}

clean "$ROOT/home/ai/runs"
clean "$ROOT/srv/ai-outbox"
