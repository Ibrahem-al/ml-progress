"""app.cpp, state.cpp and relay.cpp against the Python original: the same database, the same requests, equal answers.

    python app_check.py <mlpd> <state.db, see sample_db.py> [reads] [static] [feeds] [relay] [idle]      (default: all of them)

Both instances run isolated (own temp MLP_HOME, ports 7840 / 7841, stub relays on 7842 / 7843), with every pid of an
unfinished job removed from the copied database: nothing here can act on a real process. `idle` (75 s) is about the
native side alone: slow ticks, idle exit, clients that stall; it uses the four ports for four native instances.
"""
import gzip
import http.client
import http.server
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
PY = os.path.join(REPO, "venv", "bin", "python")
CC, REF = 7840, 7841
STUB = {CC: 7842, REF: 7843}
TOKEN = "tok-1234567890-secret"
SAMPLE = {"cpu_pct": 12.5, "cores": 12, "ram_total_gb": 48.0, "ram_available_gb": 30.0, "ram_used_pct": 37.5,
          "pressure": "normal", "swap_used_mb": 0.0, "swap_total_mb": 0.0, "gpu_pct": 3}


def serve_reference(tmp):
    """The Python side: tests/diff/pyref.py on a copy of coordinator/ that has its own web/dist, with a test token and http allowed."""
    import inspect
    sys.path.insert(0, os.path.join(tmp, "macos", "native", "tests", "diff"))
    import pyref
    a = pyref.app_mod
    a.keychain_token = lambda: os.environ.get("MLP_TEST_TOKEN")
    exec(compile(inspect.getsource(a.http_json).replace('"https://"', '"http://127.0.0.1"'), "http_json", "exec"), a.__dict__)
    a.core_mod.PORT and pyref.Server(pyref.uvicorn.Config(a.app, host="127.0.0.1", port=REF, log_level="warning", access_log=False, loop="asyncio",
                                                          http="h11", ws="none", lifespan="on", timeout_graceful_shutdown=3)).run()


if len(sys.argv) > 2 and sys.argv[1] == "--reference":
    serve_reference(sys.argv[2])
    sys.exit()

fails = []
checks = 0


def check(ok, what, *more):
    global checks
    checks += 1
    if not ok:
        fails.append(what)
        print("FAIL", what, *[str(m)[:700] for m in more])
    return ok


def call(port, method, path, body=None, headers=None, raw=False):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = dict(headers or {})
    if body is not None and not isinstance(body, (bytes, str)):
        body = json.dumps(body)
    c.request(method, path, body=body.encode() if isinstance(body, str) else body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    if raw:
        return r.status, data, {k.lower(): v for k, v in r.getheaders()}
    try:
        return r.status, json.loads(data)
    except ValueError:
        return r.status, data


LIVE = {"started_at", "pid", "rss_mb", "uptime_s", "ts", "last_heartbeat", "server_time"}


def diff(a, b, at="", out=None):
    """Where two parsed answers differ; times that both set themselves may be 20 s apart."""
    out = [] if out is None else out
    if len(out) > 5:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(a) + [k for k in b if k not in a]:
            if k in LIVE or (at == "" and k == "mac_history"):
                continue
            if k not in a or k not in b:
                out.append("%s.%s only in %s" % (at, k, "cc" if k in a else "py"))
            else:
                diff(a[k], b[k], "%s.%s" % (at, k), out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append("%s: %d / %d items" % (at, len(a), len(b)))
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, "%s[%d]" % (at, i), out)
    elif isinstance(a, float) and isinstance(b, float) and a > 1.6e9 and abs(a - b) < 20:
        pass
    elif at.endswith(".next") and isinstance(a, str) and isinstance(b, str) and a.split(":")[1:] == b.split(":")[1:]:
        diff(float(a.split(":")[0]), float(b.split(":")[0]), at, out)
    elif type(a) is not type(b) or a != b:
        if not (isinstance(a, str) and isinstance(b, str) and "Coordinator started (pid" in a and "Coordinator started (pid" in b):
            out.append("%s: %r / %r" % (at, a, b))
    return out


# ------------------------------------------------------------------ instances
class Pair(object):
    def __init__(self, mlpd, db, settings=None, prepare=None):
        self.tmp = tempfile.mkdtemp(prefix="app_check_")
        self.procs = []
        dist = os.path.join(self.tmp, "web", "dist")
        os.makedirs(os.path.join(dist, "assets"))
        os.makedirs(os.path.join(dist, "sub dir"))
        for name, data in (("index.html", b"<!doctype html><p>\xc3\xa9</p>"), ("assets/app-1a2b.js", b"console.log(1);" * 20),
                           ("assets/big-1a2b.woff2", os.urandom(300000)), ("assets/s.css", b"body{}"), ("favicon.svg", b"<svg/>"),
                           ("sub dir/index.html", b"sub"), ("manifest.webmanifest", b"{}"), ("empty.txt", b""), ("noext", b"x"),
                           ("data.json", b"[1]"), ("a b.txt", b"space")):
            with open(os.path.join(dist, name), "wb") as f:
                f.write(data)
        os.symlink("/etc/hosts", os.path.join(dist, "link.txt"))
        skip = shutil.ignore_patterns("__pycache__")
        shutil.copytree(os.path.join(REPO, "coordinator"), os.path.join(self.tmp, "coordinator"), ignore=skip)
        shutil.copytree(os.path.join(HERE, "diff"), os.path.join(self.tmp, "macos", "native", "tests", "diff"), ignore=skip)
        for port, name in ((CC, "cc"), (REF, "py")):
            home = os.path.join(self.tmp, name)
            os.makedirs(home)
            to = os.path.join(home, "state.db")
            if db:
                src, dst = sqlite3.connect("file:%s?mode=ro" % db, uri=True), sqlite3.connect(to)
                src.backup(dst)
                src.close()
                dst.execute("UPDATE jobs SET pid=NULL, launch_pgid=NULL WHERE state!='finished'")
                for k, v in (settings or {}).items():
                    dst.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v.replace("{stub}", str(STUB[port])) if isinstance(v, str) else v)))
                if prepare:
                    prepare(dst)
                dst.commit()
                dst.close()
            env = dict(os.environ, MLP_TEST="1", MLP_HOME=home, MLP_DB=to, MLP_PORT=str(port), MLP_BASE=self.tmp, MLP_TEST_TOKEN=TOKEN,
                       PYTHONDONTWRITEBYTECODE="1")
            cmd = [os.path.abspath(mlpd)] if port == CC else [PY, os.path.abspath(__file__), "--reference", self.tmp]
            self.procs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=open(os.path.join(home, "log"), "w"),
                                               stdin=subprocess.DEVNULL, cwd=self.tmp))
        for port in (CC, REF):
            for _ in range(150):
                try:
                    call(port, "GET", "/health")
                    break
                except OSError:
                    time.sleep(0.1)
            r = call(port, "POST", "/_test", {"auto": False, "sample": SAMPLE, "tick": 1})
            assert r[0] == 200, r

    def log(self, name):
        with open(os.path.join(self.tmp, name, "log")) as f:
            return f.read()

    def close(self):
        for p in self.procs:
            p.send_signal(signal.SIGTERM)
        for p in self.procs:
            try:
                check(p.wait(8) in (0, -15), "a clean exit", p.args[0], p.returncode)
            except subprocess.TimeoutExpired:
                p.kill()
                check(False, "exits on SIGTERM", p.args[0])
        if not fails:
            shutil.rmtree(self.tmp)
        else:
            print("kept", self.tmp)


