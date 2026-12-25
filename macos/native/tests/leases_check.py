"""Leases, scheduler, reaping, housekeeping, guard, stop requests and the orphan archive: the same scripted sequence of
operations on the Python reference and on the port (leases_check.cpp), each on its own fresh database, compared after every
operation: return value or error, in-memory state, and every database row that changed (ids, pids and times normalised).

    ../../venv/bin/python tests/leases_check.py <leases_check binary> [name ...] [--fuzz N] [--seed S]

Isolated: temp dirs only, no server, no port; signals go only to the `sleep`s started here."""
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import psutil

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.abspath(os.path.join(HERE, "..", "..", ".."))        # the repo: coordinator/ is the reference
TABLES = ("sessions", "jobs", "leases", "flags", "outbox", "events", "capacity", "settings", "kv", "quarantine")


# ============================================================================ the Python side
def drive(path):
    os.environ.update(MLP_HOME=path + ".home", MLP_DB=path, MLP_PORT="7805", MLP_NO_SLEEPWATCH="1")
    os.makedirs(path + ".home", exist_ok=True)
    sys.path.insert(0, REF)
    sys.path.insert(0, os.path.join(REF, "client"))
    import signal
    from coordinator import core as C, lifecycle
    from coordinator.db import DB
    off = [0.0]
    C.now = lambda: time.time() + off[0]
    c = C.Core(DB(path))
    kids, V, was = {}, {}, {}

    def fill(v):
        if isinstance(v, str) and len(v) > 1 and v[0] == "$":
            return V.get(v[1:])
        if isinstance(v, list):
            return [fill(x) for x in v]
        if isinstance(v, dict):
            return C.now() + v["$t"] if "$t" in v else {fill(k): fill(x) for k, x in v.items()}
        return v

    def verdicts():
        leased = {r["job_id"] for r in c.db.q("SELECT job_id FROM leases WHERE status IN ('granted','queued') AND COALESCE(job_id,'') != ''")}
        return [[j["id"], list(lifecycle.orphan_verdict(c, j, c.session(j["session_id"], must=False) if j["session_id"] else None,
                                                        leased, C.now()))] for j in c.db.q("SELECT * FROM jobs ORDER BY rowid")]

    special = {
        "verdicts": verdicts, "sweep_blocked": lambda: lifecycle.sweep_blocked(c, C.now()), "_ago": lifecycle._ago,
        "listen_jobs": lambda: [j["id"] for j in lifecycle.listen_jobs(c)],
        "_job_rss_gb": lambda jid: c._job_rss_gb(c.job(jid)) is not None,
        "_lease_job_alive": lambda lid: c._lease_job_alive(c.db.one("SELECT * FROM leases WHERE id=?", (lid,))),
        "_coop_running": lambda jid: c._coop_running(c.job(jid)), "_nobody_there": lambda jid: c._nobody_there(c.job(jid)),
        "_guard_target": lambda: c._guard_target,
        "_signal_job": lambda jid, r=None: c._signal_job(jid, c._stops.get(jid) or r, 0),
        "progress": lambda *a: c.progress(*a) and None}

    def attr(k, v):
        if k in ("mac_awake", "last_wake_at", "started_at", "auto_archive", "fans"):
            setattr(c, k, v)
        elif k in ("heat", "guard"):
            getattr(c, k)["status"] = v
        elif k == "pending_kaggle":
            c.pending_kaggle.add(v)
        elif k == "frozen":
            c._frozen[v] = {}
        elif k == "unfrozen":
            c._frozen.pop(v, None)
        elif k == "rss":
            c._rss[v[0]] = (C.now(), v[1])
        elif k == "doc_step":
            c._doc_step[v[0]] = (1, v[1])
        elif k == "flag_last":
            c._flag_last[v[0]] = v[1]
        elif k == "drains":
            c._drains_ok = v[0]
            c._drain_seen[v[1]] = (v[2], v[3])
        elif k == "stop":
            c._stops[v[0]].update(v[1])
        elif k == "self":
            c._self_pids[v[0]] = tuple(v[1])
        elif k == "why":
            c._relaunch_why[v] = {"actor": "", "src": "claude", "key": None}
        else:
            raise KeyError(k)

    def run(op):
        k = op["op"]
        if k == "call":
            f = op["f"]
            r = (special.get(f) or getattr(c, f))(*fill(op["a"]))
            if isinstance(r, dict):
                r.pop("server_time", None)
                r.pop("job_token", None)
            if op.get("save"):
                V[op["save"]] = r[op["path"]]
            return None if f in ("schedule", "reap", "guard_tick") else r
        if k == "sql":
            c.db.x(op["q"], fill(op["a"]))
        elif k == "clock":
            off[0] += op["s"]
        elif k == "mac":
            c.mac = dict(c.mac, **op["v"])
        elif k == "set":
            attr(op["k"], fill(op["v"]))
        elif k == "spawn":
            p = subprocess.Popen(op["cmd"], preexec_fn=os.setpgrp if op["group"] else None)
            time.sleep(0.08)
            kids[op["as"]] = p
            V[op["as"]], V[op["as"] + "_t"] = p.pid, C.proc_started(p.pid)
        elif k == "kill":
            os.kill(V[op["p"]], op["sig"])
        elif k == "wait":
            try:
                return kids[op["p"]].wait(5)
            except subprocess.TimeoutExpired:
                return "still there"
        elif k in ("wait_group", "members"):
            pg = c.groups[fill(op["j"])]["pgid"]
            if k == "members":
                return bool(C.group_members(pg))
            for _ in range(100):
                if not C.group_members(pg):
                    return True
                time.sleep(0.05)
            return False
        elif k == "var":
            V[op["k"]] = fill(op["v"])
        elif k == "varq":
            V[op["k"]] = list(c.db.one(op["q"], fill(op["a"])).values())[0]
        else:
            raise KeyError(k)

    def memory():
        m = {"guard": c.guard, "stops": c._stops,
             "groups": {j: [g["pgid"], g["started"], bool(g.get("revoked")), g["child"] is not None] for j, g in c.groups.items()},
             "target": c._target, "asked": sorted(c._guard_asked), "owed": c._owed,
             "bad": c._guard_bad, "good": c._guard_good, "ram": c._guard_ram, "local": sorted(c._lease_local),
             "why": sorted(c._relaunch_why), "kaggle": sorted(c.pending_kaggle), "frozen": sorted(c._frozen),
             "self": sorted(c._self_pids), "rss": sorted(c._rss), "doc_step": sorted(c._doc_step), "flag_last": sorted(c._flag_last),
             "relay": sorted(c.relay_dirty), "history": [list(p) for p in c.mac_history], "dirty": c.dirty}
        c.dirty = False
        return m

    V.update(me=os.getpid(), parent=os.getppid(), mygroup=os.getpgrp())
    print(json.dumps({"t0": C.now(), "pids": [V["me"], V["parent"], V["mygroup"]]}), flush=True)
    for line in sys.stdin:
        op = json.loads(line)
        try:
            res = {"r": run(op)}
        except C.ApiError as e:
            res = {"err": [e.status, e.msg]}
        except (TypeError, ValueError, OverflowError):
            res = {"err": "bad input"}
        except Exception as e:  # noqa
            res = {"err": "exception: %r" % e}
        now_, changed = {}, []
        for t in TABLES:
            for r in c.db.q("SELECT rowid AS rid, * FROM %s ORDER BY rowid" % t):
                key = "%s %s" % (t, r.pop("rid"))
                s = json.dumps(r)
                if was.pop(key, None) != s:
                    changed.append([t, r])
                now_[key] = s
        changed += [[k.split(" ")[0], "deleted"] for k in sorted(was)]
        was.clear()
        was.update(now_)
        print(json.dumps({"op": res, "mem": memory(), "db": changed,
                          "pids": {"pid": V[op["as"]]} if op["op"] == "spawn" else None}, default=list), flush=True)


# ============================================================================ comparison
SKIP = {"job_token", "token_hash", "process_db", "server_time"}
SETS = {"asked", "local", "why", "kaggle", "frozen", "self", "rss", "doc_step", "flag_last", "relay"}      # (sorted by raw id until here)
PIDKEYS = {"pid", "launch_pgid", "waiter_pid", "pgid"}
ID = re.compile(r"\b[a-z]_[0-9a-f]{12}\b")


