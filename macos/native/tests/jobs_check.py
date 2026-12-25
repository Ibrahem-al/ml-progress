"""Core's job code (coordinator/core.py) in Python and in C++ side by side.

    make B=$B && clang++ -std=c++20 -Os -fno-rtti -o $B/jobs_check tests/jobs_check.cpp $(ls $B/*.o | grep -v /main.o) \\
        -Wl,-dead_strip -lsqlite3 -framework IOKit -framework CoreFoundation
    <venv python> tests/jobs_check.py $B [scenario ...] [-v] [--py]

Every scenario runs twice at the same time, once on each implementation, each with its own temp MLP_HOME, database and real
processes (`sleep 317.<tag>`, in their own process groups: nothing else is ever signalled). After every step the answer, the
signal authority kept in memory, the state of the processes and every table are recorded; the two recordings must be equal
once ids, pids, paths and times are normalised. `--py` compares Python with itself (is the test itself deterministic?)."""
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.abspath(os.path.join(HERE, "..", "..", ".."))        # the repo: coordinator/ is the reference
PORT = 7803
SAMPLE = {"cpu_pct": 10.0, "load": [1.0, 1.0, 1.0], "cores": 16, "ram_total_gb": 48.0, "ram_available_gb": 30.0, "ram_used_pct": 40.0,
          "swap_total_mb": 0.0, "swap_used_mb": 0.0, "pressure": "normal", "gpu_pct": 0}


# ------------------------------------------------------------------------------------------------ the Python side
def serve():
    sys.path.insert(0, REF)
    import sqlite3 as sq
    import coordinator.core as m
    from coordinator.db import DB
    m.BASE = os.path.join(m.DATA, "base")
    off = [0.0]
    m.now = lambda: time.time() + off[0]
    mono = time.monotonic
    m.time = m.oslayer.time = type("T", (), dict({k: getattr(time, k) for k in dir(time) if not k.startswith("__")}, monotonic=staticmethod(lambda: mono() + off[0])))
    m.sysmon.sample = lambda *a, **k: dict(SAMPLE, ts=m.now())
    db = DB(m.DB_PATH)
    m.ISOLATED = "LEGACY" not in os.environ
    c = m.Core(db)
    m.ISOLATED = True
    J1 = {"control", "_authority", "_gone", "_alive", "_liveness", "_lingering", "_proc_stopped", "reporterless", "_kaggle_blocked",
          "launch_mac_job", "_refuse_archived", "_job_update", "_pid_fields", "_linger_fields"}

    def held():      # (the original keeps the mark of a job that was killed while it was stopped, the native one does not: only those that are still there)
        return [j for j, f in c._frozen.items() if not all(c._stop_target_gone(*k) for k in [((f["kind"], f["pid"]), f["started"])] + [(("pid", p), t) for p, t in f["extra"]])]

    def mem():
        return {"groups": {j: dict(g, child=None if g["child"] is None else [g["child"].returncode], revoked=bool(g.get("revoked")),
                                   adopted=bool(g.get("adopted"))) for j, g in c.groups.items()},
                "self": {j: {"pid": p, "started": s} for j, (p, s) in c._self_pids.items()},
                "children": [{"pid": p, "returncode": x.returncode} for p, x in c.children.items()],
                "stops": c._stops, "why": c._relaunch_why, "frozen": held(), "relay_dirty": sorted(c.relay_dirty),
                "pending_kaggle": sorted(c.pending_kaggle), "throttled": list(c._throttled), "owed": bool(c._owed),
                "relaunching": bool(c._relaunching), "target": c._target, "lease_local": list(c._lease_local)}

    def clear():
        c.relay_dirty.clear()
        c.pending_kaggle.clear()
    special = {
        "clock": lambda s: off.__setitem__(0, off[0] + s), "sql": lambda q, a=(): db.x(q, a) and None,
        "guard": lambda s: c.guard.__setitem__("status", s), "heat": lambda s: c.heat.__setitem__("status", s),
        "stop_at": lambda j, s: c._stops[j].__setitem__("asked_at", c._stops[j]["asked_at"] - s), "clear": clear, "mem": mem, "target": lambda j: setattr(c, "_target", j)}
    for line in sys.stdin:
        fn, *a = json.loads(line)
        try:
            if fn in special:
                r = special[fn](*a)
            else:
                if fn in J1:
                    a[0] = c.job(a[0])
                r = getattr(c, fn)(*a)
            out = {"r": r}
        except m.ApiError as e:
            out = {"e": [e.status, e.msg]}
        except (TypeError, ValueError, OverflowError, sq.InterfaceError):
            out = {"e": [400, "bad input"]}
        except Exception as e:  # noqa
            out = {"e": [500, "%s" % e]}
        print(json.dumps(out, default=lambda o: sorted(o)), flush=True)


