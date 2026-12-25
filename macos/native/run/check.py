"""Does `mlp run` with mlp-run behave exactly like the Python-only one?

    python3 run/check.py [-v] [<helper> [<name part>...]]      (default helper: build/mlp-run, default: every scenario)

Every scenario runs twice side by side: "alone" = bin/mlp of this repo without the helper, "new" = with it. Each talks to a stub coordinator that records what it is asked and answers by the scenario's script. Compared:
the requests in order with their bodies, exit code, stdout, stderr, and what the command itself sees (environment, open
files, signals, session). Ports 7861-7863, nothing of the real coordinator. About a minute (heartbeats are every 20 s).
"""
import fcntl
import json
import os
import random
import re
import shutil
import signal
import pty
import socket
import subprocess
import sys
import tempfile
import termios
import tty
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARGS = [a for a in sys.argv[1:] if a != "-v"]
VERBOSE = "-v" in sys.argv
HELPER = os.path.abspath(ARGS[0] if ARGS else os.path.join(ROOT, "build", "mlp-run"))
CLI = os.path.abspath(os.path.join(ROOT, "..", "..", "bin", "mlp"))
VARIANTS = ("alone", "new")
SHARED, OWN = 7861, {"alone": 7862, "new": 7863}       # OWN: for scenarios in which the server goes away
TMP = tempfile.mkdtemp(prefix="mlp-run-check-")

SEES = r"""
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <unistd.h>
extern char **environ;
int main(int c, char **v) {
  sigset_t m; sigprocmask(0, 0, &m);
  printf("sid %d pgid %d\n", getsid(0) == getpid(), getpgrp() == getpid());
  for (int s = 1; s < 32; s++) { struct sigaction a; sigaction(s, 0, &a); if (a.sa_handler == SIG_IGN) printf("ignores %d\n", s); if (sigismember(&m, s)) printf("blocks %d\n", s); }
  for (int f = 0; f < 256; f++) if (fcntl(f, F_GETFD) >= 0) printf("fd %d\n", f);
  for (int i = 0; i < c; i++) printf("arg %s\n", v[i]);
  char d[2048]; printf("cwd %s\n", getcwd(d, sizeof d));
  for (char **e = environ; *e; e++) printf("env %s\n", *e);
  if (getenv("READ_STDIN")) { int n = fread(d, 1, sizeof d, stdin); printf("stdin %d %.*s\n", n, n, d); }
}
"""

# Waits for signals. Not a shell loop: sh survives a SIGINT to its group (1.7 % of the time) when its `sleep` ends just then.
NAP = r"""
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
static int code;
static void on(int s) { if (code == 999) { write(1, "int\n", 4); return; } _exit(code); }
int main(int c, char **v) {     /* nap <file to make> [<signal> <exit code | -1: ignore | 999: say it and go on>] */
  if (c > 2) { code = atoi(v[3]); signal(atoi(v[2]), code < 0 ? SIG_IGN : on); }
  close(open(v[1], O_CREAT | O_WRONLY, 0644));
  for (;;) pause();
}
"""


class Stub:
    """One coordinator per URL prefix, so that all scenarios can share a port. `script` maps "METHOD /path" (ids left out:
    /leases/*/claim) to a list of answers, the last one repeated: a dict / list / None (200 with that JSON), a number (that
    status), a str (200 with this text), bytes (sent as they are), "drop" (close without answering), ("slow", s, answer)."""

    def __init__(self, script=None):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.seen, self.lock, self.heartbeats = [], threading.Lock(), []

    DEFAULT = {"GET /health": ["ok"], "POST /sessions": [{"session_id": "s_1"}], "POST /jobs": [{"job_id": "j_1"}],
               "POST /leases": [{"lease_id": "l_1", "status": "granted", "claim_required": True}],
               "POST /leases/*/claim": [{"status": "granted", "claimed": True}]}

    def answer(self, method, path, headers, body):
        key = method + " " + re.sub(r"^/(leases|jobs|sessions)/[^/]+", r"/\1/*", path)
        with self.lock:
            if key.endswith("/heartbeat"):
                self.heartbeats.append((time.monotonic(), body))
            else:
                self.seen.append((method + " " + path, headers.get("content-type"), body))
            todo = self.script.get(key) or self.DEFAULT.get(key) or [{"ok": True}]
            return todo.pop(0) if key in self.script and len(todo) > 1 else todo[0]


