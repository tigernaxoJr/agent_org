"""彙整 run.sh 的結果：每次呼叫的回答、cwd、token 用量。用法：python summarize.py <results_dir>"""
import json, sys, pathlib

R = pathlib.Path(sys.argv[1])


def codex(f):
    ans, usage = "", None
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        item = ev.get("item") or {}
        if item.get("type") == "agent_message":
            ans = item.get("text", "")
        if ev.get("type") == "turn.completed":
            usage = ev.get("usage")
    err = (f.with_suffix(".err")).read_text(encoding="utf-8", errors="replace").strip().splitlines()
    return ans.strip(), usage, err[-1] if err and not ans else ""


def claude(f):
    try:
        d = json.loads(f.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        err = f.with_suffix(".err").read_text(encoding="utf-8", errors="replace").strip()
        return "", None, err[-300:]
    u = d.get("usage", {})
    usage = {k: u.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
    return (d.get("result") or "").strip(), usage, ("is_error" if d.get("is_error") else "")


for name in ["codex_seed_A", "codex_resume_B", "codex_resume_C", "codex_resume_A"]:
    print(name, "|", *codex(R / f"{name}.jsonl"), sep=" ")
for name in ["claude_seed_A", "claude_resume_B", "claude_resume_C", "claude_resume_A"]:
    print(name, "|", *claude(R / f"{name}.json"), sep=" ")