# ------------------------------------------------------------------------------------------------ one engine
class Engine:
    def __init__(self, kind, name, binary):
        self.kind, self.binary = kind, binary
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="mlp-jobs-%s-%s-" % (name, kind)))
        self.db = os.path.join(self.tmp, "state.db")
        self.tag = "%d%06d" % (317, int.from_bytes(os.urandom(3), "big") % 1000000)
        self.log, self.kids, self.names, self.pids = [], [], {}, {}
        self.offset = 0.0
        self.p = None
        self.kaggle, self.env, self.leader = "0", {}, False
        os.makedirs(os.path.join(self.tmp, "work"))

    def start(self):
        env = dict(os.environ, MLP_HOME=self.tmp, MLP_DB=self.db, MLP_PORT=str(PORT), MLP_ALLOW_KAGGLE=self.kaggle,
                   PYTHONPATH=REF, KG=self.tmp, SAMPLE=json.dumps(SAMPLE), **self.env)
        env.pop("MLP_NO_AUTO_ARCHIVE", None)
        argv = [sys.executable, os.path.abspath(__file__), "--serve"] if self.kind != "cpp" else [self.binary, self.tmp, self.db, str(PORT)]
        self.p = subprocess.Popen(argv, cwd=self.tmp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(os.path.join(self.tmp, "stderr"), "ab"), text=True, start_new_session=self.leader)
        if self.offset:
            self.raw("clock", self.offset)

    def restart(self, startup=True):
        """The coordinator ends (its children do not) and is started again."""
        self.p.stdin.close()
        self.p.wait(timeout=10)
        self.start()
        if startup:
            self("on_startup")
        else:
            self.record("restart", None)

    def raw(self, fn, *a):
        self.p.stdin.write(json.dumps([fn] + list(a)) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        assert line, "%s: the engine died in %s: %s" % (self.kind, fn, open(os.path.join(self.tmp, "stderr")).read()[-1500:])
        return json.loads(line)

    def __call__(self, fn, *a, keep=True):
        r = self.raw(fn, *a)
        if keep:
            self.record("%s(%s)" % (fn, json.dumps(a)[:300]), r)
        return r.get("r")

    def rows(self, sql, a=()):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, a)]
        finally:
            con.close()

    def record(self, what, answer):
        tables = {}
        for t in ("sessions", "jobs", "leases", "events", "flags", "outbox", "settings", "capacity", "kv", "quarantine"):
            tables[t] = self.rows("SELECT * FROM %s ORDER BY rowid" % t)
        for j in tables["jobs"]:
            for k in ("pid", "launch_pgid"):
                if j[k] and j[k] not in self.pids and j[k] < 999999:
                    self.pids[j[k]] = "L%d" % (len(self.pids) + 1)
        ps = {n: self.ps(p, tab) for tab in [self.ps_table()] for p, n in self.pids.items()}
        self.log.append((what, {"answer": answer, "mem": self.raw("mem"), "tables": tables, "ps": ps}))

    def ps_table(self, pids=None):
        out = subprocess.run(["/bin/ps", "-o", "pid=,stat=", "-p", ",".join(map(str, pids or self.pids or [1]))], capture_output=True, text=True).stdout
        return {int(x.split()[0]): x.split()[1] for x in out.splitlines()}

    def ps(self, pid, table=None):
        """T: stopped, R: running or sleeping, Z: gone or a zombie"""
        s = (self.ps_table([pid]) if table is None else table).get(pid, "")[:1]
        return "T" if s == "T" else "Z" if s in ("", "Z") else "R"

    def note(self, what, v):
        self.log.append((what, v))

    # ---- helpers of the scenarios
    def sleep(self, name, session=True, shell=None, stdin=None):
        cmd = ["/bin/sleep", self.tag] if shell is None else ["/bin/sh", "-c", shell.replace("SLEEP", "/bin/sleep " + self.tag)]
        p = subprocess.Popen(cmd, start_new_session=session, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.kids.append(p)
        self.pids[p.pid] = name
        return p.pid

    def kill(self, pid):
        """The end of a process this test (or the engine under test) started."""
        assert pid in self.pids
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.gone(pid)

    def gone(self, pid, s=8):
        t = time.time()
        while time.time() - t < s:
            for p in self.kids:
                p.poll()
            if self.ps(pid) == "Z":
                return True
            time.sleep(0.03)
        self.note("still there", self.pids.get(pid))

    def session(self, name="s", **kw):
        return self("register_session", dict({"name": name, "cwd": os.path.join(self.tmp, "work")}, **kw))["session_id"]

    def job(self, sid=None, **b):
        b.setdefault("label", "job")
        r = self("create_job", dict({"session_id": sid}, **b))
        return r and r["job_id"]

    def row(self, jid):
        return self.rows("SELECT * FROM jobs WHERE id=?", (jid,))[0]

    def set(self, jid, **f):
        self("sql", "UPDATE jobs SET %s WHERE id=?" % ",".join("%s=?" % k for k in f), list(f.values()) + [jid])

    def lease(self, sid, jid, **kw):
        return self("request_lease", dict({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 0.1, "ram_gb": 0.01}, **kw))["lease_id"]

    def fakekaggle(self, script):
        self.kaggle = "1"
        d = os.path.join(self.tmp, "base", "venv", "bin")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "kaggle"), "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> \"$KG/calls\"\n" + script)
        os.chmod(os.path.join(d, "kaggle"), 0o755)

    def path(self, *a):
        return os.path.join(self.tmp, *a)

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()
        subprocess.run(["/usr/bin/pkill", "-9", "-f", "/bin/sleep " + self.tag])      # (the tag is this engine's own)
        for p in self.kids:
            p.kill()
            p.wait()

    # ---- what is compared
    def canon(self):
        ids, t0 = {}, self.t0
        st = os.stat(self.db)
        pdb = "%d-%d" % (st.st_dev, st.st_ino)

        def string(s):
            s = s.replace(self.tmp, "TMP").replace(self.tag, "TAG").replace(pdb, "PDB")
            s = re.sub(r"\b([jlst])_[0-9a-f]{12}\b", lambda x: ids.setdefault(x.group(0), "%s#%d" % (x.group(1), len(ids))), s)
            s = re.sub(r"\b1[789]\d{8}(\.\d+)?\b", "<time>", s)
            s = re.sub(r"\d+\.\d GB (to spare|free)", r"<gb> \1", s)
            return re.sub(r"\b\d{3,6}\b", lambda x: self.pids.get(int(x.group(0)), x.group(0)), s)

        def walk(v, k=None):
            if isinstance(v, dict):
                return {string(a): walk(b, a) for a, b in v.items()}
            if isinstance(v, list):
                if len(v) == 3 and v[0] in ("group", "pid"):        # _authority
                    return [v[0], self.pids.get(v[1], v[1]), walk(v[2])]
                l = [walk(x, k) for x in v]
                return sorted(l) if k in ("relay_dirty", "pending_kaggle") else l
            if k == "job_token" and v:
                assert re.match(r"^[\w-]{32}$", v), v
                return "TOKEN"
            if k == "token_hash" and v:
                return "HASH"
            if isinstance(v, str):
                return string(v)
            if isinstance(v, bool) or v is None:
                return v
            if k in ("pid", "pgid", "launch_pgid", "waiter_pid"):
                return self.pids.get(v, v)
            if isinstance(v, float) and v > 1.5e9:
                return ("time", v - t0)
            return v
        import hashlib
        for r in self.rows("SELECT job_token, token_hash FROM jobs WHERE job_token IS NOT NULL"):
            assert hashlib.sha256(r["job_token"].encode()).hexdigest() == r["token_hash"]
        return [(string(w), walk(v)) for w, v in self.log]


def diff(a, b, path=""):
    if isinstance(a, tuple) and isinstance(b, tuple):
        return [] if abs(a[1] - b[1]) < 4 else [(path, a, b)]
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in list(a) + [k for k in b if k not in a]:
            out += diff(a.get(k, "<missing>"), b.get(k, "<missing>"), "%s.%s" % (path, k))
        return out
    if isinstance(a, list) and isinstance(b, list):
        out = [(path + ".len %d/%d" % (len(a), len(b)), a[len(b):], b[len(a):])] if len(a) != len(b) else []
        for i, (x, y) in enumerate(zip(a, b)):
            out += diff(x, y, "%s[%d]" % (path, i))
        return out
    return [] if a == b and type(a) == type(b) else [(path, a, b)]


# ------------------------------------------------------------------------------------------------ scenarios
S = {}


def scenario(f):
    S[f.__name__] = f
    return f


@scenario
def create(e):
    e.start()
    s = e.session()
    p = e.session("hidden", private=True)
    for b in ({}, {"backend": "tpu"}, {"backend": ["mac"]}, {"session_id": "s_nope"}, {"session_id": s}, {"session_id": p, "label": "in a private session"},
              {"label": "  spaced  "}, {"label": "x" * 300}, {"label": "   "}, {"label": {"a": 1, "token": "zzz"}}, {"label": 7}, {"label": "h\u00e9 \u2014 \U0001f600"},
              {"label": "a", "explanation": "Checks whether the port gives the same rows."}, {"label": "same", "explanation": " same "},
              {"label": "same", "explanation": "same", "label_from_explanation": True}, {"explanation": 5}, {"explanation": "python train.py --lr 1"},
              {"pid": 999999}, {"pid": "999998", "self_pid": True}, {"pid": " 99_9997 "}, {"pid": "12.5"}, {"pid": "abc"}, {"pid": 0}, {"pid": 0.5}, {"pid": 999996.7},
              {"pid": -5, "self_pid": True, "self_pgid": True}, {"pid": True}, {"pid": 1e30}, {"pid": "1_"}, {"pid": [1]}, {"pid": 999999, "self_pid": "true"},
              {"total_steps": "12.7"}, {"total_steps": "x"}, {"total_steps": 0}, {"total_steps": 1e300}, {"total_steps": 5, "source": "user"}, {"source": "bogus"},
              {"resume_cmd": ["a"]}, {"resume_cmd": 5, "checkpoint_dir": "/ck"}, {"cwd": "rel/x"}, {"cwd": "/" + "y" * 999}, {"cwd": "/" + "y" * 1000}, {"cwd": 5}, {"cwd": ""},
              {"backend": "colab", "label": "c"}, {"backend": "kaggle", "needs_mac": 1, "managed_command": True, "pid": 999999, "self_pid": True}, {"backend": "colab", "private": 1},
              {"managed_command": True, "private": True}, {"managed_command": 1}, {"tab_id": "t_x"}, {"tab_id": 5}):
        e("create_job", b)
    j = e.job(s, label="named")
    for b in ({}, {"explanation": "named"}, {"explanation": "Why it runs."}, {"session_id": "other", "explanation": "x y"}, {"session_id": s, "explanation": "Again, why."},
              {"session_id": None, "explanation": "n"}):
        e("explain_job", j, b)
    e("explain_job", "j_none", {})
    for v in ("/a", "a", "", None, 5, "/" + "z" * 999, "/" + "\u00e9" * 999, "/" + "z" * 1000):
        e("clean_cwd", v)
    for v in ("user", "sleep", "guard", "quota", "heat", "else", None, ""):
        e("reason_words", v)
    for n in (1, 2, 0):
        e("_mac_jobs_words", n)
    e("_refuse_archived", j)
    e("control", j)