class Server:
    def __init__(self, port):
        self.port, self.stubs, self.sock = port, {}, None

    def up(self):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port))
        s.listen(256)
        self.sock = s
        threading.Thread(target=self.serve, args=(s,), daemon=True).start()

    def down(self):
        s, self.sock = self.sock, None
        s.shutdown(socket.SHUT_RDWR) if False else None
        s.close()
        try:
            socket.create_connection(("127.0.0.1", self.port), 1).close()   # wakes the accept() that still holds the port
        except OSError:
            pass

    def serve(self, s):
        s.settimeout(0.05)
        while self.sock is s:
            try:
                c, _ = s.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            c.settimeout(20)
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                got = c.recv(65536)
                if not got:
                    return
                buf += got
            head, _, body = buf.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
            while len(body) < int(headers.get("content-length", 0)):
                body += c.recv(65536)
            method, path, _ = lines[0].split(" ")
            _, prefix, path = path.split("/", 2)
            assert headers["host"] in ("127.0.0.1:%d" % self.port, "localhost:%d" % self.port) and headers["connection"] == "close"
            a = self.stubs[prefix].answer(method, "/" + path, headers, json.loads(body) if body else None)
            self.send(c, a)
        except (OSError, ValueError, KeyError):
            pass
        finally:
            c.close()

    def send(self, c, a):
        if a == "drop":
            return
        if isinstance(a, tuple):
            time.sleep(a[1])
            return self.send(c, a[2])
        if isinstance(a, bytes):
            step = max(40, len(a) // 50)
            for i in range(0, len(a), step):      # in pieces
                c.sendall(a[i:i + step])
                time.sleep(0.002)
            return
        code, raw = 200, a if isinstance(a, str) else json.dumps(a)
        if isinstance(a, int) and not isinstance(a, bool):
            code, raw = a, json.dumps({"error": "stub says %d" % a})
        raw = raw.encode()
        c.sendall(b"HTTP/1.1 %d X\r\nContent-Length: %d\r\nContent-Type: application/json\r\n\r\n" % (code, len(raw)) + raw)


GATE = threading.Lock()


def paced():
    """The runs mostly sleep; their starts are spread out so that all of this stays below two cores."""
    with GATE:
        time.sleep(0.05)


class Run:
    def __init__(self, sc, variant, server, prefix):
        self.sc, self.variant, self.server = sc, variant, server
        self.stub = server.stubs[prefix] = Stub(sc.get("script"))
        self.dir = os.path.join(TMP, prefix)
        os.makedirs(self.dir, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not re.match("MLP_|CLAUDE|CODEX|T3CODE|GEMINI|Malloc|__CF", k)}
        env.update(MLP_URL="http://%s:%d/%s" % (sc.get("host", "127.0.0.1"), server.port, prefix), D=self.dir, SEES=os.path.join(TMP, "sees"),
                   MLP_RUN_HELPER="0" if variant == "alone" else HELPER)
        env.update(sc.get("env") or {})
        for k in [k for k, v in env.items() if v is None]:
            del env[k]
        argv = [sys.executable, CLI, "run"] + sc.get("opts", ["--label", "Check the runner", "--why", "Compare the two runners."])
        argv += ["--"] + [a.replace("$D", self.dir).replace("$SEES", env["SEES"]) for a in sc["cmd"]]
        out = open(os.path.join(self.dir, "out"), "wb")
        err = open(os.path.join(self.dir, "err"), "wb")
        ends = pty.openpty() if sc.get("terminal") else None
        if ends:
            tty.setraw(ends[1], termios.TCSANOW)
            mode = termios.tcgetattr(ends[1])
            mode[3] |= termios.ISIG | termios.NOFLSH        # ^C works, and does not throw the output away
            termios.tcsetattr(ends[1], termios.TCSANOW, mode)
            self.keys = ends[0]
        paced()
        self.t0 = time.monotonic()
        self.p = subprocess.Popen(argv, env=env, cwd=self.dir, stdin=ends[1] if ends else subprocess.PIPE if "stdin" in sc else subprocess.DEVNULL,
                                  stdout=ends[1] if ends else out, stderr=ends[1] if ends else err, pass_fds=sc.get("fds", ()), preexec_fn=sc.get("pre"),
                                  start_new_session=True)
        self.note = []
        if ends:
            def show():
                with out:
                    while True:
                        try:
                            got = os.read(ends[0], 65536)
                        except OSError:
                            got = b""
                        if not got:
                            return
                        out.write(got)
            os.close(ends[1])
            screen = threading.Thread(target=show, daemon=True)
            screen.start()
        try:
            if "stdin" in sc:
                self.p.stdin.write(sc["stdin"])
                self.p.stdin.close()
            if "do" in sc:
                sc["do"](self)
            self.rc = self.p.wait(sc.get("limit", 20))
        except Exception as e:
            self.rc = "%s: %s" % (type(e).__name__, e)
        finally:
            self.took = time.monotonic() - self.t0
            if self.p.poll() is None:
                self.p.kill()
                self.p.wait()
            if "after" in sc:
                sc["after"](self)
            for pid in self.pids():
                try:
                    os.killpg(pid, signal.SIGKILL)      # groups that the scenario left behind on purpose
                except OSError:
                    pass
        if ends:
            screen.join(5)
            os.close(ends[0])
        self.out = open(out.name, "rb").read().decode("utf-8", "replace")
        self.err = open(err.name, "rb").read().decode("utf-8", "replace")

    def pids(self):
        return {b["pid"] for w, _, b in self.stub.seen if w.endswith("/progress") and isinstance(b.get("pid"), int)}

    def until(self, what, limit=15):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if what():
                return
            time.sleep(0.01)
        raise RuntimeError("waited in vain")

    def file(self, name="ready"):
        self.until(lambda: os.path.exists(os.path.join(self.dir, name)))

    def asked(self, what, n=1):
        self.until(lambda: sum(what in w for w, _, _ in list(self.stub.seen)) >= n)

    def result(self):
        """Everything that must be the same, with the pids replaced by their roles."""
        roles = {self.p.pid: "<mlp run>"}
        roles.update({p: "<command>" for p in self.pids()})

        def role(v):
            if isinstance(v, dict):
                return {k: roles.get(x, x) if k in ("pid", "child_pid", "waiter_pid") else role(x) for k, x in v.items()}
            return v
        asked, polls = [], 0
        for w, ctype, b in self.stub.seen:
            if w.endswith("/claim") and asked and asked[-1][0] == w:
                polls += 1
                continue
            asked.append((w, ctype, role(b)))

        def plain(s):
            for p, r in roles.items():
                s = re.sub(r"\b%d\b" % p, r, s)
            return s.replace(self.dir, "<dir>").replace(str(self.server.port), "<port>").replace(os.path.basename(self.dir), "<prefix>")
        lines = [l for l in plain(self.out).split("\n") if not re.match("env (MLP_RUN_HELPER|__CF)", l)]
        r = {"exit": self.rc, "asked": asked, "stdout": lines, "stderr": plain(self.err), "note": self.note}
        return json.loads(plain(json.dumps(r))), polls


SH = "/bin/sh"
SC = {}


def sc(name, cmd, **kw):
    SC[name] = dict(kw, cmd=cmd if isinstance(cmd, list) else [SH, "-c", cmd])


def sends(sig, before=lambda r: r.file(), then=None):
    def do(r):
        before(r)
        r.p.send_signal(sig)
        if then:
            then(r)
    return do


def kill_group_after(s, sig=signal.SIGKILL):
    def then(r):
        time.sleep(s)
        r.note.append("still there" if r.p.poll() is None else "gone")
        for pid in r.pids():
            os.killpg(pid, sig)
    return then


QUEUED = {"lease_id": "l_1", "status": "queued", "claim_required": True, "position": 2}
WAIT = {"status": "queued", "reason": "waiting"}
YES = {"status": "granted", "claimed": True}
READY = "touch $D/ready; "
NAPS = [os.path.join(TMP, "nap"), "$D/ready"]


def queue(*claims, **more):
    return dict({"POST /leases": [QUEUED], "POST /leases/*/claim": list(claims)}, **more)


# --- the command and what it sees
sc("success", "echo out; echo err >&2")
sc("sees", ["$SEES", "a b", "", "ü\"'\\", "--label", "x"], stdin=b"some input", env={"READ_STDIN": "1", "ODD": "a=b\nc", "E": ""})
sc("sees, given session", ["$SEES"], env={"MLP_SESSION_ID": "s_given"})
sc("sees, session option", ["$SEES"], opts=["--session", "s_opt", "--tab", "t_1", "--label", "Check the runner", "--why", "Compare the two."])
sc("sees, nohup and a blocked signal", ["$SEES"], pre=lambda: (signal.signal(signal.SIGHUP, signal.SIG_IGN), signal.signal(signal.SIGINT, signal.SIG_IGN),
                                                              signal.signal(signal.SIGQUIT, signal.SIG_IGN), signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1, signal.SIGTERM])))