class Norm:
    def __init__(self, t0):
        self.t0, self.ids, self.pids = t0, {}, {}

    def pid(self, v):
        return self.pids.setdefault(v, "P%d" % (len(self.pids) + 1)) if isinstance(v, int) and v > 1 else v

    def __call__(self, v, key=None):
        if isinstance(v, dict):
            return {self(k): self(x, k) for k, x in v.items() if k not in SKIP}
        if isinstance(v, list):
            v = [self(x) for x in v]
            return sorted(v, key=str) if key in SETS else v
        if isinstance(v, str):
            v = ID.sub(lambda m: self.ids.setdefault(m.group(), "ID%d" % (len(self.ids) + 1)), v)
            return re.sub(r"\bpid (\d+)", lambda m: "pid %s" % self.pid(int(m.group(1))), v)
        if isinstance(v, bool) or v is None:
            return v
        if key in PIDKEYS or key is None and v in self.pids:       # (under another name it is no pid: a process may get the number 180, like wake_grace_s)
            return self.pid(v)
        if abs(v) > 1e8:
            return ("T", v - self.t0)
        return v


def diff(a, b, at=""):
    if isinstance(a, tuple) and isinstance(b, tuple):
        return None if abs(a[1] - b[1]) < 6 else "%s: time %+.2f != %+.2f" % (at, a[1], b[1])
    if type(a) is not type(b):
        return "%s: %r != %r" % (at, a, b)
    if isinstance(a, dict):
        if list(a) != list(b):
            return "%s: keys %s != %s" % (at, list(a), list(b))
        return next((d for d in (diff(a[k], b[k], "%s.%s" % (at, k)) for k in a) if d), None)
    if isinstance(a, list):
        if len(a) != len(b):
            return "%s: %d != %d entries\n   py  %r\n   cpp %r" % (at, len(a), len(b), a, b)
        return next((d for d in (diff(x, y, "%s[%d]" % (at, i)) for i, (x, y) in enumerate(zip(a, b))) if d), None)
    return None if a == b else "%s: %r != %r" % (at, a, b)


def stop_leftover(pid, started):
    """A `sleep` that a test coordinator relaunched and left behind when it ended: an orphan with that pid and start time which
    leads its own group. (Scenarios also register this script, its parent and its group as "groups": never those.)"""
    try:
        if not pid or pid <= 1 or not started or pid in (os.getpid(), os.getppid(), os.getpgrp()):
            return
        p = psutil.Process(pid)
        if abs(p.create_time() - started) < 1 and p.ppid() == 1 and os.getpgid(pid) == pid and "sleep" in " ".join(p.cmdline()):
            os.killpg(pid, 9)
    except (psutil.Error, OSError):
        pass


def check(binary, name, ops, tmp):
    data = "".join(json.dumps(o) + "\n" for o in ops).encode()
    outs = []
    procs = []
    for side, cmd in (("py", [sys.executable, os.path.abspath(__file__), "--drive"]), ("cpp", [binary])):
        path = os.path.join(tmp, "%s.%s.db" % (name, side))
        os.makedirs(path + ".home", exist_ok=True)
        inp = open(path + ".in", "wb+")
        inp.write(data)
        inp.seek(0)
        procs.append(subprocess.Popen(cmd + [path], stdin=inp, stdout=open(path + ".out", "wb"), stderr=open(path + ".err", "wb"),
                                      env=dict(os.environ, TMPDIR=tmp)))
        outs.append(path)
    rc = [p.wait(300) for p in procs]
    a, b = ([json.loads(x) for x in open(p + ".out")] for p in outs)
    if rc != [0, 0] or len(a) != len(ops) + 1 or len(b) != len(ops) + 1:
        return "%s: exit %s, %d and %d answers to %d operations; %s" % (name, rc, len(a), len(b), len(ops),
                                                                        open(outs[1] + ".err").read()[-500:])
    for x in a[1:] + b[1:]:
        for g in x["mem"]["groups"].values():
            stop_leftover(g[0], g[1])
    na, nb = Norm(a[0]["t0"]), Norm(b[0]["t0"])
    for n, z in ((na, a[0]), (nb, b[0])):
        n.pids = {p: "P%d" % i for i, p in reversed(list(enumerate(z["pids"], 101)))}
    errs = 0
    for i, (op, x, y) in enumerate(zip(ops, a[1:], b[1:])):
        for n, z in ((na, x), (nb, y)):
            n(z["pids"])
            z["mem"]["groups"] = {k: {"pgid": g[0], "started": g[1], "revoked": g[2], "child": g[3]} for k, g in z["mem"]["groups"].items()}
        errs += "err" in x["op"]
        x, y = ({k: z[k] for k in ("op", "db", "mem")} for z in (x, y))     # (ids are numbered as they appear: sets last)
        d = diff(na(x), nb(y))
        if d:
            return "%s: op %d %s\n  %s" % (name, i, json.dumps(op)[:300], d)
        if str(x["op"].get("err", "")).startswith("exception") and not op.get("may_fail"):
            return "%s: op %d %s\n  %s" % (name, i, json.dumps(op)[:300], x["op"])
    return (len(ops), errs)


# ============================================================================ scenarios
class S(list):
    """A script; every method appends one operation."""
    def __init__(self):
        super().__init__()
        self.n = 0
        self.mac(cores=10, ram_total_gb=64.0, ram_available_gb=40.0, ram_used_pct=30.0, cpu_pct=5.0, gpu_pct=0, swap_used_mb=100.0,
                 swap_total_mb=1024.0, pressure="normal")
        self.settle()

    def op(self, op, **k):
        self.append(dict(k, op=op))

    def call(self, f, *a, **k):
        self.append(dict(k, op="call", f=f, a=list(a)))

    def mac(self, **v):
        self.op("mac", v=v)

    def set(self, k, v):
        self.op("set", k=k, v=v)

    def settle(self):
        self.set("started_at", {"$t": -3600})
        self.set("last_wake_at", {"$t": -3600})

    def clock(self, s):
        self.op("clock", s=s)

    def sql(self, q, *a):
        self.op("sql", q=q, a=list(a))

    def new(self, prefix):
        self.n += 1
        return "%s%d" % (prefix, self.n)

    def session(self, **k):
        v = self.new("s")
        self.call("register_session", dict({"name": v, "task": "t"}, **k), save=v, path="session_id")
        return "$" + v

    def job(self, sid=None, **k):
        v = self.new("j")
        b = dict({"session_id": sid, "backend": "mac", "label": v, "explanation": "what it is for"}, **k)
        self.call("create_job", {x: y for x, y in b.items() if y is not None}, save=v, path="job_id")
        return "$" + v

    def lease(self, sid, **k):
        v = self.new("l")
        self.call("request_lease", dict({"session_id": sid}, **k), save=v, path="lease_id")
        return "$" + v

    def spawn(self, cmd=("sleep", "300"), group=False):
        v = self.new("p")
        self.op("spawn", cmd=list(cmd), group=group, **{"as": v})
        return "$" + v

    def dead(self):
        p = self.spawn(("true",))
        self.op("wait", p=p[1:])
        return p

    def set_job(self, j, **f):
        self.sql("UPDATE jobs SET %s WHERE id=?" % ",".join(k + "=?" for k in f), *f.values(), j)

    def tick(self, n=1, **s):
        base = dict(cores=10, ram_total_gb=64.0, ram_available_gb=40.0, ram_used_pct=30.0, cpu_pct=5.0, gpu_pct=0, swap_used_mb=100.0,
                    swap_total_mb=1024.0, pressure="normal")
        for _ in range(n):
            self.call("guard_tick", dict(base, **s))


