"""Run ``org start`` and restart it when its source changes.

Only the standard library is imported here. Changed dependencies are installed before
each start, and on Windows a file that this process had loaded could not be replaced.
"""

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from time import sleep

# Exit code of a child that closed because it was asked to restart; argparse uses 2.
RELOAD = 3
REPO = Path(__file__).resolve().parents[2]
_POLL_SECONDS = 0.3
_WATCHED = (
    ("src/agent_org", (".py", ".sql")),
    ("schemas", (".json",)),
    ("runner/adapters", (".yaml",)),
)
_WATCHED_FILES = ("pyproject.toml", "uv.lock", "runner/providers.yaml")

Snapshot = dict[str, tuple[int, int]]


def _stamp(files: Snapshot, path: Path, name: str) -> None:
    try:
        info = path.stat()
    except OSError:  # Editors and Git replace files, so one can be missing for a moment.
        return
    files[name] = (info.st_mtime_ns, info.st_size)


def snapshot(repo: Path) -> Snapshot:
    """Files that a running process has already loaded, so a change needs a restart."""
    files: Snapshot = {}
    for folder, suffixes in _WATCHED:
        for path in (repo / folder).rglob("*"):
            if path.suffix in suffixes:
                _stamp(files, path, path.relative_to(repo).as_posix())
    for name in _WATCHED_FILES:
        _stamp(files, repo / name, name)
    return files


def static_versions(static: Path) -> dict[str, str]:
    """Newest change to the stylesheets and to the rest of the browser files."""
    files: Snapshot = {}
    for path in static.rglob("*"):
        if path.is_file():
            _stamp(files, path, path.relative_to(static).as_posix())
    styles = {name: stamp for name, stamp in files.items() if name.endswith(".css")}
    rest = {name: stamp for name, stamp in files.items() if name not in styles}
    # Hashing the names as well makes a deleted or renamed file count as a change.
    return {"css": f"{hash(tuple(sorted(styles.items()))):x}", "app": f"{hash(tuple(sorted(rest.items()))):x}"}


class Watcher:
    """Collect changes once the files have been still for one poll."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.loaded = snapshot(repo)
        self.last = self.loaded
        self.seen = self.loaded

    def poll(self) -> list[str]:
        """Files that differ from the loaded ones, or [] if nothing new settled."""
        current = snapshot(self.repo)
        settled = current == self.last
        self.last = current
        if not settled or current == self.seen:
            return []
        self.seen = current
        return sorted(
            name for name in current.keys() | self.loaded.keys()
            if current.get(name) != self.loaded.get(name)
        )

    def mark_loaded(self) -> None:
        self.loaded = self.last = self.seen = snapshot(self.repo)


def syntax_errors(repo: Path, names: Sequence[str]) -> list[str]:
    errors = []
    for name in names:
        path = repo / name
        if path.suffix != ".py" or not path.is_file():
            continue
        try:
            compile(path.read_bytes(), name, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as error:
            line = getattr(error, "lineno", None)
            errors.append(f"{name}{f':{line}' if line else ''}  {getattr(error, 'msg', error)}")
    return errors


def _install(repo: Path) -> None:
    """Install changed dependencies. Do it apart from the start, because it can write uv.lock."""
    uv = os.environ.get("UV")  # Set by `uv run`.
    if uv and subprocess.run([uv, "sync", "--inexact", "--quiet", "--project", str(repo)], check=False).returncode:
        _say("依賴沒有更新成功，先用目前安裝的版本。")


def _say(text: str) -> None:
    print(f"[dev] {text}", flush=True)


def _listing(names: Sequence[str]) -> str:
    shown = "、".join(names[:3])
    return shown if len(names) <= 3 else f"{shown} 等 {len(names)} 個檔案"


def _run_child(command: Sequence[str], watcher: Watcher) -> int:
    child = subprocess.Popen(command, stdin=subprocess.PIPE)
    assert child.stdin is not None
    asked = False
    try:
        while child.poll() is None:
            if not asked and (changed := watcher.poll()):
                if errors := syntax_errors(watcher.repo, changed):
                    _say("程式有語法錯誤，先維持目前的版本，修好後會自動重新啟動：")
                    print("\n".join(f"      {error}" for error in errors), flush=True)
                else:
                    _say(f"已修改 {_listing(changed)}，重新啟動中…")
                    asked = True
                    try:
                        child.stdin.close()  # The child reads end of file as "restart".
                    except OSError:
                        pass  # It ended by itself in the meantime.
            sleep(_POLL_SECONDS)
        return child.returncode
    except KeyboardInterrupt:
        # The console sent Ctrl+C to the child as well; it finishes running cards first.
        while True:
            try:
                child.wait()
                return 130
            except KeyboardInterrupt:
                continue


def supervise(arguments: Sequence[str], repo: Path = REPO) -> int:
    """Run ``org start`` with these arguments until the user stops it."""
    if not (repo / "pyproject.toml").is_file():
        print("--dev 要從 Agent Org 的 repo 執行。", file=sys.stderr)
        return 1
    options = [argument for argument in arguments if argument != "--dev"]
    watcher = Watcher(repo)
    _say("開發模式：修改 Python 程式會自動重新啟動，修改網頁檔案會自動更新畫面。")
    while True:
        _install(repo)
        watcher.mark_loaded()
        code = _run_child([sys.executable, "-m", "agent_org", "start", *options, "--reload"], watcher)
        if code == RELOAD:
            if "--no-browser" not in options:
                options.append("--no-browser")  # The page that is already open reconnects.
            continue
        if code in (0, 130):
            return code
        _say("已停止。修改檔案後會自動再啟動，或按 Ctrl+C 結束。")
        # Settings saved from the page also change config.yaml, so it only counts here.
        settings: Snapshot = {}
        _stamp(settings, repo / "runner" / "config.yaml", "config")
        try:
            while not watcher.poll():
                latest: Snapshot = {}
                _stamp(latest, repo / "runner" / "config.yaml", "config")
                if latest and latest != settings:
                    break
                sleep(_POLL_SECONDS)
        except KeyboardInterrupt:
            return 130