def both(method, path, body=None, headers=None, same=True):
    a, b = call(CC, method, path, body, headers), call(REF, method, path, body, headers)
    what = "%s %s" % (method, path[:90])
    if check(a[0] == b[0], what + ": status", a, b) and same and a[0] != 422:
        d = diff(a[1], b[1])
        check(not d, what, "; ".join(d))
    return a, b


# ------------------------------------------------------------------ equal answers
def reads(p):
    db = sqlite3.connect(os.path.join(p.tmp, "cc", "state.db"))
    ids = [r[0] for r in db.execute("SELECT id FROM jobs WHERE id IN (SELECT job_id FROM metrics) ORDER BY rowid DESC LIMIT 3")]
    ids += [r[0] for r in db.execute("SELECT id FROM jobs WHERE state!='finished' ORDER BY rowid DESC LIMIT 5")]
    ids += [r[0] for r in db.execute("SELECT id FROM jobs WHERE resume_cmd IS NOT NULL ORDER BY length(resume_cmd) DESC LIMIT 3")]
    ids += [r[0] for r in db.execute("SELECT job_id FROM events WHERE job_id IS NOT NULL GROUP BY job_id ORDER BY COUNT(*) DESC LIMIT 2")]
    tabs = [r[0] for r in db.execute("SELECT id FROM tabs LIMIT 3")]
    run = db.execute("SELECT run, name FROM metrics GROUP BY 1,2 ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
    q = urlq
    for path in ("/state", "/state?compact=1", "/state?compact=true", "/state?compact=0", "/tabs", "/sessions", "/jobs", "/leases", "/events", "/settings",
                 "/events?limit=1000", "/events?limit=0", "/events?tab_id=" + tabs[0], "/events?limit=-1", "/metrics?limit=100", "/metrics",
                 "/metrics?run=%s&name=%s" % (q(run[0]), q(run[1])), "/metrics?tab_id=" + tabs[0],
                 "/jobs?limit=7", "/jobs?state=finished&limit=200", "/jobs?state=paused", "/jobs?state=finished&before=1797000000.5&limit=3",
                 "/jobs?before=1e9", "/jobs?before=inf", "/jobs?before=nan"):
        t0 = time.time()
        a = call(CC, "GET", path)
        t1 = time.time()
        b = call(REF, "GET", path)
        d = diff(a[1], b[1])
        check(a[0] == b[0] == 200 and not d, "GET " + path, a[0], b[0], "; ".join(d))
        if t1 - t0 > 0.1:
            print("  %s: %.0f ms (Python %.0f ms)" % (path, (t1 - t0) * 1e3, (time.time() - t1) * 1e3))
    for i in ids:
        for path in ("/jobs/%s" % i, "/jobs/%s/details" % i, "/jobs/%s/details?limit=2" % i, "/jobs/%s/control" % i):
            both("GET", path)
        a, _ = both("GET", "/jobs/%s/details?limit=2" % i)
        if a[1].get("next"):
            both("GET", "/jobs/%s/details?limit=5&before=%d" % (i, a[1]["next"]))
    for i in tabs:
        both("GET", "/tabs/" + i)
    # history: every kind of page, and a walk through the cursors
    for path in ("", "?kind=archived", "?kind=finished&outcome=failed", "?outcome=done&limit=100", "?q=voice", "?q=%20%20", "?q=A&kind=archived&limit=3",
                 "?tab_id=" + tabs[0], "?q=" + q("é"), "?limit=1", "?cursor=12.5:j_1", "?cursor=1797876018.6971872:zzz&limit=5"):
        both("GET", "/job-history" + path)
    for kind in ("finished", "archived"):
        cur = ""
        for _ in range(4):
            a, _ = both("GET", "/job-history?kind=%s&limit=40&cursor=%s" % (kind, q(cur)))
            cur = a[1]["next"]
            if not cur:
                break
    # what is refused, and how
    for path in ("/state?compact=maybe", "/state?compact=", "/events?limit=x", "/events?limit=", "/events?limit=1.0", "/events?limit=1.5", "/events?limit=+5",
                 "/events?limit=1_0", "/events?limit=%201%20", "/events?limit=99999999999999999999", "/jobs?limit=0", "/jobs?limit=201", "/jobs?limit=abc", "/jobs?state=nope",
                 "/jobs?state=", "/jobs?before=x", "/jobs?before=", "/jobs?before=0x10", "/jobs/none", "/jobs/none/details", "/jobs/none/details?limit=0", "/jobs/none/details?limit=x",
                 "/jobs/%s/details?before=0" % ids[0], "/jobs/%s/details?before=9223372036854775807" % ids[0], "/jobs/none/control",
                 "/tabs/none", "/sessions/none/inbox", "/sessions/none/inbox?peek=x", "/job-history?kind=x", "/job-history?limit=101", "/job-history?limit=x",
                 "/job-history?outcome=x", "/job-history?outcome=done&kind=archived", "/job-history?cursor=x", "/job-history?cursor=x:y", "/job-history?cursor=1:",
                 "/job-history?cursor=nan:x", "/job-history?q=" + "a" * 201, "/job-history?q=" + q("é" * 200), "/nope", "/jobs/a/b/c", "/pause-all", "/jobs//details",
                 "/events?limit=3&limit=2"):
        both("GET", path)
    for method, path, body in (
            ("POST", "/health", None), ("DELETE", "/state", None), ("PUT", "/jobs", "{}"), ("PATCH", "/settings", "{}"), ("POST", "/nope", "{}"),
            ("POST", "/sessions", "[]"), ("POST", "/sessions", "not json"), ("POST", "/sessions", "\"x\""), ("POST", "/jobs", "[1,2"), ("POST", "/jobs", b"\xff\xfe{}"),
            ("POST", "/sessions", "[" * 64 + "1" + "]" * 64), ("POST", "/sessions", "[" * 65 + "]" * 65), ("POST", "/sessions", "[" * 5000 + "]" * 5000),
            ("POST", "/sessions", '{"a":' * 64 + "1" + "}" * 64), ("POST", "/leases", "{}"), ("POST", "/leases", '{"session_id":"nope"}'),
            ("PUT", "/settings", '{"nope":1}'), ("PUT", "/settings", "[]"), ("PUT", "/settings", '{"max_cpu_cores":"x"}'), ("POST", "/jobs/none/pause", None),
            ("POST", "/jobs/none/resume", None), ("POST", "/jobs/none/cancel", ""), ("POST", "/sessions/none/heartbeat", "{}"), ("DELETE", "/sessions/none", None),
            ("POST", "/sessions/none/priority", "1"), ("DELETE", "/leases/none", None), ("POST", "/leases/none/claim", "{}"), ("DELETE", "/tabs/none", None),
            ("PUT", "/tabs/none/idea", "x"), ("POST", "/jobs/cleanup", "[]"), ("POST", "/jobs/cleanup", "{}"), ("POST", "/jobs/none/restore", None),
            ("POST", "/jobs/%s/state" % ids[0], '"dancing"'), ("POST", "/jobs/%s/progress" % ids[0], "[]"), ("DELETE", "/panels/none", None), ("POST", "/metrics", "{}"),
            ("POST", "/events", "{}"), ("POST", "/publish", None), ("POST", "/sessions", b" " * 10), ("OPTIONS", "/state", None)):
        a, b = both(method, path, body, same=path != "/sessions" or call(CC, method, path, body)[0] != 200)     # (a new session has its own id)
    big = b'{"a":"' + b"x" * (2 << 20) + b'"}'
    both("POST", "/sessions", big)
    both("POST", "/jobs/none/resume", big)          # (does not read its body)
    for h in ({"Host": "evil.example"}, {"Host": "127.0.0.1"}, {"Host": "localhost:%d"}, {"Origin": "http://evil.example"}, {"Origin": "http://localhost:%d"},
              {"Origin": "http://localhost:5173"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-origin"},
              {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
              {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}):
        r = [call(port, "GET", "/settings", headers={k: v % port if "%d" in v else v for k, v in h.items()}, raw=True) for port in (CC, REF)]
        check(r[0][0] == r[1][0] and r[0][1] == r[1][1], "GET /settings with %s" % h, r[0][:2], r[1][:2])
        check(all(x[2].get(k) == v for x in r for k, v in (("x-frame-options", "DENY"), ("content-security-policy", "frame-ancestors 'none'"),
                                                           ("x-content-type-options", "nosniff"))), "security headers with %s" % h, r[0][2])
    r = call(CC, "GET", "/state?compact=1", headers={}, raw=True)
    check(r[2]["content-type"] == "application/json", "content type of /state", r[2])


def urlq(s):
    import urllib.parse
    return urllib.parse.quote(s, safe="")


# ------------------------------------------------------------------ files
def static(p):
    for path in ("/", "/index.html", "/index.html/", "//index.html", "/assets/app-1a2b.js", "/assets/big-1a2b.woff2", "/assets/s.css", "/favicon.svg", "/sub%20dir/",
                 "/sub%20dir", "/sub%20dir/../index.html", "/manifest.webmanifest", "/empty.txt", "/noext", "/data.json", "/a%20b.txt", "/link.txt", "/assets", "/assets/",
                 "/../state.db", "/..%2f..%2fpy/log", "/%2e%2e/%2e%2e/etc/hosts", "/assets/%00", "/nope.js", "/" + "x" * 300):
        for method in ("GET", "HEAD"):
            a, b = call(CC, method, path, raw=True), call(REF, method, path, raw=True)
            what = "%s %s" % (method, path[:40])
            if not check(a[0] == b[0] or (a[0] == 404 and b[0] == 500), what + ": status", a[0], b[0]):
                continue
            if a[0] == 200:
                check(a[1] == b[1], what + ": bytes", len(a[1]), len(b[1]))
                check(a[2].get("content-type") == b[2].get("content-type"), what + ": type", a[2], b[2])
                check("etag" in a[2] and "last-modified" in a[2], what + ": headers", a[2])
            if a[0] == 307:
                check(a[2]["location"].replace(str(CC), str(REF)) == b[2]["location"], what + ": location", a[2], b[2])
    r = call(CC, "GET", "/assets/app-1a2b.js", raw=True)[2]
    check(r["cache-control"] == "public, max-age=31536000, immutable", "hashed files are immutable", r)
    root = call(CC, "GET", "/", raw=True)[2]
    check(root["cache-control"] == "no-cache", "index.html is asked for again", root)
    for h, status in (({"If-None-Match": root["etag"]}, 304), ({"If-None-Match": '"x", W/' + root["etag"]}, 304), ({"If-None-Match": '"x"'}, 200),
                      ({"If-Modified-Since": root["last-modified"]}, 304), ({"If-Modified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"}, 200)):
        r = call(CC, "GET", "/", headers=h, raw=True)
        check(r[0] == status and (status == 200 or (not r[1] and r[2]["etag"] == root["etag"])), "GET / with %s" % h, r)
    js = os.path.join(p.tmp, "web", "dist", "assets", "app-1a2b.js")
    with open(js + ".gz", "wb") as f:
        f.write(gzip.compress(open(js, "rb").read()))
    with open(js + ".br", "wb") as f:
        f.write(b"brotli")
    for enc, want in (("gzip, deflate, br", "br"), ("gzip", "gzip"), ("br;q=0, gzip", "gzip"), ("identity", None), (None, None)):
        r = call(CC, "GET", "/assets/app-1a2b.js", headers={"Accept-Encoding": enc} if enc else {"Accept-Encoding": ""}, raw=True)
        check(r[2].get("content-encoding") == want and r[2].get("vary") == "Accept-Encoding" and r[2]["content-type"].startswith("text/javascript"),
              "precompressed file for %s" % enc, r[2])
        if want == "gzip":
            check(gzip.decompress(r[1]) == open(js, "rb").read(), "the .gz file")
    # A new dashboard is copied over the old one, whose compressed index.html stays behind: everybody gets the new page, whatever the times say
    page = os.path.join(p.tmp, "web", "dist", "index.html")
    before = open(page, "rb").read()
    for end, old in ((".gz", gzip.compress(before)), (".br", b"brotli")):
        with open(page + end, "wb") as f:
            f.write(old)
    new = before.replace(b"</", b"<!-- new --></", 1)
    check(new != before, "the page has something to change", before[:80])
    with open(page, "wb") as f:
        f.write(new)
    os.utime(page, (1, 1))
    for path in ("/", "/index.html"):
        for enc in ("gzip, deflate, br", "gzip", ""):
            r = call(CC, "GET", path, headers={"Accept-Encoding": enc, "If-None-Match": root["etag"]}, raw=True)
            check(r[0] == 200 and r[1] == new and "content-encoding" not in r[2], "a new dashboard over the old one, %s for %r" % (path, enc), r)
    for end in (".gz", ".br"):
        os.remove(page + end)
    with open(page, "wb") as f:
        f.write(before)


# ------------------------------------------------------------------ live feeds
class Feed(threading.Thread):
    def __init__(self, port, path, gate=None):          # with a gate: takes nothing until it is set
        threading.Thread.__init__(self, daemon=True)
        self.c, self.gate = http.client.HTTPConnection("127.0.0.1", port, timeout=60), gate
        if gate:
            self.c.sock = narrow(port)
        self.c.request("GET", path)
        self.r = self.c.getresponse()
        self.state, self.rev, self.events, self.bytes, self.error = None, None, [], 0, None
        self.start()

    def run(self):
        kind = None
        try:
            if self.gate:
                self.gate.wait()
            for line in self.r:
                self.bytes += len(line)
                line = line.rstrip(b"\n")
                if line.startswith(b"event: "):
                    kind = line[7:].decode()
                elif line.startswith(b"data: "):
                    self.apply(kind, json.loads(line[6:]), len(line))
        except Exception as e:
            self.error = repr(e)

    def apply(self, kind, d, size):
        """What a client of ?delta=1 does."""
        if kind == "state":
            self.rev = d.pop("rev", None)
            self.state = d
        elif kind == "patch":
            s = dict(self.state)
            if d["rev"] != self.rev + 1:
                self.error = "rev %s after %s" % (d["rev"], self.rev)
            self.rev = d["rev"]
            s.update(d.get("set") or {})
            if "tabs_ids" in d:
                have = {t["id"]: t for t in s["tabs"]}
                have.update({t["id"]: t for t in d["tabs_set"]})
                s["tabs"] = [have[i] for i in d["tabs_ids"]]
            if "metrics" in d:
                s["metrics"] = dict(s["metrics"])
                for k, m in d["metrics"].items():
                    s["metrics"].pop(k, None) if m is None else s["metrics"].__setitem__(k, m)
            self.state = s
        elif kind == "sys" and self.state:
            self.state = dict(self.state, **{k: v for k, v in d.items() if k != "ts"})
        elif kind == "menu":
            self.state = d
        self.events.append((time.time(), kind, size, sorted(list(d.get("set") or {}) + [k for k in ("tabs_ids", "metrics") if k in d]) if kind == "patch" else None))


def feeds(p):
    feed, menu, late = Feed(CC, "/stream?compact=1&delta=1"), Feed(CC, "/stream?view=menu"), None
    time.sleep(0.5)
    same_state(feed, "delta feed: first state")
    check(menu.state and set(menu.state) >= {"jobs", "queued", "paused", "guard", "cpu_pct", "ram_free_gb"} and len(menu.state["jobs"]) <= 12, "menu feed", menu.state)
    # (the list ends at 12: how many run, need the user and are left out is told apart; and when each job last made progress)
    check({"running", "needs_relaunch", "more"} <= set(menu.state) and all("last_progress_at" in j for j in menu.state["jobs"]), "menu feed: totals", menu.state)
    n0 = len(feed.events)

    def do(method, path, body=None, expect=None):
        r = call(CC, method, path, body)
        check(r[0] == 200, "%s %s" % (method, path), r)
        t = time.time()
        time.sleep(0.06)
        seen = [e for e in feed.events[n0:] if e[1] == "patch" and e[0] >= t - 0.05]
        same_state(feed, "delta feed after %s %s" % (method, path))
        if expect:
            check(seen and set(expect) <= set(seen[-1][3]) | set(k for e in seen for k in e[3]), "patch after %s %s has %s" % (method, path, expect), seen)
            if seen:
                lat.append(seen[0][0] - t)
        return r[1]

    lat = []
    sid = do("POST", "/sessions", {"name": "feed", "task": "é check", "priority": 1}, ["sessions"])["session_id"]
    tid = do("POST", "/tabs", {"session_id": sid, "title": "Feed tab"}, ["tabs_ids"])["tab_id"]
    jid = do("POST", "/jobs", {"session_id": sid, "tab_id": tid, "backend": "mac", "label": "feed job", "total_steps": 100}, ["jobs", "sessions"])["job_id"]
    lid = do("POST", "/leases", {"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1}, ["leases"])["lease_id"]
    for k in range(1, 6):
        do("POST", "/jobs/%s/progress" % jid, {"step": k * 10, "metrics": [{"name": "loss", "step": k, "value": 1.0 / k}, {"name": "acc", "step": k, "value": k}]}, ["jobs"])
        do("POST", "/metrics", {"session_id": sid, "tab_id": tid, "job_id": jid, "run": "feed run", "step": k, "name": "m", "value": k * 0.5}, ["metrics"])
    do("POST", "/events", {"session_id": sid, "msg": "hello"}, ["events"])
    do("PUT", "/tabs/%s/idea" % tid, {"idea": "an idea", "why": "because"}, ["tabs_ids"])
    do("PUT", "/tabs/%s/plan" % tid, [{"step": "one", "state": "done"}])
    do("POST", "/tabs/%s/recap" % tid, {"msg": "recap"}, ["tabs_ids"])
    do("POST", "/decisions", {"tab_id": tid, "session_id": sid, "what": "this", "why": "that"}, ["tabs_ids"])
    do("POST", "/baselines", {"tab_id": tid, "metric": "acc", "value": 0.9, "title": "base"}, ["tabs_ids", "baselines"])
    do("POST", "/versions", {"artifact": "model", "version": "v1", "session_id": sid}, ["versions"])
    do("POST", "/panels", {"panel_id": "p1", "tab_id": tid, "title": "P", "kind": "table", "spec": {"columns": ["a"], "rows": [[1]]}}, ["panels"])
    do("POST", "/capacity", {"backend": "colab", "session_id": sid, "gpu": "T4"})
    cost = cpu(p.procs[0].pid)
    for k in range(200):
        call(CC, "POST", "/jobs/%s/progress" % jid, {"step": k})
    time.sleep(0.2)
    same_state(feed, "delta feed after a burst")
    print("  200 progress reports with a dashboard open: %.0f ms of CPU" % ((cpu(p.procs[0].pid) - cost) * 1e3))
    late = Feed(CC, "/stream?compact=1&delta=1")
    time.sleep(0.4)
    same_state(late, "a second delta client")
    do("PUT", "/settings", {"stall_steps": 400}, ["settings"])
    do("POST", "/sessions/%s/heartbeat" % sid, {}, ["sessions"])
    call(CC, "POST", "/_test", {"sample": dict(SAMPLE, cpu_pct=50.0), "tick": 1})
    time.sleep(0.1)
    same_state(feed, "delta feed after a sample")
    do("POST", "/_test", {"clock_add": 130, "tick": 6})
    call(CC, "DELETE", "/leases/%s" % lid)
    plain, full = Feed(CC, "/stream?compact=1"), Feed(CC, "/stream")
    time.sleep(1.5)
    same_state(plain, "compact feed: first state")
    check(not diff(full.state, call(CC, "GET", "/state")[1]), "full feed: first state", diff(full.state, call(CC, "GET", "/state")[1]))
    call(CC, "POST", "/jobs/%s/cancel" % jid)
    call(CC, "DELETE", "/tabs/%s" % tid)
    call(CC, "DELETE", "/sessions/%s" % sid)
    time.sleep(1.5)
    same_state(feed, "the delta client at the end")
    same_state(late, "the second delta client at the end")
    same_state(plain, "compact feed at the end")
    check(not diff(full.state, call(CC, "GET", "/state")[1]), "full feed at the end", diff(full.state, call(CC, "GET", "/state")[1]))
    m = [j for j in menu.state["jobs"] if j["id"] == jid]
    check(menu.error is None and len(menu.events) > 5 and m and m[0]["step"] == 199, "menu feed follows", menu.events[-3:], m, menu.error)
    for f, name in ((feed, "delta"), (plain, "compact"), (full, "full"), (menu, "menu"), (late, "late")):
        check(f.error is None, name + " feed: no error", f.error)
    print("  patches: %d, median latency after the answer %.1f ms, max %.1f ms; bytes delta %d, compact %d, full %d, menu %d" % (
        len(feed.events) - n0, sorted(lat)[len(lat) // 2] * 1e3, max(lat) * 1e3, feed.bytes, plain.bytes, full.bytes, menu.bytes))
    # going to sleep waits for a job with a process until it says that it has saved; everybody else is still answered
    child = subprocess.Popen(["sleep", "60"])
    sid = call(CC, "POST", "/sessions", {"name": "sleepy"})[1]["session_id"]
    jid = call(CC, "POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "sleepy", "pid": child.pid})[1]["job_id"]
    got = []
    th = threading.Thread(target=lambda: got.append((call(CC, "POST", "/system/sleep"), time.time())))
    t0 = time.time()
    th.start()
    time.sleep(1.2)
    st = call(CC, "GET", "/jobs/" + jid)[1]
    check(not got and st["state"] == "pausing" and st["reason"] == "sleep", "sleep waits for the job", got, st)
    check(call(CC, "POST", "/jobs/%s/state" % jid, {"state": "paused"})[0] == 200, "the job confirms")
    th.join(5)
    check(got and got[0][0][1]["jobs"].get(jid) == "paused" and 1.1 < got[0][1] - t0 < 1.8, "sleep is allowed when it has saved", got, t0)
    r = call(CC, "POST", "/system/wake")
    check(r[1]["ok"] and r[1]["resumed"] >= 1 and call(CC, "GET", "/jobs/" + jid)[1]["desired"] == "running", "and resumed on wake", r)
    check(child.poll() is None, "its process was left alone")
    child.kill()
    child.wait()
    # a client that does not read for a while, then does
    s = socket.create_connection(("127.0.0.1", CC))
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.sendall(b"GET /stream HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\nGET /state HTTP/1.1\r\n" % CC)
    t0 = time.time()
    call(CC, "POST", "/events", {"msg": "while a client is stuck"})
    check(time.time() - t0 < 0.1, "a stuck client holds nobody up", time.time() - t0)
    s.close()


def cpu(pid):
    m, s = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip().rsplit(":", 1)
    return int(m.split(":")[-1]) * 60 + float(s)


def same_state(feed, what):
    now = call(CC, "GET", "/state?compact=1")[1]
    d = diff(feed.state, now) if feed.state else ["nothing came"]
    check(not d, what, "; ".join(d), feed.error)


# ------------------------------------------------------------------ the relay
class Stub(http.server.ThreadingHTTPServer):
    """The public site: remembers what it got, answers what the test says."""

    daemon_threads = True

    def __init__(self, port):
        self.got, self.plan, self.lists = [], [], {}
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                b = json.loads(raw)
                stub.got.append((self.path, b, self.headers.get("Authorization"), self.headers.get("Content-Type"), self.headers.get("User-Agent"), len(raw)))
                code, out, head = 200, {"ok": True}, {}
                if stub.plan:
                    code, out, head = stub.plan.pop(0)
                elif self.path == "/api/progress-drain" and "jobs" in b:
                    page = b["jobs"][b["start"]:b["start"] + 2]
                    items = {h: stub.lists.get(h) or [] for h in page}
                    end = b["start"] + 2
                    out = {"items": items, "read": {h: {"n": len(v)} for h, v in items.items()}, "next": end if end < len(b["jobs"]) else None}
                elif self.path == "/api/progress-drain":
                    for h, r in b["ack"].items():
                        stub.lists[h] = (stub.lists.get(h) or [])[r["n"]:]
                data = out if isinstance(out, bytes) else json.dumps(out).encode()
                self.send_response(code)
                for k, v in head.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        http.server.ThreadingHTTPServer.__init__(self, ("127.0.0.1", port), H)
        threading.Thread(target=self.serve_forever, daemon=True).start()


def relay(p):
    stubs = {CC: Stub(STUB[CC]), REF: Stub(STUB[REF])}
    names = {}

    def each(method, path, body=None):
        r = {}
        for port in (CC, REF):
            pa, bo = path, json.dumps(body) if body is not None else None
            for k, v in names.items():
                pa = pa.replace("{%s}" % k, v[port])
                bo = bo.replace("{%s}" % k, v[port]) if bo else bo
            r[port] = call(port, method, pa, bo)
        check(r[CC][0] == r[REF][0], "relay: %s %s" % (method, path), r[CC], r[REF])
        return r

    def sent(what, wait=1.5, ignore=("last_seen",)):
        """What both stubs have got since the last look must be the same."""
        got = {}
        end = time.time() + 12
        while time.time() < end:
            time.sleep(wait)
            if len(stubs[CC].got) >= len(stubs[REF].got) > 0 or not (stubs[CC].got or stubs[REF].got):
                break
        for port in (CC, REF):
            got[port] = []
            for path, b, auth, ctype, agent, _ in stubs[port].got:
                t = json.dumps(b, sort_keys=False)
                for k, v in names.items():
                    t = t.replace(v[port], k)
                    if k + "_hash" in hashes:
                        t = t.replace(hashes[k + "_hash"][port], k + "_hash")
                got[port].append([path, json.loads(t), auth, ctype, agent])
            stubs[port].got = []
        merged = {}
        for port in (CC, REF):              # one push per change or several changes in one: the same docs in the end
            docs, rest = {}, []
            for path, b, *head in got[port]:
                check(head == ["Bearer " + TOKEN, "application/json", "ml-progress-coordinator"], what + ": headers", head)
                if "control" in b:
                    for h, d in b["control"]["jobs"].items():
                        docs[h] = {k: v for k, v in d.items() if k != "updated_at"}
                    if "mac" in b["control"]:
                        docs["mac"] = b["control"]["mac"]["asleep"]
                elif "snapshot" in b:
                    rest.append([path, {k: v for k, v in b["snapshot"].items() if k not in ("generated_at", "rev", "server", "mac")}, b["rev"] == b["snapshot"]["rev"]])
                else:
                    if "ack" in b:          # (which job comes on which page depends on its random token)
                        docs.setdefault("acks", {}).update(b["ack"])
                    else:
                        rest.append([path, dict(b, jobs=sorted(b["jobs"]))])
            merged[port] = [docs, rest]
        d = diff(merged[CC], merged[REF])
        check(not d, what, "; ".join(d))
        return merged[CC], got[CC]

    hashes = {}
    for port in (CC, REF):
        call(port, "POST", "/_test", {"auto": True})
    time.sleep(1)
    sent("relay: at the start", 3)
    r = each("POST", "/sessions", {"name": "relay"})
    names["sid"] = {k: v[1]["session_id"] for k, v in r.items()}
    for n in ("a", "b", "c"):
        r = each("POST", "/jobs", {"session_id": "{sid}", "backend": "colab", "label": "cloud " + n, "total_steps": 50, "needs_mac": n == "a"})
        names["job" + n] = {k: v[1]["job_id"] for k, v in r.items()}
        import hashlib
        hashes["job%s_hash" % n] = {k: hashlib.sha256(v[1]["job_token"].encode()).hexdigest() for k, v in r.items()}
    m, _ = sent("relay: new jobs", 2)
    check(len(m[0]) >= 3, "relay: control docs were pushed", m)
    each("POST", "/jobs/{joba}/pause")
    each("POST", "/jobs/{jobb}/cancel")
    t0 = time.time()
    while not stubs[CC].got and time.time() - t0 < 3:
        time.sleep(0.01)
    check(time.time() - t0 < 0.5, "relay: a pause reaches the relay at once", time.time() - t0)
    sent("relay: pause and cancel")
    # a push that fails is made again
    for s in stubs.values():
        s.plan = [(500, {"error": "x"}, {}), (302, b"", {"Location": "http://127.0.0.1:1/"})]
    each("POST", "/jobs/{joba}/resume")
    time.sleep(12)
    m, got = sent("relay: failed pushes are repeated", 1)
    check(len(got) >= 3, "relay: tried again", got)
    for name in ("cc", "py"):
        t = p.log(name)
        for line in ("relay push failed: HTTP Error 500: Internal Server Error", "relay push failed: HTTP Error 302: Found"):
            check(line in t, "%s log has: %s" % (name, line), t[-800:])
    # drains: progress, metrics, events, a bad item, more than one page, an acknowledgement that gets lost
    now = time.time()
    for port, s in stubs.items():
        s.lists = {hashes["joba_hash"][port]: [{"seq": 1, "kind": "progress", "step": 7, "state": "running", "received_at": now},
                                               {"seq": 2, "kind": "metrics", "metrics": [{"name": "loss", "step": i, "value": i * 0.5} for i in range(300)], "received_at": now},
                                               {"seq": 3, "kind": "event", "msg": "from the cloud", "received_at": now}, "junk",
                                               {"seq": 4, "kind": "metrics", "metrics": [{"name": "loss", "step": 1000, "value": 1}, 5, {"name": {"a": 1}, "value": "x"}], "received_at": now}],
                   hashes["jobb_hash"][port]: [{"seq": 9, "kind": "metrics", "metrics": [{"name": "late", "step": 1, "value": 2}], "received_at": now}],
                   hashes["jobc_hash"][port]: [{"seq": 1, "kind": "progress", "step": 3}]}
    for port in (CC, REF):
        call(port, "POST", "/_test", {"clock_add": 61})
    time.sleep(8)
    sent("relay: a drain with its acknowledgements", 1)
    for port, s in stubs.items():
        left = {h: v for h, v in s.lists.items() if v}
        check(not left, "relay: everything was acknowledged (%d)" % port, left)
    st = {port: call(port, "GET", "/state?compact=1")[1] for port in (CC, REF)}
    for n in ("joba", "jobb", "jobc"):
        a, b = [next((dict(j, id="") for j in st[port]["jobs"] if j["id"] == names[n][port]), None) for port in (CC, REF)]
        d = [x for x in diff(a, b) if "session_id" not in x]
        check(a and not d, "relay: %s after the drain" % n, d, a)
    check(diff(st[CC]["metrics"].get("cloud a|loss", {}).get("points"), st[REF]["metrics"].get("cloud a|loss", {}).get("points")) == [] and
          st[CC]["metrics"]["cloud a|loss"]["last"] == 1, "relay: drained metrics", st[CC]["metrics"].get("cloud a|loss"))
    a, b = [[(e["msg"].split(" (pid")[0], e["private"], e["level"]) for e in st[port]["events"][:25]] for port in (CC, REF)]
    check(sorted(a) == sorted(b), "relay: events", [x for x in a if x not in b], [x for x in b if x not in a])
    # sleep and wake
    for port in (CC, REF):
        stubs[port].got = []
    r = each("POST", "/system/sleep")
    check(r[CC][1] == r[REF][1] and r[CC][1]["ok"], "sleep", r)
    sent("relay: asleep")
    r = each("POST", "/system/wake")
    check(r[CC][1] == r[REF][1], "wake", r)
    sent("relay: awake")
    # publishing
    for port in (CC, REF):
        call(port, "POST", "/_test", {"auto": False})
        stubs[port].got = []
    time.sleep(0.5)

    def publish(what, plan):
        r = {}
        for port in (CC, REF):
            stubs[port].got = []
            stubs[port].plan = list(plan)
            t = time.time()
            r[port] = call(port, "POST", "/publish")
            r[port] = (r[port][0], r[port][1], [g[1]["rev"] for g in stubs[port].got], time.time() - t)
        a, b = r[CC], r[REF]
        check(a[0] == b[0] and set(a[1]) == set(b[1]) and a[1].get("error") == b[1].get("error") and len(a[2]) == len(b[2]), "publish: " + what, a, b)
        return a, b

    a, b = publish("works", [])
    check(a[0] == 200 and a[1]["rev"] == a[2][0] and abs(a[1]["bytes"] - b[1]["bytes"]) < 200, "publish: the snapshot was sent", a, b)
    print("  publish: %.0f KB, %.2f s (Python %.2f s)" % (a[1]["bytes"] / 1024, a[3], b[3]))
    sent("publish: the same snapshot", 0)
    a, _ = publish("409: goes on above the site's revision", [(409, {"rev": 9000000000000}, {})])
    check(a[0] == 200 and a[2][1] == 9000000000001 == a[1]["rev"], "publish: the revision after a 409", a)
    a, _ = publish("409 twice", [(409, {"rev": 9000000000500}, {}), (409, {}, {})])
    check(a[0] == 502 and a[1]["error"] == "HTTP Error 409: Conflict", "publish: a second 409 is an error", a)
    publish("401", [(401, {}, {})])
    publish("413", [(413, {}, {})])
    publish("a redirect is not followed", [(307, b"", {"Location": "http://127.0.0.1:%d/api/snapshot" % STUB[CC]})])
    a, _ = publish("an answer that is no JSON", [(200, b"<html>", {})])
    check(a[0] == 502, "publish: no JSON", a)
    a, b = [call(port, "GET", "/state?compact=1")[1]["server"]["publish"] for port in (CC, REF)]
    d = [x for x in diff(a, b) if "site_url" not in x]
    check(not d, "publish: status in the state", d)
    for s in stubs.values():
        s.shutdown()
        s.server_close()
    a, b = [call(port, "POST", "/publish") for port in (CC, REF)]
    check(a == b, "publish: nobody there", a, b)
    ps = subprocess.run(["ps", "-axww", "-o", "command"], capture_output=True, text=True).stdout
    check(TOKEN not in ps, "the token is in no process's arguments")


def narrow(port):
    """A connection that holds only a few KB for a client that does not read."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    s.settimeout(60)
    s.connect(("127.0.0.1", port))
    return s


def footprint(pid):
    m = re.search(r"Footprint: (\d+) (KB|MB)", subprocess.run(["footprint", str(pid)], capture_output=True, text=True).stdout)
    return int(m.group(1)) * (1024 if m.group(2) == "MB" else 1) if m else 0


def idle(mlpd, db):
    tmp, procs = tempfile.mkdtemp(prefix="app_check_"), {}
    QUIET, EXIT, KEPT = REF, STUB[CC], STUB[REF]         # an empty instance; one that may exit; one that a session keeps

    def start(port, **env):
        home = os.path.join(tmp, str(port))
        os.makedirs(home)
        if port == CC:
            src, dst = sqlite3.connect("file:%s?mode=ro" % db, uri=True), sqlite3.connect(os.path.join(home, "state.db"))
            src.backup(dst)
            src.close()
            dst.execute("UPDATE jobs SET pid=NULL, launch_pgid=NULL WHERE state!='finished'")
            dst.commit()
            dst.close()
        procs[port] = subprocess.Popen([os.path.abspath(mlpd)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(os.path.join(home, "log"), "w"), cwd=tmp,
                                       env=dict(os.environ, MLP_TEST="1", MLP_HOME=home, MLP_PORT=str(port), MLP_BASE=tmp, **env))
        for _ in range(100):
            try:
                return check(call(port, "POST", "/_test", {"sample": SAMPLE})[0] == 200, "start on %d" % port)
            except OSError:
                time.sleep(0.05)

    try:
        start(EXIT, MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="2")
        t_exit = time.time()
        start(KEPT, MLP_IDLE_EXIT="1", MLP_IDLE_EXIT_S="2")
        check(call(KEPT, "POST", "/sessions", {"name": "keeps it"})[0] == 200, "a session")
        start(QUIET)
        start(CC)
        r = call(QUIET, "GET", "/", raw=True)
        check(r[0] == 200 and b"dashboard not built yet" in r[1] and r[2]["content-type"].startswith("text/html"), "no web/dist: the placeholder", r)
        pid = procs[CC].pid
        print("footprint at rest: %d KB" % footprint(pid))
        # two clients of the whole state: one never reads, one takes its time
        total = len(call(CC, "GET", "/state", raw=True)[1])       # (how much it is depends on how old the copy of the database is)
        stuck, slow, slow_got = narrow(CC), narrow(CC), []
        t_stuck = time.time()
        for s in (stuck, slow):
            s.sendall(b"GET /state HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % CC)

        def read_slowly():
            data = bytearray()
            try:
                while not data.endswith(b"0\r\n\r\n"):
                    if len(data) < (time.time() - t_stuck) / 40 * total:
                        part = slow.recv(1 << 16)
                        if not part:
                            break
                        data += part
                    else:
                        time.sleep(0.02)
            except OSError as e:
                slow_got.append(repr(e))
            slow_got.append((bytes(data[-5:]), len(data), time.time() - t_stuck))
        reader = threading.Thread(target=read_slowly, daemon=True)
        reader.start()
        # a dashboard that falls far behind gets a new full state and is right again
        gate = threading.Event()
        behind, live = Feed(CC, "/stream?compact=1&delta=1", gate), Feed(CC, "/stream?compact=1&delta=1")
        sid = call(CC, "POST", "/sessions", {"name": "idle"})[1]["session_id"]
        jid = call(CC, "POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "idle job", "total_steps": 1000})[1]["job_id"]
        worst = 0
        for k in range(150):
            t = time.time()
            call(CC, "POST", "/jobs/%s/progress" % jid, {"step": k})
            worst = max(worst, time.time() - t)
            time.sleep(0.04)
        check(worst < 0.15, "writes go on while clients stall", worst)
        print("footprint with a client far behind, a stuck and a slow one: %d KB; slowest of 150 writes %.1f ms" % (footprint(pid), worst * 1e3))
        time.sleep(0.5)
        gate.set()
        time.sleep(1.5)
        kinds = [e[1] for e in behind.events]
        check(kinds.count("state") >= 2, "far behind: a new full state", len(kinds), kinds.count("state"), live.bytes)
        same_state(behind, "far behind: right again")
        same_state(live, "the other dashboard")
        for run, name, v in (("a|b", "c", 1), ("a", "b|c", 2), ("a|b", "c", 3)):
            call(CC, "POST", "/metrics", [dict(run=run, name=name, step=v, value=v)])
            time.sleep(0.3)
        same_state(live, "two series that have one name in the state")
        waits = []
        for run in ("a-b", "a|b"):                      # a large batch: also with such names nobody else has to wait
            call(CC, "POST", "/metrics", [dict(run=run, name="class_%d" % i, step=1, value=1) for i in range(1500)])
            for _ in range(20):
                t = time.time(); call(CC, "GET", "/health"); waits.append(time.time() - t); time.sleep(0.02)
        check(max(waits) < 0.5, "1500 new series at once hold nobody up", max(waits))
        time.sleep(0.5)
        same_state(live, "1500 series whose name could be two")
        # quiet: the tick is slow by now, and a lease request still sees the memory of this moment
        c0, t0 = cpu(procs[QUIET].pid), time.time()
        time.sleep(12)
        print("quiet instance: %.0f ms CPU in %.0f s" % ((cpu(procs[QUIET].pid) - c0) * 1e3, time.time() - t0))
        c0, t0 = cpu(pid), time.time()
        time.sleep(8)
        print("two dashboards, nothing changing: %.0f ms CPU in %.0f s" % ((cpu(pid) - c0) * 1e3, time.time() - t0))
        s = call(QUIET, "POST", "/sessions", {"name": "q"})[1]["session_id"]
        for free, status in ((30.0, "granted"), (3.0, "queued")):
            call(QUIET, "POST", "/_test", {"sample": dict(SAMPLE, ram_available_gb=free, ram_used_pct=100 - free / 0.48)})
            time.sleep(3)
            r = call(QUIET, "POST", "/leases", {"session_id": s, "backend": "mac", "cpu_cores": 1, "ram_gb": 8})
            check(r[0] == 200 and r[1]["status"] == status, "a lease with %d GB free after a slow tick is %s" % (free, status), r)
            if r[0] == 200:
                call(QUIET, "DELETE", "/leases/" + r[1]["lease_id"])
            time.sleep(0.2)
        # after 30 s without progress the stuck client has lost its stream
        time.sleep(max(0, t_stuck + 42 - time.time()))
        got = b""
        try:
            while True:
                part = stuck.recv(1 << 16)
                if not part:
                    break
                got += part
        except ConnectionError:
            pass
        except OSError as e:
            check(False, "the stuck client was dropped", repr(e))
        check(0 < len(got) < 3 << 20 and not got.endswith(b"0\r\n\r\n"), "the stuck client's answer ends early", len(got))
        reader.join(15)
        check(slow_got and slow_got[-1][0] == b"0\r\n\r\n" and slow_got[-1][2] > 30, "a slow reader gets everything", slow_got)
        print("footprint afterwards: %d KB" % footprint(pid))
        try:
            rc = procs[EXIT].wait(max(1, t_exit + 75 - time.time()))
            check(rc == 0 and time.time() - t_exit > 60, "idle: exits by itself, not before a minute", rc, time.time() - t_exit)
            print("idle exit after %.0f s at the latest" % (time.time() - t_exit))
        except subprocess.TimeoutExpired:
            check(False, "idle: exits by itself")
        check(procs[KEPT].poll() is None, "an active session keeps the process")
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for port, p in procs.items():
            try:
                check(p.wait(8) in (0, -15), "a clean exit", port, p.returncode)
            except subprocess.TimeoutExpired:
                p.kill()
                check(False, "exits on SIGTERM", port)
        if fails:
            print("kept", tmp)
        else:
            shutil.rmtree(tmp)


def main():
    mlpd, db, *what = sys.argv[1:]
    what = what or ["reads", "static", "feeds", "relay", "idle"]
    t0 = time.time()
    if set(what) - {"relay", "idle"}:
        p = Pair(mlpd, db)
        try:
            for f in (reads, static, feeds):
                if f.__name__ in what:
                    t = time.time()
                    f(p)
                    print("%s: %.1f s" % (f.__name__, time.time() - t))
        finally:
            p.close()
    if "relay" in what:
        def prepare(c):                 # few cloud jobs of its own, so that every request can be compared
            c.execute("DELETE FROM jobs WHERE backend IN ('colab','kaggle')")
            for t, n in (("jobs", 150), ("events", 1500), ("metrics", 1500), ("sessions", 150), ("leases", 100)):       # (a snapshot takes the original a minute)
                c.execute("DELETE FROM %s WHERE rowid NOT IN (SELECT rowid FROM %s ORDER BY rowid DESC LIMIT %d)" % (t, t, n))
        p = Pair(mlpd, db, {"public_site_url": "http://127.0.0.1:{stub}"}, prepare)
        try:
            t = time.time()
            relay(p)
            print("relay: %.1f s" % (time.time() - t))
        finally:
            p.close()
    if "idle" in what:
        idle(mlpd, db)
    print("%d checks, %d failed, %.0f s" % (checks, len(fails), time.time() - t0))
    sys.exit(bool(fails))


if __name__ == "__main__":
    main()