_r, _w = os.pipe()
sc("sees, more open files", ["$SEES"], fds=(_r, _w))
sc("sees, stdin closed", ["$SEES"], pre=lambda: os.close(0))
sc("sees, PATH search", ["sees", "x"], env={"PATH": "/nonexistent:" + TMP + ":/bin:/usr/bin"})
sc("sees, no PATH", ["ls", "/"], env={"PATH": None})
sc("environment names of the helper", ["$SEES"], env={"MallocMaxMagazines": "3"})
sc("big output", "head -c 3000000 /dev/zero | tr '\\0' x")
sc("long command line", ["$SEES", "y" * 90000])
sc("many arguments", ["$SEES"] + ["n%d" % i for i in range(5000)])
sc("label", "exit 0", opts=["--label", "Größe \"quoted\" 'x' \\ 日本 🙂 check", "--why", "Größe & <xml> \"why\"\ttab", "--cpu", "1.5", "--ram", "0.25", "--gpu", "--priority", "1"])
sc("secret in the label", "exit 0", opts=["--label", "Upload with token=abcdef123456 now", "--why", "Check /" "Users/me/x and hf_abcdefghijklmnop12."])
sc("no label", "exit 0", opts=[])
sc("agent without purpose", "exit 0", opts=["--label", "x"], env={"CLAUDECODE": "1"})
sc("no command", [], opts=["--label", "Check the runner"])
sc("localhost", ["$SEES"], host="localhost")
sc("a proxy, but not for this", "exit 0", env={"http_proxy": "http://127.0.0.1:9", "NO_PROXY": "example.com, 127.0.0.1"})
sc("a proxy", "exit 0", env={"HTTP_PROXY": "http://127.0.0.1:9", "no_proxy": None, "NO_PROXY": None})
sc("helper missing", ["$SEES"], env={"MLP_RUN_HELPER": "/nonexistent/mlp-run"})
sc("helper not executable", ["$SEES"], env={"MLP_RUN_HELPER": "/etc/hosts"})
sc("helper killed at its start", ["$SEES"], env={"MLP_RUN_HELPER": os.path.join(TMP, "killed")})
sc("helper of another version", ["$SEES"], env={"MLP_RUN_HELPER": "/usr/bin/false"})
# --- how it ends
for n in (1, 7, 126, 127, 130, 143, 255):
    sc("exit %d" % n, "exit %d" % n)