def leases():
    s = S()
    a, b, c = s.session(priority=1), s.session(priority=3, private=True), s.session()
    j = s.job(a)
    cloud = s.job(a, backend="kaggle", resume_cmd="kaggle kernels push -p /tmp/x")
    ended = s.session()
    s.call("end_session", ended)
    done = s.job(a)
    s.call("report_state", done, {"state": "finished"})
    for bad in ({}, {"session_id": "s_nope"}, {"session_id": ended}, {"session_id": a, "backend": "aws"}, {"session_id": a, "job_id": "j_nope"},
                {"session_id": b, "job_id": j}, {"session_id": a, "job_id": done}, {"session_id": a, "job_id": cloud},
                {"session_id": a, "backend": "kaggle", "job_id": j}, {"session_id": a, "cpu_cores": -1}, {"session_id": a, "ram_gb": "x"},
                {"session_id": a, "ram_gb": "nan"}, {"session_id": a, "ram_gb": "inf"}, {"session_id": a, "vram_gb": True},
                {"session_id": a, "est_minutes": []}, {"session_id": a, "est_minutes": {}}, {"session_id": a, "cpu_cores": ""}):
        s.call("request_lease", bad)
    l1 = s.lease(a, cpu_cores="4", ram_gb=" 10 ", job_id=j, est_minutes=30, gpu=1)
    s.lease(a, cpu_cores=11)
    s.lease(a, ram_gb=57)
    s.lease(b, ram_gb=57)
    l2 = s.lease(b, cpu_cores=4, ram_gb=20.5)
    l3 = s.lease(b, cpu_cores=2, ram_gb=10, private=True)
    l4 = s.lease(c, cpu_cores=2.5, ram_gb=1)
    l5 = s.lease(a, cpu_cores=2, ram_gb=0, gpu=True)
    s.call("queue")
    s.call("set_priority", c, 1)
    s.call("set_priority", b, "2")
    s.call("queue")
    s.call("release_lease", "l_nope")
    s.call("release_lease", l1)
    s.call("release_lease", l1)
    s.call("release_lease", l5, "no longer needed")
    s.call("queue")
    s.set("rss", [j, 3.0])
    for x in (l2, l3, l4):
        s.call("release_lease", x)
    s.call("queue")
    # caps, and a cap that is lowered while leases wait
    for patch in ({"max_mac_jobs": 1}, {"max_mac_jobs": 2, "max_cpu_cores": 6}, {"max_cpu_cores": 0, "max_ram_gb": 12.5}, {"mac_gpu_slots": 0}):
        s.call("update_settings", patch)
        s.lease(a, cpu_cores=3, ram_gb=5, gpu=True)
        s.lease(a, cpu_cores=4, ram_gb=5)
        s.lease(b, cpu_cores=7, ram_gb=9)
        s.lease(b, cpu_cores=1, ram_gb=13, private=True)
        s.lease(c, cpu_cores=1, ram_gb=5)
        s.call("queue")
    s.call("update_settings", {"max_mac_jobs": 0, "max_ram_gb": 0, "mac_gpu_slots": 2})
    s.call("update_settings", {"backends": {"mac": False}})
    s.lease(a, cpu_cores=1)
    s.call("schedule")
    s.call("update_settings", {"backends": {"mac": True}})
    s.set("heat", "over")
    s.call("schedule")
    s.set("heat", "ok")
    s.set("guard", "tripped")
    s.call("schedule")
    s.set("guard", "ok")
    s.mac(ram_available_gb=200.0, ram_total_gb=256.0, cores=64)
    s.call("schedule")
    s.call("queue")
    return s


def cloud():
    s = S()
    a, b = s.session(), s.session(private=True)
    s.call("set_capacity", {"backend": "kaggle", "weekly_quota_left_h": 0.25})
    s.call("release_lease", s.lease(a, backend="kaggle", gpu=True))
    s.call("update_settings", {"max_ram_gb": 12.5})
    held = [s.lease(a, ram_gb=5), s.lease(b, ram_gb=9)]
    for x in held:
        s.call("release_lease", x)
    s.sql("DELETE FROM capacity")
    l1 = s.lease(a, backend="kaggle", gpu=True, est_minutes=600)
    s.lease(a, backend="kaggle")
    s.call("set_capacity", {"backend": "kaggle", "gpu_count": "2", "weekly_quota_left_h": "12.5", "session_id": a})
    l2 = s.lease(a, backend="kaggle", gpu=True, est_minutes=200)
    l3 = s.lease(a, backend="kaggle", gpu=True)
    s.call("release_lease", l1)
    s.lease(b, backend="kaggle", gpu=True, est_minutes=60)
    s.clock(1805)
    s.call("set_capacity", {"backend": "kaggle", "gpu_count": 3, "weekly_quota_left_h": 9, "session_id": b, "private": True})
    s.call("schedule")
    s.lease(a, backend="kaggle", gpu=True, est_minutes=100)
    s.call("set_capacity", {"backend": "kaggle", "weekly_quota_left_h": "lots", "gpu_count": 1.5})
    s.call("schedule")
    for n in (0, -1, "0", None, 1):
        s.call("set_capacity", {"backend": "colab", "gpu_count": n, "session_id": a})
        s.lease(a, backend="colab", gpu=True)
        s.call("schedule")
    s.call("queue")
    for caps in ({"kaggle": {"gpu_count": 1}}, {}, {"kaggle": None}, {"kaggle": {"weekly_quota_left_h": 0.5, "gpu_count": 9}}):
        s.call("_can_grant", {"id": "x", "backend": "kaggle", "gpu": True, "est_minutes": 90},
               [{"id": "y", "backend": "kaggle", "gpu": True, "est_minutes": None, "granted_at": None}], caps)
    s.call("update_settings", {"backends": {"colab": False}})
    s.lease(a, backend="colab")
    s.call("schedule")
    for x in (l2, l3):
        s.call("release_lease", x)
    return s


def claims():
    s = S()
    a, b = s.session(), s.session()
    base = dict(managed_command=True)
    alive, dead = s.spawn(), s.dead()
    j1, j2, j3, j4, j5 = (s.job(a, private=i == 3, **base) for i in range(5))
    l1 = s.lease(a, job_id=j1, cpu_cores=8, waiter_pid=alive, claim_required=True)
    l2 = s.lease(a, job_id=j2, cpu_cores=8, waiter_pid=alive, claim_required=True)
    for l, body in ((l1, {}), (l1, {"waiter_pid": "1"}), (l1, {"waiter_pid": alive, "session_id": b, "job_id": j1}), ("l_nope", {}),
                    (l1, {"waiter_pid": alive, "session_id": a, "job_id": j2}), (l2, {"waiter_pid": alive, "session_id": a, "job_id": j2})):
        s.call("claim_lease", l, body)
    ok = {"waiter_pid": alive, "session_id": a, "job_id": j1}
    s.call("request_pause", j1)
    s.call("claim_lease", l1, ok)
    s.call("queue")
    s.call("request_resume", j1)
    s.call("schedule")
    s.call("claim_lease", l1, ok)
    s.call("claim_lease", l1, ok)
    s.call("schedule")
    s.call("request_pause", j1)
    s.call("claim_lease", l1, ok)
    s.call("request_resume", j1)
    s.call("request_pause", j2)
    s.call("schedule")
    s.call("release_lease", l1)
    s.call("queue")
    s.call("request_resume", j2)
    s.call("schedule")
    s.call("cancel", j2)
    s.call("claim_lease", l2, {"waiter_pid": alive, "session_id": a, "job_id": j2})
    # dead launchers: queued, granted and not claimed, granted and claimed, paused, with a worker, with a second lease
    l3 = s.lease(a, job_id=j3, cpu_cores=9, waiter_pid=alive, claim_required=True)
    l4 = s.lease(a, job_id=j4, cpu_cores=9, waiter_pid=alive, claim_required=True)
    l5 = s.lease(a, job_id=j5, cpu_cores=9, waiter_pid=alive, claim_required=True)
    s.sql("UPDATE leases SET waiter_started=waiter_started-5 WHERE id=?", l4)
    s.call("schedule")
    s.call("request_pause", j5)
    s.sql("UPDATE leases SET waiter_pid=?, waiter_started=5 WHERE id=?", dead, l5)
    s.call("schedule")
    s.sql("UPDATE leases SET waiter_started=waiter_started-5 WHERE id=?", l3)
    s.call("claim_lease", l3, {"waiter_pid": alive, "session_id": a, "job_id": j3})
    s.set_job(j3, reported=1)
    s.call("schedule")
    s.set_job(j3, reported=0)
    s.lease(a, job_id=j3, cpu_cores=1)
    s.call("schedule")
    s.sql("UPDATE leases SET status='released' WHERE job_id=? AND id!=?", j3, l3)
    s.call("schedule")
    j6 = s.job(a, **base)
    l6 = s.lease(a, job_id=j6, cpu_cores=1, waiter_pid=alive)        # no claim asked for: a grant is protected
    s.sql("UPDATE leases SET waiter_started=waiter_started-5 WHERE id=?", l6)
    s.call("schedule")
    for w in (0, -3, 1, True, "77", 2 ** 31):
        s.lease(a, job_id=j6, waiter_pid=w, claim_required=1)
    s.op("kill", p=alive[1:], sig=9)
    s.op("wait", p=alive[1:])
    s.call("schedule")
    return s


