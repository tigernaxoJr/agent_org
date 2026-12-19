#!/usr/bin/env bash
# 第二段實驗：在 worktree B resume 既有 session，檢查「實際執行/寫檔」落在哪個目錄
# 用法：bash write_test.sh <work_root> <codex_thread_id> <claude_session_id>
set -u
ROOT="$1"; TID="$2"; SID="$3"
B="$ROOT/wtB"; R="$ROOT/results"
ASK_CX='Run the shell command `pwd` and report its raw output. Then, with a shell command, create a file named marker_codex.txt containing hi in the current working directory. Reply: <pwd output> | done'
ASK_CL='Run the shell command `pwd` and report its raw output. Then create a file named marker_claude.txt containing hi in the current working directory. Reply: <pwd output> | done'

(cd "$B" && codex exec -C "$B" resume -c approval_policy=never -c sandbox_mode=workspace-write -c model_reasoning_effort=low \
  --skip-git-repo-check --json "$TID" "$ASK_CX" < /dev/null > "$R/codex_write_B.jsonl" 2>"$R/codex_write_B.err")
(cd "$B" && claude -p --model haiku --output-format json --resume "$SID" \
  --permission-mode acceptEdits --allowedTools "Bash(pwd),Write" -- "$ASK_CL" < /dev/null > "$R/claude_write_B.json" 2>"$R/claude_write_B.err")

echo "--- marker files found ---"
find "$ROOT" -name 'marker_*.txt' -not -path '*/.git/*'
