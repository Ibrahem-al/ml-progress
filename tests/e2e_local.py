"""End-to-end test of the local coordinator with real mlp.py training processes.
Run against the isolated test instance (tests/test_instance.sh -> :7778) because it simulates
sleep, trips the guard and uses pause-all, which would also touch real jobs on :7777.

    MLP_URL=http://127.0.0.1:7778 venv/bin/python tests/e2e_local.py
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import warnings

warnings.filterwarnings("ignore")
import requests  # noqa: E402

U = os.environ.get("MLP_URL", "http://127.0.0.1:7778")


def _port_of(url):
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
        return u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        sys.exit("bad MLP_URL %r" % url)


def _refuse_live(url):
    """Never run against the live coordinator on :7777 (the user's real jobs)."""
    if _port_of(url) == 7777:
        sys.exit("refusing to run against %s: :7777 is the live coordinator with real jobs. Start the isolated "
                 "instance (tests/test_instance.sh) and use MLP_URL=http://127.0.0.1:7778" % url)


_refuse_live(U)

BASE = os.path.expanduser("~/.ml-progress")
PY = os.path.join(BASE, "venv", "bin", "python")
SELFTEST = os.path.join(BASE, "client", "mlp_selftest.py")
# where the coordinator under test writes logs/ and run/: MLP_HOME if given, else the temp home that
# tests/test_instance.sh uses for this port ($TMPDIR/mlp-test, or mlp-test-<port> for MLP_TEST_PORT)
_T = os.path.join(os.environ.get("TMPDIR") or "/tmp", "mlp-test" + ("" if _port_of(U) == 7778 else "-%d" % _port_of(U)))
MLP_HOME = os.environ.get("MLP_HOME") or (_T if os.path.isdir(_T) else BASE)
TMP = tempfile.mkdtemp(prefix="mlp-e2e-")
results = []


def api(m, p, b=None):
    r = requests.request(m, U + p, json=b, timeout=30)
    r.raise_for_status()
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


def job(jid):
    return api("GET", "/jobs/" + jid)


def wait(pred, what, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(0.25)
    raise AssertionError("timeout waiting for " + what)


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print("%s  %s %s" % ("PASS" if cond else "FAIL", name, detail))


class SSE(threading.Thread):
    """Records every job state seen on /stream (what the website's buttons are drawn from)."""

    def __init__(self):
        threading.Thread.__init__(self, daemon=True)
        self.seen = []

    def run(self):
        with requests.get(U + "/stream", stream=True, timeout=600) as r:
            ev = None
            for line in r.iter_lines(decode_unicode=True):
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:") and ev == "state":
                    d = json.loads(line[5:])
                    for j in d["jobs"]:
                        self.seen.append((time.time(), j["id"], j["state"], j["reason"]))

    def states(self, jid, since):
        return [(s, r) for t, i, s, r in self.seen if i == jid and t >= since]


def start_job(sid, tid, label, steps=6000, sleep=0.02, prefix="", register=True):
    d = os.path.join(TMP, label)
    cmd = "%s%s %s train --dir %s --steps %d --sleep %s --label %s --session-id %s --tab-id %s" % (
        prefix, PY, SELFTEST, d, steps, sleep, label, sid, tid)
    env = dict(os.environ, MLP_URL=U, MLP_CKPT_SECONDS="2", MLP_POLL_SECONDS="1")
    p = subprocess.Popen(cmd + " --resume-cmd '%s'" % cmd.replace("'", ""), shell=True, env=env,
                         stdout=open(os.path.join(TMP, label + ".log"), "a"), stderr=subprocess.STDOUT,
                         start_new_session=True)
    if not register:
        return p, None
    jid = wait(lambda: next((j["id"] for j in api("GET", "/jobs") if j["label"] == label and j["session_id"] == sid and j["state"] != "finished"), None),
               "job registration")
    wait(lambda: (job(jid)["step"] or 0) > 20, "progress")
    return p, jid


def core_checks():
    """Guard rules with synthetic memory samples, on a private in-memory-sized Core + temp DB (no HTTP,
    nothing shared with any running coordinator)."""
    sys.path.insert(0, BASE)
    from coordinator.core import Core
    from coordinator.db import DB

    def sample(swap, avail=30.0):
        return {"cpu_pct": 1, "cores": 8, "ram_total_gb": 64.0, "ram_available_gb": avail, "ram_used_pct": 50,
                "pressure": "normal", "swap_used_mb": swap, "swap_total_mb": 8192, "gpu_pct": 0, "ts": time.time()}

    core = Core(DB(os.path.join(TMP, "core1.db")))
    sid = core.register_session({"name": "core checks"})["session_id"]
    core.guard_tick(sample(5000))
    core.guard_tick(sample(5100))
    core.guard_tick(sample(5100))                                # the guard trips on the 2nd bad sample in a row
    tripped = core.guard["status"]
    core.guard_tick(sample(5100))
    lease = core.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})
    core.guard_tick(sample(5200))
    core.guard_tick(sample(5200))
    check("guard (growth): swap growth with no Mac job to stop is absorbed instead of blocking leases for good; new growth trips again",
          tripped == "tripped" and lease["status"] == "granted" and core.guard["status"] == "tripped",
          "%s -> lease %s -> %s" % (tripped, lease["status"], core.guard["status"]))

    core = Core(DB(os.path.join(TMP, "core2.db")))
    sid = core.register_session({"name": "core checks"})["session_id"]
    j1 = core.create_job({"session_id": sid, "backend": "mac", "label": "older", "pid": os.getpid()})["job_id"]
    time.sleep(0.01)
    j2 = core.create_job({"session_id": sid, "backend": "mac", "label": "newer", "pid": os.getpid()})["job_id"]
    core.guard_tick(sample(5000))
    core.guard_tick(sample(5000, avail=5))                       # RAM under the 8 GB headroom
    core.guard_tick(sample(5000, avail=5))                       # 2nd bad sample in a row: trips and acts
    first = core.job(j2)["state"], core.job(j2)["reason"], core.job(j1)["state"]
    core.report_state(j2, {"state": "paused", "reason": "guard", "exited": True})   # saved; about to exit
    core.guard_tick(sample(5000, avail=5))                       # sample from before its memory was freed
    same_tick = core.job(j1)["state"]
    core.guard_tick(sample(5000, avail=5))                       # still short on a fresh sample
    check("guard stops one job at a time: the next one only after a fresh sample still shows the trip",
          first == ("pausing", "guard", "running") and same_tick == "running" and core.job(j1)["state"] == "pausing",
          "%s, then %s, then %s" % (first, same_tick, core.job(j1)["state"]))


    # "no checkpoint for 15 min" must stay open until a new checkpoint is reported
    old = time.time() - 1800
    core.db.update("jobs", "id", j1, {"state": "running", "desired": "running", "running_since": old, "last_checkpoint_at": old})
    open_ = lambda: [f["rule"] for f in core.db.q("SELECT rule FROM flags WHERE job_id=? AND resolved_at IS NULL", (j1,))]  # noqa
    core.periodic_checks()
    raised = open_()
    core.progress(j1, {"step": 5, "last_checkpoint_at": old})                # what mlp.py sends every 3 s
    kept = open_()
    core.progress(j1, {"step": 6, "last_checkpoint_at": time.time()})
    check("checkpoint-age flag stays until a new checkpoint is reported (not cleared by the next progress report)",
          raised == ["checkpoint"] and kept == ["checkpoint"] and open_() == [], "%s, %s, %s" % (raised, kept, open_()))


