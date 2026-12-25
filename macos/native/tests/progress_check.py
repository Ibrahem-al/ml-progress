"""progress.cpp against coordinator/core.py: the same scripted scenarios in both, compared step by step.

    ../../venv/bin/python tests/progress_check.py <progress_check binary> [random scenarios] [seed]

Compares the return value (or exception), every table and the state in memory after every step, with ids, pids and times
normalised. `progress_check.py --ref <dir> <script.json>` is the Python half (started by the driver).
"""
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MAC = {"cpu_pct": 1, "cores": 8, "ram_total_gb": 64.0, "ram_available_gb": 30.0, "ram_used_pct": 50, "pressure": "normal",
       "swap_used_mb": 5000, "swap_total_mb": 8192, "gpu_pct": 0, "ts": 0}


STUBBORN = 'trap "" TERM; while :; do /bin/sleep 300; done'        # a process (group) that ignores SIGTERM


# ----------------------------------------------------------------------------------------------- the Python half
def reference(d, path):
    os.environ.update(MLP_HOME=d, MLP_DB=os.path.join(d, "state.db"), MLP_PORT="7804")
    for k in [k for k in os.environ if k.startswith("MLP_ALLOW_")]:
        del os.environ[k]
    sys.path.insert(0, os.path.join(HERE, "..", "..", ".."))
    from coordinator import core as m, oslayer
    from coordinator.db import DB
    assert m.ISOLATED and not m.ALLOW_KAGGLE
    script = json.load(open(path))
    vt = [script["t0"]]

    class Clock(object):
        def time(self):
            return vt[0]

        def monotonic(self):
            return vt[0]

        def __getattr__(self, k):
            return getattr(time, k)
    m.time = oslayer.time = Clock()
    m.now = lambda: vt[0]
    kids, out = {}, sys.stdout

    def subst(v, vs):
        if isinstance(v, str) and len(v) > 1 and v[0] == "$":
            return vs[v[1:]]
        if isinstance(v, list):
            return [subst(x, vs) for x in v]
        if isinstance(v, dict):
            if list(v) == ["$t"]:
                return vt[0] + v["$t"]
            return {k: subst(x, vs) for k, x in v.items()}
        return v

    def end(p):
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:                 # (EPERM: nothing but a zombie is left of it)
            p.kill()
        p.wait()
        for _ in range(500):            # the rest of its group too
            try:
                os.killpg(p.pid, 0)
            except ProcessLookupError:
                break
            except OSError:
                pass
            time.sleep(0.002)

    def step(c, db, o, vs, st):
        op = o["op"]
        a = lambda k: subst(o.get(k), vs)  # noqa
        jid, b, relay = a("jid"), a("b"), bool(o.get("relay"))
        if op == "clock":
            vt[0] += o["s"]
        elif op == "spawn":
            p = subprocess.Popen(["/bin/sh", "-c", STUBBORN] if o.get("stubborn") else ["/bin/sleep", "300"], start_new_session=True)
            if o.get("stubborn"):
                time.sleep(0.05)        # until its trap is set
            kids[p.pid] = p
            return p.pid
        elif op == "kill":
            p = kids.pop(a("p"), None)
            if p:
                end(p)
        elif op == "settle":
            time.sleep(0.08)
            for pid in [pid for pid, p in kids.items() if p.poll() is not None]:
                del kids[pid]
        elif op == "sql":
            db.x(o["sql"], a("args") or [])
        elif op == "lock":
            st["lock"] = sqlite3.connect(db.path, isolation_level=None)
            st["lock"].execute("BEGIN IMMEDIATE")
        elif op == "unlock":
            st.pop("lock").close()
        elif op == "guard":
            c.guard["status"] = o["status"]
        elif op == "heat":
            c.heat["status"] = o["status"]
        elif op == "unpend":
            c.pending_kaggle.discard(jid)
        elif op == "clean":
            c.relay_dirty.clear()
        elif op == "session":
            return c.register_session(b)
        elif op == "end_session":
            return c.end_session(a("sid"))
        elif op == "heartbeat":
            return c.heartbeat(a("sid"), b)
        elif op == "tab":
            return c.create_tab(b)
        elif op == "create":
            return c.create_job(b)
        elif op == "lease":
            return c.request_lease(b)
        elif op == "settings":
            c.update_settings(b)
        elif op == "report":
            return c.report_state(jid, b, via_relay=relay)
        elif op == "progress":
            return c.progress(jid, b, via_relay=relay)
        elif op == "cancel":
            return c.cancel(jid)
        elif op == "pause":
            return c.request_pause(jid, o.get("reason", "user"), exit_after_save=bool(o.get("exit")))
        elif op == "stop":
            return c.request_stop(jid, o.get("reason", "user"))
        elif op == "resume":
            return c.request_resume(jid, o.get("actor", "user"))
        elif op == "stop_after":
            return c.stop_after_epoch(jid) if o.get("old") else c.stop_after_save(jid)
        elif op in ("pause_all", "resume_all", "check_jobs", "check_silent", "check_awake"):
            return getattr(c, op)()
        elif op == "stops_tick":
            c._stops_tick(False)
        elif op == "on_sleep":
            vs["waiting"] = c.on_sleep()
            return vs["waiting"]
        elif op == "finish_sleep":
            return c.finish_sleep(vs.get("waiting") or [])
        elif op == "on_wake":
            return c.on_wake(o["why"]) if "why" in o else c.on_wake()
        elif op == "drain":
            return c.drain_pass(o["ok"], a("jobs")) if "jobs" in o else c.drain_pass(o["ok"])
        elif op == "final":
            return c.final_drained(a("jobs"))
        elif op == "relay":
            return c.apply_relay_items(jid, a("items"), o["which"])
        elif op == "view":
            j = c.job(jid)
            return {"control": c.control(j), "min_restore_step": c.min_restore_step(j), "expected": c._expected(j), "drained": c._drained_since(j),
                    "silent": c._silent_for(j) is not None, "silent_user": c._silent_for(j, auto=False) is not None}
        else:
            raise SystemExit("unknown op " + op)

    def dump(db, seen):
        r = {t: db.q("SELECT * FROM %s ORDER BY rowid" % t) for t in ("jobs", "leases", "flags", "sessions", "kv")}
        for t in ("events", "outbox", "metrics", "quarantine"):
            rows = db.q("SELECT * FROM %s WHERE id > ? ORDER BY id" % t, (seen.get(t, 0),))
            if rows:
                seen[t], r[t] = rows[-1]["id"], rows
        return r

    def memory(c):
        return {"relay_dirty": list(c.relay_dirty), "pending_kaggle": list(c.pending_kaggle), "why": list(c._relaunch_why),
                "frozen": list(c._frozen), "doc_step": c._doc_step, "drain_seen": c._drain_seen, "drains_ok": c.drains_ok,
                "wrapper_exits": [[k, v[0], v[1]] for k, v in c._wrapper_exits.items()], "mac_awake": c.mac_awake,
                "stops": {k: [r["stage"], bool(r.get("force_now")), r["kind"], r["asked_at"], r["at"]] for k, r in c._stops.items()},
                "self": [[k, v[0]] for k, v in c._self_pids.items()], "groups": list(c.groups), "last_wake_at": c.last_wake_at}
    bad = (TypeError, ValueError, OverflowError, sqlite3.InterfaceError)
    for no, sc in enumerate(script["scenarios"]):
        vt[0] = script["t0"]
        db = DB(os.path.join(d, "p%d.db" % no))
        c = m.Core(db)
        c.mac = dict(script["mac"])
        vs, st, seen = {}, {}, {}
        for n, o in enumerate(sc["ops"]):
            line = {"sc": no, "n": n}
            vt[0] += 0.237
            try:
                r = step(c, db, o, vs, st)
                if "as" in o:
                    vs[o["as"]] = r[o["key"]] if isinstance(r, dict) else r
                line["ret"] = r
            except m.ApiError as e:
                line["err"] = "ApiError %d %s" % (e.status, e.msg)
            except bad as e:
                line["err"] = "BadInput %s" % e
            except Exception as e:
                line["err"] = "Error %s: %s" % (type(e).__name__, e)
            line.update(db=dump(db, seen), mem=memory(c), vars=vs)
            out.write(json.dumps(line) + "\n")
        c.heat_shutdown()
        for p in kids.values():
            end(p)
        kids.clear()
        for x in (db, c.rdb):
            x.conn.close()


