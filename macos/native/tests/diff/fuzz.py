"""Random sequences of valid and half-valid requests, ticks, clock jumps and samples: Python reference against native mlpd.

    python fuzz.py [--seeds a-b] [--steps n] [--ref-ref] [--bin <mlpd>] [--jobs 4] [--no-minimise] [--ignore <regex>]... [--show]

A seed always gives the same sequence. A difference is run again on fresh instances; if it is still there, the sequence is cut
down to the requests it needs. One that does not come back is only counted (a race between a signal and the look at its effect).
--show: print the sequence of the seeds and do nothing else. Default: seeds 1-120 with 70 steps, about a minute.
"""
import argparse
import json
import multiprocessing
import os
import queue
import random
import re
import signal
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness  # noqa: E402

DEAF = "trap '' TERM; exec sleep 300"
ODD = [None, "", 0, 1, -1, True, False, "x", "1", "nan", "inf", 1.5, "2.5", [], {}, [1], {"a": 1}, "é\n", " y ", 10 ** 9]
WORDS = ["loss", "Alpha run", "the /" "Users/me/x file", "token=abcdefgh", "see https://a.b/c?key=1", "Résumé", "why not", "x" * 300, "a@b.co and 10.0.0.1"]


class Gen(object):
    """Operations as plain data. What an operation creates has a name of its own ("{J7}": made by operation 7), so that the
    sequence still makes sense when other operations are left out: a name nobody made stands for an id that does not exist."""

    def __init__(self, seed, steps):
        self.r, self.ops = random.Random(seed), []
        self.S, self.J, self.L, self.T, self.P = [], [], [], [], []
        self.kind, self.pid_of, self.step = {}, {}, {}
        self.calm = self.r.random() < 0.5                       # half of the seeds have no odd values at all
        for _ in range(self.r.choice((1, 2, 2, 3))):
            self.session()
        while len(self.ops) < steps:
            self.r.choices([x[0] for x in OPS], [x[1] for x in OPS])[0](self)

    # ---- choosing
    def new(self, kind):
        name = "{%s%d}" % (kind, len(self.ops))
        getattr(self, kind).append(name)
        return name

    def pick(self, kind, gone=0.02):
        xs = getattr(self, kind)
        if not xs or self.r.random() < gone:
            return {"S": "s", "J": "j", "L": "l", "T": "t"}[kind] + "_000000000000"
        return self.r.choice(xs[-4:]) if self.r.random() < 0.8 else self.r.choice(xs)

    def one(self, *xs):
        return self.r.choice(xs)

    def p(self, x):
        return self.r.random() < x

    def body(self, d, keep=()):
        """Sometimes one value is replaced by an odd one, or left out."""
        if not self.calm and d and self.p(0.12):
            k = self.r.choice(sorted(d))
            if k not in keep:
                if self.p(0.3):
                    d.pop(k)
                else:
                    d[k] = self.r.choice(ODD)
        return d

    def add(self, *op):
        self.ops.append(list(op))

    def req(self, method, path, body=None, make=None):
        self.add("req", method, path, body, make)

    # ---- operations
    def session(self):
        n = self.new("S")
        self.req("POST", "/sessions", self.body({"name": "S%d" % len(self.ops), "task": self.r.choice(WORDS), "priority": self.one(1, 2, 2, 2, 3), "private": self.p(0.2),
                                                 "cwd": "{DIR}"}, ("private", "cwd")), [n, "session_id"])

    def heartbeat(self):
        self.req("POST", "/sessions/%s/heartbeat" % self.pick("S"), self.one({}, {}, {}, {"keepalive": True}, {"holding": "the GPU"},
                                                                          {"capacity": [{"backend": "colab", "gpu_count": self.one(0, 1, 2), "vram_total_gb": 16, "vram_used_gb": self.one(1, 15.5)}]}))

    def session_misc(self):
        s = self.pick("S")
        x = self.r.randrange(8)
        if x == 0:
            self.req("DELETE", "/sessions/" + s)
        elif x == 1:
            self.req("POST", "/sessions/%s/priority" % s, self.body({"priority": self.one(1, 2, 3)}))
        elif x == 2:
            self.req("POST", "/sessions/%s/notes" % s, self.body({"text": self.r.choice(WORDS)}))
        elif x == 3:
            self.req("POST", "/sessions/%s/commands" % s, self.body({"kind": self.one("pause", "resume", "cancel", "stop_after_save", "set_priority"), "job_id": self.pick("J"), "value": 2}))
        elif x == 4:
            self.req("GET", "/sessions/%s/inbox%s" % (s, self.one("", "?peek=1", "?peek=0")))
        elif x == 5:
            self.req("POST", "/sessions/%s/%s" % (s, self.one("pause", "resume")))
        else:
            self.req("POST", self.one("/pause-all", "/resume-all"), {})

    def spawn(self):
        n = self.new("P")
        self.add("spawn", n, self.one("sleep 300", "sleep 300", "sleep 300 & sleep 301", DEAF))
        return n

    def job(self):
        d = {"session_id": self.pick("S"), "label": self.one("train", "eval", "build", "Alpha run"), "explanation": "See whether it works."}
        b = self.one("mac", "mac", "mac", "mac", "colab", "kaggle")
        d["backend"] = b
        if self.p(0.3):
            d["total_steps"] = 1000
        if self.p(0.2):
            d["private"] = True
        if self.p(0.3) and self.T:
            d["tab_id"] = self.pick("T")
        if self.p(0.5):
            d["resume_cmd"] = "sleep 320" if b == "mac" else "user/nb"
        if self.p(0.2):
            d["checkpoint_dir"] = "/tmp/ck"
        if self.p(0.15):
            d.pop("explanation")
        if self.p(0.1):
            d["managed_command"] = True
        pid = None
        if b == "mac" and self.p(0.6):
            free = [p for p in self.P if list(self.pid_of.values()).count(p) < 2]       # (three jobs with one process: the
            #   original writes their "detached" events in the order of their random ids)
            pid = d["pid"] = self.spawn() if self.p(0.85) or not free else self.r.choice(free)
            x = self.r.random()
            if x < 0.75:
                d["self_pid"] = True
            if x < 0.4:
                d["self_pgid"] = True
        n = self.new("J")
        self.kind[n], self.pid_of[n], self.step[n] = b, pid, 0
        self.req("POST", "/jobs", self.body(d, ("pid", "self_pid", "self_pgid", "resume_cmd")), [n, "job_id"])
        if self.p(0.5):
            self.lease(n)

    def lease(self, j=None):
        j = j or (self.pick("J") if self.p(0.6) else None)
        n = self.new("L")
        d = {"session_id": self.pick("S"), "backend": self.kind.get(j, "mac"), "cpu_cores": self.one(1, 2, 4, 6), "ram_gb": self.one(1, 2, 8, 20), "est_minutes": self.one(5, 60, 600)}
        if j:
            d["job_id"] = j
        if self.p(0.2):
            d["gpu"] = True
        if self.p(0.1):
            d["private"] = True
        if self.p(0.15) and self.P:
            d["waiter_pid"] = self.r.choice(self.P)
            d["claim_required"] = True
        self.req("POST", "/leases", self.body(d, ("waiter_pid",)), [n, "lease_id"])

    def lease_misc(self):
        if self.p(0.75) or not self.P:
            self.req("DELETE", "/leases/" + self.pick("L"))
        else:
            self.req("POST", "/leases/%s/claim" % self.pick("L"), {"session_id": self.pick("S"), "job_id": self.pick("J"), "waiter_pid": self.r.choice(self.P)})

    def control(self):
        j = self.pick("J")
        a = self.r.choices(("pause", "resume", "stop", "cancel", "stop-after-save", "stop-after-epoch", "restore"), (6, 7, 3, 1, 2, 1, 1))[0]
        self.req("POST", "/jobs/%s/%s" % (j, a), self.body({"reason": self.one("user", "user", "sleep", "guard", "quota", "heat")}) if a in ("pause", "stop") and self.p(0.6) else {})

    def who(self, j):
        """What mlp.py says about its process with a report."""
        p = self.pid_of.get(j)
        return {} if p is None or self.p(0.2) else {"pid": p, "self_pid": True} if self.p(0.8) else {"pid": p}

    def report(self):
        j = self.pick("J")
        st = self.r.choices(("running", "paused", "finished", "needs_relaunch", "pausing", "resuming"), (5, 6, 2, 1, 1, 1))[0]
        d = dict({"state": st}, **self.who(j))
        if st in ("paused", "finished") and self.p(0.5):
            d["exited"] = True
        if st == "paused" and self.kind.get(j) != "mac" and self.p(0.7):
            d["released"] = True
        if st == "paused" and self.p(0.3):
            d["reason"] = self.one("user", "guard", "sleep", "heat")
        if st == "finished":
            d["end_reason"] = self.one("done", "failed", "stopped", "cancelled")
        if self.p(0.1):
            d.update(wrapper=True, child_pid=self.pid_of.get(j) or 999999, exit_code=self.one(0, 1))
        self.req("POST", "/jobs/%s/state" % j, self.body(d, ("pid", "self_pid", "child_pid")))

    def progress(self):
        j = self.pick("J")
        n = self.step[j] = max(0, self.step.get(j, 0) + self.one(1, 10, 100, -50))
        d = dict({"step": n, "compute_s": n * 2}, **self.who(j))
        if self.p(0.3):
            d["last_checkpoint_at"] = 1000 + n
        if self.p(0.3):
            d["metrics"] = {"loss": round(1.0 / (n + 1), 4), "acc": self.one(0.5, "0.7", "nan")}
        if self.p(0.1):
            d["resumed_from_step"] = self.one(0, n, max(0, n - 5))
        if self.p(0.1):
            d.update(self.one({"paused": True}, {"exited": True}, {"vram_pct": 96}, {"vram_pct": 20}, {"state": "running"}, {"epoch": 1.5}, {"total_steps": 500}))
        self.req("POST", "/jobs/%s/progress" % j, self.body(d, ("pid", "self_pid", "step", "compute_s")))

    def look(self):
        j = self.pick("J")
        self.req("GET", self.one("/jobs/%s/control" % j, "/jobs/" + j, "/jobs/%s/details" % j, "/publish/preview", "/state?compact=1", "/job-history", "/job-history?kind=archived", "/leases", "/jobs?state=paused", "/events?limit=5"))

    def records(self):
        x = self.r.randrange(9)
        s, t = self.pick("S"), self.pick("T")
        if x <= 1 or not self.T:
            n = self.new("T")
            return self.req("POST", "/tabs", self.body({"session_id": s, "title": self.r.choice(WORDS), "private": self.p(0.2)}, ("private",)), [n, "tab_id"])
        own = {"session_id": s} if self.p(0.5) else {"tab_id": t}
        if x == 2:
            self.req("PUT", "/tabs/%s/%s" % (t, self.one("plan", "health", "facts")), [self.body({"step": "a", "metric": "loss", "now": 1.5, "label": self.r.choice(WORDS), "value": 2, "private": self.p(0.3)}), self.r.choice(WORDS)][:self.one(1, 2)])
        elif x == 3:
            self.req("POST", "/events", self.body(dict(own, msg=self.r.choice(WORDS), level=self.one("info", "warn"), job_id=self.pick("J"))))
        elif x == 4:
            self.req("POST", "/metrics", [self.body(dict(own, run="r%d" % self.one(1, 2), name=self.one("loss", "acc"), step=i, value=self.one(1, 0.5, 30, "nan"))) for i in range(self.one(1, 4, 12))])
        elif x == 5:
            self.req("POST", "/panels", self.body(dict(own, panel_id=self.one("p1", "p2"), title=self.r.choice(WORDS), kind=self.one("text", "stat", "table"), spec={"text": self.r.choice(WORDS), "value": 1, "columns": ["a"], "rows": [[1], ["x"]]})))
        elif x == 6:
            self.req("POST", self.one("/baselines", "/decisions", "/versions"), self.body(dict(own, metric="acc", value=0.9, what="w", why=self.r.choice(WORDS), artifact="m", version="1")))
        elif x == 7:
            self.req("DELETE", self.one("/tabs/" + t, "/panels/p1"))
        else:
            self.req("PUT", "/jobs/%s/explanation" % self.pick("J"), self.body({"explanation": self.r.choice(WORDS), "session_id": s}))

    def settings(self):
        self.req("PUT", "/settings", self.body(dict([self.r.choice([
            ("max_mac_jobs", self.one(0, 1, 2)), ("max_cpu_cores", self.one(0, 4, 8)), ("max_ram_gb", self.one(0, 5, 30)), ("mac_gpu_slots", self.one(0, 1, 2)), ("ram_headroom_gb", self.one(4, 8, 12.5)),
            ("cpu_cap_pct", self.one(0, 30, 80)), ("gpu_cap_pct", self.one(0, 50)), ("fan_limit", self.one("quiet", "balanced", "full")), ("guard_mode", self.one("growth", "strict")),
            ("backends", {self.one("mac", "colab", "kaggle"): self.p(0.6)}), ("pause_cloud_on_sleep", self.p(0.5)), ("swap_growth_mb", self.one(50, 256)), ("wake_grace_s", self.one(0, 60, 180))])])))

    def cleanup(self):
        self.req("POST", "/jobs/cleanup", {"apply": True} if self.p(0.5) else {})

    def tick(self):
        self.add("tick", self.one(1, 1, 1, 2, 3))

    def clock(self):
        self.add("clock", self.r.choices((2, 10, 31, 46, 61, 91, 125, 200, 605, 1000, 4000, 90000), (4, 6, 6, 8, 8, 4, 5, 3, 3, 1, 1, 0.6))[0], self.one(1, 1, 3, 5))

    def nap(self):
        self.add("nap", self.one(15, 30, 500))

    def sample(self):
        self.add("sample", self.one({"ram_available_gb": 3.0}, {"ram_available_gb": 3.0}, {"ram_available_gb": 40.0}, {"ram_available_gb": 40.0}, {"ram_available_gb": 12.0}, {"swap_used_mb": 900.0}, {"swap_used_mb": 0.0},
                                    {"pressure": "critical"}, {"pressure": "normal"}, {"cpu_pct": 95.0}, {"cpu_pct": 5.0}, {"gpu_pct": 99}, {"gpu_pct": 5}), self.one(1, 2, 3, 4))

    def fan(self):
        self.add("fan", self.one(5000, 5000, 3400, 1500), self.one(0, 7, 12, 30), 1)

    def kill(self):
        if self.P:
            self.add("kill", self.r.choice(self.P))

    def wake(self):
        self.req("POST", "/system/wake")

    def restart(self):
        self.add("restart", self.p(0.4))