for s in ("KILL", "TERM", "INT", "HUP", "SEGV", "USR1"):
    sc("dies of " + s, "kill -%s $$" % s)
for s in ("TERM", "INT", "HUP"):
    n = getattr(signal, "SIG" + s)
    sc("forward " + s, NAPS, do=sends(n))
    sc("forward %s, handled" % s, NAPS + [str(n), "0"], do=sends(n))
    sc("forward %s, exits 128+n" % s, NAPS + [str(n), str(128 + n)], do=sends(n))
    sc("forward %s, ignored" % s, NAPS + [str(n), "-1"], do=sends(n, then=kill_group_after(0.7)))
    sc("queued, then " + s, NAPS, script=queue(WAIT), do=sends(n, lambda r: (r.asked("/claim"), time.sleep(0.3))))
    sc("%s during a slow claim that is granted" % s, "echo must not run", script=queue(("slow", 0.8, YES)),
       do=sends(n, lambda r: (r.asked("/claim"), time.sleep(0.2))))
    sc("%s during a slow registration" % s, NAPS, do=sends(n, lambda r: (r.file(), time.sleep(0.1))), script={"POST /jobs/*/progress": [("slow", 0.8, {})]})
    sc("%s during a slow exit report" % s, "exit 3", do=sends(n, lambda r: (r.asked("/state"), time.sleep(0.2))), script={"POST /jobs/*/state": [("slow", 0.8, {})]})
    sc("%s during the release" % s, "exit 3", do=sends(n, lambda r: (r.asked("DELETE /leases"), time.sleep(0.2))), script={"DELETE /leases/*": [("slow", 0.8, {})]},
       only_exit=s == "INT")        # (the Python one prints a traceback as well)
sc("in a terminal", "test -t 0 && test -t 1 && test -t 2 && echo yes; read x; echo $x; exit 3", terminal=1, do=lambda r: os.write(r.keys, b"typed\n"))
sc("ctrl-c in a terminal", NAPS, terminal=1, pre=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0), do=lambda r: (r.file(), r.asked("/progress"), os.write(r.keys, b"\x03")))
sc("ctrl-c in a terminal while queued", NAPS, terminal=1, pre=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0), script=queue(WAIT),
   do=lambda r: (r.asked("/claim"), time.sleep(0.3), os.write(r.keys, b"\x03")))
