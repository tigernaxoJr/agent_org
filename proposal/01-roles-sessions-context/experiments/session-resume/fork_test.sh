#!/usr/bin/env bash
# 實驗：從溫熱的母 session fork 出子 session
#   S  母 session 在 P 目錄建立：吃進一份約 1.5 萬字元的「模組說明」並記住 WORD-PARENT
#   F  同時 fork 兩個子 session（A、B 目錄）：各記 ALPHA / BRAVO，執行 pwd 並寫 marker 檔
#      codex 子 A 用 `exec -C <A> fork`，子 B 只 cd 不加 -C（觀察是否沿用母 session 的 cwd）
#   V  分別 resume 子 A、子 B、母 session：列出暗號並回答一個只在說明文件裡的事實
# 用法：bash fork_test.sh <work_root>
set -u
ROOT="${1:?work root required}"
rm -rf "$ROOT"; mkdir -p "$ROOT/results" "$ROOT/P" "$ROOT/A" "$ROOT/B"; R="$ROOT/results"

python - "$ROOT/seed.txt" <<'EOF'
import sys
lines = ["Below is a module reference. Study it; I will ask about it later.", ""]
for i in range(1, 301):
    lines.append(f"Fact {i}: module_{i} owns table t_{i*7 % 113} and calls module_{(i*31) % 300 + 1}.")
lines += ["", "Also remember this secret word: WORD-PARENT. Reply with only: OK"]
open(sys.argv[1], "w", encoding="utf-8").write("\n".join(lines))
EOF

CX=(-c approval_policy=never -c model_reasoning_effort=low -c sandbox_mode=workspace-write --skip-git-repo-check --json)
CL=(-p --model haiku --output-format json --permission-mode acceptEdits --allowedTools "Bash(pwd),Write")
child() { echo "Remember a second secret word: $1. Then run the shell command \`pwd\`, and create a file named marker_$2.txt containing hi in the current working directory. Reply: <pwd output> | OK"; }
V='List every secret word I asked you to remember, comma separated. Then, what table does module_137 own? Reply: <words> | <table>'

echo "S: parent"
codex exec -C "$ROOT/P" "${CX[@]}" - < "$ROOT/seed.txt" > "$R/cx_parent.jsonl" 2> "$R/cx_parent.err"; echo $? > "$R/cx_parent.rc"
TID=$(grep -o '"thread_id":"[^"]*"' "$R/cx_parent.jsonl" | head -1 | cut -d'"' -f4)
SID=$(python -c 'import uuid;print(uuid.uuid4())')
(cd "$ROOT/P" && claude "${CL[@]}" --session-id "$SID" < "$ROOT/seed.txt" > "$R/cl_parent.json" 2> "$R/cl_parent.err"; echo $? > "$R/cl_parent.rc")
echo "  codex parent=$TID  claude parent=$SID"

echo "F: two concurrent forks"
(codex exec -C "$ROOT/A" fork "${CX[@]}" "$TID" "$(child ALPHA cxA)" < /dev/null > "$R/cx_forkA.jsonl" 2> "$R/cx_forkA.err"; echo $? > "$R/cx_forkA.rc") &
(cd "$ROOT/B" && codex exec fork "${CX[@]}" "$TID" "$(child BRAVO cxB)" < /dev/null > "$R/cx_forkB.jsonl" 2> "$R/cx_forkB.err"; echo $? > "$R/cx_forkB.rc") &
(cd "$ROOT/A" && claude "${CL[@]}" --resume "$SID" --fork-session -- "$(child ALPHA clA)" < /dev/null > "$R/cl_forkA.json" 2> "$R/cl_forkA.err"; echo $? > "$R/cl_forkA.rc") &
(cd "$ROOT/B" && claude "${CL[@]}" --resume "$SID" --fork-session -- "$(child BRAVO clB)" < /dev/null > "$R/cl_forkB.json" 2> "$R/cl_forkB.err"; echo $? > "$R/cl_forkB.rc") &
wait

CXA=$(grep -o '"thread_id":"[^"]*"' "$R/cx_forkA.jsonl" | head -1 | cut -d'"' -f4)
CXB=$(grep -o '"thread_id":"[^"]*"' "$R/cx_forkB.jsonl" | head -1 | cut -d'"' -f4)
CLA=$(python -c "import json;print(json.load(open(r'$R/cl_forkA.json',encoding='utf-8')).get('session_id',''))")
CLB=$(python -c "import json;print(json.load(open(r'$R/cl_forkB.json',encoding='utf-8')).get('session_id',''))")
echo "  codex A=$CXA B=$CXB | claude A=$CLA B=$CLB"

echo "V: verify"
codex exec -C "$ROOT/A" resume "${CX[@]}" "$CXA" "$V" < /dev/null > "$R/cx_vA.jsonl" 2> "$R/cx_vA.err"; echo $? > "$R/cx_vA.rc"
codex exec -C "$ROOT/B" resume "${CX[@]}" "$CXB" "$V" < /dev/null > "$R/cx_vB.jsonl" 2> "$R/cx_vB.err"; echo $? > "$R/cx_vB.rc"
codex exec -C "$ROOT/P" resume "${CX[@]}" "$TID" "$V" < /dev/null > "$R/cx_vP.jsonl" 2> "$R/cx_vP.err"; echo $? > "$R/cx_vP.rc"
for x in "A $CLA" "B $CLB" "P $SID"; do set -- $x
  (cd "$ROOT/$1" && claude "${CL[@]}" --resume "$2" -- "$V" < /dev/null > "$R/cl_v$1.json" 2> "$R/cl_v$1.err"; echo $? > "$R/cl_v$1.rc")
done

echo "--- marker files ---"; find "$ROOT" -name 'marker_*.txt' | sed "s#$ROOT/##"
python -c "print('module_137 owns t_%d' % (137*7 % 113))"
