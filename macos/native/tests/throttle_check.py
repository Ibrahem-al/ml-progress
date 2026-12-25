"""Port check for proc.cpp and throttle.cpp: the same questions and the same scripted sequences to the Python coordinator and to
the C++ code (tests/throttle_check.cpp: its head says how it is built). Usage: throttle_check.py <the compiled throttle_check> [part ...]
Parts: proc, seq (or seq:fan, seq:cpu, ...), watchdog. About two minutes for all of them.
Only processes started here are ever slowed or signalled; the look at the Mac's other processes is read only."""
import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import time

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
TMP = tempfile.mkdtemp(prefix="mlp_throttle_check_")
os.environ.update(MLP_HOME=TMP, MLP_DB=os.path.join(TMP, "state.db"), MLP_PORT="7806")
for _k in [k for k in os.environ if k.startswith("MLP_ALLOW_")]:
    del os.environ[_k]
sys.path.insert(0, REPO)
import psutil  # noqa: E402
from coordinator import core as cm  # noqa: E402
from coordinator.db import DB  # noqa: E402

assert cm.ISOLATED and cm.PORT == 7806
EXE = os.path.abspath(sys.argv[1])
FAILS = []


def check(name, a, b):
    if a != b:
        FAILS.append(name)
        print("DIFF %s\n  python %r\n  c++    %r" % (name, a, b))


# ---------------------------------------------------------------- the process table
def py_proc(pids, pgids):
    def quiet(f, *a):
        try:
            return f(*a)
        except psutil.NoSuchProcess:
            return 0
        except (psutil.Error, OSError):
            return -1
    lst = cm.ps_lstart(pids)
    out = {}
    parents = set()
    for p in pids:
        parents.add(quiet(lambda: psutil.Process(p).ppid()))
    for p in pids:
        d = {"started": cm.proc_started(p), "state": cm.proc_state(p, None), "state0": cm.proc_state(p, 0), "tty": cm.has_terminal(p),
             "bg": cm.proc_backgrounded(p), "foot": cm.proc_footprint(p)}
        pr = quiet(psutil.Process, p)
        gone = isinstance(pr, int)
        d["itty"] = True if gone else cm._is_interactive_tty_child(pr)
        d["mcp"] = True if gone else cm._is_mcp_or_lsp(pr, set())
        d["stat"] = quiet(lambda: pr.status()) if not gone else 0
        t = quiet(lambda: pr.cpu_times()) if not gone else 0
        d["cpu"] = -1 if isinstance(t, int) else t.user + t.system
        d["lstart"] = lst.get(p)
        d["desc"] = [list(x) for x in cm.job_descendants(p)] if p in parents else []
        out[str(p)] = d
    groups = {str(g): cm.group_members(g) for g in pgids}
    odd = [cm.proc_state(-5, None), cm.proc_state(None, None), cm.proc_state(99999999999, None), cm.proc_state("abc", None), cm.proc_state(99998, 1.5),
           cm.proc_started(-1), cm.proc_started(None), cm.proc_started("1"), cm.proc_state(1, "x"), cm.proc_state(1.0, None)]
    agents = {str(p): [p, s] for p, (_c, s) in cm.discover_agent_children().items()}
    return {"procs": out, "groups": groups, "odd": odd, "agents": agents}


def part_proc():
    # our own exhibits: a shell with a child in a terminal of its own, a zombie, a stopped process, one at background priority
    shell, fd = pty.fork()
    if shell == 0:
        os.execv("/bin/sh", ["/bin/sh", "-i"])
    os.write(fd, b"sleep 300 & sleep 301\n")
    other, fd2 = pty.fork()             # the session's leader is no shell
    if other == 0:
        os.execv("/bin/sleep", ["sleep", "300"])
    zombie = subprocess.Popen(["/usr/bin/true"])
    stopped = subprocess.Popen(["/bin/sleep", "300"], start_new_session=True)
    back = subprocess.Popen(["/usr/sbin/taskpolicy", "-b", "/bin/sleep", "300"])
    busy = subprocess.Popen([sys.executable, "-c", "while True: pass"])
    os.kill(stopped.pid, signal.SIGSTOP)
    time.sleep(1)
    kids = [p.pid for p in psutil.Process(shell).children()]
    try:
        p = _proc_compare()
        got = lambda pid, k: p["procs"][str(pid)][k]
        assert len(kids) == 2 and all(got(k, "tty") and got(k, "itty") for k in kids + [shell]), "the shell in the terminal"
        assert got(other, "tty") and not got(other, "itty") and got(zombie.pid, "state") == "dead"
        assert got(stopped.pid, "stat") == "stopped" and got(back.pid, "bg") is True and got(busy.pid, "cpu") > .1
    finally:
        for pid in kids + [shell, other, stopped.pid, back.pid, busy.pid]:
            os.kill(pid, signal.SIGKILL)
        for x in (zombie, stopped, back, busy):
            x.wait()
        os.close(fd)
        os.close(fd2)
        for x in (shell, other):
            os.waitpid(x, 0)