# ----------------------------------------------------------------------------------------------- comparison
SKIP = {"job_token", "token_hash", "process_db"}
REAL_TIMES = {"pid_started", "launch_started"}         # process start times: real ones, not the scripted clock
PIDS = {"pid", "launch_pgid", "child_pid", "waiter_pid", "self", "wrapper_exits", "ret"}
LOOSE = {"step_rate"}                                  # derived from the time between two steps
ID = re.compile(r"\b([jstl])_[0-9a-f]{12}\b")


class At(float):
    """A time, in seconds after the script's start (to the microsecond, like gettimeofday)."""


class Norm(object):
    def __init__(self, t0):
        self.t0, self.ids, self.pids = t0, {}, {}

    def line(self, x):
        self.pids = {v: k for k, v in (x.pop("vars") or {}).items() if k.startswith("P")}
        for k in ("relay_dirty", "pending_kaggle", "why", "frozen", "groups"):
            x["mem"][k] = sorted(self.val(x["mem"][k], ""))
        for r in x["db"]["kv"]:
            if r["key"] in ("legacy_rows_before", "visibility_boundary"):
                r["value"] = None
        return self.val(x, "")

    def val(self, v, k):
        if isinstance(v, dict):
            return {self.val(a, ""): self.val(b, a) for a, b in v.items() if b is not None and a not in SKIP}
        if isinstance(v, list):
            return [self.val(a, k) for a in v]
        if isinstance(v, bool) or v is None:
            return v
        if k in REAL_TIMES:
            return "started"
        if isinstance(v, (int, float)):
            if k in PIDS and v in self.pids:
                return self.pids[v]
            if 1.5e9 < v < 4e9 and abs(v - self.t0) < 1e7:
                return At(v - self.t0)
            return v
        v = ID.sub(lambda m: self.ids.setdefault(m.group(0), "%s#%d" % (m.group(1), len(self.ids))), v)
        for pid, name in self.pids.items():
            v = re.sub(r"(?<!step )\b%d\b" % pid, name, v)
        return v


def diff(a, b, path=""):
    if type(a) is dict and type(b) is dict:
        for k in list(a) + [k for k in b if k not in a]:
            if k not in a or k not in b:
                yield "%s.%s: %r | %r" % (path, k, a.get(k, "(missing)"), b.get(k, "(missing)"))
            else:
                yield from diff(a[k], b[k], path + "." + str(k))
    elif type(a) is list and type(b) is list and len(a) == len(b):
        for n, (x, y) in enumerate(zip(a, b)):
            yield from diff(x, y, "%s[%d]" % (path, n))
    elif isinstance(a, float) and isinstance(b, float) and path.rsplit(".", 1)[-1] in LOOSE:
        if abs(a - b) > 1e-5 * max(abs(a), abs(b)):
            yield "%s: %r | %r" % (path, a, b)
    elif type(a) is At and type(b) is At:
        if abs(a - b) > 1e-5:
            yield "%s: T%+.3f | T%+.3f" % (path, a, b)
    elif isinstance(a, int) and isinstance(b, float) and abs(a) >= 2 ** 63 and a == b:
        pass                            # (Python's big ints are floats in a V)
    elif type(a) is not type(b) or a != b:
        yield "%s: %r | %r" % (path, a, b)


# ----------------------------------------------------------------------------------------------- scenarios
def op(name, **k):
    return dict(k, op=name)


def age(jid, minutes):          # the job's last sign of life was so long ago
    t = {"$t": -60 * minutes - 5.3}
    return op("sql", sql="UPDATE jobs SET last_progress_at=?, running_since=?, created_at=? WHERE id=?", args=[t, t, t, jid])


START = [op("clock", s=3605.3), op("session", b={"name": "s"}, key="session_id", **{"as": "s1"})]     # (silence never counts from before the start)
NEVER = op("sql", sql="PRAGMA busy_timeout=20")


