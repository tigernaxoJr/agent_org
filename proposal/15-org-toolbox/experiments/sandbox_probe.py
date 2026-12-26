"""Landlock + seccomp probe: may an unprivileged tool process be confined in the pod?"""
import ctypes, os, resource, struct, subprocess, sys, tempfile, time
libc = ctypes.CDLL(None, use_errno=True)
def sc(*a):
    r = libc.syscall(*a)
    if r < 0: raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return r
READ = 1 | 4 | 8            # execute, read_file, read_dir
ALL_FS = (1 << 16) - 1      # ABI 5: rights 0..15
def confine(reads, writes):
    libc.prctl(38, 1, 0, 0, 0)
    attr = struct.pack("QQQ", ALL_FS, 3, 3)   # fs, tcp bind+connect, scope abstract unix + signal
    rs = sc(444, attr, len(attr), 0)
    for paths, access in ((reads, READ), (writes, ALL_FS)):
        for p in paths:
            if not os.path.exists(p): continue
            fd = os.open(p, os.O_PATH)
            a = access if os.path.isdir(p) else access & ~(8 | 0x1FF0 | 0x2000)
            sc(445, rs, 1, struct.pack("=Qi", a, fd), 0); os.close(fd)
    sc(446, rs, 0)
    # seccomp: socket(domain != AF_UNIX) -> EPERM; x86_64 only
    ins = lambda c, jt, jf, k: struct.pack("HBBI", c, jt, jf, k)
    prog = b"".join([ins(0x20,0,0,4), ins(0x15,1,0,0xC000003E), ins(6,0,0,0x80000000),
        ins(0x20,0,0,0), ins(0x35,0,1,0x40000000), ins(6,0,0,0x80000000),
        ins(0x15,0,3,41), ins(0x20,0,0,16), ins(0x15,1,0,1), ins(6,0,0,0x00050001), ins(6,0,0,0x7FFF0000)])
    buf = ctypes.create_string_buffer(prog)
    fprog = struct.pack("HxxxxxxP", len(prog)//8, ctypes.addressof(buf))
    if libc.prctl(22, 2, fprog, 0, 0): raise OSError(ctypes.get_errno(), "seccomp")
PROBE = r'''
import os, socket, json, sqlite3, hashlib, csv, subprocess, sys
def t(n, f):
    try: f(); print(f"{n}: ALLOWED")
    except Exception as e: print(f"{n}: denied ({type(e).__name__} {getattr(e,'errno','')})")
work = os.getcwd()
t("write workdir", lambda: open("out.json","w").write("{}"))
t("subprocess python", lambda: subprocess.run([sys.executable,"-I","-c","print(1)"],check=True,capture_output=True))
t("read /data/settings.db", lambda: open("/data/settings.db","rb").read(1))
t("list /home/org", lambda: os.listdir("/home/org"))
t("list /workspace", lambda: os.listdir("/workspace"))
t("read server environ", lambda: open("/proc/%s/environ" % os.environ["SRV"],"rb").read(1))
t("write /tmp", lambda: open("/tmp/zz_tool","w"))
t("write /app", lambda: open("/app/zz_tool","w"))
t("signal parent", lambda: os.kill(int(os.environ["SRV"]), 0))
t("tcp to own server", lambda: socket.create_connection(("127.0.0.1",8766),2))
t("udp dns", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x",("1.1.1.1",53)))
print("env:", sorted(k for k in os.environ))
'''
base = os.path.realpath(sys.base_prefix); py = os.path.realpath(sys.executable)
print("python", py, base, sys.version.split()[0])
with tempfile.TemporaryDirectory() as w:
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "SRV": str(os.getppid() if len(sys.argv)<2 else sys.argv[1])}
    reads = ["/usr", "/lib", "/lib64", "/bin", "/etc/ld.so.cache", "/dev/urandom", "/dev/null", base]
    def pre():
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10)); resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 24,)*2)
        confine(reads, [w])
    s = time.monotonic()
    r = subprocess.run([py, "-I", "-c", PROBE], cwd=w, env=env, preexec_fn=pre, capture_output=True, text=True, timeout=30)
    print(r.stdout, r.stderr[-1500:], "exit", r.returncode, f"{time.monotonic()-s:.2f}s")
