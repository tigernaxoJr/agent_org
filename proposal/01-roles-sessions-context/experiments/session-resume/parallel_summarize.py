"""彙整 parallel_test.sh 結果。用法：python parallel_summarize.py <results_dir>"""
import json, sys, pathlib, re

R = pathlib.Path(sys.argv[1])
NOISE = re.compile(r"MCP tool call failed|Reading additional input from stdin")


def read(p):
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def answer(name):
    """回傳 (回答, usage 摘要)。codex usage 是 thread 累計值；claude 為單次呼叫值。"""
    if (R / f"{name}.jsonl").exists():
        ans, usage = "", ""
        for line in read(R / f"{name}.jsonl").splitlines():
            try:
                ev = json.loads(line)
            except Exception:
                continue
            it = ev.get("item") or {}
            if ev.get("type") == "item.completed" and it.get("type") == "agent_message":
                ans = it.get("text", "")
            if ev.get("type") == "turn.completed":
                u = ev.get("usage") or {}
                usage = f"in={u.get('input_tokens')} cached={u.get('cached_input_tokens')} (cumulative)"
        return ans, usage
    try:
        d = json.loads(read(R / f"{name}.json"))
        u = d.get("usage") or {}
        usage = f"in={u.get('input_tokens')} cache_read={u.get('cache_read_input_tokens')} cache_write={u.get('cache_creation_input_tokens')}"
        return ("[is_error] " if d.get("is_error") else "") + (d.get("result") or ""), usage
    except Exception:
        return "", ""


for p in sorted(R.glob("*.rc")):
    name = p.stem
    err = [l for l in read(R / f"{name}.err").splitlines() if l.strip() and not NOISE.search(l)]
    ans, usage = answer(name)
    print(f"{name:10} rc={read(p).strip():3} ans={ans.strip().replace(chr(10), ' ')[:90]!r} {usage}"
          + (f"  ERR: {err[-1][:160]}" if err else ""))