OPS = [(Gen.session, 1), (Gen.heartbeat, 9), (Gen.session_misc, 4), (Gen.job, 9), (Gen.lease, 4), (Gen.lease_misc, 3), (Gen.control, 13), (Gen.report, 11), (Gen.progress, 10), (Gen.look, 5), (Gen.records, 7),
       (Gen.settings, 4), (Gen.cleanup, 1), (Gen.tick, 11), (Gen.clock, 9), (Gen.nap, 0.6), (Gen.sample, 6), (Gen.fan, 4), (Gen.kill, 3), (Gen.wake, 0.5), (Gen.restart, 0.5)]


def play(ops, ports, o):
    """Run the operations on a fresh pair. -> (finding or None, note or None, number of operations done, requests)"""
    both = harness.Both(ports, binary=o.bin, ref_ref=o.ref_ref, ignore=o.ignore, max_diffs=1)
    both.settle = True
    names, note, done = {}, None, 0

    def fill(v):
        if isinstance(v, str):
            if re.match(r"^\{P\d+\}$", v):         # (never the pid of one that is gone: it might be somebody else's by now)
                return names[v] if v in names and all(x.p.returncode is None for x in names[v].v_proc) else 999999
            return re.sub(r"\{([SJLTP])\d+\}|\{DIR\}", lambda m: both.dir if m.group(0) == "{DIR}" else str(names.get(m.group(0), "%s_000000000000" % m.group(1).lower())), v)
        if isinstance(v, dict):
            return {k: fill(x) for k, x in v.items()}
        return [fill(x) for x in v] if isinstance(v, list) else v

    try:
        both.start()
        for op in ops:
            k = op[0]
            if k == "req":
                r = both.req(op[1], fill(op[2]), fill(op[3]))
                if op[4] and isinstance(r.a, dict) and op[4][1] in r.a and isinstance(r.b, dict) and op[4][1] in r.b:
                    names[op[4][0]] = r[op[4][1]]
            elif k == "spawn":
                names[op[1]] = both.spawn(op[2])
            elif k == "kill" and op[1] in names:
                both.kill(names[op[1]])
            elif k == "tick":
                both.tick(op[1])
            elif k == "clock":
                both.clock(op[1], tick=op[2])
            elif k == "nap":
                both.nap(op[1])
            elif k == "sample":
                both.sample(tick=op[2], **op[1])
            elif k == "fan":
                if op[2]:
                    both.clock(op[2])
                both.fan(op[1], tick=op[3])
            elif k == "restart":
                both.restart(crash=op[1])
            done += 1
            if both.found:                      # (also those a scenario would go on after)
                break
        else:
            both.check()
            both.stop()
    except harness.Stop as e:
        note = str(e) if str(e) != "differs" else None
    except Exception:
        note = traceback.format_exc()
    finally:
        try:
            both.close()
        except Exception:
            note = (note or "") + traceback.format_exc()
    return (both.found[0] if both.found else None), note, done, both.steps


