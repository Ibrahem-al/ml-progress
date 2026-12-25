#!/usr/bin/env python3
"""System calls that fail once, or a few times, at a bad moment. Nothing may be stored, reported, stopped or killed because of it,
and nothing may hang. A small library put before the program makes the calls fail; the cases run side by side (ports 7890-7897, 20 s).
usage: fault_check.py <mlpd> <mlp-run> [case ...]"""
import json, os, resource, signal, sqlite3, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
N = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(N, "..", "..", "bin", "mlp")
sys.path.insert(0, N + "/tests")
from mlpd_instance import Mlpd
MLPD, RUN, ONLY = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2]), sys.argv[3:]
# FAULT names the call. on(): is it the turn of this one? `failed <name>` goes to stderr each time, so that a test can see that it happened.
LIB = r"""
#include <errno.h>
#include <fcntl.h>
#include <mach/mach.h>
#include <signal.h>
#include <spawn.h>
#include <stdarg.h>
#include <sqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/event.h>
#include <sys/socket.h>
#include <sys/sysctl.h>
#include <unistd.h>
static int left = -1, stopped;
static const char *f, *file;
static char old_file[1100], new_file[1100], go_file[1100];
static const char *rd(const char *p) { static char b[32]; int fd = open(p, O_RDONLY), n = fd < 0 ? 0 : read(fd, b, 31); b[n > 0 ? n : 0] = 0; close(fd); return b; }
__attribute__((constructor)) static void begin(void) {      // (mlp-run gives up its own part of the environment)
  if ((f = getenv("FAULT"))) f = strdup(f);
  if ((file = getenv("FAULT_FILE"))) file = strdup(file), snprintf(old_file, 1100, "%s.old", file), snprintf(new_file, 1100, "%s.new", file), snprintf(go_file, 1100, "%s.go", file);
}
static int on(const char *name, int times) {
  if (!f || strcmp(f, name) || (file && access(file, F_OK))) return 0;
  if (left < 0) left = times;
  if (!left) return 0;
  left--;
  dprintf(2, "failed %s\n", name);
  return 1;
}
static void wait_here(const char *name) { if (on(name, 1)) for (int i = 0; i < 5000 && access(go_file, F_OK); i++) usleep(1000); }      // until the test has done something meanwhile
static int pipe_fd(unsigned long long fd) { return fcntl((int)fd, F_GETFL) >= 0 && lseek((int)fd, 0, SEEK_CUR) < 0 && errno == ESPIPE; }
static int m_kevent64(int k, const struct kevent64_s *c, int n, struct kevent64_s *e, int m, unsigned how, const struct timespec *t) {
  if (n == 1 && (c->flags & EV_ADD)) {
    int no = (c->filter == EVFILT_READ && on("listener", 1)) || (c->filter == EVFILT_TIMER && stopped && on("timer", 3)) || (c->filter == EVFILT_SIGNAL && on("signals", 1)) ||
             (c->filter == EVFILT_PROC && on("child", 1)) || (c->filter == EVFILT_READ && !c->fflags && !(c->flags & (EV_CLEAR | EV_ENABLE | EV_DISABLE)) && pipe_fd(c->ident) && on("pipes", 1)) ||
             (c->filter == EVFILT_WRITE && (c->fflags & NOTE_LOWAT) && on("writable", 1));
    if (no) { errno = ENOMEM; return -1; }
  }
  return kevent64(k, c, n, e, m, how, t);
}
static int m_kevent(int k, const struct kevent *c, int n, struct kevent *e, int m, const struct timespec *t) {
  if (n == 1 && c->filter == EVFILT_PROC && on("run-child", 1)) { errno = ENOMEM; return -1; }
  if (n == 1 && c->filter == EVFILT_READ && !c->udata && on("run-bell", 2)) { errno = ENOMEM; return -1; }
  return kevent(k, c, n, e, m, t);
}
static int m_fcntl(int fd, int cmd, ...) {
  va_list v; va_start(v, cmd); long x = va_arg(v, long); va_end(v);
  int t; socklen_t n = sizeof t;
  if (cmd == F_SETFL && (x & O_NONBLOCK) && !getsockopt(fd, SOL_SOCKET, SO_TYPE, &t, &n) && (on("run-wait1", 1) || on("run-waits", 1000))) { errno = ENOMEM; return -1; }
  if (cmd == F_GETFD && fd < 3 && on("run-look", 2)) { errno = EINTR; return -1; }
  return fcntl(fd, cmd, x);
}
// `reused-pid`, `reused-group`: once the file is there, the number of the process FAULT_OLD belongs to FAULT_NEW, which others have stopped
static int taken(int p) { return f && !strncmp(f, "reused", 6) && p == atoi(rd(old_file)) && !access(file, F_OK); }
static int m_look(int *m, u_int k, void *b, size_t *n, void *w, size_t l) {
  if (k == 4 && m[0] == CTL_KERN && m[1] == KERN_PROC && on("no-table", 1000000)) { errno = ENOMEM; return -1; }
  if (k != 4 || m[0] != CTL_KERN || m[1] != KERN_PROC || (m[2] != KERN_PROC_PID && m[2] != KERN_PROC_PGRP) || !taken(m[3])) return sysctl(m, k, b, n, w, l);
  int q[4] = {m[0], m[1], m[2], atoi(rd(new_file))}, r = sysctl(q, k, b, n, w, l);
  for (size_t i = 0; !r && i < *n / sizeof(struct kinfo_proc); i++) { struct kinfo_proc *x = (struct kinfo_proc *)b + i; if (x->kp_proc.p_pid == q[3]) x->kp_proc.p_pid = m[3]; x->kp_eproc.e_pgid = m[3]; }
  return r;
}
static int m_kill(int p, int s) { if (taken(p)) { dprintf(2, "signal %d to another program\n", s); p = atoi(rd(new_file)); } return kill(p, s); }
static int m_kqueue(void) { if (on("run-kqueue", 3) || on("run-none", 1000)) { errno = EMFILE; return -1; } return kqueue(); }
static int m_inherit(posix_spawn_file_actions_t *a, int fd) { return on("run-output", 1) ? ENOMEM : posix_spawn_file_actions_addinherit_np(a, fd); }
static int m_dup2(posix_spawn_file_actions_t *a, int x, int y) { return (y == 1 && (on("dup2", 3) || on("names", 1))) || (!y && on("run-refused", 1)) ? ENOMEM : posix_spawn_file_actions_adddup2(a, x, y); }
static int m_killpg(int p, int s) { if (taken(p)) { dprintf(2, "signal %d to another group\n", s); p = atoi(rd(new_file)); } int r = killpg(p, s); if (!r && s == SIGSTOP) stopped = 1; return r; }
static kern_return_t m_vm(host_t h, host_flavor_t what, host_info64_t d, mach_msg_type_number_t *n) { return what == HOST_VM_INFO64 && on("vm", 1000) ? KERN_FAILURE : host_statistics64(h, what, d, n); }
static int m_sysctl(const char *s, void *o, size_t *n, void *w, size_t l) {
  if (!strcmp(s, "vm.swapusage") && on("swap", 1000)) { errno = ENOMEM; return -1; }
  return sysctlbyname(s, o, n, w, l);
}
static int m_exec(sqlite3 *d, const char *s, int (*g)(void *, int, char **, char **), void *a, char **e) {
  if (!strcmp(s, "BEGIN")) wait_here("before-view");
  if (!strcmp(s, "COMMIT") && on("commit", 1)) return SQLITE_NOMEM;
  if (!strcmp(s, "ROLLBACK") && (on("rollback", 100))) return SQLITE_NOMEM;
  if (!strcmp(s, "COMMIT") && f && !strcmp(f, "rollback") && !access(file, F_OK)) return SQLITE_NOMEM;
  return sqlite3_exec(d, s, g, a, e);
}
static int looks;
static int m_step(sqlite3_stmt *s) {
  if (file && !strcmp(sqlite3_sql(s), "PRAGMA data_version") && !access(file, F_OK) && ++looks == 3) wait_here("after-view");      // (before, the view itself, after)
  if (strstr(sqlite3_sql(s), "SELECT step, id FROM metrics")) wait_here("before-points");
  return !strcmp(sqlite3_sql(s), "COMMIT") && on("write-commit", 1) ? SQLITE_FULL : sqlite3_step(s); }
static ssize_t m_read(int fd, void *b, size_t n) { char p[1024]; if (!fcntl(fd, F_GETPATH, p) && strstr(p, "/web/dist/") && on("read", 1)) { errno = EIO; return -1; }
  if (n == 512 && (on("name-eio", 1) || on("name-eintr", 2))) { errno = strcmp(f, "name-eio") ? EINTR : EIO; return -1; }
  return read(fd, b, n); }
#define HOOK(a, b) {(const void *)a, (const void *)b}
__attribute__((used, section("__DATA,__interpose"))) static const struct { const void *a, *b; } hooks[] = {HOOK(m_kevent64, kevent64), HOOK(m_kevent, kevent), HOOK(m_kqueue, kqueue),
  HOOK(m_inherit, posix_spawn_file_actions_addinherit_np), HOOK(m_dup2, posix_spawn_file_actions_adddup2), HOOK(m_killpg, killpg), HOOK(m_kill, kill), HOOK(m_look, sysctl), HOOK(m_fcntl, fcntl), HOOK(m_vm, host_statistics64),
  HOOK(m_sysctl, sysctlbyname), HOOK(m_exec, sqlite3_exec), HOOK(m_step, sqlite3_step), HOOK(m_read, read)};
"""
SAMPLE = dict(cpu_pct=95, cores=10, ram_total_gb=64, ram_available_gb=40, ram_used_pct=37.5, pressure="normal", swap_used_mb=0, swap_total_mb=0, gpu_pct=0)
TOP = tempfile.TemporaryDirectory()
open(TOP.name + "/lib.c", "w").write(LIB)
subprocess.run(["clang", "-Wno-everything", "-dynamiclib", TOP.name + "/lib.c", "-lsqlite3", "-o", TOP.name + "/lib.dylib"], check=True)
open(TOP.name + "/run.sh", "w").write('#!/bin/sh\nexport DYLD_INSERT_LIBRARIES=%s/lib.dylib FAULT="$RUN_FAULT"\nexec %s "$@"\n' % (TOP.name, RUN)); os.chmod(TOP.name + "/run.sh", 0o755)