def reaping():
    s = S()
    a, b, c, d = s.session(), s.session(private=True), s.session(), s.session()
    p = s.spawn()
    j1, j2, j3 = s.job(a, pid=p), s.job(a), s.job(b)
    k = s.job(c, backend="kaggle", resume_cmd="x")
    l = [s.lease(a, job_id=j1, cpu_cores=1), s.lease(a, job_id=j2, cpu_cores=1), s.lease(a, cpu_cores=1), s.lease(b, job_id=j3, cpu_cores=1),
         s.lease(b, cpu_cores=20), s.lease(c, job_id=k, backend="kaggle"), s.lease(d, cpu_cores=1, private=True), s.lease(d, cpu_cores=9)]
    s.call("reap")
    s.clock(100)
    s.call("heartbeat", d, {})
    s.clock(25)
    s.set("last_wake_at", {"$t": -60})
    s.call("reap")
    s.settle()
    s.call("reap")
    for x in l:
        s.call("_lease_job_alive", x)
    s.call("reap")
    s.clock(130)
    s.call("reap")
    s.call("heartbeat", a, {"holding": "x"})
    s.call("end_session", a)
    s.call("reap")
    s.op("kill", p=p[1:], sig=9)
    s.op("wait", p=p[1:])
    s.call("reap")
    # leases without a session, a held relaunch, Kaggle re-push
    j4 = s.job(None)
    s.sql("INSERT INTO leases (id, job_id, backend, status, created_at) VALUES ('l_00000000000a',?,'mac','granted',?)", j4, {"$t": 0})
    s.sql("INSERT INTO leases (id, session_id, job_id, backend, status, created_at) VALUES ('l_00000000000b','s_gone',?,'mac','queued',?)", j4, {"$t": 0})
    s.call("reap")
    s.clock(200)
    s.call("reap")
    s.set_job(k, state="resuming", desired="running", relaunch_lease=l[5], dispatched_gen=1, launch_gen=2)
    s.call("_lease_job_alive", l[5])
    s.set_job(k, dispatched_gen=2)
    s.call("_lease_job_alive", l[5])
    s.clock(2000)
    s.call("_lease_job_alive", l[5])
    s.set("drains", [2, k, {"$t": -20}, {"$t": -10}])
    s.settle()
    s.call("_lease_job_alive", l[5])
    s.call("reap")
    s.set_job(k, relaunch_wait=1)
    s.call("_lease_job_alive", l[5])
    s.set_job(k, relaunch_wait=0, presumed_gone=1)
    s.call("reap")
    s.set("mac_awake", False)
    s.call("reap")
    return s


def housekeeping():
    s = S()
    day = 86400
    a, b, c, d = (s.session() for _ in range(4))
    j, k = s.job(a), s.job(b)
    s.call("add_note", c, "hello")
    s.sql("UPDATE sessions SET status='stale', last_heartbeat=? WHERE id IN (?,?,?)", {"$t": -day - 60}, a, c, d)
    s.sql("UPDATE sessions SET status='ended', ended_at=?, last_heartbeat=? WHERE id=?", {"$t": -15 * day}, {"$t": -16 * day}, b)
    s.set_job(k, state="finished")
    for i, (table, col, days) in enumerate((("outbox", "delivered_at", 14), ("flags", "resolved_at", 90))):
        for dt in (-60, 60):
            s.sql("INSERT INTO %s (session_id, created_at, %s) VALUES (?,?,?)" % (table, col), a, 5, {"$t": -days * day + dt})
    for i, (st, rel, cre) in enumerate((("released", -31, -40), ("released", -29, -40), ("refused", None, -31), ("refused", None, -29),
                                        ("queued", None, -50), ("granted", None, -50))):
        s.sql("INSERT INTO leases (id, session_id, backend, status, released_at, created_at) VALUES (?,?,'mac',?,?,?)", "l_00000000000%d" % i, b, st,
              {"$t": rel * day} if rel else None, {"$t": cre * day})
    for sid in (a, b, "s_none", None):
        s.sql("INSERT INTO outbox (session_id, kind, payload, created_at) VALUES (?,'note','{}',?)", sid, {"$t": -20 * day})
        s.sql("INSERT INTO flags (job_id, rule, key, created_at) VALUES (?,'silent','x',5)", k if sid else j)
    s.sql("INSERT INTO flags (job_id, rule, key, created_at) VALUES (?,'lingering','x',5)", k)
    s.sql("INSERT INTO quarantine (job_id, created_at) VALUES ('x',?), ('y',?)", {"$t": -31 * day}, {"$t": -29 * day})
    s.set("doc_step", ["old", {"$t": -day - 9}])
    s.set("doc_step", ["new", {"$t": -9}])
    s.set("flag_last", ["old", {"$t": -3700}])
    s.set("flag_last", ["new", {"$t": -3500}])
    s.set("rss", [j, 1.5])
    s.call("housekeeping")
    s.call("housekeeping")
    s.call("housekeeping", True)
    s.clock(61)
    s.call("housekeeping", True)
    s.clock(3600)
    s.sql("UPDATE sessions SET status='stale', last_heartbeat=5 WHERE id=?", d)
    s.call("housekeeping")
    s.call("housekeeping", True)
    return s


STUBBORN = ("sh", "-c", "trap '' TERM; while :; do sleep 0.2; done")


def guard_group():
    """A process group started for the job: asked -> SIGTERM -> SIGKILL, one at a time, and a relaunch afterwards."""
    s = S()
    a, b = s.session(priority=3), s.session(priority=1)
    s.tick(2)
    jobs = []
    for i, (sid, cmd) in enumerate(((a, STUBBORN), (a, ("sleep", "300")), (b, ("sleep", "300")))):
        p = s.spawn(cmd, group=True)
        j = s.job(sid, pid=p, self_pid=True, self_pgid=True, private=i == 1)
        s.lease(sid, job_id=j, cpu_cores=1, ram_gb=2)
        jobs.append((j, p))
    grown = dict(swap_used_mb=300.0)
    s.tick(1, **grown)
    s.tick(1)
    s.tick(2, **grown)
    s.call("_guard_target")
    s.call("_signal_job", jobs[1][0])
    s.lease(b, cpu_cores=1)
    s.clock(40)
    s.tick(1, **grown)
    s.op("members", j=jobs[1][0])
    s.clock(6)
    s.tick(1)                                       # not a bad sample: revoked, and the trip is over
    s.tick(3, **grown)
    s.clock(46)
    s.tick(1, **grown)                              # SIGTERM to the newest job of the least important session
    s.op("wait", p=jobs[1][1][1:])
    s.tick(2, **grown)
    s.tick(1, **dict(grown, swap_used_mb=500.0))
    s.tick(2, swap_used_mb=500.0)                   # (new growth) the stubborn one is asked
    s.call("_guard_target")
    s.clock(46)
    s.tick(1, swap_used_mb=500.0)
    s.op("members", j=jobs[0][0])
    s.clock(30)
    s.tick(1, swap_used_mb=500.0)
    s.call("request_resume", jobs[0][0])            # owed: it has had its SIGTERM
    s.clock(31)
    s.tick(1, swap_used_mb=500.0)
    s.op("wait", p=jobs[0][1][1:])
    s.tick(3, swap_used_mb=500.0)
    s.tick(3, swap_used_mb=90.0)
    s.call("request_resume", jobs[1][0])
    s.call("check_jobs")
    s.op("kill", p=jobs[2][1][1:], sig=9)
    s.op("wait", p=jobs[2][1][1:])
    s.call("check_jobs")
    s.tick(1)
    return s