def _proc_compare():
    pids = psutil.pids()
    pgids = set()
    for p in pids:
        try:
            pgids.add(os.getpgid(p))
        except OSError:
            pass
    pgids = sorted(pgids - {os.getpgrp()}) + [99999]      # (our own group: Python's list has pid 0 in it, see proc.cpp)
    ask = json.dumps({"pids": pids, "pgids": pgids})
    run = lambda: json.loads(subprocess.run([EXE, "proc"], input=ask, capture_output=True, text=True, check=True).stdout)
    t0 = time.time()
    prio = lambda: [cm.proc_backgrounded(p) for p in pids]
    p0 = prio()
    a, p, b = run(), py_proc(pids, pgids), run()        # what differs between the two C++ looks changed meanwhile: not compared
    was = {str(p): x for p, x in zip(pids, p0)}
    moving = {str(p) for p, x, y in zip(pids, p0, prio()) if x != y}
    there = {}                                          # (processes come and go: only those that were there all the time count)
    def settled(l):
        for q, _s in l:
            if q not in there:
                there[q] = cm.proc_started(q)
        return [x for x in l if x[1] < t0 and there[x[0]] == x[1]]
    us = {os.getpid(), os.getppid()}                    # (each side leaves itself and its own parent out)
    for side in (a, p, b):
        for d in side["procs"].values():
            d["desc"] = settled([x for x in d["desc"] if x[0] not in us])
        for k in ("agents",):
            for x in us:
                side[k].pop(str(x), None)
    far = []
    def near(pid):                                      # (one that takes and gives back a lot all the time: read again, ours between two of Python's. A wrong number stays wrong)
        for _ in range(20 if len(far) < 2 else 0):
            v1 = cm.proc_footprint(pid)
            c = json.loads(subprocess.run([EXE, "proc"], input=json.dumps({"pids": [pid], "pgids": [99999]}), capture_output=True, text=True, check=True).stdout)["procs"][str(pid)]["foot"]
            v2 = cm.proc_footprint(pid)
            if v1 is None or v2 is None or c and min(v1, v2) * .8 <= c <= max(v1, v2) * 1.25:
                return True
        far.append(pid)
        return False
    def same_bg(pid):                                   # (some of macOS's services change their priority several times a second: read again, ours between two of Python's. A wrong one stays wrong)
        for _ in range(20):
            v1 = cm.proc_backgrounded(pid)
            c = json.loads(subprocess.run([EXE, "proc"], input=json.dumps({"pids": [pid], "pgids": [99999]}), capture_output=True, text=True, check=True).stdout)["procs"][str(pid)]["bg"]
            if v1 == c == cm.proc_backgrounded(pid):
                return True
        return False
    stat = {0: 0, 1: "idle", 2: "running", 3: "sleeping", 4: "stopped", 5: "zombie", -1: -1}
    n = skipped = 0
    fields = {}
    handed = []                                         # (a number that another process got while we looked: with thousands of short processes a minute it happens)
    for pid, d in p["procs"].items():
        x, y = a["procs"][pid], b["procs"][pid]
        if x["started"] and y["started"] and x["started"] != y["started"]:
            handed.append(pid)
            continue
        for k, v in d.items():
            if k == "cpu":
                tol = 1e-6 + 3e-7 * abs(v)          # (psutil's own numbers went through a 32-bit float)
                ok = x[k] - tol <= v <= y[k] + tol or (-1 in (v, x[k], y[k]) and (y[k] == -1 or pid == "0"))
                fields[k] = fields.get(k, 0) + 1
                if not ok:
                    check("cpu of %s" % pid, v, [x[k], y[k]])
                continue
            if k == "foot" and v and x[k] and y[k]:
                n += 1
                if not min(x[k], y[k]) * .5 <= v <= max(x[k], y[k]) * 2 and not near(int(pid)):
                    check("footprint of %s" % pid, v, [x[k], y[k]])
                continue
            if x[k] != y[k] or (k == "bg" and (pid in moving or v != was[pid])):
                skipped += 1
                continue
            cv = stat[x[k]] if k == "stat" else x[k]
            if k == "stat" and v in ("running", "sleeping", "idle") and cv in ("running", "sleeping", "idle"):
                cv = v
            n += 1
            fields[k] = fields.get(k, 0) + 1
            if k == "bg" and v != cv and same_bg(int(pid)):
                continue
            check("%s of %s" % (k, pid), v, cv)
    pid_only = lambda m: [q for q in m if (there.setdefault(q, cm.proc_started(q)) or t0) < t0]
    for g, m in p["groups"].items():
        for side in (a, p, b):                          # (one that came or went while the three looked is in one list only)
            side["groups"][g] = pid_only(side["groups"][g])
        m = p["groups"][g]
        if a["groups"][g] == b["groups"][g]:
            n += 1
            check("group %s" % g, m, b["groups"][g])
    check("few numbers changed hands", len(handed) <= 3 or handed, True)    # (many: the C++ start times are not to be relied on)
    check("odd", p["odd"], b["odd"])
    for k in ("agents",):
        l = [settled(side[k].values()) for side in (a, p, b)]
        if l[0] == l[2]:
            check(k, l[1], l[2])                        # (the order too)
        else:
            print("  (%s changed meanwhile)" % k)
    print("proc: %d processes, %d groups, %d comparisons, %d skipped (changed meanwhile), %d agent children, with terminal %d, with descendants %d" % (
        len(pids), len(pgids), n, skipped, len(p["agents"]), sum(d["tty"] for d in p["procs"].values()), sum(bool(d["desc"]) for d in p["procs"].values())))
    return p


# ---------------------------------------------------------------- the same scripted sequence on both sides
CLOCK = [0.0]
cm.now = lambda: time.time() + CLOCK[0]
AGENTS, FAKE = {}, {}
_cpu_percent = psutil.Process.cpu_percent


def fake_percent(self, interval=None):
    if self.pid not in FAKE or self.status() == psutil.STATUS_ZOMBIE:
        return _cpu_percent(self, interval)
    first = not getattr(self, "_looked", False)
    self._looked = True
    return 0.0 if first else float(FAKE[self.pid])


