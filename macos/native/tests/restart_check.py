"""Restarts, takeovers and errors in the background loops: what the differential tests do not look at.

    <venv python> restart_check.py <mlpd> [name ...]

Ports 7871-7874, own temp homes. Only processes started here are ever slowed or signalled."""
import http.server
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "diff"))
import harness  # noqa: E402

harness.PORTS = range(7871, 7875)
MLPD = os.path.abspath(sys.argv[1])
SAMPLE = harness.SAMPLE
bad, tests = [], {}


def test(f):
    tests[f.__name__] = f
    return f


def check(ok, what, *info):
    print("  %s %s%s" % ("ok  " if ok else "FAIL", what, "" if ok else "  " + " ".join(str(i)[:400] for i in info)), flush=True)
    if not ok:
        bad.append(what)
    return ok


class One(harness.Instance):
    """An instance that can be restarted on its database, as either implementation."""

    def __init__(self, kind="cc", port=7871, **env):
        env.setdefault("MLP_BASE", tempfile.mkdtemp(prefix="mlp_restart_base_", dir=harness.TMP))
        self.env_base = env.pop("MLP_BASE")
        super().__init__(kind, port, MLPD, env)

    def up(self, kind=None):
        self.kind = kind or self.kind
        os.environ["MLP_BASE"] = self.env_base
        real = subprocess.Popen

        def popen(cmd, env=None, **kw):
            return real(cmd, env=dict(env, MLP_BASE=self.env_base) if self.kind == "cc" else env, **kw)
        harness.subprocess.Popen = popen
        try:
            self.start()
        finally:
            harness.subprocess.Popen = real
        self.ready()
        return self

    def call(self, method, path, body=None, timeout=30):
        st, _, out = self.request(method, path, json.dumps(body).encode() if body is not None else None, timeout=timeout)
        try:
            out = json.loads(out)
        except ValueError:
            pass
        if st >= 400:
            raise RuntimeError("%s %s: %s %s" % (method, path, st, out))
        return out

    def job(self, jid):
        return self.call("GET", "/jobs/" + jid)

    def sqlite(self, *sql):
        c = sqlite3.connect(self.db_path, isolation_level=None, timeout=5)
        try:
            return [c.execute(s).fetchall() for s in sql]
        finally:
            c.close()

    def log(self):
        with open(self.log_path) as f:
            return f.read()


def until(f, s=10, every=0.05):
    end = time.time() + s
    while time.time() < end:
        r = f()
        if r:
            return r
        time.sleep(every)
    return f()


def pstate(pid):
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


def new_job(i, sid, **kw):
    return i.call("POST", "/jobs", dict({"session_id": sid, "label": "t", "backend": "mac"}, **kw))["job_id"]


@test
def tick_goes_on(tmp):
    """A database read that fails between two parts of the loop must not end the loop (guard, scheduler, stops)."""
    i = One().up()
    tmp(i)
    i.call("POST", "/_test", {"sample": SAMPLE})
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    new_job(i, s)
    i.sqlite("ALTER TABLE jobs RENAME TO jobs_away")
    time.sleep(5)
    i.sqlite("ALTER TABLE jobs_away RENAME TO jobs")
    time.sleep(3)
    a = i.call("GET", "/state?compact=1")["mac"]["ts"]
    time.sleep(5)
    b = i.call("GET", "/state?compact=1")["mac"]["ts"]
    check(b > a, "the loop still takes samples", a, b, i.log()[-300:])


