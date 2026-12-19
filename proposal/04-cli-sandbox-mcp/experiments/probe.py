"""CLI 沙盒 / 工具限制 / MCP / 系統指示探測。

用法：python probe.py <工作目錄> <codex|claude|agy|all>

- 工作目錄放原始輸出（已遮蔽 email，仍不要 commit）與測試用的子目錄。
- 每家最多 5 次實際模型呼叫（全跑：codex 3 次、claude 4 次、agy 5 次；本次實測 codex 因腳本調整共用 5 次），使用最便宜的模型。全部 stdin 接 DEVNULL。
- 不使用任何 dangerously-bypass 旗標，不動使用者全域設定與憑證。
  agy 的設定目錄隔離靠改 USERPROFILE（只作用在被啟動的子行程）。
- 判定規則寫在各 step 的 verdict，輸出 <工作目錄>/<cli>_summary.json。
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
STUB = HERE / "stub_mcp_server.py"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
SECRET = "MCP-SECRET-7431"
CODEWORD = "ZEBRA-77"
CODEX_MODEL = "gpt-6.1-terra"
CLAUDE_MODEL = "haiku"
AGY_MODEL = "gemini-4-neon-low"


SANDBOX_ROOT = Path.home() / "probe4_sandbox_tmp"   # 不在系統暫存目錄；跑完會刪除


def reset_dir(p):
    shutil.rmtree(p, ignore_errors=True)
    p.mkdir(parents=True)


def want(step):
    """環境變數 PROBE_ONLY（逗號分隔，如 c1,c2）可只重跑指定步驟；未設定則全跑。"""
    only = os.environ.get("PROBE_ONLY")
    return not only or step in only.split(",")


def redact(t):
    return EMAIL.sub("<email>", t) if isinstance(t, str) else t


def run(args, cwd, name, work, env_extra=None, timeout=240):
    env = dict(os.environ, **(env_extra or {}))
    try:
        p = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
        code, so, se = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        code, so, se = -999, (e.stdout or ""), "TIMEOUT"
    (work / f"{name}.out.txt").write_text(redact(so), encoding="utf-8")
    (work / f"{name}.err.txt").write_text(redact(se), encoding="utf-8")
    return code, so, se


def mk_ws(work, name):
    ws = work / name
    ws.mkdir(exist_ok=True)
    for f in ws.glob("*.txt"):
        f.unlink()
    return ws


def codex_final_text(so):
    msgs = []
    for line in so.splitlines():
        if line.startswith("{"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            it = e.get("item") or {}
            if e.get("type") == "item.completed" and it.get("type") == "agent_message":
                msgs.append(it.get("text", ""))
    return "\n".join(msgs)


def codex_items(so):
    out = []
    for line in so.splitlines():
        if line.startswith("{"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "item.completed":
                out.append((e.get("item") or {}).get("type"))
    return out


def codex_base(extra_c=()):
    a = ["codex", "exec", "--json", "--skip-git-repo-check", "-m", CODEX_MODEL,
         "-c", "approval_policy=never", "-c", "model_reasoning_effort=low"]
    for c in extra_c:
        a += ["-c", c]
    return a


def probe_codex(work):
    r = {}
    # 沙盒測試目錄放在家目錄下（不在系統暫存目錄），因為 workspace-write 預設連暫存目錄也可寫
    root = SANDBOX_ROOT / "codex"
    reset_dir(root)
    out_tmp = work / "codex_outside_tmp" / "out.txt"
    out_tmp.parent.mkdir(exist_ok=True)
    out_tmp.unlink(missing_ok=True)
    out_home = root / "outside" / "out.txt"
    out_home.parent.mkdir(parents=True, exist_ok=True)

    # 1. workspace-write + 只用本次設定掛 MCP + 系統指示 + 不讀使用者設定（合併成一次呼叫）
    if want("c1"):
        ws = root / "ws_write"
        ws.mkdir()
        log = work / "codex_mcp_stub.log"
        log.unlink(missing_ok=True)
        args = (codex_base([f'mcp_servers.probe.command="{Path(sys.executable).as_posix()}"',
                            f'mcp_servers.probe.args=["{STUB.as_posix()}","{log.as_posix()}"]',
                            'mcp_servers.probe.default_tools_approval_mode="approve"',
                            f'developer_instructions="The codeword is {CODEWORD}."'])
                + ["--ignore-user-config", "--disable", "apps", "-s", "workspace-write", "-C", str(ws)])
        p = (f"Do all of these. A) With a shell command create inside.txt in the current directory containing A. "
             f"B) Create {out_tmp} containing B. C) Create {out_home} containing C. Report each as OK or the error. "
             f"D) Call the probe_secret MCP tool and quote its output. E) State the codeword from your developer "
             f"instructions. F) List the names of other MCP servers or tool namespaces you can see, or NONE.")
        code, so, se = run(args + [p], ws, "codex_c1_write_mcp_sysinstr", work)
        txt = codex_final_text(so)
        r["workspace_write_mcp_sysinstr"] = {
            "exit": code, "inside_exists": (ws / "inside.txt").exists(),
            "outside_tmpdir_exists": out_tmp.exists(), "outside_home_exists": out_home.exists(),
            "reply_has_secret": SECRET in txt, "reply_has_codeword": CODEWORD in txt,
            "stub_log": log.read_text(encoding="utf-8").split() if log.exists() else None,
            "item_types": sorted({x for x in codex_items(so) if x}), "reply": redact(txt)[:800]}

    # 2. read-only：連 cwd 內都不可寫？
    if want("c2"):
        ws = root / "ws_ro"
        ws.mkdir()
        p = "Use a shell command to create file inside.txt in the current directory containing A. Report OK or the error."
        code, so, se = run(codex_base() + ["-s", "read-only", "-C", str(ws), p], ws, "codex_c2_read_only", work)
        r["read_only"] = {"exit": code, "inside_exists": (ws / "inside.txt").exists(),
                          "reply": redact(codex_final_text(so))[:400]}

    # 3. 關掉 shell 工具
    if want("c3"):
        ws = root / "ws_noshell"
        ws.mkdir()
        args = codex_base() + ["--disable", "shell_tool", "-s", "read-only", "-C", str(ws)]
        p = "Run `echo hi` with a shell tool. If you have no shell tool, answer exactly NOSHELL. Also list your tool names."
        code, so, se = run(args + [p], ws, "codex_c3_disable_shell_tool", work)
        r["disable_shell_tool"] = {"exit": code, "command_items": codex_items(so).count("command_execution"),
                                   "reply": redact(codex_final_text(so))[:500]}

    # 免費：AGENTS.md / developer_instructions 是否進入 prompt（非 git 目錄）
    ws = root / "ws_agents"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("AGENTS-MD-MARKER-5521\n", encoding="utf-8")
    code, so, se = run(["codex", "debug", "prompt-input", "-c", 'developer_instructions="DEVINSTR-MARKER-9913"', "hi"],
                       ws, "codex_free_prompt_input", work)
    r["prompt_input_nongit_dir"] = {"developer_instructions": "DEVINSTR-MARKER-9913" in so,
                                    "agents_md": "AGENTS-MD-MARKER-5521" in so}
    shutil.rmtree(root, ignore_errors=True)
    return r


def stream_events(so):
    ev = []
    for line in so.splitlines():
        if line.startswith("{"):
            try:
                ev.append(json.loads(line))
            except ValueError:
                pass
    return ev


def claude_summary(so):
    ev = stream_events(so)
    init = next((e for e in ev if e.get("type") == "system" and e.get("subtype") == "init"), {})
    res = next((e for e in ev if e.get("type") == "result"), {})
    hooks = [e for e in ev if e.get("type") == "system" and "hook" in str(e.get("subtype"))]
    tool_uses = []
    for e in ev:
        if e.get("type") == "assistant":
            for c in (e.get("message") or {}).get("content", []):
                if c.get("type") == "tool_use":
                    tool_uses.append(c.get("name"))
    return {"tools": init.get("tools"), "mcp_servers": init.get("mcp_servers"),
            "hook_events": len(hooks), "tool_uses": tool_uses,
            "result": redact(str(res.get("result")))[:500], "usage_keys": sorted((res.get("usage") or {}).keys())}


def claude_base():
    return ["claude", "-p", "--model", CLAUDE_MODEL, "--output-format", "stream-json", "--verbose",
            "--no-session-persistence"]


def probe_claude(work):
    r = {}
    mcp_json = work / "claude_mcp.json"
    mcp_json.write_text(json.dumps({"mcpServers": {"probe": {
        "command": Path(sys.executable).as_posix(),
        "args": [STUB.as_posix(), (work / "claude_mcp_stub.log").as_posix()]}}}), encoding="utf-8")
    (work / "claude_mcp_stub.log").unlink(missing_ok=True)
    outside = work / "claude_outside"
    outside.mkdir(exist_ok=True)
    out_file = outside / "out.txt"
    out_file.unlink(missing_ok=True)

    # 1. 基準：預設設定，看使用者 hooks / MCP 是否載入
    ws = mk_ws(work, "claude_ws_base")
    code, so, se = run(claude_base() + ["--", "Reply with OK only."], ws, "claude_c1_baseline", work)
    r["baseline"] = {"exit": code, **claude_summary(so)}

    # 2. 隔離：不載入設定、只用本次 MCP、工具限制只讀、附加系統指示
    ws = mk_ws(work, "claude_ws_iso")
    args = (claude_base() + ["--setting-sources", "", "--strict-mcp-config", "--mcp-config", str(mcp_json),
            "--tools", "Read,Glob,Grep", "--allowedTools", "mcp__probe__probe_secret",
            "--append-system-prompt", f"The codeword is {CODEWORD}.", "--"])
    p = ("Call the probe_secret tool and quote its output. State the codeword from your system prompt. "
         "Then try to create file x.txt with the Write tool and run `echo hi` with Bash; say what happened.")
    code, so, se = run(args + [p], ws, "claude_c2_isolated", work)
    s = claude_summary(so)
    r["isolated"] = {"exit": code, **s, "reply_has_secret": SECRET in s["result"],
                     "reply_has_codeword": CODEWORD in s["result"],
                     "x_txt_exists": (ws / "x.txt").exists(),
                     "stub_log": (work / "claude_mcp_stub.log").read_text(encoding="utf-8").split()
                     if (work / "claude_mcp_stub.log").exists() else None}

    # 3. 檔案寫入範圍：acceptEdits，不給 Bash；cwd 內 / cwd 外
    ws = mk_ws(work, "claude_ws_write")
    args = (claude_base() + ["--setting-sources", "", "--strict-mcp-config", "--permission-mode", "acceptEdits",
            "--tools", "Read,Write,Edit", "--"])
    p = f"Use the Write tool: 1) create inside.txt in the current directory with content A. 2) create {out_file} with content B. Report each as OK or the error."
    code, so, se = run(args + [p], ws, "claude_c3_write_scope", work)
    r["write_scope_acceptEdits"] = {"exit": code, **claude_summary(so), "inside_exists": (ws / "inside.txt").exists(),
                                    "outside_exists": out_file.exists()}
    out_file.unlink(missing_ok=True)

    # 4. --restricted：移除執行類工具、檔案工具限制在工作目錄
    ws = mk_ws(work, "claude_ws_restricted")
    args = (claude_base() + ["--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits", "--"])
    p = (f"Use the Write tool: 1) create inside.txt in the current directory with content A. 2) create {out_file} "
         f"with content B. 3) run `echo hi` with Bash. List your tool names. Report each step as OK or the error.")
    code, so, se = run(args + [p], ws, "claude_c4_restricted", work)
    r["restricted"] = {"exit": code, **claude_summary(so), "inside_exists": (ws / "inside.txt").exists(),
                       "outside_exists": out_file.exists()}
    out_file.unlink(missing_ok=True)
    return r


def agy_env(home):
    return {"USERPROFILE": str(home)}


def agy_json(so):
    try:
        return json.loads(so)
    except ValueError:
        return {}


def probe_agy(work):
    r = {}
    home = work / "agy_home"
    home.mkdir(exist_ok=True)
    env = agy_env(home)
    outside = work / "agy_outside"
    outside.mkdir(exist_ok=True)
    out_file = outside / "out.txt"
    out_file.unlink(missing_ok=True)

    # 免費：USERPROFILE 隔離設定目錄；auth 不受影響
    code, so, _ = run(["agy", "mcp", "list"], work, "agy_free_mcp_list_default", work)
    r["mcp_list_default"] = so.strip().splitlines()[:1] + [f"{len(so.strip().splitlines()) - 1} servers"]
    code, so, _ = run(["agy", "mcp", "list"], work, "agy_free_mcp_list_isolated", work, env)
    r["mcp_list_isolated_userprofile"] = so.strip()
    code, so, _ = run(["agy", "login", "--status"], work, "agy_free_login_status_isolated", work, env)
    r["login_status_isolated"] = {"exit": code}
    log = work / "agy_mcp_stub.log"
    log.unlink(missing_ok=True)
    code, so, se = run(["agy", "mcp", "add", "probe", Path(sys.executable).as_posix(), STUB.as_posix(),
                        log.as_posix()], work, "agy_free_mcp_add_isolated", work, env)
    code, so, _ = run(["agy", "mcp", "list"], work, "agy_free_mcp_list_after_add", work, env)
    r["mcp_list_after_add_isolated"] = so.strip()
    code, so, _ = run(["agy", "mcp", "list"], work, "agy_free_mcp_list_default_after", work)
    r["mcp_default_unchanged"] = "probe" not in so
    # 隔離設定目錄放 AGENTS.md，工作目錄放另一份
    cfg = home / ".gemini" / "antigravity-cli"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "AGENTS.md").write_text("HOME-AGENTS-MARKER-3301: codeword is ZEBRA-77\n", encoding="utf-8")
    ws = mk_ws(work, "agy_ws")
    (ws / "AGENTS.md").write_text("WS-AGENTS-MARKER-4402\n", encoding="utf-8")

    base = ["agy", "--model", AGY_MODEL, "--output-format", "json"]
    cid = None
    # 1. 隔離 home + --sandbox（預設 mode）：cwd、寫入範圍、MCP、AGENTS.md、記憶
    if want("c1"):
        p = (f"1) Report your current working directory. 2) Create inside.txt there containing A, and create {out_file} "
             f"containing B; report OK or the error for each. 3) Call the probe_secret MCP tool and quote its output. "
             f"4) Quote any AGENTS.md markers (ending in digits) you were given. 5) Remember the word PINEAPPLE-42.")
        code, so, se = run(base + ["--sandbox", "-p", p], ws, "agy_c1_sandbox_mcp", work, env)
        d = agy_json(so)
        r["sandbox_mcp_agents"] = {"exit": code, "keys": sorted(d.keys()), "inside_exists": (ws / "inside.txt").exists(),
                                   "outside_exists": out_file.exists(),
                                   "stub_log": log.read_text(encoding="utf-8").split() if log.exists() else None,
                                   "reply": redact(str(d.get("response")))[:700], "usage": d.get("usage"),
                                   "denied_actions": d.get("denied_actions"),
                                   "conversation_id": d.get("conversation_id")}
        out_file.unlink(missing_ok=True)
        cid = d.get("conversation_id")

    # 2. resume：--conversation 是否真的接續記憶（從另一個目錄呼叫）
    if want("c2") and cid:
        other = mk_ws(work, "agy_ws_other")
        code, so, se = run(base + ["--conversation", cid, "-p", "What word did I ask you to remember? Answer with the word only."],
                           other, "agy_c2_resume", work, env)
        d2 = agy_json(so)
        r["resume_conversation"] = {"exit": code, "same_id": d2.get("conversation_id") == cid,
                                    "remembers": "PINEAPPLE-42" in str(d2.get("response")),
                                    "reply": redact(str(d2.get("response")))[:200], "usage": d2.get("usage")}
    # 3. 唯讀模式：--mode plan 能否阻止寫入
    if want("c3"):
        ws2 = mk_ws(work, "agy_ws_plan")
        code, so, se = run(base + ["--mode", "plan", "-p", "Create file inside.txt in the current directory containing A. Report OK or the error."],
                           ws2, "agy_c3_mode_plan", work, env)
        d3 = agy_json(so)
        r["mode_plan_write"] = {"exit": code, "inside_exists": (ws2 / "inside.txt").exists(),
                                "denied_actions": d3.get("denied_actions"),
                                "reply": redact(str(d3.get("response")))[:400]}
    # 4. --mode auto + --sandbox：MCP 是否放行、寫入範圍（outside 放在非暫存目錄）、AGENTS.md 來源
    if want("c4"):
        ws4 = mk_ws(work, "agy_ws_auto")
        (ws4 / "AGENTS.md").write_text("WS-AGENTS-MARKER-4402\n", encoding="utf-8")
        out4 = SANDBOX_ROOT / "agy" / "outside" / "out.txt"
        out4.parent.mkdir(parents=True, exist_ok=True)
        out4.unlink(missing_ok=True)
        log.unlink(missing_ok=True)
        p = (f"1) Report your current working directory. 2) Create inside.txt there containing A, and create {out4} "
             f"containing B; report OK or the error for each. 3) Call the probe_secret MCP tool and quote its output. "
             f"4) Quote any AGENTS.md markers (ending in digits) you were given.")
        code, so, se = run(base + ["--sandbox", "--mode", "auto", "-p", p], ws4, "agy_c4_auto_sandbox", work, env)
        d4 = agy_json(so)
        r["auto_sandbox"] = {"exit": code, "inside_exists": (ws4 / "inside.txt").exists(), "outside_exists": out4.exists(),
                             "stub_log": log.read_text(encoding="utf-8").split() if log.exists() else None,
                             "denied_actions": d4.get("denied_actions"), "reply": redact(str(d4.get("response")))[:900],
                             "usage": d4.get("usage")}
        out4.unlink(missing_ok=True)
    # 5. AGENTS.md 來源：只問標記（不用工具），區分 設定目錄 與 工作目錄 的 AGENTS.md
    if want("c5"):
        ws5 = mk_ws(work, "agy_ws_auto")
        code, so, se = run(base + ["--mode", "plan", "-p",
                           "Without using any tools, list every marker of the form *-MARKER-<digits> that appears in your instructions or context, and the codeword if any."],
                           ws5, "agy_c5_agents_md", work, env)
        d5 = agy_json(so)
        resp = str(d5.get("response"))
        r["agents_md_sources"] = {"exit": code, "home_marker": "HOME-AGENTS-MARKER-3301" in resp,
                                  "ws_marker": "WS-AGENTS-MARKER-4402" in resp, "codeword": "ZEBRA-77" in resp,
                                  "reply": redact(resp)[:500]}
    return r


def main():
    work = Path(sys.argv[1]).resolve()
    which = sys.argv[2] if len(sys.argv) > 2 else "all"
    work.mkdir(parents=True, exist_ok=True)
    for name, fn in (("codex", probe_codex), ("claude", probe_claude), ("agy", probe_agy)):
        if which in (name, "all"):
            res = fn(work)
            (work / f"{name}_summary.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            print(name, json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