def server(port, fault, later=False, **env):      # later: only once arm(m) was called
    h = tempfile.mkdtemp(dir=TOP.name)
    if later: env["FAULT_FILE"] = h + "/now"
    return Mlpd(MLPD, port, home=h, keep=True, HOME=h, FAULT=fault, DYLD_INSERT_LIBRARIES=TOP.name + "/lib.dylib", **env)
def arm(m): open(m.home + "/now", "w").close()
def job(m, p):
    s = m.req("POST", "/sessions", {"name": "faults"})[1]["session_id"]
    return m.req("POST", "/jobs", dict(label="sleep", session_id=s, pid=p.pid, self_pid=True, self_pgid=True))[1]["job_id"]
def sleeper(): return subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
def end(p):
    if p.poll() is None: os.killpg(p.pid, signal.SIGCONT); p.terminate()
    p.wait()

def start(port, fault):      # mlpd could not serve, or not be stopped: it ends at once and with an error, so that launchd starts the next one
    m = server(port, fault).start(wait=False)
    try: rc = m.p.wait(5)
    except subprocess.TimeoutExpired: rc = None; m.stop()
    return rc not in (0, None) and "failed " + fault in m.tail(), "ended with %s" % rc
def memory(port, fault):     # no reading of the Mac's memory: nothing is judged, nobody is stopped, the baseline of the swap stays
    p = sleeper()
    with server(port, fault, True) as m:
        try:
            m.req("POST", "/_test", {"auto": False}); m.req("PUT", "/settings", {"ram_headroom_gb": 1}); j = job(m, p); m.req("POST", "/_test", {"tick": 4})
            base = m.req("POST", "/_test", {"tick": 1})[1]["guard"]["swap_baseline_mb"]; arm(m)
            m.req("POST", "/_test", {"tick": 4}); m.req("POST", "/_test", {"clock_add": 180, "tick": 3}); g = m.req("POST", "/_test", {"clock_add": 60, "tick": 3})[1]["guard"]
            want = m.req("GET", "/jobs/" + j)[1]["desired"]; os.remove(m.home + "/now"); again = m.req("POST", "/_test", {"tick": 1})[1]["guard"]["free_gb"]
            return "failed " + fault in m.tail(9999) and want == "running" and p.poll() is None and g["status"] != "tripped" and g["swap_baseline_mb"] == base and again > 0, "job %s, guard %s" % (want, g["status"])
        finally: end(p)