class Site(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port):
        self.got, self.hook, self.items = [], lambda path, b: None, []      # (items: what the next drain finds for its first job)
        site = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                site.got.append((time.time(), self.path, b))
                site.hook(self.path, b)
                items = {b["jobs"][0]: site.items.pop()} if b.get("jobs") and site.items else {}
                out = json.dumps({"items": items, "read": {}, "next": None} if "jobs" in b else {"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass
        super().__init__(("127.0.0.1", port), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


@test
def relay_goes_on(tmp):
    """The database is locked by somebody else for longer than the busy timeout, just when a drain has ended."""
    site = Site(7872)
    i = One(MLP_TEST_TOKEN="test-token").up()
    tmp(i, site)
    i.stop()
    i.sqlite("INSERT OR REPLACE INTO settings(key, value) VALUES('public_site_url', '\"http://127.0.0.1:7872\"')")
    i.up()
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    new_job(i, s, backend="colab", needs_mac=True)
    held = []

    def lock(path, b):
        if "jobs" in b and not held:
            c = sqlite3.connect(i.db_path, isolation_level=None, timeout=5, check_same_thread=False)
            c.execute("BEGIN IMMEDIATE")
            held.append(c)
    site.hook = lock
    i.call("POST", "/_test", {"clock_add": 61})
    check(until(lambda: held, 12), "a drain was asked for")
    time.sleep(7)
    held[0].execute("ROLLBACK")
    held[0].close()
    check(True, "log: " + i.log()[-200:].replace("\n", " | "))
    n = len(site.got)
    i.call("POST", "/_test", {"clock_add": 61}, timeout=30)
    drains = lambda: [g for g in site.got[n:] if "jobs" in g[2]]  # noqa
    check(until(drains, 12), "the relay is drained again after the error", site.got[n:])


@test
def publish_answers(tmp):
    """The database is locked while a publish is under way: the dashboard gets an answer, and the next publish works."""
    site = Site(7872)
    i = One(MLP_TEST_TOKEN="test-token").up()
    tmp(i, site)
    i.stop()
    i.sqlite("INSERT OR REPLACE INTO settings(key, value) VALUES('public_site_url', '\"http://127.0.0.1:7872\"')")
    i.up()
    held = []

    def lock(path, b):
        if "snapshot" in b and not held:
            c = sqlite3.connect(i.db_path, isolation_level=None, timeout=5, check_same_thread=False)
            c.execute("BEGIN IMMEDIATE")
            held.append(c)
            threading.Timer(7, c.execute, ("ROLLBACK",)).start()
    site.hook = lock
    try:
        r = i.request("POST", "/publish", b"{}", timeout=15)
    except OSError as e:
        r = repr(e)
        i.close_conn()
    check(r[0] == 500, "an answer although the result could not be stored", r)
    r = i.request("POST", "/publish", b"{}", timeout=15)
    check(r[0] == 200, "the next one works", r)


def idle_exit(i):
    """What an idle exit leaves behind (main.cpp idle_check), without waiting a minute for it."""
    i.stop()
    i.sqlite("INSERT OR REPLACE INTO kv(key, value) VALUES('idle_exit', '%f')" % time.time())


@test
def swap_after_idle_exit(tmp):
    """Swap that grew while no coordinator ran is nobody's fault here: the first job after it is left alone."""
    p = harness.Spawned("sleep 300")
    i = One().up()
    tmp(i, p)
    i.call("POST", "/_test", {"auto": False, "sample": dict(SAMPLE, swap_used_mb=100.0, swap_total_mb=9000.0), "tick": 2})
    i.sqlite("INSERT OR REPLACE INTO kv(key, value) VALUES('swap_baseline_mb', '100.0')")
    idle_exit(i)
    i.up()
    real = i.call("GET", "/state?compact=1")["mac"]["swap_used_mb"]
    if real < 2000:
        return print("  skip: this Mac has only %.0f MB of swap in use" % real)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(i, s, pid=p.pid, self_pid=True)
    l = i.call("POST", "/leases", {"session_id": s, "job_id": j, "backend": "mac", "cpu_cores": 1, "ram_gb": 0.1})
    time.sleep(7)
    g, r = i.call("GET", "/state?compact=1")["guard"], i.job(j)
    check(g["status"] != "tripped" and r["desired"] == "running", "the new job is not asked to stop", g, r["state"], r["reason"], l)


@test
def first_lease_after_idle_exit(tmp):
    """The guard has its verdict before the request that started the process is answered."""
    i = One().up()
    tmp(i)
    i.call("PUT", "/settings", {"guard_mode": "strict"})
    if i.call("GET", "/state?compact=1")["mac"]["swap_used_mb"] <= 0:
        return print("  skip: no swap in use")
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    until(lambda: i.call("GET", "/state?compact=1")["guard"]["status"] == "tripped", 8)
    ask = {"session_id": s, "backend": "mac", "cpu_cores": 1, "ram_gb": 0.1}
    before = i.call("POST", "/leases", ask)
    i.call("DELETE", "/leases/" + before["lease_id"])
    idle_exit(i)
    i.up()
    after = i.call("POST", "/leases", ask)
    check(before["status"] == after["status"] != "granted", "same answer as without the exit", before, after)


FAKE = """#!/bin/sh
echo "$(date +%s) $*" >> "{log}"
case "$2" in push) sleep 5; echo "$(date +%s) pushed" >> "{log}";; esac
"""


@test
def kaggle_push_and_restart(tmp):
    """A SIGTERM (launchctl kickstart, an update) while `kaggle kernels push` runs: is the notebook pushed twice?"""
    base = tempfile.mkdtemp(prefix="mlp_restart_base_", dir=harness.TMP)
    os.makedirs(base + "/venv/bin")
    os.makedirs(base + "/nb")
    log = base + "/kaggle.log"
    with open(base + "/venv/bin/kaggle", "w") as f:
        f.write(FAKE.format(log=log))
    os.chmod(f.name, 0o755)
    i = One(MLP_BASE=base, MLP_ALLOW_KAGGLE="1").up()
    tmp(i)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(i, s, backend="kaggle", resume_cmd="kaggle kernels push -p %s/nb" % base)
    i.call("POST", "/jobs/%s/state" % j, {"state": "paused", "released": True, "exited": True})
    i.call("POST", "/jobs/%s/resume" % j)
    lines = lambda: open(log).read().splitlines() if os.path.exists(log) else []  # noqa
    check(until(lines, 15), "the push has started", i.job(j))
    t = time.time()
    how = i.stop()
    print("  stopped: %s after %.1f s" % (how, time.time() - t))
    i.up()
    time.sleep(16)
    n = sum("kernels push" in x for x in lines())
    check(n == 1, "pushed once", lines(), i.job(j)["state"])


@test
def killed_mid_slice(tmp):
    """SIGKILL of the coordinator while it holds a job stopped (CPU cap): the job must run on."""
    p = harness.Spawned("python3 -c 'while 1: pass'")
    i = One().up()
    tmp(i, p)
    i.call("POST", "/_test", {"sample": dict(SAMPLE, cpu_pct=95.0)})
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    new_job(i, s, pid=p.pid, self_pid=True)
    i.call("PUT", "/settings", {"cpu_cap_pct": 10})
    seen = until(lambda: pstate(p.pid).startswith("T"), 30, 0.02)
    if not check(seen, "the cap stops the job for a while", i.call("GET", "/state?compact=1")["cpu_cap"]):
        return
    i.proc.kill()
    i.proc.wait()
    i.close_conn()
    check(until(lambda: not pstate(p.pid).startswith("T"), 8), "it goes on after the coordinator was killed", pstate(p.pid))
    time.sleep(3)
    check(not pstate(p.pid).startswith("T"), "and is not stopped again", pstate(p.pid))
    i.up()
    check(until(lambda: pstate(p.pid).startswith("T"), 30, 0.02), "the next one takes the cap up again")
    how = i.stop()
    check(how == "clean" and not pstate(p.pid).startswith("T"), "SIGTERM lets it go", how, pstate(p.pid))


@test
def killed_while_frozen(tmp):
    """A job that is held stopped gets killed: nothing is held any more, so the mark and the watchdog go. (While they stay, the coordinator never rests.)"""
    i = One().up()
    tmp(i)
    i.call("POST", "/_test", {"sample": SAMPLE})
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    dogs = lambda: subprocess.run(["pgrep", "-P", str(i.proc.pid)], capture_output=True, text=True).stdout.split()  # noqa
    for what, told in (("and its wrapper says so", {"state": "finished", "exited": True, "end_reason": "stopped"}), ("and nobody says so", None)):
        p, q = harness.Spawned("sleep 60"), harness.Spawned("sleep 60")
        tmp(p, q)
        j, other = (new_job(i, s, label=x.p.args[2] + str(x.pid), pid=x.pid, self_pid=True, self_pgid=True) for x in (p, q))
        for x in (j, other):
            i.call("POST", "/jobs/%s/pause" % x)
        check(until(lambda: pstate(p.pid).startswith("T") and pstate(q.pid).startswith("T")) and dogs(), "two are held stopped, " + what, pstate(p.pid))
        os.killpg(p.pid, signal.SIGKILL)
        p.p.wait()
        if told:
            i.call("POST", "/jobs/%s/state" % j, told)
        else:
            i.call("POST", "/_test", {"tick": 6})
        check(not i.job(j)["frozen"], "one was killed: it is not held any more", i.job(j)["state"])
        check(i.job(other)["frozen"] and pstate(q.pid).startswith("T") and dogs(), "the other one is", pstate(q.pid))
        i.call("POST", "/jobs/%s/resume" % other)
        check(until(lambda: not pstate(q.pid).startswith("T") and not dogs()), "until it runs on, and then nobody watches", pstate(q.pid), dogs())
        i.call("POST", "/jobs/%s/state" % other, {"state": "finished", "exited": True})
    # the only one, and its report comes from somebody else while it is still there: it stays held, and is let go once it has gone
    p = harness.Spawned("sleep 60")
    tmp(p)
    j = new_job(i, s, label="only", pid=p.pid, self_pid=True, self_pgid=True)
    i.call("POST", "/jobs/%s/pause" % j)
    i.call("POST", "/jobs/%s/state" % j, {"state": "finished"})
    check(i.job(j)["frozen"] and pstate(p.pid).startswith("T") and dogs(), "said to be finished, but still there: held", pstate(p.pid))
    os.killpg(p.pid, signal.SIGKILL)
    p.p.wait()
    i.call("POST", "/_test", {"tick": 6})
    check(not i.job(j)["frozen"] and not dogs(), "it has gone: nothing is held, nobody watches", dogs())
    # the leader of its group is killed, a member lives on: that one stays held, and runs on when the coordinator ends
    p = harness.Spawned("sleep 60 & echo $!; wait")
    tmp(p)
    kid = int(subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()[0])
    j = new_job(i, s, label="two", pid=p.pid, self_pid=True, self_pgid=True)
    i.call("POST", "/jobs/%s/pause" % j)
    os.kill(p.pid, signal.SIGKILL)
    p.p.wait()
    i.call("POST", "/jobs/%s/state" % j, {"state": "finished", "exited": True})
    i.call("POST", "/_test", {"tick": 6})
    check(i.job(j)["frozen"] and pstate(kid).startswith("T"), "the leader was killed: the other one stays held", pstate(kid))
    i.stop()
    check(until(lambda: pstate(kid)[:1] == "S", 5), "and runs on afterwards", pstate(kid))


@test
def kaggle_files(tmp):
    """The notebook's kernel-metadata.json, or our copy of it, is a named pipe or a link: nobody waits for a writer, nothing else is written to. What the tool prints may be no text."""
    base = tempfile.mkdtemp(prefix="mlp_restart_base_", dir=harness.TMP)
    os.makedirs(base + "/venv/bin")
    with open(base + "/venv/bin/kaggle", "w") as f:
        f.write("#!/bin/sh\necho \"$@\" >>%s/calls\ncase \"$*\" in *odd*) printf 'bad \\377 text'; exit 1 ;; esac\n" % base)
    os.chmod(f.name, 0o755)
    i = One(MLP_BASE=base, MLP_ALLOW_KAGGLE="1").up()
    tmp(i)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    meta = '{"id": "me/%s"}'

    def pushed(name, state):
        j = new_job(i, s, backend="kaggle", resume_cmd="kaggle kernels push -p %s/%s" % (base, name))
        i.call("POST", "/jobs/%s/state" % j, {"state": "paused", "released": True, "exited": True})
        t = time.time()
        i.call("POST", "/jobs/%s/resume" % j)
        until(lambda: i.job(j)["relaunches"] or i.job(j)["state"] == "needs_relaunch", 10)
        check(until(lambda: i.job(j)["state"] == state or i.job(j)["state"] == "needs_relaunch", 15) and i.job(j)["state"] == state, name + " -> " + state, i.job(j)["state"])
        i.call("GET", "/health")
        check(time.time() - t < 12, "nobody waited", time.time() - t)

    for name in ("pipe", "copy", "link", "odd"):
        os.makedirs(base + "/" + name)
        path = "%s/%s/kernel-metadata.json" % (base, name)
        if name == "pipe":
            os.mkfifo(path)
        else:
            open(path, "w").write(meta % name)
    os.mkfifo(base + "/copy/kernel-metadata.json.mlp.tmp")
    open(base + "/other", "w").write("not ours")
    os.symlink(base + "/other", base + "/link/kernel-metadata.json.mlp.tmp")
    pushed("pipe", "needs_relaunch")
    pushed("copy", "resuming")
    pushed("link", "resuming")
    pushed("odd", "needs_relaunch")
    for name in ("copy", "link"):
        check(json.load(open("%s/%s/kernel-metadata.json" % (base, name))).get("kernel_sources") == ["me/" + name], "%s: its own output is listed" % name)
    check(open(base + "/other").read() == "not ours", "the file behind the link is as it was")
    # a very large one: what we write must be readable for us the next time, or the file stays as it was
    for name, n, state in (("big", 180000, "resuming"), ("full", 524270, "needs_relaunch")):
        os.makedirs(base + "/" + name)
        path = "%s/%s/kernel-metadata.json" % (base, name)
        text = json.dumps({"id": "me/" + name, "notes": "\u00e9" * n}, ensure_ascii=False)
        open(path, "w").write(text)
        pushed(name, state)
        pushed(name, state)
        now = json.load(open(path))
        check(now["notes"] == "\u00e9" * n and (now.get("kernel_sources") == ["me/big"] if name == "big" else open(path).read() == text), name + ": nothing is lost", os.path.getsize(path), list(now))
    calls = open(base + "/calls").read()
    check("/pipe" not in calls and "/copy" in calls, "only what could be read was pushed", calls)
    odd = i.sqlite("SELECT COUNT(*) FROM events WHERE msg LIKE '%bad ' || char(65533) || ' text%'")
    check(odd[0][0][0] >= 1, "what is no text was put right", odd)


@test
def blobs_among_the_names(tmp):
    """A metric whose run or name is a blob in the database (some script wrote bytes) must not keep the state from being made."""
    i = One().up()
    tmp(i)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    for run, name in (("a", "x"), ("b", "y"), ("c", "")):
        i.call("POST", "/metrics", {"session_id": s, "run": run, "name": name or "z", "step": 1, "value": 2})
    want = sorted(i.call("GET", "/state?compact=1")["metrics"])
    for run, name in (("x'61'", "'x'"), ("'a'", "x'78'"), ("'b'", "x'00'"), ("x'ff'", "x''"), ("'a'", "NULL"), ("NULL", "'x'"), ("'zz'", "x'01'")):
        i.sqlite("INSERT INTO metrics(session_id, run, name, step, value, created_at) VALUES ('%s', %s, %s, 1, 0.5, %f)" % (s, run, name, time.time()))
    i.stop()
    i.up()
    t = time.time()
    got = sorted(i.call("GET", "/state?compact=1", timeout=5)["metrics"])
    check(got == want and len(got) == 3 and time.time() - t < 2, "the state is there, with the others", got)
    i.sqlite("INSERT INTO metrics(session_id, run, name, step, value, created_at) VALUES ('%s', x'62ff', 'x', 1, 0.5, %f)" % (s, time.time()))
    check(sorted(i.call("GET", "/state?compact=1")["metrics"]) == want, "and one that comes later")


@test
def odd_values(tmp):
    """A script wrote something odd into the database: a text among the numbers of a long series, bytes that are no text. Every answer stays what it should be, and valid UTF-8."""
    i = One().up()
    tmp(i)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(i, s, label="j")
    c = sqlite3.connect(i.db_path, isolation_level=None, timeout=5)
    add = lambda step, value: c.execute("INSERT INTO metrics(session_id, job_id, run, name, step, value, created_at) VALUES (?, ?, 'long', 'acc', ?, ?, ?)", (s, j, step, value, time.time())).lastrowid  # noqa
    c.execute("BEGIN")
    for n in range(1200):
        add(n, n / 1200)
    c.execute("COMMIT")
    series = lambda: i.call("GET", "/state?compact=1")["metrics"]["long|acc"]  # noqa
    first = series()
    odd = add(1200, "nan")
    second = series()
    add(1201, 0.5)
    third = series()
    c.execute("DELETE FROM metrics WHERE id=?", (odd,))
    add(1202, 2.0)
    last = series()
    # ...and taken out again without anything new after it: neither an answer nor an open dashboard may go on with what was counted before
    with socket.create_connection(("127.0.0.1", i.port), 20) as page:
        page.sendall(b"GET /stream?compact=1&delta=1 HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % i.port)
        text = b""

        def said(*words, since=0):
            nonlocal text
            end = time.time() + 8
            page.settimeout(3)
            try:
                while not all(w in text[since:] for w in words):
                    if time.time() > end:
                        return False
                    more = page.recv(1 << 20)
                    if not more:
                        return False
                    text += more
            except OSError:
                return False
            return True
        said(b'"long|acc"', b"event: sys")
        odd = add(1203, "zzz")
        shown, at = series()["best"], len(text)
        c.execute("DELETE FROM metrics WHERE id=?", (odd,))
        again = series()["best"]
        i.call("POST", "/events", {"msg": "something happens"})
        check(said(b"event: state", b'"best":2', since=at) and b'"best":"zzz"' not in text[at:], "an open dashboard gets the whole state again", text[at:][-300:])
        check(shown == "zzz" and again == 2.0, "a row that was taken out does not count any more", shown, again)
        at = len(text)
        i.call("POST", "/events", {"msg": "something of our own"})
        check(said(b"something of our own", since=at) and b"event: state" not in text[at:], "after our own writes only what is new", text[at:][:200])
    check(first["best"] == 1199 / 1200 and second["best"] == third["best"] == "nan" and last["best"] == 2.0 and last["last"] == 2.0, "the best value as SQLite sees it", first["best"], second["best"], third["best"], last["best"])
    check(all(x["job_id"] == j for x in (first, second, third, last)), "and whose series it is", [x["job_id"] for x in (first, second, third, last)])
    for n, raw in enumerate((b"\xe0\x80\x80", b"\xed\xa0\x80", b"\xf0\x80\x80\x80", b"\xf4\x90\x80\x80", b"\xc0\xaf", b"\xff", b"\xe2\x82", b"\xf0\x9f\x98\x80 \xe2\x82\xac")):
        c.execute("UPDATE jobs SET label=? WHERE id=?", (b"<" + raw + b">", j))
        i.stop()
        i.up()
        import urllib.request
        for path in ("/state?compact=1", "/jobs", "/jobs/" + j):
            with urllib.request.urlopen("http://127.0.0.1:%d%s" % (i.port, path), timeout=5) as r:
                got = json.loads(r.read().decode("utf-8"))
        want = "<\U0001f600 \u20ac>" if n == 7 else "\ufffd"
        check(want in got["label"] and got["label"][0] == "<" and got["label"][-1] == ">", "bytes %r" % raw, got["label"])


@test
def takeover_from_python(tmp):
    takeover(tmp, "ref", ("cc", "ref", "cc"))


@test
def takeover_from_native(tmp):
    takeover(tmp, "cc", ("ref", "cc", "ref"))


def takeover(tmp, first, then):
    """One database, now one implementation, now the other: a group the coordinator started and two processes that report."""
    own, cold = harness.Spawned("sleep 300"), harness.Spawned("sleep 300")
    i = One(first)
    tmp(i, own, cold)
    pids = []
    try:
        i.up()
        i.call("POST", "/_test", {"sample": SAMPLE})
        s = i.call("POST", "/sessions", {"name": "s", "cwd": i.home})["session_id"]
        a = new_job(i, s, label="own", pid=own.pid, self_pid=True)
        c = new_job(i, s, label="cold", pid=cold.pid, self_pid=True)
        g = new_job(i, s, label="group", resume_cmd="sleep 300 & sleep 300; true", cwd=i.home)
        i.call("POST", "/leases", {"session_id": s, "job_id": g, "backend": "mac", "cpu_cores": 1})
        i.call("POST", "/jobs/%s/state" % g, {"state": "needs_relaunch"})
        i.call("POST", "/jobs/%s/resume" % g)
        row = lambda j: i.sqlite("SELECT state, desired, pid, launch_pgid, relaunches, exited FROM jobs WHERE id='%s'" % j)[0][0]  # noqa
        check(until(lambda: row(g)[3], 20), first + " launched the group", row(g))
        pg = row(g)[3]
        pids.append(pg)
        members = lambda: subprocess.run(["pgrep", "-g", str(pg)], capture_output=True, text=True).stdout.split()  # noqa
        n = 3       # the shell and its two sleeps
        until(lambda: len(members()) == n, 5)
        for kind in then:
            check(i.stop() == "clean", "stopped the " + i.kind)
            i.up(kind)
            i.call("POST", "/_test", {"sample": SAMPLE, "tick": 16})
            time.sleep(4)
            r = [row(x) for x in (a, c, g)]
            check(all(x[0] in ("running", "resuming") and not x[5] for x in r) and r[2][3] == pg and r[2][4] == 1 and len(members()) == n,
                  kind + ": all three are known to run, nothing was launched again", r, members())
        lease = i.sqlite("SELECT status FROM leases WHERE job_id='%s'" % g)[0]
        check(lease.count(("granted",)) == 1, "the lease is still there", lease)
        # the whole adopted group, which is nobody's child any more, gets the stop
        i.call("POST", "/jobs/%s/stop" % g, {})
        check(until(lambda: not members(), 30), "Stop reaches the adopted group", members(), row(g))
        check(until(lambda: row(g)[0] == "paused" and row(g)[5] == 1, 15), "and the job lands in paused", row(g))
        check(own.state()[0] == "runs" and cold.state()[0] == "runs", "nobody else got a signal", own.state(), cold.state())
        # its own process ends while no coordinator is there
        i.stop()
        own.kill()
        i.up(first)
        i.call("POST", "/_test", {"sample": SAMPLE, "tick": 6})
        check(row(a)[0] == "needs_relaunch" and row(c)[0] == "running", "a process that ended meanwhile is noticed, the other one runs", row(a), row(c))
    finally:
        for pg in pids:
            try:
                os.killpg(pg, signal.SIGKILL)
            except OSError:
                pass


@test
def undone_with_the_transaction(tmp):
    """A cloud job reports a metric that is not a number, and the warning cannot be stored: all of it is undone and nobody was told, so the next one is warned about.
    (The same for a commit that fails: fault_check.py)"""
    site = Site(7872)
    i = One(MLP_TEST_TOKEN="test-token").up()
    tmp(i, site)
    i.stop()
    i.sqlite("INSERT OR REPLACE INTO settings(key, value) VALUES('public_site_url', '\"http://127.0.0.1:7872\"')",
             "CREATE TRIGGER x_events BEFORE INSERT ON events WHEN NEW.msg LIKE 'Anomaly flag: loss%' BEGIN SELECT RAISE(ABORT, 'no'); END")
    i.up()
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(i, s, backend="colab")
    site.items.append([{"seq": 1, "kind": "metrics", "received_at": time.time(), "metrics": [{"name": "loss", "value": "nan", "step": 1}]}])
    i.call("POST", "/_test", {"clock_add": 61})
    rows = lambda: [x[0][0] for x in i.sqlite("SELECT COUNT(*) FROM metrics", "SELECT COUNT(*) FROM flags WHERE rule='nan'")]  # noqa
    check(until(lambda: "will be fetched again" in i.log(), 12) and rows() == [0, 0], "the report was undone", rows(), i.log()[-300:])
    i.sqlite("DROP TRIGGER x_events")
    i.call("POST", "/metrics", {"name": "loss", "run": [x["label"] for x in i.call("GET", "/jobs") if x["id"] == j][0], "value": "nan", "step": 2, "job_id": j})
    check(rows() == [1, 1], "the next one is warned about", rows())


@test
def corrected_by_others(tmp):
    """Another program (sqlite3 in a terminal) corrects a row while the server rests. It is seen as if the server had written it: a cloud job that runs after all is asked
    about, and an open dashboard and the menu bar say that it has ended, without anything else happening."""
    site = Site(7872)
    i = One(MLP_TEST_TOKEN="test-token").up()
    tmp(i, site)
    s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(i, s, backend="colab", label="nb")
    i.call("POST", "/jobs/%s/state" % j, {"state": "finished", "exited": True, "end_reason": "done"})
    i.stop()
    i.sqlite("INSERT OR REPLACE INTO settings(key, value) VALUES('public_site_url', '\"http://127.0.0.1:7872\"')", "UPDATE jobs SET final_drain=0")
    i.up()
    time.sleep(6)                                           # (it has found that there is nothing to ask about)
    n = len(site.got)
    i.sqlite("UPDATE jobs SET state='running', desired='running', ended_at=NULL, end_reason=NULL, exited=0")
    i.call("POST", "/_test", {"clock_add": 61})
    check(until(lambda: [g for g in site.got[n:] if "jobs" in g[2]], 14), "the relay is asked about it", site.got[n:])
    # times of an imported run that were an hour wrong: what was too old to look at is new now
    i.sqlite(*["INSERT INTO metrics(run, name, step, value, created_at) VALUES ('import', 'acc', %d, 0.5, %f)" % (step, time.time() - 7200) for step in (0, 600)])
    stalled = lambda: i.call("POST", "/_test", {"tick": 31}) and i.sqlite("SELECT COUNT(*) FROM flags WHERE rule='stalled'")[0][0][0]  # noqa
    before = stalled()
    i.sqlite("UPDATE metrics SET created_at=%f WHERE run='import'" % time.time())
    after = stalled()
    check((before, after) == (0, 1), "a run that does not get better is warned about once its times are right", before, after)
    # rows that came with their own numbers: 0 and less are numbers like any other
    i.sqlite("DELETE FROM metrics", *["INSERT INTO metrics(id, private, run, name, step, value, created_at) VALUES (%d, 1, '%s', 'acc', %d, 0.5, %f)" % (n, run, step, time.time())
                                      for run, first in (("zero", 0), ("less", -(1 << 63))) for n, step in ((first, 0), (first + 1, 600))])
    check(stalled() == 3, "also when its rows count from 0, or from the lowest number there is", i.sqlite("SELECT msg FROM flags WHERE rule='stalled'"))
    for low in (0, -7):
        i.sqlite("DELETE FROM metrics", "INSERT INTO metrics(id, run, name, step, value, created_at) VALUES (%d, 'only', 'acc', 1, 0.5, %f)" % (low, time.time()))
        shown = i.call("GET", "/state?compact=1")["metrics"]
        check(list(shown) == ["only|acc"] and shown["only|acc"]["points"] == [[1, 0.5]], "a table whose only row has the number %d is shown" % low, shown)
    with socket.create_connection(("127.0.0.1", i.port), 20) as page, socket.create_connection(("127.0.0.1", i.port), 20) as menu:
        got = {}
        for c, what in (page, "compact=1&delta=1"), (menu, "view=menu"):
            c.sendall(b"GET /stream?%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % (what.encode(), i.port))
            got[c] = b""

        def said(c, word, s=12):
            c.settimeout(0.5)
            end = time.time() + s
            while word not in got[c] and time.time() < end:
                try:
                    got[c] += c.recv(1 << 20)
                except socket.timeout:
                    pass
            return word in got[c]
        check(said(page, b"event: sys") and said(menu, b'"running":1'), "both show it", got[page][-200:], got[menu][-200:])
        time.sleep(1)
        said(page, b"-", 0.6), said(menu, b"-", 0.6)
        got[page] = got[menu] = b""
        i.sqlite("UPDATE jobs SET state='finished', desired='finished', ended_at=%f" % time.time())
        check(said(page, b"event: state"), "the dashboard is told", got[page][:300])
        check(said(menu, b'"running":0', 4), "the menu bar is told", got[menu][:300])


@test
def highest_ids(tmp):
    """The line between old and new rows, drawn at a first start above rows with the highest numbers an id can have, by either version: the server starts, again as well, and what is old
    stays out of the public snapshot."""
    top = (1 << 63) - 1
    for kind, port in (("cc", 7872), ("ref", 7871)):
        i = One(kind, port).up()
        tmp(i)
        s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
        for n, stored in ((top, None), (top - 1, None), (top - 513, None), (top, str(top + 1)), (top, "9.223372036854775808e+18"), (top, "-9223372036854775808"), (1000, None)):
            if kind == "ref" and (n == top - 513 or stored and stored[0] == "-"):
                continue                    # (Python takes the line for a float, one too low; and it never writes a negative one)
            i.stop()
            i.sqlite("DELETE FROM metrics", "DELETE FROM sqlite_sequence WHERE name='metrics'", "DELETE FROM recaps", "DELETE FROM kv WHERE key IN ('visibility_boundary','legacy_metrics_before','quoted_events_before','legacy_events_before')",
                     *["INSERT INTO metrics(id, session_id, run, name, step, value, created_at) VALUES (%d, '%s', 'old', 'acc', %d, 0.5, %f)" % (x, s, x == n, time.time()) for x in (1, n)])
            if stored:
                i.sqlite("INSERT INTO kv(key, value) VALUES ('legacy_metrics_before', '%s'), ('quoted_events_before', '%s'), ('visibility_boundary', '{\"at\": 5, \"metrics\": %s, \"recaps\": %s}')" % ((stored,) * 4))
            for again in (0, 1):
                i.up()
                shown = [list(i.call("GET", p)["metrics"]) for p in ("/state?compact=1", "/publish/preview")]
                check(shown == [["old|acc"], []], "%s, rows up to %d, line %s, start %d: shown here, not published" % (kind, n, stored or "drawn now", again + 1), shown)
                i.stop()
        if kind == "cc":                    # ...and what comes after the line is published
            i.up()
            i.call("POST", "/metrics", {"session_id": s, "run": "new", "name": "acc", "step": 1, "value": 1})
            check(list(i.call("GET", "/publish/preview")["metrics"]) == ["new|acc"], "a new row is published", "")


@test
def lowest_event(tmp):
    """The first event that names its job has the lowest number an id can have: what comes after it is new, and is published. The line may have been drawn by the Python version."""
    low = -(1 << 63)
    for kind, port in (("cc", 7872), ("ref", 7871)):
        i = One(kind, port).up()
        tmp(i)
        s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
        j = i.call("POST", "/jobs", {"session_id": s, "label": "hidden", "backend": "mac", "private": True})["job_id"]
        for stored in (None, low):
            i.stop()
            i.sqlite("DELETE FROM kv WHERE key IN ('legacy_events_before','legacy_rows_before','quoted_events_before')", "DELETE FROM events",
                     "INSERT INTO events(id, job_id, session_id, msg, created_at) VALUES (%d, '%s', '%s', 'a hidden one', 1000.5)" % (low, j, s))
            if stored:
                i.sqlite("INSERT INTO kv(key, value) VALUES ('legacy_events_before', '%d')" % low)
            i.up()
            i.call("POST", "/events", {"session_id": s, "msg": "a new one"})
            for again in (0, 1):
                shown = [e["msg"] for e in i.call("GET", "/publish/preview")["events"]]
                check("a new one" in shown and "a hidden one" not in shown, "%s, line %s, start %d: the new one is published, the hidden one is not" % (kind, stored or "drawn now", again + 1), shown)
                rows = i.sqlite("SELECT value FROM kv WHERE key='legacy_rows_before'")[0][0][0]
                check(json.loads(rows) == 1000.5, "...and the line as a time is that of the first event", rows)
                i.stop()
                i.up()


@test
def frozen_and_restarted(tmp):
    """A paused group is frozen with SIGSTOP. Whatever ends the coordinator, it must not stay stopped with nobody who knows; and
    both implementations must leave and find the same thing."""
    seen = {}
    for kind, port in (("ref", 7871), ("cc", 7872)):
        i = One(kind, port).up()
        tmp(i)
        out = seen[kind] = []
        i.call("POST", "/_test", {"sample": SAMPLE})
        s = i.call("POST", "/sessions", {"name": "s", "cwd": i.home})["session_id"]
        g = new_job(i, s, label="group", resume_cmd="sleep 300 & sleep 300; true", cwd=i.home)
        i.call("POST", "/jobs/%s/state" % g, {"state": "needs_relaunch"})
        i.call("POST", "/jobs/%s/resume" % g)
        row = lambda: i.sqlite("SELECT state, desired, reason, exited, relaunches, launch_pgid FROM jobs WHERE id='%s'" % g)[0][0]  # noqa
        pg = until(lambda: row()[5], 20)
        states = lambda: sorted(set(x[:1].replace("R", "S").replace("U", "S") for x in subprocess.run(["ps", "-o", "stat=", "-g", str(pg)], capture_output=True, text=True).stdout.split()))  # noqa
        note = lambda what: out.append((what, row()[:5], states()))  # noqa
        try:
            note("launched")
            for end in ("kill", "term"):
                i.call("POST", "/jobs/%s/pause" % g, {})
                until(lambda: states() == ["T"], 5)
                note("paused")
                if end == "kill":
                    i.proc.kill()
                    i.proc.wait()
                    i.close_conn()
                else:
                    i.stop()
                until(lambda: "T" not in states(), 5)
                note("after " + end)
                i.up()
                i.call("POST", "/_test", {"sample": SAMPLE, "clock_add": 100, "tick": 6})
                time.sleep(1)
                note("started again")
                i.call("POST", "/jobs/%s/resume" % g)
                i.call("POST", "/_test", {"tick": 3})
                time.sleep(1)
                note("resumed")
            i.call("POST", "/jobs/%s/pause" % g, {})
            until(lambda: states() == ["T"], 5)
            i.call("POST", "/jobs/%s/stop" % g, {})
            until(lambda: not states(), 20)
            note("stopped while frozen")
        finally:
            try:
                os.killpg(pg, signal.SIGKILL)
            except OSError:
                pass
    for a, b in zip(seen["ref"], seen["cc"]):
        check(a == b, "%s: %s %s" % (a[0], a[1], a[2]), b)
    check(all("T" not in x[2] for x in seen["cc"] if x[0].startswith("after")), "never left stopped")


@test
def slept_and_restarted(tmp):
    """A flaw of the original, kept: a job paused for sleep stays paused when the coordinator was restarted before the wake."""
    seen = {}
    for kind, port in (("ref", 7871), ("cc", 7872)):
        i = One(kind, port).up()
        tmp(i)
        i.call("POST", "/_test", {"sample": SAMPLE})
        s = i.call("POST", "/sessions", {"name": "s"})["session_id"]
        j = new_job(i, s)
        i.call("POST", "/system/sleep", {})
        i.stop()
        i.up()
        i.call("POST", "/_test", {"sample": SAMPLE, "clock_add": 100, "tick": 6})
        a = i.job(j)
        i.call("POST", "/system/wake", {})
        b = i.job(j)
        seen[kind] = [(x["state"], x["desired"], x["reason"]) for x in (a, b)]
    check(seen["ref"] == seen["cc"], "both the same: %s" % seen["ref"], seen["cc"])


@test
def real_idle_exit(tmp):
    """The real thing (75 s): exits when there is nothing to do, not while a job waits for the user."""
    i = One(MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="2").up()
    # (a fan limit was set while the fans were over it, and taken back at once: nothing of that may keep it)
    i.call("PUT", "/settings", {"fan_limit": "quiet"})
    i.call("POST", "/_test", {"fan": {"ts": 0, "fans": [{"rpm": 3000, "min": 1200, "max": 6000}], "thermal": "nominal", "ok": True}, "tick": 1})
    i.call("PUT", "/settings", {"fan_limit": "full"})
    k = One(port=7873, MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="2").up()
    m = One(port=7874, MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="2").up()
    tmp(i, k, m)
    s = m.call("POST", "/sessions", {"name": "s"})["session_id"]
    lease = m.call("POST", "/leases", {"session_id": s, "backend": "mac", "cpu_cores": 1})
    s = k.call("POST", "/sessions", {"name": "s"})["session_id"]
    j = new_job(k, s, label="paused by the user")
    k.call("POST", "/jobs/%s/state" % j, {"state": "paused", "exited": True})
    k.call("DELETE", "/sessions/" + s)
    time.sleep(5)                                           # (it has looked at its leases)
    m.sqlite("UPDATE leases SET status='released', released_at=%f" % time.time(), "UPDATE sessions SET status='ended'")
    for x in (i, k, m):
        x.close_conn()
    check(until(lambda: i.proc.poll() is not None, 80, 0.5) and i.proc.returncode == 0, "idle exit", i.proc.poll())
    check(lease["status"] == "granted" and until(lambda: m.proc.poll() is not None, 20, 0.5) and m.proc.returncode == 0, "...also when another program has ended the last lease", m.proc.poll())
    note = i.sqlite("SELECT value FROM kv WHERE key='idle_exit'")[0]
    check(len(note) == 1 and json.loads(note[0][0])["guard"] in ("ok", "watch"), "says so in the database, and what the guard said", note)
    check(k.proc.poll() is None, "a job that is only paused keeps the other one")


def main():
    names = sys.argv[2:] or list(tests)
    for name in names:
        things = []
        print(name, flush=True)
        try:
            tests[name](lambda *x: things.extend(x))
        except Exception as e:
            check(False, name + " ended early", type(e).__name__, e, next((x.log()[-600:] for x in things if isinstance(x, One)), ""))
        for x in things:
            if isinstance(x, One):
                x.stop()
                x.destroy()
            elif isinstance(x, harness.Spawned):
                x.kill()
            else:
                x.shutdown()
                x.server_close()
    print("%d problem(s)" % len(bad))
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