def group(res):
    f, note, _, _ = res
    return f["group"] if f else note and "note"


def minimise(ops, want, ports, o, budget=60):
    """Delta debugging: leave out ever smaller pieces while the same difference stays."""
    t_end = time.time() + budget
    n = 2
    while len(ops) >= 2 and time.time() < t_end:
        size, i, smaller = max(1, len(ops) // n), 0, False
        while i < len(ops) and time.time() < t_end:
            less = ops[:i] + ops[i + size:]
            if less and group(play(less, ports, o)) == want:
                ops, smaller = less, True
            else:
                i += size
        if size == 1 and not smaller:
            break
        n = n if smaller and size > 1 else min(len(ops), n * 2)
    return ops


def one(seed, ports, o):
    """-> (seed, "same" | "differs" | "gone again", finding, note, operations, requests)"""
    ops = Gen(seed, o.steps).ops
    res = play(ops, ports, o)
    steps = res[3]
    if group(res) is None:
        return seed, "same", None, None, [], steps
    ops = ops[:res[2] + 1]
    again = play(ops, ports, o)
    if group(again) is None:
        return seed, "gone again", res[0], res[1], [], steps + again[3]
    if o.minimise:
        ops = minimise(ops, group(again), ports, o)
        last = play(ops, ports, o)
        again = last if group(last) == group(again) else again
    return seed, "differs", again[0], again[1], ops, steps


def worker(k, tasks, results, o):
    def told(*a):
        traceback.print_stack(a[1])
        sys.exit(1)
    signal.signal(signal.SIGTERM, told)
    ports = (o.base_port + 2 * k, o.base_port + 2 * k + 1)
    while True:
        seed = tasks.get()
        if seed is None or os.getppid() == 1:
            return
        try:
            results.put(one(seed, ports, o))
        except BaseException as e:
            results.put((seed, "differs", None, traceback.format_exc(), [], 0))
            if not isinstance(e, Exception):
                return                  # told to stop, or the ports are taken


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="1-120")
    ap.add_argument("--steps", type=int, default=70)
    ap.add_argument("--ref-ref", action="store_true")
    ap.add_argument("--bin", default=os.environ.get("MLPD") or os.path.join(harness.NATIVE, "build", "mlpd"))
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--ignore", action="append", default=[])
    ap.add_argument("--no-minimise", dest="minimise", action="store_false")
    ap.add_argument("--base-port", type=int, default=7817)
    ap.add_argument("--show", action="store_true")
    o = ap.parse_args()
    a, _, b = o.seeds.partition("-")
    seeds = list(range(int(a), int(b or a) + 1))
    if o.show:
        for s in seeds:
            print("seed %d" % s)
            for op in Gen(s, o.steps).ops:
                print("  " + json.dumps(op, ensure_ascii=False))
        return 0
    if not o.ref_ref and not os.path.exists(o.bin):
        sys.exit("no native build at %s (--bin or MLPD=…)" % o.bin)
    tasks, results = multiprocessing.Queue(), multiprocessing.Queue()
    n = min(max(1, o.jobs), 4, len(seeds))
    for s in seeds + [None] * n:
        tasks.put(s)
    ws = [multiprocessing.Process(target=worker, args=(k, tasks, results, o)) for k in range(n)]
    for w in ws:
        w.start()
    t0, bad, gone, steps, seen = time.time(), [], [], 0, {}
    try:
        for _ in seeds:
            while True:
                try:
                    seed, how, f, note, ops, st = results.get(timeout=5)
                    break
                except queue.Empty:
                    if not any(w.is_alive() for w in ws):
                        sys.exit("the workers are gone: %s" % [w.exitcode for w in ws])
            steps += st
            if how == "gone again":
                gone.append(seed)
                print("seed %d: a difference that did not come back when run again: %s" % (seed, f["path"] if f else (note or "")[:300]), flush=True)
            elif how == "differs":
                bad.append(seed)
                g = f["group"] if f else "note"
                if g in seen:
                    print("\nseed %d DIFFERS like seed %d: %s" % (seed, seen[g], g), flush=True)
                    continue
                seen[g] = seed
                print("\nseed %d DIFFERS (--seeds %d --steps %d)%s" % (seed, seed, o.steps, "; needs only:" if o.minimise else ""))
                print(harness.pretty(f) if f else "    " + (note or "").replace("\n", "\n    "), flush=True)
    finally:
        for w in ws:
            w.join(0.5 if sys.exc_info()[0] else 10)
            if w.is_alive():
                w.terminate()
    print("\n%d of %d seeds the same, %d differ%s, %d not reproducible%s, %d requests, %.0f s%s" % (
        len(seeds) - len(bad) - len(gone), len(seeds), len(bad), " (%s)" % ", ".join(map(str, bad)) if bad else "", len(gone), " (%s)" % ", ".join(map(str, gone)) if gone else "",
        steps, time.time() - t0, " (Python against Python)" if o.ref_ref else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