def timer(port, fault):      # the timer that ends a slice cannot be set: the job runs on nevertheless
    p = sleeper()
    with server(port, fault) as m:
        try:
            m.req("POST", "/_test", {"sample": SAMPLE}); job(m, p); m.req("PUT", "/settings", {"cpu_cap_pct": 10, "throttle_agent_children": False})
            t = time.time()
            while "failed timer" not in m.tail() and time.time() < t + 10: time.sleep(0.05)
            t, longest, since = time.time(), 0, None
            while time.time() < t + 5:
                still = "T" in subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(p.pid)], stdout=subprocess.PIPE, universal_newlines=True).stdout
                since = (since or time.time()) if still else None; longest = max(longest, time.time() - since if since else 0); time.sleep(0.05)
            return "failed timer" in m.tail(9999) and longest < 2.2, "stopped for %.1f s at most" % longest
        finally: end(p)
def reader(port, fault):     # the end of a read transaction fails (and with `rollback` every way out of it as well): the next answer is the state of that moment, not of then
    with server(port, fault, True) as m:
        t = "/tabs/" + m.req("POST", "/tabs", {"title": "test"})[1]["tab_id"]; f = lambda v: m.req("PUT", t + "/facts", {"facts": [{"label": "x", "value": v}]})[0]
        f("old"); arm(m); a = m.req("GET", t)[0]; os.remove(m.home + "/now") if fault == "commit" else None; f("new"); d = json.dumps(m.req("GET", t)[1])
        return a == 200 and "failed " + fault in m.tail() and "new" in d and "old" not in d, d[-120:] if "new" not in d else "sees what is stored"