@scenario
def cooperative(e):
    """Nothing here may be signalled: no pid, a pid registered by hand, a dead one."""
    e.start()
    s = e.session()
    pid = e.sleep("hand")
    jobs = {"nopid": e.job(s, label="nopid"), "hand": e.job(s, label="hand", pid=pid), "dead": e.job(s, label="dead", pid=999999),
            "colab": e.job(s, label="colab", backend="colab"), "nosess": e.job(None, label="nosess")}
    for n, j in jobs.items():
        for f in ("_authority", "_liveness", "_alive", "_gone", "_lingering", "_proc_stopped", "reporterless"):
            e(f, j)
        e.set(j, reported=0)
        for why in ("sleep", "guard", "bogus", "user", "user"):
            e("request_pause", j, why)
        e("request_resume", j)
        e("request_pause", j, "quota", True)
        e("request_pause", j, "quota", True)
        e("request_resume", j, "wake")
        e("request_resume", j)
        e.set(j, reported=1)
        e("request_pause", j, "heat")
        e("request_resume", j)
        e("request_stop", j)
        e("request_stop", j)
        e("request_pause", j, ["user"])
        e("request_stop", j, ["user"])
        e("request_resume", j)
        e("cancel", j)
        for f in ("request_pause", "request_stop", "request_resume"):
            e(f, j)
    e.note("hand is untouched", e.ps(pid))
    for f in ("request_pause", "request_stop", "request_resume"):
        e(f, "j_none")
    # a grant that the launcher has not picked up goes back to the queue
    j = e.job(s, label="unclaimed", managed_command=True)
    e.lease(s, j, claim_required=True)
    e("request_pause", j)
    e("request_resume", j)


@scenario
def own_process(e):
    """mlp.py's own pid, and a process that leads its own group."""
    e.start()
    s = e.session()
    a, b = e.sleep("own"), e.sleep("group")
    ja = e.job(s, label="own", pid=a, self_pid=True)
    jb = e.job(s, label="group", pid=b, self_pid=True, self_pgid=True, managed_command=True)
    e.lease(s, ja)
    e.lease(s, jb)
    for j in (ja, jb):
        for f in ("_authority", "_liveness", "_alive", "_gone", "_proc_stopped"):
            e(f, j)
        e("_group_state", j)
        e("request_pause", j)
        e("request_pause", j)
        e("request_resume", j)
        e("request_pause", j, "guard")
        e("request_resume", j)
        e("request_pause", j, "heat")
        e("request_resume", j)
        e("request_pause", j, "user", True)
        e("request_resume", j)
    e("report_state", ja, {"state": "paused", "reason": "user", "pid": a, "self_pid": True})
    e("request_resume", ja)
    e("report_state", ja, {"state": "running", "pid": a, "self_pid": True})
    # Stop: SIGTERM ends both
    e("request_pause", jb)
    e("request_stop", jb)
    e("clock", 31)
    e("_stops_tick", True)
    e.gone(b)
    e("_stops_tick", True)
    e("check_jobs")
    e("request_stop", ja)
    e("clock", 31)
    e("_stops_tick", True)
    e.gone(a)
    e("_stops_tick", True)
    e("check_jobs")
    for j in (ja, jb):
        e("_gone", j)
        e("_authority", j)
        e("request_resume", j)


@scenario
def pid_reports(e):
    """_pid_fields and _authority for every combination of what a report can say."""
    e.start()
    s = e.session()
    a, b, x = e.sleep("a"), e.sleep("b"), e.sleep("c")
    member = e.sleep("member", session=False)      # (in the group of this test, leads nothing)
    j = e.job(s, label="hand", pid=a)
    cloud = e.job(s, label="cloud", backend="colab")
    n = 0
    for pid in (a, b, member, 999999, None, 0, "7x", -3, str(b), True, 3e9):
        for me in ({}, {"self_pid": True}, {"self_pid": True, "self_pgid": True}, {"self_pid": 1}, {"self_pgid": True}):
            e("_pid_fields", j, dict({"pid": pid}, **me))
            n += 1
            if n % 4 == 0:
                e("_authority", j)
    e("_pid_fields", cloud, {"pid": a, "self_pid": True})
    e("_pid_fields", cloud, {"pid": a})
    e.set(j, resume_owed=1)
    e("_pid_fields", j, {"pid": a})
    e("_pid_fields", j, {"pid": b})
    e.set(j, desired="paused")
    e("_pid_fields", j, {"pid": b})
    e.set(j, desired="running", exited=1)
    e("_pid_fields", j, {"pid": a})
    e.set(j, exited=0, pid_started=None)
    e("_pid_fields", j, {"pid": a})
    # a number no process and no column can have: refused, nothing changes
    for x_ in (1e30, 3e9, 1e19):
        for me in ({}, {"self_pid": True}, {"self_pid": True, "self_pgid": True}):
            e("report_state", j, dict({"state": "running", "pid": x_}, **me))
            e("progress", j, dict({"step": 1, "pid": x_}, **me))
    # through reports: a new pid takes over, authority follows the row
    e("report_state", j, {"state": "running", "pid": x, "self_pid": True})
    e("_authority", j)
    e.set(j, pid_started=12345.5)
    e("_authority", j)
    e("report_state", j, {"state": "running", "pid": x, "self_pid": True})
    e.set(j, pid_self=0)
    e("_authority", j)
    e("report_state", j, {"state": "running", "pid": b, "self_pid": True, "self_pgid": True})
    e("_authority", j)
    e("report_state", j, {"state": "running", "pid": x, "self_pid": True})         # another group leader's pid: moved
    e("_authority", j)
    e.kill(b)
    e("_authority", j)
    e("_group_state", j)
    e("_authority", j)


@scenario
def detach(e):
    """A process that reports for another job takes its authority along."""
    e.start()
    s = e.session()
    hidden = e.session("hidden", private=True)
    k = e.sleep("kernel")
    a = e.job(s, label="first", pid=k, self_pid=True, resume_cmd="true")
    e.lease(s, a)
    b = e.job(s, label="second", pid=k, self_pid=True)
    e("_authority", a)
    e("_authority", b)
    e("request_pause", b)
    c = e.job(hidden, label="third", pid=k, self_pid=True)         # held by the user: stays held; the line is private
    e("request_stop", c)
    d = e.job(s, label="fourth")
    e("report_state", d, {"state": "running", "pid": k, "self_pid": True})
    e("report_state", d, {"state": "running", "pid": k, "self_pid": True})
    e("report_state", c, {"state": "running", "pid": k, "self_pid": True})       # and back
    e("cancel", c)
    e("report_state", d, {"state": "running", "pid": k, "self_pid": True})       # a finished job only loses the authority
    # a job that has the process on record by hand, and one paused for sleep
    e("request_pause", d, "sleep")
    g = e.job(s, label="fifth", pid=k, self_pid=True)
    e("report_state", g, {"state": "finished"})     # (one at a time: several are detached in the order of their random ids)
    f = e.job(s, label="by hand", pid=k)
    g = e.job(s, label="sixth", pid=k, self_pid=True)
    e("_authority", f)
    e("_authority", g)
    # a launched group whose worker reports for another job; then the group's own job is frozen first
    r = e.job(s, label="launched", resume_cmd="exec /bin/sleep " + e.tag, cwd=e.path("work"))
    e("launch_mac_job", r)
    e("_authority", r)
    e("request_pause", r)
    lp = e.row(r)["pid"]
    h = e.job(s, label="taker", pid=lp, self_pid=True)
    e("_authority", r)
    e("_authority", h)
    e("_group_state", r)
    e("request_resume", r)
    e("relaunch_tick")
    e.kill(lp)
    e("_group_state", r)
    e("check_jobs")
    e("relaunch_tick")


