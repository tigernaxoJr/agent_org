"""用 `codex sandbox`（不呼叫模型、免費）驗證沙盒寫入範圍。

用法：python codex_sandbox_free.py <profile: :workspace|:read-only>
在「工作目錄」「家目錄下的外部目錄」「系統暫存目錄」各嘗試寫一個檔案，輸出哪些成功。
僅 Windows（用 cmd /c）；Git Bash 需 MSYS_NO_PATHCONV=1（腳本內已設）。
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

profile = sys.argv[1] if len(sys.argv) > 1 else ":workspace"
root = Path.home() / "codex_sandbox_free_tmp"   # 刻意不放在系統暫存目錄
shutil.rmtree(root, ignore_errors=True)
ws = root / "ws"
outside = root / "outside"
ws.mkdir(parents=True)
outside.mkdir()
tmp_target = Path(tempfile.gettempdir()) / "codex_sandbox_free_probe.txt"
tmp_target.unlink(missing_ok=True)
env = dict(os.environ, MSYS_NO_PATHCONV="1")
for label, target in (("workspace", ws / "w.txt"), ("home_outside", outside / "o.txt"), ("system_tmp", tmp_target)):
    subprocess.run(["codex", "sandbox", "-P", profile, "-C", str(ws), "--", "cmd", "/c",
                    f"echo x> \"{target}\""], env=env, stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, timeout=120)
    print(f"{profile:12} {label:13} -> {'寫入成功' if target.exists() else '被拒'}")
tmp_target.unlink(missing_ok=True)
shutil.rmtree(root, ignore_errors=True)