def undone(port, fault):     # the disk is full just when a metric and the warning about it are committed: nothing is stored, nobody was told, and the next one is warned about
    with server(port, fault, True) as m:
        send = lambda: m.req("POST", "/metrics", {"name": "loss", "value": "nan", "step": 1})[0]; c = sqlite3.connect(m.db)
        rows = lambda: [c.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("metrics", "flags", "events WHERE msg LIKE 'Anomaly flag:%'")]
        arm(m); a = send(), rows(); b = send(), rows()
        return a == (500, [0, 0, 0]) and b == (200, [1, 1, 1]) and "failed " + fault in m.tail(), "metrics, flags, warnings: %s, then %s" % (a, b)
def curl(port, fault):       # the pipes of a child process cannot be watched, or not be given to it: a failure that is said at once, not a wait or an empty answer
    class H(BaseHTTPRequestHandler):
        def do_POST(self): self.rfile.read(int(self.headers["Content-Length"])); b = b'{"ok": true, "rev": 1}'; self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def log_message(self, *a): pass
    site = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=site.serve_forever, daemon=True).start()
    try:
        with server(port, fault, True, MLP_TEST_TOKEN="dummyToken123", NO_PROXY="*", no_proxy="*") as m:
            m.stop(); c = sqlite3.connect(m.db); c.execute("INSERT OR REPLACE INTO settings VALUES ('public_site_url', ?)", (json.dumps("http://127.0.0.1:%d" % site.server_port),)); c.commit(); c.close(); m.start()
            first = m.req("POST", "/publish", {}); arm(m); t = time.time(); r = m.req("POST", "/publish", {}); took = time.time() - t; again = m.req("POST", "/publish", {})
            said = r[0] != 200 or not r[1].get("ok") if fault != "child" else r[1].get("ok")
            return first[1].get("ok") and "failed " + fault in m.tail() and bool(said) and took < 5 and bool(again[1].get("ok")), "%s after %.1f s, then %s" % (json.dumps(r[1])[:90], took, json.dumps(again[1])[:40])
    finally: site.shutdown()