CHILD = ('echo "$MLP_JOB_ID|$MLP_SESSION_ID|$MLP_URL|$PATH|$PWD|$KG" > env.txt; ls /dev/fd | wc -l >> env.txt; '
         'ps -o pid=,pgid=,sess= -p $$ >> env.txt; cat >> env.txt; echo said; echo said2 >&2; exec /bin/sleep ')


def settle(e, path, s=8):
    t = time.time()
    while time.time() - t < s and not os.path.exists(path):
        time.sleep(0.03)
    time.sleep(0.15)


@scenario
def relaunch(e):
    """launch_mac_job: environment, folder, log, session, exit code; relaunch admission; restart and adoption."""
    e.start()
    s = e.session()
    w = e.path("work")
    j = e.job(s, label="again", pid=999999, resume_cmd=CHILD + e.tag, cwd=w)
    e.lease(s, j, ram_gb=0.02, est_minutes=5)
    e.set(j, reported=1, step=70)
    e("check_jobs")
    e("request_resume", j)
    settle(e, w + "/env.txt")
    lp = e.row(j)["pid"]
    e.note("env", open(w + "/env.txt").read().split("\n")[0:2])
    e.note("leads its session", [int(x) == lp for x in open(w + "/env.txt").read().split("\n")[2].split()[:2]])
    e.note("log", open(e.path("logs", "job_%s.log" % j)).read())
    e.note("mode", oct(os.stat(e.path("logs", "job_%s.log" % j)).st_mode))
    e("_authority", j)
    e("report_state", j, {"state": "running", "pid": lp, "self_pid": True})
    e("_authority", j)
    e("launch_mac_job", j)
    e("request_pause", j)
    e("request_resume", j)
    # the coordinator goes and comes back: its job runs on, and it may be signalled again
    e.restart()
    e("_authority", j)
    e("request_stop", j)
    e("clock", 31)
    e("_stops_tick", True)
    e.gone(lp)
    e("_stops_tick", True)
    e("check_jobs")
    e("_group_state", j)
    # exit codes, reaped only when the group is empty
    for label, cmd in (("exit3", "exit 3"), ("killed", "kill -9 $$"), ("empty", ""), ("not found", "/no/such/thing")):
        q = e.job(s, label=label, resume_cmd=cmd, cwd=w)
        e("launch_mac_job", q)
        e.gone(e.row(q)["pid"]) if e.row(q)["pid"] else None
        e("_authority", q)
        e("_gone", q)
        e("_authority", q)
        e("check_jobs")
    # a wrapper that ends while its worker runs on: the group is still the job's, and may be signalled
    q = e.job(s, label="wrapper", resume_cmd="/bin/sleep %s & echo $! > worker; exit 0" % e.tag, cwd=w)
    e("launch_mac_job", q)
    settle(e, w + "/worker")
    lead, worker = e.row(q)["pid"], int(open(w + "/worker").read())
    e.pids[worker] = "worker"
    e.gone(lead)
    e("_group_state", q)
    e("_authority", q)
    e("_gone", q)
    e("_proc_stopped", q)
    e("check_jobs")
    e("request_pause", q)
    e("request_resume", q)
    e.restart()                      # its leader is gone: counted, never signalled
    e("_group_state", q)
    e("_authority", q)
    e("request_stop", q)
    e("clock", 31)
    e("_stops_tick", True)
    e.note("worker", e.ps(worker))
    e("request_resume", q)
    e.kill(worker)
    e("_group_state", q)
    e("check_jobs")
    e("relaunch_tick")


@scenario
def signals(e):
    """A launched job hears every signal, whatever the coordinator ignores; Stop reaches a stubborn group."""
    e.start()
    s = e.session()
    w = e.path("work")
    code = "import signal; open('sig','w').write(repr([int(x) for x in signal.valid_signals() if x not in (9,17) and signal.getsignal(x) == signal.SIG_IGN]) + repr(signal.pthread_sigmask(signal.SIG_BLOCK, [])))"
    j = e.job(s, label="dispositions", resume_cmd="%s -S -c \"%s\"; exec /bin/sleep %s" % (sys.executable, code, e.tag), cwd=w)
    e("launch_mac_job", j)
    settle(e, w + "/sig")
    e.note("ignored and blocked", open(w + "/sig").read())
    e("request_stop", j)
    e("_stops_tick", True)
    e.gone(e.row(j)["pid"])
    e("_stops_tick", True)
    e("check_jobs")
    q = e.job(s, label="stubborn", resume_cmd="trap '' TERM; echo > up; /bin/sleep %s; /bin/sleep %s" % (e.tag, e.tag), cwd=w)
    e.lease(s, q)
    e("launch_mac_job", q)
    settle(e, w + "/up")
    e("request_pause", q)
    e("request_stop", q)
    e("_stops_tick", True)
    e("request_resume", q)           # after the SIGTERM: owed
    e("_stops_tick", True)
    e("clock", 62)
    e("_stops_tick", True)
    e.gone(e.row(q)["pid"])
    e("_stops_tick", True)
    e("check_jobs")


@scenario
def folders(e):
    """What must be there before anything is started."""
    e.start()
    s, bare = e.session(), e("register_session", {"name": "bare"})["session_id"]
    w = e.path("work")
    shut = e.path("shut")
    os.makedirs(shut)
    os.chmod(shut, 0)
    for sid, b in ((bare, {}), (None, {}), (s, {}), (bare, {"cwd": e.path("none")}), (s, {"cwd": e.path("none")}), (s, {"cwd": shut}), (s, {"cwd": w, "resume_cmd": "a\0b"}),
                   (s, {"cwd": "/a\0b"})):
        j = e.job(sid, **dict({"label": "where", "pid": 999999, "resume_cmd": "exec /bin/sleep " + e.tag}, **b))
        e("report_state", j, {"state": "needs_relaunch"})
        e("request_resume", j)
        e("request_resume", j)
        e("request_stop", j)
    os.chmod(shut, 0o700)
    shutil.rmtree(e.path("logs"))
    open(e.path("logs"), "w").close()       # no place for the log
    j = e.job(s, label="no log", pid=999999, resume_cmd="exec /bin/sleep " + e.tag, cwd=w)
    e("report_state", j, {"state": "needs_relaunch"})
    e("request_resume", j)