sc("two signals", NAPS + ["2", "999"], do=lambda r: (r.file(), r.p.send_signal(2), time.sleep(0.4), r.p.send_signal(15)))
sc("frozen group is woken to die", NAPS, do=lambda r: (r.file(), r.asked("/progress"), [os.killpg(p, signal.SIGSTOP) for p in r.pids()], time.sleep(0.2), r.p.send_signal(15)))
sc("mlp run itself stopped and continued", READY + "sleep 0.5; exit 4", do=lambda r: (r.file(), r.p.send_signal(signal.SIGSTOP), time.sleep(1), r.p.send_signal(signal.SIGCONT)))
sc("grandchild stays", "sleep 30 >/dev/null 2>&1 & exit 5", )
sc("grandchild ends in time", "sleep 0.1 & exit 5")
sc("grandchild in another session", "/usr/bin/python3 -c 'import os,time; os.setsid(); time.sleep(2)' >/dev/null 2>&1 & sleep 0.5; exit 0")
# --- it does not start
sc("not found", ["/nonexistent/program"])
sc("not found in PATH", ["no-such-program-xyz"])
sc("not executable", [os.path.join(TMP, "plain")])
sc("not executable in PATH, there later", ["plain"], env={"PATH": TMP + ":" + os.path.join(TMP, "bin") + ":/bin"})
sc("not executable in PATH", ["plain"], env={"PATH": "/bin:" + TMP + ":/usr/bin"})
sc("a directory", [TMP])
sc("under a file", [os.path.join(TMP, "plain", "x")])
sc("no shebang", [os.path.join(TMP, "noshebang")])
sc("missing interpreter", [os.path.join(TMP, "badinterp")])
sc("empty command", [""])
# --- the lease
sc("queue, then grant", "echo ran", script=queue(WAIT, WAIT, YES))
sc("grant that has to wait again", "echo ran", script={"POST /leases/*/claim": [WAIT, YES]})
sc("refused", "echo ran", script={"POST /leases": [{"status": "refused", "reason": "needs /" "Users/x/y and token=abc"}]})
sc("refused while queued", "echo ran", script=queue({"status": "refused", "reason": "off: \"/" "Users/me/secret dir\" tökén=abcdef password: hunter22"}))
sc("refused without reason", "echo ran", script=queue({"status": "refused"}))
sc("refused, reason null", "echo ran", script=queue({"status": "refused", "reason": None}))
for s in ("released", "cancelled", "expired", "odd"):
    sc("queued lease " + s, "echo ran", script=queue({"status": s}))
sc("claim: null", "echo ran", script=queue(None))
sc("claim: {}", "echo ran", script=queue({}))
sc("claim: empty body", "echo ran", script=queue(""))
sc("claim: not JSON", "echo ran", script=queue("<html>"))
for v in ("true", "True", 1, [True], None):
    sc("claim: claimed is %r, not true" % (v,), "echo ran", script=queue({"status": "granted", "claimed": v}))
sc("claim: said twice, the last counts", "echo ran", script=queue(b'HTTP/1.1 200 OK\r\nContent-Length: 57\r\n\r\n{"status": "granted", "claimed": true, "claimed": "true"}'))
def says(body, head=b"", code=b"200 OK"):
    return b"HTTP/1.1 " + code + b"\r\n" + (head or b"Content-Length: %d" % len(body)) + b"\r\n\r\n" + body


CHUNKS = b"Transfer-Encoding: chunked"
GRANT = json.dumps(YES).encode()
sc("claim: said twice, once with an escape", "echo ran", script=queue(says(b'{"status": "granted", "claimed": true, "cl\\u0061imed": false}')))
sc("claim: names and status with escapes", "echo ran", script=queue(says(b'{"st\\u0061tus": "grant\\u0065d", "\\u0063laimed": true, "\\"claimed": false, "claimed\\u0000": false}')))
sc("claim: a status that only begins well", "echo ran", script=queue(says(b'{"status": "granted\\u0000", "claimed": true}')), only_exit=True)      # (printed as a ?)
sc("claim: a zero byte after it", "echo ran", script=queue(says(GRANT + b"\0")), only_exit=True)
sc("claim: more than its length", "echo ran", script=queue(says(GRANT + b"junk", b"Content-Length: %d" % len(GRANT))))
sc("claim in chunks, without the last one", "echo ran", script=queue(says(b"%x\r\n%s\r\n" % (len(GRANT), GRANT), CHUNKS)))
sc("claim in chunks, one cut short", "echo ran", script=queue(says(b"%x\r\n%s" % (len(GRANT) + 1, GRANT), CHUNKS)))
sc("claim in chunks, none came", "echo ran", script=queue(says(b"", CHUNKS)))
sc("claim in chunks, no number", "echo ran", script=queue(says(b"zz\r\n%s\r\n0\r\n\r\n" % GRANT, CHUNKS)))
for what, size in (("an extension", b"%x;a=b"), ("a space", b"%x "), ("junk", b"%xoops"), ("a second line", b"%x\n")):
    sc("claim in chunks, a size with %s" % what, "echo ran", script=queue(says(size % len(GRANT) + b"\r\n" + GRANT + b"\r\n0\r\n\r\n", CHUNKS)), only_exit=what == "a second line")