def names(port, fault):      # the Mac's name cannot be looked up, and nothing is known from before: nothing goes out, because it could not be blanked out. An interrupted read is no failure
    got, name = [], subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], stdout=subprocess.PIPE, universal_newlines=True).stdout.strip() or "none"
    class H(BaseHTTPRequestHandler):
        def do_POST(self): got.append(self.rfile.read(int(self.headers["Content-Length"]))); b = b'{"ok": true, "rev": 1}'; self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def log_message(self, *a): pass
    site = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=site.serve_forever, daemon=True).start()
    try:
        with server(port, "none") as m: pass
        c = sqlite3.connect(m.db); c.execute("INSERT OR REPLACE INTO settings VALUES ('public_site_url', ?)", (json.dumps("http://127.0.0.1:%d" % site.server_port),)); c.commit(); c.close()
        m.env.update(FAULT=fault, MLP_TEST_TOKEN="dummyToken123", NO_PROXY="*", no_proxy="*"); m.start()
        t = m.req("POST", "/tabs", {"title": "test"})[1]["tab_id"]; m.req("PUT", "/tabs/%s/facts" % t, {"facts": [{"label": "x", "value": "on %s now" % name}]})
        r = m.req("POST", "/publish", {}); sent = len(got); again = m.req("POST", "/publish", {}); m.stop()
        out = b"".join(got).decode(); sound = "failed " + fault in m.tail() and name not in out and "on [" in out and again[1].get("ok")
        return sound and (r[1].get("ok") if fault == "name-eintr" else not (r[0] == 200 and r[1].get("ok")) and not sent and len(got) == 1), "%s, then %s" % (json.dumps(r[1])[:80], json.dumps(again[1])[:12])
    finally: site.shutdown()
def reused(port, fault):     # a job held stopped was killed, and its number belongs to another program by now, which somebody else has stopped: that one is left alone
    with server(port, fault, True) as m:
        m.req("POST", "/_test", {"auto": False}); p, q = sleeper(), sleeper()
        try:
            for n, x in ("old", p), ("new", q): open(m.home + "/now." + n, "w").write(str(x.pid))
            s = m.req("POST", "/sessions", {"name": "faults"})[1]["session_id"]
            j = m.req("POST", "/jobs", dict(label="sleep", session_id=s, pid=p.pid, self_pid=True, self_pgid=fault == "reused-group"))[1]["job_id"]
            m.req("POST", "/jobs/%s/pause" % j); m.req("POST", "/_test", {"clock_add": 95, "tick": 6}); state = lambda x: subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(x.pid)], stdout=subprocess.PIPE, universal_newlines=True).stdout[:1]
            held = state(p) == "T"; m.req("POST", "/jobs/%s/state" % j, {"state": "finished", "exited": True}); held = held and m.req("GET", "/jobs/" + j)[1]["frozen"]
            p.kill(); p.wait(); os.killpg(q.pid, signal.SIGSTOP); time.sleep(0.05); arm(m); m.req("POST", "/_test", {"tick": 6}); left = m.req("GET", "/jobs/" + j)[1]["frozen"]
            return held and not left and state(q) == "T" and "to another" not in m.tail(), "held %s, still marked %s, the other program is %s" % (bool(held), left, "still stopped" if state(q) == "T" else "RUNNING")
        finally: end(p); end(q)