@scenario
def admission(e):
    e.start()
    s = e.session()
    hidden = e.session("hidden", private=True)
    w = e.path("work")

    def crashed(label, lease=None, sid=s, **kw):
        j = e.job(sid, **dict({"label": label, "pid": 999999, "resume_cmd": "exec /bin/sleep " + e.tag, "cwd": w}, **kw))
        if lease:
            e.lease(sid, j, **lease)
        e.set(j, reported=1)
        e("check_jobs")
        return j
    a = crashed("off", {"ram_gb": 0.5})
    e("update_settings", {"backends": {"mac": False}})
    e("request_resume", a)
    e("relaunch_tick")
    e("update_settings", {"backends": {"mac": True}})
    e("guard", "tripped")
    e("relaunch_tick")
    e("relaunch_tick", a)
    e("heat", "over")
    e("guard", "ok")
    e("relaunch_tick")
    e("heat", "ok")
    e("request_pause", a)            # called off, out of the line
    e("relaunch_tick")
    # caps: what was declared can never fit, or waits; nothing declared: says so
    e("update_settings", {"max_cpu_cores": 2, "max_ram_gb": 1.5, "max_mac_jobs": 1})
    for l in ({"backend": "mac", "cpu_cores": 3, "ram_gb": 0, "gpu": False}, {"backend": "mac", "cpu_cores": 2.5, "ram_gb": 9}, {"backend": "mac", "cpu_cores": 0, "ram_gb": 9.25},
              {"backend": "mac", "cpu_cores": 1, "ram_gb": 1, "gpu": True}, {"backend": "colab", "cpu_cores": 99}, {"backend": "mac"}):
        e("_never_fits", dict({"cpu_cores": None, "ram_gb": None, "gpu": None}, **l))
    b = crashed("undeclared")
    e("request_resume", b)
    e("relaunch_tick")
    e.lease(s, b, ram_gb=0.3)
    e("schedule")
    c = crashed("second", {"ram_gb": 0.1})       # one Mac job at a time: queued
    e("request_resume", c)
    e("relaunch_tick")
    e("cancel", c)
    e("relaunch_tick")
    e("schedule")
    p = crashed("private one", {"ram_gb": 0.1}, sid=hidden)
    e("request_resume", p)
    e("request_pause", p, "sleep")
    e("request_resume", p, "wake")
    e("update_settings", {"mac_gpu_slots": 0, "max_cpu_cores": 0, "max_ram_gb": 0, "max_mac_jobs": 0})
    e("_never_fits", {"backend": "mac", "gpu": True, "cpu_cores": 0, "ram_gb": 0})
    e("schedule")
    g = crashed("gpu undeclared")
    e("request_resume", g)
    e("update_settings", {"mac_gpu_slots": 1})
    e("relaunch_tick")
    # too big for the cap by the time it is resumed: the lease is refused
    h = crashed("too big", {"ram_gb": 3})
    e("update_settings", {"max_ram_gb": 1})
    e("request_resume", h)
    e("schedule")
    e("relaunch_tick")
    e("update_settings", {"max_ram_gb": 0})
    # sizes only in an old lease row; a lease row that is gone while it waits; the old process is still there
    i = crashed("old sizes", {"ram_gb": 0.2})
    e.set(i, resources=None)
    e("request_resume", i)
    k = crashed("lost lease", {"ram_gb": 0.2})
    e("guard", "tripped")
    e("request_resume", k)
    e.set(k, relaunch_lease="l_gone")
    e("guard", "ok")
    e("relaunch_tick")
    pid = e.sleep("old")
    m = e.job(s, label="old is there", pid=pid, resume_cmd="exec /bin/sleep " + e.tag, cwd=w)
    e("report_state", m, {"state": "needs_relaunch"})
    e("request_resume", m)
    e("relaunch_tick")
    e.kill(pid)
    e("relaunch_tick")
    # paused for the fan limit: its lines stay on the Mac
    n = crashed("heat", {"ram_gb": 0.1})
    e.set(n, state="paused", desired="paused", reason="heat", exited=1)
    e("heat", "over")
    e("request_resume", n)
    e("heat", "ok")
    e("relaunch_tick")
    e("_private_inputs", "mac")
    e("set_capacity", {"backend": "colab", "session_id": hidden, "data": {"x": 1}})
    e("_private_inputs", "colab")
    e("_private_inputs", "kaggle")


@scenario
def presumed_gone(e):
    e.start()
    s, t = e.session("here"), e.session("ends")
    w = e.path("work")
    for sid, cmd in ((s, "exec /bin/sleep " + e.tag), (t, "exec /bin/sleep " + e.tag), (s, None), (t, None), (None, "exec /bin/sleep " + e.tag)):
        j = e.job(sid, label="ghost", resume_cmd=cmd, cwd=w)
        if sid == t:
            e("sql", "UPDATE sessions SET status='stale' WHERE id=?", [t])
        e("request_pause", j)
        e.set(j, state="needs_relaunch", exited=1, presumed_gone=1, desired="running")
        e("request_resume", j)
        e("request_resume", j)
        e("request_resume", j)
        e("request_pause", j)
        e("heartbeat", s, {})
    # held because the checkpoint was missing, or far behind
    j = e.job(s, label="held", resume_cmd="exec /bin/sleep " + e.tag, cwd=w)
    e.set(j, state="paused", desired="paused", reported=1, fresh_pending=1, step=500)
    e("request_resume", j)
    e.set(j, state="paused", desired="paused", older_pending=1, older_step=120)
    e("control", j)
    e("request_resume", j)
    e.set(j, state="paused", desired="paused", older_pending=1, older_step=None)
    e("request_resume", j)


@scenario
def guard_stops(e):
    e.start()
    s = e.session()
    pid = e.sleep("asked")
    j = e.job(s, label="asked", pid=pid, self_pid=True, resume_cmd="exec /bin/sleep " + e.tag, cwd=e.path("work"))
    e.lease(s, j)
    e("request_stop", j, "guard")
    e("guard", "tripped")
    e("request_resume", j)
    e("request_resume", j)
    e("request_pause", j, "guard")
    e("request_pause", j)            # the user wants it stopped after all
    e("request_resume", j)
    e("guard", "ok")
    e("request_resume", j)
    e("request_stop", j)
    e("clock", 31)
    e("_stops_tick", True)
    e.gone(pid)
    e("request_resume", j)
    e("_stops_tick", True)
    e("check_jobs")
    e("relaunch_tick")


@scenario
def linger(e):
    e.start()
    s = e.session()
    pid, hand = e.sleep("kernel"), e.sleep("shell")
    j = e.job(s, label="kernel", pid=pid, self_pid=True, resume_cmd="exec /bin/sleep " + e.tag, cwd=e.path("work"))
    h = e.job(s, label="shell", pid=hand)
    c = e.job(s, label="cloud", backend="colab")
    e.lease(s, j)
    for x in (j, h, c):
        for b in ({}, {"exited": True}, {"exited": 1, "process_alive": True}, {"exited": True, "process_alive": 1}):
            for f in ({}, {"pid": None}, {"pid": 999999, "pid_started": 5.0, "pid_self": True}, {"pid_started": None}, {"pid_self": False}):
                e("_linger_fields", x, b, f)
    e("report_state", j, {"state": "needs_relaunch", "exited": True, "pid": pid, "self_pid": True})
    for f in ("_lingering", "_gone", "_proc_stopped", "_authority"):
        e(f, j)
    e("_linger_tick")
    e("clock", 31)
    e("check_jobs")
    e("request_resume", j)
    e("request_stop", j)
    e("request_resume", j)
    e.kill(pid)
    e("check_jobs")
    e("relaunch_tick")
    e("report_state", h, {"state": "finished", "exited": True, "process_alive": True})
    e("clock", 40)
    e("_linger_tick")
    e.kill(hand)
    e("_linger_tick")


