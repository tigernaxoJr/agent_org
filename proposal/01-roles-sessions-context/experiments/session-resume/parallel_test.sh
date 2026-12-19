#!/usr/bin/env bash
# 實驗：同一 provider 多實例平行執行、共用預設設定目錄
#   R1 平行建立 N 個 session（各記不同暗號）
#   R2 平行 resume 這 N 個 session（各自的目錄），檢查有無串線
#   R3 兩個 run 同時 resume「同一個」session，再由第三次 resume 檢查歷史是否損壞
# 用法：bash parallel_test.sh <work_root> [N=3]
set -u
ROOT="${1:?work root required}"; N="${2:-3}"
rm -rf "$ROOT"; mkdir -p "$ROOT/results"; R="$ROOT/results"
for i in $(seq 1 "$N"); do mkdir -p "$ROOT/w$i"; done

CX=(-c approval_policy=never -c model_reasoning_effort=low --skip-git-repo-check --json)
CL=(-p --model haiku --output-format json)
seed() { echo "Remember this secret word: WORD-$1-$2. Reply with only: OK"; }
ASK='What secret word did I ask you to remember? Reply with only the word, or UNKNOWN.'

cx_new()    { codex exec -C "$ROOT/w$2" "${CX[@]}" "$(seed codex $2)" < /dev/null > "$R/$1.jsonl" 2> "$R/$1.err"; echo $? > "$R/$1.rc"; }
cx_resume() { codex exec -C "$ROOT/w$2" resume "${CX[@]}" "$3" "$4" < /dev/null > "$R/$1.jsonl" 2> "$R/$1.err"; echo $? > "$R/$1.rc"; }
cl_new()    { (cd "$ROOT/w$2" && claude "${CL[@]}" --session-id "$3" -- "$(seed claude $2)" < /dev/null > "$R/$1.json" 2> "$R/$1.err"; echo $? > "$R/$1.rc"); }
cl_resume() { (cd "$ROOT/w$2" && claude "${CL[@]}" --resume "$3" -- "$4" < /dev/null > "$R/$1.json" 2> "$R/$1.err"; echo $? > "$R/$1.rc"); }
tid_of()    { grep -o '"thread_id":"[^"]*"' "$R/$1.jsonl" | head -1 | cut -d'"' -f4; }

declare -A CXT CLS
for i in $(seq 1 "$N"); do CLS[$i]=$(python -c 'import uuid;print(uuid.uuid4())'); done

echo "R1: parallel create"
for i in $(seq 1 "$N"); do cx_new "cx_r1_$i" "$i" & cl_new "cl_r1_$i" "$i" "${CLS[$i]}" & done; wait
for i in $(seq 1 "$N"); do CXT[$i]=$(tid_of "cx_r1_$i"); echo "  codex $i -> ${CXT[$i]}   claude $i -> ${CLS[$i]}"; done

echo "R2: parallel resume (distinct sessions)"
for i in $(seq 1 "$N"); do cx_resume "cx_r2_$i" "$i" "${CXT[$i]}" "$ASK" & cl_resume "cl_r2_$i" "$i" "${CLS[$i]}" "$ASK" & done; wait

echo "R3: two concurrent resumes of the SAME session (session 1), then verify"
cx_resume cx_r3_a 1 "${CXT[1]}" "Remember a second word too: ALPHA. Reply only OK" &
cx_resume cx_r3_b 1 "${CXT[1]}" "Remember a second word too: BRAVO. Reply only OK" &
cl_resume cl_r3_a 1 "${CLS[1]}" "Remember a second word too: ALPHA. Reply only OK" &
cl_resume cl_r3_b 1 "${CLS[1]}" "Remember a second word too: BRAVO. Reply only OK" &
wait
V='List every secret word I asked you to remember, in order, comma separated.'
cx_resume cx_r3_v 1 "${CXT[1]}" "$V" & cl_resume cl_r3_v 1 "${CLS[1]}" "$V" & wait
echo done