def guard_pid():
    """mlp.py's own pid: only that process, only while it is the same one."""
    s = S()
    a = s.session()
    s.call("update_settings", {"guard_mode": "strict"})
    s.sql("INSERT INTO kv (key, value) VALUES ('swap_baseline_mb', '500.5')")
    s.tick(1, swap_used_mb=0)
    p1, p2, p3 = s.spawn(), s.spawn(), s.spawn(STUBBORN)     # (p3 outlives the SIGTERM: the event says what is seen right after it)
    j1 = s.job(a, resume_cmd="true")
    s.call("report_state", j1, {"state": "running", "pid": p1, "self_pid": True})
    s.call("progress", j1, {"step": 5, "total_steps": 100})
    j2 = s.job(a)                                   # a pid registered by hand: never signalled
    s.call("report_state", j2, {"state": "running", "pid": p2})
    s.lease(a, job_id=j1, cpu_cores=2, ram_gb=3)
    bad = dict(swap_used_mb=1.5, pressure="critical")
    s.tick(2, **bad)
    s.call("inbox", a)
    s.clock(46)
    s.tick(1, **bad)
    s.tick(2, **bad)
    s.call("_signal_job", j2)
    s.clock(46)
    s.tick(1, **bad)
    s.op("wait", p=p1[1:])
    s.tick(2, **bad)
    s.tick(1, swap_used_mb=0, pressure="warn")
    s.tick(2, swap_used_mb=0)
    # another process attaches to a job that is asked to stop; a reused pid; a job that exited but whose process stays
    j3 = s.job(a, resume_cmd="true")
    s.call("report_state", j3, {"state": "running", "pid": p2, "self_pid": True})
    s.tick(2, **bad)
    s.clock(30)
    s.call("report_state", j3, {"state": "running", "pid": p3, "self_pid": True})
    s.clock(16)
    s.tick(2, **bad)
    s.call("_signal_job", j3)
    s.set_job(j3, pid_started=5.0)
    s.call("_signal_job", j3)
    s.tick(1, **bad)
    s.set_job(j3, stop_gen=77)
    s.call("_signal_job", j3)
    s.tick(1, **bad)
    s.tick(2, swap_used_mb=0)
    s.call("report_state", j3, {"state": "running", "pid": p3, "self_pid": True})
    s.tick(2, **bad)
    s.call("report_state", j3, {"state": "paused", "exited": True, "process_alive": True, "reason": "guard"})
    s.clock(46)
    s.tick(1, **bad)
    s.clock(61)
    s.tick(1, **bad)
    s.op("wait", p=p3[1:])
    s.tick(2, **bad)
    s.tick(2, swap_used_mb=0)
    s.op("kill", p=p2[1:], sig=9)
    s.op("wait", p=p2[1:])
    return s


def guard_never():
    """What may never be signalled: the coordinator, its parent, its group, a reused pid, a request that is not this one."""
    s = S()
    a = s.session(priority=3)
    s.tick(1)
    grown = dict(swap_used_mb=300.0)
    for who in ("$me", "$parent", "$mygroup"):
        j = s.job(a, resume_cmd="true")
        s.call("report_state", j, {"state": "running", "pid": who, "self_pid": True, "self_pgid": who == "$mygroup"})
        if who == "$me":        # (below the other two is the whole test run: while a `ps` runs there, which belongs to root, nothing can be measured, and the two sides look at different moments)
            s.call("_job_rss_gb", j)
        s.tick(2, **grown)
        s.call("_signal_job", j)
        s.clock(46)
        s.tick(2, **grown)
        s.call("report_state", j, {"state": "paused", "exited": True})
        s.tick(2, **grown)
        s.tick(2, swap_used_mb=300.0 - 150)
    p, q = s.spawn(), s.spawn(group=True)
    j, k = s.job(a), s.job(a)
    s.call("report_state", j, {"state": "running", "pid": p, "self_pid": True})
    s.call("report_state", k, {"state": "running", "pid": q, "self_pid": True, "self_pgid": True})
    s.call("_job_rss_gb", j)
    s.tick(2, swap_used_mb=900.0)
    s.set_job(j, exit_after_save=1, desired="paused", stop_gen=4, state="pausing")
    s.op("varq", k="pt", q="SELECT pid_started FROM jobs WHERE id=?", a=[j])
    r = {"gen": 4, "kind": "pid", "pid": p, "started": "$pt"}
    s.call("_signal_job", j, r)
    for x in ({"gen": 5}, {"pid": q}, {"kind": "group"}, {"started": 5.0}, {"started": None}, {"kind": None, "pid": 0, "started": None}):
        s.call("_signal_job", j, dict(r, **x))
    s.set("self", [j, [p, 5.0]])                    # the pid was given out again
    s.set_job(j, pid_started=5.0)
    s.call("_signal_job", j, dict(r, started=5.0))
    s.set("self", [j, [p, None]])
    s.set_job(j, pid_started=None)
    s.call("_signal_job", j, dict(r, started=None))
    for x in (1, 0, -1):
        s.set("self", [j, [x, 5.0]])
        s.set_job(j, pid=x, pid_started=5.0)
        s.call("_signal_job", j, dict(r, pid=x, started=5.0))
    s.set("self", [j, [p, "$pt"]])
    s.set_job(j, pid=p, pid_started="$pt", exited=1)
    s.call("_signal_job", j, r)
    s.set_job(j, desired="running")
    s.call("_signal_job", j, r)
    s.set_job(j, state="finished")
    s.call("_signal_job", j, r)
    s.call("_signal_job", "j_nope", r)
    # still there after SIGKILL (pretended), once for a job that never had a signal sent
    s.call("_signal_job", k)
    s.set("stop", [k, {"stage": "kill", "at": {"$t": -11}}])
    s.tick(3, swap_used_mb=900.0)
    # the process goes while the trip ends
    s.tick(2, swap_used_mb=100.0)
    s.call("request_resume", k)
    s.call("report_state", k, {"state": "running", "pid": q, "self_pid": True, "self_pgid": True})
    s.tick(2, swap_used_mb=900.0)
    s.op("kill", p=q[1:], sig=9)
    s.op("wait", p=q[1:])
    s.tick(2, swap_used_mb=100.0)
    s.op("kill", p=p[1:], sig=9)
    s.op("wait", p=p[1:])
    return s


def guard_coop():
    """Jobs without a process on record: their session is told, a quiet session is given up on, growth is accepted."""
    s = S()
    a, b, c = s.session(), s.session(priority=3), s.session()
    s.tick(1)
    j1, j2, j3, j4 = s.job(a), s.job(b), s.job(None, private=True), s.job(c)
    s.call("report_state", j1, {"state": "running"})
    s.call("report_state", j4, {"state": "running"})
    grown = dict(swap_used_mb=400.0)
    s.tick(2, **grown)
    for j in (j1, j2, j3):
        s.call("_coop_running", j)
        s.call("_nobody_there", j)
    s.call("inbox", b)
    s.tick(2, **grown)
    s.clock(46)
    s.tick(3, **grown)
    s.clock(46)
    s.tick(2, **grown)
    s.call("heartbeat", a, {})
    s.call("heartbeat", c, {"keepalive": True})
    s.clock(130)
    s.call("heartbeat", c, {})
    s.tick(2, **grown)
    s.call("reap")
    s.clock(600)
    s.tick(3, **grown)
    s.call("report_state", j4, {"state": "paused", "exited": True})
    s.tick(4, **grown)
    s.tick(2, swap_used_mb=600.0)
    s.tick(2)
    # told, and the trip ends before anybody has fetched it: withdrawn; fetched: stays paused
    d = s.session()
    j5, j6 = s.job(d), s.job(d)
    s.call("report_state", j6, {"state": "running"})
    s.tick(2, swap_used_mb=900.0)
    s.tick(2)
    s.tick(2, swap_used_mb=900.0)
    s.call("heartbeat", d, {})
    s.tick(2)
    s.call("request_resume", j6)
    s.call("request_resume", j5)
    s.call("request_pause", j5)
    s.tick(2, swap_used_mb=900.0)
    s.call("request_pause", j6)
    s.tick(2)
    s.call("end_session", d)
    s.tick(4, swap_used_mb=950.0)
    return s


