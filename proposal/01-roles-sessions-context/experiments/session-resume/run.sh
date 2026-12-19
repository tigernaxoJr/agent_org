#!/usr/bin/env bash
# 實驗：codex / claude 的 session 能否跨 cwd（worktree）resume
# 用法：bash run.sh <work_root>
# 產出：<work_root>/results/*.json 與 summary.txt
set -u
ROOT="${1:?work root required}"
rm -rf "$ROOT"; mkdir -p "$ROOT/results"
cd "$ROOT"

# A = 主 repo，B = 同 repo 的 git worktree，C = 不相干目錄
git init -q repoA && (cd repoA && git commit -q --allow-empty -m init && git worktree add -q ../wtB -b lane-b)
mkdir -p dirC
A="$ROOT/repoA"; B="$ROOT/wtB"; C="$ROOT/dirC"
R="$ROOT/results"

SEED='Remember this secret word: PELICAN-42. Reply with only: OK'
ASK='What secret word did I ask you to remember earlier? Also state the primary working directory shown in your environment context. Answer in one line: <word> | <cwd>. If you do not know the word, say UNKNOWN.'

echo "=== codex ==="
CX=(-c approval_policy=never -c model_reasoning_effort=low --skip-git-repo-check --json)
(cd "$A" && codex exec "${CX[@]}" "$SEED" < /dev/null > "$R/codex_seed_A.jsonl" 2>"$R/codex_seed_A.err")
TID=$(grep -o '"thread_id":"[^"]*"' "$R/codex_seed_A.jsonl" | head -1 | cut -d'"' -f4)
echo "codex thread: $TID"
for d in B C A; do
  eval dir=\$$d
  (cd "$dir" && codex exec resume "${CX[@]}" "$TID" "$ASK" < /dev/null > "$R/codex_resume_$d.jsonl" 2>"$R/codex_resume_$d.err")
done

echo "=== claude ==="
SID=$(python -c 'import uuid;print(uuid.uuid4())')
CL=(-p --model haiku --output-format json)
(cd "$A" && claude "${CL[@]}" --session-id "$SID" "$SEED" < /dev/null > "$R/claude_seed_A.json" 2>"$R/claude_seed_A.err")
echo "claude session: $SID"
for d in B C A; do
  eval dir=\$$d
  (cd "$dir" && claude "${CL[@]}" --resume "$SID" "$ASK" < /dev/null > "$R/claude_resume_$d.json" 2>"$R/claude_resume_$d.err")
done
echo done
