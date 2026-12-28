"""Run the Python code of an org tool without access to anything but its input.

Containers often forbid user namespaces, so this uses Landlock and seccomp, which need no
privileges. This file is also the program that starts the tool: it runs with ``python -I``,
confines itself for good, and only then loads the code. Keep it free of other imports.
"""

import ctypes
import json
import os
import struct
import sys
from pathlib import Path

TIMEOUT = 30
MAX_OUTPUT = 1 << 20
_MEMORY = 512 << 20
# Landlock ABI 6 (Linux 6.12) also keeps signals and abstract sockets inside.
_LANDLOCK_ABI = 6
_READ = 1 | 4 | 8  # execute, read a file, list a directory
_ALL = (1 << 16) - 1
_FILE_RIGHTS = 1 | 2 | 4 | 1 << 14 | 1 << 15
_EPERM, _ENOSYS = 1, 38
_FIRST_UNREVIEWED = 452  # fchmodat2 (Linux 6.6) and all later calls
# x86-64 calls that Landlock does not cover: other processes, programs, sockets and file metadata.
_REFUSED = (
    57, 58, 59, 322,  # fork, vfork, execve, execveat
    101, 310, 311, 312, 434, 438,  # ptrace, process_vm_*, kcmp, pidfd_*
    29, 30, 31, 64, 65, 66, 68, 69, 70, 71, 240, 241, 242, 243, 244, 245,  # System V and POSIX queues
    141, 142, 144, 203, 251, 302, 314,  # priorities and limits of other processes
    41, 53,  # socket, socketpair
    90, 91, 92, 93, 94, 260, 268,  # chmod, chown
    132, 235, 261, 280,  # utime
    188, 189, 190, 197, 198, 199,  # setxattr, removexattr
    165, 166, 167, 168, 169, 272, 308,  # mounts and namespaces
    248, 249, 250, 298, 321, 323, 425, 426, 427,  # keys, perf, bpf, userfaultfd, io_uring
)


def supported() -> bool:
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        return False
    return bool(ctypes.CDLL(None).syscall(444, None, 0, 1) >= _LANDLOCK_ABI)


def _call(libc: ctypes.CDLL, *args: object) -> int:
    result = libc.syscall(*args)
    if result < 0:
        raise OSError(ctypes.get_errno(), "The tool sandbox could not be set up")
    return int(result)


def _filter() -> bytes:
    """A seccomp program. Offsets of the data: 0 call number, 4 architecture, 16 first argument."""
    allow, kill, refuse = 0x7FFF0000, 0x80000000, 0x00050000

    def step(code: int, yes: int, no: int, value: int) -> bytes:
        return struct.pack("=HBBI", code, yes, no, value)

    def load(offset: int) -> bytes:
        return step(0x20, 0, 0, offset)

    def equal(value: int, yes: int, no: int) -> bytes:
        return step(0x15, yes, no, value)

    def end(value: int) -> bytes:
        return step(0x06, 0, 0, value)

    program = [
        load(4), equal(0xC000003E, 1, 0), end(kill),
        load(0), step(0x35, 0, 1, 0x40000000), end(kill),  # x32 numbers
        step(0x35, 0, 1, _FIRST_UNREVIEWED), end(refuse | _ENOSYS),
        equal(435, 0, 1), end(refuse | _ENOSYS),  # clone3: libc then uses clone
    ]
    for number in _REFUSED:
        program += [equal(number, 0, 1), end(refuse | _EPERM)]
    program += [
        # A thread shares everything (CLONE_THREAD); a new process is refused.
        equal(56, 0, 3), load(16), step(0x45, 1, 0, 0x10000), end(refuse | _EPERM),
        end(allow),
    ]
    return b"".join(program)


def _confine(workdir: str, reads: list[str]) -> None:
    if sys.platform != "linux":
        raise NotImplementedError
    import resource

    for limit, value in (
        (resource.RLIMIT_CPU, TIMEOUT), (resource.RLIMIT_FSIZE, MAX_OUTPUT),
        (resource.RLIMIT_AS, _MEMORY), (resource.RLIMIT_NOFILE, 64), (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(limit, (value, value))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0):  # no new privileges
        raise OSError(ctypes.get_errno(), "The tool sandbox could not be set up")
    rules = struct.pack("=QQQ", _ALL, 3, 3)  # files, TCP bind and connect, signals and sockets
    ruleset = _call(libc, 444, rules, len(rules), 0)
    for path in [*reads, workdir]:
        if not os.path.exists(path):
            continue
        access = _ALL if path == workdir else _READ
        if not os.path.isdir(path):
            access &= _FILE_RIGHTS
        handle = os.open(path, os.O_PATH)
        _call(libc, 445, ruleset, 1, struct.pack("=Qi", access, handle), 0)
        os.close(handle)
    _call(libc, 446, ruleset, 0)
    os.close(ruleset)
    program = _filter()
    buffer = ctypes.create_string_buffer(program, len(program))
    if libc.prctl(22, 2, struct.pack("HxxxxxxP", len(program) // 8, ctypes.addressof(buffer)), 0, 0):
        raise OSError(ctypes.get_errno(), "The tool sandbox could not be set up")


def run(code: str, payload: object, *, timeout: float = TIMEOUT) -> object:
    """Give the payload to the code as JSON on stdin and return the JSON it prints."""
    from tempfile import TemporaryDirectory

    from agent_org.adapters import _process

    if not supported():
        raise RuntimeError("這個環境沒有工具需要的隔離功能，不能執行工具。")
    executable = os.path.realpath(sys.executable)
    with TemporaryDirectory(prefix="org-tool-") as name:
        workdir = Path(name).resolve()
        (workdir / "main.py").write_text(code, encoding="utf-8")
        result = _process.capture(
            [executable, "-I", "-B", str(Path(__file__).resolve()), str(workdir), sys.base_prefix], workdir,
            {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(workdir), "TMPDIR": str(workdir)},
            timeout, stdin=json.dumps(payload, ensure_ascii=False),
        )
    if result.returncode == 124:
        raise ValueError(f"工具執行超過 {timeout:g} 秒。")
    if result.returncode:
        detail = " ".join(result.stderr.split())[-600:]
        raise ValueError(f"工具執行失敗（結束代碼 {result.returncode}）：{detail}")
    try:
        value = json.loads(result.stdout)
        json.dumps(value, ensure_ascii=False).encode()  # Half a character could not be stored.
        return value
    except (ValueError, RecursionError) as error:
        raise ValueError("工具沒有輸出有效的 JSON。") from error


def _start() -> None:
    workdir, base = sys.argv[1:3]
    os.closerange(3, 1024)
    _confine(workdir, [
        "/usr", "/lib", "/lib64", "/bin", "/etc/ld.so.cache", "/dev/null", "/dev/urandom",
        os.path.realpath(base),
    ])
    sys.argv = ["main.py"]
    path = os.path.join(workdir, "main.py")
    with open(path, encoding="utf-8") as file:
        code = compile(file.read(), "main.py", "exec")
    exec(code, {"__name__": "__main__", "__file__": path})  # noqa: S102 - the point of this file


if __name__ == "__main__":
    _start()