sc("claim in chunks, a last size with junk", "echo ran", script=queue(says(b"%x\r\n%s\r\n0oops\r\n\r\n" % (len(GRANT), GRANT), CHUNKS)))
sc("claim in chunks, no blank line at the end", "echo ran", script=queue(says(b"%x\r\n%s\r\n0\r\n" % (len(GRANT), GRANT), CHUNKS)))
sc("claim in chunks, with a trailer", "echo ran", script=queue(says(b"%x\r\n%s\r\n0\r\nX-A: b\r\n\r\n" % (len(GRANT), GRANT), CHUNKS)))
sc("claim in Chunked", "echo ran", script=queue(says(b"%X\r\n%s\r\n0\r\n\r\n" % (len(GRANT), GRANT), b"transfer-encoding:  Chunked")))
sc("claim in something else than chunks", "echo ran", script=queue(says(GRANT, b"Transfer-Encoding: x-chunked")))
sc("claim with a head that has no end", "echo ran", script=queue(b"HTTP/1.1 200 OK\r\n" + b"X-Filler: %s\r\n" % (b"x" * 700) * 400), only_exit=True)      # (280 KB of it; said in other words)
sc("claim with two lengths", "echo ran", script=queue(says(GRANT, b"Content-Length: %d\r\nContent-Length: 5" % len(GRANT))))
sc("claim with a length that is none", "echo ran", script=queue(says(GRANT, b"Content-Length: %dx" % len(GRANT))))
LONG = GRANT[:-1] + b', "x": "' + b"y" * 300000 + b'"}'
sc("claim longer than most", "echo ran", script=queue(says(LONG)))
sc("claim longer than most, in chunks", "echo ran", script=queue(says(b"%x\r\n%s\r\n0\r\n\r\n" % (len(LONG), LONG), CHUNKS)))
for path, what in (("POST /jobs/*/progress", "registration"), ("POST /jobs/*/state", "exit report")):
    sc("%s longer than most and cut short, in chunks" % what, "sleep 0.5", script={path: [says(b"%x\r\n%s\r\n" % (len(LONG), LONG), CHUNKS), {}]}, only_exit=what == "registration")
    sc("%s longer than most and no JSON" % what, "sleep 0.5", script={path: [says(b" " * 70000 + b"{"), {}]})
sc("claim 500 cut short, then grant", "echo ran", script=queue(says(b"{", b"Content-Length: 50", b"500 Oops"), says(b"5\r\n{", CHUNKS, b"503 Oops"), YES))
for where in ("sessions", "jobs", "leases"):
    sc("%s: headers of chunks, then nothing" % where, "echo ran", script={"POST /" + where: [says(b"", CHUNKS)]})