def mlp_checks(sid, tid):
    """mlp.py against the coordinator: restart after cancel, stale job file, late registration, relaunch shells."""
    # re-running a cancelled job (same label + checkpoint dir) must run, not cancel itself again
    p, jid = start_job(sid, tid, "e2e-recancel")
    api("POST", "/jobs/%s/cancel" % jid)
    wait(lambda: p.poll() is not None and job(jid)["state"] == "finished", "cancel")
    s0 = job(jid)["step"]
    p, _ = start_job(sid, tid, "e2e-recancel", register=False)
    try:
        wait(lambda: job(jid)["state"] == "running" and job(jid)["step"] > s0 + 20, "restarted job runs", timeout=15)
        ok = p.poll() is None
    except AssertionError:
        ok = False
    check("a cancelled job that is started again runs (old cancel request cleared)", ok,
          "%s step %s -> %s" % (job(jid)["state"], s0, job(jid)["step"]))
    api("POST", "/jobs/%s/cancel" % jid)
    wait(lambda: p.poll() is not None, "cancel 2")

    # job file from another coordinator / a reset DB: mlp.py must register a new job, not report into a 404
    d = os.path.join(TMP, "e2e-stale-jobfile")
    os.makedirs(d)
    json.dump({"job_id": "j_ffffff", "label": "e2e-stale-jobfile", "session_id": sid, "backend": "mac"},
              open(os.path.join(d, "mlp_job.json"), "w"))
    try:
        p, g = start_job(sid, tid, "e2e-stale-jobfile")
        ok = g != "j_ffffff"
        api("POST", "/jobs/%s/cancel" % g)
    except AssertionError:
        p, ok = None, False
    check("job file naming an unknown job: registered as a new job (stays visible and pausable)", ok)

    # relaunch through a compound resume_cmd keeps /bin/sh as the parent: it must be reaped when the job ends
    p, z = start_job(sid, tid, "e2e-shell", prefix="cd %s && " % TMP)
    os.killpg(p.pid, signal.SIGKILL)
    wait(lambda: job(z)["state"] == "needs_relaunch", "crash detected", timeout=20)
    api("POST", "/jobs/%s/resume" % z)
    wait(lambda: job(z)["state"] == "running", "relaunched", timeout=30)
    api("POST", "/jobs/%s/cancel" % z)
    wait(lambda: job(z)["state"] == "finished", "cancel", timeout=20)
    port = U.rsplit(":", 1)[1]
    cpid = subprocess.check_output(["/usr/sbin/lsof", "-nP", "-t", "-iTCP:" + port, "-sTCP:LISTEN"]).split()[0].decode()

    def zombies():
        out = subprocess.check_output(["/bin/ps", "-axo", "ppid=,stat="]).decode()
        return [l for l in out.splitlines() if l.split()[:1] == [cpid] and "Z" in l.split()[1]]
    try:
        wait(lambda: not zombies(), "relaunch shell reaped", timeout=15)
        ok = True
    except AssertionError:
        ok = False
    check("relaunched job's shell is reaped after the job ends (no zombie left under the coordinator)", ok, zombies())

    # coordinator not reachable when the job starts (e.g. it is restarting): the job registers once it is up
    port2 = str(int(port) + 2)
    u2 = "http://127.0.0.1:" + port2
    _refuse_live(u2)
    p = subprocess.Popen([PY, SELFTEST, "train", "--dir", os.path.join(TMP, "e2e-late"), "--steps", "6000", "--sleep", "0.02",
                          "--label", "e2e-late"],     # no session: the throwaway coordinator below has none
                         env=dict(os.environ, MLP_URL=u2, MLP_CKPT_SECONDS="2", MLP_POLL_SECONDS="1"), start_new_session=True,
                         stdout=open(os.path.join(TMP, "e2e-late.log"), "a"), stderr=subprocess.STDOUT)
    time.sleep(2.5)
    env = dict(os.environ, MLP_PORT=port2, MLP_DB=os.path.join(TMP, "late.db"), MLP_NO_SLEEPWATCH="1", MLP_HOME=TMP)
    co = subprocess.Popen([PY, "-m", "coordinator"], cwd=BASE, env=env, start_new_session=True,
                          stdout=open(os.path.join(TMP, "late-coordinator.log"), "a"), stderr=subprocess.STDOUT)
    try:
        def late():
            try:
                return [j for j in requests.get(u2 + "/jobs", timeout=2).json() if j["label"] == "e2e-late" and (j["step"] or 0) > 0]
            except Exception:
                return None
        try:
            got = wait(late, "late registration", timeout=20)
        except AssertionError:
            got = None
        check("job started while the coordinator was down registers itself when it comes up", bool(got) and p.poll() is None)
    finally:
        for proc in (p, co):                 # each has its own session/process group
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass

    # SSE: with a client that isn't reading, 2 s 'sys' frames must not push the last 'state' frame out
    code = ("import asyncio, coordinator.app as a\n"
            "q = asyncio.Queue(maxsize=4); a.clients.add(q)\n"
            "a.broadcast('event: state\\ndata: {}\\n\\n')\n"
            "for i in range(10): a.broadcast('event: sys\\ndata: {}\\n\\n')\n"
            "print(any(q.get_nowait().startswith('event: state') for _ in range(q.qsize())))\n")
    env = dict(os.environ, MLP_DB=os.path.join(TMP, "sse.db"), MLP_PORT=port2, MLP_NO_SLEEPWATCH="1", MLP_HOME=TMP)
    out = subprocess.run([PY, "-c", code], cwd=BASE, env=env, capture_output=True, text=True)
    check("SSE: a slow client's queue keeps the latest state frame", out.stdout.strip().endswith("True"), out.stderr[-200:])

    # relay: a cloud job that changes while its control doc is being pushed must be pushed again
    code = ("import asyncio, time, coordinator.app as a\n"
            "a.core.update_settings({'public_site_url': 'https://relay.invalid'})\n"
            "jid = a.core.create_job({'backend': 'colab', 'label': 'x'})['job_id']\n"
            "sent = []\n"
            "def fake(method, url, payload=None, token=None, timeout=20):\n"
            "    time.sleep(0.4); sent.append(payload['control']['jobs']); return {}\n"
            "a.http_json = fake; a.get_token = lambda: 't'\n"
            "async def main():\n"
            "    t = asyncio.ensure_future(a.relay_push())\n"
            "    await asyncio.sleep(0.15)\n"
            "    a.core.request_pause(jid, 'user')\n"
            "    await t\n"
            "    await a.relay_push()\n"
            "    print(len(sent), list(sent[-1].values())[0]['desired'])\n"
            "asyncio.get_event_loop().run_until_complete(main())\n")
    env = dict(os.environ, MLP_DB=os.path.join(TMP, "relay.db"), MLP_PORT=port2, MLP_NO_SLEEPWATCH="1", MLP_HOME=TMP)
    out = subprocess.run([PY, "-c", code], cwd=BASE, env=env, capture_output=True, text=True)
    check("relay: a change made while a control push is in flight is pushed afterwards (not dropped)",
          out.stdout.strip().endswith("2 paused"), out.stdout.strip()[-40:] + out.stderr[-200:])


