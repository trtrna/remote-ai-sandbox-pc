#!/bin/bash
# /usr/local/lib/ai-task/run.sh（root:root 0755）
# 作業ごとのホームディレクトリを作成し、Claude Codeを起動する。
# 24分で終了処理に入り、終了コードを result.json に記録する。
# ai-task.service から、ai ユーザーで実行される。
#
# SBX_TEST_ROOT はテスト専用の変数で、パスとコマンドの場所を差し替える。通常の動作では設定しない。
set -euo pipefail
umask 027
export PATH=/usr/bin:/bin

if [ -n "${SBX_TEST_ROOT:-}" ]; then
  ROOT="$SBX_TEST_ROOT"
  BIN="$ROOT/bin"
else
  ROOT=""
  BIN="/usr/bin"
fi
INBOX="$ROOT/srv/ai-inbox"
OUTBOX="$ROOT/srv/ai-outbox"
RUNS="$ROOT/home/ai/runs"
if [ -n "$ROOT" ]; then
  CLAUDE="$BIN/claude"
else
  CLAUDE="${CLAUDE_BIN:-/usr/bin/claude}"
fi

fail() {
  echo "run.sh: $*" >&2
  exit 1
}

case "$CLAUDE" in
  /*) ;;
  *) fail "CLAUDE_BIN must be an absolute path" ;;
esac

# task.json は supervisor が書く {"v":1,"task_id":…,"model":…}。形式が正しくなければ実行しない
parsed="$("$BIN/python3" -I -c '
import json
import re
import sys

with open(sys.argv[1], "rb") as handle:
    body = handle.read(4097)
if len(body) > 4096:
    sys.exit("task.json is too large")
data = json.loads(body.decode("utf-8"))
if not isinstance(data, dict) or set(data) != {"v", "task_id", "model"}:
    sys.exit("task.json has wrong keys")
if type(data["v"]) is not int or data["v"] != 1:
    sys.exit("task.json has a wrong version")
task_id, model = data["task_id"], data["model"]
if not isinstance(task_id, str) or not re.fullmatch(r"t-[0-9]{8}-[0-9]{4}", task_id):
    sys.exit("task.json has a wrong task_id")
if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}", model):
    sys.exit("task.json has a wrong model")
print(task_id)
print(model)
' "$INBOX/task.json")" || fail "cannot read task.json"
TASK_ID="$(printf '%s\n' "$parsed" | sed -n 1p)"
MODEL="$(printf '%s\n' "$parsed" | sed -n 2p)"

TOKEN_FILE="${CREDENTIALS_DIRECTORY:-}/claude-oauth-token"
if [ -z "${CREDENTIALS_DIRECTORY:-}" ] || [ ! -f "$TOKEN_FILE" ] || [ -L "$TOKEN_FILE" ]; then
  fail "claude-oauth-token is not given (LoadCredential=)"
fi
TOKEN=""
IFS= read -r TOKEN < "$TOKEN_FILE" || true
[ -n "$TOKEN" ] || fail "claude-oauth-token is empty"

# 作業ごとに、新しいホームと作業場所を作成する。すでに存在する場合は中止する
TASK_DIR="$RUNS/$TASK_ID"
HOME_DIR="$TASK_DIR/home"
WORK="$TASK_DIR/work"
OUT="$OUTBOX/$TASK_ID"
mkdir -p "$RUNS"
mkdir -m 700 "$TASK_DIR" || fail "$TASK_DIR already exists"
mkdir -m 700 "$HOME_DIR" "$WORK"
mkdir "$OUT" || fail "$OUT already exists"
mkdir "$OUT/project"

PROMPT="あなたはサンドボックスPCで動くAIエージェントです。次の2つのファイルを読み、命令書のとおりに作業してください。
- 命令書：$INBOX/命令書.md
- 仕様書：$INBOX/仕様書.md

作業は $WORK で行ってください。
成果物は $OUT/project/ に置いてください。
途中経過は、ときどき $OUT/progress.md に短く書いてください。
最後に、何をしたかと結果を $OUT/作業完了.md に書いてください。"

cd "$WORK"
set +e
env -i \
  HOME="$HOME_DIR" \
  PATH=/usr/local/bin:/usr/bin:/bin \
  LANG=C.UTF-8 \
  DISABLE_AUTOUPDATER=1 \
  CLAUDE_CODE_OAUTH_TOKEN="$TOKEN" \
  "$BIN/timeout" -s INT -k 30s 24m \
  "$CLAUDE" -p "$PROMPT" \
  --model "$MODEL" \
  --output-format json \
  --permission-mode auto --permission-prompts none \
  > "$OUT/claude.json"
code=$?
set -e

printf '{"v":1,"exit_code":%d}\n' "$code" > "$OUT/result.json"
