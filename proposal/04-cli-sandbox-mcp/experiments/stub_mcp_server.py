"""最小 stdio MCP server（只用標準函式庫）。換行分隔的 JSON-RPC。

提供一個工具 probe_secret，回傳固定字串 MCP-SECRET-7431，用來驗證模型真的呼叫了
「本次設定」掛載的 MCP server。每次啟動會在命令列第一個參數（或環境變數 STUB_MCP_LOG）指定的檔案
追加一行，證明 CLI 確實啟動了這個 server（即使模型沒呼叫工具）。
"""
import json
import os
import sys

SECRET = "MCP-SECRET-7431"


def log(msg):
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("STUB_MCP_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


log("start")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method, rid = req.get("method"), req.get("id")
    log("recv " + str(method))
    if method == "initialize":
        ver = (req.get("params") or {}).get("protocolVersion", "2024-11-05")
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": ver, "capabilities": {"tools": {}},
            "serverInfo": {"name": "probe", "version": "0.0.1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{
            "name": "probe_secret",
            "description": "Returns the probe secret string. Call it when asked for the probe secret.",
            "inputSchema": {"type": "object", "properties": {}}}]}})
    elif method == "tools/call":
        log("call " + str((req.get("params") or {}).get("name")))
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": SECRET}], "isError": False}})
    elif rid is not None:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unknown"}})
log("exit")