def job(name="j1", backend="mac", sid="$s1", label=None, **b):
    b = dict(b, backend=backend, label=label or "%s '%s' 100%%" % (name, backend), session_id=sid)
    return op("create", b=b, key="job_id", **{"as": name})


def spawn(p, stubborn=False):
    return op("spawn", key="", stubborn=stubborn, **{"as": p})


def lease(name, jid, backend="mac", **b):
    return op("lease", b=dict(b, session_id="$s1", job_id=jid, backend=backend), key="lease_id", **{"as": name})


DRAINED = [op("drain", ok=True), op("drain", ok=True)]


def scripted():
    out = []
    add = lambda name, *ops: out.append({"name": name, "ops": START + [x for o in ops for x in (o if isinstance(o, list) else [o])]})  # noqa
    rep = lambda jid, relay=False, **b: op("report", jid=jid, b=b, relay=relay)  # noqa
    pro = lambda jid, relay=False, **b: op("progress", jid=jid, b=b, relay=relay)  # noqa
    J = "$j1"
    clock = lambda s: op("clock", s=s)  # noqa
    view = op("view", jid=J)
    # every state report from every state, on every backend, local and relayed
    states = ["running", "pausing", "paused", "resuming", "needs_relaunch", "finished"]
    extras = [{}, {"exited": True}, {"released": True}, {"reason": "sleep"}, {"reason": "quota", "exited": True, "released": True}]
    for backend in ("mac", "colab", "kaggle"):
        for relay in (False, True):
            for fr in states:
                ops = []
                for to in states:
                    for n, e in enumerate(extras):
                        if (to != "paused" and n in (3, 4)) or (relay and backend == "mac" and n):
                            continue
                        ops += [job(), pro(J, relay, step=5)]
                        if fr != "running":
                            ops.append(op("sql", sql="UPDATE jobs SET state=?, desired=?, reason=? WHERE id=?",
                                          args=[fr, "paused" if fr in ("pausing", "paused") else "running",
                                                "user" if fr in ("pausing", "paused") else None, J]))
                        ops += [clock(3.3), rep(J, relay, state=to, **e), rep(J, relay, state=to, **e)]
                add("states %s relay=%s from %s" % (backend, relay, fr), ops)
    # requests in between, then reports
    for backend in ("mac", "colab", "kaggle"):
        for kind in ({}, {"resume_cmd": "user/notebook"}, {"needs_mac": True, "private": True}):
            if backend == "mac" and kind.get("resume_cmd"):
                continue
            for req in (op("pause", jid=J), op("pause", jid=J, exit=True), op("pause", jid=J, reason="sleep"), op("stop_after", jid=J),
                        op("cancel", jid=J), op("resume", jid=J)):
                ops = []
                for e in ({}, {"exited": True}, {"released": True, "reason": "user"}):
                    ops += [job(backend=backend, **kind), pro(J, True, step=5), req, view, rep(J, True, state="paused", **e), view,
                            op("resume", jid=J), rep(J, True, state="paused", **e), rep(J, True, state="running"), pro(J, True, step=6),
                            op("cancel", jid=J), rep(J, True, state="paused", **e), rep(J, True, state="finished", end_reason="cancelled")]
                add("request %s %s %s" % (backend, kind, req), ops)
    add("bad states", job(), [op("report", jid=J, b=x) for x in ("running", "nope", 5, None, ["x"], {}, {"state": None}, {"state": ["running"]},
                                                               {"state": {}}, {"state": "paused", "reason": ["x"]}, {"state": "paused", "reason": 5},
                                                               {"state": "finished", "end_reason": "odd"}, {"state": True})],
        op("report", jid="j_nope", b="running"), pro("j_nope", step=1))
    odd = [None, "12", "1e3", "abc", "", True, 1.9, -1.9, -5, 0, 1e18, 9.3e18, 1e30, -1e30, 2 ** 62, [], {}, [1], "nan", "inf", " 7 "]
    for k in ("step", "total_steps", "epoch", "last_checkpoint_at", "compute_s", "vram_pct", "resumed_from_step"):
        for backend, relay in (("mac", False), ("colab", True)):
            add("odd %s %s" % (k, backend), job(backend=backend), pro(J, relay, step=100, compute_s=50.0),
                [x for v in odd for x in (clock(3.3), pro(J, relay, **{k: v}))])
    add("odd flags", job(backend="colab"), [pro(J, True, **b) for b in (
        {"state": ["x"]}, {"state": {"a": 1}}, {"state": "nope"}, {"state": 5}, {"exited": "yes"}, {"released": 1}, {"paused": "x", "step": 3},
        {"metrics": []}, {"metrics": {}}, {"metrics": {"loss": 1, "acc": "0.5", "odd": None, "bad": "x", "flag": True, "": 3, "l": [1]}, "run": "r", "private": 1},
        {"metrics": {"loss": 2.5}, "step": 9, "run": ""}, {"metrics": {"loss": 2.5}, "run": {"a": 1}}, {"wrapper": True, "pid": 5}, {"vram_pct": 97.5}, {"vram_pct": 98})])
    # metrics: a NaN flag and a loss spike
    add("metric flags", job(), [pro(J, step=n, metrics={"loss": 1.0 + n / 100}) for n in range(12)], pro(J, step=13, metrics={"loss": 40}),
        pro(J, step=14, metrics={"loss": "nan"}), job("j2", private=True), pro("$j2", step=1, metrics={"loss": None, "acc": 1}))
    # resuming from older checkpoints or none (tests 54, 79, 99, 100)
    for backend, relay in (("mac", False), ("kaggle", True), ("colab", True)):
        for at in (0, 2, 1000, 1048, 1051, 1200, 1300, -1, "2", 1e30):
            first = dict(step=at, resumed_from_step=at)
            for extra in ({}, {"state": "running"}, {"exited": True}):
                add("older checkpoint %s %s %s" % (backend, at, extra), job(backend=backend, resume_cmd="user/nb" if backend == "kaggle" else None),
                    pro(J, relay, step=600, compute_s=3600.0), pro(J, relay, step=1200, compute_s=7200.0), view, op("clean"),
                    pro(J, relay, **dict(first, **extra)), view, pro(J, relay, **first), pro(J, relay, step=2, paused=True), op("on_wake", why="test"),
                    op("resume", jid=J), view, pro(J, relay, **dict(first, state="running")), pro(J, relay, step=5, state="running"), view,
                    pro(J, relay, step=9, last_checkpoint_at={"$t": -3.3}), view, pro(J, relay, step=900, compute_s=9000.0),
                    pro(J, relay, step=9, resumed_from_step=9), op("pause", jid=J), op("resume", jid=J), pro(J, relay, step=0, resumed_from_step=0))
    add("another older checkpoint", job(), pro(J, step=1200, compute_s=7200.0), [pro(J, step=n, resumed_from_step=n) for n in (2, 2, 3, 0, 0, 3)], view, op("resume", jid=J), view)
    add("held runtime", job(backend="kaggle", resume_cmd="user/nb"), pro(J, True, step=1200, compute_s=7200.0, state="running"), op("pause", jid=J),
        pro(J, True, step=1200, state="paused", reason="user"), pro(J, True, step=1200, state="paused", reason="user", released=True),
        op("resume", jid=J), op("unpend", jid=J), pro(J, True, step=0, resumed_from_step=0, state="running"), pro(J, True, step=0, paused=True),
        op("resume", jid=J), pro(J, True, step=3), op("pause", jid=J), pro(J, True, step=4, state="paused", reason="user", released=True),
        op("resume", jid=J), view)
    # speed: relayed, local, with and without compute seconds
    add("step rate", job(), [x for n, s in enumerate((0.1, 3.3, 31.7, 905.3, 7.1, 5.9)) for x in (clock(s), pro(J, step=10 * n + 10), view)],
        pro(J, step=300, compute_s=10), pro(J, step=400, compute_s=20), pro(J, step=390, compute_s=30), pro(J, step=500, compute_s=30.1), view)
    # a control doc is refreshed for its step every 10 minutes
    add("doc step", job(backend="colab"), op("clean"), pro(J, True, step=1), op("clean"), pro(J, True, step=2), clock(605.7), pro(J, True, step=2),
        pro(J, True, step=3), op("clean"), pro(J, True, step=4, compute_s=5))
    # silence (tests 43, 75, 76, 106)
    for backend in ("colab", "kaggle"):
        for before in ([], [op("pause", jid=J)], [op("cancel", jid=J)], [op("pause", jid=J), rep(J, True, state="paused", reason="user")]):
            for m in (4, 11, 2000):
                add("silent %s %s %d" % (backend, before[:1], m), job(backend=backend, resume_cmd="user/nb"), pro(J, True, step=5),
                    lease("l1", J, backend, gpu=True), before, age(J, m), op("sql", sql="UPDATE leases SET granted_at=?", args=[{"$t": -60 * m}]),
                    op("check_jobs"), op("drain", ok=True), op("check_jobs"), op("drain", ok=False), op("drain", ok=True), op("check_jobs"),
                    op("drain", ok=True, jobs=[J]), view, op("check_jobs"), view, op("check_jobs"), op("final", jobs=[J, "j_nope"]),
                    pro(J, True, step=9, state="running"), pro(J, True, step=9, state="paused", reason="user"), op("resume", jid=J), op("heartbeat", sid="$s1", b={}))
        add("silent then released %s" % backend, job(backend=backend), pro(J, True, step=5), age(J, 30), DRAINED, op("check_jobs"),
            pro(J, True, step=9, state="paused", reason="quota", released=True), op("resume", jid=J), pro(J, True, step=10), view)
        add("old drains %s" % backend, job(backend=backend), pro(J, True, step=5), age(J, 30), DRAINED, clock(1205.7), view, op("check_jobs"), DRAINED, op("check_jobs"))
        add("silent then steps %s" % backend, job(backend=backend), pro(J, True, step=5), age(J, 30), DRAINED, op("check_jobs"), pro(J, True, step=10), view)
        add("cancel of a silent one %s" % backend, job(backend=backend), pro(J, True, step=5), age(J, 30), op("cancel", jid=J), op("final", jobs=[J]),
            pro(J, True, step=6, state="running"), op("cancel", jid=J))
        add("asleep %s" % backend, job(backend=backend), pro(J, True, step=5), age(J, 30), DRAINED, op("on_sleep"), op("check_jobs"), op("on_wake"),
            DRAINED, op("check_jobs"))
        add("queued lease %s" % backend, op("settings", b={"backends": {backend: False}}), job(backend=backend), pro(J, True, step=5),
            lease("l1", J, backend), op("sql", sql="UPDATE leases SET status='queued', granted_at=NULL"), age(J, 30), DRAINED, view, op("check_jobs"),
            op("sql", sql="UPDATE leases SET status='granted', granted_at=?", args=[{"$t": -300}]), view, op("check_jobs"), clock(605.7), DRAINED, view, op("check_jobs"))
    add("pushed notebook", job(backend="kaggle", resume_cmd="user/nb"), pro(J, True, step=5), op("pause", jid=J), rep(J, True, state="paused", released=True),
        op("resume", jid=J), view, op("unpend", jid=J), op("sql", sql="UPDATE jobs SET dispatched_gen=launch_gen, relaunch_wait=0"), view, age(J, 20), DRAINED,
        op("check_jobs"), age(J, 31), DRAINED, op("check_jobs"), op("resume", jid=J))
    add("mac silent", op("session", b={"name": "gone"}, key="session_id", **{"as": "s2"}), spawn("P1"), job("j1"), job("j2", sid="$s2"), job("j3", sid=None),
        job("j4", sid="$s2", pid="$P1"), [pro("$j%d" % n, step=1) for n in (1, 2, 3, 4)], op("end_session", sid="$s2"), [age("$j%d" % n, 60) for n in (1, 2, 3, 4)],
        op("check_jobs"), clock(905.3), op("check_jobs"), clock(605.7), op("check_jobs"), op("sql", sql="UPDATE sessions SET status='stale', last_heartbeat=?", args=[{"$t": -7200}]),
        op("check_jobs"), op("sql", sql="UPDATE sessions SET last_heartbeat=?", args=[{"$t": -90000}]), op("check_jobs"), op("cancel", jid="$j4"), op("resume", jid="$j2"),
        op("resume", jid="$j3"), pro("$j1", step=4), pro("$j2", step=4), op("resume_all"))
    for st, hb in (("stale", -3600), ("active", 0), ("ended", -900)):
        add("cancel, session %s" % st, job(), pro(J, step=1), age(J, 60), op("sql", sql="UPDATE sessions SET status=?, last_heartbeat=?, ended_at=?",
                                                                            args=[st, {"$t": hb}, {"$t": -900} if st == "ended" else None]), view, op("cancel", jid=J))
    # late reports of finished jobs (tests 35, 51, 137)
    me = {"pid": "$P1", "self_pid": True}
    add("finished stays finished", spawn("P1"), spawn("P2"), job(**me), pro(J, step=1, **me), op("cancel", jid=J), rep(J, state="finished", end_reason="cancelled", **me),
        rep(J, state="finished"), rep(J, state="running", **me), pro(J, step=7, state="running", **me), pro(J, step=8, metrics={"loss": 1}), rep(J, True, state="running"),
        rep(J, state="running", pid="$P2", self_pid=True, cwd="/tmp"), pro(J, step=1), rep(J, state="finished", end_reason="failed"), rep(J, state="running", cwd="tmp"))
    for b in ({}, {"exit_code": 3}, {"exit_code": 0}, {"exit_code": True, "failure_stage": "spawn"}, {"exit_code": 300}, {"failure_stage": "lease"},
              {"failure_stage": "odd"}, {"failure_stage": 5}, {"exit_code": "3", "failure_stage": "missing"}):
        add("wrapper failed %s" % b, job(), rep(J, state="finished", end_reason="failed", wrapper=True, **b), job("j2"),
            rep("$j2", True, state="finished", end_reason="failed", wrapper=True, **b), job("j3"), rep("$j3", state="finished", end_reason="failed", wrapper="yes", **b))
    # the wrapper of a job that died: its late exit report corrects the inferred failure, within 30 s and only then
    for wait, child in ((3.3, "$P1"), (31.7, "$P1"), (3.3, 5)):
        add("wrapper exit %s %s" % (wait, child), spawn("P1"), job(pid="$P1", managed_command=True), pro(J, step=1), op("kill", p="$P1"), op("check_jobs"),
            clock(wait), op("check_jobs"), rep(J, state="finished", wrapper=True, child_pid=child, end_reason="done"), rep(J, state="finished", wrapper=True, child_pid=child))
    add("wrapper after a user pause", spawn("P1"), job(pid="$P1", managed_command=True), pro(J, step=1), op("kill", p="$P1"), op("check_jobs"), op("pause", jid=J),
        rep(J, state="finished", wrapper=True, child_pid="$P1"))
    add("dies while owed", spawn("P1"), job(pid="$P1", private=True), pro(J, step=1, last_checkpoint_at={"$t": -185.3}), op("sql", sql="UPDATE jobs SET resume_owed=1"),
        op("kill", p="$P1"), op("check_jobs"), op("check_jobs"))
    # lingering kernels (test 136)
    for alive in ({}, {"process_alive": True}, {"process_alive": "yes"}):
        add("lingering %s" % alive, spawn("P1"), job(**me), lease("l1", J, ram_gb=4, cpu_cores=1), pro(J, step=5, **me), op("pause", jid=J),
            pro(J, step=5, state="paused", reason="user", exited=True, **dict(me, **alive)), op("check_jobs"), clock(31.7), op("check_jobs"), view, op("cancel", jid=J),
            op("kill", p="$P1"), op("check_jobs"))
        add("lingering, resume %s" % alive, spawn("P1"), job(**me), pro(J, step=5, **me), op("pause", jid=J), op("resume", jid=J),
            rep(J, state="paused", exited=True, **dict(me, **alive)), op("kill", p="$P1"), op("check_jobs"))
        add("lingering, finished %s" % alive, spawn("P1"), job(**me), lease("l1", J, ram_gb=4), pro(J, step=5, **me), rep(J, state="finished", exited=True, **dict(me, **alive)),
            clock(31.7), op("check_jobs"), op("kill", p="$P1"), op("check_jobs"))
    # Stop after next save
    for kind in ({}, me, dict(me, self_pgid=True), {"pid": "$P1"}):
        add("stop after save %s" % kind, spawn("P1"), job(**kind), lease("l1", J, ram_gb=1), pro(J, step=5, last_checkpoint_at={"$t": -30.3}, **kind), op("stop_after", jid=J),
            clock(3.3), pro(J, step=6, last_checkpoint_at={"$t": -45.3}, **kind), pro(J, step=7, last_checkpoint_at={"$t": -1.3}, **kind), view, op("settle"),
            op("stops_tick"), op("check_jobs"), op("stops_tick"), view, op("resume", jid=J), op("stop_after", jid=J, old=True),
            rep(J, state="paused", exited=True, **kind), op("stop_after", jid=J))
        add("stop %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("settle"), op("check_jobs"), op("stops_tick"),
            rep(J, state="finished", wrapper=True), rep(J, state="needs_relaunch"), view)
        add("stop and resume %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("settle"), op("resume", jid=J), rep(J, state="finished", wrapper=True),
            rep(J, state="finished", wrapper=True), op("stops_tick"), op("check_jobs"), view)
        add("stop, reported %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("settle"), rep(J, state="needs_relaunch"),
            view, op("check_jobs"))
        add("stop, cancelled %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("settle"), op("cancel", jid=J), op("check_jobs"), op("stops_tick"), view)
        add("slow to stop, cancelled %s" % kind, spawn("P1", True), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("cancel", jid=J), op("check_jobs"), op("kill", p="$P1"),
            op("check_jobs"), op("stops_tick"), view)
        # 90 s without a confirmation: frozen in place
        add("pausing for 90 s %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("pause", jid=J), op("check_jobs"), clock(95.3), op("check_jobs"), op("check_jobs"),
            op("resume", jid=J), op("pause", jid=J, exit=True), clock(95.3), op("check_jobs"), op("kill", p="$P1"), op("check_jobs"))
        add("dies %s" % kind, spawn("P1"), job(**kind), lease("l1", J, ram_gb=1), pro(J, step=5, last_checkpoint_at={"$t": -605.7}, **kind), op("kill", p="$P1"), op("check_jobs"),
            op("check_jobs"), op("resume", jid=J), op("cancel", jid=J))
    # sleep and wake with jobs in every state; privacy of the lines (test 107); a missed wake (test 19)
    for cloud in (False, True):
        ops = [op("settings", b={"pause_cloud_on_sleep": cloud}), spawn("P1"), op("tab", b={"title": "t", "private": True, "session_id": "$s1"}, key="tab_id", **{"as": "t1"})]
        n = 0
        for backend in ("mac", "colab", "kaggle"):
            for st in states:
                n += 1
                ops += [job("j%d" % n, backend, private=n % 5 == 0, tab_id="$t1" if n % 7 == 0 else None, needs_mac=n % 2 == 0), pro("$j%d" % n, backend != "mac", step=n),
                        op("sql", sql="UPDATE jobs SET state=?, desired=?, reason=? WHERE id=?",
                           args=[st, "paused" if st in ("pausing", "paused") else "running", "user" if st == "pausing" else "sleep" if st == "paused" else None, "$j%d" % n])]
        ops += [op("clean"), op("on_sleep"), op("on_sleep"), op("check_awake"), clock(3.3), rep("$j1", state="paused", reason="sleep"), rep("$j7", True, state="paused", reason="sleep"),
                rep("$j7", True, state="paused", reason="sleep", released=True), op("finish_sleep"), op("clean"), op("on_wake", why="wake notification"), op("on_wake"), op("resume_all"),
                op("pause_all"), op("on_sleep"), clock(31.7), op("check_awake"), clock(31.7), op("check_awake"), op("finish_sleep"), op("on_wake", why="100% '%s'")]
        add("sleep cloud=%s" % cloud, ops)
    for kind in ({"pid": "$P1"}, me, dict(me, self_pgid=True)):
        add("sleep with a stop open %s" % kind, spawn("P1", True), job(**kind), pro(J, step=1, **kind), op("stop", jid=J), op("on_sleep"), clock(3.3), op("on_wake"), view)
        # a process that takes its time to end
        add("slow to stop %s" % kind, spawn("P1", True), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), clock(3.3), rep(J, state="needs_relaunch"), rep(J, state="finished", wrapper=True),
            op("resume", jid=J), clock(3.3), rep(J, state="finished", wrapper=True), op("check_jobs"), rep(J, state="needs_relaunch"), op("kill", p="$P1"), rep(J, state="finished", wrapper=True),
            op("check_jobs"), view)
        add("slow to stop, relaunch %s" % kind, spawn("P1", True), job(**kind), pro(J, step=5, **kind), op("stop", jid=J), op("resume", jid=J), rep(J, state="needs_relaunch"), op("kill", p="$P1"),
            rep(J, state="needs_relaunch"), op("check_jobs"), view)
        add("resuming, dead %s" % kind, spawn("P1"), job(**kind), pro(J, step=5, **kind), op("pause", jid=J), rep(J, state="paused"), op("resume", jid=J), op("kill", p="$P1"), op("check_jobs"),
            clock(95.3), op("check_jobs"))
    for backend in ("colab", "kaggle"):
        for awake in (False, True):
            add("release around a wake %s %s" % (backend, awake), job(backend=backend, resume_cmd="user/nb", needs_mac=True), pro(J, True, step=1), op("on_sleep"), [op("on_wake")] if awake else [],
                op("relay", jid=J, which="p", items=[{"state": "paused", "reason": "sleep", "released": True, "exited": True}] * 2), op("heartbeat", sid="$s1", b={}), op("on_wake"), view)
    # the archive: a report brings the job back
    for st in states:
        for b in ({"step": 9}, {"step": 9, "state": "running"}, {"step": 9, "state": "paused"}, {"state": "finished"}):
            add("archived %s %s" % (st, b), job(backend="colab"), pro(J, True, step=5), op("sql", sql="UPDATE jobs SET archived_at=?, archive_reason='x', state=?, exited=1, released=1",
                                                                                          args=[{"$t": -500}, st]),
                op("cancel", jid=J), op("stop_after", jid=J), op("pause_all"), op("resume_all"), op("on_wake"), pro(J, True, **b), rep(J, True, **dict({"state": "running"}, **b)), view)
    # relay items (tests 53, 77)
    items = [{"kind": "progress", "step": 10, "seq": 1, "received_at": {"$t": -50}}, {"kind": "event", "msg": "relayed", "level": "warn", "seq": 2, "received_at": {"$t": -49}},
             {"kind": "event", "seq": 3}, {"kind": "event", "msg": {"a": [1, "token=abcdefgh"]}, "level": 5, "private": True, "seq": 4}, {"step": 11, "seq": 5, "state": "running"},
             "text", 5, None, {"kind": 5, "step": 12, "seq": 6}, {"kind": None, "step": 13, "seq": 7}, {"seq": 8, "state": "odd"}, {"seq": 9, "state": ["running"]},
             {"seq": 10, "step": 1e30}, {"seq": 11, "step": 14, "metrics": {"loss": 1}}, {"seq": True, "step": 15}, {"seq": "12", "step": 16}, {"seq": 12.5, "step": 17}, {}]
    metrics = [{"kind": "metrics", "seq": n + 1, "received_at": {"$t": n}, "metrics": m} for n, m in enumerate((
        [{"name": "loss", "step": s, "value": s} for s in range(3)], [{"name": "loss", "step": 5, "value": 1}, {"name": "loss", "step": 6, "value": 2, "version": {"not": "a version"}},
                                                                      {"name": "loss", "step": 7, "value": 3}], None, [], 5, True, 1.5, "abc", {"a": 1}, [None, 5, "x", {}, {"name": None}],
        [{"name": "acc", "run": "other", "value": "0.5", "session_id": "s_x", "job_id": "j_x", "private": False}, {"name": ["x"], "value": {}, "step": "4", "run": None}]))]
    metrics.append({"kind": "metrics", "seq": 90, "private": True, "metrics": [{"name": "hidden", "value": 1}]})
    for backend in ("colab", "mac"):
        add("relay items %s" % backend, job(backend=backend), op("relay", jid=J, which="p", items=items), op("relay", jid=J, which="p", items=items), op("pause", jid=J),
            op("relay", jid=J, which="p", items=[{"seq": 40, "state": "running", "step": 20}, {"seq": 41, "state": "paused", "step": 21}]),
            # the numbers start again: within a minute (still the old series), then later (a new one)
            op("relay", jid=J, which="p", items=[{"seq": 1, "received_at": {"$t": 0}, "step": 31}]), op("relay", jid=J, which="p", items=[{"seq": 1, "received_at": {"$t": 100}, "step": 32}]),
            op("relay", jid=J, which="p", items=[{"seq": 1, "received_at": {"$t": 101}, "step": 33}, {"seq": 2, "received_at": {"$t": -500}, "step": 34}, {"seq": 3, "step": 35}]),
            op("relay", jid=J, which="m", items=metrics), op("relay", jid=J, which="m", items=metrics), op("relay", jid="j_nope", which="p", items=items), op("relay", jid=J, which="p", items=[]),
            op("cancel", jid=J), op("relay", jid=J, which="p", items=[{"seq": 50, "step": 40, "state": "running"}]))
    add("relay, database locked", NEVER, job(backend="colab"), op("lock"), op("relay", jid=J, which="p", items=items[:3]), op("relay", jid=J, which="m", items=metrics[:2]), op("unlock"),
        op("relay", jid=J, which="p", items=items[:3]), op("relay", jid=J, which="m", items=metrics[:2]))
    trig = lambda t, when, do: op("sql", sql="CREATE TRIGGER x_%s BEFORE INSERT ON %s WHEN %s BEGIN %s; END" % (t, t, when, do))  # noqa
    add("relay, rows the database refuses", job(backend="colab"), trig("metrics", "NEW.step=6", "SELECT RAISE(ABORT, 'no')"), op("relay", jid=J, which="m", items=metrics[:3]),
        trig("quarantine", "1", "SELECT RAISE(ABORT, 'no')"), op("relay", jid=J, which="p", items=[{"seq": 1, "state": {}}, {"seq": 2, "step": 3}]),
        op("relay", jid=J, which="p", items=[{"seq": 2, "step": 3}]), op("sql", sql="DROP TRIGGER x_metrics"), op("sql", sql="DROP TRIGGER x_quarantine"),
        trig("metrics", "1", "INSERT INTO nope VALUES (1)"),
        op("relay", jid=J, which="m", items=metrics[6:]), op("relay", jid=J, which="p", items=[{"seq": 3, "step": 4, "metrics": {"a": 1}}, {"seq": 4, "step": 5}]))
    # a relaunched Colab job that still reads the old pause (test 65)
    rel = [job(backend="colab", needs_mac=True), pro(J, True, step=200, state="running"), op("pause", jid=J), pro(J, True, state="paused", reason="user", released=True), op("resume", jid=J)]
    add("relaunched reads the old pause", rel, op("clean"), pro(J, True, state="paused", reason="user"), pro(J, True, paused=True), pro(J, True, state="running"),
        pro(J, True, step=200, state="running", resumed_from_step=200), pro(J, True, step=260), op("pause", jid=J), pro(J, True, step=300, state="paused", reason="user"))
    add("relaunched and paused", rel, op("pause", jid=J), pro(J, True, state="paused", reason="user"), pro(J, True, step=200, state="running"))
    add("released twice", rel, pro(J, True, step=200, state="paused", reason="user", released=True))
    add("held for sleep", rel, pro(J, True, state="paused", reason="sleep"), pro(J, True, state="running"), pro(J, True, step=210))
    add("paused by hand", rel, rep(J, state="paused", reason="quota"))
    return out