def guard_ram():
    """Hysteresis of a trip about free RAM, the Resume that waits for its end, a frozen job without a resume command."""
    s = S()
    a = s.session()
    p, p2 = s.spawn(group=True), s.spawn(group=True)
    j = s.job(a, pid=p, self_pid=True, self_pgid=True, resume_cmd="true")
    fz = s.job(a, pid=p2, self_pid=True, self_pgid=True)
    s.set("frozen", fz)
    low = dict(ram_available_gb=5.0)
    s.tick(1, ram_available_gb=9.0)
    s.tick(1, **low)
    s.tick(1, ram_available_gb=8.5)
    s.tick(2, **low)
    s.tick(1, **low)
    s.lease(a, cpu_cores=1, ram_gb=1)
    s.call("request_resume", j)
    s.call("request_resume", fz)
    s.tick(2, ram_available_gb=8.5)
    s.tick(2, ram_available_gb=9.5)
    s.tick(1, ram_available_gb=8.5)
    s.tick(4, ram_available_gb=9.5)
    s.set("unfrozen", fz)
    # Resume after the job has gone during the trip
    s.tick(2, **low)
    s.call("request_resume", j)
    s.clock(46)
    s.tick(1, **low)
    s.op("wait", p=p2[1:])
    s.tick(1, **low)
    s.tick(1, **low)
    s.clock(46)
    s.tick(1, **low)
    s.op("kill", p=p[1:], sig=9)
    s.op("wait", p=p[1:])
    s.tick(2, **low)
    s.clock(20)
    s.tick(4)
    s.call("check_jobs")
    return s


def user_stop():
    s = S()
    a = s.session()
    ps = [s.spawn(group=True) for _ in range(3)] + [s.spawn(STUBBORN, group=True)]
    js = [s.job(a, pid=p, self_pid=True, self_pgid=True, resume_cmd="true") for p in ps]
    for j in js[:2]:
        s.lease(a, job_id=j, cpu_cores=1)
    s.call("request_stop", js[0])
    s.op("wait", p=ps[0][1:])
    s.tick(1)
    s.call("request_stop", js[1])
    s.op("wait", p=ps[1][1:])
    s.call("cancel", js[1])
    s.tick(1)
    s.call("request_stop", js[2])
    s.call("request_resume", js[2])
    s.op("wait", p=ps[2][1:])
    s.tick(2)
    s.call("request_stop", js[3])
    s.call("request_resume", js[3])
    s.clock(31)
    s.tick(1)                                       # resumed: nothing more is sent
    s.op("members", j=js[3])
    s.call("request_stop", js[3])
    s.tick(1)
    s.clock(31)
    s.tick(1)
    s.op("wait", p=ps[3][1:])
    s.clock(11)
    s.tick(2)
    byhand = s.spawn()
    j = s.job(a, private=True)
    s.call("report_state", j, {"state": "running", "pid": byhand})
    s.call("request_stop", j)
    s.tick(1)
    s.call("request_stop", s.job(a))
    s.op("kill", p=byhand[1:], sig=9)
    s.op("wait", p=byhand[1:])
    s.tick(2)
    return s


def corners():
    s = S()
    a, b = s.session(priority=3), s.session()
    s.tick(66)
    s.set("rss", ["x", 1.0])
    grown, more = dict(swap_used_mb=300.0), dict(swap_used_mb=700.0)
    # frozen in place by Pause: the stop has to wake it, or it never runs its SIGTERM handler
    ps = [s.spawn(group=True) for _ in range(2)] + [s.spawn(STUBBORN, group=True) for _ in range(3)]
    js = [s.job(b, pid=p, self_pid=True, self_pgid=True, resume_cmd="true") for p in ps]
    s.lease(b, job_id=js[0], cpu_cores=1, ram_gb=1)
    s.clock(200)
    s.call("_lease_job_alive", "$l%d" % s.n)
    for i in (0, 1):
        s.call("request_pause", js[i])
        s.set_job(js[i], last_checkpoint_at={"$t": -130})
    s.call("request_stop", js[0])
    s.op("wait", p=ps[0][1:])
    s.tick(1)
    s.sql("UPDATE jobs SET session_id=? WHERE id=?", a, js[1])
    s.tick(2, **grown)
    s.clock(46)
    s.tick(1, **grown)
    s.op("wait", p=ps[1][1:])
    s.tick(2, **grown)
    s.tick(2)
    # the same for mlp.py's own process: frozen when it does not confirm a Pause
    p = s.spawn()
    j = s.job(b)
    s.call("report_state", j, {"state": "running", "pid": p, "self_pid": True})
    s.call("request_pause", j)
    s.clock(95)
    s.set("fans", {"at": {"$t": 0}, "fans": [{"rpm": 2000, "max": 7000}, {"rpm": 2600, "max": 7000}, {"rpm": 2100, "max": None}], "thermal": None, "ok": True})
    s.tick(1)
    s.call("check_jobs")
    s.call("request_stop", j)
    s.op("wait", p=p[1:])
    s.tick(1)
    # Stop, then Cancel while it is still there
    s.call("request_stop", js[2])
    s.call("cancel", js[2])
    s.clock(31)
    s.tick(1)
    s.op("wait", p=ps[2][1:])
    s.tick(1)
    # force-stopped in one trip, still there in the next one, which waits for it and asks nobody else
    s.sql("UPDATE jobs SET session_id=? WHERE id=?", a, js[3])
    s.tick(2, **more)
    s.clock(46)
    s.tick(1, **more)
    s.tick(2)
    s.tick(3, **more)
    s.call("_guard_target")
    s.clock(61)
    s.tick(1, **more)
    s.op("wait", p=ps[3][1:])
    s.tick(2, **more)
    s.tick(2)
    # the process it was asked through ends, and another one has attached before the next sample
    p, q, r = s.spawn(), s.spawn(), s.spawn()
    j = s.job(a)
    s.call("report_state", j, {"state": "running", "pid": p, "self_pid": True})
    s.tick(2, **more)
    s.op("kill", p=p[1:], sig=9)
    s.op("wait", p=p[1:])
    s.call("report_state", j, {"state": "running", "pid": q, "self_pid": True})
    s.tick(1, **more)
    s.tick(2)
    # no start time: never signalled, neither at first nor later
    k = s.job(a)
    s.call("report_state", k, {"state": "running", "pid": r, "self_pid": True})
    for stage in (None, "term"):
        s.set("self", [k, [r, None]])
        s.set_job(k, pid_started=None)
        s.tick(2, **more)
        if stage:
            s.set("stop", [k, {"stage": stage, "at": {"$t": 0}}])
        s.clock(61)
        s.tick(2, **more)
        s.tick(2)
    s.call("report_state", k, {"state": "running", "pid": r, "self_pid": True})
    l = s.lease(a, job_id=k, cpu_cores=1)
    s.call("report_state", k, {"state": "needs_relaunch", "exited": True, "process_alive": True})
    s.sql("UPDATE leases SET status='granted' WHERE id=?", l)
    s.call("_lease_job_alive", l)
    s.call("reap")
    s.set_job(k, state="finished", linger_since=None)
    s.call("_lease_job_alive", l)
    # a dead launcher, but the job is not a plain waiting one
    m, w = s.job(a, managed_command=True), s.dead()
    x = s.lease(a, job_id=m, waiter_pid=w, claim_required=True)
    s.sql("UPDATE leases SET waiter_started=5 WHERE id=?", x)
    s.set_job(m, managed_command=0)
    s.call("schedule")
    s.set_job(m, managed_command=1, state="resuming")
    s.call("schedule")
    s.set_job(m, state="running", cancel_requested=1)
    s.call("claim_lease", x, {"waiter_pid": w, "session_id": a, "job_id": m})
    s.call("report_state", m, {"state": "running", "pid": ps[4], "self_pid": True, "self_pgid": True})
    s.set_job(m, cancel_requested=0, reported=0, launch_pgid=None, pid=None)
    s.call("schedule")
    n = s.job(None)
    s.sql("UPDATE jobs SET session_id='s_gone', created_at=5, updated_at=5, last_progress_at=NULL, running_since=NULL WHERE id=?", n)
    s.sql("UPDATE sessions SET status='ended', ended_at=NULL, last_heartbeat=NULL WHERE id=?", b)
    s.set_job(js[0], updated_at=5, last_progress_at=5, created_at=5, running_since=5, paused_at=5, ended_at=5, last_checkpoint_at=5)
    s.settle()
    s.call("verdicts")
    s.call("archive_orphans", True)
    for p in (ps[4], q, r):
        s.op("kill", p=p[1:], sig=9)
        s.op("wait", p=p[1:])
    return s