def corrected(port, fault):  # another program corrects a long series just while it is read: the best value and the points are of one moment, and the next answer has the correction
    path = "/state?compact=1" if fault == "before-points" else "/publish/preview"
    with server(port, fault, True) as m:
        m.req("POST", "/_test", {"auto": False}); c = sqlite3.connect(m.db, isolation_level=None, timeout=5)
        c.execute("BEGIN"); c.executemany("INSERT INTO metrics(run,name,step,value,created_at) VALUES ('r','acc',?,?,?)", [(i, i, time.time()) for i in range(1001)]); c.execute("COMMIT")
        def read(): d = m.req("GET", path)[1]["metrics"]["r|acc"]; return d["best"], d["last"], d["points"][-1][1]
        old, new = (1000, 1000, 1000), (999, 0, 0); before = read(), read(); arm(m)
        with ThreadPoolExecutor(1) as ex:
            during = ex.submit(read); t = time.time()
            while "failed " + fault not in m.tail() and time.time() < t + 5: time.sleep(0.01)
            c.execute("UPDATE metrics SET value=0 WHERE step=1000"); open(m.home + "/now.go", "w").close(); during = during.result()
        after = read(), read()
        return "failed " + fault in m.tail() and before == (old, old) and during in (old, new) and after == (new, new), "during %s, after %s" % (during, after)
def blind(port, fault):      # from the moment the server is asked to end nothing can be found out about any process: what it held stopped runs on all the same
    with server(port, fault, True) as m:
        p = subprocess.Popen(["/bin/sh", "-c", "sleep 60 & wait"], start_new_session=True); time.sleep(0.3)
        state = lambda: [x.split()[1][0] for x in subprocess.run(["/bin/ps", "-axo", "pgid=,stat="], stdout=subprocess.PIPE, universal_newlines=True).stdout.splitlines() if x.split()[0] == str(p.pid)]
        try:
            m.req("POST", "/_test", {"auto": False}); s = m.req("POST", "/sessions", {"name": "faults"})[1]["session_id"]
            j = m.req("POST", "/jobs", dict(label="sleep", session_id=s, pid=p.pid, self_pid=True, self_pgid=True))[1]["job_id"]; m.req("POST", "/jobs/%s/pause" % j)
            held = state() == ["T", "T"]; arm(m); m.stop(); t = time.time()
            while "T" in state() and time.time() < t + 6: time.sleep(0.1)
            return held and "T" not in state() and "failed " + fault in m.tail(), "held %s, afterwards %s" % (held, " ".join(state()))
        finally:
            for x in (signal.SIGCONT, signal.SIGKILL): os.killpg(p.pid, x)
            p.wait()
def nonsense(port, fault):   # the relay answers 200 with something that is no list of items: nothing was fetched, so nobody was silent and no buffer is empty
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"])); drain = self.path.endswith("progress-drain"); b = b'{"items": [1, 2], "read": {}}' if drain else b'{"ok": true}'
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); got.append(drain)
        def log_message(self, *a): pass
    got, site = [], HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=site.serve_forever, daemon=True).start()
    try:
        with server(port, "none") as m: pass
        c = sqlite3.connect(m.db); c.execute("INSERT OR REPLACE INTO settings VALUES ('public_site_url', ?)", (json.dumps("http://127.0.0.1:%d" % site.server_port),)); c.commit()
        m.env.update(MLP_TEST_TOKEN="dummyToken123", NO_PROXY="*", no_proxy="*"); m.start()
        s = m.req("POST", "/sessions", {"name": "cloud"})[1]["session_id"]; j, k = [m.req("POST", "/jobs", {"label": x, "session_id": s, "backend": "colab"})[1]["job_id"] for x in ("done", "live")]
        m.req("POST", "/jobs/%s/state" % j, {"state": "finished", "end_reason": "done"})
        for n in 1, 2:
            t = time.time()
            while sum(got) < n and time.time() < t + 15: time.sleep(0.1)
            time.sleep(0.4); m.req("POST", "/_test", {"clock_add": 650} if n == 1 else {"tick": 3})
        kept = c.execute("SELECT final_drain FROM jobs WHERE id=?", (j,)).fetchone()[0]; live = m.req("GET", "/jobs/" + k)[1]; m.stop()
        return sum(got) > 1 and kept == 1 and live["state"] == "running" and not live["presumed_gone"], "asked %d times, buffer still to fetch: %s, live job %s" % (sum(got), bool(kept), live["state"])
    finally: site.shutdown()