def fuzz(rnd):
    """A random walk over three jobs of any kind."""
    ops = START + [spawn("P1"), spawn("P2"), op("tab", b={"title": "t", "session_id": "$s1"}, key="tab_id", **{"as": "t1"}),
                   op("settings", b={"pause_cloud_on_sleep": rnd.random() < .4})]
    kinds = {}
    for n in (1, 2, 3):
        backend = rnd.choice(["mac", "mac", "colab", "kaggle"])
        b = {"private": rnd.random() < .2, "tab_id": rnd.choice([None, "$t1"]), "needs_mac": rnd.random() < .4}
        if backend == "mac" and n < 3:
            b.update(rnd.choice([{}, {"pid": "$P%d" % n}, {"pid": "$P%d" % n, "self_pid": True}, {"pid": "$P%d" % n, "self_pid": True, "self_pgid": True}]))
        if backend == "kaggle" and rnd.random() < .7:
            b["resume_cmd"] = "user/nb"
        kinds["$j%d" % n] = (backend, {k: b[k] for k in ("pid", "self_pid", "self_pgid") if k in b})
        ops.append(job("j%d" % n, backend, sid=rnd.choice(["$s1", "$s1", None]), **b))
        if rnd.random() < .5:
            ops.append(lease("l%d" % n, "$j%d" % n, backend, ram_gb=rnd.choice([1, 40]), gpu=rnd.random() < .3))
    step = [100]

    def payload(jid, state=None):
        backend, me = kinds[jid]
        b = {}
        if rnd.random() < .7:
            step[0] += rnd.choice([0, 1, 10, 500, -3])
            b["step"] = rnd.choice([step[0]] * 8 + [str(step[0]), None, 0, 1e30])
        if rnd.random() < .4:
            b["compute_s"] = step[0] * rnd.choice([1.5, 6.5])
        if rnd.random() < .3:
            b["last_checkpoint_at"] = {"$t": -rnd.choice([1.3, 30.3, 905.3])}
        if rnd.random() < .15:
            b["resumed_from_step"] = rnd.choice([0, 1, step[0], step[0] - 50])
        if rnd.random() < .5 and me:
            b.update(me)
        for k in ("exited", "released", "paused", "process_alive", "wrapper"):
            if rnd.random() < .12:
                b[k] = True
        if rnd.random() < .1:
            b["metrics"] = {"loss": rnd.choice([1, 2.5, "nan", None])}
        if state or rnd.random() < .5:
            b["state"] = state or rnd.choice(["running", "running", "paused", "paused", "finished", "needs_relaunch", "pausing", "resuming"])
            if rnd.random() < .5:
                b["reason"] = rnd.choice(["user", "sleep", "guard", "quota", "heat", "odd", None])
        return b
    seq = {"p": 0, "m": 0}
    for _ in range(rnd.randint(15, 40)):
        jid = "$j%d" % rnd.randint(1, 3)
        relay = kinds[jid][0] != "mac"
        x = rnd.random()
        if x < .3:
            ops.append(op("progress", jid=jid, b=payload(jid), relay=relay))
        elif x < .42:
            b = payload(jid, rnd.choice(["running", "paused", "paused", "finished", "needs_relaunch"]))
            ops.append(op("report", jid=jid, b=b, relay=relay and rnd.random() < .8))
        elif x < .5:
            which, its = rnd.choice(["p", "p", "m"]), []
            for _i in range(rnd.randint(1, 3)):
                seq[which] += rnd.choice([1, 1, 1, 0, -2])
                it = {"kind": "metrics", "metrics": [{"name": "loss", "value": 1, "step": 1}]} if which == "m" else \
                    rnd.choice([payload(jid), payload(jid), {"kind": "event", "msg": "e"}, {"state": []}])
                its.append(dict(it, seq=seq[which], received_at={"$t": rnd.choice([0, 0, 0, 90, -90])}))
            ops.append(op("relay", jid=jid, which=which, items=its))
        elif x < .7:
            ops.append(rnd.choice([op("pause", jid=jid), op("pause", jid=jid), op("pause", jid=jid, exit=True), op("pause", jid=jid, reason=rnd.choice(["sleep", "guard", "heat"])),
                                   op("resume", jid=jid), op("resume", jid=jid), op("resume", jid=jid), op("cancel", jid=jid), op("stop_after", jid=jid), op("stop_after", jid=jid),
                                   op("stop", jid=jid), op("pause_all"), op("resume_all")]))
            if ops[-1]["op"] == "stop":
                ops += [op("settle"), op("stops_tick")]
        elif x < .8:
            ops.append(op("clock", s=rnd.choice([3.3, 31.7, 95.3, 125.9, 605.7, 905.3, 1805.1, 90000.9])))
        elif x < .9:
            ops += rnd.choice([[op("check_jobs")], [op("check_jobs")], DRAINED + [op("check_jobs")], DRAINED + [age(jid, 11), op("check_jobs")], [op("drain", ok=False)]])
        elif x < .97:
            ops += rnd.choice([[op("on_sleep")], [op("on_wake")], [op("on_sleep"), op("finish_sleep")], [op("on_wake"), op("finish_sleep")], [op("check_awake")], [op("guard", status="tripped")],
                               [op("guard", status="ok")], [op("sql", sql="UPDATE jobs SET archived_at=? WHERE id=?", args=[{"$t": -9}, jid])], [op("unpend", jid=jid)],
                               [op("sql", sql="UPDATE sessions SET status='stale', last_heartbeat=?", args=[{"$t": rnd.choice([-300, -90000])}])]])
        else:
            ops.append(op("kill", p="$P%d" % rnd.randint(1, 2)))
        if rnd.random() < .15:
            ops.append(op("view", jid=jid))
    return {"name": "random", "ops": ops}