@scenario
def adoption(e):
    """Which records give a restarted coordinator authority over a process, and which do not."""
    e.start()
    s = e.session()
    w = e.path("work")
    e.job(s, label="none")
    jobs = {}
    for n in ("plain", "other database", "no database", "other start", "no start", "finished", "exited", "archived", "paused", "bad group", "group 1", "needs_relaunch"):
        r = e.job(s, label="g " + n, resume_cmd="exec /bin/sleep " + e.tag, cwd=w)
        e("launch_mac_job", r)
        p = e.sleep("own " + n)
        o = e.job(s, label="p " + n, pid=p, self_pid=True)
        q = e.sleep("lead " + n)
        l = e.job(s, label="l " + n, pid=q, self_pid=True, self_pgid=True)
        jobs[n] = (r, o, l)
    f = {"other database": {"process_db": "1-2"}, "no database": {"process_db": None}, "other start": {"pid_started": 5.5, "launch_started": 5.5},
         "no start": {"pid_started": None, "launch_started": None}, "finished": {"state": "finished"}, "exited": {"exited": 1}, "archived": {"archived_at": 5.0},
         "paused": {"state": "paused", "desired": "paused"}, "bad group": {"launch_pgid": 999999}, "group 1": {"launch_pgid": 1}, "needs_relaunch": {"state": "needs_relaunch"}}
    for n, x in f.items():
        for j in jobs[n]:
            e.set(j, **x)
    e.restart()
    for n in jobs:
        for j in jobs[n]:
            e("_authority", j)
            e("_group_state", j)
    # one that was moved: the group's job reports from a process outside the group
    r, o, l = jobs["plain"]
    x = e.sleep("elsewhere")
    e("report_state", r, {"state": "running", "pid": x, "self_pid": True})
    e("_authority", r)
    e.restart()
    e("_authority", r)
    # a leader that died with a worker left: tracked, not signalled
    q = e.job(s, label="wrapper", resume_cmd="/bin/sleep %s & echo $! > w2; exec /bin/sleep %s" % (e.tag, e.tag), cwd=w)
    e("launch_mac_job", q)
    settle(e, w + "/w2")
    e.pids[int(open(w + "/w2").read())] = "w2"
    os.kill(e.row(q)["pid"], signal.SIGKILL)
    e.gone(e.row(q)["pid"])
    e("_authority", q)
    e.restart(startup=False)
    e("_authority", q)
    e("_group_state", q)
    e("request_pause", q)
    e.kill(int(open(w + "/w2").read()))
    e("_group_state", q)


@scenario
def archived(e):
    e.start()
    s = e.session()
    pid = e.sleep("p")
    js = [e.job(s, label="orphan"), e.job(s, label="held", pid=999999, resume_cmd="exec /bin/sleep " + e.tag, cwd=e.path("work")),
          e.job(s, label="colab", backend="colab"), e.job(s, label="kaggle", backend="kaggle", resume_cmd="a/b"), e.job(s, label="alive", pid=pid, self_pid=True)]
    e("request_pause", js[1])
    e("request_resume", js[1])
    e("check_jobs")
    e.set(js[2], released=1, exited=1, state="paused", desired="paused", reason="sleep")
    e("end_session", s)
    e("archive_orphans", True)
    e("clock", 5 * 86400)
    e("archive_orphans", True)
    e("archive_orphans")
    for j in js[:3]:
        e.set(j, archived_at=time.time())
    e.set(js[1], archive_reason="because")
    for j in js:
        for f in ("request_pause", "request_stop", "request_resume", "_refuse_archived"):
            e(f, j)
    e("archived_listen_jobs")
    e("relaunch_tick")
    e.restart()
    for j in js:
        e("restore_archived", j)
        e("request_resume", j)
        e("request_pause", j)


@scenario
def kaggle(e):
    e.fakekaggle('''[ "$2" = pull ] && { [ -e "$KG/nopull" ] && { echo "404 no such notebook" >&2; exit 1; }
  [ -e "$KG/pause" ] && sleep 1
  [ -e "$KG/meta" ] && cp "$KG/meta" "$5/kernel-metadata.json"; exit 0; }
[ -e "$KG/nopush" ] && { printf '%0400d\\n' 7; echo "  push refused h\\303\\251  " >&2; exit 2; }
echo "Kernel version 3 successfully pushed."; exit 0
''')
    e.start()
    s = e.session()
    f = e.path("note book")
    os.makedirs(f)
    meta = f + "/kernel-metadata.json"
    os.makedirs(e.path("work", "x-y"))
    for cmd in ("a/b", " a/b ", "a/b c", "a b/c", "user/note.book-1_x", "a//b", "/a", "a/", "", None, f, " %s " % f, "'%s'" % f, "kaggle kernels push -p '%s'" % f, "kaggle kernels push --path='%s'" % f,
                "kaggle kernels push --path \"%s\"" % f, "kaggle kernels push -p a/b", "kaggle kernels push --path=a/b", "kaggle kernels push a/b", "kaggle kernels push", "kaggle kernels push -p",
                "kaggle kernels push -p '%s' extra" % f, "kaggle kernels push -p " + f.replace(" ", "\\ "), "kaggle kernels push -p 'open", "a/b\\", "~", "~/no-such-folder-here", "~root", "~nobody-such/x", "'a/b\n'", "\"a\\/b\"", "\"\\\"a/b\"",
                "kaggle kernels pull a/b", "''", "'' a/b", "a/b # c"):
        e("kaggle_target", cmd)
    for text in (None, "{", "[1]", '{"id": "u/n"}', '{"id": "u/n", "kernel_sources": ["u/n"]}', '{"id": "", "title": "h\u00e9 \\u00e9 \\ud83d\\ude00", "a": [], "b": {}, "c": [1, 2.50, {"d": [null, true]}], "kernel_sources": ["x/y"]}',
                 '{"id": 5}', '{"kernel_sources": "x", "n": -0.0, "e": 1e5}', '{"kernel_sources": [["a"], 1]}'):
        for slug in (None, "s/l"):
            if text is None:
                if os.path.exists(meta):
                    os.remove(meta)
            else:
                open(meta, "w").write(text)
            r = e.raw("kaggle_own_output", f, slug)
            r = r["r"] and r["r"].split("could not be read")[0]      # (the parser's words differ)
            e.note("own_output %s %s" % (text, slug), r)
            e.note("file", open(meta).read() if os.path.exists(meta) else None)
    open(meta, "wb").write(b'{"id": "u/n\xff"}')
    e.note("bad utf-8", "could not be read" in e.raw("kaggle_own_output", f, None)["r"])
    e.note("file", repr(open(meta, "rb").read()))
    os.remove(meta)
    open(e.path("meta"), "w").write('{"id": "u/n", "kernel_sources": []}')

    def released(label, cmd="u/n", **lease):
        j = e.job(s, label=label, backend="kaggle", resume_cmd=cmd)
        if lease:
            e.lease(s, j, backend="kaggle", **lease)
        e("progress", j, {"step": 1, "compute_s": 1})      # (seconds of compute given: else its speed would be how long this Mac took to get here)
        e("request_pause", j)
        e("report_state", j, {"state": "paused", "reason": "user", "released": True})
        return j
    a = released("pushed")
    e("request_resume", a)
    e("kaggle_push", a, 1)
    e.note("meta", open(e.path("run", "kaggle", a, "kernel-metadata.json")).read())
    e("kaggle_push", a, 1)
    e("kaggle_push", a, 2)
    r = e.raw("kaggle_push", "j_none", 1)       # raises in Python, and kaggle_repush makes (False, str(e)) of it
    e.note("push of an unknown job", r["e"][1] if "e" in r else r["r"][1])
    b = released("folder", f, gpu=True)
    e("request_resume", b)
    e("kaggle_push", b, 1)
    e("update_settings", {"backends": {"kaggle": False}})
    e("request_resume", b)
    e("kaggle_push", b, 1)
    e("_kaggle_blocked", b)
    e("kaggle_wait", b, 1, "off")
    e("kaggle_wait", b, 7, "off")
    e("kaggle_wait", "j_none", 1, "off")
    e("relaunch_tick")
    e.restart()
    e("update_settings", {"backends": {"kaggle": True}})
    e("relaunch_tick")
    e("_kaggle_blocked", b)
    l = e.row(b)["relaunch_lease"]
    if l:
        e("sql", "UPDATE leases SET status='queued' WHERE id=?", [l])
        e("_kaggle_blocked", b)
        e("kaggle_push", b, 1)
    c = released("refused")
    open(e.path("nopush"), "w").close()
    e("request_resume", c)
    e("kaggle_push", c, 1)
    os.remove(e.path("nopush"))
    open(e.path("nopull"), "w").close()
    e("kaggle_push", c, 1)
    os.remove(e.path("nopull"))
    e.set(c, resume_cmd="kaggle kernels push -p /no/such/folder")
    e("kaggle_push", c, 1)
    e.set(c, resume_cmd="u/n", dispatched_gen=0)
    # a restart: waiting pushes are queued again, those that went out are not
    e("clear")
    e.restart()
    e("cancel", c)
    e("relaunch_tick")
    d = released("twice")
    e("request_resume", d)
    e("request_pause", d)
    e("kaggle_push", d, 1)
    e("request_resume", d)
    e("kaggle_push", d, 1)
    e("kaggle_push", d, 2)
    os.remove(e.path("base", "venv", "bin", "kaggle"))
    e("request_pause", d)
    e.set(d, released=1)
    e("request_resume", d)
    e("kaggle_push", d, 3)
    e.note("calls", open(e.path("calls")).read())
    e.kaggle = "0"
    e.restart()
    e("kaggle_push", d, 3)
    # Colab: a session has to do it
    k = e.job(s, label="colab", backend="colab", resume_cmd="reopen")
    e.set(k, released=1, exited=1, state="paused", desired="paused")
    e("request_resume", k)
    e("request_pause", k, "sleep")
    e("request_pause", k)
    e("request_resume", k, "wake")
    e("heartbeat", s, {})


