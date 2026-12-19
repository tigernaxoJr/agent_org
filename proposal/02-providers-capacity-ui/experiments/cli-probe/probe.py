"""探測各 CLI 提供的登入狀態、模型清單、額度資訊，以及未登入時的錯誤。

用法：python probe.py <工作目錄>
- 工作目錄放原始輸出（可能含帳號資訊，不要 commit），並寫出已遮蔽的 summary.json。
- 未登入測試使用工作目錄下的空設定目錄，不會動到真實憑證。
  注意：codex 會警告 CODEX_HOME 不應位於系統暫存目錄下（仍可執行）。
- 會發出三次很便宜的模型呼叫（codex / claude / agy 各一次）。
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
PROMPT = "Reply with OK only."


def redact(text):
    return EMAIL.sub("<email>", text) if isinstance(text, str) else text


def run(args, cwd, env_extra=None, timeout=180):
    env = dict(os.environ, **(env_extra or {}))
    p = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def last_line(text):
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return redact(lines[-1]) if lines else ""


def probe_codex(work):
    out = {}
    code, so, se = run(["codex", "login", "status"], work)
    out["login_status"] = {"exit": code, "text": last_line(so + se)}

    code, so, _ = run(["codex", "debug", "models"], work)
    models = json.loads(so)["models"] if code == 0 else []
    out["models"] = [{"slug": m["slug"], "visibility": m.get("visibility"),
                      "context_window": m.get("context_window"),
                      "reasoning": [r.get("effort") if isinstance(r, dict) else r
                                    for r in m.get("supported_reasoning_levels", [])]}
                     for m in models]

    code, so, se = run(["codex", "exec", "--json", "--skip-git-repo-check",
                        "-c", "approval_policy=never", "-m", "gpt-6.1-terra",
                        "-c", "model_reasoning_effort=low", PROMPT], work)
    (work / "codex_exec.jsonl").write_text(so, encoding="utf-8")
    events = [json.loads(l) for l in so.splitlines() if l.startswith("{")]
    thread = next((e["thread_id"] for e in events if e["type"] == "thread.started"), None)
    out["exec_event_types"] = sorted({e["type"] for e in events})
    out["exec_stdout_has_rate_limits"] = "rate_limits" in so
    # 額度資訊在 session rollout 檔的 token_count 事件裡
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    rollout = next(home.joinpath("sessions").rglob(f"*{thread}.jsonl"), None) if thread else None
    rl = None
    if rollout:
        for line in rollout.read_text(encoding="utf-8").splitlines():
            p = json.loads(line).get("payload", {})
            if isinstance(p, dict) and p.get("type") == "token_count":
                rl = {"rate_limits": p.get("rate_limits"),
                      "last_token_usage": (p.get("info") or {}).get("last_token_usage")}
    out["rollout_token_count"] = rl

    empty = work / "empty_codex_home"
    empty.mkdir(exist_ok=True)
    code, so, se = run(["codex", "exec", "--json", "--skip-git-repo-check",
                        "-c", "approval_policy=never", PROMPT], work,
                       {"CODEX_HOME": str(empty)})
    out["no_auth_exec"] = {"exit": code, "stderr_last": last_line(se)}
    return out


def probe_claude(work):
    out = {}
    code, so, _ = run(["claude", "auth", "status", "--json"], work)
    d = json.loads(so) if so.strip().startswith("{") else {}
    out["auth_status"] = {"exit": code, **{k: d.get(k) for k in
                          ("loggedIn", "authMethod", "apiProvider", "subscriptionType",
                           "loginExpiresAt")},
                          "fields": sorted(d.keys())}
    out["models"] = "無列出指令；--model 接受別名（如 opus、sonnet、haiku）或完整名稱"

    code, so, _ = run(["claude", "-p", "--model", "haiku", "--output-format",
                       "stream-json", "--verbose", "--", PROMPT], work)
    (work / "claude_stream.jsonl").write_text(redact(so), encoding="utf-8")
    events = [json.loads(l) for l in so.splitlines() if l.startswith("{")]
    out["stream_event_types"] = sorted({e["type"] for e in events})
    out["rate_limit_event"] = next((e["rate_limit_info"] for e in events
                                    if e["type"] == "rate_limit_event"), None)
    out["hooks_ran"] = any(e.get("subtype") == "hook_started" for e in events)

    empty = work / "empty_claude_config"
    empty.mkdir(exist_ok=True)
    env = {"CLAUDE_CONFIG_DIR": str(empty)}
    code, so, _ = run(["claude", "auth", "status", "--json"], work, env)
    out["no_auth_status"] = {"exit": code, "loggedIn": json.loads(so).get("loggedIn")}
    code, so, _ = run(["claude", "-p", "--model", "haiku", "--output-format", "json",
                       "--", PROMPT], work, env)
    d = json.loads(so) if so.strip().startswith("{") else {}
    out["no_auth_print"] = {"exit": code, **{k: d.get(k) for k in
                            ("is_error", "terminal_reason", "result")}}
    return out


def probe_agy(work):
    out = {}
    code, so, se = run(["agy", "login", "--status"], work)
    out["login_status"] = {"exit": code, "text": last_line(so + se)}
    code, so, _ = run(["agy", "models"], work)
    out["models"] = [l.split("\t")[0] for l in so.splitlines() if "\t" in l]
    code, so, _ = run(["agy", "usage", "--json"], work)
    d = json.loads(so) if so.strip().startswith("{") else {}
    out["usage"] = (d.get("command") or {}).get("data", {}).get("groups")
    out["usage_model_tokens"] = d.get("usage")
    code, so, _ = run(["agy", "--model", "gemini-4-neon-low", "--output-format", "json",
                       "-p", PROMPT], work)
    d = json.loads(so) if so.strip().startswith("{") else {}
    out["print_json_fields"] = sorted(d.keys())
    out["print_has_quota"] = "remaining_fraction" in so
    return out


def main():
    work = Path(sys.argv[1]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    versions = {c: last_line(run([c, "--version"], work)[1]) for c in ("codex", "claude", "agy")}
    summary = {"versions": versions}
    for name, fn in (("codex", probe_codex), ("claude", probe_claude), ("agy", probe_agy)):
        try:
            summary[name] = fn(work)
        except Exception as e:  # 單一 CLI 失敗不影響其他
            summary[name] = {"error": repr(e)}
    text = redact(json.dumps(summary, ensure_ascii=False, indent=2))
    (work / "summary.json").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