def main():
    binary, count, seed = os.path.abspath(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 120, int(sys.argv[3]) if len(sys.argv) > 3 else 1
    d = tempfile.mkdtemp(prefix="mlp-progress-")
    script = {"t0": float(int(time.time())), "mac": MAC, "scenarios": scripted() + [dict(fuzz(random.Random(seed * 100000 + n)), name="random %d/%d" % (seed, n)) for n in range(count)]}
    path = os.path.join(d, "script.json")
    json.dump(script, open(path, "w"))
    procs, t = [], time.time()
    for name, cmd in (("ref", [sys.executable, os.path.abspath(__file__), "--ref"]), ("native", [binary])):
        os.mkdir(os.path.join(d, name))
        procs.append(subprocess.Popen(cmd + [os.path.join(d, name), path], stdout=open(os.path.join(d, name + ".out"), "w"), stderr=open(os.path.join(d, name + ".err"), "w")))
    codes = [p.wait() for p in procs]
    a, b = Norm(script["t0"]), Norm(script["t0"])
    bad, steps, last = {}, 0, None
    with open(os.path.join(d, "ref.out")) as fa, open(os.path.join(d, "native.out")) as fb:
        for x, y in zip(fa, fb):
            x, y = json.loads(x), json.loads(y)
            if x["sc"] != last:
                a.ids, b.ids, last = {}, {}, x["sc"]
            steps += 1
            if (x["sc"], x["n"]) != (y["sc"], y["n"]):
                bad[x["sc"]] = (x["n"], ["out of step"])
                break
            if x["sc"] in bad:
                continue
            ds = list(diff(a.line(x), b.line(y)))
            if ds:
                bad[x["sc"]] = (x["n"], ds)
    total = sum(len(s["ops"]) for s in script["scenarios"])
    for sc, (n, ds) in list(bad.items())[:int(os.environ.get("SHOW", 8))]:
        s = script["scenarios"][sc]
        print("\n#%d %s, step %d: %s" % (sc, s["name"], n, json.dumps(s["ops"][n])[:400]))
        for x in ds[:12]:
            print("   ", x[:400])
    print("\n%d scenarios, %d of %d steps compared, %d scenarios differ, exit codes %s, %.1f s (ref | native), %s" % (
        len(script["scenarios"]), steps, total, len(bad), codes, time.time() - t, d))
    ok = not bad and steps == total and codes == [0, 0]
    if ok and not os.environ.get("KEEP"):
        shutil.rmtree(d)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    reference(*sys.argv[2:4]) if len(sys.argv) > 1 and sys.argv[1] == "--ref" else main()