@scenario
def startup(e):
    e.start()
    s = e.session()
    t0 = time.time()
    a = e.job(s, label="sizes", pid=999999)
    b = e.job(s, label="zero")
    k1 = e.job(s, label="k old", backend="kaggle", resume_cmd="a/b")
    k2 = e.job(s, label="k gpu", backend="kaggle", resume_cmd="a/b")
    k3 = e.job(s, label="k out", backend="kaggle", resume_cmd="a/b")
    k4 = e.job(s, label="k none", backend="kaggle")
    f1, f2 = e.job(s, label="done", backend="colab"), e.job(s, label="done long ago", backend="colab")
    ins = "INSERT INTO leases (id, session_id, job_id, backend, cpu_cores, ram_gb, gpu, vram_gb, est_minutes, status, created_at, granted_at, private) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
    n = 0
    for sid, j, be, cpu, ram, gpu, st, at, granted, priv in (
            (s, a, "mac", 2, 3.5, 1, "released", 10, 11, 1), (s, a, "mac", 0, 0, 0, "released", 20, 21, 0), (s, a, "mac", 9, 9, 0, "denied", 30, None, 0),
            (s, b, "mac", 0, 0, 0, "released", 10, 11, 0), (s, k2, "kaggle", 0, 0, 1, "released", 10, 11, 0),
            (None, None, "mac", 1, 1, 0, "granted", 40, 41, 0), ("s_gone", None, "mac", 1, 1, 0, "queued", 40, None, 0), ("", a, "mac", 1, 1, 0, "granted", 40, 41, 0),
            ("s_gone", f1, "colab", 1, 1, 0, "granted", 40, 41, 0)):
        n += 1
        e("sql", ins, ["l_%012x" % n, sid, j, be, cpu, ram, gpu, 0, None, st, float(at), granted and float(granted), priv])
    for j in (k1, k2, k3, k4):
        e.set(j, state="resuming", released=1, desired="running", resources=None)
    e.set(k2, launch_gen=2, dispatched_gen=1)
    e.set(k3, launch_gen=2, dispatched_gen=2)
    e.set(f1, state="finished", ended_at=t0 - 5 * 86400, updated_at=t0 - 5 * 86400)
    e.set(f2, state="finished", ended_at=t0 - 8 * 86400, updated_at=t0 - 8 * 86400)
    e("sql", "DELETE FROM kv WHERE key='final_drain_marked'")
    e.restart()
    e.restart()
    e("release_job_leases", a, "why not")
    e("release_job_leases", k2, "x")
    e("relaunch_tick")


@scenario
def updates(e):
    """_job_update: what goes with a change of state."""
    e.start()
    s = e.session()
    j, c = e.job(s, label="m"), e.job(s, label="c", backend="colab")
    e("sql", "INSERT INTO flags (session_id, job_id, rule, key, msg, created_at) VALUES (?,?,?,?,?,?)", [s, j, "checkpoint", "k", "m", 5.0])
    e("sql", "INSERT INTO flags (session_id, job_id, rule, key, msg, created_at) VALUES (?,?,?,?,?,?)", [s, c, "silent", "k2", "m", 5.0])
    e("sql", "INSERT INTO flags (session_id, job_id, rule, key, msg, created_at) VALUES (?,?,?,?,?,?)", [s, c, "nan", "k3", "m", 5.0])
    e("clear")
    for x in (j, c):
        for f, a in (({"state": "paused"}, []), ({"relaunch_wait": 1}, ["waits"]), ({"relaunch_wait": 1}, []), ({"relaunch_wait": 0}, ["no longer", "warn"]),
                     ({"desired": "paused"}, ["held", "info", "user"]), ({"reason": "heat"}, ["fans"]), ({"reason": None}, ["not fans"]), ({"step": 5}, ["private", "warn", "claude", True]),
                     ({"state": "finished"}, ["done"]), ({"state": "finished"}, []), ({"state": "running"}, ["again"]), ({"state": "needs_relaunch"}, [""]), ({"nope": 1}, [])):
            e("_job_update", x, f, *a)


@scenario
def itself(e):
    """The coordinator's own process, its parent and its group are nobody's job. (Nothing is asked to stop here.)"""
    e.leader = True
    e.start()
    s = e.session()
    me, parent = e.p.pid, os.getpid()
    e.pids.update({me: "coordinator", parent: "parent"})
    j = e.job(s, label="me", pid=me, self_pid=True, self_pgid=True)
    e("_authority", j)
    j = e.job(s, label="parent", pid=parent, self_pid=True, self_pgid=True)
    e("_authority", j)
    x = e.job(s, label="reports")
    for p in (me, parent, 1):
        e("_pid_fields", x, {"pid": p, "self_pid": True, "self_pgid": True})
        e("_authority", x)
    e.leader = False
    e.pids[os.getpgrp()] = "group"
    import psutil
    try:
        started = psutil.Process(os.getpgrp()).create_time()
    except psutil.NoSuchProcess:
        started = 5.0
    y = e.job(s, label="its group")
    z = e.job(s, label="its group at another time")
    for q, t in ((y, started), (z, 5.0)):
        e("sql", "UPDATE jobs SET launch_pgid=?, launch_started=?, process_db=(SELECT process_db FROM jobs WHERE id=?) WHERE id=?", [os.getpgrp(), t, j, q])
    e.restart()
    e.note("same database", [bool(e.row(q)["process_db"]) for q in (y, z)])
    for j in (x, y, z):
        e("_authority", j)
        e("_group_state", j)