def page(port, fault):       # a dashboard file cannot be read, or an answer not be finished: an error or a cut connection, never an empty page that says 200
    with server(port, fault, True) as m:
        d = m.home + "/base/web/dist/assets"; os.makedirs(d); text = "x" * (60000 if fault == "read" else 5000000); open(d + "/a.js", "w").write(text); arm(m)
        try: r = m.req("GET", "/assets/a.js", timeout=5)
        except OSError as e: r = ("cut", str(e))
        except Exception as e: r = ("cut", type(e).__name__)
        t = time.time(); again = [m.req("GET", "/assets/a.js", timeout=5) for _ in range(2)]
        return "failed " + fault in m.tail() and (r[0] != 200 or r[1] == text) and all(a == (200, text) for a in again) and time.time() - t < 3, "%s, then 200" % (r[0],)
def wrapper(port, fault):    # mlp-run: it waits, hears Ctrl-C and ends as always, without using the CPU
    with server(port, "none") as m:
        env = dict(m.env, MLP_URL="http://127.0.0.1:%d" % port, HOME=m.home, MLP_RUN_HELPER=TOP.name + "/run.sh", RUN_FAULT=fault); env.pop("DYLD_INSERT_LIBRARIES")
        go = lambda *c: subprocess.Popen([sys.executable, "-B", CLI, "run", "--cpu", "1", "--ram", "1", "--label", "Faults", "--why", "Checks rare faults.", "--"] + list(c), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        a, b = go("/bin/sh", "-c", "sleep 3; echo done; exit 7"), go("/bin/sleep", "60")
        out, err = a.communicate(timeout=30); cpu = 0
        kid = subprocess.run(["/bin/ps", "-o", "time=", "-p", str(b.pid)], stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        if fault == "run-output": b.wait(30)      # (it cannot start either and ends by itself. A Ctrl-C in its last milliseconds leaves its session to expire, as with the original)
        t = time.time(); b.send_signal(signal.SIGINT); b.communicate(timeout=30); quick = time.time() - t
        left = sqlite3.connect(m.db).execute("SELECT (SELECT COUNT(*) FROM sessions WHERE status='active') + (SELECT COUNT(*) FROM jobs WHERE state!='finished') + (SELECT COUNT(*) FROM leases WHERE status!='released')").fetchone()[0]
        fine = a.returncode == 1 and "failed to start" in err and not out if fault == "run-output" else a.returncode == 7 and out == "done\n"
        return "failed " + fault in err and fine and left == 0 and quick < 5, "status %d, Ctrl-C after %.1f s, left open %d, CPU %s, %s" % (a.returncode, quick, left, kid, err.strip().split("\n")[-1][:80])

def refused(port, fault):    # the helper that words a refusal cannot be given its pipes: the reason is unknown then, but it ends by itself, and with it the job and the session
    with server(port, "none") as m:
        env = dict(m.env, MLP_URL="http://127.0.0.1:%d" % port, HOME=m.home, MLP_RUN_HELPER=TOP.name + "/run.sh", RUN_FAULT=fault); env.pop("DYLD_INSERT_LIBRARIES")
        m.req("PUT", "/settings", {"max_mac_jobs": 1, "max_cpu_cores": 4}); s = m.req("POST", "/sessions", {"name": "holder"})[1]["session_id"]; m.req("POST", "/leases", {"session_id": s, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
        a = subprocess.Popen([sys.executable, "-B", CLI, "run", "--cpu", "2", "--ram", "1", "--label", "Refused", "--why", "Checks rare faults.", "--", "/bin/echo", "ran"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        t = time.time(); waits = "SELECT COUNT(*) FROM leases WHERE status='queued'"; c = sqlite3.connect(m.db)
        while not c.execute(waits).fetchone()[0] and time.time() < t + 10: time.sleep(0.05)
        m.req("PUT", "/settings", {"max_cpu_cores": 1}); t = time.time()
        while a.poll() is None and time.time() < t + 8: time.sleep(0.05)      # (its stdin stays open meanwhile, like a terminal)
        took, rc = time.time() - t, a.poll(); a.kill() if rc is None else None; out, err = a.communicate(); left = c.execute("SELECT COUNT(*) FROM jobs WHERE state!='finished'").fetchone()[0]
        return "failed " + fault in err and rc == 1 and not out and left == 0 and "lease refused: unknown" in err, "status %s after %.1f s, left open %d, %s" % (rc, took, left, err.strip().split("\n")[-1][:80])

def few(port, fault):        # mlp run with room for only so many descriptors, or on a Mac that has none left: it does its work, or says so and ends, or a Ctrl-C ends it. It never waits deaf
    with server(port, "none") as m:
        env = dict(m.env, MLP_URL="http://127.0.0.1:%d" % port, HOME=m.home, MLP_RUN_HELPER=TOP.name + "/run.sh", RUN_FAULT=fault); env.pop("DYLD_INSERT_LIBRARIES")
        go = lambda **k: subprocess.Popen([sys.executable, "-B", CLI, "run", "--cpu", "1", "--ram", "1", "--label", "Few", "--why", "Checks rare faults.", "--", "/bin/echo", "ran"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, **k)
        def end(p, s):
            try: return p.communicate(timeout=s)
            except subprocess.TimeoutExpired: p.kill(); p.communicate(); return None, "it had to be killed"
        left = lambda: sqlite3.connect(m.db).execute("SELECT COUNT(*) FROM jobs WHERE state!='finished'").fetchone()[0]
        if fault != "few":
            p = go(); time.sleep(2); p.send_signal(signal.SIGINT); t = time.time(); out, err = end(p, 6)
            return out == "" and p.returncode == (-2 if fault == "run-none" else 130) and "failed " + fault in err, "status %s, Ctrl-C after %.1f s" % (p.returncode, time.time() - t)
        said = []; fds = [os.open("/dev/null", os.O_RDONLY) for _ in range(60)]
        try:
            for room in range(1, 13):
                top = next(n for n in range(3, 400) if n - 3 - sum(f < n for f in fds) == room)
                p = go(pass_fds=fds, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (top, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))); out, err = end(p, 8)
                said.append("ran" if (p.returncode, out) == (0, "ran\n") else "refused" if p.returncode == 1 and out == "" and "Too many open files" in err else "BAD: %s %r" % (p.returncode, err[-90:]))
        finally: [os.close(f) for f in fds]
        return set(said) <= {"ran", "refused"} and said[-1] == "ran" and not left(), "left open %d; %s" % (left(), ", ".join(said))

CASES = [(start, "listener"), (start, "signals"), (memory, "vm"), (memory, "swap"), (timer, "timer"), (reader, "commit"), (reader, "rollback"), (undone, "write-commit"), (corrected, "before-view"), (corrected, "after-view"), (corrected, "before-points"), (blind, "no-table"), (curl, "pipes"), (curl, "dup2"), (curl, "child"), (names, "names"), (names, "name-eio"), (names, "name-eintr"), (page, "read"),
         (page, "writable"), (wrapper, "run-kqueue"), (wrapper, "run-bell"), (wrapper, "run-child"), (wrapper, "run-output"), (refused, "run-refused"), (few, "few"), (few, "run-none"), (few, "run-waits"), (wrapper, "run-wait1"), (wrapper, "run-look"), (reused, "reused-pid"), (reused, "reused-group"), (nonsense, "items")]
free = list(range(7890, 7898)); lock = threading.Lock()
def one(c):
    with lock: port = free.pop()
    try: ok, what = c[0](port, c[1])
    except Exception as e: ok, what = False, "%s: %s" % (type(e).__name__, e)
    finally:
        with lock: free.append(port)
    return bool(ok), "%s %-10s %s" % ("ok " if ok else "BAD", c[1], what)
with ThreadPoolExecutor(4) as ex: res = list(ex.map(one, [c for c in CASES if not ONLY or c[1] in ONLY]))
for ok, line in res: print(line)
print("%d of %d faults handled" % (sum(o for o, _ in res), len(res)))
sys.exit(0 if all(o for o, _ in res) else 1)