sc("claim: nested JSON", "echo ran", script=queue({"a": [1, -2.5e3, {"status": "x", "b": "\u00fc\"\\"}], "status": "granted", "claimed": True, "z": None}))
sc("grant not confirmed", "echo ran", script=queue({"status": "granted"}))
sc("claim 409", "echo ran", script=queue(409))
sc("claim 404 at once", "echo ran", script={"POST /leases/*/claim": [404]})
sc("claim 500, dropped, then grant", "echo ran", script=queue(500, "drop", YES))
sc("claim cut short", "echo ran", script=queue(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\n{\"status\""))
sc("claim that is not HTTP", "echo ran", script=queue(b"hello there\r\n\r\n"))
sc("claim times out once", "echo ran", script=queue(("slow", 6, YES), YES))
sc("claim fails for 30 s", "echo ran", script=queue(503), limit=60)
sc("lease 500", "echo ran", script={"POST /leases": [500]})
sc("lease 400", "echo ran", script={"POST /leases": [400]})
sc("job 400", "echo ran", script={"POST /jobs": [400]})
sc("session dropped", "echo ran", script={"POST /sessions": ["drop"]})
sc("older coordinator, granted", "echo ran", script={"POST /leases": [{"lease_id": "l_1", "status": "granted"}]})
sc("older coordinator, queued", "echo ran", script={"POST /leases": [{"lease_id": "l_1", "status": "queued"}],
                                                   "GET /leases": [[{"id": "l_1", "status": "queued"}], [{"id": "l_1", "status": "granted"}]]})
# --- reports that do not get through
sc("registration 500 twice", "sleep 1.5", script={"POST /jobs/*/progress": [500, 500, {}]})
sc("registration 404", "sleep 0.5", script={"POST /jobs/*/progress": [404]})
sc("registration fails until the end", "sleep 1", script={"POST /jobs/*/progress": ["drop"]})
sc("registration fails for good", "sleep 9", script={"POST /jobs/*/progress": [500]})
sc("registration in chunks, none came", "sleep 1; echo went on >$D/on", script={"POST /jobs/*/progress": [says(b"", CHUNKS)]},
   after=lambda r: (time.sleep(1.5), r.note.append(os.path.exists(os.path.join(r.dir, "on")))))
sc("registration not JSON", "sleep 1", script={"POST /jobs/*/progress": ["nope", {}]})
sc("registration cut short", "sleep 1; echo went on >$D/on", script={"POST /jobs/*/progress": [b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n{"]},
   after=lambda r: (time.sleep(1.5), r.note.append(os.path.exists(os.path.join(r.dir, "on")))))
sc("chunked answers", "exit 0", script=queue(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n12\r\n{\"status\": \"grante\r\n13\r\nd\", \"claimed\":true}\r\n0\r\n\r\n"))
sc("exit report 500 twice", "exit 3", script={"POST /jobs/*/state": [500, 500, {}]})
sc("exit report 404", "exit 3", script={"POST /jobs/*/state": [404]})
sc("exit report never", "exit 3", script={"POST /jobs/*/state": ["drop"]})
sc("release fails", "exit 3", script={"DELETE /leases/*": [500], "DELETE /sessions/*": ["drop"]})
# --- a coordinator that is not there (own ports, one after the other)


def down_for(before, s):
    def do(r):
        before(r)
        r.server.down()
        if s:
            time.sleep(s)
            r.server.up()
    return do


sc("down at the start", "echo ran", server=lambda s: s.down(), after=lambda r: r.server.up())
sc("down while queued", "echo ran", script=queue(WAIT, YES), do=down_for(lambda r: r.asked("/claim"), 3), own=1)
sc("down during the work and the exit report", READY + "sleep 1; exit 6", do=down_for(lambda r: (r.file(), r.asked("/progress")), 1.5), own=1)
sc("down for good after the start", READY + "sleep 0.5; exit 6", do=down_for(lambda r: (r.file(), r.asked("/progress")), 0), after=lambda r: r.server.up(), own=1)
sc("down for good while queued", "echo ran", script=queue(WAIT), do=down_for(lambda r: r.asked("/claim"), 0), after=lambda r: r.server.up(), own=1, limit=60)
# --- heartbeats
sc("heartbeats", "sleep 45", limit=70, beats=2)
sc("heartbeats while queued, server slow", "exit 0", script=dict(queue(*[WAIT] * 21 + [YES]), **{"POST /sessions/*/heartbeat": [("slow", 3, {}), "drop"]}), limit=70, beats=2)


def compare(name, runs):
    bad = []
    res = {v: r.result() for v, r in runs.items()}
    want, want_polls = res["alone"]
    for v in ("new",):
        got, polls = res[v]
        for k in want:
            if want[k] != got[k] and not (SC[name].get("only_exit") and k == "stderr"):
                bad.append("%s: %s\n      alone %s\n      %s %s" % (v, k, json.dumps(want[k], ensure_ascii=False)[:1500], v, json.dumps(got[k], ensure_ascii=False)[:1500]))
        if abs(polls - want_polls) > 1:
            bad.append("%s: %d claims, alone %d" % (v, polls, want_polls))
        if abs(runs[v].took - runs["alone"].took) > 1.2:
            bad.append("%s: took %.1f s, alone %.1f s" % (v, runs[v].took, runs["alone"].took))
        n = SC[name].get("beats")
        if n:
            a, b = runs["alone"].stub.heartbeats, runs[v].stub.heartbeats
            if [x[1] for x in a] != [x[1] for x in b] or len(b) != n:
                bad.append("%s: heartbeats %s, alone %s" % (v, b, a))
            for x, y in zip(a, b):
                if abs((x[0] - runs["alone"].t0) - (y[0] - runs[v].t0)) > 0.7:
                    bad.append("%s: heartbeat after %.1f s, alone %.1f s" % (v, y[0] - runs[v].t0, x[0] - runs["alone"].t0))
    return bad


def signal_storm(n):
    """A SIGTERM at any moment, the exec and the spawn included, must end the job: never lost, nothing left behind."""
    server = Server.shared
    bad = []

    def one(i):
        prefix = "storm%d" % i
        delay = 0.03 + 0.17 * i / n if i % 3 == 0 else random.random() * 0.015     # any time, or around the exec and the spawn
        r = Run(dict(cmd=NAPS, script=queue(YES) if i % 2 else None, limit=8,
                     do=lambda r: (i % 3 and r.asked("POST /leases"), time.sleep(delay), r.p.send_signal(15))), "new", server, prefix)
        what = [w for w, _, _ in r.stub.seen]
        opened, closed = "POST /leases" in what, "DELETE /leases/l_1" in what
        state = [b for w, _, b in r.stub.seen if w.endswith("/state")]
        ok = r.rc == 143 and opened == closed and all(b["end_reason"] == "stopped" for b in state) and len(state) == ("POST /jobs" in what)
        if r.rc == -15 and not opened:
            ok = "POST /sessions" not in what or "DELETE /sessions/s_1" in what     # before the handlers were there, as ever
        stage = "running" if any("progress" in w for w in what) else "claimed" if any("claim" in w for w in what) else "before"
        return stage, None if ok else "SIGTERM after %.0f ms: exit %s, %s, %s" % (delay * 1000, r.rc, what, r.err)
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(one, range(n)))
    bad = [b for _, b in res if b]
    print("signal storm: %d runs, hit %s" % (n, {s: sum(x == s for x, _ in res) for s in ("before", "claimed", "running")}))
    return bad


def looks():
    """What `ps` shows, the same process before and after, the power assertion, and nothing private in sight."""
    bad = []

    def do(r):
        r.asked("/progress")
        time.sleep(0.3)
        line = subprocess.run(["/bin/ps", "-Eww", "-o", "command=", "-p", str(r.p.pid)], capture_output=True, text=True).stdout
        line = line.split(" Malloc")[0].strip()
        want = CLI + " run --cpu 2 --ram 2 --label Check the runner"
        if line != want:
            bad.append("ps shows %r" % line)
        awake = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True).stdout
        if not re.search(r"pid %d\(mlp-run\): .* PreventUserIdleSystemSleep named: \"mlp run" % r.p.pid, awake):
            bad.append("no power assertion")
        kids = subprocess.run(["/usr/bin/pgrep", "-P", str(r.p.pid)], capture_output=True, text=True).stdout.split()
        if len(kids) != 1:
            bad.append("children: %s" % kids)
        m = subprocess.run(["/usr/bin/footprint", str(r.p.pid)], capture_output=True, text=True).stdout
        print(m) if VERBOSE else None
        kb = int(re.search(r"phys_footprint: (\d+) KB", m).group(1))
        print("mlp-run: %d KB footprint while the command runs" % kb)
        if kb > 1000:
            bad.append("%d KB" % kb)
        r.p.send_signal(9)
        r.p.wait()
        time.sleep(0.2)
        if "pid %d(" % r.p.pid in subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True).stdout:
            bad.append("the assertion outlived the process")
    Run(dict(cmd=[SH, "-c", "sleep 3 # token=private"], do=do), "new", Server.shared, "looks")
    return bad


def main():
    if not os.access(HELPER, os.X_OK):
        sys.exit("no %s: run/build.sh" % HELPER)
    for name, source in (("sees", SEES), ("nap", NAP)):
        subprocess.run(["clang", "-w", "-x", "c", "-o", os.path.join(TMP, name), "-"], input=source.encode(), check=True)
    os.mkdir(os.path.join(TMP, "bin"))
    for name, text, mode in (("plain", "x", 0o644), ("noshebang", "echo hi\n", 0o755), ("badinterp", "#!/nonexistent/sh\n", 0o755),
                             ("killed", "#!/bin/sh\nkill -9 $$\n", 0o755), ("bin/plain", "#!/bin/sh\necho the later one\n", 0o755)):
        with open(os.path.join(TMP, name), "w") as f:
            f.write(text)
        os.chmod(f.name, mode)
    Server.shared = Server(SHARED)
    Server.shared.up()
    own = {v: Server(p) for v, p in OWN.items()}
    for s in own.values():
        s.up()
    names = [n for n in SC if not ARGS[1:] or any(a in n for a in ARGS[1:])]
    failed = 0
    with ThreadPoolExecutor(36) as ex:
        def alone():
            done = {}
            for i, n in enumerate(names):
                if not (SC[n].get("own") or SC[n].get("server")):
                    continue
                if SC[n].get("server"):
                    for s in own.values():
                        SC[n]["server"](s)
                with ThreadPoolExecutor(3) as ex3:
                    fs = {v: ex3.submit(Run, SC[n], v, own[v], "o%d%s" % (i, v)) for v in VARIANTS}
                done[n] = fs
            return done
        slow = ex.submit(alone)
        jobs = {n: {v: ex.submit(Run, SC[n], v, Server.shared, "c%d%s" % (i, v)) for v in VARIANTS}
                for i, n in sorted(enumerate(names), key=lambda x: -SC[x[1]].get("limit", 0)) if not (SC[n].get("own") or SC[n].get("server"))}
        jobs.update(slow.result())
        for n in names:
            bad = compare(n, {v: f.result() for v, f in jobs[n].items()})
            failed += bool(bad)
            if bad or VERBOSE:
                print("%s %s" % ("FAIL" if bad else "ok  ", n))
                if VERBOSE:
                    print("      exit %s  %s" % (jobs[n]["new"].result().rc, jobs[n]["new"].result().err.strip().replace("\n", " | ")[:200]))
            for b in bad:
                print("    " + b)
    print("%d of %d scenarios are the same" % (len(names) - failed, len(names)))
    if not ARGS[1:] or "storm" in ARGS[1:]:
        for name, bad in (("looks", looks()), ("signal storm", signal_storm(int(os.environ.get("STORM", 120))))):
            failed += bool(bad)
            print("%s %s" % ("FAIL" if bad else "ok  ", name))
            for b in bad:
                print("    " + b)
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