@scenario
def legacy(e):
    """The first start on the installed database: rows without process_db are taken over, after the same checks."""
    e.start()
    s = e.session()
    p, q = e.sleep("own"), e.sleep("leader")
    js = [e.job(s, label="own", pid=p, self_pid=True), e.job(s, label="leader", pid=q, self_pid=True, self_pgid=True),
          e.job(s, label="stale", pid=p), e.job(s, label="copy", pid=q)]
    for j in js[:3]:
        e.set(j, process_db=None)
    e.set(js[2], pid_self=1, pid_started=7.5, launch_pgid=q, launch_started=7.5)
    e.set(js[3], pid_self=1, process_db="1-1")
    e.env = {"LEGACY": "1"}
    e.restart()
    for j in js:
        e("_authority", j)
        e("_group_state", j)


@scenario
def corners(e):
    e.start()
    s, hidden = e.session(), e.session("hidden", private=True)
    w, run = e.path("work"), "exec /bin/sleep " + e.tag
    # a grant that the launcher has not confirmed yet
    a = e.job(s, label="unclaimed", managed_command=True)
    e.lease(s, a)
    e("sql", "UPDATE leases SET claim_required=1, claimed_at=NULL WHERE job_id=?", [a])
    e("request_pause", a)
    e("request_resume", a)
    # the guard waits for the job whose process now runs another one, which is private
    k = e.sleep("kernel")
    b = e.job(s, label="target", pid=k, self_pid=True)
    e("target", b)
    e("request_stop", b, "guard")
    c = e.job(s, label="private taker", pid=k, self_pid=True, private=True)
    e("request_pause", c)
    e("request_resume", c)
    e("request_stop", c)
    e("request_pause", c, "guard")
    # called off while it waits: paused by a write from elsewhere, cancelled, without a command, on another backend
    e("update_settings", {"max_cpu_cores": 1})
    for f in ({"state": "paused"}, {"desired": "paused"}, {"cancel_requested": 1}, {"resume_cmd": None}, {"backend": "colab"}):
        d = e.job(s, label="off", pid=999999, resume_cmd=run, cwd=w)
        e.set(d, state="needs_relaunch", exited=1, resources=json.dumps({"cpu_cores": 1, "ram_gb": 25, "gpu": False, "private": bool(f.get("desired"))}))
        e("request_resume", d)
        e("relaunch_tick")
        e.set(d, **f)
        e("relaunch_tick")
        e("schedule")
    # too little RAM: said in public, unless something private counts in it
    d = e.job(s, label="big", pid=999999, resume_cmd=run, cwd=w)
    e.set(d, state="needs_relaunch", exited=1, resources=json.dumps({"cpu_cores": "0.5", "ram_gb": 25}))
    e("request_resume", d)
    x = e.sleep("px")
    p = e.job(hidden, label="px", pid=x, self_pid=True)
    e.lease(hidden, p, ram_gb=0.5)
    e("_private_inputs", "mac")
    f = e.job(s, label="big too", pid=999999, resume_cmd=run, cwd=w, private=True)
    e.set(f, state="needs_relaunch", exited=1, resources=json.dumps({"cpu_cores": 0, "ram_gb": 24}))
    e("request_resume", f)
    g = e.job(s, label="big three", pid=999999, resume_cmd=run, cwd=w)
    e.set(g, state="needs_relaunch", exited=1, resources=json.dumps({"cpu_cores": 0, "ram_gb": 23}))
    e("request_resume", g)
    e("sql", "INSERT INTO capacity (backend, data, session_id, updated_at, private) VALUES ('kaggle','{}',?,5.0,1)", [s])
    e("_private_inputs", "kaggle")
    e("sql", "UPDATE capacity SET private=0 WHERE backend='kaggle'")
    e("_private_inputs", "kaggle")
    for cap in ({"max_cpu_cores": 0, "max_ram_gb": 2}, {"max_cpu_cores": 3, "max_ram_gb": 0}):
        e("update_settings", cap)
        h = e.job(s, label="cap", pid=999999, resume_cmd=run, cwd=w)
        e.set(h, state="needs_relaunch", exited=1)
        e("request_resume", h)
    e("update_settings", {"max_cpu_cores": 0})
    # Kaggle with sizes but no GPU needs no lease
    m = e.job(s, label="cpu only", backend="kaggle", resume_cmd="a/b")
    e.set(m, state="paused", desired="paused", released=1, exited=1, resources=json.dumps({"cpu_cores": 2, "gpu": False}))
    e("request_resume", m)
    # an owed Resume and the guard's own pause
    n = e.job(s, label="owed", pid=x)
    e.set(n, resume_owed=1, desired="paused", state="pausing")
    e("request_pause", n, "guard")
    e.set(n, resume_owed=1, desired="running", state="running")
    e("request_pause", n, "guard")
    # released but not exited
    o = e.job(s, label="released", backend="colab")
    e.set(o, released=1, reported=1)
    e("request_pause", o, "sleep")
    e("request_resume", o)
    # a process that stays after it said it exited is stopped like any other
    y = e.sleep("stays")
    q = e.job(s, label="stays", pid=y, self_pid=True, resume_cmd=run, cwd=w)
    e("report_state", q, {"state": "paused", "exited": True, "pid": y, "self_pid": True})
    e("request_pause", q)
    e("request_stop", q)
    e("clock", 31)
    e("_stops_tick", True)
    e.gone(y)
    e("_stops_tick", True)
    e("check_jobs")
    e("request_resume", q)


# ------------------------------------------------------------------------------------------------ run
def run(name, kinds, binary):
    engines = [Engine(k, name.replace("_", "-"), binary) for k in kinds]
    errors = [None, None]

    def one(i):
        e = engines[i]
        e.t0 = time.time()
        try:
            S[name](e)
        except Exception:
            errors[i] = traceback.format_exc()
        finally:
            e.close()
    ts = [threading.Thread(target=one, args=(i,)) for i in (0, 1)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    out = ["%s: %s" % (engines[i].kind, x) for i, x in enumerate(errors) if x]
    a, b = engines[0].canon(), engines[1].canon()
    if "-v" in sys.argv:
        ev = 0
        for w, v in b:
            print("%s\n      -> %s" % (w, json.dumps(v["answer"] if isinstance(v, dict) and "answer" in v else v)[:400]))
            if isinstance(v, dict) and "tables" in v:
                for x in v["tables"]["events"][ev:]:
                    print("      event%s: %s" % (" (private)" if x["private"] else "", x["msg"][:260]))
                ev = len(v["tables"]["events"])
                print("      ps: %s" % v["ps"])
    steps = 0
    for (wa, va), (wb, vb) in zip(a, b):
        steps += 1
        d = diff(va, vb) if wa == wb else [("step", wa, wb)]
        if d:
            out.append("step %d %s" % (steps, wa) + "".join("\n    %s\n      py : %s\n      new: %s" % (p, str(x)[:600], str(y)[:600]) for p, x, y in d[:12]))
            break       # (what follows is mostly the same difference again)
    if not out and len(a) != len(b):
        out.append("%d steps in one, %d in the other" % (len(a), len(b)))
    for e in engines:
        shutil.rmtree(e.tmp, ignore_errors=True)
    return name, steps, len(a), out


def main():
    args = [x for x in sys.argv[1:] if not x.startswith("-")]
    kinds = ("py", "py2") if "--py" in sys.argv else ("py", "cpp")
    names = args[1:] or list(S)
    bad = 0
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as pool:
        for name, steps, total, out in pool.map(lambda n: run(n, kinds, os.path.join(os.path.abspath(args[0]), "jobs_check")), names):
            print("%s %-14s %d of %d steps" % ("FAIL" if out else "ok  ", name, steps, total), flush=True)
            for o in out:
                print("  " + o)
            bad += bool(out)
    print("%d of %d scenarios differ" % (bad, len(names)))
    sys.exit(bool(bad))


if __name__ == "__main__":
    serve() if "--serve" in sys.argv else main()
