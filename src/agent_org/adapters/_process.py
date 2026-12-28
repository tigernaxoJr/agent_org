"""Noninteractive CLI execution with process-tree cleanup."""

import ctypes
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event, Thread
from time import monotonic
from typing import Any

# Windows needs a suspended launch so descendants cannot escape before assignment.
_CREATE_SUSPENDED = 0x00000004
# Ctrl+C in our console must not reach the command. Only ``cancelled`` stops it.
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_PROCESS_JOB_RIGHTS = 0x0001 | 0x0100 | 0x0800
_JOB_EXTENDED_LIMITS = 9
_JOB_KILL_ON_CLOSE = 0x00002000
# Whether a command also ends when this process is killed. POSIX has no equivalent of the job.
ENDS_WITH_PARENT = os.name == "nt"
# POSIX only: descriptors of the locks that a command keeps held if it outlives this process.
HELD_LOCKS: ContextVar[tuple[int, ...]] = ContextVar("HELD_LOCKS", default=())
# Exit codes of a command that did not end by itself.
TIMED_OUT, STOPPED = 124, 130
# To read what an ended command left in its output, which is no more than a pipe can hold.
_DRAIN_SECONDS = 5
_COMMAND_LINE_MAX = 32767
_POSIX_ARGUMENT_MAX = 131072
_NPM_TARGET = re.compile(r'"%(?:~dp0|dp0%)\\?([^"%]+\.(?:js|cjs|mjs|exe))"', re.IGNORECASE)
# Matched by name, so that a secret we add later is covered without a change here.
_OWN_SECRET = re.compile(r"ORG_\w*(?:PASSWORD|SECRET|TOKEN|KEY)\w*")


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _WindowsJob:
    kernel: Any
    resume: Any
    handle: Any

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise NotImplementedError
        from ctypes import wintypes

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.resume = ctypes.WinDLL("ntdll").NtResumeProcess
        handle = wintypes.HANDLE
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = handle
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = handle
        self.kernel.AssignProcessToJobObject.argtypes = [handle, handle]
        self.kernel.SetInformationJobObject.argtypes = [
            handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        self.kernel.TerminateJobObject.argtypes = [handle, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [handle]
        self.resume.argtypes = [handle]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # Windows closes our handle however we end, and that ends the command too.
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
        if not self.kernel.SetInformationJobObject(
            self.handle, _JOB_EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def start(self, pid: int) -> None:
        if sys.platform != "win32":
            raise NotImplementedError
        process = self.kernel.OpenProcess(_PROCESS_JOB_RIGHTS, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
            status = self.resume(process)
            if status:
                raise OSError(f"Could not resume CLI process (NTSTATUS {status:#x})")
        finally:
            self.kernel.CloseHandle(process)

    def terminate(self) -> None:
        if sys.platform != "win32":
            raise NotImplementedError
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)


def child_env(**changes: str) -> dict[str, str]:
    """The environment for a command that is not our own program: ours, without the server's secrets."""
    return {name: value for name, value in os.environ.items() if not _OWN_SECRET.fullmatch(name)} | changes


def program(argv: list[str], env: dict[str, str]) -> list[str]:
    """Replace a CLI installed by npm with the program its .cmd shim starts.

    CreateProcess finds only .exe files by name, and cmd.exe would reinterpret our arguments.
    """
    if os.name != "nt" or Path(argv[0]).suffix or os.path.dirname(argv[0]):
        return argv
    found = shutil.which(argv[0], path=env.get("PATH"))
    if found is None or Path(found).suffix.lower() not in (".cmd", ".bat"):
        return argv
    shim = Path(found)
    names = _NPM_TARGET.findall(shim.read_text(encoding="utf-8", errors="replace"))
    target = shim.parent / next((name for name in names if name.lower() != "node.exe"), "")
    if not target.is_file():
        raise FileNotFoundError(f"Cannot tell which program {shim.name} starts; install the native CLI")
    if target.suffix.lower() == ".exe":
        return [str(target), *argv[1:]]
    bundled = shim.with_name("node.exe")
    node = str(bundled) if bundled.is_file() else shutil.which("node", path=env.get("PATH"))
    if node is None:
        raise FileNotFoundError(f"{shim.name} needs node, which is not on PATH")
    return [node, str(target), *argv[1:]]


def excess_length(argv: list[str]) -> int:
    """How many characters too long the operating system would find this command."""
    if os.name == "nt":
        return max(0, len(subprocess.list2cmdline(argv)) + 1 - _COMMAND_LINE_MAX)
    return max(0, *(len(os.fsencode(part)) + 1 - _POSIX_ARGUMENT_MAX for part in argv))


def capture(
    argv: list[str] | str, cwd: Path, env: dict[str, str], timeout: float,
    *,
    stdin: str | None = None,
    on_stdout: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command, or a shell command line given as a string, and end its whole tree."""
    job = _WindowsJob() if os.name == "nt" else None
    try:
        with TemporaryFile() as stdout, TemporaryFile() as stderr, TemporaryFile() as source:
            source.write((stdin or "").encode("utf-8", errors="replace"))
            source.seek(0)
            process = subprocess.Popen(
                argv if isinstance(argv, str) else program(argv, env), cwd=cwd, env=env,
                stdin=subprocess.DEVNULL if stdin is None else source,
                stdout=subprocess.PIPE if on_stdout else stdout, stderr=stderr,
                shell=isinstance(argv, str),
                creationflags=_CREATE_SUSPENDED | _CREATE_NEW_PROCESS_GROUP if job else 0,
                start_new_session=job is None,
                pass_fds=() if job else HELD_LOCKS.get(),
            )
            lines: list[bytes] = []
            returned = Event()
            reader = None
            if on_stdout and process.stdout:
                def read_lines() -> None:
                    assert process.stdout is not None
                    with process.stdout as pipe:
                        for line in pipe:
                            if returned.is_set():
                                break
                            lines.append(line)
                            on_stdout(line.decode("utf-8", errors="replace"))

                reader = Thread(target=read_lines, daemon=True)
                reader.start()
            timed_out = stopped = False
            try:
                if job:
                    job.start(process.pid)
                if cancelled is None:
                    process.wait(timeout=timeout)
                else:
                    deadline = monotonic() + timeout
                    while process.poll() is None:
                        if cancelled():
                            stopped = True
                            break
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        try:
                            process.wait(timeout=min(remaining, 0.2))
                        except subprocess.TimeoutExpired:
                            pass
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    if job:
                        job.terminate()
                    elif sys.platform != "win32":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    if reader:
                        # A helper that left the process group can hold the output open for hours.
                        reader.join(_DRAIN_SECONDS)
                        returned.set()
            stdout.seek(0)
            stderr.seek(0)
            error = stderr.read().decode("utf-8", errors="replace")
            if timed_out:
                error += f"\nCommand timed out after {timeout:g} seconds.\n"
            return subprocess.CompletedProcess(
                argv, STOPPED if stopped else TIMED_OUT if timed_out else process.returncode,
                (b"".join(lines) if reader else stdout.read()).decode("utf-8", errors="replace"),
                error,
            )
    finally:
        if job:
            job.close()