def main():
    sse = SSE()
    sse.start()
    sid = api("POST", "/sessions", {"name": "e2e test session", "task": "End-to-end test of pause/resume", "priority": 3,
                                    "cwd": TMP})["session_id"]
    tid = api("POST", "/tabs", {"session_id": sid, "title": "Can every job be paused and resumed safely?"})["tab_id"]
    api("PUT", "/tabs/%s/idea" % tid, {"idea": "Run a dummy training job and push it through every pause path.",
                                       "why": "Jobs must survive pauses, sleep and crashes with <15 min lost.",
                                       "success": "Every path resumes from the right step."})
    p, jid = start_job(sid, tid, "e2e-dummy")
    check("dummy job registered and reporting progress", job(jid)["state"] == "running", "step %s" % job(jid)["step"])

    # 1. pause / resume as the website does
    t = time.time()
    api("POST", "/jobs/%s/pause" % jid, {"reason": "user"})
    wait(lambda: job(jid)["state"] == "paused", "paused")
    s1 = job(jid)["step"]
    time.sleep(2)
    check("website pause: job saved and paused, process alive, step frozen",
          job(jid)["step"] == s1 and p.poll() is None and job(jid)["reason"] == "user", "step %s" % s1)
    api("POST", "/jobs/%s/resume" % jid)
    wait(lambda: job(jid)["state"] == "running" and job(jid)["step"] > s1 + 5, "resumed")
    check("website resume: running again from the same step", True, "now step %s" % job(jid)["step"])
    st = sse.states(jid, t)
    seq = [x for x, _ in st]
    check("SSE pushed every change (button labels follow the coordinator state)",
          # brief states (pausing/resuming) may be coalesced by the 250 ms debounce; the end states must arrive
          "paused" in seq and seq.index("paused") < len(seq) - 1 and seq[-1] == "running",
          seq)

    # 2. pause by telling a session: the session calls the same endpoint; heartbeat sees the change
    t = time.time()
    api("POST", "/jobs/%s/pause" % jid, {"reason": "user"})          # what a Claude session does on "pause it"
    wait(lambda: job(jid)["state"] == "paused", "paused via session")
    hb = api("POST", "/sessions/%s/heartbeat" % sid, {})
    try:
        wait(lambda: ("paused", "user") in sse.states(jid, t), "SSE frame", timeout=3)
    except AssertionError:
        pass
    seen = sse.states(jid, t)
    check("session-initiated pause reaches the website (SSE) and the session (heartbeat)",
          ("paused", "user") in seen and any(c["state"] == "paused" for c in hb["job_changes"]),
          "sse=%s hb=%s" % (seen, [(c["state"], c["reason"]) for c in hb["job_changes"]]))
    api("POST", "/jobs/%s/resume" % jid)
    wait(lambda: job(jid)["state"] == "running", "running")

    # 3. kill -9 and resume (coordinator relaunches resume_cmd)
    time.sleep(3)
    ck = job(jid)["last_checkpoint_at"]
    os.killpg(p.pid, signal.SIGKILL)   # own session/group (start_new_session) -> kills only the job
    wait(lambda: job(jid)["state"] == "needs_relaunch", "crash detected", timeout=20)
    check("SIGKILL detected: job marked needs_relaunch", True, "last checkpoint %.0fs before kill" % (time.time() - ck))
    api("POST", "/jobs/%s/resume" % jid)
    wait(lambda: job(jid)["state"] == "running" and job(jid)["pid"] and job(jid)["pid"] != p.pid, "relaunched", timeout=30)
    jl = open(os.path.join(MLP_HOME, "logs", "job_%s.log" % jid)).read()
    check("relaunch resumed from the latest checkpoint", "resumed from ckpt-" in jl,
          [l for l in jl.splitlines() if "resumed from" in l][-1:])

    # 4. sleep / wake with a second, user-paused job
    p2, jid2 = start_job(sid, tid, "e2e-user-paused")
    api("POST", "/jobs/%s/pause" % jid2, {"reason": "user"})
    wait(lambda: job(jid2)["state"] == "paused", "user pause 2")
    r = api("POST", "/system/sleep")
    check("simulated sleep: Mac job checkpointed and paused (reason sleep) before sleep was allowed",
          job(jid)["state"] == "paused" and job(jid)["reason"] == "sleep", str(r.get("jobs")))
    check("user-paused job keeps reason 'user' through sleep", job(jid2)["reason"] == "user")
    api("POST", "/system/wake")
    wait(lambda: job(jid)["state"] == "running", "wake resume")
    time.sleep(2)
    check("wake: sleep-paused job resumed, user-paused job still paused",
          job(jid)["state"] == "running" and job(jid2)["state"] == "paused" and job(jid2)["reason"] == "user")

    # 5. guard: force a trip by raising the headroom above free RAM; newest low-priority job is saved + stopped
    api("POST", "/jobs/%s/resume" % jid2)
    wait(lambda: job(jid2)["state"] == "running", "job2 running")
    old = api("GET", "/settings")["ram_headroom_gb"]
    api("PUT", "/settings", {"ram_headroom_gb": 63})
    try:
        wait(lambda: job(jid2)["reason"] == "guard" and job(jid2)["state"] == "paused", "guard pause", timeout=30)
        wait(lambda: p2.poll() is not None, "guard exit", timeout=20)
        check("guard tripped: newest low-priority Mac job saved and exited (reason guard)",
              job(jid2)["exited"] and job(jid)["state"] in ("running", "pausing", "paused"))
        lr = api("POST", "/leases", {"session_id": sid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})
        check("Mac lease refused/queued while guard is tripped", lr["status"] != "granted", lr["reason"])
        api("DELETE", "/leases/" + lr["lease_id"])
    finally:
        api("PUT", "/settings", {"ram_headroom_gb": old})

    # 6. pause-all / resume-all
    time.sleep(3)
    api("POST", "/pause-all")
    wait(lambda: job(jid)["state"] == "paused", "pause-all")
    api("POST", "/resume-all")
    wait(lambda: job(jid)["state"] == "running", "resume-all (live job)")
    wait(lambda: job(jid2)["state"] in ("resuming", "running"), "resume-all relaunches the guard-stopped job", timeout=30)
    check("pause-all / resume-all (relaunches the guard-stopped job too)", True)

    # 6b. very quick pause -> resume (resume lands before the job has seen the pause)
    wait(lambda: job(jid)["state"] == "running", "running before quick toggle")
    api("POST", "/jobs/%s/pause" % jid, {"reason": "user"})
    api("POST", "/jobs/%s/resume" % jid)
    wait(lambda: job(jid)["state"] == "running", "quick toggle settles", timeout=20)
    s0 = job(jid)["step"]; time.sleep(2)
    check("quick pause->resume settles on running (no stuck 'Resuming…')", job(jid)["step"] > s0)

    # 6c. jobs without an mlp.py reporter (registered by a session with a bare POST /jobs)
    bare = api("POST", "/jobs", {"session_id": sid, "tab_id": tid, "backend": "mac", "label": "e2e-bare"})["job_id"]
    api("POST", "/jobs/%s/pause" % bare, {"reason": "user"})
    b1 = job(bare)["state"]
    api("POST", "/jobs/%s/resume" % bare)
    b2 = job(bare)["state"]
    hb = api("POST", "/sessions/%s/heartbeat" % sid, {})
    check("reporter-less job: pause/resume take effect at once and the session is told",
          b1 == "paused" and b2 == "running" and any(c["job_id"] == bare for c in hb["job_changes"]), "%s -> %s" % (b1, b2))
    # a job its session runs by hand that HAS reported (no pid): nothing can confirm a checkpoint in
    # time, so sleep must not be held 20 s for it; it resumes with its next progress report after wake
    hand = api("POST", "/jobs", {"session_id": sid, "tab_id": tid, "backend": "mac", "label": "e2e-by-hand"})["job_id"]
    api("POST", "/jobs/%s/progress" % hand, {"step": 1, "total_steps": 10})
    t0 = time.time()
    r = api("POST", "/system/sleep")
    took = time.time() - t0
    s_sleep = job(bare)["state"], job(bare)["reason"]
    h_sleep = job(hand)["state"], job(hand)["reason"]
    api("POST", "/system/wake")
    wait(lambda: job(jid)["state"] == "running", "wake 2")
    h_wake = job(hand)["state"]
    api("POST", "/jobs/%s/progress" % hand, {"step": 2})
    check("session-run job (reported, no pid): sleep is not held for it; paused (sleep), running again after wake",
          took < 10 and h_sleep == ("paused", "sleep") and h_wake == "resuming" and job(hand)["state"] == "running",
          "sleep took %.1fs; %s -> %s -> %s" % (took, h_sleep, h_wake, job(hand)["state"]))
    api("POST", "/jobs/%s/state" % hand, {"state": "finished"})
    check("reporter-less job: paused (sleep) on sleep, running again after wake",
          s_sleep == ("paused", "sleep") and job(bare)["state"] == "running", "%s then %s" % (s_sleep, job(bare)["state"]))
    api("POST", "/jobs/%s/state" % bare, {"state": "finished"})

    # 6d. regression checks for fixed bugs
    core_checks()
    mlp_checks(sid, tid)

    # 7. public snapshot has no private fields
    snap = json.dumps(api("GET", "/publish/preview"))
    leaks = [w for w in (TMP, "/Users/", "resume_cmd", "checkpoint_dir", "job_token", '"cwd"', '"pid"', "settings",
                         "--session-id") if w in snap]
    check("public snapshot contains no private fields", not leaks, leaks)

    # cleanup
    for j in (jid, jid2):
        api("POST", "/jobs/%s/cancel" % j)
    wait(lambda: job(jid)["state"] == "finished", "cancel", timeout=20)
    api("DELETE", "/sessions/" + sid)
    failed = [n for n, ok, _ in results if not ok]
    print("\n%d/%d checks passed" % (len(results) - len(failed), len(results)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