def fake_agents(exclude_pids=(), exclude_pgids=()):
    out = {}
    for pid in AGENTS.values():
        st = cm.proc_started(pid)
        try:
            if st is not None and pid not in exclude_pids and os.getpgid(pid) not in exclude_pgids:
                out[pid] = (psutil.Process(pid), st)
        except OSError:             # a zombie
            pass
    return out


class Procs:
    """The processes of one run. "sleep": one, leader of its own group; "tree": a shell with two children; "tty": in a terminal of its own."""
    def __init__(self, spec):
        self.pids, self.popen, self.ptys = {}, [], []
        for name, kind in spec.items():
            cwd = None
            if isinstance(kind, list):
                kind, cwd = kind
            if kind == "tty":
                pid, fd = pty.fork()
                if pid == 0:
                    os.execv("/bin/sleep", ["sleep", "300"])
                self.ptys.append((pid, fd))
                self.pids[name] = pid
                continue
            argv = {"sleep": ["/bin/sleep", "300"], "tree": ["/bin/sh", "-c", "sleep 300 & sleep 301; true"],
                    "split": ["/bin/sh", "-c", "set -m; sleep 300 & wait"], "busy": [sys.executable, "-c", "while True: pass"]}[kind]
            p = subprocess.Popen(argv, start_new_session=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.popen.append(p)
            self.pids[name] = p.pid
            if kind in ("tree", "split"):
                want, end = 2 if kind == "tree" else 1, time.time() + 5
                while len(psutil.Process(p.pid).children()) < want and time.time() < end:
                    time.sleep(.02)
                for i, k in enumerate(psutil.Process(p.pid).children()):
                    self.pids["%s.%d" % (name, i)] = k.pid
        time.sleep(.1)
        psutil._psposix.get_terminal_map.cache_clear()      # (psutil keeps the terminals it saw first: a newer one is none to it)

    def close(self):
        for pid in self.pids.values():
            for sig in (signal.SIGKILL, signal.SIGCONT):
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        for p in self.popen:
            p.wait()
        for pid, fd in self.ptys:
            os.waitpid(pid, 0)
            os.close(fd)


def proc_states(pids):
    out = {}
    for n, p in pids.items():
        try:
            st = psutil.Process(p).status()
        except psutil.NoSuchProcess:
            st = "zombie"
        out[n] = ["gone", None] if st == "zombie" else ["stopped" if st == "stopped" else "runs", cm.proc_backgrounded(p)]
    return out


def lists(x):
    if isinstance(x, (tuple, list)):
        return [lists(y) for y in x]
    if isinstance(x, (set, frozenset)):
        return sorted(lists(y) for y in x)
    if isinstance(x, dict):
        return {str(k): lists(v) for k, v in x.items()}
    return x


def snapshot(c, names, pids, t):
    th = {}
    for jid, r in c._throttled.items():
        r = lists(r)
        r.pop("at", None)                              # (only Windows uses it)
        for k in ("bg", "nobg", "was_bg", "kids"):
            r[k] = sorted(r[k])
        th[jid] = r
    t3 = [dict(lists(i), pid=p, started=s) for (p, s), i in c._tier3.items()]
    return lists({"heat": c.heat, "_heat": c._heat, "cpu_cap": c.cpu_cap, "_cpu_cap": c._cpu_cap, "gpu_cap": c.gpu_cap, "gpu_jobs": sorted(c._gpu_jobs),
                  "gpu_samples": c._gpu_samples, "gpu_adjusted": c._gpu_adjusted, "throttled": th, "plan": c.throttle_plan, "frozen": c._frozen,
                  "stopped": sorted([k, p, s] for (k, p), s in c._stopped_now.items()),
                  "tier3": t3, "wd": c._wd is not None, "wd_sig": c._wd_sig, "active": c.throttle_active(),
                  "of": {n: [c.throttle_of(v), c.throttle_reasons(v)] for n, v in names.items() if str(v).startswith("j")},
                  "fans": c.fans, "fan_min": c.fan_min, "view": c.mac_view(t), "eff": [c._effective_throttle(), c._effective_throttle(True)],
                  "procs": proc_states(pids), "controlled": sorted(c._controlled_pids())})


TABLES = ["SELECT msg, level, source, private, session_id, tab_id, job_id FROM events ORDER BY id", "SELECT session_id, kind, payload FROM outbox ORDER BY id",
          "SELECT label, state, desired, reason, exited FROM jobs ORDER BY rowid", "SELECT status, reason FROM leases ORDER BY rowid",
          "SELECT key, value FROM kv WHERE key='fan_min_rpm'"]


def py_seq(home, pids, steps):
    CLOCK[0] = 0.0
    AGENTS.clear()
    FAKE.clear()
    psutil.Process.cpu_percent = fake_percent
    cm.discover_agent_children = fake_agents
    c = cm.Core(DB(os.path.join(home, "state.db")))
    names = {"$" + n: p for n, p in pids.items()}

    def fill(x):
        if isinstance(x, str) and len(x) > 1 and x[0] == "$":
            return names[x]
        if isinstance(x, list):
            return [fill(y) for y in x]
        return {k: fill(v) for k, v in x.items()} if isinstance(x, dict) else x

    out, t = [], 0
    for step in steps:
        op, a, b = (step + [None, None])[:3]
        raw, a, b, ret = a, fill(a) if op not in ("session", "job", "lease") else a, fill(b), None
        try:
            if op == "settings": c.update_settings(a)
            elif op == "session": names["$" + a] = c.register_session(b)["session_id"]
            elif op == "job": names["$" + a] = c.create_job(b)["job_id"]
            elif op == "lease":
                r = c.request_lease(b)
                names["$" + a], ret = r["lease_id"], r["status"]
            elif op == "release_lease": c.release_lease(a)
            elif op == "mac": c.mac.update(a)
            elif op == "macreset": c.mac = a
            elif op == "awake": c.mac_awake = a
            elif op == "fan": ret = c.fan_sample(a, b)
            elif op == "tick": t = a; c.heat_tick(a)
            elif op == "sync": t = a; c._throttle_sync(a)
            elif op == "set": getattr(c, raw).update(b)
            elif op == "live": c.heat_live = a
            elif op == "tier3": c._tier3_force = True; AGENTS.clear(); AGENTS.update(a)
            elif op == "cpu": FAKE.update({pids[k]: v for k, v in a.items()})
            elif op == "cycle":
                ret = []

                def observe(d):
                    time.sleep(.03)
                    ret.append([round(d, 6), proc_states(pids)])
                    if len(ret) == 1:
                        if a == "pause": c.request_pause(b)
                        elif a == "tick0": c.update_settings({"gpu_cap_pct": 0, "cpu_cap_pct": 0}); c.heat_tick(b)
                        elif a == "nowd": c._wd_sig = ((), (), (), ())
                c.throttle_cycle(sleep=observe)
            elif op == "pause": c.request_pause(a, b or "user")
            elif op == "resume": c.request_resume(a)
            elif op == "freeze":
                j = c.job(a)
                x = c._authority(j)
                ret = c._freeze_job(j, x[0], x[1], x[2], cm.job_descendants(x[1]) if x[0] == "pid" else ())
            elif op == "unfreeze": ret = c._unfreeze_job(a)
            elif op == "release_all": c.heat_release_all(a, b)
            elif op == "release": c._throttle_release(a, b)
            elif op == "shutdown": c.heat_shutdown()
            elif op == "other": ret = c._stopped_by_other(a, b)
            elif op == "leftover": c._stopped_now[(a[0], a[1])] = a[2]; c._continue_leftovers()
            elif op == "signal": os.kill(a, b)
            elif op == "db": c.db.x(a, b)
            elif op == "clock": CLOCK[0] += a
            elif op == "wdpid":
                ret = c._wd is not None
                if ret: os.kill(c._wd.pid, signal.SIGKILL)
            elif op == "check_jobs": c.check_jobs()
            elif op == "wait": time.sleep(a)
            else: raise SystemExit("unknown step " + op)
        except cm.ApiError as e:
            ret = ["ApiError", e.status, str(e)]
        time.sleep(.02)
        out.append({"step": step, "ret": lists(ret), "names": dict(names), "state": snapshot(c, names, pids, t)})
    tables = {q: c.db.q(q) for q in TABLES}
    c.heat_shutdown()
    out.append({"step": ["tables"], "names": names, "state": tables, "ret": proc_states(pids)})
    return json.loads(json.dumps(out))


def normal(x, back):
    if isinstance(x, bool) or x is None:
        return x
    if isinstance(x, (int, float)):
        return "T" if 1.6e9 < x < 4e9 else back.get(x, x) if isinstance(x, int) else x
    if isinstance(x, str):
        for i, n in back.items():
            if isinstance(i, str) and i in x:
                x = x.replace(i, n)
        return x
    if isinstance(x, list):
        return [normal(y, back) for y in x]
    return {normal(k, back): normal(v, back) for k, v in x.items()}


def diff(path, a, b, tol):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            yield from diff(path + "." + k, a.get(k, "<missing>"), b.get(k, "<missing>"), tol)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from diff("%s[%d]" % (path, i), x, y, tol)
    elif type(a) is not type(b) or (a != b and not (isinstance(a, float) and abs(a - b) <= max(1e-9, tol * abs(a), (2 if tol > .1 else .6) if "controlled_pct" in path else 0))):
        yield "%s: python %r, c++ %r" % (path, a, b)


def by_name(g):
    """What is sorted by process number: by our names instead. (Each side has processes of its own, and the numbers begin again after 99999: then the order is another one.)"""
    order = lambda l: sorted(l, key=lambda x: json.dumps(x, sort_keys=True))
    st = g["state"]
    for k in ("controlled", "stopped"):
        if k in st:                                     # (the last one holds the tables of the database)
            st[k] = order(st[k])
    if st.get("wd_sig"):                                # lists of [who, ...], and in some of them a list of processes again
        st["wd_sig"] = [order([[order(y) if isinstance(y, list) else y for y in x] if isinstance(x, list) else x for x in l]) if isinstance(l, list) else l for l in st["wd_sig"]]
    for r in st.get("throttled", {}).values():
        for k in ("bg", "nobg", "was_bg", "kids"):
            r[k] = order(r[k])
    return g


def seq(name, spec, steps, tol=0.0):
    sides, final = [], []
    for side in ("py", "cc"):
        home = tempfile.mkdtemp(dir=TMP)
        procs = Procs(spec(home) if callable(spec) else spec)
        st = steps(home) if callable(steps) else steps
        try:
            if side == "py":
                got = py_seq(home, procs.pids, st)
            else:
                r = subprocess.run([EXE, "seq"], input=json.dumps({"home": home, "procs": procs.pids, "steps": st}),
                                   capture_output=True, text=True, timeout=120)
                got = [json.loads(x) for x in r.stdout.splitlines()]
                if r.returncode or len(got) != len(st) + 1:
                    FAILS.append(name)
                    print("%s: the C++ side ended with %d after %d of %d steps\n%s" % (name, r.returncode, len(got), len(st) + 1, r.stderr[-2000:]))
            left = [n for n, s in proc_states(procs.pids).items() if s[0] == "stopped"]
        finally:
            procs.close()
        res = []
        for g in got:
            back = {v: k for k, v in g["names"].items()}
            back[home] = "<home>"
            res.append(by_name(normal({k: g[k] for k in ("step", "ret", "state")}, back)))
        sides.append(res)
        final.append(left)
    bad = 0
    for i, (a, b) in enumerate(zip(*sides)):
        d = list(diff("", {"ret": a["ret"], "state": a["state"]}, {"ret": b["ret"], "state": b["state"]}, tol))
        if d:
            bad += 1
            if bad <= 3:
                print("DIFF %s, step %d %s\n  %s" % (name, i, json.dumps(a["step"])[:150], "\n  ".join(d[:12])))
    if final[0] != final[1]:
        bad += 1
        print("DIFF %s: stopped at the end: python %r, c++ %r" % (name, final[0], final[1]))
    if bad:
        FAILS.append(name)
    seen = lambda f: len({json.dumps(f(x["state"])) for x in sides[0][:-1]})
    print("%-7s %3d steps, %d differ   (seen: %d fan levels, %d plans, %d sets of stopped processes, %d watchdog lists, %d events)" % (
        name, len(sides[0]), bad, seen(lambda x: x["heat"]["level"]), seen(lambda x: x["plan"]), seen(lambda x: x["stopped"]) + sum(
            any(q[0] == "stopped" for q in c[1].values()) for x in sides[0] if x["step"][0] == "cycle" for c in x["ret"] or []), seen(lambda x: x["wd_sig"]),
        len(sides[0][-1]["state"][TABLES[0]])))
    if os.environ.get("SHOW"):
        print(json.dumps(sides[0], indent=1))
    return sides


def job(proc, **k):
    return dict({"session_id": "$s", "backend": "mac", "label": "job " + proc, "pid": "$" + proc}, **k)


GROUP = {"self_pid": True, "self_pgid": True}
MAC = {"cpu_pct": 8.0, "cores": 12, "ram_total_gb": 64.0, "ram_available_gb": 50.0, "ram_used_pct": 20.0, "pressure": "normal", "swap_used_mb": 0.0,
       "swap_total_mb": 0.0, "gpu_pct": 0, "ts": 1000.0}
START = [["macreset", MAC], ["session", "s", {"name": "one"}]]
fan = lambda t, *rpm, **k: ["fan", dict({"ts": t, "fans": [{"rpm": r, "min": 1200, "max": 6000} for r in rpm], "thermal": "fair", "ok": True, "fans_known": 2}, **k), t]


def fans(t, rpm, *more):
    return [fan(t, rpm, rpm - 100.5), ["tick", t]] + list(more)


def s_fan():
    st = START + [["session", "s2", {"name": "two", "priority": 1}],
                  ["job", "a", job("p", **GROUP)], ["job", "b", job("tree", self_pid=True)], ["job", "c", job("solo", session_id="$s2", **GROUP)],
                  ["job", "coop", {"session_id": "$s", "backend": "mac", "label": "no pid"}], ["job", "t", job("term", self_pid=True)]]
    st += [["fan", x, 1000.0] for x in ("nonsense", "{\"fans\": 3}", "{\"fans\": [{\"rpm\": 1999.5, \"min\": 1300, \"max\": 0}], \"fans_known\": 1}", {"fans": [{"rpm": -4}]}, {"fans": []},
                                        {"fans": [], "ok": False, "fans_known": 0}, {"fans": [], "fans_known": 0, "thermal": "odd"}, {"fans": [], "fans_known": 2, "thermal": "nominal"}, None, 5,
                                        {"fans": [{"rpm": "2000", "max": 5}, 7, {"rpm": 2500.5, "min": 1100}]})]
    st += [["tick", 1000.0], ["settings", {"fan_limit": "quiet"}], ["tick", 1001.0]]
    t = 1002.0
    for rpm, n, dt in ((2500, 6, 2.0), (2500, 5, 4.0), (2600, 16, 5.0), (2600, 26, 7.0)):         # up to level 5, then a job paused every 60 s
        for _ in range(n):
            t += dt
            st += fans(t, rpm)
    st += [["cycle"]]
    for rpm, n, dt in ((1990, 14, 15.0), (1500, 30, 10.0), (1500, 8, 40.0), (2001, 3, 5.0)):
        for _ in range(n):
            t += dt
            st += fans(t, rpm)
    st += [fan(t + 1, ok=False), ["tick", t + 1], ["tick", t + 40], ["tick", t + 1700], ["tick", t + 1900], ["tick", t + 1902]]
    t += 1910
    st += fans(t, 3000) + fans(t + 7, 3000) + [["awake", False], ["tick", t + 8], ["awake", True], ["tick", t + 9]] + fans(t + 10, 3000) + fans(t + 17, 3000)
    st += [["settings", {"fan_limit": "custom", "fan_max_rpm": 2900}], ["tick", t + 18], ["settings", {"fan_limit": "custom", "fan_max_rpm": 1400}],
           ["settings", {"fan_limit": "full"}], ["tick", t + 19], ["tick", t + 20]]
    return seq("fan", {"p": "sleep", "tree": "tree", "solo": "sleep", "term": "tty"}, st)


def s_cpu():
    st = START + [["job", "a", job("p", **GROUP)], ["job", "b", job("tree", self_pid=True)], ["tick", 1000.0], ["settings", {"cpu_cap_pct": 30}],
                  ["cpu", {"p": 400, "tree": 0, "tree.0": 200, "tree.1": 100}]]
    t = 1001.0
    for cpu, n, dt in ((26.0, 3, 1.0), (85.0, 5, 1.0), (62.0, 4, 1.0), (60.0, 2, 1.0), (31.0, 3, 1.0), (12.0, 20, 2.5), (95.0, 2, 1.0)):
        for _ in range(n):
            t += dt
            st += [["mac", {"cpu_pct": cpu, "ts": t}], ["tick", t]]
    st += [["cycle"], ["cpu", {"p": 0, "tree.0": 0, "tree.1": 0}], ["mac", {"cpu_pct": 60.0}], ["tick", t + 1], ["tick", t + 2],
           ["db", "UPDATE jobs SET state='pausing', desired='paused', reason='user' WHERE id=?", ["$a"]], ["tick", t + 3], ["cycle"],
           ["signal", "$tree.1", 9], ["tick", t + 4], ["tick", t + 10], ["cycle"], ["signal", "$p", 9], ["tick", t + 11], ["tick", t + 17],
           ["mac", {"cpu_pct": 0.0, "cores": None}], ["tick", t + 18], ["awake", False], ["tick", t + 19], ["awake", True],
           ["mac", {"cpu_pct": 70}], ["tick", t + 20], ["settings", {"cpu_cap_pct": 0}], ["tick", t + 21], ["tick", t + 22]]
    return seq("cpu", {"p": "sleep", "tree": "tree"}, st, tol=.01)


def s_gpu():
    st = START + [["settings", {"mac_gpu_slots": 1}], ["job", "a", job("p", **GROUP)], ["lease", "la", {"session_id": "$s", "job_id": "$a", "gpu": True, "ram_gb": 0.1}],
                  ["job", "b", job("tree", self_pid=True)], ["lease", "lb", {"session_id": "$s", "job_id": "$b", "gpu": False, "ram_gb": 0.1}],
                  ["job", "c", job("solo", **GROUP)], ["lease", "lc", {"session_id": "$s", "job_id": "$c", "gpu": True, "ram_gb": 0.1}],
                  ["job", "cloud", {"session_id": "$s", "backend": "colab", "label": "cloud"}], ["settings", {"gpu_cap_pct": 45}]]
    g = lambda t, gpu, cpu=8, age=0: [["mac", {"cpu_pct": cpu, "gpu_pct": gpu, "ts": t - age}], ["tick", t]]
    t = 1000.0
    st += g(t, 90) + [["cycle"]] + g(t, 90) + g(t + 1, 89.5) + g(t + 2, 70) + g(t + 3, 10) + g(t + 5, 95) + g(t + 9, 100) + g(t + 13, 100) + [["cycle"]]
    for i in range(14, 60, 3):
        st += g(t + i, 0)
    t += 60
    for i, bad in enumerate((None, -1, 101, "80", True)):
        st += g(t + 2 * i, 96) + g(t + 2 * i + 1, bad)
    st += g(t + 20, 95) + g(t + 27, 95, age=7) + g(t + 28, 95) + g(t + 40, 95) + [["settings", {"cpu_cap_pct": 30}]] + g(t + 41, 95, cpu=90) + [["cycle"]] + g(t + 42, 95, cpu=95)
    st += [["set", "heat", {"level": 3}], ["sync", t + 43], ["cycle"], ["settings", {"gpu_cap_pct": 0}], ["sync", t + 44], ["settings", {"cpu_cap_pct": 0, "gpu_cap_pct": 20}]]
    st += g(t + 45, 100) + [["release_lease", "$la"]] + g(t + 46, 100) + g(t + 47, 100) + [["cycle", "tick0", t + 48]] + g(t + 49, 100)
    st += [["settings", {"gpu_cap_pct": 40}]] + g(t + 50, 80) + [["cycle", "pause", "$c"]] + g(t + 51, 80) + [["resume", "$c"]] + g(t + 52, 80) + [["release_lease", "$lc"]] + g(t + 53, 80)
    return seq("gpu", {"p": "sleep", "tree": "tree", "solo": "sleep"}, st)


def s_live():
    st = START + [["live", True], ["job", "a", job("p", **GROUP)], ["job", "b", job("tree", self_pid=True)], ["job", "c", job("solo", **GROUP)],
                  ["set", "heat", {"level": 1}], ["sync", 1000.0], ["set", "heat", {"level": 3}], ["sync", 1001.0], ["cycle"], ["cycle", "nowd"], ["cycle"],
                  ["sync", 1002.0], ["cycle"], ["wdpid"], ["cycle"], ["sync", 1003.0], ["cycle"],
                  ["signal", "$solo", 17], ["sync", 1004.0], ["cycle"], ["set", "heat", {"level": 0}], ["sync", 1005.0], ["set", "heat", {"level": 5}], ["sync", 1006.0],
                  ["cycle"], ["signal", "$solo", 19], ["sync", 1007.0], ["cycle"], ["cycle", "pause", "$a"], ["sync", 1008.0], ["cycle"],
                  ["freeze", "$b"], ["freeze", "$b"], ["sync", 1009.0], ["cycle"], ["leftover", ["pid", "$solo", 5.0]], ["unfreeze", "$b"], ["unfreeze", "$b"], ["sync", 1010.0],
                  ["release", "$b", True], ["sync", 1016.0], ["release_all", "test", False], ["sync", 1017.0], ["freeze", "$c"], ["shutdown"], ["resume", "$a"], ["sync", 1018.0]]
    return seq("live", {"p": "sleep", "tree": "tree", "solo": "sleep"}, st)


def s_freeze():
    st = START + [["job", "a", job("p", resume_cmd="sleep 1", cwd="/tmp", **GROUP)], ["job", "b", job("tree", self_pid=True)], ["job", "t", job("term", self_pid=True)],
                  ["job", "n", job("solo")], ["pause", "$a"], ["resume", "$a"], ["pause", "$a"], ["check_jobs"], ["resume", "$a"], ["freeze", "$b"], ["other", "pid", "$tree"],
                  ["other", "pid", "$tree.0"], ["unfreeze", "$b"], ["freeze", "$t"], ["freeze", "$n"], ["pause", "$b"],
                  ["clock", 95], ["check_jobs"], ["check_jobs"], ["resume", "$b"], ["set", "heat", {"level": 3}], ["sync", 1000.0], ["pause", "$a"], ["sync", 1001.0], ["cycle"],
                  ["signal", "$tree", 17], ["other", "pid", "$tree"], ["other", "group", "$p"], ["other", "group", 99999], ["other", "pid", 99999], ["shutdown"]]
    return seq("freeze", {"p": "sleep", "tree": "tree", "term": "tty", "solo": "sleep"}, st)


def s_others():
    """Processes that somebody else has stopped (a member of a group too) are neither sliced nor continued."""
    both = lambda t: [["sync", t], ["cycle"]]
    st = START + [["job", "a", job("p", **GROUP)], ["job", "s1", job("split", **GROUP)], ["job", "g", job("tree2", **GROUP)], ["job", "b", job("tree", self_pid=True)],
                  ["set", "heat", {"level": 3}]] + both(1000.0)
    st += [["signal", "$p", 17], ["signal", "$tree2.0", 17], ["signal", "$tree", 17], ["other", "group", "$p"], ["other", "group", "$tree2"], ["other", "pid", "$tree"],
           ["other", "group", "$split"]] + both(1001.0) + both(1006.0)
    st += [["freeze", "$g"], ["unfreeze", "$g"], ["signal", "$tree2.0", 17]] + both(1007.0) + [["signal", "$tree.1", 17]] + both(1008.0)
    st += [["signal", "$p", 19], ["signal", "$tree2.0", 19], ["signal", "$tree", 19]] + both(1009.0) + [["clock", 61]] + both(1070.0)
    st += [["signal", "$split.0", 17]] + both(1071.0) + [["set", "heat", {"level": 5}]] + both(1072.0) + [["release_all", "test", False], ["other", "pid", "$split.0"]]
    return seq("others", {"p": "sleep", "split": "split", "tree": "tree", "tree2": "tree"}, st)


def s_tier3():
    st = START + [["live", True], ["job", "a", job("p", **GROUP)], ["job", "b", job("tree", self_pid=True)],
                  ["tier3", {"w1": "$w1", "w2": "$w2", "w3": "$w3", "x": "$p", "y": "$tree.0", "term": "$term"}],
                  ["cpu", {"w1": 250, "w2": 40, "w3": 5, "term": 300, "p": 0}], ["set", "heat", {"level": 3}], ["sync", 1000.0], ["sync", 1001.0], ["sync", 1003.0], ["cycle"],
                  ["settings", {"throttle_agent_duty": True}], ["sync", 1010.0], ["sync", 1031.0], ["cycle"], ["sync", 1032.0], ["cycle"], ["cpu", {"w1": 100}], ["sync", 1033.0], ["cycle"],
                  ["cpu", {"w1": 250, "w2": 1}], ["sync", 1034.0], ["sync", 1063.0], ["sync", 1065.0], ["cycle"], ["set", "heat", {"level": 5}], ["sync", 1066.0], ["cycle"],
                  ["settings", {"cpu_cap_pct": 30}], ["mac", {"cpu_pct": 90.0}], ["tick", 1067.0], ["signal", "$w1", 17], ["sync", 1068.0], ["cycle"], ["signal", "$w1", 19],
                  ["sync", 1069.0], ["cycle"], ["signal", "$w1", 9], ["sync", 1070.0], ["tier3", {"w2": "$w2", "w3": "$w3"}], ["cpu", {"w2": 260}], ["sync", 1071.0], ["sync", 1102.0], ["cycle"],
                  ["settings", {"throttle_agent_children": False}], ["sync", 1103.0], ["settings", {"throttle_agent_children": True}], ["sync", 1104.0], ["sync", 1105.0], ["shutdown"]]
    return seq("tier3", {"p": "sleep", "tree": "tree", "w1": "sleep", "w2": "tree", "w3": "sleep", "term": "tty"}, st)


def s_busy():
    """The share of the CPU of a process that is really busy: psutil looks at the same one at the same moments."""
    procs = Procs({"p": "busy"})
    home = tempfile.mkdtemp(dir=TMP)
    st = START + [["job", "a", job("p", **GROUP)], ["settings", {"cpu_cap_pct": 30}], ["mac", {"cpu_pct": 20.0, "cores": 1}], ["mac", {"cpu_pct": 20.0}]]
    ticks = [["tick", 1000.0 + i] if i % 2 else ["wait", .7] for i in range(1, 14)]
    r = subprocess.Popen([EXE, "seq"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    r.stdin.write(json.dumps({"home": home, "procs": procs.pids, "steps": st + [["macreset", dict(MAC, cpu_pct=29.0, cores=5)]] + ticks, "external": None}))
    r.stdin.close()
    p, pairs = psutil.Process(procs.pids["p"]), []
    for line in r.stdout:
        g = json.loads(line)
        if g["step"][0] == "tick":
            pairs.append((min(29.0, _cpu_percent(p, None) / 5), g["state"]["cpu_cap"]["controlled_pct"]))
    r.wait()
    procs.close()
    bad = [x for x in pairs[1:] if abs(x[0] - x[1]) > 1]
    if bad or len(pairs) < 5 or not pairs[-1][0]:
        FAILS.append("busy")
    print("busy    psutil / c++: %s, %d differ" % (" ".join("%.1f/%.1f" % x for x in pairs), len(bad)))


def part_seq():
    for f in (s_fan, s_cpu, s_gpu, s_live, s_freeze, s_others, s_tier3, s_busy):
        if not ONLY or f.__name__[2:] in ONLY:
            f()


# ---------------------------------------------------------------- kill -9
def hold(level, watch, freeze=(), stop=None, **more):
    """The compiled program slows (level) and freezes real processes on its event loop. `watch` seconds of what each process does are recorded
    every 10 ms, then stop(program) ends it. -> (share of the time each was stopped, states 2.5 s after the end, the lines it printed, its return code)"""
    procs = Procs({"p": "sleep", "tree": "tree", "frz": "sleep", "ext": "sleep"})
    try:
        return _hold(procs, level, watch, freeze, stop, more)
    finally:
        procs.close()


def _hold(procs, level, watch, freeze, stop, more):
    home = tempfile.mkdtemp(dir=TMP)
    jobs = [["a", job("p", **GROUP)], ["b", job("tree", self_pid=True)], ["f", job("frz", **GROUP)], ["x", job("ext", **GROUP)]]
    for j in jobs:
        j[1].pop("session_id")
    os.kill(procs.pids["ext"], signal.SIGSTOP)              # by the user: stays as it is, whatever happens
    r = subprocess.Popen([EXE, "hold"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    r.stdin.write(json.dumps(dict({"home": home, "procs": procs.pids, "jobs": jobs, "level": level, "freeze": list(freeze)}, **more)))
    r.stdin.close()
    first = json.loads(r.stdout.readline())
    n, hits, trace, end = 0, dict.fromkeys(procs.pids, 0), [], time.time() + watch
    while time.time() < end:
        now = {k: v[0] == "stopped" for k, v in proc_states(procs.pids).items()}
        n += 1
        trace.append((time.time(), now["p"]))
        for k, v in now.items():
            hits[k] += v
        time.sleep(.01)
    if stop:
        while not stop(r, procs.pids):
            time.sleep(.005)
    rc = r.wait(timeout=20)
    lines = [first] + [json.loads(x) for x in r.stdout]
    time.sleep(2.5)
    after = proc_states(procs.pids)
    dogs = {x[0] for x in lines if isinstance(x, list) and x[0]}
    for x in lines:
        if isinstance(x, dict) and "child" in x:
            assert psutil.Process(x["child"]).name() == "sleep"
            os.kill(x["child"], signal.SIGKILL)
    alive = [d for d in dogs if psutil.pid_exists(d) and psutil.Process(d).status() != "zombie"]
    return {k: v / n for k, v in hits.items()}, after, lines, rc, dogs, alive, trace


RUNS = ["runs", False]


def part_watchdog():
    def expect(name, ok, *info):
        print("%-60s %s" % (name, "ok" if ok else "FAILED"))
        if not ok:
            FAILS.append(name)
            print("  ", *info)

    def when_stopped(r, pids):                              # kill -9 in the middle of a slice
        st = proc_states(pids)
        if all(st[k][0] == "stopped" for k in ("p", "tree", "tree.0", "tree.1", "frz")):
            os.kill(r.pid, signal.SIGKILL)
            return True

    free = {"p": RUNS, "tree": RUNS, "tree.0": RUNS, "tree.1": RUNS, "frz": RUNS}
    others = lambda after: {k: v for k, v in after.items() if k != "ext"}
    share, after, lines, rc, dogs, alive, trace = hold(5, 6, freeze=["f"], stop=when_stopped, child=True)
    expect("kill -9 in a slice: the watchdog continues everything", rc == -9 and others(after) == free, rc, after)
    expect("  what somebody else had stopped stays stopped", after["ext"][0] == "stopped" and share["ext"] == 1, after)
    expect("  a watchdog was there, and none is left", dogs and not alive, dogs, alive)
    expect("  level 5: stopped 80 %% of the time (%.0f, %.0f %%), frozen always" % (share["p"] * 100, share["tree.1"] * 100),
           all(.74 < share[k] < .84 for k in ("p", "tree", "tree.0", "tree.1")) and share["frz"] == 1, share)
    edges = [b[0] for a, b in zip(trace, trace[1:]) if a[1] != b[1]]
    expect("  slices of 2 s", len(edges) > 3 and all(abs(c - a - 2) < .15 for a, c in zip(edges, edges[2:])), [round(b - a, 2) for a, b in zip(edges, edges[1:])])
    share, after, lines, rc, dogs, alive, trace = hold(3, 9, plan_off_after=4.4, stop=lambda r, p: r.kill() or True)
    tail = [s for t, s in trace if t > trace[0][0] + 6]
    last = [x for x in lines if isinstance(x, list)][-1]
    expect("limit switched off: continued, no slice runs on", not any(tail) and last[1:] == [0, False] and others(after) == free and not alive, last, after, alive)
    share, after, lines, rc, dogs, alive, trace = hold(4, 3, freeze=["f"], shutdown_after=5.3)
    expect("shutdown in a slice: continued, also what was frozen", rc == 0 and others(after) == free and lines[-1] == {"end": [{}, {}, {}]} and not alive, rc, after, lines[-1], alive)


ONLY = [a[4:] for a in sys.argv[2:] if a.startswith("seq:")]
PARTS = {"proc": part_proc, "seq": part_seq, "watchdog": part_watchdog}
for part in dict.fromkeys(a.split(":")[0] for a in sys.argv[2:]) or list(PARTS):
    PARTS[part]()
shutil.rmtree(TMP, ignore_errors=True)
print("%d differences" % len(FAILS))
sys.exit(bool(FAILS))