def relaunched():
    """Our own children: resume_cmd started by the coordinator, stopped by the guard as a group, the leader gone before a member."""
    s = S()
    a = s.session(cwd="/tmp")
    s.tick(1)
    js = [s.job(a, resume_cmd=c, cwd="/tmp") for c in ("sleep 300 & exec sleep 300", "sleep 300 & exit 0", "trap '' TERM; while :; do sleep 0.2; done")]
    for j in js:
        s.call("report_state", j, {"state": "paused", "exited": True})
        s.call("request_resume", j)
        s.clock(1)
        s.call("schedule")
    s.op("wait", p=s.spawn(("sleep", "0.5"))[1:])
    s.call("check_jobs")
    s.call("_job_rss_gb", js[0])
    for j in js:
        s.call("report_state", j, {"state": "running"})
    grown = dict(swap_used_mb=300.0)
    for _ in range(3):
        s.tick(2, **grown)
        s.call("_guard_target")
        s.clock(46)
        s.tick(1, **grown)
        s.op("wait", p=s.spawn(("sleep", "0.3"))[1:])
        s.tick(1, **grown)
        s.clock(61)
        s.tick(1, **grown)
        s.op("wait", p=s.spawn(("sleep", "0.3"))[1:])
        s.clock(11)
        s.tick(2, **grown)
    s.tick(2)
    s.call("check_jobs")
    s.sql("UPDATE jobs SET cancel_requested=0")
    for j in js:
        s.call("request_stop", j)
        s.op("wait", p=s.spawn(("sleep", "0.4"))[1:])
    s.tick(1)
    s.clock(31)
    s.tick(1)
    s.op("wait", p=s.spawn(("sleep", "0.5"))[1:])
    s.tick(2)
    s.call("check_jobs")
    return s


def archive():
    s = S()
    old, day = -3 * 86400, 86400
    ended, stale, live, quiet = s.session(), s.session(), s.session(), s.session()
    s.sql("UPDATE sessions SET status='ended', ended_at=?, last_heartbeat=? WHERE id=?", {"$t": old}, {"$t": old}, ended)
    s.sql("UPDATE sessions SET status='stale', last_heartbeat=? WHERE id=?", {"$t": -2 * day}, stale)
    s.sql("UPDATE sessions SET status='stale', last_heartbeat=? WHERE id=?", {"$t": -3600}, quiet)
    alive, gone = s.spawn(group=True), s.dead()
    t = {"created_at": {"$t": old}, "updated_at": {"$t": old}, "last_progress_at": {"$t": old}, "running_since": None}

    def j(sid, backend="mac", age=0, **f):
        x = s.job(sid, backend=backend, resume_cmd="x")
        s.set_job(x, **dict(t, **f))
        return x
    base = dict(state="needs_relaunch", exited=1, presumed_gone=1, step=5)
    jobs = [j(ended, **base), j(ended, **dict(base, state="paused", desired="paused", reason="guard")), j(stale, **base), j(live, **base),
            j(quiet, **base), j(None, **base), j(None, **dict(base, pid=gone, pid_started=5.0)), j(ended, **dict(base, pid=alive)),
            j(ended, **dict(base, pid=alive, pid_started=5.0)), j(ended, **dict(base, launch_pgid=alive)), j(ended, **dict(base, relaunch_wait=1)),
            j(ended, **dict(base, resume_owed=1)), j(ended, **dict(base, fresh_pending=1, exited=0)), j(ended, **dict(base, restored_at={"$t": -day})),
            j(ended, state="running", exited=0), j(live, state="running", exited=0), j(ended, state="pausing", desired="paused", exited=0),
            j(ended, state="paused", desired="paused", reason="sleep", exited=1), j(ended, "kaggle", state="needs_relaunch", exited=1, released=1),
            j(ended, "kaggle", state="needs_relaunch", exited=1, released=0), j(ended, "colab", state="paused", desired="paused", presumed_gone=1),
            j(ended, "colab", state="paused", desired="paused", exited=1, released=1, private=1), j(ended, "kaggle", dispatched_gen=1, launch_gen=2, state="paused"),
            j(ended, **dict(base, pid=alive, pid_started="$%s_t" % alive[1:])), j(ended, **dict(base, pid=alive, linger_since={"$t": old})),
            j(ended, "kaggle", **dict(base, released=1)), j(ended, "kaggle", **dict(base, released=1, updated_at={"$t": -100000}))]
    s.set("why", jobs[2])
    s.lease(live, job_id=jobs[3])
    s.call("verdicts")
    s.sql("UPDATE leases SET status='released'")
    s.call("archive_orphans", True)
    s.call("verdicts")
    s.set("drains", [2, jobs[20], {"$t": -20}, {"$t": -10}])
    s.set("drains", [2, jobs[18], {"$t": -20}, {"$t": -10}])
    s.call("verdicts")
    s.sql("INSERT INTO outbox (session_id, kind, payload, created_at) VALUES (?,'command',json_object('kind','relaunch','job_id',?),5)", ended, jobs[0])
    s.sql("INSERT INTO outbox (session_id, kind, payload, created_at) VALUES (?,'command',json_object('kind','cancel','job_id',?),5)", ended, jobs[0])
    s.sql("INSERT INTO flags (job_id, rule, key, created_at) VALUES (?,'silent','x',5)", jobs[0])
    for k, v in (("mac_awake", False), ("last_wake_at", {"$t": -60}), ("guard", "tripped"), ("heat", "over")):
        s.set("guard", "ok")
        s.set(k, v)
        s.call("sweep_blocked")
        s.call("archive_orphans")
        if k == "mac_awake":
            s.set(k, True)
        s.settle()
    s.set("guard", "ok")
    s.set("heat", "ok")
    s.set("auto_archive", False)
    s.call("reap")
    s.set("auto_archive", True)
    s.call("reap")
    s.call("listen_jobs")
    for i, x in enumerate(jobs):
        s.call("restore_archived", x, *([] if i % 3 else ["agent"]))
        s.call("restore_archived", x)
    s.clock(8 * day)
    s.settle()
    s.call("archive_orphans", True)
    s.call("reap")
    s.call("reap")
    for x in jobs:
        s.call("report_state", x, {"state": "running"})
    s.sql("UPDATE sessions SET status='active'")
    s.sql("UPDATE jobs SET archived_at=5, archive_reason='x' WHERE id IN (?,?)", jobs[0], jobs[21])
    s.lease(ended, job_id=jobs[0], cpu_cores=1)
    s.call("listen_jobs")
    for x in (0, 59, 61, 3599, 3600, 86400, 172799, 172801, -5, 1e6):
        s.call("_ago", x)
    s.op("kill", p=alive[1:], sig=9)
    s.op("wait", p=alive[1:])
    s.call("verdicts")
    return s


# ---------------------------------------------------------------------------- random scripts
def fuzz_leases(seed):
    r = random.Random(seed)
    s = S()
    ses = [s.session(priority=r.randint(1, 3), private=r.random() < .2) for _ in range(3)]
    alive = s.spawn()
    jobs, ls = [], []
    for _ in range(140):
        x = r.random()
        if x < .12:
            sid = r.choice(ses)
            jobs.append((s.job(sid, backend=r.choice(("mac", "mac", "kaggle", "colab")), private=r.random() < .2, managed_command=r.random() < .5,
                               resume_cmd=r.choice((None, None, "exit 0"))), sid))
        elif x < .42:
            j, sid = r.choice(jobs) if jobs and r.random() < .6 else (None, r.choice(ses))
            b = {"backend": r.choice(("mac", "mac", "mac", "kaggle", "colab")), "cpu_cores": r.choice((0, 1, 2, 4.5, 8, 11)),
                 "ram_gb": r.choice((0, 1, 5.25, 12, 30)), "gpu": r.random() < .4, "est_minutes": r.choice((None, 30, 200)), "private": r.random() < .2}
            if j:
                b["job_id"] = j
                if r.random() < .5:
                    b.update(waiter_pid=alive, claim_required=r.random() < .6)
            ls.append((s.lease(sid, **b), sid, j))
        elif x < .52 and ls:
            s.call("release_lease", r.choice(ls)[0], may_fail=True)
        elif x < .57 and ls:
            l, sid, j = r.choice(ls)
            s.call("claim_lease", l, {"waiter_pid": alive, "session_id": sid, "job_id": j})
        elif x < .63 and ls:
            s.sql("UPDATE leases SET waiter_started=5 WHERE id=?", r.choice(ls)[0])
            s.call("schedule")
        elif x < .68:
            s.call("set_priority", r.choice(ses), r.randint(0, 4))
        elif x < .76:
            s.call("update_settings", {r.choice(("max_mac_jobs", "mac_gpu_slots")): r.choice((0, 1, 2, 3)), "max_cpu_cores": r.choice((0, 0, 6, 9)),
                                       "max_ram_gb": r.choice((0, 0, 10, 40.5)), "ram_headroom_gb": r.choice((4, 8, 20))})
        elif x < .80:
            s.call("set_capacity", {"backend": r.choice(("kaggle", "colab")), "gpu_count": r.choice((None, 0, 1, 2)), "session_id": r.choice(ses),
                                    "weekly_quota_left_h": r.choice((None, 1, 3.5, "20")), "private": r.random() < .3})
        elif x < .88 and jobs:
            j = r.choice(jobs)[0]
            s.call(r.choice(("request_pause", "request_resume", "cancel", "request_stop")), j)
        elif x < .92:
            s.clock(r.choice((31, 97, 121, 700)))
            s.call("heartbeat", r.choice(ses), {})
            s.settle()
            s.call("reap")
        elif x < .95:
            s.mac(ram_available_gb=r.choice((12.0, 25.0, 40.0, 60.0)))
            s.call("schedule")
        elif x < .97 and jobs:
            s.call("report_state", r.choice(jobs)[0], {"state": r.choice(("running", "finished", "paused")), "exited": r.random() < .5})
        else:
            s.call("housekeeping", True)
        if r.random() < .1:
            s.call("queue")
    s.op("kill", p=alive[1:], sig=9)
    s.op("wait", p=alive[1:])
    s.call("schedule")
    return s


