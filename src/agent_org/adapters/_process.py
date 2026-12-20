"""Noninteractive CLI execution with process-tree cleanup."""

import ctypes
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryFile
from threading import Thread
from time import monotonic
from typing import Any

# Windows needs a suspended launch so descendants cannot escape before assignment.
_CREATE_SUSPENDED = 0x00000004
_PROCESS_JOB_RIGHTS = 0x0001 | 0x0100 | 0x0800


class _WindowsJob:
    def __init__(self) -> None:
        from ctypes import wintypes

        self.kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        self.resume: Any = ctypes.WinDLL("ntdll").NtResumeProcess
        handle = wintypes.HANDLE
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = handle
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = handle
        self.kernel.AssignProcessToJobObject.argtypes = [handle, handle]
        self.kernel.TerminateJobObject.argtypes = [handle, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [handle]
        self.resume.argtypes = [handle]
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def start(self, pid: int) -> None:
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
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)


def capture(
    argv: list[str], cwd: Path, env: dict[str, str], timeout: float,
    *,
    on_stdout: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    job = _WindowsJob() if os.name == "nt" else None
    try:
        with TemporaryFile() as stdout, TemporaryFile() as stderr:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if on_stdout else stdout, stderr=stderr, shell=False,
                creationflags=_CREATE_SUSPENDED if job else 0,
                start_new_session=job is None,
            )
            lines: list[bytes] = []
            reader = None
            if on_stdout and process.stdout:
                def read_lines() -> None:
                    assert process.stdout is not None
                    with process.stdout as pipe:
                        for line in pipe:
                            lines.append(line)
                            on_stdout(line.decode("utf-8", errors="replace"))

                reader = Thread(target=read_lines)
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
                        reader.join()
            stdout.seek(0)
            stderr.seek(0)
            error = stderr.read().decode("utf-8", errors="replace")
            if timed_out:
                error += f"\nCLI timed out after {timeout:g} seconds.\n"
            return subprocess.CompletedProcess(
                argv, 130 if stopped else 124 if timed_out else process.returncode,
                (b"".join(lines) if reader else stdout.read()).decode("utf-8", errors="replace"),
                error,
            )
    finally:
        if job:
            job.close()