def fuzz_guard(seed):
    r = random.Random(seed)
    s = S()
    s.call("update_settings", {"guard_mode": r.choice(("growth", "growth", "strict"))})
    ses = [s.session(priority=r.randint(1, 3), private=r.random() < .2, cwd="/tmp") for _ in range(2)]
    procs, jobs = [], []

    def settle(sec=0.12):       # (what a signal did must have happened on both sides before anybody looks again)
        s.op("wait", p=s.spawn(("sleep", str(sec)))[1:])
    s.tick(1, swap_used_mb=0.0)
    swap = [0.0]
    for _ in range(60):
        x = r.random()
        if x < .13 and len(jobs) < 6:
            kind = r.choice(("group", "pid", "byhand", "none", "none"))
            j = s.job(r.choice(ses + [None]), private=r.random() < .2, resume_cmd=r.choice((None, "sleep 300")), cwd="/tmp")
            if kind != "none":
                p = s.spawn(r.choice((("sleep", "300"), STUBBORN)), group=True)
                procs.append(p)
                s.call("report_state", j, {"state": "running", "pid": p, "self_pid": kind != "byhand", "self_pgid": kind == "group"})
            elif r.random() < .5:
                s.call("report_state", j, {"state": "running"})
            jobs.append(j)
        elif x < .60:
            swap[0] = max(0.0, swap[0] + r.choice((0, 0, 100, 200, -100, -300)))
            sample = dict(swap_used_mb=swap[0], ram_available_gb=r.choice((40.0, 40.0, 40.0, 8.5, 5.0)), pressure=r.choice(("normal", "normal", "warn", "critical")))
            for _ in range(r.randint(1, 3)):
                s.tick(1, **sample)
                settle()
        elif x < .75:
            s.clock(r.choice((5, 20, 46, 46, 61, 130, 601)))
            s.settle()
            s.tick(1, swap_used_mb=swap[0])
        elif x < .88 and jobs:
            j = r.choice(jobs)
            s.call(*r.choice((("request_resume", j), ("request_resume", j), ("request_pause", j), ("request_stop", j), ("cancel", j),
                              ("report_state", j, {"state": "paused", "exited": True}), ("report_state", j, {"state": "running"}), ("_coop_running", j))))
        elif x < .94:
            s.call("heartbeat", r.choice(ses), {})
        else:
            s.call(r.choice(("check_jobs", "reap", "schedule")))
        settle()
    for j in jobs:
        s.call("request_stop", j)
        settle()
    s.clock(31)
    s.tick(1)
    settle(0.3)
    s.tick(2)
    for p in procs:
        s.op("kill", p=p[1:], sig=9, may_fail=True)
    s.sql("UPDATE jobs SET pid=NULL")
    return s


def fuzz_archive(seed):
    r = random.Random(seed)
    s = S()
    ses = []
    for st in ("active", "stale", "stale", "ended", "ended", "ended"):
        x = s.session(private=r.random() < .2)
        h = {"$t": -r.choice((60, 3700, 90000, 400000))}
        s.sql("UPDATE sessions SET status=?, last_heartbeat=?, ended_at=? WHERE id=?", st, h, r.choice((h, None)) if st == "ended" else None, x)
        ses.append(x)
    alive, gone = s.spawn(group=True), s.dead()
    jobs = []
    for i in range(45):
        be = r.choice(("mac", "mac", "kaggle", "colab"))
        x = s.job(r.choice(ses + [None, None]), backend=be, resume_cmd="x")
        some = lambda p, v, w=None: v if r.random() < p else w  # noqa
        t = {"$t": -r.choice((300, 1000, 4000, 23000, 100000, 300000, 700000)) - .5}
        f = dict(state=r.choice(("running", "paused", "pausing", "needs_relaunch", "resuming", "finished", "needs_relaunch", "paused")),
                 desired=r.choice(("running", "paused")), reason=r.choice((None, "user", "guard", "sleep", "heat", "quota")), created_at=t, updated_at=t,
                 last_progress_at=some(.8, t), running_since=some(.5, t), paused_at=some(.3, t), exited=some(.7, 1, 0), released=some(.5, 1, 0),
                 presumed_gone=some(.4, 1, 0), pid=some(.3, r.choice((alive, gone))), pid_started=some(.6, r.choice((5.0, alive + "_t"))),
                 launch_pgid=some(.1, alive), relaunch_wait=some(.05, 1, 0), resume_owed=some(.05, 1, 0), fresh_pending=some(.1, 1, 0),
                 restored_at=some(.1, t), reported=some(.5, 1, 0), step=some(.4, 7, 0), checkpoint_dir=some(.3, "/tmp/x"), linger_since=some(.1, t),
                 archived_at=some(.15, {"$t": -r.choice((5, 700000))}), private=some(.2, 1, 0))
        s.set_job(x, **f)
        if be != "mac" and r.random() < .7:
            s.set("drains", [r.choice((2, 2, 1)), x, {"$t": -20}, {"$t": -r.choice((10, 400))}])
        jobs.append(x)
    s.call("verdicts")
    s.call("archive_orphans", True)
    s.call(*r.choice((("reap",), ("archive_orphans",))))
    s.call("listen_jobs")
    for x in r.sample(jobs, 30):
        s.call("restore_archived", x, *r.choice(([], ["agent"])))
    s.clock(r.choice((61, 4000, 800000)))
    s.settle()
    s.call("reap")
    s.call("archive_orphans")
    s.op("kill", p=alive[1:], sig=9)
    s.op("wait", p=alive[1:])
    s.call("verdicts")
    s.call("archive_orphans")
    return s


SCENARIOS = [leases, cloud, claims, reaping, housekeeping, guard_group, guard_pid, guard_never, guard_coop, guard_ram, user_stop, corners, relaunched, archive]

if __name__ == "__main__":
    args = sys.argv[1:]
    if args[0] == "--drive":
        drive(args[1])
        sys.exit(0)

    def option(name, default):
        if name not in args:
            return default
        i = args.index(name)
        v = int(args[i + 1])
        del args[i:i + 2]
        return v
    n, seed = option("--fuzz", 6), option("--seed", 1)
    todo = [(f.__name__, f()) for f in SCENARIOS]
    todo += [("%s_%d" % (f.__name__, i), f(i)) for i in range(seed, seed + n) for f in (fuzz_leases, fuzz_guard, fuzz_archive)]
    if args[1:]:
        todo = [(name, ops) for name, ops in todo if any(w in name for w in args[1:])]
    failed = 0
    with tempfile.TemporaryDirectory(prefix="mlp-leases-") as tmp, ThreadPoolExecutor(6) as pool:
        for (name, _), r in zip(todo, pool.map(lambda x: check(args[0], x[0], x[1], tmp), todo)):
            if isinstance(r, str):
                failed += 1
                print("FAIL " + r, flush=True)
            else:
                print("ok   %s: %d operations, %d of them refused" % ((name,) + r), flush=True)
    print("%d of %d scripts differ" % (failed, len(todo)) if failed else "all %d scripts agree" % len(todo))
    sys.exit(bool(failed))
