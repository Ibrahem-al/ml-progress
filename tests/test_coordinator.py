"""Tests of the coordinator (coordinator/): jobs, sessions and leases; the swap/RAM guard; the fan, CPU and
GPU limits; pause, resume and relaunch of Mac, Colab and Kaggle jobs; the relay; what the public snapshot
may show (privacy and credential scrubbing); the HTTP API; and how mlp.py works with it.

    venv/bin/python tests/test_coordinator.py                    # everything
    venv/bin/python tests/test_coordinator.py guard scrub        # only tests whose name contains a word
    venv/bin/python tests/test_coordinator.py -v <test name>     # one test, with the traceback
    venv/bin/python tests/run_all.py                             # every suite, this one in parallel parts

Self-contained and isolated: every Core runs in-process on a temp DB, and the HTTP checks start their
own coordinator on MLP_TEST_PORT (default 7783, or a free port if that is taken) with MLP_HOME / MLP_DB
in a temp dir. Nothing here talks to a live coordinator on :7777, reads the Keychain or calls the kaggle
CLI. Where signals are tested, they are recorded, or sent only to processes the test started itself.
"""
import asyncio
import atexit
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import warnings

warnings.filterwarnings("ignore")

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.dirname(HERE)
PY = os.path.join(INSTALL, "venv", "bin", "python")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _pick_port():
    """MLP_TEST_PORT if given; else 7783, or any free port when 7783 is taken (never 7777)."""
    if os.environ.get("MLP_TEST_PORT"):
        return int(os.environ["MLP_TEST_PORT"])
    s = socket.socket()
    try:
        busy = s.connect_ex(("127.0.0.1", 7783)) == 0
    finally:
        s.close()
    return free_port() if busy else 7783


PORT = _pick_port()
TMP = tempfile.mkdtemp(prefix="mlp-test-")
LIVE = os.path.realpath(os.path.expanduser("~/.ml-progress"))
assert PORT != 7777, "never run these tests against the live coordinator"
assert not os.path.realpath(TMP).startswith(LIVE + os.sep), "temp dir must not be inside the live home"
# set before any coordinator import: coordinator.app opens its DB at import time
for k in ("MLP_ALLOW_KEYCHAIN", "MLP_ALLOW_KAGGLE", "MLP_DEV"):
    os.environ.pop(k, None)
os.environ.update(MLP_HOME=os.path.join(TMP, "home"), MLP_DB=os.path.join(TMP, "app.db"), MLP_PORT=str(PORT),
                  MLP_NO_SLEEPWATCH="1")
sys.path.insert(0, INSTALL)
import requests  # noqa: E402
import coordinator.core as core_mod  # noqa: E402
from coordinator.core import Core, ApiError  # noqa: E402
from coordinator.db import DB  # noqa: E402

# The rules are tested as on a Mac with 64 GB, wherever this runs: its wording, limits, fans and background priority (the
# tests feed in the readings and stand in for the calls). What is really different per system is in test_platform.py.
core_mod.PC, core_mod.oslayer.words = "Mac", lambda text: text
core_mod.oslayer.FANS = core_mod.oslayer.BACKGROUND = True
core_mod.ONE_AT_A_TIME = "one Mac job at a time (your setting)"
core_mod.DEFAULT_SETTINGS.update(ram_headroom_gb=8, swap_growth_mb=64)

U = "http://127.0.0.1:%d" % PORT
_n = [0]
_inst = {}


def mk():
    """A fresh in-process Core on its own temp DB."""
    _n[0] += 1
    return Core(DB(os.path.join(TMP, "core%d.db" % _n[0])))


def app_mod():
    """coordinator.app imported in-process (its DB is MLP_DB in the temp dir; no loops are started)."""
    import coordinator.app as a
    assert os.path.realpath(a.db.conn.execute("PRAGMA database_list").fetchone()[2]).startswith(os.path.realpath(TMP))
    return a


def instance():
    """Start (once) an isolated coordinator on PORT and return its base URL."""
    if _inst:
        return U
    s = socket.socket()
    try:
        assert s.connect_ex(("127.0.0.1", PORT)) != 0, "port %d is already in use; set MLP_TEST_PORT" % PORT
    finally:
        s.close()
    home = os.path.join(TMP, "inst")
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ, MLP_HOME=home, MLP_DB=os.path.join(home, "inst.db"))
    log = open(os.path.join(home, "coordinator.out"), "ab")
    p = subprocess.Popen([PY, "-m", "coordinator"], cwd=INSTALL, env=env, stdout=log, stderr=log)
    _inst["p"] = p
    atexit.register(stop_instance)
    for _ in range(60):
        try:
            if requests.get(U + "/health", timeout=1).text == "ok":
                return U
        except Exception:
            pass
        time.sleep(0.25)
    raise AssertionError("isolated coordinator did not start: " + open(log.name).read()[-500:])


def stop_instance():
    p = _inst.pop("p", None)
    if p is not None and p.poll() is None:      # only the pid this test started
        p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()


def api(m, p, b=None, status=200, **kw):
    r = requests.request(m, instance() + p, json=b, timeout=15, **kw)
    assert r.status_code == status, (m, p, r.status_code, r.text[:300])
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


def snap_text(core):
    return json.dumps(core.public_snapshot())


def raises(status, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except ApiError as e:
        assert e.status == status, "expected %d, got %d (%s)" % (status, e.status, e.msg)
        return e
    raise AssertionError("expected ApiError %d, nothing raised" % status)


def sample(swap=5000, avail=30.0, pressure="normal"):
    return {"cpu_pct": 1, "cores": 8, "ram_total_gb": 64.0, "ram_available_gb": avail, "ram_used_pct": 50,
            "pressure": pressure, "swap_used_mb": swap, "swap_total_mb": 8192, "gpu_pct": 0, "ts": time.time()}


class Recorder(object):
    """Stands in for subprocess.run: records the call instead of running anything."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls, self.rc, self.out, self.err = [], returncode, stdout, stderr

    def __call__(self, cmd, *a, **kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, self.rc, self.out, self.err)


# ============================================================================ isolation
def test_mlp_home_holds_logs_and_run():
    home = os.path.realpath(os.environ["MLP_HOME"])
    assert os.path.realpath(core_mod.LOG_DIR) == os.path.join(home, "logs"), core_mod.LOG_DIR
    assert os.path.realpath(getattr(core_mod, "RUN_DIR", "")) == os.path.join(home, "run")
    assert core_mod.ISOLATED and not core_mod.ALLOW_KEYCHAIN and not core_mod.ALLOW_KAGGLE


def test_test_instance_never_reads_keychain():
    a = app_mod()
    rec = Recorder(stdout="REAL-TOKEN\n")
    old = core_mod.subprocess.run
    core_mod.subprocess.run = rec
    try:
        tok = a.keychain_token()
    finally:
        core_mod.subprocess.run = old
    assert not rec.calls and tok is None, "keychain was read on a test instance: %s" % rec.calls


def test_test_instance_never_calls_kaggle():
    c = mk()
    d = os.path.join(TMP, "kaggle-folder")
    os.makedirs(d, exist_ok=True)
    jid = c.create_job({"backend": "kaggle", "label": "k", "resume_cmd": d})["job_id"]
    rec = Recorder()
    old = core_mod.subprocess.run
    core_mod.subprocess.run = rec
    try:
        ok, msg = c.kaggle_push(jid)
    finally:
        core_mod.subprocess.run = old
    assert not rec.calls, "the kaggle CLI was called on a test instance: %s" % rec.calls
    assert ok is False and "MLP_ALLOW_KAGGLE" in msg, (ok, msg)


def test_other_port_refuses_live_db():
    env = {k: v for k, v in os.environ.items() if k not in ("MLP_HOME", "MLP_DB")}
    env["MLP_PORT"] = "7790"
    code = ("import sqlite3\n"
            "def no(*a, **k): raise SystemExit('OPENED ' + str(a[0]))\n"
            "sqlite3.connect = no\n"
            "import coordinator.app\n")
    r = subprocess.run([PY, "-c", code], cwd=INSTALL, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "refusing to start" in r.stderr and "OPENED" not in r.stderr, r.stderr[-300:]


def test_test_instance_sh_kills_only_our_coordinator():
    sh = os.path.join(INSTALL, "tests", "test_instance.sh")
    text = open(sh).read()
    assert "MLP_TEST_PORT" in text and "MLP_HOME" in text, "old script (kills any listener on 7778): not run"
    port = free_port()      # never a fixed port: somebody else's test instance may be running on it
    dummy = subprocess.Popen([PY, "-m", "http.server", str(port), "--bind", "127.0.0.1"], cwd=TMP,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            s = socket.socket()
            up = s.connect_ex(("127.0.0.1", port)) == 0
            s.close()
            if up:
                break
            time.sleep(0.1)
        assert up and dummy.poll() is None, "dummy listener did not start"
        env = dict(os.environ, MLP_TEST_PORT=str(port))
        r = subprocess.run(["/bin/bash", sh], env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode != 0 and "port conflict" in r.stderr, (r.returncode, r.stderr)
        assert dummy.poll() is None, "test_instance.sh killed a listener that is not our coordinator"
        r = subprocess.run(["/bin/bash", sh, "stop"], env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode != 0 and dummy.poll() is None
        r = subprocess.run(["/bin/bash", sh], env=dict(os.environ, MLP_TEST_PORT="7777"), capture_output=True, text=True)
        assert r.returncode != 0 and "7777" in r.stderr
    finally:
        dummy.terminate()
        dummy.wait(timeout=5)


def test_instance_writes_only_under_mlp_home():
    api("GET", "/health")
    home = os.path.join(TMP, "inst")
    assert os.path.isdir(os.path.join(home, "logs")) and os.path.isdir(os.path.join(home, "run"))
    sid = api("POST", "/sessions", {"name": "iso", "cwd": TMP})["session_id"]
    jid = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "iso-job", "pid": 999999,
                                "resume_cmd": "echo relaunched-in-test"})["job_id"]
    api("POST", "/jobs/%s/state" % jid, {"state": "needs_relaunch"})
    api("POST", "/jobs/%s/resume" % jid)
    t0 = time.time()
    while time.time() - t0 < 5 and not os.path.exists(os.path.join(home, "logs", "job_%s.log" % jid)):
        time.sleep(0.1)
    assert os.path.exists(os.path.join(home, "logs", "job_%s.log" % jid)), "relaunch log not under MLP_HOME"
    assert not os.path.exists(os.path.join(LIVE, "logs", "job_%s.log" % jid))
    api("POST", "/jobs/%s/cancel" % jid)
    r = requests.post(U + "/publish", timeout=15)
    assert "not configured" in r.text, r.text      # no Keychain token on a test instance


# ============================================================================ privacy at snapshot time
def _old_db(path):
    """A database from an earlier version: the base schema, no migrated columns."""
    import sqlite3
    import coordinator.db as db_mod
    conn = sqlite3.connect(path)
    conn.executescript(db_mod.SCHEMA)
    conn.execute("ALTER TABLE jobs ADD COLUMN reported INTEGER DEFAULT 0")
    conn.commit()
    return conn


def test_old_rows_of_private_owners_stay_out_after_upgrade():
    path = os.path.join(TMP, "old.db")
    conn = _old_db(path)
    t = time.time()
    conn.execute("INSERT INTO sessions (id, name, status, created_at, last_heartbeat, private) VALUES ('s_pub','pub','active',?,?,0)", (t, t))
    conn.execute("INSERT INTO jobs (id, session_id, backend, label, state, private, created_at, updated_at) "
                 "VALUES ('j_priv','s_pub','mac','OLD-PRIV-LABEL','running',1,?,?)", (t, t))
    # rows as an earlier version stored them: private=0, owner only through the private job
    for i in range(5):
        conn.execute("INSERT INTO metrics (session_id, job_id, run, step, name, value, private, created_at) "
                     "VALUES ('s_pub','j_priv','OLD-RUN-OF-PRIVJOB',?,'acc',?,0,?)", (i, i * 0.1, t))
    conn.execute("INSERT INTO events (session_id, msg, private, created_at) VALUES ('s_pub', ?, 0, ?)",
                 ("Job 'OLD-PRIV-LABEL' started on mac", t))
    conn.commit()
    conn.close()
    c = Core(DB(path))                      # the upgrade: migrations run on open
    cols = lambda tb: [r["name"] for r in c.db.q("PRAGMA table_info(%s)" % tb)]  # noqa
    assert "session_id" in cols("baselines") and "session_id" in cols("panels") and "private" in cols("flags")
    s = snap_text(c)
    assert "OLD-RUN-OF-PRIVJOB" not in s, "old metric rows of a private job are published"
    assert "OLD-PRIV-LABEL" not in s, "old activity of a private job is published"
    assert "OLD-RUN-OF-PRIVJOB|acc" in c.build_state()["metrics"]     # still visible locally


def test_metric_rows_filtered_before_aggregating():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    for i in range(10):
        c.insert_metric({"session_id": sid, "run": "MIXED", "step": i, "name": "acc", "value": 0.1 * i})
    c.insert_metric({"session_id": sid, "run": "MIXED", "step": 10, "name": "acc", "value": 4242.0, "private": True})
    m = c.public_snapshot()["metrics"].get("MIXED|acc")
    assert m is not None, "the public part of a mixed series disappeared"
    assert "4242" not in json.dumps(m), "a private row leaked into the public series: %s" % m
    assert abs(m["best"] - 0.9) < 1e-9 and abs(m["last"] - 0.9) < 1e-9 and len(m["points"]) == 10, m
    assert c.build_state()["metrics"]["MIXED|acc"]["best"] == 4242.0


def test_owner_resolved_from_db_not_from_7_day_view():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    pj = c.create_job({"session_id": sid, "backend": "mac", "label": "AGED-PRIV-JOB", "private": True})["job_id"]
    l = c.request_lease({"session_id": sid, "job_id": pj, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    c.db.update("jobs", "id", pj, {"state": "finished", "updated_at": time.time() - 8 * 86400})
    c.db.x("UPDATE leases SET status='granted' WHERE id=?", (l["lease_id"],))
    snap = c.public_snapshot()
    assert l["lease_id"] not in json.dumps(snap), "lease of a private job that aged out of the state view is published"
    # a tab deleted after its records were written hides them
    tid = c.create_tab({"session_id": sid, "title": "gone"})["tab_id"]
    c.insert_metric({"tab_id": tid, "run": "RUN-OF-DELETED-TAB", "step": 1, "name": "acc", "value": 1})
    c.add_event({"tab_id": tid, "msg": "EVENT-OF-DELETED-TAB"})
    c.add_version({"artifact": "VERSION-OF-DELETED-TAB", "version": "1", "tab_id": tid})
    c.db.x("DELETE FROM tabs WHERE id=?", (tid,))
    s = snap_text(c)
    for bad in ("RUN-OF-DELETED-TAB", "EVENT-OF-DELETED-TAB", "VERSION-OF-DELETED-TAB"):
        assert bad not in s, "LEAK: " + bad
    # a session that ended long ago (not in the state view) and is private
    ps = c.register_session({"name": "OLD-PRIV-SESSION", "private": True})["session_id"]
    c.db.update("sessions", "id", ps, {"status": "ended", "ended_at": time.time() - 9 * 86400})
    c.db.insert("events", {"session_id": ps, "msg": "EVENT-OF-ENDED-PRIV-SESSION", "private": 0, "created_at": time.time()})
    c.db.insert("versions", {"artifact": "VERSION-OF-ENDED-PRIV-SESSION", "version": "1", "session_id": ps, "private": 0,
                             "created_at": time.time()})
    s = snap_text(c)
    for bad in ("EVENT-OF-ENDED-PRIV-SESSION", "VERSION-OF-ENDED-PRIV-SESSION", "OLD-PRIV-SESSION"):
        assert bad not in s, "LEAK: " + bad


def test_capacity_panels_baselines_inherit_session_privacy():
    c = mk()
    ps = c.register_session({"name": "priv", "private": True})["session_id"]
    c.set_capacity({"session_id": ps, "backend": "kaggle", "gpu": "PRIV-GPU-T4", "weekly_quota_left_h": 17.25})
    c.add_baseline({"session_id": ps, "metric": "acc", "value": 0.5, "title": "PRIV-BASELINE"})
    c.upsert_panel({"session_id": ps, "panel_id": "p-priv", "title": "PRIV-PANEL", "kind": "text", "spec": {"text": "PRIV-PANEL-TEXT"}})
    pub = c.register_session({"name": "pub"})["session_id"]
    c.add_baseline({"session_id": pub, "metric": "acc", "value": 0.6, "title": "PUB-BASELINE"})
    c.upsert_panel({"session_id": pub, "panel_id": "p-pub", "title": "PUB-PANEL", "kind": "text", "spec": {"text": "x"}})
    snap = c.public_snapshot()
    s = json.dumps(snap)
    assert snap["cloud"]["kaggle"] is None, "capacity of a private session is published: %s" % snap["cloud"]
    for bad in ("PRIV-GPU-T4", "17.25", "PRIV-BASELINE", "PRIV-PANEL"):
        assert bad not in s, "LEAK: " + bad
    assert "PUB-BASELINE" in s and "PUB-PANEL" in s
    st = c.build_state()
    assert [b for b in st["baselines"] if b.get("title") == "PRIV-BASELINE"][0]["session_id"] == ps
    assert [p for p in st["panels"] if p["panel_id"] == "p-priv"][0]["session_id"] == ps


# ============================================================================ derived records carry ownership
def test_guard_event_of_job_in_private_tab():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "PRIVTAB", "private": True})["tab_id"]
    jid = c.create_job({"session_id": sid, "tab_id": tid, "backend": "mac", "label": "GUARDED-JOB-IN-PRIV-TAB",
                        "pid": os.getpid()})["job_id"]
    c.guard_tick(sample())
    for _ in range(3):
        c.guard_tick(sample(avail=2))
    assert c.job(jid)["reason"] == "guard", c.job(jid)
    assert "GUARDED-JOB-IN-PRIV-TAB" not in snap_text(c), "guard event leaks the label of a job in a private tab"
    ev = c.db.q("SELECT * FROM events WHERE (msg LIKE 'Guard paused%' OR msg LIKE 'Guard asked%')")
    assert ev and ev[0]["tab_id"] == tid


def test_relay_event_of_private_cloud_job():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": "privcloud", "private": True})["job_id"]
    c.apply_relay_item(jid, {"kind": "event", "msg": "RELAY-EVENT-OF-PRIVATE-JOB"})
    assert "RELAY-EVENT-OF-PRIVATE-JOB" not in snap_text(c)


def test_flags_and_their_events_take_metric_privacy():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "pubjob"})["job_id"]
    c.insert_metric({"session_id": sid, "job_id": jid, "run": "PRIV-METRIC-RUN", "step": 3, "name": "secret_loss",
                     "value": "nan", "private": True})
    f = c.db.q("SELECT * FROM flags")
    assert f and f[0].get("private"), "flag of a private metric is not private: %s" % f
    s = snap_text(c)
    assert "PRIV-METRIC-RUN" not in s and "secret_loss" not in s, "private metric leaks through its flag/event"
    # a public flag still gets out
    c.insert_metric({"session_id": sid, "job_id": jid, "run": "PUB-METRIC-RUN", "step": 3, "name": "loss", "value": "nan"})
    snap = c.public_snapshot()
    assert any("PUB-METRIC-RUN" in x["msg"] for x in snap["flags"]) and any("PUB-METRIC-RUN" in e["msg"] for e in snap["events"])


def test_spike_and_stall_computed_per_privacy_class():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    for i in range(12):
        c.insert_metric({"session_id": sid, "run": "R", "step": i, "name": "loss", "value": 777.0, "private": True})
    for i in range(12):
        c.insert_metric({"session_id": sid, "run": "R", "step": 100 + i, "name": "loss", "value": 1.0})
    c.insert_metric({"session_id": sid, "run": "R", "step": 200, "name": "loss", "value": 50.0})
    f = c.db.q("SELECT * FROM flags WHERE rule='loss_spike'")
    assert f, "public spike missed: its median was taken from private samples"
    assert "777" not in f[0]["msg"] and not f[0].get("private"), f
    # a stalled private series must not raise a public flag or event
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    c.update_settings({"stall_steps": 10})
    for i in range(30):
        c.insert_metric({"session_id": sid, "run": "STALL-PRIV-RUN", "step": i, "name": "acc", "value": 0.5, "private": True})
    c.periodic_checks()
    f = c.db.q("SELECT * FROM flags WHERE rule='stalled'")
    assert f and f[0].get("private"), "stall flag of a private series is not private: %s" % f
    assert "STALL-PRIV-RUN" not in snap_text(c)


def test_lease_event_of_private_job():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "pub"})["session_id"]
    pj = c.create_job({"session_id": sid, "backend": "mac", "label": "pj", "private": True})["job_id"]
    c.request_lease({"session_id": sid, "job_id": pj, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    ev = c.db.q("SELECT * FROM events WHERE msg LIKE 'Lease granted%'")
    assert ev and ev[0]["private"], "the lease event of a private job is public"


# ============================================================================ per-item private in idea / plan / health
def test_private_idea_plan_health_items():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    t1 = c.create_tab({"session_id": sid, "title": "one"})["tab_id"]
    t2 = c.create_tab({"session_id": sid, "title": "two"})["tab_id"]
    c.set_idea(t1, {"idea": "PRIVATE-IDEA", "why": "PRIVATE-WHY", "success": "s", "private": True})
    c.set_idea(t2, {"idea": "PUBLIC-IDEA", "why": "w", "success": "s"})
    c.set_plan(t1, [{"step": "PUBLIC-STEP", "state": "done"}, {"step": "PRIVATE-STEP", "state": "next", "private": True}])
    c.set_health(t1, [{"metric": "PUBLIC-HEALTH", "now": 1, "verdict": "normal"},
                      {"metric": "PRIVATE-HEALTH", "now": 2, "verdict": "watch", "why": "PRIVATE-HEALTH-WHY", "private": True}])
    st = {t["id"]: t for t in c.build_state()["tabs"]}
    assert st[t1]["idea"].get("private") is True and st[t1]["plan"][1].get("private") is True \
        and st[t1]["health"][1].get("private") is True, "the private flag was dropped on write"
    s = snap_text(c)
    for bad in ("PRIVATE-IDEA", "PRIVATE-WHY", "PRIVATE-STEP", "PRIVATE-HEALTH"):
        assert bad not in s, "LEAK: " + bad
    for good in ("PUBLIC-IDEA", "PUBLIC-STEP", "PUBLIC-HEALTH"):
        assert good in s, "missing: " + good
    pub = {t["id"]: t for t in c.public_snapshot()["tabs"]}
    assert pub[t1]["idea"] is None and "private" not in json.dumps(pub[t2]["idea"])


# ============================================================================ scrubber
def _scrubbed(c, text):
    c.add_event({"msg": text})
    return c.public_snapshot()["events"][0]["msg"]


def test_scrub_dict_keys():
    c = mk()
    c.upsert_panel({"panel_id": "k", "title": "t", "kind": "table",
                    "spec": {"columns": ["a"], "rows": [], "/Users/someone/KEYPATH/x.csv": 1,
                             "nested": {"token=KEYSECRET123": {"alice@example.com": 2}}}})
    s = snap_text(c)
    for bad in ("KEYPATH", "someone", "KEYSECRET123", "alice@example.com"):
        assert bad not in s, "LEAK in a dict key: " + bad


def test_scrub_paths():
    c = mk()
    out = _scrubbed(c, "saved '/Users/x/My Project/data set/a.csv' ok")
    for bad in ("Project", "data set", "a.csv", "/Users"):
        assert bad not in out, "path with spaces not fully removed: %r" % out
    assert out.startswith("saved '") and out.endswith("' ok"), out
    for p in ("/mnt/data/SECRETDIR/x", "/root/.ssh/SECRETDIR", "/workspace/SECRETDIR/run", "/etc/SECRETDIR.conf",
              "/Library/SECRETDIR/x", "/usr/local/SECRETDIR", "/var/log/SECRETDIR.log", "/content/SECRETDIR/x",
              "/kaggle/working/SECRETDIR", "/private/SECRETDIR", "/tmp/SECRETDIR", "/Volumes/SECRETDIR/x",
              "/opt/SECRETDIR", "/home/u/SECRETDIR", "~/SECRETDIR/x", "file=/mnt/SECRETDIR", "(/root/SECRETDIR)"):
        out = _scrubbed(c, "see %s now" % p)
        assert "SECRETDIR" not in out, "path not scrubbed: %s -> %r" % (p, out)
        assert out.endswith(" now"), out
    for keep in ("https://arxiv.org/abs/2101.00001", "https://example.com/content/paper.pdf", "ratio a/b and c/d",
                 "loss/val went down"):
        assert _scrubbed(c, keep) == keep, "over-scrubbed: %r -> %r" % (keep, _scrubbed(c, keep))


def test_scrub_secrets():
    c = mk()
    cases = ['{"token": "QUOTEDSECRETVALUE1"}', "{'api_key': 'QUOTEDSECRETVALUE2'}", "password = PLAINSECRETVALUE3",
             "Authorization: Bearer BEARERSECRETVALUE4abcdef", "curl -H 'authorization: bearer BEARERSECRETVALUE5abcdef'",
             "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJTRUNSRVQifQ.c2lnbmF0dXJlLXNlY3JldA", "key AIzaSyA1234567890abcdefghijklmnopqrstu",
             "github_pat_11ABCDEFG0aBcDeFgHiJkL_mNoPqRsTuVwXyZ0123456789", "ghs_abcdefghijklmnopqrstuvwxyz0123456789",
             "gho_abcdefghijklmnopqrstuvwxyz0123456789", "hex 0123456789abcdef0123456789ABCDEF done",
             "sha 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"]
    secrets_ = ("QUOTEDSECRETVALUE1", "QUOTEDSECRETVALUE2", "PLAINSECRETVALUE3", "BEARERSECRETVALUE4", "BEARERSECRETVALUE5",
                "eyJhbGciOiJIUzI1NiJ9", "c2lnbmF0dXJl", "AIzaSyA1234567890", "github_pat_11ABCDEFG0", "ghs_abcdefghij",
                "gho_abcdefghij", "0123456789abcdef0123456789ABCDEF", "9f86d081884c7d65")
    for text in cases:
        out = _scrubbed(c, text)
        for bad in secrets_:
            assert bad not in out, "secret not scrubbed: %r -> %r" % (text, out)
    # (a run of 32+ digits is removed too, see test_scrubber_paths_digits_and_names)
    for keep in ("job j_0123456789ab is running", "commit 0123abc", "max tokens 512", "step 1000000000000000000000000000000"):
        assert _scrubbed(c, keep) == keep, "over-scrubbed: %r -> %r" % (keep, _scrubbed(c, keep))


def test_scrub_known_tokens_and_names():
    import getpass
    c = mk()
    tok = c.create_job({"backend": "colab", "label": "cloud"})["job_token"]
    tok2 = c.create_job({"backend": "kaggle", "label": "cloud2", "private": True})["job_token"]
    out = _scrubbed(c, "polling https://example.vercel.app/api/progress/%s and bare %s end" % (tok, tok2))
    assert tok not in out and tok2 not in out, "a job token survives in the snapshot: %r" % out
    c.upsert_panel({"panel_id": "tk", "title": "t", "kind": "text", "spec": {"text": "x", tok: tok2}})
    s = snap_text(c)
    assert tok not in s and tok2 not in s
    user = getpass.getuser()
    names = [user] if len(user) > 2 else []
    host = socket.gethostname().split(".")[0]
    if len(host) > 2:
        names.append(host)
    try:
        cn = subprocess.run(["/usr/sbin/scutil", "--get", "ComputerName"], capture_output=True, text=True, timeout=5).stdout.strip()
        if len(cn) > 2:
            names.append(cn)
    except Exception:
        pass
    for n in names:
        out = _scrubbed(c, "run by %s today" % n)
        assert n.lower() not in out.lower(), "name not scrubbed: %r -> %r" % (n, out)
        assert out.startswith("run by ") and out.endswith(" today"), out


def test_scrub_ips():
    c = mk()
    for ip in ("10.0.0.5", "192.168.1.10", "127.0.0.1", "169.254.1.2", "100.64.1.1", "100.127.255.254", "172.16.0.1",
               "172.31.255.1", "fe80::1ff:fe23:4567:890a", "fd12:3456:789a::1", "::1", "fc00::abcd"):
        out = _scrubbed(c, "host at %s port 80" % ip)
        assert ip not in out and out.endswith(" port 80"), "IP not scrubbed: %s -> %r" % (ip, out)
    for keep in ("version 10.15.7 of macOS", "dns 8.8.8.8 ok", "took 12:30:45 today", "std::vector<int> v", "torch 2.1.0.4.5",
                 "ipv6 2001:4860:4860::8888 ok", "ratio 1:2:3", "100.128.0.1 public", "172.32.0.1 public", "a::b ns"):
        assert _scrubbed(c, keep) == keep, "over-scrubbed: %r -> %r" % (keep, _scrubbed(c, keep))


# ============================================================================ publish token stays on https
class _Redirector(http.server.BaseHTTPRequestHandler):
    seen = []

    def _do(self):
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.startswith("/landed"):
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(307 if self.command == "POST" else 302)
            self.send_header("Location", "http://127.0.0.1:%d/landed" % self.server.server_address[1])
            self.send_header("Content-Length", "0")
            self.end_headers()

    do_GET = do_POST = _do

    def log_message(self, *a):
        pass


def _server(handler):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_site_url_must_be_https():
    c = mk()
    for bad in ("http://example.com", "ftp://example.com", "example.com", "javascript:alert(1)", "http://127.0.0.1:9"):
        raises(400, c.update_settings, {"public_site_url": bad})
        assert c.settings()["public_site_url"] == ""
    assert c.update_settings({"public_site_url": "https://ml-progress.example/"})["public_site_url"] == "https://ml-progress.example"
    assert c.update_settings({"public_site_url": ""})["public_site_url"] == ""


def test_token_requests_refuse_redirects_and_plain_http():
    a = app_mod()
    _Redirector.seen = []
    srv = _server(_Redirector)
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    try:
        for method in ("GET", "POST"):
            try:
                a.http_json(method, base + "/api/snapshot", {"x": 1} if method == "POST" else None)
                raise AssertionError("a redirect was followed (%s)" % method)
            except AssertionError:
                raise
            except Exception:
                pass
        assert not any(p.startswith("/landed") for p, _ in _Redirector.seen), "redirect followed: %s" % _Redirector.seen
        n = len(_Redirector.seen)
        try:
            a.http_json("POST", base + "/api/snapshot", {"x": 1}, token="PUBLISH-TOKEN")
            raise AssertionError("the publish token was sent over plain http")
        except AssertionError:
            raise
        except Exception:
            pass
        assert len(_Redirector.seen) == n and not any(h for _, h in _Redirector.seen), "token left over http: %s" % _Redirector.seen
    finally:
        srv.shutdown()


# ============================================================================ session pause holds paused jobs
def test_session_pause_covers_sleep_paused_and_needs_relaunch_jobs():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "a", "pid": os.getpid()})["job_id"]
    nr = c.create_job({"session_id": sid, "backend": "colab", "label": "b"})["job_id"]
    c.progress(jid, {"step": 1})
    c.report_state(nr, {"state": "needs_relaunch"})
    c.on_sleep()
    c.report_state(jid, {"state": "paused", "reason": "sleep"})
    assert c.job(jid)["reason"] == "sleep"
    c.pause_session(sid)                       # the user pauses the session while its job is sleep-paused
    c.on_wake()
    j = c.job(jid)
    assert (j["state"], j["reason"], j["desired"]) == ("paused", "user", "paused"), "wake undid the session pause: %s" % (
        (j["state"], j["reason"], j["desired"]),)
    assert c.job(nr)["desired"] == "paused", "a job waiting for relaunch was not held"


# ============================================================================ late cloud release after wake
def _cloud_job(c, backend, needs_mac=True):
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": backend, "label": backend + "-job", "needs_mac": needs_mac,
                        "resume_cmd": "user/notebook" if backend == "kaggle" else None})["job_id"]
    c.progress(jid, {"step": 1}, via_relay=True)
    c.heartbeat(sid, {})
    return sid, jid


def test_release_report_that_arrives_after_wake_relaunches():
    for backend in ("kaggle", "colab"):
        c = mk()
        sid, jid = _cloud_job(c, backend)
        c.on_sleep()
        c.on_wake()                                 # the Mac wakes before the buffered release is drained
        c.apply_relay_item(jid, {"state": "paused", "reason": "sleep", "released": True, "exited": True})
        j = c.job(jid)
        if backend == "kaggle":
            assert j["state"] == "resuming" and jid in c.pending_kaggle, "released Kaggle job stranded: %s" % (
                (j["state"], j["desired"], j["released"]),)
        else:
            cmds = [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]
            assert j["state"] == "needs_relaunch" and len(cmds) == 1, "released Colab job stranded: %s, %s" % (j["state"], cmds)
        c.apply_relay_item(jid, {"state": "paused", "reason": "sleep", "released": True, "exited": True})   # duplicate
        assert len([x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]) == 0
    # the Mac is still asleep and the job needs it: stay paused now, relaunch on wake
    c = mk()
    sid, jid = _cloud_job(c, "kaggle")
    c.on_sleep()
    c.apply_relay_item(jid, {"state": "paused", "reason": "sleep", "released": True, "exited": True})
    assert c.job(jid)["state"] == "paused" and jid not in c.pending_kaggle
    c.on_wake()
    assert c.job(jid)["state"] == "resuming" and jid in c.pending_kaggle
    # a user pause is never undone by a late release
    c = mk()
    sid, jid = _cloud_job(c, "kaggle")
    c.request_pause(jid, "user")
    c.apply_relay_item(jid, {"state": "paused", "reason": "user", "released": True, "exited": True})
    assert c.job(jid)["state"] == "paused" and c.job(jid)["desired"] == "paused" and jid not in c.pending_kaggle


# ============================================================================ Kaggle push safety
def _released_kaggle(c, cmd="user/notebook"):
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "kaggle", "label": "kg", "resume_cmd": cmd})["job_id"]
    c.progress(jid, {"step": 1}, via_relay=True)
    c.request_pause(jid, "user")
    c.report_state(jid, {"state": "paused", "reason": "user", "released": True})
    return jid


def test_pause_and_cancel_drop_the_pending_push():
    assert mk().pending_kaggle is not mk().pending_kaggle, "pending_kaggle is shared between Core instances"
    for stop in ("cancel", "pause"):
        c = mk()
        jid = _released_kaggle(c)
        c.request_resume(jid)
        assert jid in c.pending_kaggle and c.job(jid)["state"] == "resuming"
        c.cancel(jid) if stop == "cancel" else c.request_pause(jid, "user")
        assert jid not in c.pending_kaggle, "%s left the Kaggle push queued" % stop
        assert c.job(jid)["state"] == ("finished" if stop == "cancel" else "paused"), c.job(jid)["state"]


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_push_rechecks_the_job_before_and_after():
    a = app_mod()
    c = a.core
    calls = []
    old = c.kaggle_push
    try:
        # cancelled before the worker gets to it (queued by hand, as after a race): no push
        jid = _released_kaggle(c)
        c.request_resume(jid)
        c.cancel(jid)
        c.pending_kaggle.add(jid)
        c.kaggle_push = lambda j, *gen: calls.append(j) or (True, "ok")
        _run(a.kaggle_repush(jid))
        assert not calls, "a cancelled job was pushed to Kaggle"
        # cancelled while the push runs, and the push fails: the finished job must stay finished
        jid2 = _released_kaggle(c)
        c.request_resume(jid2)

        def failing(j, *gen):
            calls.append(j)
            time.sleep(0.2)
            return False, "boom"

        async def main():
            t = asyncio.ensure_future(a.kaggle_repush(jid2))
            await asyncio.sleep(0.05)
            c.cancel(jid2)
            await t
        c.kaggle_push = failing
        _run(main())
        assert calls == [jid2] and c.job(jid2)["state"] == "finished", "a failed push reopened a finished job: %s" % c.job(jid2)["state"]
        # the normal failure: still resuming -> needs_relaunch
        jid3 = _released_kaggle(c)
        c.request_resume(jid3)
        _run(a.kaggle_repush(jid3))
        assert c.job(jid3)["state"] == "needs_relaunch"
    finally:
        c.kaggle_push = old
        c.pending_kaggle.clear()


def test_push_runs_off_the_slow_loop():
    a = app_mod()
    c = a.core
    old = c.kaggle_push
    jid = _released_kaggle(c)
    c.request_resume(jid)
    done = []

    def slow(j, *gen):
        time.sleep(0.6)
        done.append(j)
        return True, "ok"

    async def main():
        t0 = time.time()
        a.kaggle_dispatch()                 # what the slow loop calls
        took = time.time() - t0
        await asyncio.sleep(0.05)
        early = list(done)
        await asyncio.sleep(0.9)
        return took, early
    c.kaggle_push = slow
    try:
        took, early = _run(main())
    finally:
        c.kaggle_push = old
    assert took < 0.2 and not early and done == [jid], "the push blocked the slow loop (%.2fs, %s, %s)" % (took, early, done)
    assert not c.pending_kaggle


def test_push_command_parsing():
    assert os.path.realpath(getattr(core_mod, "RUN_DIR", LIVE)).startswith(os.path.realpath(TMP)), \
        "would create folders under the live home: not run"
    c = mk()
    folder = os.path.join(TMP, "kaggle nb")
    os.makedirs(folder, exist_ok=True)
    kaggle = os.path.join(core_mod.BASE, "venv", "bin", "kaggle")
    rec = Recorder()
    old_run, old_allow = core_mod.subprocess.run, getattr(core_mod, "ALLOW_KAGGLE", None)
    core_mod.subprocess.run, core_mod.ALLOW_KAGGLE = rec, True
    try:
        def waiting(cmd):       # a job that waits for its re-push (nothing else is pushed)
            jid = c.create_job({"backend": "kaggle", "label": "k", "resume_cmd": cmd})["job_id"]
            c.db.update("jobs", "id", jid, {"state": "resuming", "released": 1, "exited": 1})
            return jid
        for cmd in (folder, "kaggle kernels push -p '%s'" % folder, 'kaggle kernels push -p "%s"' % folder,
                    "kaggle kernels push --path '%s'" % folder):
            del rec.calls[:]
            jid = waiting(cmd)
            ok, msg = c.kaggle_push(jid)
            assert ok and rec.calls == [[kaggle, "kernels", "push", "-p", folder]], "folder form %r -> %s (%s)" % (cmd, rec.calls, msg)
        for cmd in ("someuser/my-notebook", "kaggle kernels push someuser/my-notebook"):
            del rec.calls[:]
            jid = waiting(cmd)
            ok, msg = c.kaggle_push(jid)
            target = os.path.join(core_mod.RUN_DIR, "kaggle", jid)
            assert ok and rec.calls == [[kaggle, "kernels", "pull", "someuser/my-notebook", "-p", target, "-m"],
                                        [kaggle, "kernels", "push", "-p", target]], "slug form %r -> %s (%s)" % (cmd, rec.calls, msg)
        # (`-p <something that is not a folder>` is an error, also when it looks like a slug)
        for cmd in ("python train.py --epochs 3", "kaggle kernels push -p /no/such/folder", ""):
            del rec.calls[:]
            jid = waiting(cmd)
            ok, msg = c.kaggle_push(jid)
            assert not ok and not rec.calls and msg, "bad resume_cmd %r ran %s" % (cmd, rec.calls)
    finally:
        core_mod.subprocess.run = old_run
        if old_allow is not None:
            core_mod.ALLOW_KAGGLE = old_allow


def test_startup_requeues_pushes_and_marks_cloud_jobs_dirty():
    c = mk()
    jid = _released_kaggle(c)
    c.request_resume(jid)
    live = c.create_job({"backend": "colab", "label": "live"})["job_id"]
    done = c.create_job({"backend": "colab", "label": "done"})["job_id"]
    c.report_state(done, {"state": "finished"})
    c.db.update("jobs", "id", done, {"updated_at": time.time() - 3 * 86400})     # finished days ago: left alone
    c2 = Core(c.db)                     # the coordinator restarts: in-memory queues are gone
    assert not c2.relay_dirty and jid not in c2.pending_kaggle
    c2.on_startup()
    assert jid in c2.pending_kaggle, "a Kaggle job that was being re-pushed is stuck in 'resuming' after a restart"
    assert {jid, live} <= c2.relay_dirty and done not in c2.relay_dirty, c2.relay_dirty


# ============================================================================ relay pushes
class _Relay(object):
    """Fakes app.http_json / get_token and records what reached the 'relay', and when."""

    def __init__(self, a, delays=()):
        self.a, self.delays, self.sent, self.lock = a, list(delays), [], threading.Lock()
        self.old = (a.http_json, a.get_token)
        a.core.update_settings({"public_site_url": "https://relay.invalid"})
        a.http_json, a.get_token = self.http, lambda: "t"

    def http(self, method, url, payload=None, token=None, timeout=20):
        with self.lock:
            d = self.delays.pop(0) if self.delays else 0
        t0 = time.time()
        time.sleep(d)
        with self.lock:
            self.sent.append({"t0": t0, "t1": time.time(), "url": url, "payload": payload})
        return {}

    async def on_the_wire(self, left):
        """Until only `left` of the delays are unused: the request before them has been built and is being sent."""
        end = time.time() + 15
        while len(self.delays) > left and time.time() < end:
            await asyncio.sleep(0.01)
        assert len(self.delays) <= left, "nothing was sent"

    def docs(self, jid):
        h = self.a.core.job(jid)["token_hash"]
        return [x["payload"]["control"]["jobs"][h] for x in self.sent
                if "control" in (x["payload"] or {}) and h in x["payload"]["control"].get("jobs", {})]

    def close(self):
        self.a.http_json, self.a.get_token = self.old
        self.a.core.update_settings({"public_site_url": ""})
        self.a.core.relay_dirty.clear()


def test_relay_pushes_are_serialized_newest_lands_last():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "relay-order"})["job_id"]
    r = _Relay(a, delays=[0.6, 0.05, 0.05])

    async def main():
        c.relay_dirty.add(jid)
        t1 = asyncio.ensure_future(a.relay_push())      # carries desired=running, slow on the wire
        await r.on_the_wire(2)
        c.request_pause(jid, "user")
        t2 = asyncio.ensure_future(a.relay_push())      # carries desired=paused, fast
        await asyncio.gather(t1, t2)
        await a.relay_push()
    try:
        _run(main())
        docs = r.docs(jid)
        assert docs and docs[-1]["desired"] == "paused", "an older control doc landed last: %s" % [d["desired"] for d in docs]
        spans = sorted((x["t0"], x["t1"]) for x in r.sent)
        assert all(spans[i][1] <= spans[i + 1][0] + 1e-3 for i in range(len(spans) - 1)), "relay pushes overlapped"
    finally:
        r.close()
        c.cancel(jid)


def test_cancelled_push_still_holds_the_line():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "relay-cancel"})["job_id"]
    r = _Relay(a, delays=[0.6, 0.05, 0.05])

    async def main():
        c.relay_dirty.add(jid)
        try:        # /system/sleep gives up waiting after a timeout; the request itself is still on the wire
            await asyncio.wait_for(a.relay_push(force_mac=True), timeout=0.1)
        except asyncio.TimeoutError:
            pass
        c.request_pause(jid, "user")
        await a.relay_push()
        await asyncio.sleep(0.7)
        await a.relay_push()
    try:
        _run(main())
        docs = r.docs(jid)
        assert docs and docs[-1]["desired"] == "paused", "stale doc landed last after a timed-out push: %s" % [d["desired"] for d in docs]
        spans = sorted((x["t0"], x["t1"]) for x in r.sent)
        assert all(spans[i][1] <= spans[i + 1][0] + 1e-3 for i in range(len(spans) - 1)), "relay pushes overlapped"
    finally:
        r.close()
        c.cancel(jid)


def test_control_docs_are_pushed_again_every_12_hours():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "relay-refresh"})["job_id"]
    r = _Relay(a)
    try:
        _run(a.relay_push())
        n = len(r.docs(jid))
        assert n == 1
        _run(a.relay_push())
        assert len(r.docs(jid)) == n, "an unchanged doc was pushed again at once"
        a._relay["last_full"] = time.time() - 13 * 3600
        _run(a.relay_push())
        assert len(r.docs(jid)) == n + 1, "control docs are not refreshed (they expire at the relay after 30 days)"
    finally:
        r.close()
        c.cancel(jid)


# ============================================================================ leases follow the job
def _job_with_lease(c, sid, **job):
    jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": "leased"}, **job))["job_id"]
    lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": job.get("backend", "mac"), "cpu_cores": 1, "ram_gb": 1})["lease_id"]
    assert c.db.one("SELECT status FROM leases WHERE id=?", (lid,))["status"] == "granted"
    return jid, lid


def test_leases_released_when_the_job_stops_running():
    status = lambda c, lid: c.db.one("SELECT status FROM leases WHERE id=?", (lid,))["status"]  # noqa
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    # guard-stopped: saved and exited
    jid, lid = _job_with_lease(c, sid, pid=os.getpid())
    c.request_pause(jid, "guard", exit_after_save=True)
    c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True})
    assert status(c, lid) == "released", "a guard-stopped job kept its lease"
    # paused but still alive (holding its memory): the lease stays
    jid, lid = _job_with_lease(c, sid, pid=os.getpid())
    c.request_pause(jid, "user")
    c.report_state(jid, {"state": "paused", "reason": "user"})
    assert status(c, lid) == "granted", "a paused, still loaded job lost its lease"
    # crashed: process gone
    jid, lid = _job_with_lease(c, sid, pid=999999)
    c.db.update("jobs", "id", jid, {"reported": 1})
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch" and status(c, lid) == "released", "a crashed job kept its lease"
    # reported needs_relaunch
    jid, lid = _job_with_lease(c, sid, pid=os.getpid())
    c.report_state(jid, {"state": "needs_relaunch"})
    assert status(c, lid) == "released"
    # cloud runtime released
    jid, lid = _job_with_lease(c, sid, backend="colab")
    c.progress(jid, {"step": 2}, via_relay=True)
    c.request_pause(jid, "user")
    c.progress(jid, {"step": 3, "state": "paused", "reason": "user"}, via_relay=True)
    assert status(c, lid) == "granted"                      # paused but kept warm
    c.progress(jid, {"step": 3, "state": "paused", "reason": "user", "released": True}, via_relay=True)
    assert status(c, lid) == "released", "a released cloud runtime kept its lease"
    # a runtime that went away while it should be running: waits for a session to relaunch it
    jid, lid = _job_with_lease(c, sid, backend="colab")
    c.progress(jid, {"step": 3, "state": "paused", "reason": "quota", "released": True}, via_relay=True)
    assert c.job(jid)["state"] == "needs_relaunch" and status(c, lid) == "released"
    # cancelled with no process and no reporter: finished at once
    jid, lid = _job_with_lease(c, sid)
    c.cancel(jid)
    assert c.job(jid)["state"] == "finished" and status(c, lid) == "released", "cancel of a job without a process: %s, lease %s" % (
        c.job(jid)["state"], status(c, lid))
    # cancelled while running with a live process: finishes when it reports; the lease goes then
    jid, lid = _job_with_lease(c, sid, pid=os.getpid())
    c.progress(jid, {"step": 1})
    c.cancel(jid)
    assert c.job(jid)["state"] != "finished" and status(c, lid) == "granted"
    c.report_state(jid, {"state": "finished", "end_reason": "cancelled"})
    assert status(c, lid) == "released"


def test_lease_requests_are_validated():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    other = c.register_session({"name": "o"})["session_id"]
    for bad in ({"ram_gb": -1}, {"cpu_cores": -0.5}, {"vram_gb": float("inf")}, {"cpu_cores": "nan"}, {"est_minutes": -5},
                {"ram_gb": "lots"}, {"ram_gb": [1]}):
        raises(400, c.request_lease, dict({"session_id": sid, "backend": "mac"}, **bad))
    raises(400, c.request_lease, {"backend": "mac", "ram_gb": 1})                      # no session
    ended = c.register_session({"name": "e"})["session_id"]
    c.end_session(ended)
    raises(409, c.request_lease, {"session_id": ended, "backend": "mac", "ram_gb": 1})
    theirs = c.create_job({"session_id": other, "backend": "mac", "label": "theirs"})["job_id"]
    raises(400, c.request_lease, {"session_id": sid, "job_id": theirs, "backend": "mac", "ram_gb": 1})
    raises(404, c.request_lease, {"session_id": sid, "job_id": "j_nope", "backend": "mac", "ram_gb": 1})
    assert not c.db.q("SELECT id FROM leases"), "a refused request left a lease row behind"
    # session-scoped commands may only name the session's own jobs
    for kind in ("pause", "resume", "cancel", "stop_after_epoch"):
        raises(400, c.add_command, sid, {"kind": kind, "job_id": theirs})
    j = c.job(theirs)
    assert j["state"] == "running" and not j["cancel_requested"] and not j["stop_after_epoch"]
    assert c.add_command(other, {"kind": "pause", "job_id": theirs})["desired"] == "paused"
    ok = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 0, "cpu_cores": 0, "est_minutes": "30"})
    assert ok["status"] == "granted", ok


def test_reap_covers_stale_sessions():
    c = mk()
    c.guard_tick(sample())
    c.last_wake_at = 0
    sid = c.register_session({"name": "s"})["session_id"]
    c.db.update("sessions", "id", sid, {"status": "stale", "last_heartbeat": time.time() - 1000})
    l = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})
    c.reap()
    st = c.db.one("SELECT status FROM leases WHERE id=?", (l["lease_id"],))["status"]
    assert st == "released", "a stale session's new lease survives the reaper (%s)" % st
    n = len(c.db.q("SELECT id FROM events"))
    c.reap()
    assert len(c.db.q("SELECT id FROM events")) == n, "the reaper repeats itself for a stale session"


# ============================================================================ guard
def test_trip_needs_two_bad_samples_and_clear_needs_three_good_ones():
    c = mk()
    c.guard_tick(sample())
    c.guard_tick(sample(avail=5))
    assert c.guard["status"] != "tripped", "tripped on a single bad sample"
    c.guard_tick(sample())                                   # a blip: the count starts again
    c.guard_tick(sample(avail=5))
    assert c.guard["status"] != "tripped"
    c.guard_tick(sample(avail=5))
    assert c.guard["status"] == "tripped"
    c.guard_tick(sample(avail=8.5))                          # above the headroom, but not by 1 GB
    c.guard_tick(sample(avail=8.5))
    c.guard_tick(sample(avail=8.5))
    c.guard_tick(sample(avail=8.5))
    assert c.guard["status"] == "tripped", "RAM trip cleared without 1 GB of margin"
    c.guard_tick(sample(avail=9.5))
    c.guard_tick(sample(avail=9.5))
    assert c.guard["status"] == "tripped", "RAM trip cleared before 3 good samples"
    c.guard_tick(sample(avail=9.5))
    assert c.guard["status"] != "tripped"
    # swap trips (strict mode) need two samples as well
    c = mk()
    c.update_settings({"guard_mode": "strict"})
    c.guard_tick(sample(swap=0))
    c.guard_tick(sample(swap=10))
    assert c.guard["status"] != "tripped"
    c.guard_tick(sample(swap=10))
    assert c.guard["status"] == "tripped"


def _trip(c, **kw):
    for _ in range(int(getattr(c, "guard_trip_samples", 1))):
        c.guard_tick(sample(**kw))


def test_guard_asks_each_job_once_and_only_live_processes():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    held = c.create_job({"session_id": sid, "backend": "mac", "label": "user-paused-stuck", "pid": os.getpid()})["job_id"]
    c.progress(held, {"step": 1})
    time.sleep(0.01)
    other = c.create_job({"session_id": sid, "backend": "mac", "label": "running-older", "pid": os.getpid()})["job_id"]
    c.progress(other, {"step": 1})
    c.db.update("jobs", "id", other, {"created_at": time.time() - 100})         # 'held' is the newest: asked first
    dead = c.create_job({"session_id": sid, "backend": "mac", "label": "no-process"})["job_id"]
    c.db.update("jobs", "id", dead, {"created_at": time.time() - 200})          # the oldest: its turn comes last
    c.request_pause(held, "user")
    c.report_state(held, {"state": "paused", "reason": "user"})                # paused by the user, still in memory
    asked = lambda: [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE (msg LIKE 'Guard paused%' OR msg LIKE 'Guard asked%') ORDER BY id")]  # noqa
    _trip(c, avail=5)
    assert len(asked()) == 1 and "user-paused-stuck" in asked()[0], asked()
    for _ in range(3):                                                         # it does not exit: 45 s pass each time
        c._guard_target = (c._guard_target[0], time.time() - 50) if c._guard_target else None
        c.guard_tick(sample(avail=5))
        c.guard_tick(sample(avail=5))
    a = asked()
    assert len(a) >= 2 and "running-older" in a[1], "the guard kept choosing the same job / skipped the other: %s" % a
    assert c.job(other)["reason"] == "guard", c.job(other)["reason"]
    # most real jobs are registered without a pid: the job without one gets its turn like any other,
    # and its session is told at once
    assert len(a) == 3 and "no-process" in a[2] and c.job(dead)["reason"] == "guard", a
    assert [t["job_id"] for t in _told(c) if t["job_id"] == dead] == [dead]
    # after the trip has cleared, a new trip may ask again
    for _ in range(4):
        c.guard_tick(sample(avail=30))
    assert c.guard["status"] != "tripped"
    c.report_state(other, {"state": "running"})
    c.request_resume(other)
    c.report_state(other, {"state": "running"})
    _trip(c, avail=5)
    c.guard_tick(sample(avail=5))
    assert len(asked()) >= 3


def test_growth_baseline_moves_only_when_the_target_is_gone():
    c = mk()
    c.guard_tick(sample(swap=5000))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "big", "pid": os.getpid()})["job_id"]
    c.progress(jid, {"step": 1})
    _trip(c, swap=5200)
    assert c.guard["status"] == "tripped" and c.job(jid)["reason"] == "guard"
    c._guard_target = (jid, time.time() - 50)                 # 45 s later it still has not exited
    c.guard_tick(sample(swap=5200))
    c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5000, "swap growth was accepted although the job never stopped (baseline %s)" % c.guard["swap_baseline_mb"]
    assert c.guard["status"] == "tripped"
    c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True})    # now it is really gone
    c.guard_tick(sample(swap=5200))
    c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped", (c.guard["swap_baseline_mb"], c.guard["status"])


# ============================================================================ heartbeat robustness
def test_heartbeat_survives_a_bad_capacity_entry():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    c.db.update("sessions", "id", sid, {"last_heartbeat": 1.0, "status": "stale"})
    out = c.heartbeat(sid, {"capacity": [{"backend": "aws", "gpu": "A100"}, "junk", {"backend": "kaggle", "gpu": "T4"}],
                            "holding": "x"})
    s = c.session(sid)
    assert out["ok"] and s["last_heartbeat"] > 1.0 and s["status"] == "active" and s["holding"] == "x"
    assert c.db.one("SELECT data FROM capacity WHERE backend='kaggle'")["data"]["gpu"] == "T4", "valid entry after a bad one was dropped"
    c.db.update("sessions", "id", sid, {"last_heartbeat": 1.0})
    c.heartbeat(sid, {"capacity": {"backend": "kaggle", "vram_total_gb": "abc", "vram_used_gb": {"x": 1}}})
    assert c.session(sid)["last_heartbeat"] > 1.0


# ============================================================================ ids
def test_ids_have_12_hex_chars():
    ids = {core_mod.new_id("j") for _ in range(200)}
    assert len(ids) == 200 and all(len(i) == 14 and i.startswith("j_") and int(i[2:], 16) >= 0 for i in ids), sorted(ids)[:3]


# ============================================================================ strings, bad input, body size
def test_text_fields_are_stored_as_strings():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    obj_ = {"nested": ["x"]}
    c.set_idea(tid, {"idea": obj_, "why": ["a", "b"], "success": 5})
    c.set_plan(tid, [{"step": obj_, "state": "done", "note": ["n"]}, "plain step"])
    c.set_health(tid, [{"metric": obj_, "now": obj_, "expected": ["0.4", "0.6"], "verdict": "normal", "why": obj_},
                       {"metric": "loss", "now": 0.5, "expected": "0.4-0.6", "verdict": "normal"}])
    c.set_facts(tid, [{"label": obj_, "value": obj_}, {"label": "epochs", "value": 3}])
    c.add_baseline({"tab_id": tid, "metric": obj_, "value": 0.9, "title": obj_, "authors": ["A", "B"], "year": 2020,
                    "setup": obj_, "note": obj_, "run": obj_, "source_url": obj_, "comparable": True})
    c.upsert_panel({"panel_id": "st", "title": obj_, "kind": "stat", "spec": {"value": obj_, "label": obj_, "sub": ["s"]}})
    c.upsert_panel({"panel_id": "tb", "title": "t", "kind": "table",
                    "spec": {"columns": ["a", obj_, 3], "rows": [[1, "x", obj_], "notalist", [None, 2.5, ["y"]]]}})
    c.upsert_panel({"panel_id": "br", "title": "t", "kind": "bar", "spec": {"y_label": obj_, "bars": [{"label": obj_, "value": 1}, 7]}})
    c.upsert_panel({"panel_id": "cm", "title": "t", "kind": "comparison",
                    "spec": {"metric": obj_, "rows": [{"label": obj_, "value": 1, "note": obj_, "source_url": obj_}]}})
    c.upsert_panel({"panel_id": "ln", "title": "t", "kind": "line",
                    "spec": {"x_label": obj_, "series": [{"name": obj_, "run": obj_, "metric": obj_, "points": [[1, 2]]}]}})
    c.upsert_panel({"panel_id": "tx", "title": "t", "kind": "text", "spec": {"text": obj_}})
    st = c.build_state()
    tab = [t for t in st["tabs"] if t["id"] == tid][0]
    text = lambda v: isinstance(v, str)                               # noqa
    scalar = lambda v: v is None or isinstance(v, (str, int, float))  # noqa
    assert all(text(tab["idea"][k]) for k in ("idea", "why", "success")), tab["idea"]
    assert all(text(p["step"]) and text(p["note"]) for p in tab["plan"]) and tab["plan"][1]["step"] == "plain step", tab["plan"]
    assert all(text(h["metric"]) and text(h["why"]) and scalar(h["now"]) and scalar(h["expected"]) for h in tab["health"]), tab["health"]
    assert tab["health"][1]["now"] == 0.5
    assert all(text(f["label"]) and scalar(f["value"]) for f in tab["facts"]) and tab["facts"][1]["value"] == 3, tab["facts"]
    b = st["baselines"][0]
    assert all(text(b[k]) for k in ("metric", "title", "authors", "setup", "note", "run", "source_url")) and b["value"] == 0.9 \
        and b["year"] == 2020 and b["comparable"] is True, b
    panels = {p["panel_id"]: p for p in st["panels"]}
    assert text(panels["st"]["title"]) and text(panels["st"]["spec"]["label"]) and text(panels["st"]["spec"]["sub"]) \
        and scalar(panels["st"]["spec"]["value"]), panels["st"]
    tb = panels["tb"]["spec"]
    assert all(text(x) for x in tb["columns"]) and all(isinstance(r, list) and all(scalar(x) for x in r) for r in tb["rows"]), tb
    assert tb["rows"][0][0] == 1 and tb["rows"][-1][1] == 2.5 and len(tb["rows"]) == 3
    assert text(panels["br"]["spec"]["y_label"]) and all(isinstance(x, dict) and text(x["label"]) for x in panels["br"]["spec"]["bars"])
    cm = panels["cm"]["spec"]
    assert text(cm["metric"]) and all(text(r["label"]) and text(r["note"]) and text(r["source_url"]) for r in cm["rows"]), cm
    ln = panels["ln"]["spec"]
    assert text(ln["x_label"]) and all(text(x["name"]) and text(x["run"]) and text(x["metric"]) for x in ln["series"]), ln
    assert ln["series"][0]["points"] == [[1, 2]] and text(panels["tx"]["spec"]["text"])
    assert len(c.set_idea(tid, {"idea": "x" * 100000}) and c.tab(tid)["idea"]["idea"]) <= 10000, "no truncation"
    # what is not about text stays as it was sent: unknown kinds and zones, the source of a row
    c.upsert_panel({"panel_id": "uk", "title": "t", "kind": "heatmap", "zone": "side", "spec": {"z": [[1, 2]]}})
    c.upsert_panel({"panel_id": "sr", "title": "t", "kind": "comparison",
                    "spec": {"rows": [{"label": "paper", "value": 1, "source": "research"}, {"label": "ours", "value": 2}]}})
    panels = {p["panel_id"]: p for p in c.build_state()["panels"]}
    assert (panels["uk"]["kind"], panels["uk"]["zone"], panels["uk"]["spec"]) == ("heatmap", "side", {"z": [[1, 2]]}), panels["uk"]
    assert panels["sr"]["spec"]["rows"] == [{"label": "paper", "value": 1, "source": "research"}, {"label": "ours", "value": 2}]


def test_snapshot_coerces_rows_stored_before_the_fix():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    obj_ = {"nested": ["x"]}
    c.db.update("tabs", "id", tid, {"idea": {"idea": obj_, "why": "w", "success": "s"},
                                    "plan": [{"step": obj_, "state": "done", "note": obj_}, 5],
                                    "health": [{"metric": obj_, "now": obj_, "verdict": "normal", "why": obj_}, "junk"]})
    c.db.insert("panels", {"panel_id": "old", "tab_id": None, "title": "t", "kind": "stat",
                           "spec": {"value": 1, "label": obj_, "sub": obj_}, "source": "claude", "zone": "tiles",
                           "private": 0, "updated_at": time.time()})
    c.db.insert("baselines", {"tab_id": tid, "data": {"metric": obj_, "value": 1, "title": obj_}, "source": "research",
                              "private": 0, "created_at": time.time()})
    # (a plan or health list nothing has dated is from before the visibility boundary, and is published only
    # when the user has said so)
    c.update_settings({"publish_unmarked": True}) if "publish_unmarked" in c.settings() else None
    snap = c.public_snapshot()
    tab = snap["tabs"][0]
    text = lambda v: isinstance(v, str)  # noqa
    assert text(tab["idea"]["idea"]) and all(text(p["step"]) and text(p["note"]) for p in tab["plan"]) and len(tab["plan"]) == 1, tab
    assert all(text(h["metric"]) and text(h["why"]) and not isinstance(h["now"], (dict, list)) for h in tab["health"]), tab["health"]
    assert text(snap["panels"][0]["spec"]["label"]) and text(snap["panels"][0]["spec"]["sub"]), snap["panels"]
    assert text(snap["baselines"][0]["metric"]) and text(snap["baselines"][0]["title"]), snap["baselines"]


def test_bad_input_is_400_not_500():
    sid = api("POST", "/sessions", {"name": "bad-input"})["session_id"]
    tid = api("POST", "/tabs", {"session_id": sid, "title": "t"})["tab_id"]
    jid = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "bad-input-job"})["job_id"]
    cases = [("POST", "/metrics", 5), ("POST", "/metrics", [5, "x"]), ("POST", "/metrics", "text"),
             ("POST", "/jobs/%s/state" % jid, [1]), ("POST", "/jobs/%s/state" % jid, 7),
             ("POST", "/jobs/%s/progress" % jid, {"step": 2 ** 70}),
             ("POST", "/jobs/%s/progress" % jid, {"step": 1, "metrics": {"loss": {"a": 1}}}),
             ("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "x", "pid": 2 ** 70}),
             ("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "x", "total_steps": 2 ** 80}),
             ("PUT", "/tabs/%s/plan" % tid, [5]), ("PUT", "/tabs/%s/plan" % tid, 5),
             ("PUT", "/tabs/%s/health" % tid, [5]), ("PUT", "/tabs/%s/health" % tid, "x"),
             ("PUT", "/tabs/%s/facts" % tid, 5), ("POST", "/tabs/%s/recap" % tid, [5]), ("POST", "/tabs/%s/recap" % tid, 5),
             ("POST", "/sessions/%s/heartbeat" % sid, {"capacity": 5}),
             ("POST", "/metrics", {"name": "loss", "step": 2 ** 70, "value": 1, "source": ["claude"]}),
             ("POST", "/events", {"msg": "x", "source": ["claude"], "level": {"a": 1}}),
             ("POST", "/versions", {"artifact": "a", "version": "1", "source": {"x": 1}}),
             ("POST", "/sessions", {"name": "x", "priority": [1]}),
             ("POST", "/sessions/%s/priority" % sid, {"priority": {"a": 1}}),
             ("POST", "/sessions/%s/commands" % sid, {"kind": ["pause"]}),
             ("POST", "/panels", {"panel_id": "bad", "kind": {"a": 1}, "zone": ["x"], "spec": 5}),
             ("PUT", "/settings", {"backends": {"mac": [1]}, "keep_warm_minutes": [1]})]
    bad = []
    for m, p, b in cases:
        r = requests.request(m, U + p, json=b, timeout=15)
        if r.status_code >= 500:
            bad.append((m, p, b, r.status_code))
    assert not bad, "server errors on bad input: %s" % bad
    for m, p, b in cases[:6] + cases[9:11]:
        r = requests.request(m, U + p, json=b, timeout=15)
        assert r.status_code == 400 and "error" in r.json(), (m, p, b, r.status_code, r.text[:100])
    assert api("GET", "/health") == "ok" and api("GET", "/jobs/" + jid)["state"] == "running"
    api("GET", "/state")
    api("POST", "/jobs/%s/cancel" % jid)
    api("DELETE", "/sessions/" + sid)


def test_request_bodies_are_capped_at_2_mb():
    big = json.dumps({"msg": "x" * (3 * 1024 * 1024)})
    r = requests.post(U_() + "/events", data=big, headers={"Content-Type": "application/json"}, timeout=15)
    assert r.status_code == 413, r.status_code

    def chunks():       # no Content-Length: the cap must count what actually arrives
        for _ in range(48):
            yield b"x" * 65536
    try:
        r = requests.post(U_() + "/events", data=chunks(), timeout=15)
        assert r.status_code == 413, r.status_code
    except requests.exceptions.ConnectionError:
        pass            # the server may close the connection before the upload has finished
    ok = requests.post(U_() + "/events", data=json.dumps({"msg": "y" * (1024 * 1024)}),
                       headers={"Content-Type": "application/json"}, timeout=15)
    assert ok.status_code == 200, ok.status_code


def U_():
    return instance()


# ============================================================================ settings are atomic
def test_settings_patch_is_all_or_nothing():
    c = mk()
    before = dict(c.settings())
    raises(400, c.update_settings, {"ram_headroom_gb": 12, "keep_warm_minutes": 5, "guard_mode": "bogus"})
    raises(400, c.update_settings, {"swap_growth_mb": 128, "wake_grace_s": -1})
    raises(400, c.update_settings, {"stall_steps": 100, "public_site_url": "http://plain.example"})
    assert c.settings() == before, "the cache changed after a rejected patch"
    assert Core(c.db).settings() == before, "part of a rejected patch was committed: %s" % Core(c.db).settings()
    s = c.update_settings({"ram_headroom_gb": 12, "guard_mode": "strict", "backends": {"colab": False}})
    assert s["ram_headroom_gb"] == 12 and s["guard_mode"] == "strict" and s["backends"] == {"mac": True, "colab": False, "kaggle": True}
    assert Core(c.db).settings() == s


# ============================================================================ frame / sniffing headers, cross-site
def test_security_headers_on_every_response():
    instance()
    sid = api("POST", "/sessions", {"name": "hdr"})["session_id"]
    for m, p, kw in (("GET", "/health", {}), ("GET", "/state", {}), ("GET", "/", {}), ("GET", "/no/such/route", {}),
                     ("POST", "/sessions", {"data": "{not json"}), ("GET", "/jobs/j_nope", {}),
                     ("GET", "/state", {"headers": {"Origin": "https://evil.example"}}),
                     ("GET", "/publish/preview", {}), ("DELETE", "/sessions/" + sid, {})):
        r = requests.request(m, U + p, timeout=15, **kw)
        h = r.headers
        assert h.get("X-Frame-Options") == "DENY" and "frame-ancestors 'none'" in h.get("Content-Security-Policy", "") \
            and h.get("X-Content-Type-Options") == "nosniff", "%s %s (%d): %s" % (m, p, r.status_code, dict(h))
    r = requests.get(U + "/stream", stream=True, timeout=15)
    try:
        assert r.headers.get("X-Frame-Options") == "DENY" and r.headers.get("X-Content-Type-Options") == "nosniff"
    finally:
        r.close()


def test_cross_site_requests_are_rejected():
    instance()
    n = len(api("GET", "/state")["sessions"])
    cross = {"Sec-Fetch-Site": "cross-site"}
    r = requests.post(U + "/sessions", json={"name": "cross"}, headers=cross, timeout=15)
    assert r.status_code == 403, r.status_code
    assert requests.post(U + "/pause-all", headers=cross, timeout=15).status_code == 403
    assert requests.get(U + "/state", headers=dict(cross, **{"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}), timeout=15).status_code == 403
    assert requests.get(U + "/", headers=dict(cross, **{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}), timeout=15).status_code == 403
    assert len(api("GET", "/state")["sessions"]) == n
    for site in ("same-origin", "none", "same-site"):
        assert requests.get(U + "/state", headers={"Sec-Fetch-Site": site}, timeout=15).status_code == 200, site
    # a link to the dashboard clicked on another site is a plain top-level page load: allowed (it can't be framed)
    nav = dict(cross, **{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
    assert requests.get(U + "/", headers=nav, timeout=15).status_code == 200
    assert requests.post(U + "/pause-all", headers=nav, timeout=15).status_code == 403


def test_request_filter_rules():
    a = app_mod()

    class Req(object):
        def __init__(self, method="GET", **h):
            self.method = method
            self.headers = dict({"host": "127.0.0.1:%d" % PORT}, **{k.replace("_", "-"): v for k, v in h.items()})
    me = "http://127.0.0.1:%d" % PORT
    assert not a.refused(Req()) and not a.refused(Req("POST", origin=me, sec_fetch_site="same-origin"))
    assert a.refused(Req(host="evil.example")) and a.refused(Req("POST", origin="https://evil.example"))
    assert a.refused(Req("POST", sec_fetch_site="cross-site"))
    assert a.refused(Req("GET", sec_fetch_site="cross-site", sec_fetch_mode="no-cors", sec_fetch_dest="image"))
    assert not a.refused(Req("GET", sec_fetch_site="cross-site", sec_fetch_mode="navigate", sec_fetch_dest="document"))
    assert a.refused(Req("GET", sec_fetch_site="cross-site", sec_fetch_mode="navigate", sec_fetch_dest="iframe"))
    old = set(a.ALLOWED_ORIGINS)
    a.ALLOWED_ORIGINS.add("http://localhost:5173")       # what MLP_DEV=1 allows: the dev server keeps working
    try:
        assert not a.refused(Req("POST", origin="http://localhost:5173", sec_fetch_site="cross-site"))
    finally:
        a.ALLOWED_ORIGINS.clear()
        a.ALLOWED_ORIGINS.update(old)
    assert a.refused(Req("POST", origin="http://localhost:5173", sec_fetch_site="cross-site"))


# ============================================================================ publish result
def test_publish_failure_is_not_http_200():
    r = requests.post(instance() + "/publish", timeout=15)
    assert r.status_code >= 400 and r.json()["ok"] is False and r.json()["error"], (r.status_code, r.text)


def test_publish_errors_token_rotation_and_size_limit():
    import urllib.error
    a = app_mod()
    r = _Relay(a)
    old_cache = dict(a._token_cache)
    try:
        ok = _run(a.publish_now(manual=True))
        assert ok["ok"] is True and len([x for x in r.sent if "snapshot" in x["payload"]]) == 1, ok
        # the relay rejects the token (it was rotated): the cached one is dropped at once
        a._token_cache.update(v="OLD-TOKEN", t=time.time())

        def unauthorized(method, url, payload=None, token=None, timeout=20):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        a.http_json = unauthorized
        res = _run(a.publish_now(manual=True))
        assert res["ok"] is False and res.get("status", 200) >= 400, res
        assert a._token_cache["v"] is None, "the rejected publish token stays cached for 10 minutes"
        # an oversized snapshot is refused before anything is sent
        a.http_json = r.http
        n = len(r.sent)
        for k in range(6):          # six panels of about 0.9 MB each
            a.core.upsert_panel({"panel_id": "huge%d" % k, "title": "t", "kind": "table",
                                 "spec": {"columns": ["c"], "rows": [["row %d %s" % (i, "ab cd " * 150)] for i in range(1000)]}})
        res = _run(a.publish_now(manual=True))
        assert res["ok"] is False and "4 MB" in res["error"] and len(r.sent) == n, (res, len(r.sent) - n)
        assert res.get("status") == 413
    finally:
        a.db.x("DELETE FROM panels WHERE panel_id LIKE 'huge%'")
        a._token_cache.update(old_cache)
        r.close()


# ============================================================================ performance
def test_best_and_last_use_the_whole_series():
    c = mk()
    rows = [(i, 1.0) for i in range(1000)]
    rows[500] = (500, 100.0)           # the true best is not one of the ~400 points that survive downsampling
    for step, v in rows:
        c.db.insert("metrics", {"run": "r", "name": "acc", "step": step, "value": v, "source": "claude", "private": 0,
                                "created_at": time.time()})
        c.db.insert("metrics", {"run": "r", "name": "loss", "step": step, "value": 5.0 if step != 500 else 0.001,
                                "source": "claude", "private": 0, "created_at": time.time()})
    c.db.insert("metrics", {"run": "r", "name": "acc", "step": 1000, "value": None, "source": "claude", "private": 0,
                            "created_at": time.time()})
    m = c.build_state()["metrics"]
    assert len(m["r|acc"]["points"]) <= 402
    assert m["r|acc"]["best"] == 100.0, "best taken from the downsampled points: %s" % m["r|acc"]["best"]
    assert m["r|loss"]["best"] == 0.001 and m["r|acc"]["last"] == 1.0
    pub = c.public_snapshot()["metrics"]
    assert pub["r|acc"]["best"] == 100.0 and pub["r|loss"]["best"] == 0.001


def test_metric_series_are_incremental():
    c = mk()
    for run in ("a", "b", "c"):
        for i in range(50):
            c.insert_metric({"run": run, "step": i, "name": "acc", "value": i})
    assert set(c.metric_series()) == {"a|acc", "b|acc", "c|acc"}
    built = []
    orig = c._series
    c._series = lambda db, run, name, *a, **kw: built.append((run, name)) or orig(db, run, name, *a, **kw)
    c.metric_series()
    assert built == [], "unchanged series were recomputed: %s" % built
    c.insert_metric({"run": "b", "step": 50, "name": "acc", "value": 99})
    c.insert_metric({"run": "d", "step": 0, "name": "loss", "value": 1})
    m = c.metric_series()
    assert sorted(built) == [("b", "acc"), ("d", "loss")], "recomputed %s" % built
    assert m["b|acc"]["last"] == 99 and m["b|acc"]["best"] == 99 and len(m["b|acc"]["points"]) == 51 and "d|loss" in m
    assert c.build_state()["metrics"]["a|acc"]["points"][-1] == [49.0, 49.0]


def test_state_and_snapshot_are_built_off_the_event_loop():
    a = app_mod()
    old = (a.core.build_state, a.core.public_snapshot)
    real_state = old[0]()

    def slow_state():
        time.sleep(0.5)
        return real_state

    def slow_snapshot(state=None):
        time.sleep(0.5)
        return {"ok": True}

    async def lag_during(make):
        worst, stop = [0.0], []

        async def ticker():
            while not stop:
                t = time.monotonic()
                await asyncio.sleep(0.01)
                worst[0] = max(worst[0], time.monotonic() - t - 0.01)
        tk = asyncio.ensure_future(ticker())
        await asyncio.sleep(0.02)
        resp = await make()
        stop.append(1)
        await tk
        return worst[0], resp
    a.core.build_state, a.core.public_snapshot = slow_state, slow_snapshot
    try:
        lag, resp = _run(lag_during(lambda: a.state()))
        assert lag < 0.25, "GET /state blocked the event loop for %.2f s" % lag
        assert json.loads(resp.body)["server"]["version"]
        lag, resp = _run(lag_during(lambda: a.r_preview()))
        assert lag < 0.25, "GET /publish/preview blocked the event loop for %.2f s" % lag
        for route in (a.r_sessions_list, a.r_tabs_list, a.r_jobs_list):
            lag, resp = _run(lag_during(lambda: route()))
            assert lag < 0.25, "%s blocked the event loop for %.2f s" % (route.__name__, lag)
    finally:
        a.core.build_state, a.core.public_snapshot = old


# ============================================================================ smaller cases
def test_mac_awake_heals_itself():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "slept"})["job_id"]
    c.on_sleep()
    assert not c.mac_awake and c.job(jid)["reason"] == "sleep"
    c.check_awake()
    assert not c.mac_awake, "healed at once: a real sleep would be cut short"
    c._asleep_mono -= 61            # the loop has been running normally for over a minute since
    c.check_awake()
    assert c.mac_awake and c.job(jid)["state"] == "running", "mac_awake stayed false (%s, %s)" % (c.mac_awake, c.job(jid)["state"])


def test_auto_publish_hash_ignores_volatile_fields():
    a = app_mod()
    c = a.core
    r = _Relay(a)
    sid = c.register_session({"name": "hash-session"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "hash-job"})["job_id"]
    old_publish = dict(c.publish)
    snaps = lambda: len([x for x in r.sent if "snapshot" in (x["payload"] or {})])  # noqa
    try:
        first = _run(a.publish_now(manual=False))
        assert first.get("ok") and snaps() == 1, first
        c.heartbeat(sid, {})                                    # heartbeat time
        c.guard_tick(sample(avail=20.0 + (time.time() % 1)))     # free RAM
        second = _run(a.publish_now(manual=False))                # ...and the "Published" event of the first one
        assert second.get("skipped") == "unchanged" and snaps() == 1, "auto-publish re-published an idle dashboard: %s" % second
        c.progress(jid, {"step": 5})
        third = _run(a.publish_now(manual=False))
        assert third.get("ok") and not third.get("skipped") and snaps() == 2, third
    finally:
        c.publish.clear()
        c.publish.update(old_publish)
        c.cancel(jid)
        c.end_session(sid)
        r.close()


# ============================================================================ guard force-stop, lease reaping, retention
CLIENT = os.path.join(INSTALL, "client")
PLAIN = "import time; print('ready', flush=True); time.sleep(300)"
STUBBORN = ("import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); "
            "time.sleep(300)")
FAMILY = ("import subprocess, sys, time; k = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); "
          "print('ready %d' % k.pid, flush=True); time.sleep(300)")
_kids = []


def _child(code=PLAIN, new_session=True, **kw):
    """A process of our own for the guard to stop: the only kind of process these tests really signal.
    Returns (Popen, the words it printed after 'ready')."""
    p = subprocess.Popen([PY, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                         start_new_session=new_session, **kw)
    _kids.append(p)
    words = p.stdout.readline().split()
    assert words[:1] == ["ready"], "child process did not start"
    return p, words[1:]


def _reap_kids():
    while _kids:
        p = _kids.pop()
        if p.poll() is None:        # only pids this test started
            p.kill()
        try:
            p.wait(timeout=5)
        except Exception:
            pass
        for f in (p.stdout, p.stderr):
            if f is not None:
                f.close()


class _FakeSignals(object):
    """Stands in for os.kill / os.killpg while a test checks WHO would be signalled: the call is
    recorded and nothing is sent (signal 0, an existence check, goes through)."""

    def __enter__(self):
        self.calls, self._kill, self._killpg = [], os.kill, os.killpg
        os.kill = lambda pid, sig: self._kill(pid, 0) if sig == 0 else self.calls.append(("kill", pid, int(sig)))
        os.killpg = lambda pg, sig: self._killpg(pg, 0) if sig == 0 else self.calls.append(("killpg", pg, int(sig)))
        return self

    def __exit__(self, *a):
        os.kill, os.killpg = self._kill, self._killpg


def _forced(c):
    return [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE msg LIKE 'Guard force-stopped%' ORDER BY id")]


def _lease_status(c, lid):
    return c.db.one("SELECT status FROM leases WHERE id=?", (lid,))["status"]


def _grace_over(c, jid, s=None):
    """The job was asked to save and stop `s` seconds ago (default: 5 s more than the grace period)."""
    at = time.time() - (core_mod.GUARD_GRACE_S + 5 if s is None else s)
    c._stops[jid]["asked_at"] = at


def _term_ago(c, jid, s):
    """The last signal for this job's stop request was sent `s` seconds earlier than recorded."""
    c._stops[jid]["at"] -= s


def _launch(c, jid):
    """Let the coordinator start the job's resume_cmd (its own process group) and wait until the
    program says 'ready' in the job log. The processes are this test's own (the Core runs in-process).
    Returns (the leader's Popen, the words printed after 'ready')."""
    ok, msg = c.launch_mac_job(c.job(jid))
    assert ok, msg
    p = c.children[c.job(jid)["pid"]]
    _kids.append(p)
    log = os.path.join(core_mod.LOG_DIR, "job_%s.log" % jid)
    words = _until(lambda: [l.split() for l in open(log).read().splitlines() if l.startswith("ready")], "the launched job to start")
    return p, words[0][1:]


def _py(code):
    import shlex
    return "%s -c %s" % (shlex.quote(PY), shlex.quote(code))


def _unresponsive_job(pid=None, label="deaf", tamper=None, own=True, launch=None, job=None, **bad):
    """A fresh Core whose guard asked a job to save and stop and then saw the grace period pass with
    the process still there. The job's process is `pid`, reported the way mlp.py reports its own pid
    ("self_pid": true) unless own=False (a pid registered by hand); or, with launch=<python code>, a
    process group the coordinator starts itself. Returns (core, job id, lease id)."""
    bad = bad or {"avail": 5}
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    body = dict({"session_id": sid, "backend": "mac", "label": label}, **(job or {}))
    if launch:
        body["resume_cmd"] = _py(launch)
        body["cwd"] = TMP
    else:
        body["pid"] = pid
        if own:
            body["self_pid"] = True
    jid = c.create_job(body)["job_id"]
    if launch:
        c.launched = _launch(c, jid)
    lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
    c.progress(jid, {"step": 1})
    _trip(c, **bad)
    assert c._guard_target and c._guard_target[0] == jid and c.job(jid)["exit_after_save"], "the guard did not ask pid %s" % pid
    c.guard_tick(sample(**bad))
    assert not _forced(c), "force-stopped inside the grace period"
    if tamper:
        tamper(c, jid)
        c.guard_tick(sample(**bad))             # the guard sees what changed
    if jid in c._stops:
        _grace_over(c, jid)
    c.guard_tick(sample(**bad))
    return c, jid, lid


def test_pid_start_time_is_stored_and_used_for_liveness():
    import psutil
    conn = _old_db(os.path.join(TMP, "old25.db"))       # an existing database gets the column
    conn.close()
    c = Core(DB(os.path.join(TMP, "old25.db")))
    assert "pid_started" in [r["name"] for r in c.db.q("PRAGMA table_info(jobs)")], "no pid_started column after upgrade"
    sid = c.register_session({"name": "s"})["session_id"]
    p, _ = _child()
    p2, _ = _child()
    try:
        born = psutil.Process(p.pid).create_time()
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "j", "pid": p.pid})["job_id"]
        j = c.job(jid)
        assert j["pid_started"] is not None and abs(j["pid_started"] - born) < 1, (j["pid_started"], born)
        assert c._alive(j) is True
        c.progress(jid, {"step": 1, "pid": p.pid})                       # the same pid again: nothing changes
        assert c.job(jid)["pid_started"] == j["pid_started"]
        # the pid now belongs to a process that started at another time (= it was reused): not our job
        c.db.update("jobs", "id", jid, {"pid_started": born - 3600})
        assert c._alive(c.job(jid)) is False, "a reused pid still counts as the job being alive"
        c.check_jobs()
        assert c.job(jid)["state"] == "needs_relaunch"
        # a process that attaches to the job is recorded with its own start time
        c.report_state(jid, {"state": "running", "pid": p.pid})
        assert abs(c.job(jid)["pid_started"] - born) < 1 and c._alive(c.job(jid)) is True
        c.progress(jid, {"step": 2, "pid": p2.pid})                      # another process took over
        assert abs(c.job(jid)["pid_started"] - psutil.Process(p2.pid).create_time()) < 1
        # a job from before the upgrade has no start time: judged by pid alone, as before, until its next report
        c.db.update("jobs", "id", jid, {"pid_started": None})
        assert c._alive(c.job(jid)) is True
        c.progress(jid, {"step": 3, "pid": p2.pid})
        assert c.job(jid)["pid_started"] is not None
        # a relaunch by the coordinator records the new process
        c.db.update("jobs", "id", jid, {"resume_cmd": "sleep 30", "pid_started": None, "cwd": TMP})
        ok, _msg = c.launch_mac_job(c.job(jid))
        kid = c.children[c.job(jid)["pid"]]
        _kids.append(kid)
        assert ok and abs(c.job(jid)["pid_started"] - psutil.Process(kid.pid).create_time()) < 1
        assert "pid_started" not in snap_text(c)
    finally:
        _reap_kids()


def test_guard_force_stops_a_job_that_ignores_the_save_request():
    import psutil
    import signal
    p, (kid,) = _child(FAMILY)                      # leader of its own group, with a child in that group
    kid = int(kid)
    kid_born = psutil.Process(kid).create_time()

    def kid_alive():
        try:
            k = psutil.Process(kid)
            return abs(k.create_time() - kid_born) < 1 and k.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False
    try:
        c, jid, lid = _unresponsive_job(p.pid, swap=5200)       # baseline 5000: a swap-growth trip
        f = _forced(c)
        assert len(f) == 1 and f[0].startswith("Guard force-stopped 'deaf' (no response to the save request)"), \
            "no force-stop after the grace period: %s" % f
        assert "SIGTERM" in f[0] and "force-stopped" in c.guard["last_action"]
        assert p.wait(timeout=5) == -signal.SIGTERM
        # this pid is what mlp.py reported about itself, so it alone is signalled, never its
        # group (the group is signalled only when the coordinator started it: see the group tests)
        time.sleep(0.3)
        assert kid_alive(), "the process group of a pid the coordinator did not start was signalled"
        assert c.guard["swap_baseline_mb"] == 5000, "swap growth accepted before the job was seen gone"
        c.guard_tick(sample(swap=5200))                          # now it is gone: the existing rules apply
        j = c.job(jid)
        assert j["state"] == "needs_relaunch" and j["exited"] and j["reason"] == "guard", (j["state"], j["exited"], j["reason"])
        assert _lease_status(c, lid) == "released"
        assert c.guard["swap_baseline_mb"] == 5200 and c._guard_target is None and not c._stops
        c.guard_tick(sample(swap=5200))
        assert c.guard["status"] != "tripped" and len(_forced(c)) == 1
    finally:
        if kid_alive():
            os.kill(kid, signal.SIGKILL)            # verified above: still the process this test started
        _reap_kids()


def test_sigkill_follows_60_s_after_an_ignored_sigterm():
    import signal
    p, _ = _child(STUBBORN)
    try:
        c, jid, lid = _unresponsive_job(p.pid, label="stubborn")
        assert len(_forced(c)) == 1 and "SIGTERM" in _forced(c)[0], _forced(c)
        time.sleep(0.3)
        assert p.poll() is None                                  # it ignores SIGTERM
        f = c._stops.get(jid)
        assert f and f["stage"] == "term" and f["pid"] == p.pid and set(c._stops) == {jid}
        f["at"] -= core_mod.GUARD_TERM_GRACE_S - 30              # 30 s after the SIGTERM
        c.guard_tick(sample(avail=5))
        time.sleep(0.2)
        assert p.poll() is None and len(_forced(c)) == 1, "SIGKILL before the 60 s were over"
        assert c._guard_target and c._guard_target[0] == jid, "the guard went on to another job while force-stopping"
        f["at"] -= 31                                            # 61 s after the SIGTERM
        c.guard_tick(sample())                                   # even on a sample that is fine again
        assert p.wait(timeout=5) == -signal.SIGKILL
        f = _forced(c)
        assert len(f) == 2 and "SIGKILL" in f[1] and f[1].startswith("Guard force-stopped 'stubborn' (no response to the save request)"), f
        c.guard_tick(sample(avail=5))
        j = c.job(jid)
        assert j["state"] == "needs_relaunch" and j["exited"] and not c._stops, (j["state"], c._stops)
        assert _lease_status(c, lid) == "released" and len(_forced(c)) == 2
    finally:
        _reap_kids()


def test_force_stop_never_signals_the_wrong_process():
    import psutil
    import signal
    term, kill = int(signal.SIGTERM), int(signal.SIGKILL)
    kid, _ = _child(new_session=False)              # in our own process group, not its leader
    lead, _ = _child()                              # leader of a group of its own
    stale = lambda c, jid: c.db.update("jobs", "id", jid, {"pid_started": 1.0})       # noqa: the pid was reused
    legacy = lambda c, jid: c.db.update("jobs", "id", jid, {"pid_started": None})     # noqa: from before the upgrade
    try:
        assert os.getpgid(kid.pid) == os.getpgrp() and os.getpgid(lead.pid) == lead.pid
        with _FakeSignals() as sig:
            # ourselves, our parent, the leader of our own group, pid 1: never
            for pid in sorted({os.getpid(), os.getppid(), os.getpgrp(), 1}):
                if not psutil.pid_exists(pid):
                    continue
                c, jid, _l = _unresponsive_job(pid)
                assert not sig.calls and not _forced(c), "pid %d would have been signalled: %s" % (pid, sig.calls)
                assert c._guard_target is None, "the guard waits on for a job it may not stop"
                assert c.db.q("SELECT id FROM events WHERE msg LIKE '%not force-stopped%'"), "nothing logged for pid %d" % pid
            # mlp.py's own pid that leads a group: that process alone (never the group of a
            # process the coordinator did not start)
            c, jid, _l = _unresponsive_job(lead.pid)
            assert sig.calls == [("kill", lead.pid, term)], sig.calls
            # (a Resume pressed while the guard is still tripped does not cancel the stop, so the trip is over
            # here before the user resumes)
            for _ in range(4):
                c.guard_tick(sample())
            c.request_resume(jid)                                # the user wants it running after all
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", lead.pid, term)] and not c._stops, "SIGKILL for a job that was resumed: %s" % sig.calls
            del sig.calls[:]
            # not a group leader: only that process, for SIGTERM and for SIGKILL
            c, jid, _l = _unresponsive_job(kid.pid)
            assert sig.calls == [("kill", kid.pid, term)], sig.calls
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", kid.pid, term), ("kill", kid.pid, kill)], sig.calls
            del sig.calls[:]
            # the pid went to another process after the job was asked: nothing is sent
            c, jid, _l = _unresponsive_job(lead.pid, tamper=stale)
            assert not sig.calls and not _forced(c), sig.calls
            # ...or between SIGTERM and SIGKILL
            c, jid, _l = _unresponsive_job(lead.pid)
            assert len(sig.calls) == 1
            stale(c, jid)
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert len(sig.calls) == 1, "SIGKILL for a pid that is no longer the job: %s" % sig.calls
            del sig.calls[:]
            # a job without a stored start time (from before the upgrade) is never signalled
            c, jid, _l = _unresponsive_job(lead.pid, tamper=legacy)
            assert not sig.calls and not _forced(c), sig.calls
            assert c.db.q("SELECT id FROM events WHERE msg LIKE '%can''t force-stop%'"), "nothing logged for a job that cannot be verified"
        assert kid.poll() is None and lead.poll() is None
    finally:
        _reap_kids()


def test_force_stop_waits_start_again_after_a_wake():
    """The waits are wall-clock times: an hour of sleep must not count as the job's time to react."""
    p, _ = _child(STUBBORN)
    try:
        with _FakeSignals() as sig:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "slept", "pid": p.pid, "self_pid": True})["job_id"]
            c.progress(jid, {"step": 1})
            _trip(c, avail=5)
            assert c._guard_target and c._guard_target[0] == jid
            c._guard_target = (jid, time.time() - 3600)          # asked, then the Mac slept for an hour
            c.on_wake("test")
            c.guard_tick(sample(avail=5))
            assert not sig.calls, "SIGTERM right after a wake: the job had no time to save"
            c._guard_target = (jid, time.time() - 50)            # 50 s awake without an answer
            c.guard_tick(sample(avail=5))
            assert len(sig.calls) == 1
            _term_ago(c, jid, 3600)                              # SIGTERM sent, then another hour of sleep
            c.on_wake("test")
            c.guard_tick(sample(avail=5))
            assert len(sig.calls) == 1, "SIGKILL right after a wake"
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert len(sig.calls) == 2
    finally:
        _reap_kids()


def _mlp_train(d, label, env, extra=()):
    cmd = [PY, os.path.join(CLIENT, "mlp_selftest.py"), "train", "--dir", d, "--steps", "1000000", "--sleep", "0.01",
           "--label", label] + list(extra)
    p = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                         start_new_session=True)
    _kids.append(p)
    return p


def _ckpt_steps(d):
    return sorted(int(f[5:-3]) for f in os.listdir(d) if f.startswith("ckpt-") and f.endswith(".pt")) if os.path.isdir(d) else []


def _until(pred, what, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("timeout waiting for " + what)


def test_mlp_sigterm_saves_and_exits_cleanly():
    import signal
    try:
        # no coordinator at all (offline): SIGTERM -> checkpoint at the next step, exit code 0
        d = os.path.join(TMP, "term-offline")
        p = _mlp_train(d, "term-offline", dict(os.environ, MLP_URL=U, MLP_OFFLINE="1", MLP_CKPT_SECONDS="600"))
        _until(lambda: os.path.exists(os.path.join(d, "mlp_job.json")), "the job to start")
        time.sleep(0.5)
        p.send_signal(signal.SIGTERM)
        _out, err = p.communicate(timeout=20)
        assert p.returncode == 0, "SIGTERM did not end in a clean exit (code %s): %s" % (p.returncode, err[-300:])
        last = [l for l in err.splitlines() if "exiting: SIGTERM" in l and "(step " in l]
        assert last, err[-300:]
        at = int(last[-1].rsplit("(step ", 1)[1].rstrip(")"))
        assert at > 0 and _ckpt_steps(d)[-1] == at, "not saved at the step it stopped at: %s vs %s" % (_ckpt_steps(d), at)
        # with a coordinator: saved, shown as needing a relaunch (what a killed job is today), not started again
        sid = api("POST", "/sessions", {"name": "term"})["session_id"]
        env = dict(os.environ, MLP_URL=instance(), MLP_CKPT_SECONDS="600", MLP_POLL_SECONDS="1")
        find = lambda label: next((j for j in api("GET", "/jobs") if j["label"] == label and (j["step"] or 0) > 20), None)  # noqa
        d = os.path.join(TMP, "term-running")
        marker = os.path.join(TMP, "term-relaunched")
        p = _mlp_train(d, "term-running", env, ["--session-id", sid, "--resume-cmd", "touch %s" % marker])
        jid = _until(lambda: find("term-running"), "term-running to report")["id"]
        p.send_signal(signal.SIGTERM)
        _out, err = p.communicate(timeout=20)
        j = api("GET", "/jobs/" + jid)
        assert p.returncode == 0 and _ckpt_steps(d), (p.returncode, err[-300:])
        assert j["state"] == "needs_relaunch" and j["exited"] and _ckpt_steps(d)[-1] >= j["step"], (j["state"], j["step"], _ckpt_steps(d))
        time.sleep(1.5)
        assert not os.path.exists(marker) and api("GET", "/jobs/" + jid)["state"] == "needs_relaunch", "the job was started again"
        # asked to pause by the coordinator, then terminated while it waits: stays paused (same reason), process gone
        d = os.path.join(TMP, "term-paused")
        p = _mlp_train(d, "term-paused", env, ["--session-id", sid])
        jid2 = _until(lambda: find("term-paused"), "term-paused to report")["id"]
        api("POST", "/jobs/%s/pause" % jid2, {"reason": "user"})
        _until(lambda: api("GET", "/jobs/" + jid2)["state"] == "paused", "pause")
        p.send_signal(signal.SIGTERM)
        _out, err = p.communicate(timeout=20)
        j = api("GET", "/jobs/" + jid2)
        assert p.returncode == 0 and (j["state"], j["reason"], bool(j["exited"])) == ("paused", "user", True), (p.returncode, j["state"], j["reason"], j["exited"])
        for x in (jid, jid2):
            api("POST", "/jobs/%s/cancel" % x)
        api("DELETE", "/sessions/" + sid)
        # a process that never reaches its next step: a second SIGTERM ends it the usual way
        code = ("import sys, time; sys.path.insert(0, %r); import mlp; mlp.init(label='stuck', checkpoint_dir=%r, offline=True); "
                "print('ready', flush=True); time.sleep(300)" % (CLIENT, os.path.join(TMP, "term-stuck")))
        p, _w = _child(code, env=dict(os.environ, MLP_URL=U, MLP_OFFLINE="1"))
        p.send_signal(signal.SIGTERM)
        time.sleep(0.6)
        assert p.poll() is None, "the first SIGTERM is meant to wait for the next step"
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=5) == -signal.SIGTERM
    finally:
        _reap_kids()


def test_force_stopped_mlp_job_saves_before_it_exits():
    """Guard and mlp.py together, with a real signal: a training job that cannot hear the save request
    (here: it runs offline) is force-stopped, and its SIGTERM handler saves the step it stopped at."""
    try:
        d = os.path.join(TMP, "force-mlp")
        p = _mlp_train(d, "force-mlp", dict(os.environ, MLP_URL=U, MLP_OFFLINE="1", MLP_CKPT_SECONDS="600"))
        _until(lambda: os.path.exists(os.path.join(d, "mlp_job.json")), "the job to start")
        c, jid, lid = _unresponsive_job(p.pid, label="force-mlp")
        assert len(_forced(c)) == 1, _forced(c)
        _out, err = p.communicate(timeout=20)
        last = [l for l in err.splitlines() if "exiting: SIGTERM" in l and "(step " in l]
        assert p.returncode == 0 and last, (p.returncode, err[-300:])
        assert _ckpt_steps(d)[-1] == int(last[-1].rsplit("(step ", 1)[1].rstrip(")")), (_ckpt_steps(d), last[-1])
        c.guard_tick(sample(avail=5))
        assert c.job(jid)["state"] == "needs_relaunch" and _lease_status(c, lid) == "released" and len(_forced(c)) == 1
    finally:
        _reap_kids()


def test_mlp_sigterm_handler_is_not_inherited_by_forked_children():
    """A process forked after mlp.init() (a DataLoader worker, multiprocessing with the fork start
    method) must still die on its first SIGTERM: the handler belongs to the training process only."""
    import psutil
    import signal
    code = ("import os, sys, time; sys.path.insert(0, %r); import mlp; "
            "mlp.init(label='forker', checkpoint_dir=%r, offline=True); r, w = os.pipe(); k = os.fork(); "
            # (Python drops a signal that arrives while the child is still starting: wait until it runs)
            "k or (os.write(w, b'1'), time.sleep(300)); os.read(r, 1); print('ready %%d' %% k, flush=True); time.sleep(300)"
            % (CLIENT, os.path.join(TMP, "term-fork")))
    p, (kid,) = _child(code, env=dict(os.environ, MLP_URL=U, MLP_OFFLINE="1"))
    kid = int(kid)
    born = psutil.Process(kid).create_time()

    def kid_alive():
        try:
            k = psutil.Process(kid)
            return abs(k.create_time() - born) < 1 and k.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False
    try:
        assert kid_alive() and psutil.Process(kid).ppid() == p.pid       # the process this test started
        os.kill(kid, signal.SIGTERM)
        t0 = time.time()
        while kid_alive() and time.time() - t0 < 5:
            time.sleep(0.05)
        assert not kid_alive(), "a forked child ignores its first SIGTERM (it inherited the handler)"
        assert p.poll() is None, "the training process itself was stopped"
    finally:
        if kid_alive():
            os.kill(kid, signal.SIGKILL)            # verified: still the process this test started
        _reap_kids()


def test_mlp_sigterm_handler_is_only_installed_where_it_is_safe():
    import importlib.util
    import signal
    old_env, os.environ["MLP_URL"] = os.environ.get("MLP_URL"), U       # never the default (live) address
    spec = importlib.util.spec_from_file_location("mlp_under_test", os.path.join(CLIENT, "mlp.py"))
    mlp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mlp)
    before = signal.getsignal(signal.SIGTERM)
    made = []

    def make(name):
        ctl = mlp.Controller(label=name, checkpoint_dir=os.path.join(TMP, "handler-" + name), offline=True, url=U)
        made.append(ctl)
        return ctl
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        ctl = make("main")
        ours = signal.getsignal(signal.SIGTERM)
        assert callable(ours), "no SIGTERM handler installed in the main thread"
        ctl2 = make("again")                # init() called again in the same process (a notebook cell run twice)
        assert signal.getsignal(signal.SIGTERM) == ctl2._on_sigterm, "SIGTERM still goes to the previous Controller"
        ctl2.finish()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
        ctl = make("main2")
        ctl.finish()
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, "finish() left the handler installed"
        mine = lambda *a: None  # noqa
        signal.signal(signal.SIGTERM, mine)
        make("custom")
        assert signal.getsignal(signal.SIGTERM) is mine, "somebody else's SIGTERM handler was replaced"
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        err = []
        t = threading.Thread(target=lambda: err.append(None) if make("thread") else None)
        t.start()
        t.join(10)
        assert err == [None] and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, "handler installed from a thread"
    finally:
        for ctl in made:
            ctl._stop.set()
        signal.signal(signal.SIGTERM, before)
        if old_env is None:
            os.environ.pop("MLP_URL", None)
        else:
            os.environ["MLP_URL"] = old_env


def test_lease_of_a_live_job_survives_missed_heartbeats():
    c = mk()
    c.guard_tick(sample())
    c.last_wake_at = 0
    sid = c.register_session({"name": "s"})["session_id"]
    old = time.time() - 1000
    p, _ = _child()
    p2, _ = _child()

    def leased(label, **job):
        jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": label}, **job))["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
        assert _lease_status(c, lid) == "granted"
        return jid, lid
    try:
        j_alive, l_alive = leased("process alive", pid=p.pid)            # e.g. paused in memory: no reports
        j_recent, l_recent = leased("reports")                           # no pid, but it reports progress
        j_dead, l_dead = leased("process gone", pid=999999)
        j_unver, l_unver = leased("pid without start time", pid=p2.pid)
        j_exit, l_exit = leased("exited", pid=p2.pid)
        l_nojob = c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
        for jid in (j_alive, j_dead, j_unver, j_exit):
            c.db.update("jobs", "id", jid, {"last_progress_at": old})
        c.db.update("jobs", "id", j_unver, {"pid_started": None})
        c.db.update("jobs", "id", j_exit, {"exited": 1})
        c.progress(j_recent, {"step": 5})
        c.db.update("sessions", "id", sid, {"last_heartbeat": old})
        c.last_wake_at = time.time()                # wake grace: nothing is released yet
        c.reap()
        assert _lease_status(c, l_nojob) == "granted"
        c.last_wake_at = 0
        c.reap()
        got = {n: _lease_status(c, l) for n, l in (("alive", l_alive), ("recent", l_recent), ("dead", l_dead),
                                                   ("unverified", l_unver), ("exited", l_exit), ("nojob", l_nojob))}
        assert got == {"alive": "granted", "recent": "granted", "dead": "released", "unverified": "released",
                       "exited": "released", "nojob": "released"}, got
        assert c.session(sid)["status"] == "stale"
        n = len(c.db.q("SELECT id FROM events"))
        c.reap()
        c.reap()
        assert len(c.db.q("SELECT id FROM events")) == n, "the reaper repeats its event while a job keeps a lease"
        # once the job is no longer alive, the 2-minute heartbeat rule applies to its lease too
        c.db.update("jobs", "id", j_recent, {"last_progress_at": time.time() - 121})
        c.reap()
        assert _lease_status(c, l_recent) == "released" and _lease_status(c, l_alive) == "granted"
        p.kill()
        p.wait(timeout=5)
        c.reap()
        assert _lease_status(c, l_alive) == "released"
    finally:
        _reap_kids()


def test_housekeeping_retention():
    c = mk()
    t, day = time.time(), 86400.0
    assert (core_mod.OUTBOX_KEEP_DAYS, core_mod.LEASE_KEEP_DAYS, core_mod.FLAG_KEEP_DAYS, core_mod.HOUSEKEEPING_EVERY_S) == (14, 30, 90, 3600)
    ob = lambda name, created, delivered: c.db.insert("outbox", {"session_id": name, "kind": "note", "payload": {}, "created_at": created, "delivered_at": delivered})  # noqa
    ob("old-delivered", t - 20 * day, t - 15 * day)
    ob("new-delivered", t - 20 * day, t - 13 * day)
    ob("old-undelivered", t - 100 * day, None)
    for lid, status, created, released in (("l_old_rel", "released", t - 40 * day, t - 31 * day),
                                           ("l_new_rel", "released", t - 40 * day, t - 29 * day),
                                           ("l_old_ref", "refused", t - 31 * day, None),
                                           ("l_new_ref", "refused", t - 29 * day, None),
                                           ("l_old_granted", "granted", t - 100 * day, None),
                                           ("l_old_queued", "queued", t - 100 * day, None)):
        c.db.insert("leases", {"id": lid, "session_id": "s", "backend": "colab", "status": status, "created_at": created,
                               "released_at": released})
    for key, created, resolved in (("f_old", t - 100 * day, t - 91 * day), ("f_new", t - 100 * day, t - 89 * day),
                                   ("f_open", t - 200 * day, None)):
        c.db.insert("flags", {"rule": "x", "key": key, "msg": key, "created_at": created, "resolved_at": resolved})
    c.db.insert("events", {"msg": "ancient event", "created_at": t - 400 * day})
    c.db.insert("metrics", {"run": "r", "name": "loss", "step": 1, "value": 1.0, "created_at": t - 400 * day})
    c._flag_last.update({"expired": t - 2 * 3600, "cooling": t - 10})
    c.housekeeping()
    names = lambda sql: sorted(r["k"] for r in c.db.q(sql))  # noqa
    assert names("SELECT session_id AS k FROM outbox") == ["new-delivered", "old-undelivered"]
    assert names("SELECT id AS k FROM leases") == ["l_new_ref", "l_new_rel", "l_old_granted", "l_old_queued"]
    assert names("SELECT key AS k FROM flags") == ["f_new", "f_open"]
    assert c.db.q("SELECT id FROM events WHERE msg='ancient event'") and c.db.q("SELECT id FROM metrics WHERE run='r'"), \
        "events and metrics are kept for good"
    assert "expired" not in c._flag_last and "cooling" in c._flag_last
    # at most once an hour
    ob("old-delivered-2", t - 20 * day, t - 15 * day)
    c.housekeeping()
    assert "old-delivered-2" in names("SELECT session_id AS k FROM outbox"), "housekeeping ran twice within the hour"
    c._housekept_at -= core_mod.HOUSEKEEPING_EVERY_S + 1
    c.housekeeping()
    assert "old-delivered-2" not in names("SELECT session_id AS k FROM outbox")
    # run at startup and from the slow loop
    import inspect
    a = app_mod()
    assert "housekeeping" in inspect.getsource(a.startup) and "housekeeping" in inspect.getsource(a.loop_slow)


def test_e2e_local_guard_checks_follow_the_two_sample_rule():
    import contextlib
    import importlib.util
    import io
    path = os.path.join(INSTALL, "tests", "e2e_local.py")
    old_env, os.environ["MLP_URL"] = os.environ.get("MLP_URL"), U       # it refuses :7777; nothing is requested here
    spec = importlib.util.spec_from_file_location("e2e_local_under_test", path)
    m = importlib.util.module_from_spec(spec)
    paths = list(sys.path)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            spec.loader.exec_module(m)
            m.core_checks()
    finally:
        sys.path[:] = paths
        shutil.rmtree(getattr(m, "TMP", ""), ignore_errors=True)
        if old_env is None:
            os.environ.pop("MLP_URL", None)
        else:
            os.environ["MLP_URL"] = old_env
    bad = ["%s %s" % (n, d) for n, ok, d in m.results if not ok]
    assert len(m.results) >= 3 and not bad, "; ".join(bad)[:400]


# ---------------------------------------------------------------------------- force-stop only the job
DEAF_KID = ("import subprocess, sys, time; k = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(300)'], stdout=subprocess.PIPE); "
            "k.stdout.readline(); print('ready %d' % k.pid, flush=True); time.sleep(300)")


def _cant(c):
    return [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE msg LIKE '%can''t force-stop%' ORDER BY id")]


def _told(c):
    return [o["payload"] for o in c.db.q("SELECT payload FROM outbox WHERE kind='command' ORDER BY id")
            if o["payload"].get("kind") == "stop_job"]


def _watch(pid):
    """-> alive(): is the process this test started under `pid` still running (same creation time)?"""
    import psutil
    born = psutil.Process(pid).create_time()

    def alive():
        try:
            k = psutil.Process(pid)
            return k.create_time() == born and k.status() != psutil.STATUS_ZOMBIE
        except psutil.Error:
            return False
    return alive


def test_a_pid_registered_by_hand_is_cooperative_only():
    kid, _ = _child(new_session=False)              # in our own process group
    lead, _ = _child()                              # leader of a group of its own
    by_session = lambda c, jid: c.progress(jid, {"step": 2, "pid": lead.pid})                      # noqa: a report without the marker
    by_state = lambda c, jid: c.report_state(jid, {"state": "pausing", "pid": lead.pid})          # noqa
    try:
        with _FakeSignals() as sig:
            for pid, own, tamper in ((lead.pid, False, None), (kid.pid, False, None), (lead.pid, False, by_session),
                                     (lead.pid, True, by_session), (lead.pid, True, by_state)):
                c, jid, lid = _unresponsive_job(pid, own=own, tamper=tamper)
                for _ in range(4):                                  # minutes pass, sample after sample
                    if jid in c._stops:
                        c._stops[jid]["asked_at"] -= 100
                    c.guard_tick(sample(avail=5))
                assert not sig.calls, "a process that is neither the coordinator's nor mlp.py's own would be signalled: %s" % sig.calls
                said, told = _cant(c), _told(c)
                assert len(said) == 1, "said %d times: %s" % (len(said), said)
                assert said[0] == ("Guard can't force-stop 'deaf': its process wasn't started by the coordinator or by "
                                   "mlp.py; ask its session to stop it"), said[0]
                assert len(told) == 1 and told[0]["job_id"] == jid and told[0]["reason"] == "guard", told
                assert not _forced(c) and c._guard_target is None, "the guard waits on for a job it may not stop"
                j = c.job(jid)
                assert j["state"] == "pausing" and j["exit_after_save"] and _lease_status(c, lid) == "granted"
                assert c.heartbeat(j["session_id"], {})["commands"][-1]["kind"] == "stop_job"
        assert kid.poll() is None and lead.poll() is None
    finally:
        _reap_kids()


def test_mlp_own_pid_is_signalled_alone_never_its_group():
    import signal
    term, kill = int(signal.SIGTERM), int(signal.SIGKILL)
    lead, (kid,) = _child(FAMILY)                   # leads a group that holds another process
    kid_alive = _watch(int(kid))
    marker_later = lambda c, jid: c.progress(jid, {"step": 2, "pid": lead.pid, "self_pid": True})      # noqa
    try:
        with _FakeSignals() as sig:
            c, jid, _l = _unresponsive_job(lead.pid)                 # "self_pid": true when the job was registered
            assert sig.calls == [("kill", lead.pid, term)], sig.calls
            assert c.job(jid)["pid_self"] and "pid_self" not in snap_text(c)
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", lead.pid, term), ("kill", lead.pid, kill)], sig.calls
            del sig.calls[:]
            # the marker may also arrive with a later report (it then gets its own full grace period)
            c, jid, _l = _unresponsive_job(lead.pid, own=False, tamper=marker_later)
            assert sig.calls == [("kill", lead.pid, term)], sig.calls
            del sig.calls[:]
            # only the JSON value true counts, only for Mac jobs, and never from the relay
            for body in ({"self_pid": "yes"}, {"self_pid": 1}):
                c = mk()
                jid = c.create_job(dict({"backend": "mac", "label": "x", "pid": lead.pid}, **body))["job_id"]
                assert not c.job(jid)["pid_self"] and c._authority(c.job(jid))[0] is None, body
            c = mk()
            jid = c.create_job({"backend": "colab", "label": "x", "pid": lead.pid, "self_pid": True})["job_id"]
            assert c._authority(c.job(jid))[0] is None
            jid = c.create_job({"backend": "mac", "label": "y"})["job_id"]
            c.progress(jid, {"step": 1, "pid": lead.pid, "self_pid": True}, via_relay=True)
            assert not c.job(jid)["pid"] and c._authority(c.job(jid))[0] is None, "a relay item supplied a signal target"
        assert lead.poll() is None and kid_alive()
    finally:
        if kid_alive():
            os.kill(int(kid), signal.SIGKILL)       # verified by _watch: still the process this test started
        _reap_kids()


def test_stop_request_is_bound_to_one_process_and_one_generation():
    import psutil
    import signal
    term = int(signal.SIGTERM)
    a, _ = _child(STUBBORN)
    b, _ = _child(STUBBORN)
    attach_b = lambda c, jid: c.progress(jid, {"step": 3, "pid": b.pid, "self_pid": True})         # noqa
    try:
        with _FakeSignals() as sig:
            # another process attaches 40 s after the first was asked: it does not inherit that deadline
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "handoff", "pid": a.pid, "self_pid": True})["job_id"]
            c.progress(jid, {"step": 1})
            _trip(c, avail=5)
            r1 = dict(c._stops[jid])
            assert (r1["kind"], r1["pid"], r1["started"], r1["gen"]) == ("pid", a.pid, psutil.Process(a.pid).create_time(), 1)
            assert c.job(jid)["stop_gen"] == 1
            _grace_over(c, jid, 40)
            attach_b(c, jid)
            c.guard_tick(sample(avail=5))
            _grace_over(c, jid, c._stops[jid]["asked_at"] and (time.time() - c._stops[jid]["asked_at"] + 10))   # 10 s later
            c.guard_tick(sample(avail=5))
            r2 = c._stops[jid]
            assert not sig.calls, "the replacement got SIGTERM on its predecessor's deadline: %s" % sig.calls
            assert (r2["pid"], r2["gen"], r2["stage"]) == (b.pid, 2, "asked") and c.job(jid)["stop_gen"] == 2, r2
            _grace_over(c, jid)                                      # its own 45 s are over
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", b.pid, term)], sig.calls
            # ...and a process that attaches after the SIGTERM does not get the SIGKILL meant for the first
            del sig.calls[:]
            c, jid, _l = _unresponsive_job(a.pid)
            assert sig.calls == [("kill", a.pid, term)]
            attach_b(c, jid)
            _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", a.pid, term)] and c._stops[jid]["stage"] == "asked", (sig.calls, c._stops)
            del sig.calls[:]
            # the creation time must match exactly: half a second off is another process
            off = lambda c, jid: c.db.update("jobs", "id", jid, {"pid_started": c.job(jid)["pid_started"] + 0.5})   # noqa
            c, jid, _l = _unresponsive_job(a.pid, tamper=off)
            assert not sig.calls and not _forced(c), "signalled although the creation time is 0.5 s off: %s" % sig.calls
            assert core_mod.PID_START_TOLERANCE_S <= 0.001
            # a request that was superseded (Resume, then asked again in a later trip) keeps nothing of the old one
            c, jid, _l = _unresponsive_job(a.pid)
            assert len(sig.calls) == 1 and c._stops[jid]["gen"] == 1
            for _ in range(4):                  # (the trip is over before the Resume)
                c.guard_tick(sample())
            c.request_resume(jid)
            c.guard_tick(sample(avail=5))
            assert jid not in c._stops and not c.job(jid)["exit_after_save"]
            c.report_state(jid, {"state": "running", "pid": a.pid, "self_pid": True})
            for _ in range(4):
                c.guard_tick(sample())
            _trip(c, avail=5)
            assert c._stops[jid]["gen"] == 2 and c._stops[jid]["stage"] == "asked"
            for _ in range(3):
                c.guard_tick(sample(avail=5))
            assert len(sig.calls) == 1, "a new request was enforced on the old one's deadline: %s" % sig.calls
            del sig.calls[:]
            # no longer asked to save and stop: nothing is sent
            unask = lambda c, jid: c.db.update("jobs", "id", jid, {"exit_after_save": 0})       # noqa
            c, jid, _l = _unresponsive_job(a.pid, tamper=unask)
            assert not sig.calls and jid not in c._stops
        assert a.poll() is None and b.poll() is None
    finally:
        _reap_kids()


def test_a_trip_that_ends_before_sigterm_revokes_the_request():
    p, _ = _child(STUBBORN)
    try:
        with _FakeSignals() as sig:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            run = c.create_job({"session_id": sid, "backend": "mac", "label": "was-running", "pid": p.pid, "self_pid": True})["job_id"]
            c.progress(run, {"step": 1})
            _trip(c, avail=5)
            assert c.job(run)["exit_after_save"] and c.job(run)["state"] == "pausing"
            for _ in range(4):                                       # memory recovers 8 s later
                c.guard_tick(sample())
            j = c.job(run)
            assert c.guard["status"] != "tripped" and not c._stops and c._guard_target is None
            assert not j["exit_after_save"] and j["desired"] == "running" and j["state"] == "resuming", \
                "the stop request was dropped but the job is still told to stop: %s" % ({k: j[k] for k in ("state", "desired", "exit_after_save")},)
            assert [e for e in c.db.q("SELECT msg FROM events WHERE msg LIKE 'Guard no longer needs%'")], "the withdrawal was not logged"
            c.progress(run, {"step": 2})
            assert c.job(run)["state"] == "running"
            time.sleep(0.01)
            # a job the user had paused keeps the user's pause, only the "exit" part goes
            held = c.create_job({"session_id": sid, "backend": "mac", "label": "user-paused", "pid": p.pid, "self_pid": True})["job_id"]
            c.progress(held, {"step": 1})
            c.request_pause(held, "user")
            c.report_state(held, {"state": "paused", "reason": "user"})
            _trip(c, avail=5)
            assert c._guard_target[0] == held and c.job(held)["exit_after_save"]
            for _ in range(4):
                c.guard_tick(sample())
            j = c.job(held)
            assert (j["state"], j["desired"], j["reason"], bool(j["exit_after_save"])) == ("paused", "paused", "user", False), j
            # nothing is enforced later on the withdrawn requests
            _trip(c, avail=5)
            for jid in list(c._stops):
                assert c._stops[jid]["gen"] == 2
            c.guard_tick(sample(avail=5))
            assert not sig.calls and not _forced(c), sig.calls
    finally:
        _reap_kids()


def test_a_force_stop_under_way_is_kept_through_a_new_trip():
    import signal
    term, kill = int(signal.SIGTERM), int(signal.SIGKILL)
    a, _ = _child(STUBBORN)
    b, _ = _child(STUBBORN)
    try:
        with _FakeSignals() as sig:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            old = c.create_job({"session_id": sid, "backend": "mac", "label": "older", "pid": a.pid, "self_pid": True})["job_id"]
            c.db.update("jobs", "id", old, {"created_at": time.time() - 100})
            new = c.create_job({"session_id": sid, "backend": "mac", "label": "newer", "pid": b.pid, "self_pid": True})["job_id"]
            for jid in (old, new):
                c.progress(jid, {"step": 1})
            _trip(c, avail=5)
            _grace_over(c, new)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", b.pid, term)]
            for _ in range(4):                                       # the trip ends 30 s after the SIGTERM...
                c.guard_tick(sample())
            assert c.guard["status"] != "tripped" and c._stops[new]["stage"] == "term"
            _term_ago(c, new, 30)
            _trip(c, avail=5)                                        # ...and a new one starts
            c.guard_tick(sample(avail=5))
            assert set(c._stops) == {new} and c._stops[new]["stage"] == "term" and c._stops[new]["gen"] == 1, c._stops
            assert c.job(old)["state"] == "running", "another job was asked while the first is still being force-stopped"
            _term_ago(c, new, 31)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", b.pid, term), ("kill", b.pid, kill)], "the SIGKILL deadline was lost: %s" % sig.calls
            # records are per job: one more request does not touch this one
            c._stop_open(c.job(old))
            assert set(c._stops) == {old, new} and c._stops[new]["stage"] == "kill"
    finally:
        _reap_kids()


def test_inspection_errors_mean_unknown_not_dead():
    import psutil
    p, _ = _child(STUBBORN)
    real = psutil.Process

    class Denied(object):
        def __init__(self, pid=None):
            if pid == p.pid:
                raise psutil.AccessDenied(pid)
            self._p = real(pid)

        def __getattr__(self, name):
            return getattr(self._p, name)
    try:
        c, jid, lid = _unresponsive_job(p.pid)                      # SIGTERM sent (really: it ignores it)
        assert c._stops[jid]["stage"] == "term"
        c.db.update("sessions", "id", c.job(jid)["session_id"], {"last_heartbeat": time.time() - 1000})
        c.db.update("jobs", "id", jid, {"last_progress_at": time.time() - 1000})
        c.last_wake_at = 0
        psutil.Process = Denied
        assert core_mod.proc_state(p.pid, c.job(jid)["pid_started"]) == "unknown" and c._alive(c.job(jid)) is None
        c.guard_tick(sample(avail=5))
        c.check_jobs()
        c.reap()
        j = c.job(jid)
        assert j["state"] == "pausing" and not j["exited"], "a process that could not be inspected was taken for dead: %s" % j["state"]
        assert _lease_status(c, lid) == "granted", "its lease was released on an inspection error"
        assert jid in c._stops
        psutil.Process = real
        p.kill()
        p.wait(timeout=5)
        c.guard_tick(sample(avail=5))
        assert c.job(jid)["state"] == "needs_relaunch" and _lease_status(c, lid) == "released"
    finally:
        psutil.Process = real
        _reap_kids()


def test_a_group_the_coordinator_started_is_stopped_as_a_group_until_no_member_is_left():
    """Real signals, to processes this test started through the in-process Core."""
    import psutil
    import signal
    kid_alive = None
    try:
        c, jid, lid = _unresponsive_job(launch=DEAF_KID, label="group")
        lead, (kid,) = c.launched
        kid_alive = _watch(int(kid))
        assert os.getpgid(int(kid)) == lead.pid and lead.pid != os.getpgrp()
        f = _forced(c)
        assert len(f) == 1 and "sent SIGTERM to its process group" in f[0], f
        _until(lambda: psutil.Process(lead.pid).status() == psutil.STATUS_ZOMBIE, "the leader to exit on SIGTERM")
        assert kid_alive()                                           # the worker ignores SIGTERM
        c.check_jobs()
        c.guard_tick(sample(avail=5))
        j = c.job(jid)
        assert lead.returncode is None and jid in c.groups, "the leader was reaped while its group still has a member"
        assert j["state"] != "needs_relaunch" and not j["exited"] and _lease_status(c, lid) == "granted", \
            "the job counts as stopped (%s) although a worker still runs" % j["state"]
        assert c._stops[jid]["stage"] == "term" and c._guard_target[0] == jid, "the escalation ended with the leader"
        assert c.launch_mac_job(j)[0] is False, "a second copy was started beside the old group"
        _term_ago(c, jid, core_mod.GUARD_TERM_GRACE_S + 1)
        c.guard_tick(sample(avail=5))
        f = _forced(c)
        assert len(f) == 2 and "sent SIGKILL to its process group" in f[1], f
        _until(lambda: not kid_alive(), "the worker to die on SIGKILL")
        c.guard_tick(sample(avail=5))
        j = c.job(jid)
        assert j["state"] == "needs_relaunch" and j["exited"] and _lease_status(c, lid) == "released" and not c._stops
        assert jid not in c.groups and lead.returncode == -signal.SIGTERM and j["launch_pgid"] is None, "the emptied group was not let go"
    finally:
        if kid_alive is not None and kid_alive():
            os.kill(int(kid), signal.SIGKILL)       # verified by _watch: still the process this test started
        _reap_kids()


def test_group_authority_survives_the_worker_reporting_its_own_pid():
    import signal
    term = int(signal.SIGTERM)
    kid_alive = other = None
    try:
        with _FakeSignals() as sig:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "launched", "resume_cmd": _py(FAMILY), "cwd": TMP})["job_id"]
            lead, (kid,) = _launch(c, jid)
            kid = int(kid)
            kid_alive = _watch(kid)
            assert c._authority(c.job(jid))[:2] == ("group", lead.pid)
            c.progress(jid, {"step": 1, "pid": kid, "self_pid": True})      # mlp.py inside the group says who it is
            assert c.job(jid)["pid"] == kid and c._authority(c.job(jid))[:2] == ("group", lead.pid)
            _trip(c, avail=5)
            c.progress(jid, {"step": 2, "pid": kid, "self_pid": True})
            _grace_over(c, jid)
            c.guard_tick(sample(avail=5))
            assert sig.calls == [("killpg", lead.pid, term)], sig.calls
            # mlp.py started somewhere else takes the job over: then only that process
            other, _ = _child()
            c.progress(jid, {"step": 3, "pid": other.pid, "self_pid": True})
            assert c._authority(c.job(jid))[:2] == ("pid", other.pid)
    finally:
        if kid_alive is not None and kid_alive():
            os.kill(kid, signal.SIGKILL)            # verified by _watch: still the process this test started
        _reap_kids()


def test_signal_authority_is_never_read_from_the_database():
    """A restarted coordinator, or a test instance opened on a copy of the live database, finds pids
    and process groups in it. It may signal none of them until mlp.py has reported to it."""
    import signal
    lead, _ = _child()
    kid_alive = None
    try:
        with _FakeSignals() as sig:
            c = mk()
            sid = c.register_session({"name": "s"})["session_id"]
            own = c.create_job({"session_id": sid, "backend": "mac", "label": "own pid", "pid": lead.pid, "self_pid": True})["job_id"]
            grp = c.create_job({"session_id": sid, "backend": "mac", "label": "launched", "resume_cmd": _py(FAMILY), "cwd": TMP})["job_id"]
            c.db.update("jobs", "id", grp, {"created_at": time.time() - 100})
            first, (kid,) = _launch(c, grp)
            kid_alive = _watch(int(kid))
            assert c._authority(c.job(own))[0] == "pid" and c._authority(c.job(grp))[0] == "group"
            c.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            copy = os.path.join(TMP, "copy-of-%s" % os.path.basename(c.db.path))
            shutil.copy(c.db.path, copy)
            c2 = Core(DB(copy))
            assert c2.job(own)["pid_self"] and c2.job(grp)["launch_pgid"] == first.pid       # it is all in the rows
            assert c2._authority(c2.job(own))[0] is None and c2._authority(c2.job(grp))[0] is None
            c2.guard_tick(sample())
            for jid in (own, grp):                                   # newest first: own, then the launched one
                _trip(c2, avail=5) if c2.guard["status"] != "tripped" else c2.guard_tick(sample(avail=5))
                assert c2._guard_target and c2._guard_target[0] == jid, (jid, c2._guard_target)
                _grace_over(c2, jid)
                c2.guard_tick(sample(avail=5))
            assert not sig.calls, "signalled from database rows alone: %s" % sig.calls
            assert len(_cant(c2)) == 2 and not _forced(c2)
            # once mlp.py reports to this coordinator, its pid (and only that) can be signalled again
            c2.progress(own, {"step": 5, "pid": lead.pid, "self_pid": True})
            c2.guard_tick(sample(avail=5))
            _grace_over(c2, own)
            c2.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", lead.pid, int(signal.SIGTERM))], sig.calls
    finally:
        if kid_alive is not None and kid_alive():
            os.kill(int(kid), signal.SIGKILL)       # verified by _watch: still the process this test started
        _reap_kids()


def test_mlp_reports_its_own_pid_over_http():
    """The two halves together: the real mlp.py, a real coordinator, and what ends up on record."""
    try:
        sid = api("POST", "/sessions", {"name": "self-pid"})["session_id"]
        env = dict(os.environ, MLP_URL=instance(), MLP_CKPT_SECONDS="600", MLP_POLL_SECONDS="1")
        p = _mlp_train(os.path.join(TMP, "self-pid"), "self-pid", env, ["--session-id", sid])
        j = _until(lambda: next((j for j in api("GET", "/jobs") if j["label"] == "self-pid" and (j["step"] or 0) > 20), None),
                   "the job to report")
        import psutil
        assert j["pid"] == p.pid and j["pid_self"], "mlp.py's pid is not on record as its own: %s" % {k: j.get(k) for k in ("pid", "pid_self")}
        assert j["pid_started"] == psutil.Process(p.pid).create_time()
        by_hand = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "by-hand", "pid": p.pid})["job_id"]
        assert not api("GET", "/jobs/" + by_hand)["pid_self"]
        assert "pid_self" not in json.dumps(api("GET", "/publish/preview"))
        api("POST", "/jobs/%s/cancel" % by_hand)
        api("POST", "/jobs/%s/cancel" % j["id"])
        assert p.wait(timeout=20) == 0
        api("DELETE", "/sessions/" + sid)
    finally:
        _reap_kids()


def test_signals_are_sent_from_one_place_only():
    """Two gates: _signal_job (the guard's SIGTERM and SIGKILL) and _throttle_signal (the
    fan limit's SIGSTOP and SIGCONT, nothing else). Nothing in the coordinator kills, terminates or
    signals anything anywhere else (helpers are ended by closing their pipe)."""
    import ast
    src_dir = os.path.join(INSTALL, "coordinator")
    found = []
    for name in sorted(os.listdir(src_dir)):
        if not name.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(src_dir, name)).read())
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
                    n.func.attr in ("kill", "killpg", "send_signal", "terminate", "pthread_kill", "tgkill") and \
                    name not in ("oslayer.py", "win32.py", "ctl.py"):    # (what the gates call; ctl.py stops the coordinator itself)
                inside = [f.name for f in funcs if f.lineno <= n.lineno <= f.end_lineno]
                found.append((name, inside[-1] if inside else "<module>", n.func.attr))
    gates = ("_signal_job", "_throttle_signal")
    assert found and all(f[0] == "core.py" and f[1] in gates for f in found), "signals sent outside the gates %s: %s" % (gates, found)
    assert sorted(f[2] for f in found) == sorted(["kill", "killpg"] * len(gates)), found
    core_src = open(os.path.join(src_dir, "core.py")).read()
    assert core_src.count("self._signal_job(") == 2, "only the SIGTERM and the SIGKILL of a stop request go through the gate"
    if len(gates) == 2:
        import signal
        tree = ast.parse(core_src)
        fn = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_throttle_signal"][0]
        body = ast.get_source_segment(core_src, fn)
        assert "if sig not in (SIGSTOP, SIGCONT)" in body, "the fan limit's gate may send only SIGSTOP and SIGCONT"
        with _FakeSignals() as sig:                             # ...and it does not send anything else
            p, _ = _child()
            try:
                born = core_mod.proc_started(p.pid)
                for s in (signal.SIGTERM, signal.SIGKILL, signal.SIGINT, signal.SIGHUP, 0):
                    assert Core._throttle_signal("pid", p.pid, born, s) is False
                    assert Core._throttle_signal("group", p.pid, born, s) is False
                assert not sig.calls, sig.calls
            finally:
                _reap_kids()


# ---------------------------------------------------------------------------- relaunch
def _adopt(c):
    """Processes the in-process Core started for a relaunch are this test's to clean up."""
    for p in c.children.values():
        if p not in _kids:
            _kids.append(p)
    return len(c.children)


def _crashed_job(c, sid, label, lease=None, cwd=TMP):
    """A Mac job with a resume command whose process is gone (needs relaunch). -> (job id, lease id)"""
    # (a relaunch needs the job's launch directory on record; mlp.py sends it)
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": label, "pid": 999999, "resume_cmd": _py(PLAIN), "cwd": cwd})["job_id"]
    lid = None
    if lease:
        lid = c.request_lease(dict({"session_id": sid, "job_id": jid, "backend": "mac"}, **lease))["lease_id"]
        assert _lease_status(c, lid) == "granted"
    c.db.update("jobs", "id", jid, {"reported": 1})
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch" and (lid is None or _lease_status(c, lid) == "released")
    return jid, lid


def _waiting(c, jid):
    j = c.job(jid)
    # (the reason can say what it waits for after these words, "...: the old process is still running")
    return (j["state"], j["desired"]) == ("resuming", "running") and (j["reason"] or "").startswith("waiting for resources") \
        and bool(j["exited"])


def test_resume_after_sigterm_is_not_lost():
    import signal
    try:
        # trip_on: a Resume pressed while the guard is still tripped is kept and carried out when memory is free
        for trip_on, how in [(t, h) for t in (True, False)
                             for h in ("reports needs_relaunch", "reports paused, exited", "dies without a word")]:
            p, _ = _child(STUBBORN)
            with _FakeSignals() as sig:
                c, jid, lid = _unresponsive_job(p.pid, label="owed", job={"resume_cmd": _py(PLAIN), "cwd": TMP})
                assert sig.calls == [("kill", p.pid, int(signal.SIGTERM))]
                kept = trip_on
                for _ in range(0 if trip_on else 4):                 # the trip ends; the SIGTERM is followed up all the same
                    c.guard_tick(sample())
                c.request_resume(jid)                                # the user presses Resume after the SIGTERM
                j = c.job(jid)
                if kept:
                    assert (j["state"], j["desired"], bool(j["exit_after_save"]), bool(j["resume_owed"])) == \
                        ("pausing", "paused", True, True), (j["state"], j["desired"])
                else:
                    assert (j["state"], j["desired"], bool(j["exit_after_save"])) == ("resuming", "running", False)
                me = {"pid": p.pid, "self_pid": True}
                # mlp.py has latched the SIGTERM: at its next step it saves, says so and exits
                if how == "reports needs_relaunch":
                    c.report_state(jid, dict(me, state="needs_relaunch"))
                elif how == "reports paused, exited":
                    c.report_state(jid, dict(me, state="paused", reason="guard", exited=True))
                if how != "dies without a word":
                    # the report comes from a process that is still there: nothing is started beside it
                    c.guard_tick(sample())
                    c.schedule()
                    assert _adopt(c) == 0, "relaunched before the old process had exited (%s)" % how
                    if kept:
                        assert c.job(jid)["resume_owed"] and c.job(jid)["state"] in ("needs_relaunch", "paused"), c.job(jid)["state"]
                    else:
                        assert _waiting(c, jid), "%s: %s" % (how, {k: c.job(jid)[k] for k in ("state", "reason", "desired", "exited")})
                sig._kill(p.pid, signal.SIGKILL)                     # really, this test's own child: now it is gone
                p.wait(timeout=5)
                for _ in range(5):                                   # trip over
                    c.guard_tick(sample())
                c.check_jobs()
                c.schedule()
                j = c.job(jid)
                assert _adopt(c) == 1 and j["state"] == "resuming" and j["reason"] is None and not j["exited"], \
                    "the Resume was lost (%s, trip_on=%s): %s, %d process(es) started" % (how, trip_on, j["state"], len(c.children))
                assert j["pid"] in c.children and not j["resume_owed"] and c._authority(j)[0] == "group"
                # once: the relaunched process stopping later is an ordinary stop
                c.report_state(jid, {"state": "needs_relaunch"})
                c.schedule()
                assert c.job(jid)["state"] == "needs_relaunch" and _adopt(c) == 1, "relaunched a second time (%s)" % how
            _reap_kids()
        # a SIGTERM that did not come from the guard (plain `kill`), or no Resume after it: nothing starts by itself
        p, _ = _child(STUBBORN)
        c = mk()
        c.guard_tick(sample())
        jid = c.create_job({"backend": "mac", "label": "killed", "pid": p.pid, "self_pid": True, "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
        c.report_state(jid, {"state": "needs_relaunch", "pid": p.pid, "self_pid": True})
        c.schedule()
        assert c.job(jid)["state"] == "needs_relaunch" and _adopt(c) == 0
        with _FakeSignals():
            c, jid, lid = _unresponsive_job(p.pid, label="not resumed", job={"resume_cmd": _py(PLAIN), "cwd": TMP})
            c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True, "pid": p.pid, "self_pid": True})
            c.schedule()
            assert c.job(jid)["state"] == "paused" and _adopt(c) == 0
            # ...and a user pause after the Resume takes the owed relaunch back
            c, jid, lid = _unresponsive_job(p.pid, label="paused again", job={"resume_cmd": _py(PLAIN), "cwd": TMP})
            c.request_resume(jid)
            assert c.job(jid)["resume_owed"]
            c.request_pause(jid, "user")
            c.report_state(jid, {"state": "needs_relaunch", "pid": p.pid, "self_pid": True})
            c.schedule()
            assert c.job(jid)["state"] == "needs_relaunch" and _adopt(c) == 0
    finally:
        _reap_kids()


def test_relaunch_goes_through_admission():
    try:
        # the Mac backend is off
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid, _l = _crashed_job(c, sid, "backend-off")
        c.update_settings({"backends": {"mac": False}})
        assert c.request_resume(jid)["state"] == "resuming"
        c.schedule()
        assert _adopt(c) == 0 and _waiting(c, jid), "relaunched while the Mac backend is off: %s" % c.job(jid)["state"]
        n = len(c.db.q("SELECT id FROM events"))
        for _ in range(3):
            c.schedule()
        assert len(c.db.q("SELECT id FROM events")) == n, "the wait is logged on every tick"
        c.update_settings({"backends": {"mac": True}})
        c.schedule()
        j = c.job(jid)
        assert _adopt(c) == 1 and j["state"] == "resuming" and j["reason"] is None and not j["exited"] and not j["relaunch_wait"]
        c.progress(jid, {"step": 1})
        assert c.job(jid)["state"] == "running"
        # the guard is tripped
        jid, _l = _crashed_job(c, sid, "guard-tripped")
        _trip(c, avail=5)
        c.report_state(c._guard_target[0], {"state": "paused", "reason": "guard", "exited": True}) if c._guard_target else None
        assert c.guard["status"] == "tripped"
        c.request_resume(jid)
        c.guard_tick(sample(avail=5))
        c.schedule()
        assert _adopt(c) == 1 and _waiting(c, jid), "relaunched while the guard is tripped"
        for _ in range(4):
            c.guard_tick(sample())
        c.schedule()
        assert c.guard["status"] != "tripped" and _adopt(c) == 2 and c.job(jid)["state"] == "resuming" and not c.job(jid)["exited"]
        # the job had a lease: it gets one of the same sizes again before it starts
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        other = c.register_session({"name": "o"})["session_id"]
        size = {"cpu_cores": 2, "ram_gb": 3, "gpu": True, "vram_gb": 4, "est_minutes": 50}
        jid, lid = _crashed_job(c, sid, "leased", lease=size)
        theirs = c.request_lease({"session_id": other, "backend": "mac", "gpu": True, "cpu_cores": 1, "ram_gb": 1})   # takes the GPU
        assert theirs["status"] == "granted"
        c.request_resume(jid)
        c.schedule()
        mine = c.db.q("SELECT * FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,))
        assert _adopt(c) == 0 and _waiting(c, jid), "relaunched although the Mac GPU has gone to another session"
        assert len(mine) == 1 and mine[0]["status"] == "queued" and mine[0]["session_id"] == sid and mine[0]["id"] != lid, mine
        assert {k: mine[0][k] for k in size} == dict(size, gpu=True), mine[0]
        c.db.update("sessions", "id", sid, {"last_heartbeat": time.time() - 1000})    # its session is quiet meanwhile
        c.last_wake_at = 0
        c.reap()
        assert _lease_status(c, mine[0]["id"]) == "queued", "the lease of a waiting relaunch was reaped"
        c.release_lease(theirs["lease_id"])                         # (release schedules, and scheduling relaunches)
        j = c.job(jid)
        assert _adopt(c) == 1 and _lease_status(c, mine[0]["id"]) == "granted" and j["state"] == "resuming" and not j["exited"]
        assert len(c.db.q("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,))) == 1
        # the lease it waits for is taken away: no relaunch, and it says so
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        other = c.register_session({"name": "o"})["session_id"]
        jid, lid = _crashed_job(c, sid, "lease-removed", lease=size)
        c.request_lease({"session_id": other, "backend": "mac", "gpu": True, "cpu_cores": 1, "ram_gb": 1})
        c.request_resume(jid)
        q = c.db.one("SELECT id FROM leases WHERE job_id=? AND status='queued'", (jid,))
        assert q and _waiting(c, jid)
        c.release_lease(q["id"])
        assert c.job(jid)["state"] == "needs_relaunch" and _adopt(c) == 0
        assert c.db.q("SELECT id FROM events WHERE msg LIKE 'Could not relaunch ''lease-removed''%'")
        # the old process has not exited yet (a late 'paused, exited' report after Resume): wait for it
        p, _ = _child()
        c = mk()
        c.guard_tick(sample())
        jid = c.create_job({"backend": "mac", "label": "late report", "pid": p.pid, "self_pid": True, "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
        c.progress(jid, {"step": 1})
        c.request_pause(jid, "guard", exit_after_save=True)
        c.request_resume(jid)
        c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True, "pid": p.pid, "self_pid": True})
        c.schedule()
        assert _adopt(c) == 0 and _waiting(c, jid), "started beside a process that is still running: %s" % c.job(jid)["state"]
        assert c.job(jid)["reason"] == "waiting for resources: the old process is still running", c.job(jid)["reason"]
        p.kill()
        p.wait(timeout=5)
        c.schedule()
        assert _adopt(c) == 1 and c.job(jid)["state"] == "resuming" and not c.job(jid)["exited"]
        # pausing or cancelling a waiting relaunch takes it out of the line
        for stop, state in ((lambda c, jid: c.request_pause(jid, "user"), "paused"), (lambda c, jid: c.cancel(jid), "finished")):
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid, lid = _crashed_job(c, sid, "stopped-waiting", lease=size)
            c.update_settings({"backends": {"mac": False}})
            c.request_resume(jid)
            assert _waiting(c, jid)
            stop(c, jid)
            c.update_settings({"backends": {"mac": True}})
            c.schedule()
            assert c.job(jid)["state"] == state and not c.job(jid)["relaunch_wait"] and _adopt(c) == 0
            assert not c.db.q("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,))
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- metric cache privacy
def test_public_series_never_come_from_another_pair_with_the_same_joined_key():
    for private_first in (True, False):
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        hidden = c.create_tab({"session_id": sid, "title": "hidden", "private": True})["tab_id"]

        def private_rows():
            for i in range(5):
                c.insert_metric({"run": "a|b", "name": "c", "step": i, "value": 111000 + i, "tab_id": hidden})

        def public_rows():
            for i in range(5):
                c.insert_metric({"run": "a", "name": "b|c", "step": i, "value": i})
        (private_rows(), public_rows()) if private_first else (public_rows(), private_rows())
        c.build_state()                                 # the local cache now holds both pairs
        assert set(c._metric_cache) == {("a|b", "c"), ("a", "b|c")}, "the cache is not keyed by (run, name): %s" % list(c._metric_cache)
        snap = c.public_snapshot()
        got = list(snap["metrics"].values())
        assert len(got) == 1 and (got[0]["run"], got[0]["name"]) == ("a", "b|c"), got
        assert got[0]["points"] == [[float(i), float(i)] for i in range(5)] and got[0]["best"] == 4 and got[0]["last"] == 4, got[0]
        assert "1110" not in json.dumps(snap), "a private series was published through the other pair's cache entry"


def test_public_series_are_built_in_one_read_transaction_from_eligible_rows():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "soon private"})["tab_id"]
    for i in range(5):
        c.insert_metric({"run": "r1", "name": "acc", "step": i, "value": i, "tab_id": tid})
        c.insert_metric({"run": "r2", "name": "acc", "step": i, "value": i})
    state = c.build_state()
    seen, orig = [], c._series

    def series(db, run, name, where=""):
        if not seen:                                    # the tab is made private while the snapshot is being built
            c.db.update("tabs", "id", tid, {"private": 1})
            c.db.insert("metrics", {"run": "r1", "name": "acc", "step": 9, "value": 999, "tab_id": tid, "private": 1,
                                    "created_at": time.time()})
        seen.append((run, name, where, db.conn.in_transaction))
        return orig(db, run, name, where)
    c._series = series
    m = c.public_snapshot(state)["metrics"]
    c._series = orig
    assert {s[:2] for s in seen} == {("r1", "acc"), ("r2", "acc")}, "a public series was copied from the local cache: %s" % seen
    assert all(core_mod.PUBLIC_ROW in s[2] and s[3] for s in seen), "not built from eligible rows in one read transaction: %s" % seen
    # one consistent view: what was eligible when the snapshot began, nothing half-way
    assert m["r1|acc"]["points"] == [[float(i), float(i)] for i in range(5)], m["r1|acc"]["points"]
    assert not c.rdb.conn.in_transaction
    assert "r1|acc" not in c.public_snapshot()["metrics"]           # the next snapshot sees the tab as private
    assert set(c.build_state()["metrics"]) == {"r1|acc", "r2|acc"}   # the local state keeps its "<run>|<name>" keys


# ---------------------------------------------------------------------------- write paths keep privacy
def test_private_capacity_report_stays_private():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu": "PRIV-GPU-T4", "private": True,
                    "vram_total_gb": 16, "vram_used_gb": 15.5})
    c.heartbeat(sid, {"capacity": [{"backend": "colab", "gpu": "PRIV-GPU-A100", "private": True}]})
    snap = c.public_snapshot()
    assert snap["cloud"]["kaggle"] is None and snap["cloud"]["colab"] is None, snap["cloud"]
    f = c.db.one("SELECT * FROM flags WHERE rule='vram'")
    assert f and f["private"], "the VRAM flag of a private capacity report is public"
    s = json.dumps(snap)
    assert "PRIV-GPU" not in s and "VRAM" not in s, "private capacity leaked"
    assert c.build_state()["cloud"]["kaggle"]["gpu"] == "PRIV-GPU-T4"         # still there locally
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu": "PUBLIC-GPU"})    # a later public report replaces it
    assert c.public_snapshot()["cloud"]["kaggle"]["gpu"] == "PUBLIC-GPU"


def test_events_keep_their_privacy_and_job():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    pub = c.create_job({"session_id": sid, "backend": "colab", "label": "public-cloud"})["job_id"]
    priv = c.create_job({"session_id": sid, "backend": "mac", "label": "pj", "private": True})["job_id"]
    c.apply_relay_item(pub, {"kind": "event", "msg": "RELAY-PRIVATE-TEXT", "private": True})
    c.apply_relay_item(pub, {"kind": "event", "msg": "RELAY-PUBLIC-TEXT"})
    c.add_event({"session_id": sid, "msg": "LOCAL-EVENT-ABOUT-PRIVATE-JOB", "job_id": priv})
    c.add_event({"session_id": sid, "msg": "LOCAL-EVENT-ABOUT-PUBLIC-JOB", "job_id": pub})
    rows = {e["msg"]: e for e in c.db.q("SELECT * FROM events")}
    assert rows["RELAY-PRIVATE-TEXT"]["private"], "a relay event marked private lost its flag"
    assert rows["LOCAL-EVENT-ABOUT-PRIVATE-JOB"]["job_id"] == priv, "POST /events dropped the job_id"
    assert rows["LOCAL-EVENT-ABOUT-PUBLIC-JOB"]["job_id"] == pub
    s = snap_text(c)
    assert "RELAY-PRIVATE-TEXT" not in s and "LOCAL-EVENT-ABOUT-PRIVATE-JOB" not in s
    assert "RELAY-PUBLIC-TEXT" in s and "LOCAL-EVENT-ABOUT-PUBLIC-JOB" in s


def test_inline_progress_metrics_keep_the_record_privacy():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    mac = c.create_job({"session_id": sid, "backend": "mac", "label": "INLINE-RUN-MAC"})["job_id"]
    cloud = c.create_job({"session_id": sid, "backend": "kaggle", "label": "INLINE-RUN-CLOUD"})["job_id"]
    c.progress(mac, {"step": 1, "private": True, "metrics": {"secret_acc": 0.5}})
    c.apply_relay_item(cloud, {"step": 1, "private": True, "metrics": {"secret_acc": 0.5}})
    c.progress(mac, {"step": 2, "run": "INLINE-PUBLIC", "metrics": {"acc": 0.6}})
    rows = c.db.q("SELECT run, name, private FROM metrics ORDER BY id")
    assert [bool(r["private"]) for r in rows] == [True, True, False], rows
    m = c.public_snapshot()["metrics"]
    assert list(m) == ["INLINE-PUBLIC|acc"], "inline metrics of a private progress record were published: %s" % list(m)


def test_anomaly_inputs_use_current_owner_visibility():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "private tab", "private": True})["tab_id"]
    old = lambda run, name, step, value: c.db.insert("metrics", {     # noqa: as stored before owners were checked: private=0
        "run": run, "name": name, "step": step, "value": value, "tab_id": tid, "session_id": sid, "private": 0,
        "source": "claude", "created_at": time.time()})
    for i in range(12):
        old("r", "loss", i, 7.777)
    c.insert_metric({"run": "r", "name": "loss", "step": 100, "value": 100.0})        # a public point of the same series
    flags = c.db.q("SELECT * FROM flags")
    assert not [f for f in flags if not f["private"]], "a public flag was computed from owner-private samples: %s" % [f["msg"] for f in flags]
    assert "7.777" not in snap_text(c)
    for i in range(12):                                                                 # public samples do raise a public flag
        c.insert_metric({"run": "r", "name": "loss", "step": 200 + i, "value": 2.0})
    c.insert_metric({"run": "r", "name": "loss", "step": 300, "value": 50.0})
    spike = [f for f in c.db.q("SELECT * FROM flags WHERE rule='loss_spike'") if not f["private"]]
    assert len(spike) == 1 and "median 2" in spike[0]["msg"], [f["msg"] for f in c.db.q("SELECT * FROM flags")]
    # stalled: the public rows improve; an old owner-private row with a better early value must not say otherwise
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "private tab", "private": True})["tab_id"]
    c.insert_metric({"run": "s", "name": "loss", "step": 0, "value": 5.0})
    old("s", "loss", 50, 0.01)
    c.insert_metric({"run": "s", "name": "loss", "step": 600, "value": 1.0})
    c.periodic_checks()
    stalled = c.db.q("SELECT * FROM flags WHERE rule='stalled'")
    assert not [f for f in stalled if not f["private"]], "a public 'stalled' flag was derived from a private sample: %s" % [f["msg"] for f in stalled]
    # ...and public rows that do stall are still flagged, publicly
    c.insert_metric({"run": "p", "name": "loss", "step": 0, "value": 1.0})
    c.insert_metric({"run": "p", "name": "loss", "step": 600, "value": 2.0})
    c.periodic_checks()
    assert [f for f in c.db.q("SELECT * FROM flags WHERE rule='stalled'") if not f["private"] and "'p'" in f["msg"]]


def test_public_queue_is_built_from_publishable_inputs():
    c = mk()
    c.guard_tick(sample())
    hidden = c.register_session({"name": "hidden", "private": True, "priority": 1})["session_id"]
    pub = c.register_session({"name": "pub"})["session_id"]
    c.set_capacity({"session_id": hidden, "backend": "kaggle", "weekly_quota_left_h": 0.25})
    mine = c.request_lease({"session_id": pub, "backend": "kaggle", "gpu": True, "est_minutes": 60})
    assert mine["status"] == "queued" and "0.2 h left" in mine["reason"]          # locally the exact reason stays
    q = c.public_snapshot()["queue"]
    assert [x["id"] for x in q] == [mine["lease_id"]]
    assert q[0]["reason"] == "waiting for Kaggle quota", "the public reason quotes private capacity: %r" % q[0]["reason"]
    assert "0.2" not in json.dumps(q["reason"] if isinstance(q, dict) else [x["reason"] for x in q])
    # with a public capacity report the reason is published as it is
    c.set_capacity({"session_id": pub, "backend": "kaggle", "weekly_quota_left_h": 0.5})
    c.schedule()
    assert "0.5 h left" in c.public_snapshot()["queue"][0]["reason"]
    # positions count publishable leases only
    first = c.request_lease({"session_id": hidden, "backend": "kaggle", "gpu": True, "est_minutes": 60})   # priority 1: goes first
    local = {x["id"]: x["position"] for x in c.build_state()["queue"]}
    assert (local[first["lease_id"]], local[mine["lease_id"]]) == (1, 2)
    q = c.public_snapshot()["queue"]
    assert [(x["id"], x["position"]) for x in q] == [(mine["lease_id"], 1)], "the public position counts a hidden lease: %s" % q
    # activity counts: a public line never counts private leases
    c = mk()
    c.guard_tick(sample())
    c.last_wake_at = 0
    sid = c.register_session({"name": "quiet"})["session_id"]
    c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1, "private": True})
    c.db.update("sessions", "id", sid, {"last_heartbeat": time.time() - 1000})
    c.reap()
    assert len(c.db.q("SELECT id FROM leases WHERE status='released'")) == 2
    lines = [e["msg"] for e in c.public_snapshot()["events"] if "missed heartbeats" in e["msg"]]
    assert len(lines) == 1 and "released 1 lease(s)" in lines[0], "the public line counts a private lease: %s" % lines


def test_legacy_events_of_sessions_with_private_items_are_withheld():
    path = os.path.join(TMP, "old34.db")
    conn = _old_db(path)
    t = time.time()
    for sid in ("s_mixed", "s_tab", "s_open"):
        conn.execute("INSERT INTO sessions (id, name, status, created_at, last_heartbeat, private) VALUES (?,?,'active',?,?,0)", (sid, sid, t, t))
    conn.execute("INSERT INTO jobs (id, session_id, backend, label, state, private, created_at, updated_at) "
                 "VALUES ('j_priv','s_mixed','kaggle','pj','running',1,?,?)", (t, t))
    conn.execute("INSERT INTO tabs (id, session_id, title, private, created_at) VALUES ('t_priv','s_tab','x',1,?)", (t,))
    for sid, msg in (("s_mixed", "OLD-RELAY-TEXT-OF-A-PRIVATE-JOB"), ("s_tab", "OLD-TEXT-FROM-A-SESSION-WITH-A-PRIVATE-TAB"),
                     ("s_open", "OLD-TEXT-FROM-AN-OPEN-SESSION")):
        conn.execute("INSERT INTO events (session_id, msg, private, created_at) VALUES (?, ?, 0, ?)", (sid, msg, t))
    conn.commit()
    conn.close()
    c = Core(DB(path))                      # the upgrade
    c.event("NEW-SESSION-LEVEL-TEXT", session_id="s_mixed")
    c.event("NEW-TEXT-ABOUT-THE-PRIVATE-JOB", session_id="s_mixed", job_id="j_priv")
    s = snap_text(c)
    assert "OLD-RELAY-TEXT-OF-A-PRIVATE-JOB" not in s and "OLD-TEXT-FROM-A-SESSION-WITH-A-PRIVATE-TAB" not in s, \
        "an old event whose job cannot be established was published"
    assert "OLD-TEXT-FROM-AN-OPEN-SESSION" in s and "NEW-SESSION-LEVEL-TEXT" in s and "NEW-TEXT-ABOUT-THE-PRIVATE-JOB" not in s
    c2 = Core(DB(path))                     # the next start does not move the line
    c2.event("LATER-SESSION-LEVEL-TEXT", session_id="s_mixed")
    assert "LATER-SESSION-LEVEL-TEXT" in snap_text(c2) and "OLD-RELAY-TEXT" not in snap_text(c2)
    # a database that never held such rows is not affected
    c = mk()
    sid = c.register_session({"name": "FRESH-SESSION"})["session_id"]
    c.create_tab({"session_id": sid, "title": "x", "private": True})
    assert "FRESH-SESSION" in json.dumps(c.public_snapshot()["events"])


# ---------------------------------------------------------------------------- Kaggle launch generation
class _Kaggle(object):
    """Stands in for subprocess.run while kaggle_push runs: records the kaggle commands, runs nothing,
    and lets a test do something in the middle of the pull."""

    def __init__(self, during_pull=None, rc=0):
        self.calls, self.during_pull, self.rc = [], during_pull, rc

    def __call__(self, cmd, *a, **kw):
        self.calls.append(cmd[2])                       # "pull" / "push"
        if cmd[2] == "pull" and self.during_pull:
            self.during_pull()
        return subprocess.CompletedProcess(cmd, self.rc, "", "")

    def __enter__(self):
        self.old = (core_mod.subprocess.run, core_mod.ALLOW_KAGGLE)
        core_mod.subprocess.run, core_mod.ALLOW_KAGGLE = self, True
        return self

    def __exit__(self, *a):
        core_mod.subprocess.run, core_mod.ALLOW_KAGGLE = self.old


def test_push_is_bound_to_the_resume_that_asked_for_it():
    assert os.path.realpath(core_mod.RUN_DIR).startswith(os.path.realpath(TMP))
    # each Resume that queues a push counts the job's launch generation up, durably
    c = mk()
    jid = _released_kaggle(c)
    assert not c.job(jid)["launch_gen"]
    c.request_resume(jid)
    assert c.job(jid)["launch_gen"] == 1 and jid in c.pending_kaggle
    c.request_resume(jid)                               # pressed twice: still the same launch
    assert c.job(jid)["launch_gen"] == 1
    c.request_pause(jid, "user")
    c.request_resume(jid)
    assert c.db.one("SELECT launch_gen, dispatched_gen FROM jobs WHERE id=?", (jid,)) == {"launch_gen": 2, "dispatched_gen": 0}
    # cancelled / paused / paused and resumed again while the notebook is being pulled: this push does not happen
    for what, during in (("cancel", lambda c, jid: c.cancel(jid)),
                         ("pause", lambda c, jid: c.request_pause(jid, "user")),
                         ("a newer Resume", lambda c, jid: (c.request_pause(jid, "user"), c.request_resume(jid)))):
        c = mk()
        jid = _released_kaggle(c)
        c.request_resume(jid)
        with _Kaggle(during_pull=lambda: during(c, jid)) as k:
            res = c.kaggle_push(jid)
        assert k.calls == ["pull"], "%s during the pull did not stop the push: %s" % (what, k.calls)
        assert res[0] is None, "a push that was called off must not count as failed or done: %r" % (res,)
        assert not c.job(jid)["dispatched_gen"]
    assert c.job(jid)["launch_gen"] == 2 and jid in c.pending_kaggle, "the newer Resume was lost"
    with _Kaggle() as k:                                # ...and the newer one is pushed, once
        assert c.kaggle_push(jid)[0] is True and k.calls == ["pull", "push"]
    assert c.job(jid)["dispatched_gen"] == 2
    # a restart after the push went out does not push again; one before it does
    c2 = Core(c.db)
    c2.on_startup()
    assert jid not in c2.pending_kaggle, "a restart pushes a notebook again that has already been pushed"
    c = mk()
    jid = _released_kaggle(c)
    c.request_resume(jid)
    with _Kaggle(rc=1) as k:                            # the push fails: nothing was dispatched
        assert c.kaggle_push(jid)[0] is False and k.calls == ["pull"]
    c2 = Core(c.db)
    c2.on_startup()
    assert jid in c2.pending_kaggle


def test_a_newer_resume_is_not_swallowed_by_the_push_under_way():
    a = app_mod()
    c = a.core
    old = c.kaggle_push
    pushed = []

    def slow(jid, *args):
        j = c.job(jid)
        pushed.append(j["launch_gen"])
        time.sleep(0.3)
        return (None, "called off") if len(pushed) == 1 else (True, "ok")

    async def main():
        a.kaggle_dispatch()
        await asyncio.sleep(0.05)
        c.request_pause(jid, "user")                    # while the first push runs...
        c.request_resume(jid)                           # ...the user resumes again: generation 2 is queued
        a.kaggle_dispatch()                             # the slow loop comes round
        await asyncio.sleep(0.1)
        still = jid in c.pending_kaggle
        await asyncio.sleep(0.4)
        a.kaggle_dispatch()                             # first push done: now the second
        await asyncio.sleep(0.5)
        return still
    jid = _released_kaggle(c)
    c.request_resume(jid)
    c.kaggle_push = slow
    try:
        still = _run(main())
    finally:
        c.kaggle_push = old
        c.pending_kaggle.discard(jid)
    assert still, "the queued generation was taken by the dispatcher while the first push still ran"
    assert pushed == [1, 2], pushed
    assert c.job(jid)["state"] == "resuming", "a push that was called off was treated as a failure: %s" % c.job(jid)["state"]
    c.cancel(jid)


def test_explicit_path_that_is_missing_is_never_read_as_a_slug():
    kt = core_mod.Core.kaggle_target
    folder = os.path.join(TMP, "kaggle-35")
    os.makedirs(folder, exist_ok=True)
    assert kt("kaggle kernels push -p %s" % folder) == ("folder", folder)
    assert kt("someuser/my-notebook") == ("slug", "someuser/my-notebook")
    for cmd in ("kaggle kernels push -p someuser/my-notebook", "kaggle kernels push --path someuser/my-notebook",
                "kaggle kernels push --path=someuser/my-notebook", "kaggle kernels push -p /no/such/folder"):
        kind, why = kt(cmd)
        assert kind is None and "does not exist" in why, "%r -> %r" % (cmd, (kind, why))
    c = mk()
    jid = _released_kaggle(c, "kaggle kernels push -p someuser/my-notebook")
    c.request_resume(jid)
    with _Kaggle() as k:
        ok, msg = c.kaggle_push(jid)
    assert ok is False and not k.calls, "a missing -p folder was pulled as a notebook slug: %s" % k.calls


def test_a_running_report_does_not_reopen_a_finished_job():
    import psutil
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    # a cloud job: a 'running' report still in the relay's buffer arrives after the job was cancelled
    for backend in ("kaggle", "colab"):
        jid = c.create_job({"session_id": sid, "backend": backend, "label": "late-" + backend, "resume_cmd": "u/n"})["job_id"]
        c.progress(jid, {"step": 1}, via_relay=True)
        c.cancel(jid)
        c.report_state(jid, {"state": "finished", "end_reason": "cancelled"})
        c.apply_relay_item(jid, {"step": 2, "state": "running"})
        c.apply_relay_item(jid, {"step": 3})
        c.report_state(jid, {"state": "running"})               # not from a session by hand either
        j = c.job(jid)
        assert j["state"] == "finished" and j["cancel_requested"] and j["end_reason"] == "cancelled", \
            "a late report reopened the finished %s job: %s" % (backend, {k: j[k] for k in ("state", "cancel_requested")})
    # a Mac job: the process that finished cannot reopen it with a late report...
    p, _ = _child()
    p2, _ = _child()
    try:
        me = {"pid": p.pid, "self_pid": True}
        jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": "mac-late"}, **me))["job_id"]
        c.progress(jid, dict(me, step=1))
        c.cancel(jid)
        c.report_state(jid, dict(me, state="finished", end_reason="cancelled"))
        c.report_state(jid, dict(me, state="running"))
        j = c.job(jid)
        assert j["state"] == "finished" and j["cancel_requested"], "the process that had finished reopened its job"
        # ...but the same job started again (another process attaches by the job file) runs, as before
        c.report_state(jid, {"state": "running", "pid": p2.pid, "self_pid": True})
        j = c.job(jid)
        assert j["state"] == "running" and not j["cancel_requested"] and j["pid"] == p2.pid
        assert j["pid_started"] == psutil.Process(p2.pid).create_time()
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- leases
def test_no_lease_for_a_finished_job_or_another_backend():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    done = c.create_job({"session_id": sid, "backend": "mac", "label": "done"})["job_id"]
    c.report_state(done, {"state": "finished"})
    e = raises(400, c.request_lease, {"session_id": sid, "job_id": done, "backend": "mac", "gpu": True, "cpu_cores": 1, "ram_gb": 1})
    assert "finished" in e.msg
    cloud = c.create_job({"session_id": sid, "backend": "colab", "label": "cloud"})["job_id"]
    e = raises(400, c.request_lease, {"session_id": sid, "job_id": cloud, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    assert "colab" in e.msg
    raises(400, c.request_lease, {"session_id": sid, "job_id": cloud, "cpu_cores": 1, "ram_gb": 1})      # backend defaults to mac
    assert not c.db.q("SELECT id FROM leases"), "a rejected request left a lease row behind"
    assert c.request_lease({"session_id": sid, "job_id": cloud, "backend": "colab", "gpu": True})["status"] == "granted"


def test_orphan_leases_are_released_at_startup():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    mine = c.request_lease({"session_id": sid, "backend": "mac", "gpu": True, "cpu_cores": 1, "ram_gb": 1})["lease_id"]
    t = time.time()
    for lid, owner, status in (("l_nosession", None, "granted"), ("l_empty", "", "granted"), ("l_gone", "s_deleted", "queued")):
        c.db.insert("leases", {"id": lid, "session_id": owner, "backend": "colab", "gpu": True, "status": status, "created_at": t,
                               "granted_at": t})
    c.last_wake_at = 0
    c.reap()
    assert _lease_status(c, "l_nosession") == "granted"         # the reaper goes by sessions: it never sees these
    c2 = Core(c.db)
    c2.on_startup()
    got = {l: _lease_status(c2, l) for l in ("l_nosession", "l_empty", "l_gone", mine)}
    assert got == {"l_nosession": "released", "l_empty": "released", "l_gone": "released", mine: "granted"}, got
    assert c2.db.q("SELECT id FROM events WHERE msg LIKE 'Released 3 lease(s)%'") and "belonged to no session" not in snap_text(c2)


def test_ending_a_session_keeps_the_lease_of_a_job_that_is_alive():
    c = mk()
    c.guard_tick(sample())
    c.last_wake_at = 0
    sid = c.register_session({"name": "s"})["session_id"]
    p, _ = _child()
    try:
        def leased(label, **job):
            jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": label}, **job))["job_id"]
            lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
            return jid, lid
        j_proc, l_proc = leased("process alive", pid=p.pid)
        j_rep, l_rep = leased("reports")
        j_dead, l_dead = leased("process gone", pid=999999)
        l_free = c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
        c.db.x("UPDATE jobs SET last_progress_at=?", (time.time() - 1000,))
        c.progress(j_rep, {"step": 1})
        c.end_session(sid)
        got = {n: _lease_status(c, l) for n, l in (("proc", l_proc), ("reports", l_rep), ("dead", l_dead), ("free", l_free))}
        assert got == {"proc": "granted", "reports": "granted", "dead": "released", "free": "released"}, \
            "ending the session: %s" % got
        assert c.session(sid)["status"] == "ended"
        said = [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE msg LIKE 'Session ''s'' finished%'")]
        assert said == ["Session 's' finished; 2 lease(s) stay with jobs that are still running"], said
        c.reap()
        assert _lease_status(c, l_proc) == "granted" and _lease_status(c, l_rep) == "granted"
        # ...until the job exits or goes quiet
        c.db.update("jobs", "id", j_rep, {"last_progress_at": time.time() - 121})
        c.reap()
        assert _lease_status(c, l_rep) == "released" and _lease_status(c, l_proc) == "granted"
        p.kill()
        p.wait(timeout=5)
        c.reap()
        assert _lease_status(c, l_proc) == "released", "the lease outlived the job of an ended session"
        raises(409, c.request_lease, {"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
        # the line about leases that stay may be published: it does not count private ones
        s2 = c.register_session({"name": "s2"})["session_id"]
        for private in (False, True):
            jid = c.create_job({"session_id": s2, "backend": "mac", "label": "j"})["job_id"]
            c.request_lease({"session_id": s2, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1, "private": private})
            c.progress(jid, {"step": 1})
        c.end_session(s2)
        assert len(c.db.q("SELECT id FROM leases WHERE session_id=? AND status='granted'", (s2,))) == 2
        said = [e["msg"] for e in c.public_snapshot()["events"] if e["msg"].startswith("Session 's2' finished")]
        assert said == ["Session 's2' finished; 1 lease(s) stay with jobs that are still running"], said
    finally:
        _reap_kids()


def test_cloud_gpu_slots_and_kaggle_reservations():
    gpu = lambda c, sid, backend, **kw: c.request_lease(dict({"session_id": sid, "backend": backend, "gpu": True}, **kw))  # noqa
    for backend in ("colab", "kaggle"):
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        # nothing reported: unknown, no limit (as before)
        assert gpu(c, sid, backend)["status"] == "granted" and gpu(c, sid, backend)["status"] == "granted"
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        c.set_capacity({"session_id": sid, "backend": backend, "gpu": "T4", "gpu_count": 1})
        assert gpu(c, sid, backend)["status"] == "granted"
        second = gpu(c, sid, backend)
        assert second["status"] == "queued" and "GPUs are leased" in second["reason"], \
            "two %s GPU leases against one reported GPU: %s" % (backend, second)
        assert c.request_lease({"session_id": sid, "backend": backend})["status"] == "queued"     # behind it in line (no overtaking)
        # a reported 0 is not "unknown": there is no GPU
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        c.set_capacity({"session_id": sid, "backend": backend, "gpu_count": 0})
        none = gpu(c, sid, backend)
        assert none["status"] == "queued" and "no" in none["reason"].lower(), "a GPU lease although 0 GPUs are reported: %s" % none
    # Kaggle quota: what granted leases still expect to use is not there for the next one
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    c.set_capacity({"session_id": sid, "backend": "kaggle", "weekly_quota_left_h": 1.5})
    a = gpu(c, sid, "kaggle", est_minutes=60)
    b = gpu(c, sid, "kaggle", est_minutes=60)
    assert a["status"] == "granted"
    assert b["status"] == "queued" and "quota" in b["reason"], "1.5 h of quota was promised twice: %s" % b
    c.release_lease(b["lease_id"])
    assert gpu(c, sid, "kaggle", est_minutes=30)["status"] == "granted"         # 1.5 - 1.0 leaves room for half an hour
    # a quota reported after a lease was granted already has that lease's use so far taken off
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    c.set_capacity({"session_id": sid, "backend": "kaggle", "weekly_quota_left_h": 2.0})
    a = gpu(c, sid, "kaggle", est_minutes=60)
    c.db.update("leases", "id", a["lease_id"], {"granted_at": time.time() - 1800})      # running for half an hour
    c.set_capacity({"session_id": sid, "backend": "kaggle", "weekly_quota_left_h": 1.5})
    assert gpu(c, sid, "kaggle", est_minutes=60)["status"] == "granted"         # 1.5 - 0.5 still to come = 1.0


# ---------------------------------------------------------------------------- publishing
def _snapshots(r):
    return [x for x in r.sent if "snapshot" in (x["payload"] or {})]


def test_publishes_are_serialized_from_build_to_send():
    a = app_mod()
    c = a.core
    r = _Relay(a, delays=(0.5, 0))                      # the first publish is slow on the wire
    old_publish = dict(c.publish)
    tid = c.create_tab({"title": "TAB-DELETED-BEFORE-THE-SECOND-PUBLISH"})["tab_id"]

    async def main():
        t1 = asyncio.ensure_future(a.publish_now(manual=True))
        await r.on_the_wire(1)                          # the first one is built and on its way
        a.db.x("DELETE FROM tabs WHERE id=?", (tid,))   # the tab is deleted...
        c.changed()
        t2 = asyncio.ensure_future(a.publish_now(manual=False))   # ...and the next publish (auto, or the button again) starts
        return await t1, await t2
    try:
        one, two = _run(main())
        sent = _snapshots(r)
        assert one["ok"] and two["ok"] and len(sent) == 2, (one, two, len(sent))
        last = max(sent, key=lambda x: x["t1"])
        assert "TAB-DELETED" not in json.dumps(last["payload"]), "the older snapshot reached the site last: the deleted tab is back"
        assert sent[1]["t0"] >= sent[0]["t1"], "two snapshots were on the wire at the same time"
        revs = [x["payload"]["rev"] for x in sorted(sent, key=lambda x: x["t1"])]
        assert revs[0] < revs[1], "revisions do not follow the order of arrival: %s" % revs
    finally:
        a.db.x("DELETE FROM tabs WHERE id=?", (tid,))
        c.publish.clear()
        c.publish.update(old_publish)
        r.close()


def test_every_snapshot_carries_a_growing_revision():
    import io
    import urllib.error
    a = app_mod()
    c = a.core
    r = _Relay(a)
    old_publish = dict(c.publish)
    try:
        revs = []
        for _ in range(3):
            res = _run(a.publish_now(manual=True))
            assert res["ok"], res
            p = _snapshots(r)[-1]["payload"]
            assert isinstance(p.get("rev"), int) and p["rev"] == p["snapshot"]["rev"] == res["rev"], "no revision sent: %s" % sorted(p)
            revs.append(p["rev"])
        assert revs[0] < revs[1] < revs[2], revs
        assert a.db.kv_get("publish_rev") == revs[2], "the revision is not stored: a restart would start again"
        a.db.kv_set("publish_rev", revs[2] + 10 ** 9)           # e.g. the clock was set back: still never lower
        assert _run(a.publish_now(manual=True))["rev"] == revs[2] + 10 ** 9 + 1
        # the revision is not part of what auto-publish compares
        s1, s2 = c.public_snapshot(), c.public_snapshot()
        s1["rev"], s2["rev"] = 1, 2
        assert a.snapshot_hash(s1) == a.snapshot_hash(s2)
        # control pushes are not snapshots: no revision
        jid = c.create_job({"backend": "colab", "label": "rev-ctl"})["job_id"]
        _run(a.relay_push())
        ctl = [x["payload"] for x in r.sent if "control" in (x["payload"] or {})]
        assert ctl and all("rev" not in x and "snapshot" not in x for x in ctl)
        c.cancel(jid)
        # the site already holds a higher revision (this database came from a backup): adopt it, try once more
        calls = []

        def stale_once(method, url, payload=None, token=None, timeout=20):
            calls.append(payload.get("rev"))
            if len(calls) == 1:
                raise urllib.error.HTTPError(url, 409, "Conflict", {}, io.BytesIO(json.dumps(
                    {"error": "stale snapshot", "rev": payload["rev"] + 5000}).encode()))
            return {}
        a.http_json = stale_once
        res = _run(a.publish_now(manual=True))
        assert res["ok"] and len(calls) == 2 and calls[1] == calls[0] + 5001 == res["rev"], (res, calls)
        assert a.db.kv_get("publish_rev") == calls[1]
        # ...but only once: a second refusal is a failed publish, said as such
        del calls[:]

        def always_stale(method, url, payload=None, token=None, timeout=20):
            calls.append(payload.get("rev"))
            raise urllib.error.HTTPError(url, 409, "Conflict", {}, io.BytesIO(b'{"error": "stale snapshot", "rev": 7}'))
        a.http_json = always_stale
        res = _run(a.publish_now(manual=True))
        assert res["ok"] is False and res["status"] == 502 and len(calls) == 2, (res, calls)
    finally:
        c.publish.clear()
        c.publish.update(old_publish)
        r.close()


# ---------------------------------------------------------------------------- smaller cases
def test_malformed_capacity_is_logged_by_field_names_only():
    import logging
    seen = []

    class Grab(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    h = Grab()
    logging.getLogger("mlp").addHandler(h)
    try:
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        c.heartbeat(sid, {"capacity": [{"backend": "aws", "api_token": "CAPSECRETVALUE1", "gpu": "CAPSECRETVALUE2"},
                                       "CAPSECRETVALUE3", {"backend": "kaggle", "vram_total_gb": {"CAPSECRETVALUE4": 1},
                                                           "vram_used_gb": 1}]})
    finally:
        logging.getLogger("mlp").removeHandler(h)
    text = "\n".join(seen)
    assert len(seen) >= 2 and "api_token" in text and "backend" in text, "the skipped entries are not logged by field name: %r" % text
    assert "CAPSECRETVALUE" not in text, "a malformed capacity entry was logged with its values: %r" % text


def test_scrubber_paths_digits_and_names():
    import getpass
    c = mk()
    # a quoted path is one unit, also when its last component has spaces
    for q in ('"', "'"):
        out = _scrubbed(c, "wrote %s/Users/x/My Project/final cut.mov%s and went on" % (q, q))
        for bad in ("cut", "mov", "final", "Project", "/Users"):
            assert bad not in out, "the end of a quoted path with spaces is published: %r" % out
        assert out == "wrote %s[path]%s and went on" % (q, q), out
    out = _scrubbed(c, 'copied "/Volumes/Bob\'s Drive/final cut.mov" over')
    assert out == 'copied "[path]" over', "the other quote character ends a quoted path early: %r" % out
    out = _scrubbed(c, "open /Volumes/My\\ Disk/final\\ cut.mov now")
    assert "cut" not in out and out.endswith(" now"), "a path with escaped spaces is published: %r" % out
    for keep in ('he said "loss/val went down" today', "it's a/b, isn't it"):
        assert _scrubbed(c, keep) == keep, "over-scrubbed: %r -> %r" % (keep, _scrubbed(c, keep))
    # digits only, 32 or more: a key or an id, not a number anyone publishes
    out = _scrubbed(c, "key 12345678901234567890123456789012 end")
    assert out == "key [secret] end", "a 32-digit run is published: %r" % out
    assert _scrubbed(c, "step 1234567890123456789012345678901 ok") == "step 1234567890123456789012345678901 ok"   # 31 digits
    # the account name is redacted even when it is short, as a whole word only
    old_user, old_host, old_run, old_mac = getpass.getuser, socket.gethostname, core_mod.subprocess.run, core_mod.oslayer.MACOS
    names = {"ComputerName": "Old Mac Name", "LocalHostName": "old-mac-name"}

    def scutil(cmd, *a, **kw):
        return subprocess.CompletedProcess(cmd, 0, names.get(cmd[-1], "") + "\n", "")
    try:
        getpass.getuser = lambda: "al"
        socket.gethostname = lambda: "old-host.local"
        core_mod.subprocess.run = scutil
        core_mod.oslayer.MACOS = True           # (its two names come from scutil, answered above)
        out = _scrubbed(c, "run by al on Old Mac Name (old-host), also algebra and AL's notes")
        assert out == "run by [user] on [host] ([host]), also algebra and [user]'s notes", "short account name: %r" % out
        # the Computer Name and the host name are read again for every publish (the Mac was renamed)
        names.update(ComputerName="Renamed Studio", LocalHostName="renamed-studio")
        socket.gethostname = lambda: "new-host.local"
        out = _scrubbed(c, "now on Renamed Studio alias new-host")
        assert out == "now on [host] alias [host]", "names are cached across a rename: %r" % out
    finally:
        getpass.getuser, socket.gethostname, core_mod.subprocess.run = old_user, old_host, old_run
        core_mod.oslayer.MACOS = old_mac
        core_mod.machine_names(refresh=True) if "refresh" in core_mod.machine_names.__code__.co_varnames else None


def test_test_instance_sh_does_not_print_a_command_line():
    """test_instance.sh never prints a command line (it can hold secrets)."""
    sh = os.path.join(INSTALL, "tests", "test_instance.sh")
    port = free_port()
    code = ("import http.server, sys; http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), "
            "http.server.BaseHTTPRequestHandler).serve_forever()")
    dummy = subprocess.Popen([PY, "-c", code, str(port), "--token=CMDLINESECRET38"], cwd=TMP,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            s = socket.socket()
            up = s.connect_ex(("127.0.0.1", port)) == 0
            s.close()
            if up:
                break
            time.sleep(0.1)
        assert up and dummy.poll() is None, "dummy listener did not start"
        for args in ([], ["stop"]):
            r = subprocess.run(["/bin/bash", sh] + args, env=dict(os.environ, MLP_TEST_PORT=str(port)), capture_output=True,
                               text=True, timeout=30)
            out = r.stdout + r.stderr
            assert r.returncode != 0 and "port conflict" in out and str(dummy.pid) in out, (r.returncode, out)
            assert "CMDLINESECRET38" not in out and "http.server" not in out, "the listener's command line is printed: %r" % out
            assert dummy.poll() is None
    finally:
        dummy.terminate()
        dummy.wait(timeout=5)


# ============================================================================ guard and jobs without a pid
def _stop_cmds(c, sid):
    """The stop_job commands the session's next heartbeat delivers."""
    return [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "stop_job"]


def test_guard_asks_jobs_that_have_no_pid():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    bare = c.create_job({"session_id": sid, "backend": "mac", "label": "never-reported"})["job_id"]
    c.db.update("jobs", "id", bare, {"created_at": time.time() - 100})
    hand = c.create_job({"session_id": sid, "backend": "mac", "label": "by-hand"})["job_id"]       # the newest: asked first
    c.progress(hand, {"step": 1})                                # its session reports for it, without a pid
    assert c.heartbeat(sid, {}).get("guard") == {"status": "ok", "reason": ""}, "the heartbeat reply does not carry the guard"
    _trip(c, avail=5)
    j = c.job(hand)
    assert (j["state"], j["reason"], bool(j["exit_after_save"])) == ("pausing", "guard", True), \
        "a running Mac job without a pid was not asked to stop: %s" % ((j["state"], j["reason"]),)
    told = _told(c)
    assert len(told) == 1 and told[0]["job_id"] == hand and told[0]["reason"] == "guard", \
        "its session is not told at once (stop_job): %s" % told
    assert c.job(bare)["state"] == "running", "two jobs were asked on one sample"
    hb = c.heartbeat(sid, {})
    assert hb["guard"]["status"] == "tripped" and "GB free" in hb["guard"]["reason"], hb.get("guard")
    assert [x["job_id"] for x in hb["commands"] if x.get("kind") == "stop_job"] == [hand]
    for _ in range(3):                                           # one at a time: the session gets its 45 s first
        c.guard_tick(sample(avail=5))
    assert c.job(bare)["state"] == "running"
    c._stops[hand]["asked_at"] -= core_mod.GUARD_GRACE_S + 5
    c.guard_tick(sample(avail=5))
    c.guard_tick(sample(avail=5))
    j = c.job(bare)
    assert (j["state"], j["reason"], bool(j["exit_after_save"])) == ("paused", "guard", True), (j["state"], j["reason"])
    for jid in (hand, bare):                                     # minutes pass: nobody is told a second time
        c._stops[jid]["asked_at"] -= 300
    for _ in range(4):
        c.guard_tick(sample(avail=5))
    told = _told(c)
    assert [t["job_id"] for t in told] == [hand, bare], "told %d times: %s" % (len(told), [t["job_id"] for t in told])
    assert not _cant(c), "the 45 s 'can't force-stop' path ran for a job that has no process: %s" % _cant(c)
    # a job that waits for its relaunch, or is paused already, has nothing running: not asked
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    held = c.create_job({"session_id": sid, "backend": "mac", "label": "held"})["job_id"]
    c.request_pause(held, "user")
    _trip(c, avail=5)
    for _ in range(3):
        c.guard_tick(sample(avail=5))
    assert not _told(c) and c.job(held)["reason"] == "user"


def test_swap_growth_is_not_absorbed_while_a_job_without_a_pid_still_runs():
    for reported in (False, True):
        c = mk()
        c.guard_tick(sample(swap=5000))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "big"})["job_id"]
        if reported:
            c.progress(jid, {"step": 1})
        _trip(c, swap=5200)
        assert c.job(jid)["reason"] == "guard", "not asked (reported=%s)" % reported
        for _ in range(4):                                       # minutes later nothing has confirmed that it stopped
            if jid in c._stops:
                c._stops[jid]["asked_at"] -= 300
            c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5000 and c.guard["status"] == "tripped", \
            "swap growth was absorbed while the job still runs (reported=%s): baseline %s" % (reported, c.guard["swap_baseline_mb"])
        c.report_state(jid, {"state": "paused", "reason": "guard"})      # its session stopped it and says so
        c.guard_tick(sample(swap=5200))
        c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped", \
            (reported, c.guard["swap_baseline_mb"], c.guard["status"])
    # ...and while one that was not asked (the user resumed it during the trip) is running
    # (with its session there. A job with no session at all is like one whose session has gone quiet: it is
    # not waited for when nobody was asked)
    c = mk()
    c.guard_tick(sample(swap=5000))
    jid = c.create_job({"session_id": c.register_session({"name": "s"})["session_id"], "backend": "mac", "label": "not asked"})["job_id"]
    _trip(c, swap=5200)
    c.db.update("jobs", "id", jid, {"state": "running", "desired": "running", "exit_after_save": 0, "reason": None})
    for _ in range(4):
        c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5000, "absorbed while a Mac job without a pid is running"
    # with no Mac job at all the growth is still accepted (the guard must not stay tripped until reboot)
    c = mk()
    c.guard_tick(sample(swap=5000))
    _trip(c, swap=5200)
    c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5200


def test_a_trip_that_ends_withdraws_only_what_no_session_has_seen():
    # the session never fetched the stop_job command: the job certainly still runs, so it carries on
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "unseen"})["job_id"]
    c.progress(jid, {"step": 1})
    _trip(c, avail=5)
    assert c.job(jid)["state"] == "pausing" and len(_told(c)) == 1
    for _ in range(4):
        c.guard_tick(sample(avail=30))
    assert c.guard["status"] != "tripped"
    j = c.job(jid)
    assert j["desired"] == "running" and not j["exit_after_save"] and j["state"] in ("running", "resuming"), (j["state"], j["desired"])
    assert not _stop_cmds(c, sid), "a withdrawn stop_job is still delivered"
    # the session was told: it may have stopped the job already, so nothing is started again by itself
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "seen"})["job_id"]
    _trip(c, avail=5)
    assert len(_stop_cmds(c, sid)) == 1
    for _ in range(4):
        c.guard_tick(sample(avail=30))
    j = c.job(jid)
    assert c.guard["status"] != "tripped" and (j["state"], j["desired"], j["reason"]) == ("paused", "paused", "guard"), \
        "a job whose session was told to stop it is set running again: %s" % ((j["state"], j["desired"], j["reason"]),)
    assert c.request_resume(jid)["state"] == "running"          # Resume (the user's, or its session's) starts it again


# ============================================================================ Resume during a guard trip
def test_resume_during_a_trip_does_not_cancel_the_stop():
    import signal
    try:
        p, _ = _child(STUBBORN)
        with _FakeSignals() as sig:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "sole target", "pid": p.pid, "self_pid": True,
                                "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
            c.progress(jid, {"step": 1, "pid": p.pid, "self_pid": True})
            _trip(c, avail=5)
            assert c._guard_target and c._guard_target[0] == jid
            ctl = c.request_resume(jid)                              # the user presses Resume inside the grace period
            j = c.job(jid)
            assert (j["state"], j["desired"], bool(j["exit_after_save"])) == ("pausing", "paused", True) and ctl["exit_after_save"], \
                "Resume cancelled the guard's stop request: %s" % ((j["state"], j["desired"], j["exit_after_save"]),)
            assert j["resume_owed"] and jid in c._stops and c._guard_target[0] == jid, "the job is no longer a guard target"
            said = [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE job_id=? ORDER BY id", (jid,))]
            assert "will resume when memory is free" in said[-1], said[-1]
            c.request_resume(jid)                                    # pressing it again changes nothing and says nothing new
            assert len(c.db.q("SELECT id FROM events WHERE job_id=?", (jid,))) == len(said)
            _grace_over(c, jid)
            for _ in range(15):                                      # memory stays short
                c.guard_tick(sample(avail=5))
            assert sig.calls == [("kill", p.pid, int(signal.SIGTERM))], "the stop was not enforced after the Resume: %s" % sig.calls
            assert c.guard["status"] == "tripped" and jid in c._stops
            # mlp.py saves and exits; the trip goes on: nothing is started
            c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True, "pid": p.pid, "self_pid": True})
            sig._kill(p.pid, signal.SIGKILL)                         # this test's own child
            p.wait(timeout=5)
            c.guard_tick(sample(avail=5))
            c.schedule()
            j = c.job(jid)
            assert _adopt(c) == 0 and j["state"] == "paused" and j["resume_owed"], (j["state"], j["resume_owed"])
            for _ in range(4):                                       # memory is free again: the Resume is carried out
                c.guard_tick(sample())
            c.schedule()
            j = c.job(jid)
            assert c.guard["status"] != "tripped" and _adopt(c) == 1 and j["state"] == "resuming" and j["desired"] == "running" \
                and not j["resume_owed"], "the kept Resume was not carried out: %s" % ((j["state"], j["desired"], j["resume_owed"]),)
            for _ in range(3):                                       # ...once
                c.guard_tick(sample())
            assert _adopt(c) == 1
    finally:
        _reap_kids()
    # a job without a pid: the same, and a user pause takes the kept Resume back
    for pause_again in (False, True):
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "by hand"})["job_id"]
        _trip(c, avail=5)
        assert c.job(jid)["state"] == "paused" and len(_stop_cmds(c, sid)) == 1
        assert c.request_resume(jid)["desired"] == "paused" and c.job(jid)["resume_owed"]
        if pause_again:
            c.request_pause(jid, "user")
        for _ in range(4):
            c.guard_tick(sample())
        j = c.job(jid)
        want = ("paused", "paused") if pause_again else ("running", "running")
        assert (j["state"], j["desired"]) == want and not j["resume_owed"], (pause_again, j["state"], j["desired"], j["resume_owed"])
    # a kept Resume survives a restart of the coordinator (it is in the database, not in memory)
    c = mk()
    c.guard_tick(sample())
    jid = c.create_job({"backend": "mac", "label": "restart"})["job_id"]
    _trip(c, avail=5)
    c.request_resume(jid)
    c2 = Core(DB(c.db.path))
    c2.guard_tick(sample(avail=5))                                  # one bad sample after the restart: not yet
    assert c2.job(jid)["state"] == "paused"
    c2.guard_tick(sample())
    assert c2.job(jid)["state"] == "running" and not c2.job(jid)["resume_owed"]


# ============================================================================ superseded commands
def test_a_relaunch_command_that_was_overtaken_is_not_delivered():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    relaunches = lambda: [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]  # noqa

    def released(label):
        jid = _cloud_job(c, "colab", needs_mac=False)[1]
        c.db.update("jobs", "id", jid, {"session_id": sid, "label": label})
        c.request_pause(jid, "user")
        c.report_state(jid, {"state": "paused", "reason": "user", "released": True})
        return jid
    jid = released("paused again")
    assert c.request_resume(jid)["state"] == "needs_relaunch"
    c.request_pause(jid, "user")                                     # the newer decision
    assert c.job(jid)["desired"] == "paused"
    assert not relaunches(), "a relaunch command is delivered for a job the user has paused again"
    assert not c.db.q("SELECT id FROM outbox WHERE session_id=? AND delivered_at IS NULL", (sid,)), "it stays queued"
    # resumed, paused, resumed: one command, the newest
    jid = released("twice")
    c.request_resume(jid)
    c.request_pause(jid, "user")
    c.request_resume(jid)
    got = relaunches()
    assert len(got) == 1 and got[0]["job_id"] == jid and got[0]["launch_gen"] == c.job(jid)["launch_gen"], got
    # cancelled, or running again by other means
    for how in ("cancel", "running"):
        jid = released(how)
        c.request_resume(jid)
        c.cancel(jid) if how == "cancel" else c.report_state(jid, {"state": "running"})
        assert not relaunches(), how
    # a current one is delivered as before
    jid = released("current")
    c.request_resume(jid)
    assert [x["job_id"] for x in relaunches()] == [jid]


def test_a_stop_job_command_that_was_overtaken_is_not_delivered():
    p, _ = _child()
    try:
        with _FakeSignals():
            for how in ("resumed after the trip", "stopped by itself", "current"):
                c, jid, lid = _unresponsive_job(p.pid, own=False, label=how)        # a pid registered by hand: told after 45 s
                sid = c.job(jid)["session_id"]
                assert len(_told(c)) == 1
                if how == "resumed after the trip":
                    for _ in range(4):
                        c.guard_tick(sample())
                    assert c.job(jid)["desired"] == "running"
                elif how == "stopped by itself":
                    c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True})
                got = _stop_cmds(c, sid)
                assert len(got) == (1 if how == "current" else 0), "%s: %s" % (how, got)
                if got:
                    assert got[0]["stop_gen"] == c.job(jid)["stop_gen"]
    finally:
        _reap_kids()


# ============================================================================ silent jobs
def _aged(c, jid, minutes):
    """The job last said anything `minutes` ago (and the coordinator has been up at least that long)."""
    t = time.time() - minutes * 60
    c.db.update("jobs", "id", jid, {"last_progress_at": t, "running_since": t, "created_at": t})
    # (a cloud job's silence counts from the grant of its lease, so that is as old)
    c.db.x("UPDATE leases SET granted_at=? WHERE job_id=? AND status='granted' AND granted_at > ?", (t, jid, t))
    c.started_at = min(c.started_at, t - 1)
    c.last_wake_at = min(c.last_wake_at or t, t - 1)


def _drained(c, ok=True):
    """One complete pass over the relay buffers has worked (or failed)."""
    c.drain_pass(ok)


def _silent_colab(c, lease=True, minutes=1440):
    """A Colab job that reported, with a GPU lease, whose session is alive, silent for a day."""
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": "gone-quiet"})["job_id"]
    c.progress(jid, {"step": 5}, via_relay=True)
    lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "colab", "gpu": True})["lease_id"] if lease else None
    assert lid is None or _lease_status(c, lid) == "granted"
    _aged(c, jid, minutes)
    return sid, jid, lid


def test_a_silent_cloud_job_is_marked_and_can_be_relaunched():
    c = mk()
    sid, jid, lid = _silent_colab(c)
    c.heartbeat(sid, {})                                         # its session is alive all along
    # nothing happens by itself while what the job sent may still be on its way: no relay / no drains ...
    c.check_jobs()
    c.reap()
    assert c.job(jid)["state"] == "running" and _lease_status(c, lid) == "granted", "acted without any successful drain"
    _drained(c)                                           # ... one good drain ...
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    _drained(c, False)                                          # ... a failed one starts the count again ...
    _drained(c)
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    _drained(c)
    c.on_sleep()                                                 # ... nor while the Mac sleeps, or before two drains after a wake
    c.check_jobs()
    c.on_wake()
    c.last_wake_at -= 86400
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    _drained(c)
    _drained(c)
    young = c.create_job({"session_id": sid, "backend": "colab", "label": "young"})["job_id"]
    c.progress(young, {"step": 1}, via_relay=True)
    _aged(c, young, 9)
    c.check_jobs()
    j = c.job(jid)
    assert (j["state"], bool(j["exited"]), bool(j["released"]), j["desired"]) == ("needs_relaunch", True, True, "running"), \
        "a cloud job that has been silent for a day is still %s" % j["state"]
    assert _lease_status(c, lid) == "released", "its lease is still held"
    assert c.job(young)["state"] == "running", "9 minutes of silence were enough"
    flags = c.db.q("SELECT rule, msg FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,))
    assert [f["rule"] for f in flags] == ["silent"] and "sent nothing for" in flags[0]["msg"], flags
    assert c.db.q("SELECT id FROM events WHERE job_id=? AND msg LIKE '%sent nothing for%'", (jid,))
    c.check_jobs()
    assert len(c.db.q("SELECT id FROM flags WHERE job_id=?", (jid,))) == 1, "flagged again on the next check"
    # Resume now relaunches it: Colab through its session, Kaggle by a push
    assert c.request_resume(jid)["state"] == "needs_relaunch"
    assert [x["job_id"] for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"] == [jid]
    c = mk()
    jid = c.create_job({"backend": "kaggle", "label": "kg", "resume_cmd": "user/notebook"})["job_id"]
    c.progress(jid, {"step": 5}, via_relay=True)
    _aged(c, jid, 30)
    _drained(c)
    _drained(c)
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch"
    assert c.request_resume(jid)["state"] == "resuming" and jid in c.pending_kaggle
    # a pushed notebook that never comes up is silent too (the push is its first sign of life)
    with _Kaggle():
        c.pending_kaggle.discard(jid)
        assert c.kaggle_push(jid)[0] is True
    c.check_jobs()
    assert c.job(jid)["state"] == "resuming", "marked silent right after its push"
    # (a re-pushed notebook gets 30 minutes for its first report, not 10)
    c.db.update("jobs", "id", jid, {"last_progress_at": time.time() - 1900, "running_since": time.time() - 1900})
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch"


def test_pause_and_cancel_of_a_silent_cloud_job_complete():
    # Pause: completes as paused, released once it has been silent for 10 minutes
    c = mk()
    sid, jid, lid = _silent_colab(c, minutes=4)
    _drained(c)
    _drained(c)
    c.request_pause(jid, "user")
    c.check_jobs()
    assert c.job(jid)["state"] == "pausing", "the pause was completed after only 4 minutes of silence"
    _aged(c, jid, 11)
    c.check_jobs()
    j = c.job(jid)
    assert (j["state"], j["desired"], j["reason"], bool(j["released"]), bool(j["exited"])) == ("paused", "paused", "user", True, True), \
        "Pause hangs in %s" % j["state"]
    assert _lease_status(c, lid) == "released"
    assert not c.db.q("SELECT id FROM flags WHERE job_id=?", (jid,)), "a pause that completed is not an anomaly"
    assert c.request_resume(jid)["state"] == "needs_relaunch"   # ...and Resume after that relaunches instead of hanging
    # Cancel: at once (no drain needed: the user says so, and a job that is there after all gets 410 from the relay)
    c = mk()
    sid, jid, lid = _silent_colab(c)
    assert c.cancel(jid)["state"] == "finished", "Cancel of a silent cloud job waits for a runtime that is gone"
    assert c.job(jid)["end_reason"] == "cancelled" and _lease_status(c, lid) == "released"
    c = mk()
    sid, jid, lid = _silent_colab(c, minutes=2)                  # a live one still confirms its own cancel
    assert c.cancel(jid)["state"] == "running" and c.job(jid)["cancel_requested"]
    _aged(c, jid, 12)                                            # ...unless it then never does
    _drained(c)
    _drained(c)
    c.check_jobs()
    assert c.job(jid)["state"] == "finished" and c.job(jid)["end_reason"] == "cancelled" and _lease_status(c, lid) == "released"


def test_a_job_that_reports_after_all_is_taken_back():
    c = mk()
    sid, jid, lid = _silent_colab(c)
    _drained(c)
    _drained(c)
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch"
    c.apply_relay_item(jid, {"kind": "progress", "step": 9, "state": "running"})    # it was only cut off
    j = c.job(jid)
    assert (j["state"], bool(j["exited"]), bool(j["released"]), bool(j["presumed_gone"])) == ("running", False, False, False), \
        (j["state"], j["exited"], j["released"])
    assert not c.db.q("SELECT id FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,)), "the flag stays open"
    assert c.db.q("SELECT id FROM events WHERE job_id=? AND msg LIKE '%reporting again%'", (jid,))
    # a pause that was completed for it: it is still training, pauses when it reads its control doc, and says so
    c = mk()
    sid, jid, lid = _silent_colab(c)
    _drained(c)
    _drained(c)
    c.request_pause(jid, "user")
    c.check_jobs()
    assert c.job(jid)["state"] == "paused" and c.job(jid)["released"]
    c.apply_relay_item(jid, {"kind": "progress", "step": 9, "state": "running"})
    j = c.job(jid)
    assert (j["state"], j["desired"], bool(j["released"])) == ("pausing", "paused", False), (j["state"], j["desired"], j["released"])
    c.apply_relay_item(jid, {"kind": "progress", "step": 9, "state": "paused", "reason": "user"})
    j = c.job(jid)
    assert (j["state"], bool(j["released"]), bool(j["exited"])) == ("paused", False, False), "a warm runtime is listed as released"
    assert c.request_resume(jid)["state"] == "resuming"          # warm: no second runtime is started
    # (a job whose pause was completed that way is still drained, or it could never be heard again)
    a = app_mod()
    ac = a.core
    sid2, j2, _l = _silent_colab(ac, lease=False)
    try:
        _drained(ac)
        _drained(ac)
        ac.request_pause(j2, "user")
        ac.check_jobs()
        assert ac.job(j2)["state"] == "paused" and ac.job(j2)["released"]
        assert j2 in [j["id"] for j in a.cloud_jobs_live()], "a job that was only presumed gone is no longer listened for"
    finally:
        ac.cancel(j2)
        ac.end_session(sid2)
        ac.drains_ok = 0
    # ...and one that really had gone and says so keeps the marks
    c = mk()
    sid, jid, lid = _silent_colab(c)
    _drained(c)
    _drained(c)
    c.check_jobs()
    c.apply_relay_item(jid, {"kind": "progress", "step": 9, "state": "paused", "reason": "quota", "released": True})
    j = c.job(jid)
    assert j["released"] and j["exited"] and j["state"] in ("needs_relaunch", "paused"), (j["state"], j["released"])


def test_a_mac_job_without_a_pid_whose_session_has_ended():
    c = mk()
    c.guard_tick(sample())
    live = c.register_session({"name": "alive"})["session_id"]
    gone = c.register_session({"name": "ended"})["session_id"]
    jobs = {}
    for name, sid in (("live", live), ("ended", gone), ("nosession", None)):
        jobs[name] = c.create_job({"session_id": sid, "backend": "mac", "label": name})["job_id"]
        c.progress(jobs[name], {"step": 1})
    lid = c.request_lease({"session_id": gone, "job_id": jobs["ended"], "backend": "mac", "ram_gb": 1, "cpu_cores": 1})["lease_id"]
    me = c.create_job({"session_id": gone, "backend": "mac", "label": "has-a-process", "pid": os.getpid()})["job_id"]
    c.progress(me, {"step": 1})
    c.end_session(gone)
    for jid in list(jobs.values()) + [me]:
        _aged(c, jid, 60)
    c.db.update("sessions", "id", gone, {"ended_at": time.time() - 300})
    c.check_jobs()
    assert c.job(jobs["ended"])["state"] == "running", "marked 5 minutes after its session ended"
    c.db.update("sessions", "id", gone, {"ended_at": time.time() - 900})
    c.db.update("sessions", "id", live, {"status": "stale", "last_heartbeat": time.time() - 7200})   # stale is not ended
    c.check_jobs()
    st = {k: c.job(v)["state"] for k, v in jobs.items()}
    assert st == {"live": "running", "ended": "needs_relaunch", "nosession": "needs_relaunch"}, st
    assert c.job(me)["state"] == "running", "a job with a process on record was judged by its silence"
    j = c.job(jobs["ended"])
    assert j["exited"] and not j["released"] and _lease_status(c, lid) == "released"
    assert c.db.q("SELECT id FROM flags WHERE job_id=? AND rule='silent'", (jobs["ended"],))
    # Pause and Cancel of such a job no longer hang either
    for act, want in (("pause", "paused"), ("cancel", "finished")):
        c = mk()
        sid = c.register_session({"name": "ended"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": act})["job_id"]
        c.progress(jid, {"step": 1})
        c.end_session(sid)
        _aged(c, jid, 60)
        c.db.update("sessions", "id", sid, {"ended_at": time.time() - 900})
        c.request_pause(jid, "user") if act == "pause" else c.cancel(jid)
        c.check_jobs()
        assert c.job(jid)["state"] == want, "%s: %s" % (act, c.job(jid)["state"])
    # a session that only stopped sending heartbeats (stale) has not ended: nothing happens by itself, but
    # the user's Cancel does not wait for a confirmation that nothing may ever send
    c = mk()
    sid = c.register_session({"name": "stale"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "stale"})["job_id"]
    c.progress(jid, {"step": 1})
    _aged(c, jid, 60)
    c.db.update("sessions", "id", sid, {"status": "stale", "last_heartbeat": time.time() - 3600})
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    assert c.cancel(jid)["state"] == "finished", "Cancel hangs for a job without a pid whose session went quiet"
    c = mk()
    sid = c.register_session({"name": "active"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "active"})["job_id"]
    c.progress(jid, {"step": 1})
    _aged(c, jid, 60)
    assert c.cancel(jid)["state"] == "running" and c.job(jid)["cancel_requested"]     # its session is there: it confirms
    # not right after a restart or a wake: the silence counts from there
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "after restart"})["job_id"]
    c.progress(jid, {"step": 1})
    t = time.time() - 3600
    c.db.update("jobs", "id", jid, {"last_progress_at": t, "running_since": t, "created_at": t})
    c.check_jobs()
    assert c.job(jid)["state"] == "running"


# ============================================================================ Kaggle relaunch admission
def _kaggle_with_gpu_lease(c):
    """A Kaggle job that held the one reported GPU, paused and released its runtime (and with it its lease)."""
    jid = _released_kaggle(c)                                    # (paused, released)
    sid = c.job(jid)["session_id"]
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 1})
    c.db.update("jobs", "id", jid, {"state": "running", "desired": "running", "released": 0, "exited": 0, "reason": None})
    lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "kaggle", "gpu": True, "vram_gb": 15, "est_minutes": 90})["lease_id"]
    assert _lease_status(c, lid) == "granted"
    c.request_pause(jid, "user")
    c.report_state(jid, {"state": "paused", "reason": "user", "released": True})
    assert _lease_status(c, lid) == "released"
    return sid, jid, lid


def test_a_kaggle_relaunch_goes_through_admission():
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    other = c.request_lease({"session_id": sid, "backend": "kaggle", "gpu": True})["lease_id"]     # the slot goes to another job
    assert _lease_status(c, other) == "granted"
    c.update_settings({"backends": {"kaggle": False}})
    assert c.request_resume(jid)["state"] == "resuming"
    c.schedule()
    j = c.job(jid)
    assert jid not in c.pending_kaggle, "a push was queued while the Kaggle backend is off"
    assert (j["state"], j["reason"], j["desired"]) == ("resuming", "waiting for resources", "running"), (j["state"], j["reason"])
    c.update_settings({"backends": {"kaggle": True}})
    c.schedule()
    new = c.db.one("SELECT * FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,))
    assert jid not in c.pending_kaggle and new and new["status"] == "queued", "pushed without the GPU slot: %s" % (new and new["status"])
    assert (new["gpu"], new["vram_gb"], new["est_minutes"], new["backend"]) == (True, 15, 90, "kaggle"), dict(new)
    n = len(c.db.q("SELECT id FROM events"))
    for _ in range(3):
        c.schedule()
    assert len(c.db.q("SELECT id FROM events")) == n, "the wait is logged on every tick"
    c.release_lease(other)                                       # the slot is free again (this schedules)
    j = c.job(jid)
    assert jid in c.pending_kaggle and _lease_status(c, new["id"]) == "granted" and j["reason"] is None and not j["relaunch_wait"]
    # checked again immediately before the push: the backend is switched off during the pull
    with _Kaggle(during_pull=lambda: c.update_settings({"backends": {"kaggle": False}})) as k:
        res = c.kaggle_push(jid)
    assert k.calls == ["pull"] and res[0] == "wait", "pushed although the backend was switched off meanwhile: %s %r" % (k.calls, res)
    c.kaggle_wait(jid, c.job(jid)["launch_gen"], res[1])
    c.pending_kaggle.discard(jid)
    c.schedule()
    assert jid not in c.pending_kaggle and c.job(jid)["reason"] == "waiting for resources"
    c.update_settings({"backends": {"kaggle": True}})
    c.schedule()
    assert jid in c.pending_kaggle
    # ...or its lease is gone by then
    with _Kaggle(during_pull=lambda: c.release_lease(new["id"])) as k:
        res = c.kaggle_push(jid)
    assert k.calls == ["pull"] and res[0] == "wait", (k.calls, res)
    # the push task puts a job that is not admitted any more back in the line (it does not fail the job)
    a = app_mod()
    ac = a.core
    j2 = _released_kaggle(ac)
    ac.request_resume(j2)
    old_push = ac.kaggle_push
    try:
        ac.kaggle_push = lambda j, *gen: ("wait", "the Kaggle backend is switched off")
        ac.pending_kaggle.discard(j2)
        _run(a.kaggle_repush(j2))
        j = ac.job(j2)
        assert (j["state"], j["desired"], bool(j["relaunch_wait"])) == ("resuming", "running", True), (j["state"], j["relaunch_wait"])
        ac.schedule()
        assert j2 in ac.pending_kaggle, "a held-back push is not admitted again"
    finally:
        ac.kaggle_push = old_push
        ac.pending_kaggle.discard(j2)
        ac.cancel(j2)
    # a pause while it waits takes it out of the line, with the lease it queued for
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    other = c.request_lease({"session_id": sid, "backend": "kaggle", "gpu": True})["lease_id"]
    c.request_resume(jid)
    q = c.db.one("SELECT id FROM leases WHERE job_id=? AND status='queued'", (jid,))["id"]
    c.request_pause(jid, "user")
    c.release_lease(other)
    assert jid not in c.pending_kaggle and c.job(jid)["state"] == "paused" and _lease_status(c, q) == "released"
    # a job that never had a GPU lease is queued at once, as before; a restart goes through admission too
    c = mk()
    jid = _released_kaggle(c)
    c.request_resume(jid)
    assert jid in c.pending_kaggle
    c.update_settings({"backends": {"kaggle": False}})
    c2 = Core(c.db)
    c2.on_startup()
    assert jid not in c2.pending_kaggle, "a restart queued the push although the Kaggle backend is off"
    c2.update_settings({"backends": {"kaggle": True}})
    c2.schedule()
    assert jid in c2.pending_kaggle


# ============================================================================ late progress and finished jobs
def test_a_late_progress_report_cannot_reopen_a_finished_job():
    p, _ = _child()
    try:
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        me = {"pid": p.pid, "self_pid": True}
        jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": "cancelled"}, **me))["job_id"]
        c.progress(jid, dict(me, step=3))
        c.cancel(jid)
        c.report_state(jid, dict(me, state="finished", end_reason="cancelled"))
        assert c.job(jid)["state"] == "finished"
        # a 'running' progress report that the same process sent just before it stopped arrives late
        ctl = c.progress(jid, dict(me, step=4, state="running"))
        j = c.job(jid)
        assert j["state"] == "finished" and j["cancel_requested"] and j["end_reason"] == "cancelled", \
            "a late progress report reopened the job: %s, cancel=%s" % (j["state"], j["cancel_requested"])
        assert ctl["state"] == "finished" and j["step"] == 4
        # whatever it carries: no pid, another pid, a pause flag
        other, _ = _child()
        for late in ({"step": 5, "state": "running"}, {"step": 5, "state": "running", "pid": other.pid, "self_pid": True},
                     {"step": 5, "state": "paused"}, {"step": 5, "state": "resuming"}, {"step": 5}):
            c.progress(jid, late)
            j = c.job(jid)
            assert (j["state"], j["pid"], j["end_reason"]) == ("finished", p.pid, "cancelled"), (late, j["state"], j["pid"])
        # only an explicit state report from a new attachment starts it again
        c.report_state(jid, dict(me, state="running"))                       # the same process: no
        assert c.job(jid)["state"] == "finished"
        c.report_state(jid, {"state": "running", "pid": other.pid, "self_pid": True})
        j = c.job(jid)
        assert j["state"] == "running" and not j["cancel_requested"] and j["pid"] == other.pid
    finally:
        _reap_kids()
    # over HTTP: the route passes the pid on
    sid = api("POST", "/sessions", {"name": "t51"})["session_id"]
    jid = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "t51", "pid": os.getpid()})["job_id"]
    api("POST", "/jobs/%s/progress" % jid, {"step": 1, "pid": os.getpid()})
    api("POST", "/jobs/%s/state" % jid, {"state": "finished", "end_reason": "cancelled", "pid": os.getpid()})
    r = api("POST", "/jobs/%s/progress" % jid, {"step": 2, "state": "running", "pid": os.getpid()})
    assert r["state"] == "finished" and api("GET", "/jobs/" + jid)["state"] == "finished"
    api("DELETE", "/sessions/" + sid)


# ============================================================================ Kaggle resumes from its previous output
def test_the_notebook_itself_is_listed_in_kernel_sources_before_a_push():
    d = os.path.join(TMP, "nb54")
    os.makedirs(d, exist_ok=True)
    meta = os.path.join(d, "kernel-metadata.json")
    read = lambda: json.load(open(meta))  # noqa
    json.dump({"id": "someone/train-run", "title": "Train run", "code_file": "train.ipynb", "enable_gpu": True,
               "kernel_sources": ["someone/other-notebook"], "dataset_sources": ["someone/data"]}, open(meta, "w"))
    c = mk()
    jid = _released_kaggle(c, cmd=d)                            # a notebook folder
    c.request_resume(jid)
    seen = {}

    class K(_Kaggle):
        def __call__(self, cmd, *a, **kw):
            if cmd[2] == "push":
                seen["at_push"] = read()
            return _Kaggle.__call__(self, cmd, *a, **kw)
    with K() as k:
        assert c.kaggle_push(jid)[0] is True and k.calls == ["push"]
    assert seen["at_push"]["kernel_sources"] == ["someone/other-notebook", "someone/train-run"], \
        "the previous output is not attached when the push goes out: %s" % seen["at_push"].get("kernel_sources")
    m = read()
    assert m["title"] == "Train run" and m["dataset_sources"] == ["someone/data"] and m["enable_gpu"] is True, "other fields changed"
    c.request_pause(jid, "user")
    c.request_resume(jid)
    with K():
        c.kaggle_push(jid)
    assert read()["kernel_sources"].count("someone/train-run") == 1, "listed twice"
    # a slug: the metadata that `kernels pull -m` wrote is completed
    c = mk()
    jid = _released_kaggle(c)
    c.request_resume(jid)
    pulled = os.path.join(core_mod.RUN_DIR, "kaggle", jid, "kernel-metadata.json")

    def pull():
        os.makedirs(os.path.dirname(pulled), exist_ok=True)
        json.dump({"id": "user/notebook", "code_file": "n.ipynb"}, open(pulled, "w"))
    with _Kaggle(during_pull=pull) as k:
        assert c.kaggle_push(jid)[0] is True
    assert json.load(open(pulled))["kernel_sources"] == ["user/notebook"]
    # metadata that cannot be read: no push that would start from step 0
    c = mk()
    open(meta, "w").write("{not json")
    jid = _released_kaggle(c, cmd=d)
    c.request_resume(jid)
    with _Kaggle() as k:
        res = c.kaggle_push(jid)
    assert res[0] is False and "kernel-metadata.json" in res[1] and k.calls == [], (res, k.calls)


def test_a_relaunch_that_lost_its_checkpoint_is_flagged():
    def job(c, backend="kaggle"):
        jid = c.create_job({"backend": backend, "label": "run-%s" % backend, "resume_cmd": "user/notebook" if backend == "kaggle" else None})["job_id"]
        for step, secs in ((1000, 500.0), (2000, 1000.0), (3000, 1500.0)):      # 2 steps per second of compute
            c.progress(jid, {"step": step, "compute_s": secs}, via_relay=backend != "mac")
        return jid
    flags = lambda c, jid: c.db.q("SELECT rule, msg FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,))  # noqa
    c = mk()
    jid = job(c)
    c.apply_relay_item(jid, {"kind": "progress", "step": 0, "resumed_from_step": 0, "state": "running"})
    f = flags(c, jid)
    assert len(f) == 1 and "resumed from step 0, last known step 3000" in f[0]["msg"], "a Kaggle relaunch from step 0 is not flagged: %s" % f
    ev = c.db.q("SELECT level, msg FROM events WHERE job_id=? AND msg LIKE '%resumed from step%'", (jid,))
    assert ev and ev[-1]["level"] == "error", ev
    # 20 minutes of work lost (at 2 steps/s): flagged; 10 minutes, or nothing: not
    for at, flagged in ((3000 - 2400, True), (3000 - 1200, False), (3000, False), (3500, False)):
        for backend in ("kaggle", "mac"):
            c = mk()
            jid = job(c, backend)
            c.progress(jid, {"step": at, "resumed_from_step": at}, via_relay=backend != "mac")
            assert bool(flags(c, jid)) == flagged, "resumed from %d of 3000 on %s: flags %s" % (at, backend, flags(c, jid))
            if flagged:
                assert "resumed from step %d, last known step 3000" % at in flags(c, jid)[0]["msg"], flags(c, jid)
    # a first start (nothing known before) is no regression
    c = mk()
    jid = c.create_job({"backend": "kaggle", "label": "fresh"})["job_id"]
    c.progress(jid, {"step": 0, "resumed_from_step": 0}, via_relay=True)
    assert not flags(c, jid)


# ============================================================================ cwd, resource sizes
def test_a_relaunch_whose_working_directory_is_gone_fails_visibly():
    try:
        c = mk()
        c.guard_tick(sample())
        d = os.path.join(TMP, "gone-cwd")
        os.makedirs(d)
        sid = c.register_session({"name": "s", "cwd": d})["session_id"]
        jid, _l = _crashed_job(c, sid, "moved", cwd=None)        # (no launch directory of its own: its session's counts)
        shutil.rmtree(d)
        c.request_resume(jid)
        c.schedule()
        j = c.job(jid)
        assert _adopt(c) == 0, "the command was started from another folder although its own is gone"
        assert j["state"] == "needs_relaunch" and "working directory no longer exists" in (j["reason"] or ""), (j["state"], j["reason"])
        assert c.db.q("SELECT id FROM events WHERE job_id=? AND level='warn' AND msg LIKE '%working directory no longer exists%'", (jid,))
        os.makedirs(d)                                           # it is back: Resume works, from there
        c.request_resume(jid)
        c.schedule()
        j = c.job(jid)
        assert _adopt(c) == 1 and j["state"] == "resuming" and j["reason"] is None
        import psutil
        assert os.path.realpath(psutil.Process(j["pid"]).cwd()) == os.path.realpath(d)
    finally:
        _reap_kids()


def test_relaunch_admission_does_not_depend_on_lease_history():
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid, lid = _crashed_job(c, sid, "old lease", lease={"ram_gb": 6, "cpu_cores": 2})
        c.db.x("UPDATE leases SET released_at=?, created_at=? WHERE id=?", (time.time() - 40 * 86400, time.time() - 41 * 86400, lid))
        assert c.housekeeping(force=True)["leases"] == 1 and not c.db.q("SELECT id FROM leases WHERE job_id=?", (jid,))
        big = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 20, "cpu_cores": 1})["lease_id"]   # 30 - 20 - 6 < 8
        assert _lease_status(c, big) == "granted"
        c.request_resume(jid)
        c.schedule()
        new = c.db.one("SELECT * FROM leases WHERE job_id=?", (jid,))
        assert _adopt(c) == 0 and new is not None, "relaunched as if the job never needed a reservation"
        assert (new["status"], new["ram_gb"], new["cpu_cores"]) == ("queued", 6, 2) and _waiting(c, jid), dict(new)
        c.release_lease(big)
        assert _adopt(c) == 1 and _lease_status(c, new["id"]) == "granted"
        assert c.job(jid)["resources"]["ram_gb"] == 6 and c.job(jid)["resources"]["cpu_cores"] == 2
        # a job from before sizes were kept on the job gets them at startup, from the lease row it still has
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid, lid = _crashed_job(c, sid, "upgraded", lease={"ram_gb": 3, "cpu_cores": 1})
        c.db.x("UPDATE jobs SET resources=NULL WHERE id=?", (jid,))
        c2 = Core(c.db)
        c2.on_startup()
        assert c2.job(jid)["resources"]["ram_gb"] == 3
    finally:
        _reap_kids()


# ============================================================================ panel spec allowlist
def test_public_panels_keep_only_documented_fields():
    c = mk()
    post = lambda pid, kind, spec: c.upsert_panel({"panel_id": pid, "kind": kind, "title": pid, "spec": spec})  # noqa
    post("p-line", "line", {"x_label": "step", "y_label": "loss", "password": "OPAQUE-PW-1", "debug": {"host": "OPAQUE-NESTED-2"},
                            "series": [{"name": "ours", "source": "claude", "run": "r", "metric": "loss", "points": [[1, 2.5], [2, 2.0]],
                                        "token": "OPAQUE-TOK-3", "notes": "OPAQUE-NOTE-4"},
                                       {"name": "PRIVATE-SERIES-5", "points": [[1, 1]], "private": True}]})
    post("p-bar", "bar", {"y_label": "acc", "extra": "OPAQUE-6",
                          "bars": [{"label": "a", "value": 0.5, "source": "claude", "cookie": "OPAQUE-7"},
                                   {"label": "PRIVATE-BAR-8", "value": 0.9, "private": True}]})
    post("p-table", "table", {"columns": ["k", "v"], "rows": [["a", 1], ["b", "x"]], "footnote": "OPAQUE-9"})
    post("p-stat", "stat", {"value": 0.91, "label": "best", "sub": "val", "session": "OPAQUE-10", "unit": "OPAQUE-11"})
    post("p-text", "text", {"text": "hello", "author": "OPAQUE-12"})
    post("p-cmp", "comparison", {"metric": "acc", "higher_is_better": False, "api_key": "OPAQUE-13",
                                 "rows": [{"label": "paper", "value": 0.8, "source": "research", "source_url": "https://example.org/p",
                                           "note": "n", "secret": "OPAQUE-14", "contact": "OPAQUE-15"},
                                          {"label": "PRIVATE-ROW-16", "value": 0.7, "private": True}]})
    post("p-odd", "heatmap", {"cells": "OPAQUE-17"})
    local = {p["panel_id"]: p["spec"] for p in c.build_state()["panels"]}
    assert local["p-line"]["password"] == "OPAQUE-PW-1" and len(local["p-cmp"]["rows"]) == 2, "the local dashboard lost fields"
    snap = c.public_snapshot()
    text_ = json.dumps(snap)
    leaked = [w for w in ["OPAQUE-", "PRIVATE-SERIES-5", "PRIVATE-BAR-8", "PRIVATE-ROW-16"] if w in text_]
    assert not leaked, "published: %s" % [x for x in __import__("re").findall(r"OPAQUE-[\w-]+|PRIVATE-[\w-]+", text_)]
    pub = {p["panel_id"]: p["spec"] for p in snap["panels"]}
    assert pub["p-line"] == {"x_label": "step", "y_label": "loss",
                             "series": [{"name": "ours", "source": "claude", "run": "r", "metric": "loss", "points": [[1, 2.5], [2, 2.0]]}]}, pub["p-line"]
    assert pub["p-bar"] == {"y_label": "acc", "bars": [{"label": "a", "value": 0.5, "source": "claude"}]}, pub["p-bar"]
    assert pub["p-table"] == {"columns": ["k", "v"], "rows": [["a", 1], ["b", "x"]]}, pub["p-table"]
    assert pub["p-stat"] == {"value": 0.91, "label": "best", "sub": "val"} and pub["p-text"] == {"text": "hello"}
    assert pub["p-cmp"] == {"metric": "acc", "higher_is_better": False,
                            "rows": [{"label": "paper", "value": 0.8, "source": "research", "source_url": "https://example.org/p", "note": "n"}]}
    assert pub["p-odd"] == {}, "an unknown kind has no documented fields: %s" % pub["p-odd"]
    # values under credential-like keys never go out, whatever they look like and wherever the dict sits
    c._lit = None
    got = c.scrub({"Token": "abc", "n": {"api_key": "opaque", "session": "s1", "sessions": 3, "KEY": [1, 2], "password ": {"a": 1}},
                   "list": [{"cookie": "c", "auth": "a", "bearer": "b", "secret": "s", "passwd": "p", "apikey": "k", "authors": "Doe"}]})
    assert got == {"Token": "[secret]", "n": {"api_key": "[secret]", "session": "[secret]", "sessions": 3, "KEY": "[secret]",
                                              "password ": "[secret]"},
                   "list": [{"cookie": "[secret]", "auth": "[secret]", "bearer": "[secret]", "secret": "[secret]",
                             "passwd": "[secret]", "apikey": "[secret]", "authors": "Doe"}]}, got
    # the publish token has no telling prefix: it is replaced as a known literal
    c.secrets.add("pubTok-Zq81mmXw27")
    c._lit = None
    assert c.scrub("pasted pubTok-Zq81mmXw27 by mistake") == "pasted [secret] by mistake"
    c.upsert_panel({"panel_id": "p-pasted", "kind": "text", "spec": {"text": "see pubTok-Zq81mmXw27"}})
    assert "pubTok-Zq81mmXw27" not in snap_text(c)


# ============================================================================ private envelope
def test_a_private_envelope_makes_every_metric_in_it_private():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    c.add_metrics({"private": True, "metrics": [{"run": "ENV-RUN", "name": "loss", "step": i, "value": 1.0} for i in range(12)]
                   + [{"run": "ENV-RUN", "name": "loss", "step": 12, "value": 90.0}]})
    rows = c.db.q("SELECT private FROM metrics WHERE run='ENV-RUN'")
    assert len(rows) == 13 and all(r["private"] for r in rows), "the envelope's private flag was dropped on %d of %d rows" % (
        len([r for r in rows if not r["private"]]), len(rows))
    assert all(f["private"] for f in c.db.q("SELECT private FROM flags")), "an anomaly from private rows is public"
    # the relay path: a metrics item of a public cloud job
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": "RELAY-RUN"})["job_id"]
    c.apply_relay_item(jid, {"kind": "metrics", "private": True,
                             "metrics": [{"name": "acc", "step": 1, "value": 0.5}, {"name": "acc", "step": 2, "value": 0.6, "private": False}]})
    c.apply_relay_item(jid, {"kind": "metrics", "metrics": [{"name": "open", "step": 1, "value": 0.5},
                                                           {"name": "own-flag", "step": 1, "value": 0.5, "private": True}]})
    got = {r["name"]: r["private"] for r in c.db.q("SELECT name, MIN(private) AS private FROM metrics WHERE job_id=? GROUP BY name", (jid,))}
    assert got == {"acc": True, "open": False, "own-flag": True}, got
    s = snap_text(c)
    assert "ENV-RUN" not in s and "RELAY-RUN|acc" not in s and "RELAY-RUN|open" in s
    # plain forms are unchanged: one object, a list, a public envelope
    assert c.add_metrics({"run": "one", "name": "x", "step": 1, "value": 1, "private": True})["count"] == 1
    assert c.add_metrics([{"run": "two", "name": "x", "step": 1, "value": 1}])["count"] == 1
    assert c.add_metrics({"metrics": [{"run": "three", "name": "x", "step": 1, "value": 1}]})["count"] == 1
    got = {r["run"]: r["private"] for r in c.db.q("SELECT run, private FROM metrics WHERE run IN ('one','two','three')")}
    assert got == {"one": True, "two": False, "three": False}, got


# ============================================================================ ownerless rows from before owners were recorded
def test_old_rows_without_an_owner_are_withheld_while_anything_is_private():
    import sqlite3
    path = os.path.join(TMP, "old46.db")
    conn = _old_db(path)
    t = time.time() - 3600
    conn.execute("INSERT INTO sessions (id, name, status, created_at, last_heartbeat, private) VALUES ('s_pub','pub','active',?,?,0)", (t, t))
    conn.execute("INSERT INTO sessions (id, name, status, created_at, last_heartbeat, private) VALUES ('s_priv','priv','ended',?,?,1)", (t, t))
    conn.execute("INSERT INTO tabs (id, session_id, title, private, created_at) VALUES ('t_pub','s_pub','open tab',0,?)", (t,))
    conn.execute("INSERT INTO jobs (id, session_id, backend, label, state, private, created_at, updated_at) "
                 "VALUES ('j_pub','s_pub','mac','pubjob','running',0,?,?)", (t, t))
    # the old writers dropped session_id: an Overview panel and a baseline of the private session look ownerless
    conn.execute("INSERT INTO panels (panel_id, tab_id, title, kind, spec, private, updated_at) VALUES ('old-overview',NULL,'OLD-OVERVIEW-PANEL','text',?,0,?)",
                 (json.dumps({"text": "OLD-PANEL-TEXT"}), t))
    conn.execute("INSERT INTO panels (panel_id, tab_id, title, kind, spec, private, updated_at) VALUES ('old-tabbed','t_pub','OLD-TAB-PANEL','text',?,0,?)",
                 (json.dumps({"text": "x"}), t))
    conn.execute("INSERT INTO baselines (tab_id, data, private, created_at) VALUES (NULL, ?, 0, ?)", (json.dumps({"metric": "acc", "title": "OLD-BASELINE"}), t))
    conn.execute("INSERT INTO baselines (tab_id, data, private, created_at) VALUES ('t_pub', ?, 0, ?)", (json.dumps({"metric": "acc", "title": "OLD-TAB-BASELINE"}), t))
    # a public job's series with one private row, and old flags (stored without any privacy) that quote it
    conn.execute("INSERT INTO metrics (session_id, job_id, run, step, name, value, private, created_at) VALUES ('s_pub','j_pub','mixrun',1,'loss',1.0,0,?)", (t,))
    conn.execute("INSERT INTO metrics (session_id, job_id, run, step, name, value, private, created_at) VALUES ('s_pub','j_pub','mixrun',2,'loss',99.0,1,?)", (t,))
    conn.execute("INSERT INTO metrics (session_id, job_id, run, step, name, value, private, created_at) VALUES ('s_pub','j_pub','openrun',1,'loss',1.0,0,?)", (t,))
    for key, rule, msg in (("mixrun|loss|spike", "loss_spike", "OLD-FLAG-QUOTING-A-PRIVATE-ROW 99"), ("openrun|loss|spike", "loss_spike", "OLD-FLAG-ON-OPEN-SERIES"),
                           ("mixrun|loss|stall", "stalled", "OLD-STALL-ON-MIXED"), ("j_pub|ckpt", "checkpoint", "OLD-CHECKPOINT-FLAG")):
        conn.execute("INSERT INTO flags (session_id, job_id, rule, key, msg, created_at) VALUES ('s_pub','j_pub',?,?,?,?)", (rule, key, msg, t))
        conn.execute("INSERT INTO events (session_id, msg, level, private, created_at) VALUES ('s_pub', ?, 'warn', 0, ?)", ("Anomaly flag: " + msg, t))
    conn.commit()
    conn.close()
    c = Core(DB(path))                       # the upgrade
    s = snap_text(c)
    for w in ("OLD-OVERVIEW-PANEL", "OLD-PANEL-TEXT", "OLD-BASELINE", "OLD-FLAG-QUOTING-A-PRIVATE-ROW", "OLD-STALL-ON-MIXED"):
        assert w not in s, "published after the upgrade: %s" % w
    for w in ("OLD-TAB-PANEL", "OLD-TAB-BASELINE", "OLD-FLAG-ON-OPEN-SERIES", "OLD-CHECKPOINT-FLAG"):
        assert w in s, "withheld although its owner is known and public: %s" % w
    assert "OLD-OVERVIEW-PANEL" in json.dumps(c.build_state()["panels"]), "gone from the local dashboard"
    # the line is derived once and stored; records written from now on are not affected
    cut = c.db.kv_get("legacy_rows_before")
    assert cut and t < cut <= time.time(), cut
    c.upsert_panel({"panel_id": "new-overview", "kind": "text", "title": "NEW-OVERVIEW-PANEL", "spec": {"text": "x"}})
    c.add_baseline({"metric": "acc", "title": "NEW-BASELINE"})
    c.upsert_panel({"panel_id": "old-overview", "kind": "text", "title": "REPOSTED-OVERVIEW-PANEL", "spec": {"text": "x"}})
    c2 = Core(DB(path))
    assert c2.db.kv_get("legacy_rows_before") == cut
    s = snap_text(c2)
    assert "NEW-OVERVIEW-PANEL" in s and "NEW-BASELINE" in s and "REPOSTED-OVERVIEW-PANEL" in s and "OLD-BASELINE" not in s
    # nothing is private (any more): there is nobody the old rows could have belonged to
    c2.db.x("UPDATE sessions SET private=0")
    assert "OLD-BASELINE" in snap_text(c2)
    # a database that has records with owners already: the line is where they begin
    path = os.path.join(TMP, "mid46.db")
    c = Core(DB(path))
    c.db.x("DELETE FROM kv WHERE key='legacy_rows_before'")
    sid = c.register_session({"name": "PRIV", "private": True})["session_id"]
    c.db.insert("baselines", {"tab_id": None, "data": {"title": "BEFORE-LINE"}, "private": False, "created_at": time.time() - 500})
    c.db.insert("baselines", {"tab_id": None, "session_id": "s_x", "data": {"title": "x"}, "private": False, "created_at": time.time() - 100})
    c.db.insert("baselines", {"tab_id": None, "data": {"title": "AFTER-LINE"}, "private": False, "created_at": time.time() - 50})
    c.db.x("UPDATE events SET created_at=?", (time.time() - 10,))
    c = Core(DB(path))
    s = snap_text(c)
    assert "BEFORE-LINE" not in s and "AFTER-LINE" in s, "the line was not derived from the first record that names its owner"


# ============================================================================ lease RAM promise
def test_a_granted_lease_keeps_its_unallocated_ram():
    def setup(avail=24.0, **job):
        c = mk()
        c.guard_tick(sample(avail=avail))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": "a"}, **job))["job_id"]
        a = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 12, "cpu_cores": 1})["lease_id"]
        assert _lease_status(c, a) == "granted"
        return c, sid, jid, a
    ask = lambda c, sid: c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 12, "cpu_cores": 1})  # noqa
    age = lambda c, lid, s: c.db.x("UPDATE leases SET granted_at=? WHERE id=?", (time.time() - s, lid))      # noqa
    # 24 GB free, 8 GB headroom, 12 GB granted and still unallocated after 2 minutes
    c, sid, jid, a = setup()
    age(c, a, 130)
    b = ask(c, sid)
    assert b["status"] == "queued", "the same 12 GB were promised twice: second lease %s (%s)" % (b["status"], b["reason"])
    # without a pid: in full until the lease is released (a report says that the job is alive, not that it has
    # allocated its memory)
    age(c, a, 9 * 60)
    c.progress(jid, {"step": 1})
    c.schedule()
    assert _lease_status(c, b["lease_id"]) == "queued"
    age(c, a, 11 * 60)
    if "first_report_at" in c.db.one("SELECT * FROM leases WHERE id=?", (a,)):
        c.db.x("UPDATE leases SET first_report_at=? WHERE id=?", (time.time() - 11 * 60, a))
    c.schedule()
    assert _lease_status(c, b["lease_id"]) == "queued", "the same 12 GB were promised twice 10 minutes after the job's report"
    c.release_lease(a)
    assert _lease_status(c, b["lease_id"]) == "granted"
    c, sid, jid, a = setup()
    age(c, a, 25 * 60)                                           # no report since the grant: still promised
    assert ask(c, sid)["status"] == "queued"
    c.db.update("jobs", "id", jid, {"reported": 1, "last_progress_at": time.time() - 26 * 60})      # a report from before the grant does not count
    c.schedule()
    assert not c.db.q("SELECT id FROM leases WHERE status='granted' AND id != ?", (a,))
    # (there is no time cap on such a reservation)
    c, sid, jid, a = setup()                                     # a lease without a job: the same rule (nothing can report)
    free = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 2, "cpu_cores": 1})["lease_id"]
    age(c, a, 3600)
    age(c, free, 20 * 60)
    c.guard_tick(sample(avail=21.9))
    assert ask(c, sid)["status"] == "queued" and "under the 8 GB headroom" in c.db.one("SELECT reason FROM leases WHERE status='queued'")["reason"]
    # with a process: ram_gb minus what its process tree holds, for as long as the lease is held
    # (what is measured is the tree's private memory footprint)
    p, _ = _child()
    try:
        c, sid, jid, a = setup(pid=p.pid, self_pid=True)
        age(c, a, 7200)
        rss = c._job_rss_gb(c.job(jid))
        assert rss is not None and 0 < rss < 1, "RSS of the job's process: %r" % rss
        assert 11 < c._promised_gb(c.db.one("SELECT * FROM leases WHERE id=?", (a,))) < 12
        assert ask(c, sid)["status"] == "queued", "an unallocated lease stopped counting because its job has a pid"
        c._rss[jid] = (time.time(), 11.5)                        # it has allocated 11.5 of its 12 GB; the Mac shows 12.5 free
        c.guard_tick(sample(avail=12.5))
        c.schedule()
        assert not c.db.q("SELECT id FROM leases WHERE status='granted' AND id != ?", (a,)), "12.5 - 0.5 - 12 < 8"
        c.guard_tick(sample(avail=20.6))
        c.schedule()
        assert len(c.db.q("SELECT id FROM leases WHERE status='granted'")) == 2, "20.6 - 0.5 - 12 >= 8: it fits"
        c._rss[jid] = (time.time(), 30.0)                        # more than it asked for: no negative promise
        assert c._promised_gb(c.db.one("SELECT * FROM leases WHERE id=?", (a,))) == 0
    finally:
        _reap_kids()


# ============================================================================ public queue reason, scrubber
def test_public_queue_reason_is_worked_out_from_publishable_inputs():
    c = mk()
    c.guard_tick(sample())
    hidden = c.register_session({"name": "hidden", "private": True})["session_id"]
    pub = c.register_session({"name": "pub"})["session_id"]
    c.set_capacity({"session_id": hidden, "backend": "kaggle", "weekly_quota_left_h": 0.25})       # a private report...
    first = c.request_lease({"session_id": pub, "backend": "kaggle", "gpu": True, "est_minutes": 60})
    second = c.request_lease({"session_id": pub, "backend": "kaggle", "gpu": True, "est_minutes": 600})
    assert "0.2 h left" in first["reason"]
    stored = c.db.one("SELECT reason FROM leases WHERE id=?", (second["lease_id"],))["reason"]
    c.db.update("leases", "id", second["lease_id"], {"reason": first["reason"]})   # (an older reason kept by a lease that is not first in line)
    c.set_capacity({"session_id": pub, "backend": "kaggle", "weekly_quota_left_h": 0.5})          # ...is replaced by a public one
    c.schedule()
    q = {x["id"]: x["reason"] for x in c.public_snapshot()["queue"]}
    assert "0.2" not in json.dumps(q), "a reason worked out from the earlier private report is published: %s (stored: %r)" % (q, stored)
    assert "0.5 h left" in q[first["lease_id"]] and q[second["lease_id"]] == "waiting behind an earlier request", q
    assert "0.2 h left" in c.db.one("SELECT reason FROM leases WHERE id=?", (second["lease_id"],))["reason"], "the local reason changed"
    # held back by something the snapshot does not show (a private lease has the Mac's GPU): no detail
    c = mk()
    c.guard_tick(sample())
    hidden = c.register_session({"name": "hidden", "private": True})["session_id"]
    pub = c.register_session({"name": "pub"})["session_id"]
    c.request_lease({"session_id": hidden, "backend": "mac", "gpu": True, "ram_gb": 1, "cpu_cores": 1})
    mine = c.request_lease({"session_id": pub, "backend": "mac", "gpu": True, "ram_gb": 1, "cpu_cores": 1})
    assert mine["status"] == "queued" and "another session" in mine["reason"]
    q = c.public_snapshot()["queue"]
    assert [x["reason"] for x in q] == ["waiting"], q
    # ...and by something it does show: said as the snapshot's own numbers say it
    c.request_lease({"session_id": pub, "backend": "mac", "ram_gb": 1, "cpu_cores": 8})
    c.request_lease({"session_id": pub, "backend": "kaggle", "gpu": True})
    c.update_settings({"backends": {"kaggle": False}})
    third = c.request_lease({"session_id": pub, "backend": "colab", "gpu": True})
    c.set_capacity({"session_id": pub, "backend": "colab", "gpu_count": 0})
    c.schedule()
    fourth = c.request_lease({"session_id": pub, "backend": "colab", "gpu": True})
    q = {x["backend"] + str(x["position"]): x["reason"] for x in c.public_snapshot()["queue"]}
    assert fourth["status"] == "queued" and "gpu_count 0" in [v for k, v in q.items() if k.startswith("colab")][0], q


def test_scrubber_covers_more_roots_windows_paths_and_spaced_file_names():
    c = mk()
    cases = {
        "render /Applications/Final Cut Pro.app/Contents/Resources/x.dat done": "render [path] done",
        "fonts in /System/Library/Fonts/Supplemental/Arial.ttf": "fonts in [path]",
        "sets: /data/imagenet/train, /srv/models/v1.bin": "sets: [path], [path]",
        r"saved to C:\Users\Bob Smith\My Docs\run 1\model.pt then quit": "saved to [path] then quit",
        "at C:/Users/bob/proj/train.py:12": "at [path]",
        r'{"out": "C:\\Users\\bob\\x.txt"}': None,
        "export /Users/someone/Movies/final cut.mov finished": "export [path] finished",
        "took /Volumes/Disk/raw footage/take 2.mp4 as input": "took [path] as input",
        "see /mnt/out/My final cut.mov": "see [path]",
    }
    for raw, want in cases.items():
        got = c.scrub(raw)
        if want is not None:
            assert got == want, "%r -> %r" % (raw, got)
        for w in ("Final", "Cut Pro", "Fonts", "imagenet", "models", "Bob", "Smith", "Docs", "model.pt", "train.py", "bob", "x.txt",
                  "cut.mov", "take 2", "2.mp4", "final"):
            assert w not in got or w in ("final",) and "finished" in got, "%r left %r in %r" % (raw, w, got)
    # what is not a local path stays: URLs, words, the sentence after a path
    keep = ["docs at https://site.org/data/x and https://x.org/Applications/y", "we use /data augmentation and a 3:1 ratio",
            "ratio a:b on drive C: at 12:30", "Users/guide is not a path"]
    for raw in keep:
        assert c.scrub(raw) == raw, "%r -> %r" % (raw, c.scrub(raw))
    assert c.scrub("wrote /tmp/out then ran eval.py") == "wrote [path] then ran eval.py"
    assert c.scrub("open /Users/x/a.txt and b.txt") == "open [path] and b.txt"
    assert c.scrub("ckpt in /Users/x/ck at epoch 3/10") == "ckpt in [path] at epoch 3/10"


# ============================================================================ no timed auto-publish
def test_timed_auto_publish_is_gone():
    path = os.path.join(TMP, "auto52.db")
    c = Core(DB(path))
    c.db.x("INSERT OR REPLACE INTO settings (key, value) VALUES ('publish_auto_minutes', '30')")    # saved by an older version
    c.db.x("INSERT OR REPLACE INTO settings (key, value) VALUES ('stall_steps', '700')")
    c = Core(DB(path))                                          # the next start
    assert "publish_auto_minutes" not in c.settings() and c.settings()["stall_steps"] == 700, sorted(c.settings())
    assert not c.db.q("SELECT key FROM settings WHERE key='publish_auto_minutes'"), "the stored value is still there"
    e = raises(400, c.update_settings, {"publish_auto_minutes": 30})
    assert "manual" in e.msg, e.msg
    e = raises(400, c.update_settings, {"stall_steps": 900, "publish_auto_minutes": 0})             # also 0, and nothing else is saved
    assert c.settings()["stall_steps"] == 700
    assert "auto_minutes" not in c.build_state()["server"]["publish"] and "publish_auto_minutes" not in c.build_state()["settings"]
    # nothing but the Publish route publishes: the slow loop has no publish in it
    import inspect
    a = app_mod()
    assert "publish" not in inspect.getsource(a.loop_slow).split('"""')[2], "the slow loop still publishes"
    src = inspect.getsource(a)
    callers = [l.strip() for l in src.splitlines() if "publish_now(" in l and not l.strip().startswith(("async def", "#"))]
    assert callers == ["res = await publish_now(manual=True)"], callers
    sent = []
    old = (a.http_json, a.get_token, a.asyncio.sleep, a.relay_push, a.relay_drain, a.kaggle_dispatch)

    class Stop(BaseException):
        pass
    n = [0]

    async def fast_sleep(s):
        n[0] += 1
        if n[0] > 5:
            raise Stop()

    async def nothing(*a_, **k):
        return None
    a.core.db.x("INSERT OR REPLACE INTO settings (key, value) VALUES ('publish_auto_minutes', '15')")
    a.core._settings = None
    a.core.update_settings({"public_site_url": "https://relay.invalid"})
    a.http_json, a.get_token = (lambda *x, **k: sent.append(x) or {}), (lambda: "t")
    a.asyncio.sleep, a.relay_push, a.relay_drain, a.kaggle_dispatch = fast_sleep, nothing, nothing, (lambda: None)
    real_time = time.time
    try:
        a.time.time = lambda: real_time() + n[0] * 86400         # a day passes on every round of the loop
        try:
            _run(a.loop_slow())
        except Stop:
            pass
    finally:
        a.time.time = real_time
        a.http_json, a.get_token, a.asyncio.sleep, a.relay_push, a.relay_drain, a.kaggle_dispatch = old
        a.core.db.x("DELETE FROM settings WHERE key='publish_auto_minutes'")
        a.core._settings = None
        a.core.update_settings({"public_site_url": ""})
    assert n[0] > 5 and not sent, "the slow loop sent something to the public site by itself: %s" % [x[:2] for x in sent]
    # over HTTP
    r = api("PUT", "/settings", {"publish_auto_minutes": 20}, status=400)
    assert "manual" in r["error"] and "publish_auto_minutes" not in api("GET", "/settings")


# ============================================================================ drain with acknowledgement
class _DrainRelay(object):
    """A relay that stores and drains as the shared interfaces I1/I2 say: per job a list `p` (state,
    progress, event items) and a list `m` (metrics items), every item with an increasing seq; a drain
    reads without deleting, oldest first, stops before max_bytes (here also before `cap`), pages with
    start/next; an ack removes exactly the first n and k items. Fakes app.http_json / get_token."""

    def __init__(self, a, cap=None, old=False, wrap=False):
        self.a, self.cap, self.oldstyle, self.wrap = a, cap, old, wrap
        self.lists, self.seq, self.reqs, self.acks, self.fail, self.on_read, self.before_read = {}, 0, [], [], None, None, None
        self.saved = (a.http_json, a.get_token, dict(a._relay))
        a.core.update_settings({"public_site_url": "https://relay.invalid"})
        a.http_json, a.get_token = self.http, lambda: "t"
        a._relay["drain_from"] = 0

    def post(self, jid, *items):
        h = self.a.core.job(jid)["token_hash"]
        for it in items:
            self.seq += 1
            which = "m" if it.get("kind") == "metrics" else "p"
            self.lists.setdefault(h, {"p": [], "m": []})[which].append(dict(it, seq=self.seq, received_at=time.time()))

    def left(self, jid):
        l = self.lists.get(self.a.core.job(jid)["token_hash"], {"p": [], "m": []})
        return len(l["p"]), len(l["m"])

    def http(self, method, url, payload=None, token=None, timeout=20):
        assert url.endswith("/api/progress-drain") and token == "t", url
        self.reqs.append(json.loads(json.dumps(payload)))
        if self.fail and self.fail(payload):
            raise OSError("relay unreachable")
        if "ack" in payload:
            for h, n in payload["ack"].items():
                l = self.lists.get(h, {"p": [], "m": []})
                l["p"], l["m"] = l["p"][int(n.get("p", 0)):], l["m"][int(n.get("m", 0)):]
            self.acks.append(payload["ack"])
            return {"ok": True}
        jobs, start = payload["jobs"], int(payload.get("start") or 0)
        if self.before_read:
            self.before_read()
        if self.oldstyle:                                        # returns and deletes, no seq, no read
            items = {}
            for h in jobs[:50]:
                l = self.lists.pop(h, None)
                if l and (l["p"] or l["m"]):
                    items[h] = [{k: v for k, v in it.items() if k != "seq"} for it in l["p"] + l["m"]]
            return {"ok": True, "items": items, "failed": 0}
        budget = min(int(payload.get("max_bytes") or 10 ** 9), self.cap or 10 ** 9)
        items, read, used, nxt = {}, {}, 0, None
        for i in ([(start + n) % len(jobs) for n in range(len(jobs))] if self.wrap else range(start, len(jobs))):
            h = jobs[i]
            l = self.lists.get(h, {"p": [], "m": []})
            took = {"p": 0, "m": 0}
            full = False
            for which in ("p", "m"):
                for it in l[which]:
                    size = len(json.dumps(it))
                    if used and used + size > budget:
                        full = True
                        break
                    items.setdefault(h, []).append(dict(it))
                    took[which] += 1
                    used += size
                if full:
                    break
            if took["p"] or took["m"]:
                read[h] = took
            if full:
                nxt = i
                break
        if self.on_read:
            self.on_read()
        return {"ok": True, "items": items, "read": read, "next": nxt}

    def close(self):
        self.a.http_json, self.a.get_token = self.saved[0], self.saved[1]
        self.a._relay.clear()
        self.a._relay.update(self.saved[2])
        self.a.core.update_settings({"public_site_url": ""})
        self.a.core.relay_dirty.clear()


def _m(name, step, value=1.0):
    return {"name": name, "step": step, "value": value}


def test_drained_items_are_applied_once_and_acknowledged_after():
    a = app_mod()
    c = a.core
    jobs = [c.create_job({"backend": "colab", "label": "drain53-%d" % i})["job_id"] for i in range(3)]
    rows = lambda jid: c.db.one("SELECT COUNT(*) AS n FROM metrics WHERE job_id=?", (jid,))["n"]  # noqa
    evs = lambda jid: len(c.db.q("SELECT id FROM events WHERE job_id=? AND msg LIKE 'relayed%'", (jid,)))  # noqa
    r = _DrainRelay(a)
    try:
        for i, jid in enumerate(jobs):
            r.post(jid, {"kind": "progress", "step": 10 + i}, {"kind": "event", "msg": "relayed %d" % i},
                   {"kind": "metrics", "metrics": [_m("loss", s) for s in range(5)]})
        # the acknowledgement of the first drain is lost
        r.fail = lambda p: "ack" in p
        _run(a.relay_drain())
        assert [c.job(j)["step"] for j in jobs] == [10, 11, 12] and [rows(j) for j in jobs] == [5, 5, 5]
        assert r.left(jobs[0]) == (2, 1), "a drain deleted items before they were acknowledged: %s" % (r.left(jobs[0]),)
        assert getattr(c, "drains_ok", 0) == 0, "a drain whose acknowledgement failed counts as complete"
        r.fail = None
        r.post(jobs[0], {"kind": "metrics", "metrics": [_m("loss", 5)]})
        _run(a.relay_drain())                                    # the same items come again, with one new one
        assert [rows(j) for j in jobs] == [6, 5, 5], "items were applied twice after a lost acknowledgement: %s" % [rows(j) for j in jobs]
        assert [evs(j) for j in jobs] == [1, 1, 1], [evs(j) for j in jobs]
        assert all(r.left(j) == (0, 0) for j in jobs) and c.drains_ok == 1, [r.left(j) for j in jobs]
        assert r.acks[-1][c.job(jobs[0])["token_hash"]] == {"p": 2, "m": 2}, r.acks[-1]
        # the order on the wire: read, then (after the rows are committed) ack; every read asks for at most 2 MB
        kinds = ["ack" if "ack" in q else "read" for q in r.reqs]
        assert kinds == ["read", "ack", "read", "ack"], kinds
        assert all(0 < q["max_bytes"] <= 2 * 1024 * 1024 and q["start"] == 0 for q in r.reqs if "ack" not in q), r.reqs[0]
        # items the job appends between the read and the ack stay at the relay
        r.post(jobs[1], {"kind": "metrics", "metrics": [_m("acc", 1)]})
        r.on_read = lambda: (r.post(jobs[1], {"kind": "metrics", "metrics": [_m("acc", 2)]}), setattr(r, "on_read", None))
        _run(a.relay_drain())
        assert r.left(jobs[1]) == (0, 1) and rows(jobs[1]) == 6, (r.left(jobs[1]), rows(jobs[1]))
        _run(a.relay_drain())
        assert r.left(jobs[1]) == (0, 0) and rows(jobs[1]) == 7
        # a byte-capped page can hand out one list further along than the other: nothing is skipped for that
        seq = c.job(jobs[2])["relay_seq"]
        assert seq["p"] and seq["m"] and seq["p"] != seq["m"], seq
        r.post(jobs[2], {"kind": "metrics", "metrics": [_m("a", 1)]}, {"kind": "progress", "step": 50},
               {"kind": "metrics", "metrics": [_m("a", 2)]}, {"kind": "progress", "step": 51})
        h2 = c.job(jobs[2])["token_hash"]
        late = r.lists[h2]["m"].pop()                            # the relay hands out both progress items, but only one metrics item
        _run(a.relay_drain())
        r.lists[h2]["m"].append(late)                            # ...and the other one, with a lower seq than the last progress item, later
        _run(a.relay_drain())
        assert c.job(jobs[2])["step"] == 51 and rows(jobs[2]) == 7, "an item was skipped because the other list was further along"
    finally:
        r.close()
        for j in jobs:
            c.cancel(j)


def test_drain_pages_through_every_job_and_stays_off_the_event_loop():
    a = app_mod()
    c = a.core
    jobs = [c.create_job({"backend": "colab", "label": "page53-%02d" % i})["job_id"] for i in range(60)]
    rows = lambda: c.db.one("SELECT COUNT(*) AS n FROM metrics WHERE run LIKE 'page53-%'")["n"]  # noqa
    r = _DrainRelay(a, cap=3000)                                 # a few jobs per page
    where = {"p": set(), "m": set()}
    real = c.apply_relay_items
    c.apply_relay_items = lambda jid, items, which: (where[which].add(threading.current_thread() is threading.main_thread()),
                                                    real(jid, items, which))[1]
    try:
        for i, jid in enumerate(jobs):
            r.post(jid, {"kind": "progress", "step": i + 1}, {"kind": "metrics", "metrics": [_m("loss", s) for s in range(8)]})
        _run(a.relay_drain())
        reads = [q for q in r.reqs if "ack" not in q]
        assert sorted(c.job(j)["step"] for j in jobs) == list(range(1, 61)), \
            "%d of 60 jobs were drained" % len([j for j in jobs if c.job(j)["step"]])
        assert len(reads) > 5 and [q["start"] for q in reads] == sorted(q["start"] for q in reads), "no paging: %d read(s)" % len(reads)
        assert rows() == 480 and all(r.left(j) == (0, 0) for j in jobs) and c.drains_ok >= 1
        assert where == {"p": {True}, "m": {False}}, \
            "metrics rows must be inserted in a worker thread, state items on the loop (True = main thread): %s" % where
        # one job's metrics cannot be stored (database error): it is not acknowledged, the others are
        bad = jobs[7]
        for jid in jobs[:10]:
            r.post(jid, {"kind": "metrics", "metrics": [_m("loss", 100)]})
        def flaky(jid, items, which):
            if jid == bad and which == "m":
                import sqlite3
                orig = c.insert_metric
                c.insert_metric = lambda m: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error"))
                try:
                    return real(jid, items, which)
                finally:
                    c.insert_metric = orig
            return real(jid, items, which)
        c.apply_relay_items = flaky
        before = c.drains_ok
        _run(a.relay_drain())
        assert r.left(bad) == (0, 1), "a job whose batch failed was acknowledged: %s" % (r.left(bad),)
        assert rows() == 489 and c.drains_ok == 0 and before >= 1
        c.apply_relay_items = real
        _run(a.relay_drain())
        _run(a.relay_drain())
        assert rows() == 490 and r.left(bad) == (0, 0) and c.drains_ok >= 1
        # a failed request: nothing is lost, and the pass does not count
        r.post(jobs[0], {"kind": "progress", "step": 999})
        r.fail = lambda p: True
        _run(a.relay_drain())
        assert c.drains_ok == 0 and r.left(jobs[0]) == (1, 0) and c.job(jobs[0])["step"] != 999
        r.fail = None
        _run(a.relay_drain())
        assert c.job(jobs[0])["step"] == 999
        # A real relay visits the jobs from `start` and wraps around, so `next` can be lower than `start`
        # (an earlier job got new items meanwhile): the round neither stops there nor goes round for ever.
        r.close()
        last_seq = r.seq
        r = _DrainRelay(a, cap=3000, wrap=True)
        r.seq = last_seq                                         # (the same relay: its numbering goes on)
        for i, jid in enumerate(jobs):
            r.post(jid, {"kind": "progress", "step": 2000 + i})
        first = sorted(jobs, key=lambda j: c.job(j)["token_hash"])[0]
        seen = [0]

        def more():
            seen[0] += 1
            if seen[0] == 2:                                     # just before the second page is read
                r.post(first, *[{"kind": "metrics", "metrics": [_m("late", s) for s in range(20)]} for _ in range(4)])
        r.before_read = more
        _run(a.relay_drain())
        reads = [q["start"] for q in r.reqs if "ack" not in q]
        assert any(b < a_ for a_, b in zip(reads, reads[1:])), "the wrapped case did not occur: %s" % reads
        assert len(reads) < 60, "the round went on and on: %d reads" % len(reads)
        assert sorted(c.job(j)["step"] for j in jobs) == list(range(2000, 2060)) and all(r.left(j) == (0, 0) for j in jobs), \
            "stopped before everything was drained: %s" % reads
        assert c.db.one("SELECT COUNT(*) AS n FROM metrics WHERE job_id=? AND name='late'", (first,))["n"] == 80 and c.drains_ok >= 1
    finally:
        if real:
            c.apply_relay_items = real
        r.close()
        for j in jobs:
            # really finished, not just asked to cancel: 60 live cloud jobs left behind made the next test
            # fail one run in five (its older relay answers for the first 50 jobs of a request only)
            c.cancel(j)
            c.report_state(j, {"state": "finished", "end_reason": "cancelled"}, via_relay=True)
        # (a finished cloud job is drained until a drain finds its lists empty; this fake relay is gone and they
        # hold nothing, so their final drain is over: they would stay in the next test's drains)
        c.final_drained(jobs)


def test_an_older_relay_is_drained_as_before():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "kaggle", "label": "old53"})["job_id"]
    r = _DrainRelay(a, old=True)
    try:
        r.post(jid, {"kind": "progress", "step": 7}, {"kind": "metrics", "metrics": [_m("loss", 1), _m("loss", 2)]})
        _run(a.relay_drain())
        assert c.job(jid)["step"] == 7 and c.db.one("SELECT COUNT(*) AS n FROM metrics WHERE job_id=?", (jid,))["n"] == 2
        assert len(r.reqs) == 1 and "ack" not in r.reqs[0], "an acknowledgement was sent to a relay that does not know it: %s" % r.reqs
        assert getattr(c, "drains_ok", 1) >= 1 and not c.job(jid).get("relay_seq")
        r.post(jid, {"kind": "progress", "step": 8})            # no seq: every delivery is applied
        _run(a.relay_drain())
        assert c.job(jid)["step"] == 8
    finally:
        r.close()
        c.cancel(jid)
    # a relay whose counter started over (its keys expired): later items are not mistaken for old ones
    c = mk()
    jid = c.create_job({"backend": "colab", "label": "reset53"})["job_id"]
    t = time.time()
    assert c.apply_relay_items(jid, [{"kind": "progress", "step": 5, "seq": 900, "received_at": t - 5000}], "p")
    c.apply_relay_items(jid, [{"kind": "progress", "step": 4, "seq": 900, "received_at": t - 5000}], "p")       # a replay: skipped
    assert c.job(jid)["step"] == 5
    c.apply_relay_items(jid, [{"kind": "progress", "step": 6, "seq": 1, "received_at": t}], "p")
    assert c.job(jid)["step"] == 6 and c.job(jid)["relay_seq"]["p"] == 1


# ============================================================================ relaunch after Resume
_seq = [0]


def _relayed(c, jid, *items):
    """Items of one cloud job as the drain delivers them: in order, each with the relay's seq."""
    out = []
    for it in items:
        _seq[0] += 1
        out.append(dict(it, kind="progress", seq=_seq[0], received_at=time.time()))
    assert c.apply_relay_items(jid, out, "p")
    return c.job(jid)


def _released_colab(c, label="relaunch65", needs_mac=False):
    """A Colab job that was paused by the user, kept warm, then released its runtime (as mlp.py reports it)."""
    sid = c.register_session({"name": "s65"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": label, "resume_cmd": "reopen the notebook",
                        "needs_mac": needs_mac})["job_id"]
    _relayed(c, jid, {"step": 100, "state": "running", "resumed_from_step": 0})
    c.request_pause(jid, "user")
    _relayed(c, jid, {"step": 200, "state": "paused", "reason": "user"}, {"step": 200, "paused": True},
             {"step": 200, "state": "paused", "reason": "user", "released": True})
    j = c.job(jid)
    assert (j["state"], j["desired"], bool(j["released"])) == ("paused", "paused", True), (j["state"], j["desired"])
    return sid, jid


def _relaunches(c, sid):
    return [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]


def test_a_relaunched_cloud_job_that_read_the_old_pause_does_not_undo_the_resume():
    # Resume of a released Colab job, the notebook is started again at
    # once and reads the control doc before the coordinator's push has reached the relay. It still says
    # "paused": mlp.py holds at start and reports 'paused'. That report counted as a new pause (desired
    # back to paused, pushed to the relay), every 'running' report after it was dropped as stale, and the
    # relaunched job was paused again, sat out the keep-warm time and released its runtime.
    c = mk()
    sid, jid = _released_colab(c)
    assert c.request_resume(jid)["state"] == "needs_relaunch"
    assert len(_relaunches(c, sid)) == 1
    gen = c.job(jid)["launch_gen"]
    c.relay_dirty.clear()
    j = _relayed(c, jid, {"total_steps": 1000, "state": "paused", "reason": "user"})        # mlp.py: _hold_at_start
    assert j["desired"] == "running" and c.relay_control_doc(j)["desired"] == "running", \
        "the hold-at-start report of a relaunched job took the Resume back: desired=%s, state=%s" % (j["desired"], j["state"])
    assert j["state"] == "needs_relaunch", j["state"]
    j = _relayed(c, jid, {"total_steps": 1000, "paused": True})                              # it waits, polling
    assert (j["state"], j["desired"]) == ("needs_relaunch", "running"), (j["state"], j["desired"])
    j = _relayed(c, jid, {"total_steps": 1000, "state": "running"})                          # it has read desired=running
    assert (j["state"], j["desired"], bool(j["exited"]), bool(j["released"])) == ("running", "running", False, False), \
        (j["state"], j["desired"], j["exited"], j["released"])
    j = _relayed(c, jid, {"step": 200, "state": "running", "resumed_from_step": 200}, {"step": 260})   # restore(), training
    assert (j["state"], j["desired"], j["step"]) == ("running", "running", 260), (j["state"], j["desired"], j["step"])
    assert c.relay_control_doc(j)["desired"] == "running"
    assert not _relaunches(c, sid) and c.job(jid)["launch_gen"] == gen, "a second relaunch was asked for"
    assert not c.db.q("SELECT id FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,))
    # a later Pause is an ordinary pause again
    assert c.request_pause(jid, "user")["state"] == "pausing"
    j = _relayed(c, jid, {"step": 300, "state": "paused", "reason": "user"})
    assert (j["state"], j["desired"]) == ("paused", "paused")


def test_what_must_not_change_for_a_job_waiting_to_be_relaunched():
    # a Pause pressed while it waits is a real pause: the relaunched job's hold report confirms it, and a
    # 'running' report from before it read that pause does not start it
    c = mk()
    sid, jid = _released_colab(c, "held65")
    c.request_resume(jid)
    c.request_pause(jid, "user")
    j = c.job(jid)
    assert (j["state"], j["desired"]) == ("needs_relaunch", "paused"), (j["state"], j["desired"])
    j = _relayed(c, jid, {"state": "paused", "reason": "user"}, {"paused": True})
    assert (j["state"], j["desired"], j["reason"]) == ("paused", "paused", "user"), (j["state"], j["desired"], j["reason"])
    j = _relayed(c, jid, {"step": 200, "state": "running", "resumed_from_step": 200})
    assert j["desired"] == "paused" and j["state"] in ("paused", "pausing"), (j["state"], j["desired"])
    assert not _relaunches(c, sid), "a relaunch command for a job that is held paused"
    # the release of the old runtime delivered once more after Resume: no second relaunch (as before)
    c = mk()
    sid, jid = _released_colab(c, "dup65")
    c.request_resume(jid)
    assert len(_relaunches(c, sid)) == 1
    gen = c.job(jid)["launch_gen"]
    j = _relayed(c, jid, {"step": 200, "state": "paused", "reason": "user", "released": True})
    assert (j["state"], j["desired"], j["launch_gen"]) == ("needs_relaunch", "running", gen), (j["state"], j["desired"])
    assert not _relaunches(c, sid)
    # a relaunched job that holds because the Mac it needs is asleep says so (reason sleep): it stays a
    # pause of its own that ends by itself, never a held one (as before)
    c = mk()
    sid, jid = _released_colab(c, "sleep65", needs_mac=True)
    c.request_resume(jid)
    j = _relayed(c, jid, {"state": "paused", "reason": "sleep"})
    assert (j["state"], j["desired"]) == ("paused", "running"), (j["state"], j["desired"])
    j = _relayed(c, jid, {"state": "running"}, {"step": 210})
    assert (j["state"], j["desired"], bool(j["released"])) == ("running", "running", False), (j["state"], j["desired"])
    # a running cloud job that pauses itself for the Mac's sleep: unchanged too
    c = mk()
    jid = c.create_job({"backend": "kaggle", "label": "self65", "needs_mac": True})["job_id"]
    j = _relayed(c, jid, {"step": 5, "state": "running"}, {"step": 6, "state": "paused", "reason": "sleep"})
    assert (j["state"], j["desired"], j["reason"]) == ("paused", "running", "sleep"), (j["state"], j["desired"])
    # ...and so is what a session reports by hand for a job it does not relaunch (not through the relay)
    c = mk()
    sid, jid = _released_colab(c, "hand65")
    c.request_resume(jid)
    c.report_state(jid, {"state": "paused", "reason": "quota"})
    j = c.job(jid)
    assert (j["state"], j["desired"]) == ("paused", "paused"), (j["state"], j["desired"])
    # ...and a Mac job (the rule is about cloud jobs, whose runtimes read the relay's copy of the control doc)
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "mac65", "pid": 4194304 + 4242})["job_id"]
    c.report_state(jid, {"state": "needs_relaunch"})
    c.report_state(jid, {"state": "paused", "reason": "user"})
    j = c.job(jid)
    assert (j["state"], j["desired"]) == ("paused", "paused"), (j["state"], j["desired"])


def test_a_changed_control_doc_goes_to_the_relay_at_once():
    # Pause, Resume and Cancel must not wait for the slow loop's next round to reach the relay (5 s, or however
    # long a drain round took); until then a job that asked got the old answer.
    import inspect
    a = app_mod()
    c = a.core
    assert "loop_relay()" in inspect.getsource(a.startup), "the relay loop is not started"
    assert a.RELAY_PUSH_EVERY_S <= 1
    jid = c.create_job({"backend": "colab", "label": "prompt65"})["job_id"]
    r = _Relay(a)
    a._relay.pop("push_failed", None)
    retry_s, a.RELAY_PUSH_RETRY_S = a.RELAY_PUSH_RETRY_S, 1.5
    assert retry_s >= 5
    seen = {}

    async def until(pred, timeout):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout and not pred():
            await asyncio.sleep(0.02)
        return time.monotonic() - t0

    async def main():
        loop = asyncio.ensure_future(a.loop_relay())
        try:
            await until(lambda: r.docs(jid), 3)                      # the new job's first doc
            n = len(r.docs(jid))
            assert n == 1, "a new cloud job's control doc was not pushed by the relay loop"
            c.request_pause(jid, "user")
            seen["pause"] = await until(lambda: len(r.docs(jid)) > n, 3)
            seen["doc"] = r.docs(jid)[-1]
            n = len(r.sent)
            await asyncio.sleep(1.3)
            seen["idle"] = len(r.sent) - n                           # nothing changed: nothing is sent
            # a relay that cannot be reached is not tried twice a second
            calls = []

            def down(*x, **k):
                calls.append(time.monotonic())
                raise OSError("relay unreachable")
            a.http_json = down
            c.request_resume(jid)
            await asyncio.sleep(1.6)                                 # (the time between tries is 1.5 s in this test)
            seen["down"] = len(calls)
            assert jid in c.relay_dirty, "a push that failed is forgotten"
            a.http_json = r.http
            n = len(r.docs(jid))
            seen["again"] = await until(lambda: len(r.docs(jid)) > n, 5)
            seen["doc2"] = r.docs(jid)[-1]
        finally:
            loop.cancel()
    try:
        _run(main())
        assert seen["pause"] < 1.5 and seen["doc"]["desired"] == "paused", "a Pause took %.1f s to be pushed" % seen["pause"]
        assert seen["idle"] == 0, "%d pushes with nothing changed" % seen["idle"]
        assert seen["down"] == 1, "%d tries in 1.6 s against a relay that is down" % seen["down"]
        assert seen["again"] < 4 and seen["doc2"]["desired"] == "running", (seen["again"], seen["doc2"]["desired"])
    finally:
        r.close()
        a.RELAY_PUSH_RETRY_S = retry_s
        a._relay.pop("push_failed", None)
        c.cancel(jid)


def test_a_relay_that_fails_is_asked_less_often_but_a_press_goes_out_at_once():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "relay-outage"})["job_id"]
    r = _Relay(a)
    calls, real = [], time.monotonic
    clock = {"skip": 0.0}

    def down(*x, **k):
        calls.append(a.time.monotonic())
        raise OSError("HTTP 500")

    class Clock(object):        # app.py's clock, which the test can move forward
        monotonic = staticmethod(lambda: real() + clock["skip"])

        def __getattr__(self, name):
            return getattr(time, name)

    async def tries(n):
        end = real() + 5
        while len(calls) < n and real() < end:
            await asyncio.sleep(0.02)
        return len(calls)

    async def main():
        loop = asyncio.ensure_future(a.loop_relay())
        try:
            assert await tries(1) == 1
            for i, wait in enumerate((5, 10, 20, 30, 30)):
                clock["skip"] += wait - 2                       # not yet
                await asyncio.sleep(0.8)
                assert len(calls) == i + 1, "asked again within %d s: %d tries" % (wait - 1, len(calls))
                clock["skip"] += 2
                assert await tries(i + 2) == i + 2, "not asked again after %d s" % wait
            # Cancel, right after a failed try and while the relay is still down: tried at once...
            n, t0 = len(calls), real()
            c.cancel(jid)
            assert await tries(n + 1) == n + 1 and real() - t0 < 2, "a Cancel waited for the next try"
            # ...and again after 5 s, not 30; by then the relay is back
            a.http_json = r.http
            clock["skip"] += 5
            end = real() + 5
            while not r.docs(jid) and real() < end:
                await asyncio.sleep(0.02)
            assert r.docs(jid) and r.docs(jid)[-1]["cancel"], "the Cancel did not reach the relay"
            assert a._relay["push_failures"] == 0 and not a._relay_push_waits()
            # what is no command (a job's progress) does not cut the wait short
            a.http_json = down
            a._relay_push_failed()
            n = len(calls)
            c.relay_dirty.add(jid)
            await asyncio.sleep(0.8)
            assert len(calls) == n, "a push without a command did not wait"
        finally:
            loop.cancel()
    a._relay.pop("push_failed", None)
    a._relay["push_failures"] = 0
    c.relay_dirty.intersection_update({jid})
    a.http_json, a.time = down, Clock()
    try:
        _run(main())
    finally:
        a.time = time
        r.close()
        a._relay.pop("push_failed", None)
        a._relay["push_failures"] = 0
        c.cancel(jid)


# ---------------------------------------------------------------------------- pid-less jobs of quiet sessions
def _stale(c, sid, hours=1.0):
    """The session stopped sending heartbeats `hours` ago (reap has marked it stale)."""
    c.db.update("sessions", "id", sid, {"status": "stale", "last_heartbeat": time.time() - hours * 3600})


def _flags(c, jid, rule):
    return c.db.q("SELECT msg FROM flags WHERE job_id=? AND rule=? AND resolved_at IS NULL", (jid, rule))


def test_the_guard_clears_when_a_quiet_session_never_fetches_the_stop():
    for reported in (False, True):
        c = mk()
        c.guard_tick(sample(swap=5000))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "orphan"})["job_id"]
        if reported:
            c.progress(jid, {"step": 1})
        _stale(c, sid)
        _trip(c, swap=5200)
        assert c.job(jid)["reason"] == "guard" and len(_told(c)) == 1
        for _ in range(3):                                       # 9 minutes: its session may still come back and fetch it
            c._stops[jid]["asked_at"] -= 180
            c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5000 and c.guard["status"] == "tripped", "given up on before 10 minutes"
        assert not _flags(c, jid, "unconfirmed")
        c._stops[jid]["asked_at"] -= 90                          # 10 minutes and the command was never fetched
        for _ in range(4):
            c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped", \
            "the guard stays tripped for a job whose session is gone (reported=%s): %s, baseline %s" % (
                reported, c.guard["status"], c.guard["swap_baseline_mb"])
        f = _flags(c, jid, "unconfirmed")
        assert len(f) == 1 and "orphan" in f[0]["msg"], "no 'unconfirmed' flag: %s" % f
        other = c.register_session({"name": "next"})["session_id"]
        l = c.request_lease({"session_id": other, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})
        assert l["status"] == "granted", "Mac leases are still refused: %s" % l
    # an active session is waited for, as before: it will fetch the command
    c = mk()
    c.guard_tick(sample(swap=5000))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "live"})["job_id"]
    c.progress(jid, {"step": 1})
    _trip(c, swap=5200)
    for _ in range(4):
        c._stops[jid]["asked_at"] -= 600
        c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5000 and c.guard["status"] == "tripped" and not _flags(c, jid, "unconfirmed")
    # a session that fetched the command and then went quiet: 10 minutes later the guard stops waiting for it too
    c = mk()
    c.guard_tick(sample(swap=5000))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "told"})["job_id"]
    c.progress(jid, {"step": 1})
    _trip(c, swap=5200)
    assert len(_stop_cmds(c, sid)) == 1
    _stale(c, sid)
    c._stops[jid]["asked_at"] -= 700
    for _ in range(4):
        c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped", "tripped for good: the session is gone"
    # a job the guard never asked (resumed by the user during the trip), session quiet: it does not hold the trip
    c = mk()
    c.guard_tick(sample(swap=5000))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "resumed"})["job_id"]
    c.progress(jid, {"step": 1})
    _stale(c, sid)
    _trip(c, swap=5200)
    c._stops.pop(jid, None)
    c.db.update("jobs", "id", jid, {"state": "running", "desired": "running", "exit_after_save": 0, "reason": None})
    for _ in range(4):
        c.guard_tick(sample(swap=5200))
    assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped"


def test_jobs_without_a_pid_expire_when_their_session_has_been_quiet_for_a_day():
    c = mk()
    c.guard_tick(sample())
    jobs = {}
    for name, hours in (("hour", 1), ("day", 25)):
        sid = c.register_session({"name": name})["session_id"]
        jobs[name] = c.create_job({"session_id": sid, "backend": "mac", "label": name})["job_id"]
        c.progress(jobs[name], {"step": 1})
        if name == "day":
            lid = c.request_lease({"session_id": sid, "job_id": jobs[name], "backend": "mac", "ram_gb": 1, "cpu_cores": 1})["lease_id"]
        _aged(c, jobs[name], hours * 60)
        _stale(c, sid, hours)
    c.started_at = time.time() - 30 * 3600
    c.last_wake_at = time.time() - 30 * 3600
    c.check_jobs()
    st = {k: c.job(v)["state"] for k, v in jobs.items()}
    assert st == {"hour": "running", "day": "needs_relaunch"}, st
    j = c.job(jobs["day"])
    assert j["exited"] and j["presumed_gone"] and _flags(c, jobs["day"], "silent") and _lease_status(c, lid) == "released"
    # one that still reports is there, whatever its session does
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "reports"})["job_id"]
    _aged(c, jid, 26 * 60)
    c.progress(jid, {"step": 5})
    _stale(c, sid, 25)
    c.check_jobs()
    assert c.job(jid)["state"] == "running"


def test_a_user_pause_of_a_job_whose_session_is_quiet_completes_at_once():
    for how in ("stale", "ended"):
        for reported in (False, True):
            # running: Pause does not wait for a confirmation nobody may ever send
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "p"})["job_id"]
            lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})["lease_id"]
            if reported:
                c.progress(jid, {"step": 1})
            _stale(c, sid) if how == "stale" else c.db.update("sessions", "id", sid, {"status": "ended", "ended_at": time.time()})
            assert c.request_pause(jid, "user")["state"] == "paused", (how, reported, c.job(jid)["state"])
            j = c.job(jid)
            assert (j["desired"], j["reason"]) == ("paused", "user") and _lease_status(c, lid) == "released", (how, reported)
            # asked by the guard first (pausing, or marked paused but unconfirmed): the user's Pause ends the wait and the trip
            c = mk()
            c.guard_tick(sample(swap=5000))
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "g"})["job_id"]
            if reported:
                c.progress(jid, {"step": 1})
            _stale(c, sid) if how == "stale" else c.db.update("sessions", "id", sid, {"status": "ended", "ended_at": time.time()})
            _trip(c, swap=5200)
            c.guard_tick(sample(swap=5200))
            assert c.guard["status"] == "tripped" and c.job(jid)["reason"] == "guard"
            assert c.request_pause(jid, "user")["state"] == "paused"
            for _ in range(3):
                c.guard_tick(sample(swap=5200))
            assert c.guard["status"] != "tripped" and c.guard["swap_baseline_mb"] == 5200, \
                "a user Pause does not clear the trip (%s, reported=%s): %s" % (how, reported, c.guard["status"])
            assert c.job(jid)["reason"] == "user"
    # with a session that is there, Pause waits for the job as before
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "live"})["job_id"]
    c.progress(jid, {"step": 1})
    assert c.request_pause(jid, "user")["state"] == "pausing"
    # and if the job reports after all, it is asked to pause properly
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "back"})["job_id"]
    c.progress(jid, {"step": 1})
    _stale(c, sid)
    c.request_pause(jid, "user")
    c.progress(jid, {"step": 2})
    j = c.job(jid)
    assert (j["state"], j["desired"], j["reason"]) == ("pausing", "paused", "user"), (j["state"], j["desired"], j["reason"])


# ---------------------------------------------------------------------------- fan limit and caps
class _Heat(object):
    """For the fan limit tests: taskpolicy calls (subprocess.run) and signals (os.kill / os.killpg) are
    recorded and nothing is run or sent."""

    def __enter__(self):
        self.fake = _FakeSignals()
        self.fake.__enter__()
        self.calls = self.fake.calls
        self.run, self.old = Recorder(), core_mod.subprocess.run
        core_mod.subprocess.run = self.run
        return self

    def __exit__(self, *a):
        core_mod.subprocess.run = self.old
        self.fake.__exit__()

    def policy(self):
        """[(flag, pid)] of the taskpolicy calls so far."""
        return [(c[1], int(c[3])) for c in self.run.calls if str(c[0]).endswith("taskpolicy")]


def _fans(c, rpm, t, mx=6000, thermal="fair", mn=1200):
    """One line from the fan monitor at time t (two fans, the second a little slower), then a tick."""
    c.fan_sample({"ts": t, "fans": [{"rpm": rpm, "min": mn, "max": mx}, {"rpm": max(0, rpm - 100), "min": mn, "max": mx}],
                  "thermal": thermal}, t=t)
    c.heat_tick(t)


def _fan_time(c, rpm, t, seconds):
    """A reading every 5 s for `seconds`. -> the time of the last one."""
    end = t + seconds
    while t < end:
        t += 5
        _fans(c, rpm, t)
    return t


def _clock():
    """A whole number of seconds to start simulated time at, so that the thresholds are hit exactly."""
    return float(int(time.time()))


def _fan_drive(c, rpm, t, level, feed=_fans):
    """A reading over the limit every second until the fan limit is at `level` (3-5, from level 0).
    It must take no longer than the HEAT_* constants say. -> the time of that reading."""
    assert level >= 3 and c.heat["level"] == 0, (level, c.heat)
    deadline = t + 1 + core_mod.HEAT_OVER_S + (level - 3) * core_mod.HEAT_STEP_S
    while c.heat["level"] != level:
        t += 1
        assert t <= deadline, "level %d not reached in time: %s" % (level, c.heat)
        feed(c, rpm, t)
    return t


def _fan_after(c, rpm, t, wait, want, what=None, feed=_fans):
    """A reading every second from t: what() (default: the level) must not change for wait - 1 seconds
    and must be `want` after `wait`. -> t + wait."""
    what = what or (lambda: c.heat["level"])
    was = what()
    assert was != want, (was, want)
    for i in range(1, int(wait)):
        feed(c, rpm, t + i)
        assert what() == was, "changed after %d s, not %d s: %r -> %r (%s)" % (i, wait, was, what(), c.heat)
    feed(c, rpm, t + wait)
    assert what() == want, "after %d s: %r, not %r (%s)" % (wait, what(), want, c.heat)
    return t + wait


def _heat_core(limit="balanced", **settings):
    c = mk()
    c.guard_tick(sample())
    c.update_settings(dict({"fan_limit": limit}, **settings))
    sid = c.register_session({"name": "s"})["session_id"]
    return c, sid


def _own_job(c, sid, p, label="own", **job):
    """A Mac job whose process reported its own pid, the way mlp.py does: one the coordinator may signal."""
    jid = c.create_job(dict({"session_id": sid, "backend": "mac", "label": label, "pid": p.pid, "self_pid": True}, **job))["job_id"]
    c.progress(jid, {"step": 1, "pid": p.pid, "self_pid": True})
    return jid


def test_settings_for_the_fan_limit_and_the_caps_are_validated():
    c = mk()
    s = c.settings()
    assert (s["fan_limit"], s["max_cpu_cores"], s["max_ram_gb"], s["max_mac_jobs"]) == ("full", 0, 0, 0), s
    assert c.fan_limit_rpm() is None
    for name, rpm in (("quiet", 2000), ("balanced", 3500), ("full", None)):
        c.update_settings({"fan_limit": name})
        assert c.fan_limit_rpm() == rpm, (name, c.fan_limit_rpm())
    c.update_settings({"fan_limit": "custom", "fan_max_rpm": 2600})
    assert c.fan_limit_rpm() == 2600 and c.settings()["fan_max_rpm"] == 2600
    for bad in ({"fan_limit": "loud"}, {"fan_limit": 3}, {"fan_max_rpm": 1499}, {"fan_max_rpm": 7001}, {"fan_max_rpm": "fast"},
                {"fan_max_rpm": 2500.5}, {"max_cpu_cores": -1}, {"max_cpu_cores": 2.5}, {"max_ram_gb": -4}, {"max_ram_gb": "x"},
                {"max_mac_jobs": -1}, {"max_mac_jobs": 1.5}, {"mac_gpu_slots": -1}, {"mac_gpu_slots": 0.5}):
        before = dict(c.settings())
        raises(400, c.update_settings, dict(bad, ram_headroom_gb=3))
        assert c.settings() == before, "a rejected patch left something behind: %s" % bad
    c.update_settings({"max_cpu_cores": 6, "max_ram_gb": 20.5, "max_mac_jobs": 1, "mac_gpu_slots": 0})
    s = c.settings()
    assert (s["max_cpu_cores"], s["max_ram_gb"], s["max_mac_jobs"], s["mac_gpu_slots"]) == (6, 20.5, 1, 0), s
    assert Core(c.db).settings()["max_mac_jobs"] == 1 and Core(c.db).fan_limit_rpm() == 2600      # stored
    # custom needs a valid RPM of its own
    c2 = mk()
    c2.db.x("INSERT OR REPLACE INTO settings (key, value) VALUES ('fan_max_rpm', '0')")
    c2._settings = None
    raises(400, c2.update_settings, {"fan_limit": "custom"})
    assert c2.settings()["fan_limit"] == "full"
    # sessions see the caps (to size what they ask for) and the heat status with every heartbeat
    sid = c.register_session({"name": "s"})["session_id"]
    hb = c.heartbeat(sid, {})
    assert hb["settings"]["max_mac_jobs"] == 1 and hb["settings"]["max_ram_gb"] == 20.5 and hb["heat"]["status"] == "ok", hb


def test_fan_readings_and_heat_show_in_the_local_state_only():
    p, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("custom", fan_max_rpm=3000)
            tid = c.create_tab({"session_id": sid, "title": "public tab"})["tab_id"]
            jid = _own_job(c, sid, p, tab_id=tid)
            st = c.build_state()
            assert st["mac"]["fans"] is None and st["mac"]["thermal"] is None
            assert st["heat"] == {"limit_rpm": 3000, "status": "ok", "level": 0, "since": None, "action": ""}, st["heat"]
            t = _clock()
            assert c.fan_sample(json.dumps({"ts": t, "fans": [{"rpm": 4321.7, "min": 1200, "max": 5800}], "thermal": "serious"}), t=t)
            for junk in ("not json", "[]", '{"fans": 3}', b"\xff\xfe", None, {"fans": [{"rpm": "x"}, 7]}):
                c.fan_sample(junk, t=t)                          # a bad line is ignored (the last good reading stays)
            st = c.build_state()
            assert st["mac"]["fans"] == [{"rpm": 4322, "max": 5800}] and st["mac"]["thermal"] == "serious", st["mac"]
            assert st["mac"]["cores"] == 8, "the Mac's other numbers are gone"
            c.guard_tick(sample())                               # (the 2 s sample replaces c.mac: the fans stay)
            assert c.build_state()["mac"]["fans"] == [{"rpm": 4322, "max": 5800}]
            # a whole cycle with a public job: over, slowed, paused for heat, resumed
            t = _fan_drive(c, 4000, t, 5)
            t = _fan_after(c, 4000, t, core_mod.HEAT_PAUSE_S, "heat", what=lambda: c.job(jid)["reason"])
            st = c.build_state()
            j = [x for x in st["jobs"] if x["id"] == jid][0]
            assert st["heat"]["status"] == "over" and st["heat"]["level"] == 5 and j["reason"] == "heat", (st["heat"], j["state"], j["reason"])
            assert j["throttle"] == 5, "the job does not say how far it is slowed: %r" % j.get("throttle")
            c.report_state(jid, {"state": "paused", "reason": "heat"})
            pub = c.public_snapshot()
            text_ = json.dumps(pub).lower()
            for word in ("fan", "heat", "rpm", "throttle", "thermal", "your limit", "slowed", "max_mac_jobs", "max_ram_gb"):
                assert word not in text_, "the public snapshot says %r: …%s…" % (word, text_[max(0, text_.find(word) - 80):text_.find(word) + 60])
            pj = [x for x in pub["jobs"] if x["id"] == jid][0]
            assert pj["state"] == "paused" and pj["reason"] is None, pj
            assert "fans" not in pub["mac"] and "heat" not in pub
            n_private = c.db.one("SELECT COUNT(*) AS n FROM events WHERE private=1")["n"]
            assert n_private >= 2, "heat events must be private"
            _fans(c, 1000, t + 1)
            t = _fan_after(c, 1000, t + 1, core_mod.HEAT_RESUME_S, "running", what=lambda: c.job(jid)["desired"])
            text_ = json.dumps(c.public_snapshot()).lower()
            assert "fan" not in text_ and "heat" not in text_ and "your limit" not in text_
            # an old reading is not shown as if it were current
            assert c.mac_view(t + 60)["fans"] is None
    finally:
        _reap_kids()


def test_over_the_limit_slows_jobs_level_by_level():
    import signal
    stop, cont = int(signal.SIGSTOP), int(signal.SIGCONT)
    p, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("balanced")
            jid = _own_job(c, sid, p)
            ev = lambda: [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE msg LIKE 'Fans%' ORDER BY id")]  # noqa
            over, step, cool = core_mod.HEAT_OVER_S, core_mod.HEAT_STEP_S, core_mod.HEAT_COOL_STEP_S

            def sliced(level, duty):
                assert c.heat["level"] == level and c.build_state()["jobs"][0]["throttle"] == level, c.heat
                assert c.throttle_plan is not None and abs(c.throttle_plan[0] - duty) < 1e-9, c.throttle_plan
                slept = []
                del h.calls[:]
                assert c.throttle_cycle(sleep=slept.append) is True
                assert h.calls == [("kill", p.pid, stop), ("kill", p.pid, cont)], "only that process, stopped and continued: %s" % h.calls
                assert len(slept) == 2 and abs(slept[0] - 2.0 * (1 - duty)) < 1e-6 and abs(slept[1] - 2.0 * duty) < 1e-6, slept

            def too_short(t):                                    # over, but one second short of HEAT_OVER_S
                for k in range(1, over + 1):
                    _fans(c, 3600, t + k)
                    assert c.heat["status"] == "ok" and c.heat["level"] == 0, c.heat
                return t + over
            t = _fan_time(c, 3400, _clock(), 120)                # under the limit: nothing
            assert c.heat["status"] == "ok" and c.heat["level"] == 0 and not h.policy() and not ev()
            t = too_short(t)
            _fans(c, 3400, t + 1)                                # one reading under the limit: the clock starts again
            t = too_short(t + 1)
            assert not h.policy() and not ev()
            _fans(c, 3600, t + 1)                                # HEAT_OVER_S: straight to level 3
            t += 1
            assert c.heat["status"] == "over" and c.heat["level"] == 3 and c.heat["limit_rpm"] == 3500, c.heat
            assert c.heat["since"] and c.heat["action"], c.heat
            assert h.policy() == [("-b", p.pid)], "slowed jobs run at background priority: %s" % h.run.calls
            assert len(ev()) == 1 and "3600" in ev()[0] and "3500" in ev()[0], ev()
            sliced(3, 0.5)
            for level, duty in ((4, 0.35), (5, 0.2)):
                t = _fan_after(c, 3600, t, step, level)
                assert c.heat["status"] == "over", c.heat
                sliced(level, duty)
            t = _fan_time(c, 3600, t, core_mod.HEAT_PAUSE_S - 5)     # (just short of pausing the job)
            assert c.heat["level"] == 5 and c.job(jid)["reason"] is None, "there is no level above 5: %s" % c.heat
            assert h.policy() == [("-b", p.pid)], "background priority was applied again and again: %s" % h.policy()
            assert len(ev()) == 1, "an event per level or per sample: %s" % ev()
            # under the limit but not under limit - 300: the level holds (the slow way down is tested with
            # the release threshold), the status says it is cooling
            t = _fan_time(c, 3300, t, 10)
            assert c.heat["level"] == 5 and c.heat["status"] == "cooling", c.heat
            _fans(c, 3100, t + 1)                                # below limit - 300: the cooling clock starts here
            t += 1
            for level in (4, 3, 2, 1):
                t = _fan_after(c, 3100, t, cool, level)
                if level == 2:
                    sliced(2, 0.75)
            assert c.throttle_plan is None and c.throttle_cycle(sleep=lambda s: None) is False, "still duty-cycling at level 1"
            assert c.build_state()["jobs"][0]["throttle"] == 1
            del h.calls[:]
            t = _fan_after(c, 3100, t, cool, 0)
            assert c.heat["status"] == "ok" and not c._throttled, c.heat
            assert h.policy() == [("-b", p.pid), ("-B", p.pid)], "background priority was not undone: %s" % h.policy()
            # nothing is stopped at this moment, so nothing is "continued" either
            assert not h.calls, "a signal for a process that is not stopped: %s" % h.calls
            assert c.build_state()["jobs"][0]["throttle"] == 0 and len(ev()) == 2, ev()
            # no limit ("full"), no readings, or readings that stopped coming: nothing is slowed
            c.update_settings({"fan_limit": "full"})
            t = _fan_time(c, 6500, t, 300)
            assert c.heat["level"] == 0 and c.heat["status"] == "ok" and c.heat["limit_rpm"] is None
            c.update_settings({"fan_limit": "quiet"})
            t = _fan_drive(c, 2100, t, 3)
            assert c.heat["limit_rpm"] == 2000, c.heat
            del h.calls[:]
            for _ in range(core_mod.HEAT_STALE_S // 5):          # the monitor died: its last line counts for HEAT_STALE_S
                t += 5
                c.heat_tick(t)
            held = c.heat["level"]
            for _ in range(4):                                   # older than that: no readings, and nothing moves
                t += 5
                c.heat_tick(t)
                assert c.heat["level"] == held and c.heat["status"] == "no_readings", c.heat
            # no readings is neither "quiet" nor a reason to let go at once: the level stays, and it is said;
            # after HEAT_NODATA_S the limit is suspended
            assert held >= 3 and c._throttled, c.heat
            for _ in range(core_mod.HEAT_NODATA_S // 5):
                t += 5
                c.heat_tick(t)
            assert c.heat["level"] == 0 and not c._throttled and c.throttle_plan is None, "slowed for good without readings: %s" % c.heat
            assert h.policy()[-1] == ("-B", p.pid)
        assert p.poll() is None
    finally:
        _reap_kids()


def test_only_processes_the_coordinator_may_signal_are_slowed():
    import signal
    stop, cont = int(signal.SIGSTOP), int(signal.SIGCONT)
    hand, _ = _child()
    own, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            j_hand = c.create_job({"session_id": sid, "backend": "mac", "label": "hand", "pid": hand.pid})["job_id"]
            c.progress(j_hand, {"step": 1})
            j_bare = c.create_job({"session_id": sid, "backend": "mac", "label": "bare"})["job_id"]
            j_cloud = c.create_job({"session_id": sid, "backend": "colab", "label": "cloud", "pid": hand.pid, "self_pid": True})["job_id"]
            j_own = _own_job(c, sid, own)
            j_grp = c.create_job({"session_id": sid, "backend": "mac", "label": "launched", "resume_cmd": _py(FAMILY), "cwd": TMP})["job_id"]
            lead, (kid,) = _launch(c, j_grp)
            c.progress(j_grp, {"step": 1})
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3
            assert set(c._throttled) == {j_own, j_grp}, "slowed: %s" % sorted(c.job(j)["label"] for j in c._throttled)
            members = sorted(core_mod.group_members(lead.pid))
            assert int(kid) in members and len(members) >= 2
            assert sorted(h.policy()) == sorted([("-b", own.pid)] + [("-b", m) for m in members]), h.policy()
            c.throttle_cycle(sleep=lambda s: None)
            assert sorted(h.calls) == sorted([("kill", own.pid, stop), ("kill", own.pid, cont),
                                              ("killpg", lead.pid, stop), ("killpg", lead.pid, cont)]), h.calls
            st = {j["label"]: j["throttle"] for j in c.build_state()["jobs"]}
            assert st == {"hand": 0, "bare": 0, "cloud": 0, "own": 3, "launched": 3}, st
            # the pid on record changes (another process attached): the old one is let go, never signalled again
            c.heat_tick(t + 2)
            other, _ = _child()
            c.progress(j_own, {"step": 2, "pid": other.pid, "self_pid": True})
            del h.calls[:]
            c.heat_tick(t + 3)
            assert c._throttled[j_own]["pid"] == other.pid and ("kill", own.pid, stop) not in h.calls
            c.throttle_cycle(sleep=lambda s: None)
            assert ("kill", own.pid, stop) not in h.calls and ("kill", other.pid, stop) in h.calls, h.calls
            # ...and a report without the marker takes the authority away
            c.progress(j_own, {"step": 3, "pid": other.pid})
            c.heat_tick(t + 4)
            assert j_own not in c._throttled
            # never the coordinator itself, its parent or its own group, whatever the records say
            for bad in (os.getpid(), os.getppid(), 1, 0):
                for kind in ("pid", "group"):
                    assert c._throttle_signal(kind, bad, core_mod.proc_started(bad) if bad else 1.0, signal.SIGSTOP) is False
            assert c._throttle_signal("group", os.getpgrp(), 1.0, signal.SIGSTOP) is False
            assert c._throttle_signal("pid", own.pid, core_mod.proc_started(own.pid), signal.SIGTERM) is False, "the gate sent something else"
            # a process whose creation time is not the recorded one is not stopped
            del h.calls[:]
            assert c._throttle_signal("pid", own.pid, core_mod.proc_started(own.pid) + 5, signal.SIGSTOP) is False and not h.calls
            # a job started by hand in a terminal (its shell watches it): background priority, never stopped
            real_tty = core_mod.has_terminal
            core_mod.has_terminal = lambda pid: pid == other.pid
            try:
                c.progress(j_own, {"step": 4, "pid": other.pid, "self_pid": True})
                c.heat_tick(t + 5)
                assert j_own in c._throttled and all(x[1] != other.pid for x in c.throttle_plan[1]), c.throttle_plan
                assert [j["throttle"] for j in c.build_state()["jobs"] if j["id"] == j_own] == [1]
            finally:
                core_mod.has_terminal = real_tty
            c.heat_shutdown()
        assert all(x.poll() is None for x in (hand, own, lead))
    finally:
        _reap_kids()


def test_nothing_is_left_stopped():
    import signal
    import psutil
    stop, cont = int(signal.SIGSTOP), int(signal.SIGCONT)
    p, _ = _child()
    try:
        with _Heat() as h:
            def slowed(**kw):
                c, sid = _heat_core("quiet", **kw)
                jid = _own_job(c, sid, p)
                t = _fan_drive(c, 2500, _clock(), 3)
                assert c.heat["level"] == 3 and jid in c._throttled and c.throttle_plan
                del h.calls[:]
                del h.run.calls[:]
                return c, sid, jid, t
            # SIGCONT goes to exactly what was stopped, whatever has happened to the job meanwhile
            c, sid, jid, t = slowed()

            def meanwhile(s):
                if not c._throttled:
                    return
                c.cancel(jid)                                    # mid-slice: cancelled, its record rewritten
                c.db.update("jobs", "id", jid, {"pid": 1, "pid_started": 1.0, "state": "finished"})
                c._self_pids.clear()
            c.throttle_cycle(sleep=meanwhile)
            assert h.calls[0] == ("kill", p.pid, stop) and h.calls.count(("kill", p.pid, cont)) >= 1 and \
                h.calls[-1] == ("kill", p.pid, cont), "left stopped: %s" % h.calls
            # ...and when the slice itself fails
            c, sid, jid, t = slowed()

            def boom(s):
                raise RuntimeError("the thread was interrupted")
            try:
                c.throttle_cycle(sleep=boom)
            except RuntimeError:
                pass
            assert h.calls == [("kill", p.pid, stop), ("kill", p.pid, cont)], h.calls

            def act(c, sid, jid, t, what):
                if what == "pause":
                    c.request_pause(jid, "user")
                elif what == "cancel":
                    c.cancel(jid)
                elif what == "guard":
                    c.request_pause(jid, "guard", exit_after_save=True)
                elif what == "sleep":
                    c.on_sleep()
                elif what == "finished":
                    c.report_state(jid, {"state": "finished"})
                elif what == "exited":
                    c.report_state(jid, {"state": "needs_relaunch"})
                elif what == "shutdown":
                    c.heat_shutdown()
                elif what == "session pause":
                    c.pause_session(sid)
                elif what == "paused":
                    c.request_pause(jid, "user")
                    c.report_state(jid, {"state": "paused", "reason": "user"})
                elif what == "full":
                    c.update_settings({"fan_limit": "full"})
                    c.heat_tick(t + 1)
            # a finished Pause, a Cancel, the guard, sleep, the end of the job, shutdown: let go at once. While it is
            # stopped in a slice that means SIGCONT there and then (once: the slice does not send a second one)...
            for what in ("paused", "cancel", "guard", "sleep", "finished", "exited", "shutdown", "full"):
                c, sid, jid, t = slowed()
                seen = []

                def mid(s, c=c, sid=sid, jid=jid, t=t, what=what, seen=seen):
                    if seen:
                        return
                    assert h.calls == [("kill", p.pid, stop)], h.calls
                    act(c, sid, jid, t, what)
                    seen.append(list(h.calls))
                c.throttle_cycle(sleep=mid)
                assert seen and seen[0] == [("kill", p.pid, stop), ("kill", p.pid, cont)], "%s: not continued at once: %s" % (what, seen)
                assert h.calls == [("kill", p.pid, stop), ("kill", p.pid, cont)], "%s: %s" % (what, h.calls)
                assert h.policy() == [("-B", p.pid)], "%s: background priority not undone: %s" % (what, h.policy())
                assert jid not in c._throttled and c.throttle_plan is None and not c._stopped_now, what
                del h.calls[:]
                assert c.throttle_cycle(sleep=lambda s: None) is False and not h.calls, what
                if what == "sleep":
                    assert c.heat["level"] == 0
                    c.on_wake("test")
                    c.heat_tick(t + 2)                           # the old reading and the old timers do not count after a wake
                    assert c.heat["level"] == 0 and c.heat["status"] in ("ok", "cooling", "no_readings")
            # ...and while it is not stopped, nothing is sent at all (a SIGCONT of ours would undo
            # somebody else's stop, e.g. the user's own)
            for what in ("paused", "cancel", "guard", "sleep", "finished", "exited", "shutdown", "full"):
                c, sid, jid, t = slowed()
                act(c, sid, jid, t, what)
                assert not h.calls, "%s: a signal for a process this coordinator has not stopped: %s" % (what, h.calls)
                assert h.policy() == [("-B", p.pid)] and jid not in c._throttled and c.throttle_plan is None, (what, h.policy())
            # a Pause that is only asked for leaves the job slowed while it works its way to a checkpoint: the
            # slice goes on as before and continues it itself; it is let go when it says it is paused
            for what in ("pause", "session pause"):
                c, sid, jid, t = slowed()
                seen = []

                def mid(s, c=c, sid=sid, jid=jid, t=t, what=what, seen=seen):
                    if not seen:
                        act(c, sid, jid, t, what)
                        seen.append(list(h.calls))
                assert c.throttle_cycle(sleep=mid) is True
                assert c.job(jid)["state"] == "pausing" and seen[0] == [("kill", p.pid, stop)], (what, c.job(jid)["state"], seen)
                assert h.calls == [("kill", p.pid, stop), ("kill", p.pid, cont)] and not c._stopped_now, (what, h.calls)
                assert jid in c._throttled and c.throttle_plan and not h.policy(), (what, h.policy())
                del h.calls[:]
                c.report_state(jid, {"state": "paused", "reason": "user"})
                assert jid not in c._throttled and c.throttle_plan is None and h.policy() == [("-B", p.pid)], (what, h.policy())
                assert not h.calls, (what, h.calls)
            # the slicing thread had taken the plan when the job was released: it looks again before it stops anything
            c, sid, jid, t = slowed()
            taken = c.throttle_plan
            c.cancel(jid)
            c.throttle_plan = None
            cls = type("Late", (core_mod.Core,), {})
            late = c
            late.__class__ = cls
            try:
                state = {"n": 0}

                def get(self):
                    state["n"] += 1
                    return taken if state["n"] == 1 else self.__dict__.get("throttle_plan")

                def put(self, v):
                    self.__dict__["throttle_plan"] = v
                cls.throttle_plan = property(get, put)           # the first look (the slice starts) still sees the old plan
                del h.calls[:]
                assert c.throttle_cycle(sleep=lambda s: None) is True
                assert not h.calls, "a job that was released is stopped once more by a slice that had begun: %s" % h.calls
            finally:
                late.__class__ = core_mod.Core
        # for real, with this test's own process: stopped during the slice, running after it, also when the slice fails
        c, sid = _heat_core("quiet")
        jid = _own_job(c, sid, p)
        rec, old = Recorder(), core_mod.subprocess.run
        core_mod.subprocess.run = rec
        try:
            t = _fan_drive(c, 2500, _clock(), 3)
            seen = []
            status = lambda: psutil.Process(p.pid).status()      # noqa
            wait_for = lambda want: _until(lambda: status() == want or None, "the process to be %s" % want, 5)  # noqa

            def look(s):
                if not seen:
                    wait_for(psutil.STATUS_STOPPED)
                seen.append(status())
            assert c.throttle_cycle(sleep=look) is True
            assert seen[0] == psutil.STATUS_STOPPED, seen
            _until(lambda: status() != psutil.STATUS_STOPPED or None, "the process to run again", 5)

            def fail(s):
                wait_for(psutil.STATUS_STOPPED)
                raise RuntimeError("boom")
            try:
                c.throttle_cycle(sleep=fail)
            except RuntimeError:
                pass
            _until(lambda: status() != psutil.STATUS_STOPPED or None, "the process to run again after a failed slice", 5)
            c.heat_shutdown()
            assert status() != psutil.STATUS_STOPPED and not c._throttled
        finally:
            core_mod.subprocess.run = old
    finally:
        _reap_kids()


def test_jobs_are_paused_for_heat_and_resumed_when_it_is_cool():
    p, _ = _child()
    p2, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("balanced")
            low = c.register_session({"name": "low", "priority": 3})["session_id"]
            j_own = _own_job(c, sid, p)                          # priority 2
            j_old = c.create_job({"session_id": low, "backend": "mac", "label": "low-old"})["job_id"]
            c.progress(j_old, {"step": 1})
            c.db.update("jobs", "id", j_old, {"created_at": time.time() - 500})
            j_new = c.create_job({"session_id": low, "backend": "mac", "label": "low-new"})["job_id"]
            c.progress(j_new, {"step": 1})
            j_user = _own_job(c, low, p2, label="held by you")
            c.request_pause(j_user, "user")
            c.report_state(j_user, {"state": "paused", "reason": "user"})
            j_cloud = c.create_job({"session_id": low, "backend": "kaggle", "label": "cloud"})["job_id"]
            paused = lambda: sorted(c.job(j)["label"] for j in (j_own, j_old, j_new, j_cloud) if c.job(j)["reason"] == "heat")  # noqa
            every, quiet = core_mod.HEAT_PAUSE_S, core_mod.HEAT_RESUME_S
            count = lambda: len(paused())                        # noqa
            t = _fan_drive(c, 3600, _clock(), 5)
            assert not paused()
            t = _fan_after(c, 3600, t, every, 1, what=count)     # HEAT_PAUSE_S at level 5
            assert paused() == ["low-new"], "the lowest-priority, newest Mac job goes first: %s" % paused()
            j = c.job(j_new)
            assert (j["state"], j["desired"]) == ("pausing", "paused") and not j["exit_after_save"], (j["state"], j["desired"])
            cmds = [x for x in c.heartbeat(low, {})["commands"] if x.get("kind") == "stop_job"]
            assert len(cmds) == 1 and cmds[0]["job_id"] == j_new and cmds[0]["reason"] == "heat", \
                "its session is not told to pause it (stop_job, reason heat): %s" % cmds
            c.report_state(j_new, {"state": "paused", "reason": "heat"})
            t = _fan_after(c, 3600, t, every, 2, what=count)     # the next one, not before another HEAT_PAUSE_S
            assert paused() == ["low-new", "low-old"]
            t = _fan_after(c, 3600, t, every, 3, what=count)
            assert paused() == ["low-new", "low-old", "own"], paused()
            assert c.job(j_own)["state"] == "pausing" and j_own in c._throttled, "a job that has not paused yet runs at full speed again"
            c.report_state(j_own, {"state": "paused", "reason": "heat", "pid": p.pid, "self_pid": True})
            assert j_own not in c._throttled and c.job(j_own)["reason"] == "heat"
            t = _fan_time(c, 3600, t, 400)
            assert c.job(j_user)["reason"] == "user" and c.job(j_cloud)["state"] == "running"
            assert c.heat["status"] == "over" and c.heat["action"]
            # a wake resumes sleep pauses, not these
            c.on_sleep()
            c.on_wake("test")
            assert paused() == ["low-new", "low-old", "own"]
            # cool: after HEAT_RESUME_S under limit - 300 they come back, the most important first, one at a time
            _fans(c, 3000, t + 1)
            t = _fan_after(c, 3000, t + 1, quiet, 2, what=count)
            assert paused() == ["low-new", "low-old"] and c.job(j_own)["desired"] == "running", paused()
            assert c.heat["status"] == "cooling", c.heat
            t = _fan_after(c, 3000, t, quiet, 1, what=count)
            assert paused() == ["low-new"]
            c.request_pause(j_new, "user")                       # the user takes it over: it is not resumed by itself
            t = _fan_time(c, 3000, t, 400)
            j = c.job(j_new)
            assert (j["reason"], j["desired"], j["state"]) == ("user", "paused", "paused") and c.job(j_user)["state"] == "paused"
            assert c.heat["status"] == "ok" and c.heat["level"] == 0, c.heat
            # heat pauses are found again after a restart, and switching the limit off resumes them at once
            c.report_state(j_old, {"state": "running"})
            c.db.update("jobs", "id", j_old, {"state": "paused", "desired": "paused", "reason": "heat"})
            c2 = Core(c.db)
            c2.guard_tick(sample())
            _fans(c2, 3000, t + 1)
            assert c2.job(j_old)["reason"] == "heat" and c2.heat["status"] == "cooling", c2.heat
            t = _fan_after(c2, 3000, t + 1, quiet, "running", what=lambda: c2.job(j_old)["desired"])
            c2.db.update("jobs", "id", j_old, {"state": "paused", "desired": "paused", "reason": "heat"})
            c3 = Core(c.db)
            c3.guard_tick(sample())
            c3.update_settings({"fan_limit": "full"})
            c3.heat_tick(t + 1)
            assert c3.job(j_old)["desired"] == "running" and c3.heat["status"] == "ok"
            # ...and so does HEAT_NODATA_S without any reading (the limit cannot be checked)
            c3.update_settings({"fan_limit": "quiet"})
            c3.db.update("jobs", "id", j_old, {"state": "paused", "desired": "paused", "reason": "heat"})
            c4 = Core(c.db)
            c4.guard_tick(sample())
            first = t + 10
            c4.heat_tick(first)
            c4.heat_tick(first + core_mod.HEAT_NODATA_S - 1)
            assert c4.job(j_old)["reason"] == "heat" and c4.heat["status"] == "no_readings", c4.heat
            c4.heat_tick(first + core_mod.HEAT_NODATA_S)
            assert c4.job(j_old)["desired"] == "running", "paused for good after the fan monitor died"
    finally:
        _reap_kids()


def test_admission_follows_the_fans_and_the_caps():
    c, sid = _heat_core("balanced")
    ask = lambda **kw: c.request_lease(dict({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1}, **kw))  # noqa
    reason = lambda l: c.db.one("SELECT status, reason FROM leases WHERE id=?", (l["lease_id"],))  # noqa
    with _Heat():
        t = _fan_time(c, 3600, time.time(), 35)
        assert c.heat["status"] == "over"
        a = ask()
        assert a["status"] == "queued" and a["reason"] == "fans over your limit", a
        cloud = c.request_lease({"session_id": sid, "backend": "colab", "gpu": True})
        assert cloud["status"] == "granted", "a cloud lease waits for the Mac's fans"
        pub = c.public_snapshot()
        assert [q["reason"] for q in pub["queue"]] == ["waiting"], pub["queue"]
        t = _fan_time(c, 3300, t, 10)                            # not over any more (cooling): admitted
        c.schedule()
        assert reason(a)["status"] == "granted"
        c.release_lease(a["lease_id"])
        _fan_time(c, 1000, t, 400)
    # caps: CPU cores, RAM, Mac GPU jobs
    c.update_settings({"fan_limit": "full", "max_cpu_cores": 4, "max_ram_gb": 10})
    a = ask(cpu_cores=3, ram_gb=6)
    b = ask(cpu_cores=2, ram_gb=1)
    assert a["status"] == "granted" and b["status"] == "queued" and "CPU cores" in b["reason"] and "4" in b["reason"], b
    c.release_lease(b["lease_id"])
    b = ask(cpu_cores=1, ram_gb=5)
    assert b["status"] == "queued" and "RAM" in b["reason"] and "10" in b["reason"], b
    assert [q["reason"] for q in c.public_snapshot()["queue"]] == ["waiting"], "the public queue quotes a private cap"
    c.release_lease(a["lease_id"])
    assert reason(b)["status"] == "granted"
    for kw, word in (({"cpu_cores": 5}, "cores"), ({"ram_gb": 10.5}, "RAM")):
        r = ask(**kw)
        assert r["status"] == "refused" and word in r["reason"] and "cap" in r["reason"], "can never fit, yet %s" % r
    ev = c.db.q("SELECT private FROM events WHERE msg LIKE 'Lease refused%' ORDER BY id DESC LIMIT 2")
    assert len(ev) == 2 and all(e["private"] for e in ev), "a refusal that quotes a cap is public"
    c.release_lease(b["lease_id"])
    c.update_settings({"max_cpu_cores": 0, "max_ram_gb": 0, "mac_gpu_slots": 0})
    big = ask(cpu_cores=8, ram_gb=20)
    assert big["status"] == "granted", "0 means no cap"
    c.release_lease(big["lease_id"])
    g = ask(gpu=True)
    assert g["status"] == "refused" and "GPU" in g["reason"], g
    c.update_settings({"mac_gpu_slots": 2})
    g1, g2, g3 = ask(gpu=True, ram_gb=0), ask(gpu=True, ram_gb=0), ask(gpu=True, ram_gb=0)
    assert (g1["status"], g2["status"], g3["status"]) == ("granted", "granted", "queued"), (g1, g2, g3)
    # a cap lowered while a lease waits: one that can never fit any more is refused, so it does not block the line
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    first = ask(cpu_cores=2, ram_gb=1)
    big = ask(cpu_cores=7, ram_gb=1)
    small = ask(cpu_cores=1, ram_gb=1)
    assert (first["status"], big["status"], small["status"]) == ("granted", "queued", "queued")
    c.update_settings({"max_cpu_cores": 6})
    c.schedule()
    assert reason(big)["status"] == "refused" and "cap" in reason(big)["reason"], reason(big)
    assert reason(small)["status"] == "granted", "the line is still blocked: %s" % reason(small)
    assert [x for x in c.heartbeat(sid, {})["lease_changes"] if x["lease_id"] == big["lease_id"] and x["status"] == "refused"]


def test_one_mac_job_at_a_time():
    try:
        c = mk()
        c.guard_tick(sample())
        d = os.path.join(TMP, "one-at-a-time")
        os.makedirs(d, exist_ok=True)
        sid = c.register_session({"name": "s", "cwd": d})["session_id"]
        ask = lambda **kw: c.request_lease(dict({"session_id": sid, "backend": "mac"}, **kw))  # noqa
        status = lambda l: c.db.one("SELECT status, reason FROM leases WHERE id=?", (l["lease_id"],))  # noqa
        a, b = ask(cpu_cores=1, ram_gb=1), ask()
        assert (a["status"], b["status"]) == ("granted", "granted"), "no cap by default"
        c.release_lease(b["lease_id"])
        c.update_settings({"max_mac_jobs": 1})
        assert c.build_state()["settings"]["max_mac_jobs"] == 1
        b = ask()                                                # (no cores, no RAM: it still counts)
        assert b["status"] == "queued" and b["reason"] == "one Mac job at a time (your setting)", b
        cl = c.request_lease({"session_id": sid, "backend": "kaggle", "gpu": True})
        assert cl["status"] == "granted", "cloud leases are not affected"
        assert [q["reason"] for q in c.public_snapshot()["queue"]] == ["waiting"]
        # a relaunch waits too: with a lease of its own (it queues behind), and without one
        j_lease, _l = _crashed_job(c, sid, "had a lease", lease=None)
        c.db.update("jobs", "id", j_lease, {"resources": {"cpu_cores": 1, "ram_gb": 1, "gpu": False, "vram_gb": 0, "est_minutes": None}})
        j_bare, _l = _crashed_job(c, sid, "never had one")
        c.request_resume(j_lease)
        c.request_resume(j_bare)
        c.schedule()
        assert _adopt(c) == 0, "relaunched while another Mac job holds the only slot"
        assert _waiting(c, j_lease) and _waiting(c, j_bare), (c.job(j_lease)["state"], c.job(j_bare)["state"], c.job(j_bare)["reason"])
        # (it waits with a lease of its own too, of 0 cores and 0 GB, in line behind the others)
        msgs = [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE job_id=? AND msg LIKE '%waiting:%'", (j_bare,))]
        assert msgs and "its lease is queued" in msgs[-1], msgs
        assert "one Mac job at a time" in status(b)["reason"], status(b)
        c.release_lease(a["lease_id"])                           # the slot is free: the first in line gets it, and only that one
        c.schedule()
        assert status(b)["status"] == "granted" and _adopt(c) == 0
        c.release_lease(b["lease_id"])
        c.schedule()
        assert _adopt(c) == 1 and c.job(j_lease)["state"] == "resuming" and not c.job(j_lease)["relaunch_wait"], \
            "the relaunch with a lease did not start when the slot was free"
        assert _waiting(c, j_bare), "two Mac jobs at once"
        c.report_state(j_lease, {"state": "finished"})
        c.schedule()
        assert _adopt(c) == 2 and c.job(j_bare)["state"] == "resuming"
        # two at a time
        c.update_settings({"max_mac_jobs": 2})
        if c.db.q("SELECT id FROM leases WHERE job_id=? AND status='granted'", (j_bare,)):
            x, z = ask(), ask()                                  # (the relaunched job holds one of the two slots)
            assert (x["status"], z["status"]) == ("granted", "queued") and "2 Mac jobs at a time" in z["reason"], z
        else:
            x, y, z = ask(), ask(), ask()
            assert (x["status"], y["status"], z["status"]) == ("granted", "granted", "queued") and "2 Mac jobs at a time" in z["reason"], z
    finally:
        _reap_kids()


def test_a_watchdog_continues_what_was_stopped_if_the_coordinator_dies():
    import signal
    import psutil
    p, _ = _child()
    q, _ = _child()
    try:
        c = mk()
        assert c.heat_live is False, "an in-process Core must not start helpers by itself"
        status = lambda x: psutil.Process(x.pid).status()        # noqa
        # the coordinator goes away (its end of the pipe closes) while the process is stopped
        ident = lambda x: core_mod.proc_started(x.pid)           # noqa  (pid and start time)
        # (a watchdog continues only what is marked as stopped by a slice)
        wd = c._watchdog_spawn([("pid", p.pid, ident(p))], [], stopped=[("pid", p.pid)])
        os.kill(p.pid, signal.SIGSTOP)                           # this test's own child
        _until(lambda: status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        wd.stdin.close()
        wd.wait(timeout=10)
        _until(lambda: status(p) != psutil.STATUS_STOPPED or None, "the watchdog to continue the stopped process", 5)
        # retired in the ordinary way, it does nothing
        wd = c._watchdog_spawn([("group", os.getpgid(q.pid), ident(q))], [])
        os.kill(q.pid, signal.SIGSTOP)
        _until(lambda: status(q) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        c._watchdog_retire(wd)
        assert wd.poll() == 0
        time.sleep(0.3)
        assert status(q) == psutil.STATUS_STOPPED, "a retired watchdog fired"
        # a group is continued as a group
        wd = c._watchdog_spawn([("group", os.getpgid(q.pid), ident(q))], [], stopped=[("group", os.getpgid(q.pid))])
        wd.stdin.close()
        wd.wait(timeout=10)
        _until(lambda: status(q) != psutil.STATUS_STOPPED or None, "the watchdog to continue the stopped group", 5)
        # the coordinator keeps one for exactly what it is slowing, and none otherwise
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            c.heat_live = True
            jid = _own_job(c, sid, p)
            assert c._wd is None
            t = _fan_drive(c, 2500, _clock(), 3)
            wd = c._wd
            assert wd is not None and wd.poll() is None and c._wd_sig == ((("pid", p.pid, ident(p)),), (), ((p.pid, ident(p)),), ()), c._wd_sig
            c.heat_shutdown()
            assert c._wd is None and wd.poll() == 0, "the watchdog was not retired"
    finally:
        for x in (p, q):
            try:
                os.kill(x.pid, signal.SIGCONT)
            except OSError:
                pass
        _reap_kids()


def test_the_fan_monitor_is_started_read_and_restarted_at_most_once_a_minute():
    a = app_mod()
    assert core_mod.ALLOW_FANWATCH is False, "a test instance starts the fan monitor by itself"
    helper = os.path.join(TMP, "fake-fanwatch")
    starts = os.path.join(TMP, "fake-fanwatch.starts")
    with open(helper, "w") as f:
        f.write("#!%s\nimport json, sys, time\nopen(%r, 'a').write(sys.argv[1] + '\\n')\n"
                "print('garbage', flush=True)\n"
                "print(json.dumps({'ts': time.time(), 'fans': [{'rpm': 2222, 'min': 1200, 'max': 5777}], 'thermal': 'nominal'}), flush=True)\n"
                % (PY, starts))
    os.chmod(helper, 0o755)
    old = (a.FANWATCH, core_mod.ALLOW_FANWATCH)
    a.core.fans = None

    async def go():
        task = asyncio.ensure_future(a.loop_fanwatch())
        try:
            for _ in range(100):
                await asyncio.sleep(0.05)
                if a.core.fans is not None:
                    break
            await asyncio.sleep(0.5)                             # the helper has exited: no second start right away
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    try:
        _run(go())                                               # not allowed: nothing is started
        assert not os.path.exists(starts) and a.core.fans is None
        a.FANWATCH, core_mod.ALLOW_FANWATCH = helper, True
        _run(go())
        assert a.core.fans is not None and a.core.fans["fans"] == [{"rpm": 2222, "max": 5777}], a.core.fans
        assert open(starts).read().split() == [str(os.getpid())], "started %s" % open(starts).read().split()
        assert a.FANWATCH_RESTART_S >= 60
    finally:
        a.FANWATCH, core_mod.ALLOW_FANWATCH = old
        a.core.fans = None


# ---------------------------------------------------------------------------- privacy on wrappers
def test_private_on_a_wrapper_applies_to_every_child():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "public tab"})["tab_id"]
    c.set_health(tid, {"private": True, "health": [{"metric": "SECRET-HEALTH", "now": 1}, {"metric": "SECRET-HEALTH-2", "now": 2}]})
    assert all(h["private"] for h in c.tab(tid)["health"]), "a private health wrapper left its rows public"
    c.set_plan(tid, {"private": True, "plan": [{"step": "SECRET-PLAN"}, "SECRET-PLAN-2"]})
    c.set_facts(tid, {"private": True, "facts": [{"label": "SECRET-FACT", "value": 1}]})
    c.add_recap(tid, {"private": True, "items": [{"msg": "SECRET-RECAP"}, "SECRET-RECAP-2"]})
    c.add_recap(tid, {"items": [{"msg": "public recap"}, {"msg": "SECRET-RECAP-3", "private": True}]})
    text_ = snap_text(c)
    assert "SECRET" not in text_ and "public recap" in text_, [w for w in text_.split('"') if "SECRET" in w]
    # without the flag the children decide for themselves, as before
    c.set_health(tid, {"health": [{"metric": "open health", "now": 1}, {"metric": "SECRET-ROW", "now": 2, "private": True}]})
    c.set_plan(tid, {"plan": [{"step": "open step"}]})
    text_ = snap_text(c)
    assert "open health" in text_ and "open step" in text_ and "SECRET" not in text_
    # a metrics wrapper's owner is the owner of every metric in it that names none
    priv = c.register_session({"name": "priv", "private": True})["session_id"]
    ptab = c.create_tab({"session_id": sid, "title": "ptab", "private": True})["tab_id"]
    pjob = c.create_job({"session_id": sid, "backend": "mac", "label": "pjob", "private": True})["job_id"]
    for i, owner in enumerate(({"session_id": priv}, {"tab_id": ptab}, {"job_id": pjob})):
        c.add_metrics(dict(owner, metrics=[{"name": "loss", "run": "SECRET-RUN-%d" % i, "step": 1, "value": 1.0}]))
        row = c.db.one("SELECT * FROM metrics WHERE run=?", ("SECRET-RUN-%d" % i,))
        k = list(owner)[0]
        assert row[k] == owner[k] and row["private"], "the wrapper's %s was dropped: %s" % (k, dict(row))
    c.add_metrics({"session_id": priv, "metrics": [{"name": "loss", "run": "open-run", "step": 1, "value": 2.0, "session_id": sid}]})
    assert c.db.one("SELECT session_id FROM metrics WHERE run='open-run'")["session_id"] == sid, "a child's own owner was overridden"
    c.add_metrics({"name": "acc", "run": "single", "step": 1, "value": 0.5, "session_id": sid})     # one metric, no wrapper
    snap = c.public_snapshot()
    assert sorted(snap["metrics"]) == ["open-run|loss", "single|acc"], sorted(snap["metrics"])


def test_old_metric_rows_without_an_owner_are_withheld_while_anything_is_private():
    path = os.path.join(TMP, "old71.db")
    c = Core(DB(path))
    sid = c.register_session({"name": "pub"})["session_id"]
    c.db.insert("metrics", {"run": "OLD-OWNERLESS", "name": "loss", "step": 1, "value": 1.0, "private": 0, "created_at": time.time() - 9})
    c.add_metrics({"name": "loss", "run": "old-owned", "step": 1, "value": 1.0, "session_id": sid})
    c.db.x("DELETE FROM kv WHERE key='legacy_metrics_before'")   # as a database from an earlier version has it: no line yet
    c = Core(DB(path))                                           # the upgrade: the line is drawn at what is there now
    c.add_metrics({"name": "loss", "run": "new-ownerless", "step": 1, "value": 1.0})
    assert sorted(c.public_snapshot()["metrics"]) == ["OLD-OWNERLESS|loss", "new-ownerless|loss", "old-owned|loss"], \
        "with nothing private, nothing is withheld"
    c.register_session({"name": "priv", "private": True})
    got = sorted(c.public_snapshot()["metrics"])
    assert got == ["new-ownerless|loss", "old-owned|loss"], "an old batch whose owner can't be established is published: %s" % got
    assert sorted(Core(DB(path)).public_snapshot()["metrics"]) == got, "the line moved with a restart"
    assert "OLD-OWNERLESS|loss" in c.build_state()["metrics"], "withheld from the local dashboard too"


# ---------------------------------------------------------------------------- structured values
def test_credentials_inside_structured_values_are_redacted():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    c.upsert_panel({"panel_id": "stat", "tab_id": tid, "kind": "stat", "spec": {
        "label": "l", "value": {"cookie": "MARKER-1", "nested": [{"Password": "MARKER-2"}], "fine": "VISIBLE-1"}}})
    c.upsert_panel({"panel_id": "table", "tab_id": tid, "kind": "table", "spec": {
        "columns": ["a"], "rows": [[{"api_key": "MARKER-3", "x": "VISIBLE-2"}], [["deep", {"session": "MARKER-4"}]]]}})
    c.set_health(tid, [{"metric": "m", "now": {"token": "MARKER-5"}, "expected": [{"auth": "MARKER-6"}]}])
    c.set_facts(tid, [{"label": "f", "value": {"secret": "MARKER-7", "also": "VISIBLE-3"}}])
    c.add_baseline({"tab_id": tid, "metric": "acc", "value": {"bearer": "MARKER-8"}, "title": {"key": "MARKER-9"}})
    c.set_idea(tid, {"idea": {"passwd": "MARKER-10", "what": "VISIBLE-4"}})
    stored = json.dumps(c.build_state())
    assert "MARKER" not in stored, "kept on write: %s" % sorted(set(w for w in stored.replace("\\\\", "").split('"') if "MARKER" in w))[:5]
    text_ = snap_text(c)
    assert "MARKER" not in text_
    for i in (1, 2, 3, 4):
        assert "VISIBLE-%d" % i in text_, "VISIBLE-%d is gone too" % i
    # values stored by an earlier version are already text: the same protection when they are published
    c.db.update("panels", "panel_id", "stat", {"spec": {"label": "l", "value": json.dumps({"cookie": "OLD-1", "n": {"Token": "OLD-2"}, "ok": "KEPT-1"})}})
    c.db.update("tabs", "id", tid, {"facts": [{"label": "f", "value": '{"session": "OLD-3", "list": [{"auth": "OLD-4"}]}', "source": "claude"},
                                              {"label": "cut", "value": '{"cookie": "OLD-5", "long": "' + "x" * 50, "source": "claude"}]})
    c.db.update("tabs", "id", tid, {"health": [{"metric": "m", "now": 'see {"key": "OLD-6"} here', "verdict": "watch"}]})
    text_ = snap_text(c)
    assert "OLD-" not in text_ and "KEPT-1" in text_, sorted(set(w for w in text_.replace("\\\\", "").split('"') if "OLD-" in w))[:5]
    # plain text and numbers are left alone
    c.set_facts(tid, [{"label": "plain", "value": "the key idea: a cookie cutter"}, {"label": "n", "value": 3.5}])
    text_ = snap_text(c)
    assert "the key idea: a cookie cutter" in text_ and "3.5" in text_


# ---------------------------------------------------------------------------- events and private capacity
def test_public_events_never_quote_private_capacity():
    waits = lambda c, jid: c.db.q("SELECT msg, private FROM events WHERE job_id=? AND msg LIKE '%will be relaunched%' ORDER BY id", (jid,))  # noqa
    # a public Kaggle job whose GPU lease is blocked by a private quota report
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 1, "weekly_quota_left_h": 0.7, "private": True})
    c.request_resume(jid)
    c.schedule()
    assert c.db.one("SELECT reason FROM leases WHERE job_id=? AND status='queued'", (jid,))["reason"].startswith("Kaggle weekly GPU quota too low (0.7 h")
    ev = waits(c, jid)
    public = [e["msg"] for e in ev if not e["private"]]
    assert len(public) == 1 and "0.7" not in public[0] and "quota" not in public[0] and "waiting for resources" in public[0], public
    assert [e for e in ev if e["private"] and "0.7 h left" in e["msg"]], "the details are lost for the local dashboard too"
    text_ = snap_text(c)
    assert "0.7 h" not in text_ and "quota too low" not in text_, "the public snapshot quotes a private quota"
    # ...also when the report is private through its session, and when a private reservation is what counts
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    psid = c.register_session({"name": "p", "private": True})["session_id"]
    c.set_capacity({"session_id": psid, "backend": "kaggle", "gpu_count": 1, "weekly_quota_left_h": 0.7})
    c.request_resume(jid)
    assert all("0.7" not in e["msg"] for e in waits(c, jid) if not e["private"]) and "0.7 h" not in snap_text(c)
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 2, "weekly_quota_left_h": 3.0})
    held = c.request_lease({"session_id": sid, "backend": "kaggle", "gpu": True, "est_minutes": 150, "private": True})
    assert held["status"] == "granted"
    c.request_resume(jid)
    assert "reserved" in c.db.one("SELECT reason FROM leases WHERE job_id=? AND status='queued'", (jid,))["reason"]
    assert all("reserved" not in e["msg"] and "3.0" not in e["msg"] for e in waits(c, jid) if not e["private"]), waits(c, jid)
    # nothing private: the reason is said, as before
    c = mk()
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 1, "weekly_quota_left_h": 0.7})
    c.request_resume(jid)
    ev = waits(c, jid)
    assert len(ev) == 1 and not ev[0]["private"] and "0.7 h left" in ev[0]["msg"], ev
    # a grant: how much room is left depends on every lease that counted
    c = mk()
    c.guard_tick(sample(avail=30))
    sid = c.register_session({"name": "pub"})["session_id"]
    grants = lambda: [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE msg LIKE 'Lease granted%' AND private=0 ORDER BY id")]  # noqa
    c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 2, "cpu_cores": 1})
    assert "to spare" in grants()[-1]
    c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 7, "cpu_cores": 1, "private": True})
    c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 2, "cpu_cores": 1})
    assert len(grants()) == 2 and "to spare" not in grants()[-1] and "GB" not in grants()[-1], grants()
    # lines of this kind written by an earlier version are withheld
    path = os.path.join(TMP, "old73.db")
    c = Core(DB(path))
    sid = c.register_session({"name": "pub"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "kaggle", "label": "old job"})["job_id"]
    c.event("'old job' will be relaunched from its last checkpoint; waiting: its lease is queued (Kaggle weekly GPU quota too low (1.5 h left))",
            session_id=sid, job_id=jid)
    c.db.x("DELETE FROM kv WHERE key='quoted_events_before'")
    c = Core(DB(path))
    c.event("'old job' is running", session_id=sid, job_id=jid)
    text_ = snap_text(c)
    assert "1.5 h left" not in text_ and "'old job' is running" in text_


# ---------------------------------------------------------------------------- the RAM a lease stands for
def test_an_unmeasured_reservation_stays_charged_until_release():
    def setup(job=True):
        c = mk()
        c.guard_tick(sample(avail=24.0))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "a"})["job_id"] if job else None
        a = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})["lease_id"]
        assert _lease_status(c, a) == "granted"
        return c, sid, jid, a
    ask = lambda c, sid: c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})  # noqa
    age = lambda c, lid, s: c.db.x("UPDATE leases SET granted_at=? WHERE id=?", (time.time() - s, lid))      # noqa
    # 24 GB available, 8 GB headroom, 14 GB granted to a job nobody can measure, 30 minutes on
    for seconds in (31 * 60, 5 * 3600, 3 * 86400):
        c, sid, jid, a = setup()
        age(c, a, seconds)
        b = ask(c, sid)
        assert b["status"] == "queued", "the same 14 GB were promised twice after %d min: %s" % (seconds / 60, b)
        c.release_lease(a)                                       # released: now it fits
        assert _lease_status(c, b["lease_id"]) == "granted"
    # a lease without a job: nothing can report, so until it is released
    c, sid, jid, a = setup(job=False)
    age(c, a, 5 * 3600)
    assert ask(c, sid)["status"] == "queued"
    # (the job's reports change nothing about it either)


# ---------------------------------------------------------------------------- warm paused cloud jobs
def test_a_paused_cloud_job_whose_runtime_died_is_noticed():
    for backend in ("colab", "kaggle"):
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": backend, "label": "warm", "resume_cmd": "user/notebook"})["job_id"]
        c.progress(jid, {"step": 5}, via_relay=True)
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": backend, "gpu": True})["lease_id"]
        c.request_pause(jid, "user")
        c.report_state(jid, {"state": "paused", "reason": "user"}, via_relay=True)      # paused in memory, runtime kept warm
        j = c.job(jid)
        assert (j["state"], j["released"], j["exited"]) == ("paused", False, False) and _lease_status(c, lid) == "granted"
        # while it keeps polling (mlp.py reports "paused" every minute) nothing happens
        _aged(c, jid, 60)
        _drained(c), _drained(c)
        c.progress(jid, {"paused": True}, via_relay=True)
        c.check_jobs()
        assert not c.job(jid)["presumed_gone"] and _lease_status(c, lid) == "granted"
        # an hour of silence with working drains: the runtime is gone
        _aged(c, jid, 60)
        c.drains_ok = 0
        c.check_jobs()
        assert not c.job(jid)["presumed_gone"], "judged before two complete drains"
        _drained(c), _drained(c)
        c.mac_awake = False
        c.check_jobs()
        assert not c.job(jid)["presumed_gone"], "judged while the Mac sleeps"
        c.mac_awake = True
        c.heartbeat(sid, {})
        c.check_jobs()
        j = c.job(jid)
        assert j["presumed_gone"] and j["released"] and j["exited"], "a dead warm-paused %s job is never noticed" % backend
        assert (j["state"], j["desired"], j["reason"]) == ("paused", "paused", "user"), "the user's hold was lost: %s" % ((j["state"], j["desired"], j["reason"]),)
        assert _lease_status(c, lid) == "released", "its lease is held for good"
        n = len(c.db.q("SELECT id FROM events WHERE job_id=?", (jid,)))
        c.check_jobs()
        assert len(c.db.q("SELECT id FROM events WHERE job_id=?", (jid,))) == n, "said again on every check"
        # Resume relaunches it
        c.request_resume(jid)
        j = c.job(jid)
        if backend == "colab":
            assert j["state"] == "needs_relaunch" and [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]
        else:
            c.schedule()
            assert c.job(jid)["state"] == "resuming" and (jid in c.pending_kaggle or c.job(jid)["relaunch_wait"])
        # and if it was there after all, its next report takes the marks back
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": backend, "label": "back"})["job_id"]
        c.progress(jid, {"step": 5}, via_relay=True)
        c.request_pause(jid, "user")
        c.report_state(jid, {"state": "paused", "reason": "user"}, via_relay=True)
        _aged(c, jid, 60)
        _drained(c), _drained(c)
        c.check_jobs()
        assert c.job(jid)["presumed_gone"]
        c.progress(jid, {"paused": True}, via_relay=True)
        j = c.job(jid)
        assert not j["presumed_gone"] and not j["released"] and (j["state"], j["desired"]) == ("paused", "paused"), dict(j)


# ---------------------------------------------------------------------------- queued cloud jobs
def test_a_cloud_job_waiting_for_its_lease_is_not_silent():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 0})
    jid = c.create_job({"session_id": sid, "backend": "kaggle", "label": "queued", "resume_cmd": "user/notebook"})["job_id"]
    l = c.request_lease({"session_id": sid, "job_id": jid, "backend": "kaggle", "gpu": True})
    assert l["status"] == "queued"
    _aged(c, jid, 120)
    _drained(c), _drained(c)
    c.heartbeat(sid, {})
    c.check_jobs()
    j = c.job(jid)
    assert j["state"] == "running" and not j["presumed_gone"], "a job that waits for its lease, as it should, was marked %s" % j["state"]
    assert _lease_status(c, l["lease_id"]) == "queued", "and lost its place in the line"
    # the deadline starts when the lease is granted
    c.set_capacity({"session_id": sid, "backend": "kaggle", "gpu_count": 1})
    c.schedule()
    assert _lease_status(c, l["lease_id"]) == "granted"
    c.check_jobs()
    assert c.job(jid)["state"] == "running", "silent since before the grant"
    c.db.x("UPDATE leases SET granted_at=? WHERE id=?", (time.time() - 9 * 60, l["lease_id"]))
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    c.db.x("UPDATE leases SET granted_at=? WHERE id=?", (time.time() - 11 * 60, l["lease_id"]))
    c.check_jobs()
    j = c.job(jid)
    assert j["state"] == "needs_relaunch" and j["presumed_gone"], "granted 11 minutes ago and never heard of: %s" % j["state"]
    # a job without any lease is judged as before
    c = mk()
    c.guard_tick(sample())
    jid = c.create_job({"backend": "colab", "label": "no lease"})["job_id"]
    c.progress(jid, {"step": 1}, via_relay=True)
    _aged(c, jid, 60)
    _drained(c), _drained(c)
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch"


# ---------------------------------------------------------------------------- drain counts, bad rows
def test_a_drain_with_failed_reads_is_not_a_complete_pass():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "fail77"})["job_id"]
    for old in (False, True):
        r = _DrainRelay(a, old=old)
        failed = [1]
        inner = a.http_json
        a.http_json = lambda method, url, payload=None, token=None, timeout=20: (
            inner(method, url, payload, token, timeout) if "ack" in (payload or {})
            else dict(inner(method, url, payload, token, timeout), failed=failed[0]))
        try:
            c.drains_ok = 1
            r.post(jid, {"kind": "progress", "step": 3 + int(old)})
            _run(a.relay_drain())
            assert c.job(jid)["step"] == 3 + int(old), "what was read is applied all the same"
            assert c.drains_ok == 0, "a drain in which the relay could not read %d job(s) counted as a complete pass (old relay: %s)" % (failed[0], old)
            failed[0] = 0
            _run(a.relay_drain())
            _run(a.relay_drain())
            assert c.drains_ok == 2
        finally:
            r.close()
    c.cancel(jid)
    c.report_state(jid, {"state": "finished", "end_reason": "cancelled"}, via_relay=True)


def test_a_bad_row_is_set_aside_and_the_rest_is_kept():
    c = mk()
    jid = c.create_job({"backend": "kaggle", "label": "bad77"})["job_id"]
    t = time.time()
    rows = lambda: [r["step"] for r in c.db.q("SELECT step FROM metrics WHERE job_id=? ORDER BY step", (jid,))]  # noqa
    aside = lambda: c.db.q("SELECT * FROM quarantine WHERE job_id=? ORDER BY id", (jid,))  # noqa
    mixed = {"kind": "metrics", "seq": 1, "received_at": t,
             "metrics": [_m("loss", 1), dict(_m("loss", 2), version={"not": "a version"}), _m("loss", 3)]}
    assert c.apply_relay_items(jid, [mixed, {"kind": "metrics", "seq": 2, "received_at": t, "metrics": [_m("loss", 4)]}], "m") is True
    assert rows() == [1, 3, 4], "one bad row took the good ones of its item with it: %s" % rows()
    q = aside()
    assert len(q) == 1 and q[0]["kind"] == "metric" and '"step": 2' in q[0]["item"] and q[0]["error"], [dict(x) for x in q]
    assert c.job(jid)["relay_seq"]["m"] == 2, "not marked as applied: it would be fetched again for ever"
    assert c.apply_relay_items(jid, [mixed], "m") is True and rows() == [1, 3, 4] and len(aside()) == 1, "applied or set aside twice"
    # a whole item that cannot be applied: set aside, counted, and the next one is applied
    bad = {"kind": "progress", "seq": 5, "received_at": t, "step": 10 ** 30}
    assert c.apply_relay_items(jid, [bad, {"kind": "progress", "seq": 6, "received_at": t, "step": 7}], "p") is True
    assert c.job(jid)["step"] == 7 and c.job(jid)["relay_seq"]["p"] == 6
    q = aside()
    assert len(q) == 2 and q[1]["kind"] == "progress" and "1000000000000000000000000000000" in q[1]["item"], [dict(x) for x in q]
    assert c.build_state()["server"]["relay_quarantined"] == 2
    assert c.db.q("SELECT id FROM events WHERE job_id=? AND level='warn' AND msg LIKE '%set aside%'", (jid,)), "nobody is told"
    assert "quarantine" not in snap_text(c) and "set aside" not in json.dumps(c.public_snapshot()["flags"])
    # a database error is not a bad row: nothing is set aside, nothing may be acknowledged
    import sqlite3
    orig = c.insert_metric
    c.insert_metric = lambda m: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error"))
    try:
        assert c.apply_relay_items(jid, [{"kind": "metrics", "seq": 9, "received_at": t, "metrics": [_m("loss", 9)]}], "m") is False
    finally:
        c.insert_metric = orig
    assert len(aside()) == 2 and c.job(jid)["relay_seq"]["m"] == 2
    # what was set aside is kept for 30 days
    c.db.x("UPDATE quarantine SET created_at=? WHERE id=?", (time.time() - 31 * 86400, q[0]["id"]))
    assert c.housekeeping(force=True)["quarantine"] == 1 and len(aside()) == 1


# ---------------------------------------------------------------------------- relaunch safety
def test_resume_of_a_job_that_was_only_taken_to_be_gone_does_not_start_a_second_copy():
    try:
        def ghost(live):
            c = mk()
            c.guard_tick(sample())
            d = os.path.join(TMP, "ghost78")
            os.makedirs(d, exist_ok=True)
            sid = c.register_session({"name": "s", "cwd": d})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "ghost", "resume_cmd": _py(PLAIN)})["job_id"]
            c.progress(jid, {"step": 4})
            _stale(c, sid, 25)
            _aged(c, jid, 26 * 60)
            c.started_at = c.last_wake_at = time.time() - 30 * 3600
            c.check_jobs()
            j = c.job(jid)
            assert j["state"] == "needs_relaunch" and j["presumed_gone"] and not j["pid"]
            if live:
                c.heartbeat(sid, {})
            return c, sid, jid
        # its session is there: it is asked to relaunch (it can see whether the old run still exists)
        c, sid, jid = ghost(True)
        c.request_resume(jid)
        c.schedule()
        assert _adopt(c) == 0, "resume_cmd was started although nothing proves that the first copy has stopped"
        j = c.job(jid)
        cmds = [x for x in c.heartbeat(sid, {})["commands"] if x.get("kind") == "relaunch"]
        assert (j["state"], j["desired"]) == ("needs_relaunch", "running") and len(cmds) == 1 and cmds[0]["job_id"] == jid, (j["state"], cmds)
        # nobody is there: the first Resume asks, the second one starts it
        c, sid, jid = ghost(False)
        c.request_resume(jid)
        c.schedule()
        j = c.job(jid)
        assert _adopt(c) == 0 and j["state"] == "needs_relaunch" and j["reason"] == "confirm the old run has stopped", (j["state"], j["reason"])
        assert c.db.q("SELECT id FROM events WHERE job_id=? AND msg LIKE '%press Resume again%'", (jid,))
        c.request_resume(jid)
        c.schedule()
        j = c.job(jid)
        assert _adopt(c) == 1 and j["state"] == "resuming" and j["reason"] is None and not j["presumed_gone"], (j["state"], j["reason"])
        # a job whose process is known to be dead is relaunched at once, as before
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s", "cwd": TMP})["session_id"]
        jid, _l = _crashed_job(c, sid, "dead for sure")
        c.request_resume(jid)
        c.schedule()
        assert _adopt(c) == 1
        # a user Pause that completed because nobody was there leaves such a job too
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s", "cwd": TMP})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "paused ghost", "resume_cmd": _py(PLAIN)})["job_id"]
        c.progress(jid, {"step": 1})
        _stale(c, sid)
        c.request_pause(jid, "user")
        c.request_resume(jid)
        assert _adopt(c) == 0 and c.job(jid)["reason"] == "confirm the old run has stopped" and c.job(jid)["desired"] == "paused"
        c.request_resume(jid)
        c.schedule()
        assert _adopt(c) == 1
    finally:
        _reap_kids()


def test_a_kaggle_re_push_gets_30_minutes_for_its_first_report():
    c = mk()
    c.guard_tick(sample())
    sid, jid, lid = _kaggle_with_gpu_lease(c)
    c.request_resume(jid)
    c.schedule()
    assert jid in c.pending_kaggle
    c.pending_kaggle.discard(jid)                                # the push went out...
    new = c.job(jid)["relaunch_lease"]
    for minutes, gone in ((11, False), (29, False), (31, True)):
        t = time.time() - minutes * 60
        c.db.x("UPDATE jobs SET dispatched_gen=launch_gen, last_progress_at=?, running_since=?, created_at=? WHERE id=?", (t, t, t - 9, jid))
        c.db.x("UPDATE leases SET granted_at=? WHERE id=?", (t, new))
        c.db.x("UPDATE sessions SET last_heartbeat=? WHERE id=?", (time.time() - 3600, sid))       # (its session has gone quiet)
        c.started_at = c.last_wake_at = time.time() - 7200
        _drained(c), _drained(c)
        c.check_jobs()
        c.reap()
        j = c.job(jid)
        assert (j["state"] == "needs_relaunch") == gone, "%d minutes after the push: %s" % (minutes, j["state"])
        assert (_lease_status(c, new) == "released") == gone, "%d minutes after the push its lease is %s" % (minutes, _lease_status(c, new))


def test_a_relaunch_runs_in_the_jobs_own_launch_directory():
    import psutil
    try:
        c = mk()
        c.guard_tick(sample())
        d_job, d_ses = os.path.join(TMP, "cwd78-job"), os.path.join(TMP, "cwd78-session")
        os.makedirs(d_job), os.makedirs(d_ses)
        ck = os.path.join(TMP, "cwd78-ckpt")
        os.makedirs(ck)
        where = lambda jid: os.path.realpath(psutil.Process(c.job(jid)["pid"]).cwd())  # noqa
        sid = c.register_session({"name": "s", "cwd": d_ses})["session_id"]
        # the job's own launch directory first...
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "own", "pid": 999999, "resume_cmd": _py(PLAIN),
                            "cwd": d_job, "checkpoint_dir": ck})["job_id"]
        assert c.job(jid)["cwd"] == d_job and "cwd78" not in snap_text(c)
        c.db.update("jobs", "id", jid, {"reported": 1})
        c.check_jobs()
        c.request_resume(jid)
        c.schedule()
        assert _adopt(c) == 1 and where(jid) == os.path.realpath(d_job), "started in %s" % where(jid)
        # ...then its session's
        j2 = c.create_job({"session_id": sid, "backend": "mac", "label": "ses", "pid": 999998, "resume_cmd": _py(PLAIN),
                           "checkpoint_dir": ck})["job_id"]
        c.db.update("jobs", "id", j2, {"reported": 1})
        c.check_jobs()
        c.request_resume(j2)
        c.schedule()
        assert _adopt(c) == 2 and where(j2) == os.path.realpath(d_ses)
        # neither is on record (a sessionless helper, an old job): never the checkpoint folder, never the home folder
        j3 = c.create_job({"backend": "mac", "label": "nowhere", "pid": 999997, "resume_cmd": _py(PLAIN), "checkpoint_dir": ck})["job_id"]
        c.db.update("jobs", "id", j3, {"reported": 1})
        c.check_jobs()
        c.request_resume(j3)
        c.schedule()
        j = c.job(j3)
        assert _adopt(c) == 2, "started somewhere although no launch directory is known"
        assert j["state"] == "needs_relaunch" and "working directory" in (j["reason"] or ""), (j["state"], j["reason"])
        # an attach records it (mlp.py sends os.getcwd() with its first report), a relayed report never does
        p, _ = _child()
        c.report_state(j3, {"state": "running", "pid": p.pid, "self_pid": True, "cwd": d_job})
        assert c.job(j3)["cwd"] == d_job
        j4 = c.create_job({"backend": "colab", "label": "cloud", "cwd": "/content"})["job_id"]
        c.report_state(j4, {"state": "running", "cwd": "/somewhere/else"}, via_relay=True)
        assert c.job(j4)["cwd"] == "/content"
        for junk in ("relative/dir", 7, {"a": 1}, "x" * 5000):
            assert c.job(c.create_job({"backend": "mac", "label": "junk", "cwd": junk})["job_id"])["cwd"] is None, junk
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- expected step, fresh start, Kaggle slug
def test_the_control_doc_carries_the_expected_step_and_a_fresh_start_needs_the_user():
    for backend in ("kaggle", "mac"):
        relay = backend != "mac"
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": backend, "label": "lost-%s" % backend})["job_id"]
        doc = lambda: c.relay_control_doc(c.job(jid)) if relay else c.control(c.job(jid))  # noqa
        assert doc()["expected_step"] == 0 and doc()["fresh_start"] is False, doc()
        for step, secs in ((1000, 500.0), (3000, 1500.0)):
            c.progress(jid, {"step": step, "compute_s": secs}, via_relay=relay)
        assert doc()["expected_step"] == 3000
        # the relaunch found nothing: it is held, and the last known step is kept
        c.relay_dirty.clear()
        first = {"step": 0, "resumed_from_step": 0}
        ctl = c.progress(jid, dict(first, state="running") if relay else first, via_relay=relay)
        j = c.job(jid)
        assert (j["state"], j["desired"]) == ("paused", "paused") and j["reason"] == "no checkpoint found; press Resume to start fresh", \
            "a relaunch that lost its checkpoint trains on from step 0: %s" % ((j["state"], j["desired"], j["reason"]),)
        assert ctl["desired"] == "paused" and j["step"] == 3000 and doc()["expected_step"] == 3000 and doc()["fresh_start"] is False
        assert (jid in c.relay_dirty) == relay
        errs = c.db.q("SELECT msg FROM events WHERE job_id=? AND level='error'", (jid,))
        assert len(_flags(c, jid, "resume")) == 1 and any("Resume" in e["msg"] and "step 0" in e["msg"] for e in errs), errs
        c.progress(jid, first, via_relay=relay)                  # said again (the held process reports): nothing new
        assert len(c.db.q("SELECT msg FROM events WHERE job_id=? AND level='error'", (jid,))) == len(errs)
        c.progress(jid, {"step": 0, "paused": True}, via_relay=relay)       # while it is held, its step 0 changes nothing
        assert c.job(jid)["step"] == 3000 and doc()["expected_step"] == 3000, "the held job's own reports lowered the expected step"
        c.on_wake("test")
        assert c.job(jid)["desired"] == "paused", "resumed by itself"
        # the second Resume is the user's word: fresh_start goes out with the control doc
        ctl = c.request_resume(jid)
        assert doc()["fresh_start"] is True and doc()["desired"] == "running" and c.job(jid)["reason"] is None, doc()
        if not relay:
            assert ctl["fresh_start"] is True
        c.progress(jid, dict(first, state="running"), via_relay=relay)      # it starts over: no hold, no new flag
        c.progress(jid, {"step": 5, "state": "running"}, via_relay=relay)
        j = c.job(jid)
        assert (j["state"], j["step"]) == ("running", 5) and doc()["fresh_start"] is True, (j["state"], j["step"])
        c.progress(jid, {"step": 9, "last_checkpoint_at": time.time()}, via_relay=relay)
        assert doc()["fresh_start"] is False and doc()["expected_step"] == 9, "fresh_start outlives the first new checkpoint"
    # a first start, a resume from a real checkpoint and a job the user restarted after it had finished: no hold
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "ok"})["job_id"]
    c.progress(jid, {"step": 0, "resumed_from_step": 0})
    c.progress(jid, {"step": 500})
    c.progress(jid, {"step": 480, "resumed_from_step": 480})
    assert c.job(jid)["state"] == "running" and c.job(jid)["step"] == 480
    c.report_state(jid, {"state": "finished"})
    c.report_state(jid, {"state": "running"})
    c.progress(jid, {"step": 0, "resumed_from_step": 0})
    assert c.job(jid)["state"] == "running" and not c.job(jid)["fresh_pending"], "a run started again from scratch is held"
    # a cloud job's control doc at the relay follows its step (it is what a relaunch will read)
    c = mk()
    jid = c.create_job({"backend": "colab", "label": "moves"})["job_id"]
    c.relay_dirty.clear()
    c.progress(jid, {"step": 10}, via_relay=True)
    assert jid in c.relay_dirty
    c.relay_dirty.clear()
    c.progress(jid, {"step": 11}, via_relay=True)
    assert jid not in c.relay_dirty, "pushed on every step"
    c._doc_step[jid] = (10, time.time() - 700)
    c.progress(jid, {"step": 12}, via_relay=True)
    assert jid in c.relay_dirty


def test_a_kaggle_jobs_control_doc_names_its_notebook():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    slug = c.create_job({"session_id": sid, "backend": "kaggle", "label": "by slug", "resume_cmd": "someuser/my-notebook"})["job_id"]
    assert c.relay_control_doc(c.job(slug))["kaggle_slug"] == "someuser/my-notebook"
    folder = os.path.join(TMP, "nb79")
    os.makedirs(folder)
    byf = c.create_job({"session_id": sid, "backend": "kaggle", "label": "by folder", "resume_cmd": "kaggle kernels push -p %s" % folder})["job_id"]
    assert "kaggle_slug" not in c.relay_control_doc(c.job(byf)), "a slug although the folder has no kernel-metadata.json"
    with open(os.path.join(folder, "kernel-metadata.json"), "w") as f:
        json.dump({"id": "someuser/from-metadata", "title": "x"}, f)
    assert c.relay_control_doc(c.job(byf))["kaggle_slug"] == "someuser/from-metadata"
    with open(os.path.join(folder, "kernel-metadata.json"), "w") as f:
        json.dump({"id": "../../etc/passwd"}, f)
    assert "kaggle_slug" not in c.relay_control_doc(c.job(byf)), "anything is passed on as a slug"
    for cmd, backend in ((None, "kaggle"), ("not a notebook at all", "kaggle"), ("someuser/my-notebook", "colab")):
        j = c.create_job({"session_id": sid, "backend": backend, "label": "none", "resume_cmd": cmd})["job_id"]
        assert "kaggle_slug" not in c.relay_control_doc(c.job(j)), (cmd, backend)
    mac = c.create_job({"session_id": sid, "backend": "mac", "label": "mac"})["job_id"]
    assert "kaggle_slug" not in c.control(c.job(mac))
    text_ = snap_text(c)
    assert "kaggle_slug" not in text_ and "my-notebook" not in text_ and "from-metadata" not in text_


# ---------------------------------------------------------------------------- smaller cases
def test_the_scrubber_stays_fast_on_long_text():
    c = mk()
    for name, s in (("word characters", "a" * 20000), ("dotted words", "ab." * 7000), ("near emails", "a@" * 10000),
                    ("mixed", ("Run42 loss=0.5 lr.3e-4 x_y-z " * 800)), ("token characters", "aB3_" * 6000)):
        t0 = time.time()
        c.scrub(s)
        dt = time.time() - t0
        assert dt < 0.25, "scrubbing 20k %s took %.2f s" % (name, dt)
    for mail in ("someone@example.org", "first.last+tag@sub.example.co.uk", "x_y-z@host-1.io"):
        assert c.scrub("write to %s today" % mail) == "write to [email] today", c.scrub("write to %s today" % mail)
    assert c.scrub("a" * 300 + "@example.org") == "[email]"
    assert c.scrub("loss@step 5 and 3 @ 4") == "loss@step 5 and 3 @ 4"


def test_undelivered_outbox_rows_of_sessions_long_gone_are_purged():
    c = mk()
    day = 86400
    ids = {}
    for name, fields in (("active", {}), ("stale-new", {"status": "stale", "last_heartbeat": time.time() - 3 * day}),
                         ("stale-old", {"status": "stale", "last_heartbeat": time.time() - 15 * day}),
                         ("ended-new", {"status": "ended", "ended_at": time.time() - 3 * day}),
                         ("ended-old", {"status": "ended", "ended_at": time.time() - 15 * day})):
        sid = ids[name] = c.register_session({"name": name})["session_id"]
        c.add_note(sid, "for %s" % name)
        c.db.update("sessions", "id", sid, fields)
    c.db.x("UPDATE outbox SET created_at=?", (time.time() - 20 * day,))
    n = c.housekeeping(force=True)
    left = sorted(r["session_id"] for r in c.db.q("SELECT session_id FROM outbox WHERE delivered_at IS NULL"))
    assert left == sorted(ids[k] for k in ("active", "stale-new", "ended-new")), \
        "left: %s" % sorted(k for k, v in ids.items() if v in left)
    assert n["outbox"] == 2, n
    c.db.x("UPDATE outbox SET created_at=?", (time.time() - 10 * day,))        # (a row itself younger than 14 days stays)
    c.db.x("UPDATE sessions SET status='ended', ended_at=? WHERE id=?", (time.time() - 15 * day, ids["ended-new"]))
    assert c.housekeeping(force=True)["outbox"] == 0


def test_deeply_nested_json_is_a_400():
    U = instance()
    hdr = {"Content-Type": "application/json"}
    for depth in (5000, 200):
        for body in ("[" * depth + "]" * depth, '{"a":' * depth + "1" + "}" * depth, '{"metrics": ' + "[" * depth + "]" * depth + "}"):
            for path in ("/metrics", "/events", "/panels"):
                r = requests.post(U + path, data=body, headers=hdr, timeout=15)
                assert r.status_code == 400, "depth %d on %s: %d %s" % (depth, path, r.status_code, r.text[:100])
                assert "nested" in r.json()["error"], r.text[:200]
    sid = api("POST", "/sessions", {"name": "s"})["session_id"]
    deep_ok = {"panel_id": "deep-ok", "kind": "table", "spec": {"columns": ["a"], "rows": [[[[[1]]]]]}}
    api("POST", "/panels", deep_ok)                              # ordinary nesting is fine
    assert requests.get(U + "/health", timeout=5).text == "ok"


def test_scrubber_additions():
    c = mk()
    s = lambda t: c.scrub(t)  # noqa
    for text_, gone in (('login with password "hunter2-x" then', "hunter2"), ("use secret 'S3cr3t-Value' here", "S3cr3t"),
                        ('PASSWD "pw-1234"', "pw-1234")):
        assert gone not in s(text_) and "[secret]" in s(text_), s(text_)
    assert s('the token "[CLS]" is prepended, the password is not here') == 'the token "[CLS]" is prepended, the password is not here'
    for path in ("/nix/store/abc123-python/bin/python", "/proc/1234/environ", r"D:\data\runs\exp1\model.pt", "E:/datasets/imagenet/train",
                 r"c:\Projects\secret-thing\run.py", r"D:\\data\\runs"):
        out = s("see %s for it" % path)
        assert out == "see [path] for it", (path, out)
    assert s("ratio a:b and time 12:30, C: drive, x:/") == "ratio a:b and time 12:30, C: drive, x:/"
    assert s("https://example.org/a:/b and gs://bucket/x") == "https://example.org/a:/b and gs://bucket/x"
    for hook in ("https://hooks.slack.com/services/T01ABCDEF/B02GHIJKL/abcdefGHIJKL0123456789xx",
                 "https://discord.com/api/webhooks/123456789012345678/AbCdEf-GhIjKl_MnOpQr",
                 "https://discordapp.com/api/webhooks/1234/xyz", "https://hooks.slack.com/workflows/T01/A02/333/abc"):
        out = s("posted to %s." % hook)
        assert "hooks" not in out and "T01" not in out and "AbCdEf" not in out and "[secret]" in out, out
    # opaque tokens: 32+ characters with upper case, lower case and digits, no spaces
    import secrets as sec
    import string
    alphabet = string.ascii_letters + string.digits
    missed = 0
    for i in range(300):
        tok = "".join(sec.choice(alphabet + "-_") for _ in range(32 + i % 20))
        if not (any(ch.isupper() for ch in tok) and any(ch.islower() for ch in tok) and any(ch.isdigit() for ch in tok)):
            continue
        out = s("key is %s ok" % tok)
        missed += tok in out
    assert missed <= 60, "%d of 300 random tokens got through" % missed
    assert s("x 7Hq9ZpL2mWv4Rt8Yb3Nc6Xd1Fg5Jk0Sa y") == "x [secret] y"
    for keep in ("ResNet50-ImageNet-bs256-cosine-warmup5-finetuned", "vit_base_patch16_224_in21k_ft_in1k_seed0_run12",
                 "z" * 40, "A1" * 9, "0123456789" * 4 + "xyz", "MyVeryLongExperimentNameNumber2WithDetails",
                 "https://colab.research.google.com/drive/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456",
                 "https://huggingface.co/Org/Some-Model-Name-V2-With-A-Long-Name-2024-Abc"):
        assert s("see %s now" % keep) == "see %s now" % keep, s("see %s now" % keep)
    assert s("0123456789abcdef0123456789ABCDEF") == "[secret]"      # (hex, as before)


def test_the_slices_run_in_a_thread_of_their_own_and_end_with_everything_continued():
    """With this test's own process and real signals: app.throttle_kick starts the slicing thread only
    when there is a plan, the thread is not the main (event loop) thread, and heat_stop (shutdown and
    atexit) returns with the thread finished and the process running."""
    import psutil
    a = app_mod()
    c = a.core
    p, _ = _child()
    old = (c.throttle_plan, dict(c._throttled), a._throttler["thread"])
    seen = []
    real = c.throttle_cycle
    c.throttle_cycle = lambda *x, **kw: (seen.append(threading.current_thread() is threading.main_thread()), real(*x, **kw))[1]
    status = lambda: psutil.Process(p.pid).status()              # noqa
    try:
        a.throttle_kick()
        assert a._throttler["thread"] is None or not a._throttler["thread"].is_alive(), "a thread although nothing is slowed"
        c.throttle_plan = (0.5, (("pid", p.pid, core_mod.proc_started(p.pid)),))
        a.throttle_kick()
        t = a._throttler["thread"]
        assert t is not None and t.is_alive() and t.daemon
        a.throttle_kick()
        assert a._throttler["thread"] is t, "a second thread for the same plan"
        _until(lambda: status() == psutil.STATUS_STOPPED or None, "the process to be stopped in a slice", 5)
        _until(lambda: status() != psutil.STATUS_STOPPED or None, "the process to be continued", 5)
        _until(lambda: status() == psutil.STATUS_STOPPED or None, "the next slice", 5)
        a.heat_stop()                                            # in the middle of a slice
        assert not t.is_alive(), "the thread outlives the shutdown"
        assert status() != psutil.STATUS_STOPPED, "left stopped at shutdown"
        assert seen and not any(seen), "slices ran on the main thread"
        assert c.throttle_plan is None
    finally:
        c.throttle_cycle = real
        c.throttle_plan = None
        c._throttled.clear()
        c._throttled.update(old[1])
        try:
            import signal
            os.kill(p.pid, signal.SIGCONT)                       # this test's own child, whatever happened above
        except OSError:
            pass
        _reap_kids()


def test_a_relaunch_after_a_heat_pause_says_nothing_about_fans_in_public():
    try:
        with _Heat() as h:
            c, sid = _heat_core("balanced", max_mac_jobs=1)
            d = os.path.join(TMP, "heat-relaunch")
            os.makedirs(d, exist_ok=True)
            tid = c.create_tab({"session_id": sid, "title": "public tab"})["tab_id"]
            jid = c.create_job({"session_id": sid, "tab_id": tid, "backend": "mac", "label": "hot", "pid": 999999,
                                "resume_cmd": _py(PLAIN), "cwd": d})["job_id"]
            c.db.update("jobs", "id", jid, {"reported": 1, "state": "paused", "desired": "paused", "reason": "heat", "exited": 1})
            other = c.request_lease({"session_id": sid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})   # holds the only slot
            assert other["status"] == "granted"
            t = _clock()
            _fans(c, 3000, t)                                    # cool for HEAT_RESUME_S: resumed, but it has to wait its turn
            _fan_after(c, 3000, t, core_mod.HEAT_RESUME_S, True, what=lambda: bool(_waiting(c, jid)))
            assert _waiting(c, jid) and _adopt(c) == 0, (c.job(jid)["state"], c.job(jid)["reason"])
            c.release_lease(other["lease_id"])                   # the slot is free: relaunched
            assert _adopt(c) == 1 and c.job(jid)["state"] == "resuming"
            lines = [e["msg"] for e in c.db.q("SELECT msg FROM events WHERE job_id=? ORDER BY id", (jid,))]
            assert any("Relaunching 'hot'" in m for m in lines), lines
            text_ = snap_text(c).lower()
            for word in ("fan", "your limit", "your setting", "one mac job"):
                assert word not in text_, "the public snapshot says %r: %s" % (word, [m for m in lines if word in m.lower()])
            pub = [e["msg"] for e in c.public_snapshot()["events"] if "hot" in e["msg"]]
            assert all("fan" not in m.lower() for m in pub), pub
    finally:
        _reap_kids()


def test_a_failure_in_the_fan_limit_lets_everything_go_and_never_stops_scheduling():
    a = app_mod()
    c = a.core
    seen = []
    real_tick, real_release = c.heat_tick, c.heat_release_all
    c.heat_tick = lambda *x, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    c.heat_release_all = lambda why="": seen.append(why)
    try:
        assert a.heat_step() is False and len(seen) == 1 and "error" in seen[0], seen
        c.heat_tick = real_tick
        assert a.heat_step() is True and len(seen) == 1
    finally:
        c.heat_tick, c.heat_release_all = real_tick, real_release


# ---------------------------------------------------------------------------- structured credentials
def test_structured_input_is_redacted_before_it_becomes_text():
    c = mk()
    sid = c.register_session({"name": {"cookie": "MARK-0", "n": "SEEN-0"}, "task": {"Authorization": "MARK-00"}})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": {"token": "MARK-000", "l": "SEEN-00"}})["job_id"]
    # an event whose message is an object with a cookie, a decision with an authorization value
    c.add_event({"session_id": sid, "msg": {"cookie": "MARK-1", "note": "SEEN-1"}})
    c.add_decision({"tab_id": tid, "session_id": sid, "what": {"Authorization": "MARK-2", "x": "SEEN-2"},
                    "why": [{"api_key": "MARK-3"}, {"headers": {"Proxy-Authorization": "Basic MARK-4"}}]})
    first = snap_text(c)
    assert "MARK-1" not in first and "MARK-2" not in first and "MARK-3" not in first and "MARK-4" not in first, \
        "a structured event or decision is published with its credential: %s" % [w for w in first.split('"') if "MARK" in w][:4]
    c.add_version({"session_id": sid, "tab_id": tid, "artifact": {"secret": "MARK-5", "name": "SEEN-3"}, "version": ["v1", {"password": "MARK-6"}],
                   "metric": {"token": "MARK-7"}, "change": {"x-api-key": "MARK-8", "what": "SEEN-4"}})
    c.add_recap(tid, [{"msg": {"authorization": "MARK-9"}}])
    c.set_health(tid, [{"metric": {"access_token": "MARK-10"}, "now": {"Set-Cookie": "MARK-11"}, "why": {"client_secret": "MARK-12"}}])
    c.set_facts(tid, [{"label": {"refresh_token": "MARK-13"}, "value": {"headers": {"Authorization": "Bearer MARK-14"}}}])
    c.apply_relay_item(jid, {"kind": "event", "msg": {"cookie": "MARK-15", "from": "SEEN-5"}})
    c.heartbeat(sid, {"holding": {"private_key": "MARK-16"}})
    c.add_metrics({"session_id": sid, "name": "loss", "run": {"token": "MARK-17"}, "step": 1, "value": float("nan")})   # (a flag quotes the run)
    stored = json.dumps(c.build_state())
    leaked = sorted(set(w for w in stored.replace("\\\\", "").replace("'", '"').split('"') if "MARK" in w))
    assert not leaked, "kept on write: %s" % leaked[:6]
    text_ = snap_text(c)
    assert "MARK" not in text_
    for i in range(6):
        assert "SEEN-%d" % i in text_, "SEEN-%d is gone too" % i
    assert "SEEN-00" in text_
    # text written by an earlier version is already Python's repr of a dict (single quotes): redacted when published
    t = time.time()
    c.db.insert("events", {"session_id": sid, "msg": "{'cookie': 'OLD-1', 'note': 'KEPT-1'}", "level": "info", "source": "claude",
                           "private": 0, "created_at": t})
    c.db.insert("events", {"session_id": sid, "msg": "sent {'headers': {'Authorization': 'Basic OLD-2', 'Accept': 'KEPT-2'}} to it",
                           "level": "info", "source": "claude", "private": 0, "created_at": t})
    c.db.insert("events", {"session_id": sid, "msg": "curl -H 'Authorization: Basic OLD-3abc=' and Cookie: sid=OLD-4; csrf=OLD-5",
                           "level": "info", "source": "claude", "private": 0, "created_at": t})
    c.db.insert("decisions", {"tab_id": tid, "session_id": sid, "what": "{'Authorization': 'OLD-6', 'n': 1, 'plan': 'KEPT-3'}",
                              "why": "{'auth': {'user': 'OLD-7', 'pw': ['OLD-8']}, 'after': 'KEPT-4'}", "source": "claude",
                              "private": 0, "created_at": t})
    c.db.insert("versions", {"artifact": "a", "version": "v", "session_id": sid, "tab_id": tid, "metric": "{'token': 'OLD-9'}",
                             "change": "[{'password': \"OLD-10\"}, {'secret': 'OLD-11", "source": "claude", "private": 0, "created_at": t})
    text_ = snap_text(c)
    leaked = sorted(set(w for w in text_.replace("\\\\", "").replace("'", '"').split('"') if "OLD-" in w))
    assert not leaked, "published: %s" % leaked[:6]
    for i in (1, 2, 3, 4):
        assert "KEPT-%d" % i in text_, "KEPT-%d is gone too" % i
    # ordinary words are left alone
    c.add_event({"session_id": sid, "msg": "the 'key' idea: a cookie cutter; max_tokens: 512; authorization flow reviewed"})
    assert "the 'key' idea: a cookie cutter; max_tokens: 512; authorization flow reviewed" in snap_text(c)


# ---------------------------------------------------------------------------- records from before the visibility boundary
def _legacy_db(path):
    """A database as an earlier version left it: a public session and tab whose health, plan, facts, recaps and
    metrics were sent in envelopes marked private, which that version stored without the mark. Then the upgrade."""
    c = Core(DB(path))
    sid = c.register_session({"name": "pub"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "public tab"})["tab_id"]
    t = time.time() - 3600
    c.db.update("tabs", "id", tid, {
        "health": [{"metric": "OLD-HEALTH", "now": 1, "verdict": "watch", "checked_at": t}], "health_checked_at": t,
        "plan": [{"step": "OLD-PLAN", "state": "next"}], "facts": [{"label": "OLD-FACT", "value": 1}], "updated_at": t})
    c.db.insert("recaps", {"tab_id": tid, "msg": "OLD-RECAP", "source": "claude", "private": 0, "created_at": t})
    c.db.insert("metrics", {"session_id": sid, "tab_id": tid, "run": "OLD-RUN", "name": "loss", "step": 1, "value": 1.0,
                            "private": 0, "created_at": t})
    c.db.x("DELETE FROM kv WHERE key='visibility_boundary'")      # as a database from an earlier version has it: no line yet
    c.db.x("UPDATE tabs SET plan_at=NULL, facts_at=NULL") if "plan_at" in c.tab(tid) else None
    return Core(DB(path)), sid, tid


def test_records_from_before_the_boundary_are_withheld_until_the_user_includes_them():
    path = os.path.join(TMP, "legacy96.db")
    c, sid, tid = _legacy_db(path)
    text_ = snap_text(c)
    assert "OLD-" not in text_, "published although nothing says they were public: %s" % sorted(set(
        w for w in text_.split('"') if "OLD-" in w))
    assert c.settings().get("publish_unmarked") is False, "the setting is missing or on by default"
    assert "public tab" in text_
    local = json.dumps(c.build_state())
    for w in ("OLD-HEALTH", "OLD-PLAN", "OLD-FACT", "OLD-RECAP", "OLD-RUN"):
        assert w in local, "%s is gone from the local dashboard too" % w
    # what is written from now on is published as before, next to the withheld rows
    c.set_health(tid, [{"metric": "new health", "now": 1}])
    c.set_plan(tid, [{"step": "new plan"}])
    c.set_facts(tid, [{"label": "new fact", "value": 2}])
    c.add_recap(tid, [{"msg": "new recap"}])
    c.add_metrics({"session_id": sid, "tab_id": tid, "name": "loss", "run": "new-run", "step": 1, "value": 1.0})
    c.add_metrics({"session_id": sid, "tab_id": tid, "name": "loss", "run": "OLD-RUN", "step": 2, "value": 0.5})
    snap = c.public_snapshot()
    text_ = json.dumps(snap)
    for w in ("new health", "new plan", "new fact", "new recap", "new-run"):
        assert w in text_, "%s is withheld as well" % w
    assert "OLD-RECAP" not in text_ and snap["metrics"]["OLD-RUN|loss"]["points"] == [[2.0, 0.5]], snap["metrics"].get("OLD-RUN|loss")
    assert sorted(snap["metrics"]) == ["OLD-RUN|loss", "new-run|loss"]
    # the line does not move with a restart
    c2 = Core(DB(path))
    assert "OLD-RECAP" not in snap_text(c2) and "new recap" in snap_text(c2)
    # the user has looked at them and says so: local only, a real boolean, logged in a private line
    raises(400, c.update_settings, {"publish_unmarked": "false"})
    raises(400, c.update_settings, {"publish_unmarked": 1})
    c.update_settings({"publish_unmarked": True})
    ev = c.db.one("SELECT * FROM events WHERE msg LIKE 'Settings changed:%publish_unmarked%' ORDER BY id DESC LIMIT 1")
    assert ev and ev["private"], "the change of a local setting is not a private line: %s" % ev
    assert "publish_unmarked" not in c.public_settings_for_sessions()
    c.set_health(tid, [])
    c.db.update("tabs", "id", tid, {"health": [{"metric": "OLD-HEALTH", "now": 1, "verdict": "watch"}],
                                    "health_checked_at": time.time() - 3600})
    snap = c.public_snapshot()
    text_ = json.dumps(snap)
    assert "OLD-HEALTH" in text_ and "OLD-RECAP" in text_ and len(snap["metrics"]["OLD-RUN|loss"]["points"]) == 2, \
        "the user's own choice to include them is ignored"
    assert "publish_unmarked" not in text_
    c.update_settings({"publish_unmarked": False})
    assert "OLD-RECAP" not in snap_text(c)


def test_a_new_database_has_nothing_before_the_boundary():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    tid = c.create_tab({"session_id": sid, "title": "t"})["tab_id"]
    c.set_health(tid, [{"metric": "h1", "now": 1}])
    c.set_plan(tid, ["p1"])
    c.set_facts(tid, [{"label": "f1", "value": 1}])
    c.add_recap(tid, [{"msg": "r1"}])
    c.add_metrics({"session_id": sid, "name": "acc", "run": "run1", "step": 1, "value": 1.0})
    text_ = snap_text(c)
    for w in ("h1", "p1", "f1", "r1", "run1"):
        assert '"%s' % w in text_, w


# ---------------------------------------------------------------------------- a process that attaches to another job
def _detached_lines(c, jid):
    return [e for e in c.db.q("SELECT * FROM events WHERE job_id=? AND msg LIKE '%detached%' ORDER BY id", (jid,))]


def test_a_process_that_attaches_to_another_job_takes_its_authority_along():
    import signal
    stop, term, kill = int(signal.SIGSTOP), int(signal.SIGTERM), int(signal.SIGKILL)
    p, _ = _child()
    try:
        for attach in ("create", "progress", "state"):
            with _Heat() as h:
                c, sid = _heat_core("quiet")
                a = _own_job(c, sid, p, "job-a")
                lid = c.request_lease({"session_id": sid, "job_id": a, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
                me = c._authority(c.job(a))
                assert me[0] == "pid" and me[1] == p.pid, me
                t = _fan_drive(c, 2500, _clock(), 3)             # over the limit: job A is sliced
                assert c.heat["level"] == 3 and a in c._throttled and c.throttle_plan, (c.heat, c._throttled)
                # the same kernel calls mlp.init() again, for another job: same pid, same start time
                if attach == "create":
                    b = c.create_job({"session_id": sid, "backend": "mac", "label": "job-b", "pid": p.pid, "self_pid": True})["job_id"]
                else:
                    b = c.create_job({"session_id": sid, "backend": "mac", "label": "job-b"})["job_id"]
                    if attach == "progress":
                        c.progress(b, {"step": 1, "pid": p.pid, "self_pid": True})
                    else:
                        c.report_state(b, {"state": "running", "pid": p.pid, "self_pid": True})
                ja, jb = c.job(a), c.job(b)
                assert c._authority(ja) == (None, 0, None), "%s: job A can still signal the process that runs job B: %s" % (
                    attach, (c._authority(ja),))
                assert c._authority(jb)[:2] == ("pid", p.pid), c._authority(jb)
                assert a not in c._throttled, "%s: the fan limit still slows that process under job A's record" % attach
                assert not ja["pid"] and not ja["pid_self"] and ja["exited"] and ja["state"] == "needs_relaunch", \
                    "%s: job A is not marked detached: %s" % (attach, {k: ja[k] for k in ("pid", "pid_self", "exited", "state", "reason")})
                assert "detached" in (ja["reason"] or ""), ja["reason"]
                assert _lease_status(c, lid) == "released", "job A kept its lease through job B's process"
                lines = _detached_lines(c, a)
                assert len(lines) == 1 and "job-b" in lines[0]["msg"] and lines[0]["level"] == "warn", [e["msg"] for e in lines]
                # the plan the slicing thread works from no longer holds job A's record
                del h.calls[:]
                c.throttle_cycle(sleep=lambda s_: None)
                assert ("kill", p.pid, stop) not in h.calls or b in c._throttled, h.calls
                # a guard stop that targets A never reaches the process: not after the grace period, not later
                c.db.update("jobs", "id", a, {"state": "running", "desired": "running", "exited": 0, "reason": None})   # (as if nothing had marked it)
                c.request_pause(a, "guard", exit_after_save=True)
                r = c._stop_open(c.job(a))
                assert r["kind"] is None, "a stop request for job A is bound to job B's process: %s" % r
                r.update(kind="pid", pid=p.pid, started=me[2])           # ...and one opened before B attached
                del h.calls[:]
                sent, why = c._signal_job(a, r, signal.SIGTERM)
                assert not sent and not [x for x in h.calls if x[2] in (term, kill)], (sent, why, h.calls)
                # more reports of B change nothing more (one line, not one per report)
                c.progress(b, {"step": 2, "pid": p.pid, "self_pid": True})
                assert len(_detached_lines(c, a)) == 1 and c._authority(c.job(b))[:2] == ("pid", p.pid)
        # the guard was waiting for A when B attached: B is the next one asked, A's request is void
        with _FakeSignals() as fake:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            a = _own_job(c, sid, p, "job-a")
            _trip(c, avail=5)
            assert c._target == a and c._stops[a]["kind"] == "pid"
            b = c.create_job({"session_id": sid, "backend": "mac", "label": "job-b", "pid": p.pid, "self_pid": True})["job_id"]
            assert a not in c._stops and c._target != a, "the request bound to that process through job A is kept: %s" % c._stops
            c.guard_tick(sample(avail=5))
            assert c._target == b and c._stops[b]["pid"] == p.pid, (c._target, c._stops)
            _grace_over(c, a) if a in c._stops else None
            c.guard_tick(sample(avail=5))
            assert not fake.calls, "signalled inside job B's grace period: %s" % fake.calls
        # a pid registered by hand for two jobs (no self_pid) is nobody's attachment: nothing changes
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        j1 = c.create_job({"session_id": sid, "backend": "mac", "label": "h1", "pid": p.pid})["job_id"]
        j2 = c.create_job({"session_id": sid, "backend": "mac", "label": "h2", "pid": p.pid})["job_id"]
        assert c.job(j1)["pid"] == p.pid and c.job(j1)["state"] == "running" and not _detached_lines(c, j1)
        # a finished job that had the process loses its entry without being reopened or rewritten
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        a = _own_job(c, sid, p, "done")
        c.report_state(a, {"state": "finished"})
        b = c.create_job({"session_id": sid, "backend": "mac", "label": "next", "pid": p.pid, "self_pid": True})["job_id"]
        assert c.job(a)["state"] == "finished" and a not in c._self_pids and not _detached_lines(c, a)
        assert c._authority(c.job(a)) == (None, 0, None)
    finally:
        _reap_kids()


def test_a_launched_group_whose_worker_reports_for_another_job():
    import signal
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s", "cwd": TMP})["session_id"]
    a = c.create_job({"session_id": sid, "backend": "mac", "label": "launched-a", "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
    try:
        p, _ = _launch(c, a)
        assert c._authority(c.job(a))[0] == "group"
        b = c.create_job({"session_id": sid, "backend": "mac", "label": "inside-b", "pid": p.pid, "self_pid": True})["job_id"]
        assert c._authority(c.job(a)) == (None, 0, None), "job A's group, which now holds job B's process, can still be signalled for A"
        assert c._authority(c.job(b))[:2] == ("pid", p.pid)
        assert c.job(a)["state"] == "needs_relaunch" and len(_detached_lines(c, a)) == 1
        with _FakeSignals() as fake:
            r = {"gen": int(c.job(a).get("stop_gen") or 0), "kind": "group", "pid": p.pid, "started": c.groups[a]["started"]}
            c.db.update("jobs", "id", a, {"exit_after_save": 1, "desired": "paused"})
            sent, why = c._signal_job(a, r, signal.SIGTERM)
            assert not sent and not fake.calls, (sent, why, fake.calls)
        # a Resume of A does not start a second copy beside the process that is still there
        c.db.update("jobs", "id", a, {"exit_after_save": 0})
        c.request_resume(a)
        ja = c.job(a)
        assert ja["state"] == "resuming" and ja["relaunch_wait"] and len(c.children) == 1, (ja["state"], ja["relaunch_wait"], list(c.children))
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- an unmeasured reservation
def test_reports_do_not_free_an_unmeasured_reservation():
    """24 GB available, 8 GB headroom, 14 GB leased to a job without a pid: its first progress report must not
    let a second 14 GB lease through while the first is still held."""
    c = mk()
    c.guard_tick(sample(avail=24.0))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "a"})["job_id"]
    a = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})["lease_id"]
    assert _lease_status(c, a) == "granted"
    c.progress(jid, {"step": 1})
    c.report_state(jid, {"state": "running"})
    for minutes in (11, 45, 600):
        c.db.x("UPDATE leases SET granted_at=?, first_report_at=? WHERE id=?", (time.time() - (minutes + 1) * 60, time.time() - minutes * 60, a))
        c.progress(jid, {"step": minutes})
        b = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})
        assert b["status"] == "queued", "the same 14 GB were promised twice, %d min after the job's first report: %s" % (minutes, b)
        assert c._promised_gb(c.db.one("SELECT * FROM leases WHERE id=?", (a,))) == 14
        c.release_lease(b["lease_id"])
    b = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})
    c.release_lease(a)                                           # until the lease is released
    assert _lease_status(c, b["lease_id"]) == "granted"
    # a job that stops releases its lease, and with it the charge
    c = mk()
    c.guard_tick(sample(avail=24.0))
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "a"})["job_id"]
    a = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})["lease_id"]
    b = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 14, "cpu_cores": 1})
    assert b["status"] == "queued"
    c.report_state(jid, {"state": "finished"})
    assert _lease_status(c, a) == "released" and _lease_status(c, b["lease_id"]) == "granted"


# ---------------------------------------------------------------------------- a relaunch from an older checkpoint
OLDER = "resumed from an older checkpoint (step %d of %d, about %d min lost); press Resume to continue from it"


def test_a_relaunch_from_an_older_checkpoint_is_held_until_the_user_accepts_it():
    for backend in ("kaggle", "mac"):
        relay = backend != "mac"
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": backend, "label": "older-%s" % backend})["job_id"]
        doc = lambda: c.relay_control_doc(c.job(jid)) if relay else c.control(c.job(jid))  # noqa
        # last seen at step 1200 after 7200 s of compute; the relaunch resumed at step 2
        c.progress(jid, {"step": 600, "compute_s": 3600.0}, via_relay=relay)
        c.progress(jid, {"step": 1200, "compute_s": 7200.0}, via_relay=relay)
        assert doc()["expected_step"] == 1200, doc()
        c.relay_dirty.clear()
        first = {"step": 2, "resumed_from_step": 2}
        ctl = c.progress(jid, dict(first, state="running") if relay else first, via_relay=relay)
        j = c.job(jid)
        assert (j["state"], j["desired"]) == ("paused", "paused"), \
            "%s: a relaunch that lost two hours of work trains on: %s" % (backend, (j["state"], j["desired"], j["reason"], j["step"]))
        assert j["reason"] == OLDER % (2, 1200, 119), j["reason"]
        assert ctl["desired"] == "paused" and j["step"] == 1200 and doc()["expected_step"] == 1200 and doc()["accept_older"] is False, \
            "the last known step was overwritten before the user confirmed: %s" % j["step"]
        assert (jid in c.relay_dirty) == relay
        fl = _flags(c, jid, "resume")
        assert len(fl) == 1 and "resumed from step 2, last known step 1200" in fl[0]["msg"], fl
        errs = c.db.q("SELECT msg FROM events WHERE job_id=? AND level='error'", (jid,))
        assert any("older checkpoint" in e["msg"] and "Resume" in e["msg"] for e in errs), errs
        c.progress(jid, first, via_relay=relay)                  # the held process says it again, and reports its step
        c.progress(jid, {"step": 2, "paused": True}, via_relay=relay)
        assert len(c.db.q("SELECT msg FROM events WHERE job_id=? AND level='error'", (jid,))) == len(errs)
        assert c.job(jid)["step"] == 1200 and doc()["expected_step"] == 1200, "the held job's own reports lowered the expected step"
        c.on_wake("test")
        assert c.job(jid)["desired"] == "paused", "resumed by itself"
        # Resume is the user's word that the older checkpoint will do: accept_older goes out with the control doc
        ctl = c.request_resume(jid)
        d = doc()
        assert d["accept_older"] is True and d["desired"] == "running" and d["expected_step"] == 2 and d["fresh_start"] is False, d
        assert c.job(jid)["reason"] is None and c.job(jid)["step"] == 2
        if not relay:
            assert ctl["accept_older"] is True
        c.progress(jid, dict(first, state="running"), via_relay=relay)      # it goes on from there: no hold, no new flag
        c.progress(jid, {"step": 5, "state": "running"}, via_relay=relay)
        j = c.job(jid)
        assert (j["state"], j["step"]) == ("running", 5) and len(_flags(c, jid, "resume")) <= 1, (j["state"], j["step"])
        assert doc()["accept_older"] is True
        c.progress(jid, {"step": 9, "last_checkpoint_at": time.time()}, via_relay=relay)
        assert doc()["accept_older"] is False and doc()["expected_step"] == 9, "accept_older outlives the first new checkpoint"
        # ...and a later relaunch that falls far behind again is held again
        for step, secs in ((300, 7800.0), (600, 8400.0), (900, 9000.0)):       # one step per 2 s: 891 steps are half an hour
            c.progress(jid, {"step": step, "compute_s": secs}, via_relay=relay)
        c.resolve_flags(job_id=jid, rule="resume")
        c.progress(jid, {"step": 9, "resumed_from_step": 9}, via_relay=relay)
        j = c.job(jid)
        assert (j["state"], j["desired"], j["step"]) == ("paused", "paused", 900) and doc()["accept_older"] is False, (j["state"], j["step"])
    # inside the 15 minutes (or with no rate to judge by) nothing is held; at step 0 the "no checkpoint" hold stays as it was
    for at, held in ((1200 - 100, False), (1200 - 149, False), (1200 - 152, True), (1200, False), (1300, False)):
        c = mk()
        jid = c.create_job({"backend": "mac", "label": "budget"})["job_id"]
        c.progress(jid, {"step": 1200, "compute_s": 7200.0})     # 1 step per 6 s: 150 steps are 15 minutes
        c.progress(jid, {"step": at, "resumed_from_step": at})
        j = c.job(jid)
        assert (j["state"] == "paused") == held and j["step"] == (1200 if held else at), (at, j["state"], j["step"], j["reason"])
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "no rate"})["job_id"]
    c.progress(jid, {"step": 1200})
    c.progress(jid, {"step": 2, "resumed_from_step": 2})
    assert c.job(jid)["state"] == "running", "held although nothing says how much work the steps were"
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "zero"})["job_id"]
    c.progress(jid, {"step": 1200, "compute_s": 7200.0})
    c.progress(jid, {"step": 0, "resumed_from_step": 0})
    j = c.job(jid)
    assert j["reason"] == "no checkpoint found; press Resume to start fresh" and j["fresh_pending"] and not j.get("older_pending"), j["reason"]
    # a user Pause on top of the hold, then Resume: still the user's acceptance, once
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "paused too"})["job_id"]
    c.progress(jid, {"step": 1200, "compute_s": 7200.0})
    c.progress(jid, {"step": 2, "resumed_from_step": 2})
    c.request_pause(jid, "user")
    assert c.control(c.job(jid))["accept_older"] is False
    c.request_resume(jid)
    assert c.control(c.job(jid))["accept_older"] is True and c.job(jid)["step"] == 2


def test_a_held_runtime_is_present_and_resume_goes_to_it():
    folder = os.path.join(TMP, "nb100")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "kernel-metadata.json"), "w") as f:
        json.dump({"id": "someuser/nb100", "title": "x"}, f)
    for kind, at in (("missing", 0), ("older", 2)):
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "kaggle", "label": "kg-%s" % kind, "resume_cmd": folder})["job_id"]
        _relayed(c, jid, {"step": 600, "compute_s": 3600.0, "state": "running"}, {"step": 1200, "compute_s": 7200.0})
        c.request_pause(jid, "user")
        _relayed(c, jid, {"step": 1200, "state": "paused", "reason": "user"},
                 {"step": 1200, "state": "paused", "reason": "user", "released": True})
        assert c.job(jid)["released"]
        c.request_resume(jid)                                    # launch 1: re-pushed
        assert c.job(jid)["launch_gen"] == 1 and jid in c.pending_kaggle
        c.pending_kaggle.discard(jid)
        with _Kaggle() as k:
            assert c.kaggle_push(jid, 1)[0] is True and k.calls == ["push"]
        assert c.job(jid)["dispatched_gen"] == 1 and c.job(jid)["released"]
        # its new runtime comes up and says what it found
        _relayed(c, jid, {"step": at, "resumed_from_step": at, "state": "running"})
        j = c.job(jid)
        assert (j["state"], j["desired"]) == ("paused", "paused") and (j["fresh_pending"] if kind == "missing" else j["older_pending"]), \
            (kind, j["state"], j["desired"], j["reason"])
        assert not j["released"] and not j["exited"], "%s: the runtime that reports the hold is still marked released" % kind
        _relayed(c, jid, {"step": at, "paused": True})           # it waits, and says so every minute
        # Resume: consent goes to that runtime through the control doc; no second push is queued
        c.heartbeat(sid, {})
        with _Kaggle() as k:
            c.request_resume(jid)
            j = c.job(jid)
            assert j["launch_gen"] == 1 and jid not in c.pending_kaggle and not j["relaunch_wait"], \
                "%s: Resume queued launch %s while the held runtime of launch 1 is waiting for it" % (kind, j["launch_gen"])
            assert not k.calls and not _relaunches(c, sid)
        d = c.relay_control_doc(j)
        assert d["desired"] == "running" and d["fresh_start"] is (kind == "missing") and d["accept_older"] is (kind == "older"), d
        assert jid in c.relay_dirty and j["state"] == "resuming", j["state"]
        j = _relayed(c, jid, {"step": at, "resumed_from_step": at, "state": "running"}, {"step": at + 3})
        assert (j["state"], j["step"], j["desired"]) == ("running", at + 3, "running"), (j["state"], j["step"])
        # only once that runtime is known to be gone does a Resume push again
        c.request_pause(jid, "user")
        _relayed(c, jid, {"step": at + 4, "state": "paused", "reason": "user", "released": True})
        c.request_resume(jid)
        assert c.job(jid)["launch_gen"] == 2 and jid in c.pending_kaggle
    # a held runtime that goes away (released, or silent) is not "present" any more: Resume relaunches
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "kaggle", "label": "kg-gone", "resume_cmd": folder})["job_id"]
    _relayed(c, jid, {"step": 1200, "compute_s": 7200.0, "state": "running"})
    _relayed(c, jid, {"step": 0, "resumed_from_step": 0, "state": "running"})
    assert c.job(jid)["fresh_pending"] and not c.job(jid)["released"]
    _relayed(c, jid, {"step": 0, "state": "paused", "released": True})
    assert c.job(jid)["released"] and c.job(jid)["fresh_pending"]
    c.request_resume(jid)
    j = c.job(jid)
    assert j["launch_gen"] == 1 and jid in c.pending_kaggle and c.relay_control_doc(j)["fresh_start"] is True, (j["launch_gen"], j["state"])


# ---------------------------------------------------------------------------- the control docs
def test_a_kaggle_job_is_never_told_to_release_for_keep_warm():
    c = mk()
    c.update_settings({"keep_warm_minutes": 20})
    sid = c.register_session({"name": "s"})["session_id"]
    kg = c.create_job({"session_id": sid, "backend": "kaggle", "label": "kg"})["job_id"]
    co = c.create_job({"session_id": sid, "backend": "colab", "label": "co"})["job_id"]
    d = c.relay_control_doc(c.job(kg))
    assert "keep_warm_minutes" in d and d["keep_warm_minutes"] is None, "a Kaggle job is given a keep-warm time: %r" % d.get("keep_warm_minutes")
    assert c.relay_control_doc(c.job(co))["keep_warm_minutes"] == 20, "Colab is unchanged"
    # paused: it keeps its runtime; its doc still says never
    c.progress(kg, {"step": 5}, via_relay=True)
    c.request_pause(kg, "user")
    c.report_state(kg, {"state": "paused", "reason": "user"}, via_relay=True)
    d = c.relay_control_doc(c.job(kg))
    assert d["desired"] == "paused" and d["keep_warm_minutes"] is None
    c.update_settings({"keep_warm_minutes": 1})
    assert c.relay_control_doc(c.job(kg))["keep_warm_minutes"] is None and c.relay_control_doc(c.job(co))["keep_warm_minutes"] == 1
    assert c.job(kg)["state"] == "paused" and not c.job(kg)["released"]


def test_the_control_docs_carry_the_throttle_level():
    p, _ = _child()
    try:
        with _Heat():
            c, sid = _heat_core("quiet")
            jid = _own_job(c, sid, p)
            hand = c.create_job({"session_id": sid, "backend": "mac", "label": "hand", "pid": os.getpid()})["job_id"]
            co = c.create_job({"session_id": sid, "backend": "colab", "label": "co"})["job_id"]
            assert c.control(c.job(jid)).get("throttle") == 0 and c.relay_control_doc(c.job(co)).get("throttle") == 0
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.control(c.job(jid))["throttle"] == 3, (c.heat, c.control(c.job(jid)))
            t = _fan_after(c, 2500, t, core_mod.HEAT_STEP_S, 4)
            assert c.control(c.job(jid))["throttle"] == 4, (c.heat, c.control(c.job(jid)))
            assert c.progress(jid, {"step": 2, "pid": p.pid, "self_pid": True})["throttle"] == 4, "what mlp.py reads with every report"
            _fans(c, 1500, t + 1)                                # cooling: down to level 1, background priority only
            t += 1
            for level in (3, 2, 1):
                t = _fan_after(c, 1500, t, core_mod.HEAT_COOL_STEP_S, level)
                assert c.control(c.job(jid))["throttle"] == level, (c.heat, c.control(c.job(jid)))
            assert c.control(c.job(hand))["throttle"] == 0, "a job that is not slowed says it is"
            assert c.relay_control_doc(c.job(co))["throttle"] == 0
            c.heat_release_all("test")
            assert c.control(c.job(jid))["throttle"] == 0
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- a Mac job with no session at all
def test_a_job_with_no_session_and_no_pid_does_not_keep_the_guard_tripped():
    for reported in (False, True):
        c = mk()
        c.guard_tick(sample(swap=5000))
        jid = c.create_job({"backend": "mac", "label": "nobody"})["job_id"]     # no session, no pid
        if reported:
            c.progress(jid, {"step": 1})
        _trip(c, swap=5200)
        j = c.job(jid)
        assert j["reason"] == "guard" and jid in c._stops and not _told(c), "(there is no session to tell)"
        for _ in range(3):                                       # 9 minutes
            c._stops[jid]["asked_at"] -= 180
            c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5000 and c.guard["status"] == "tripped", "given up on before 10 minutes"
        assert not _flags(c, jid, "unconfirmed")
        c._stops[jid]["asked_at"] -= 90                          # 10 minutes: nobody can ever confirm
        for _ in range(4):
            c.guard_tick(sample(swap=5200))
        assert c.guard["swap_baseline_mb"] == 5200 and c.guard["status"] != "tripped", \
            "the guard stays tripped for a job nobody can be told to stop (reported=%s): %s, baseline %s" % (
                reported, c.guard["status"], c.guard["swap_baseline_mb"])
        f = _flags(c, jid, "unconfirmed")
        assert len(f) == 1 and "nobody" in f[0]["msg"], "no 'unconfirmed' flag: %s" % f
        sid = c.register_session({"name": "next"})["session_id"]
        l = c.request_lease({"session_id": sid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1})
        assert l["status"] == "granted", "Mac leases are still refused: %s" % l
    # two days on, ample free RAM, and the guard is not tripped
    c = mk()
    c.guard_tick(sample(swap=5000))
    jid = c.create_job({"backend": "mac", "label": "two days"})["job_id"]
    _trip(c, swap=5200)
    c._stops[jid]["asked_at"] -= 2 * 86400
    for _ in range(4):
        c.guard_tick(sample(swap=5200, avail=40.0))
    assert c.guard["status"] != "tripped", c.guard
    # a user Pause of such a job completes at once (nothing could ever confirm it)
    c = mk()
    jid = c.create_job({"backend": "mac", "label": "pause me"})["job_id"]
    c.progress(jid, {"step": 1})
    c.request_pause(jid, "user")
    assert c.job(jid)["state"] == "paused", "a Pause nobody can confirm hangs in '%s'" % c.job(jid)["state"]


# ---------------------------------------------------------------------------- a relaunch takes a counted slot
def test_resume_all_respects_the_cap_for_jobs_that_never_had_a_lease():
    try:
        c = mk()
        c.guard_tick(sample())
        d = os.path.join(TMP, "cap105")
        os.makedirs(d, exist_ok=True)
        sid = c.register_session({"name": "s", "cwd": d})["session_id"]
        c.update_settings({"max_mac_jobs": 1})
        j1, _l = _crashed_job(c, sid, "bare one")
        j2, _l = _crashed_job(c, sid, "bare two")
        assert c.job(j1)["resources"] is None and c.job(j2)["resources"] is None
        c.resume_all()
        c.schedule()
        assert _adopt(c) == 1, "Resume All started %d Mac jobs with the cap at one" % len(c.children)
        granted = c.db.q("SELECT * FROM leases WHERE backend='mac' AND status='granted'")
        assert len(granted) == 1 and granted[0]["job_id"] == j1 and (granted[0]["cpu_cores"], granted[0]["ram_gb"]) == (0, 0), \
            "the relaunch that was admitted holds no counted slot: %s" % [dict(g) for g in granted]
        assert c.job(j1)["state"] == "resuming" and not c.job(j1)["relaunch_wait"] and _waiting(c, j2), (c.job(j1)["state"], c.job(j2)["state"])
        other = c.request_lease({"session_id": sid, "backend": "mac"})
        assert other["status"] == "queued", other
        why = c.db.one("SELECT reason FROM leases WHERE job_id=? AND status='queued'", (j2,))["reason"]
        assert "one Mac job at a time" in why, why
        text_ = snap_text(c)
        assert "your setting" not in text_ and "one Mac job" not in text_
        # the first one stops: its slot goes, and the next in line starts
        c.release_lease(other["lease_id"])
        c.report_state(j1, {"state": "finished"})
        c.schedule()
        assert _adopt(c) == 2 and c.job(j2)["state"] == "resuming" and not c.job(j2)["relaunch_wait"]
        granted = c.db.q("SELECT job_id FROM leases WHERE backend='mac' AND status='granted'")
        assert [g["job_id"] for g in granted] == [j2], granted
        c.report_state(j2, {"state": "finished"})
        assert not c.db.q("SELECT id FROM leases WHERE status IN ('granted','queued')"), "a slot outlives its job"
        # without a cap nothing waits, and the slot is still counted
        c.update_settings({"max_mac_jobs": 0})
        j3, _l = _crashed_job(c, sid, "no cap")
        c.request_resume(j3)
        assert _adopt(c) == 3 and len(c.db.q("SELECT id FROM leases WHERE job_id=? AND status='granted'", (j3,))) == 1
        # a job with no session: its slot lives and dies with the job, also across a restart of the coordinator
        c = mk()
        c.guard_tick(sample())
        c.update_settings({"max_mac_jobs": 1})
        jid = c.create_job({"backend": "mac", "label": "sessionless", "pid": 999999, "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
        c.db.update("jobs", "id", jid, {"reported": 1})
        c.check_jobs()
        c.request_resume(jid)
        assert _adopt(c) == 1
        lid = c.db.one("SELECT id FROM leases WHERE job_id=? AND status='granted'", (jid,))["id"]
        c.last_wake_at = 0
        c.reap()
        assert _lease_status(c, lid) == "granted"
        c2 = Core(c.db)
        c2.on_startup()
        assert _lease_status(c2, lid) == "granted", "a restart frees the slot of a job that is still running"
        p = c.children[c.job(jid)["pid"]]
        os.killpg(p.pid, 9)
        p.wait(timeout=5)
        _until(lambda: not core_mod.group_members(p.pid) or None, "the whole group to end", 5)
        c.db.update("jobs", "id", jid, {"last_progress_at": time.time() - 600, "updated_at": time.time() - 600})
        c.check_jobs()
        assert _lease_status(c, lid) == "released" and c.job(jid)["state"] == "needs_relaunch"
        # ...and one whose job died while the coordinator was down goes at startup, or with the next reap
        c.db.x("UPDATE leases SET status='granted', released_at=NULL WHERE id=?", (lid,))
        c.last_wake_at = 0
        c.reap()
        assert _lease_status(c, lid) == "released", "the slot of a job with no session and no process is held for good"
        c.db.x("UPDATE leases SET status='granted', released_at=NULL WHERE id=?", (lid,))
        c3 = Core(c.db)
        c3.on_startup()
        assert _lease_status(c3, lid) == "released"
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- silence is judged per job
def test_old_drains_are_no_evidence_that_a_job_is_silent():
    # two good drains, then the relay address (or the publish token) goes; ten minutes on, a
    # live cloud job must not be taken to be gone although nothing could have been read from it
    a = app_mod()
    c = a.core
    sid = c.register_session({"name": "s106"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": "live106"})["job_id"]
    c.progress(jid, {"step": 5}, via_relay=True)
    r = _DrainRelay(a)
    try:
        _run(a.relay_drain())
        _run(a.relay_drain())
        assert c.drains_ok >= 2
        _aged(c, jid, 11)                                        # (its last report: 11 minutes ago, before both drains)
        for what in ("address", "token"):
            c.drains_ok = 2
            c.drain_pass(True), c.drain_pass(True)
            if what == "address":
                url, a.site = a.site, lambda: ""
            else:
                tok, a.get_token = a.get_token, lambda: None
            try:
                _run(a.relay_drain())                            # a drain that cannot run
            finally:
                if what == "address":
                    a.site = url
                else:
                    a.get_token = tok
            c.check_jobs()
            j = c.job(jid)
            assert j["state"] == "running" and not j["presumed_gone"], \
                "without the relay's %s a live job is taken to be gone on the strength of old drains" % what
    finally:
        r.close()
        c.cancel(jid)
        c.report_state(jid, {"state": "finished", "end_reason": "cancelled"}, via_relay=True)
    # evidence is per job: drains that did not cover a job, or that happened before its last report, say nothing about it
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    one = c.create_job({"session_id": sid, "backend": "colab", "label": "one"})["job_id"]
    two = c.create_job({"session_id": sid, "backend": "colab", "label": "two"})["job_id"]
    for j in (one, two):
        c.progress(j, {"step": 1}, via_relay=True)
        _aged(c, j, 30)
    c.drain_pass(True, jobs=[one])
    c.drain_pass(True, jobs=[one])
    c.check_jobs()
    assert c.job(one)["state"] == "needs_relaunch" and c.job(two)["state"] == "running", \
        "a job the drains never covered is judged by them: %s" % c.job(two)["state"]
    c.drain_pass(True, jobs=[two])
    c.check_jobs()
    assert c.job(two)["state"] == "running", "one covering drain is enough"
    c.drain_pass(True, jobs=[two])
    c.db.update("jobs", "id", two, {"last_progress_at": time.time() + 1})      # it reported after those drains...
    c.db.update("jobs", "id", two, {"created_at": time.time() - 1800, "running_since": time.time() - 1800})
    now_ = core_mod.now
    core_mod.now = lambda: time.time() + 700                     # ...and 11 minutes later nothing newer has covered it
    try:
        c.check_jobs()
        assert c.job(two)["state"] == "running", "drains from before its last report count against it"
        c.drain_pass(True, jobs=[two]), c.drain_pass(True, jobs=[two])
        c.check_jobs()
        assert c.job(two)["state"] == "needs_relaunch"
    finally:
        core_mod.now = now_
    # a failed pass clears what there was, for every job; and so does evidence that has gone stale
    c = mk()
    jid = c.create_job({"backend": "colab", "label": "x"})["job_id"]
    c.progress(jid, {"step": 1}, via_relay=True)
    _aged(c, jid, 30)
    c.drain_pass(True), c.drain_pass(True), c.drain_pass(False)
    c.check_jobs()
    assert c.job(jid)["state"] == "running"
    c.drain_pass(True), c.drain_pass(True)
    core_mod.now = lambda: time.time() + 1200                    # no drain for 20 minutes (the loop is stuck, the Mac was busy)
    try:
        c.check_jobs()
        assert c.job(jid)["state"] == "running", "judged by drains that are 20 minutes old"
    finally:
        core_mod.now = now_
    c.check_jobs()
    assert c.job(jid)["state"] == "needs_relaunch"


# ---------------------------------------------------------------------------- sleep and wake lines
def test_public_sleep_and_wake_lines_count_publishable_jobs_only():
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    priv = c.create_job({"session_id": sid, "backend": "mac", "label": "hidden", "private": True, "pid": os.getpid()})["job_id"]
    c.progress(priv, {"step": 1})
    kg = c.create_job({"session_id": sid, "backend": "kaggle", "label": "hidden-kg", "private": True})["job_id"]
    c.progress(kg, {"step": 1}, via_relay=True)
    c.update_settings({"pause_cloud_on_sleep": True})
    lines = lambda word: [e for e in c.db.q("SELECT * FROM events WHERE msg LIKE ? ORDER BY id", ("Mac %" + word + "%",))]  # noqa
    c.finish_sleep(c.on_sleep())
    pub = [e["msg"] for e in c.public_snapshot()["events"] if "going to sleep" in e["msg"]]
    assert pub == ["Mac is going to sleep: paused 0 Mac job(s)"], "the public line counts a private job: %s" % pub
    local = [e for e in lines("going to sleep") if e["private"]]
    assert len(local) == 1 and "1 Mac job(s)" in local[0]["msg"], "the full count is nowhere: %s" % [e["msg"] for e in lines("going to sleep")]
    c.on_wake("test")
    pub = [e["msg"] for e in c.public_snapshot()["events"] if "woke up" in e["msg"]]
    assert len(pub) == 1 and "resumed 0 sleep-paused job(s)" in pub[0], "the public line counts private jobs: %s" % pub
    local = [e for e in lines("woke up") if e["private"]]
    assert len(local) == 1 and "resumed 2 sleep-paused job(s)" in local[0]["msg"], [e["msg"] for e in lines("woke up")]
    # one public job next to them: the public lines say 1; with nothing private there is one line, as before
    pubj = c.create_job({"session_id": sid, "backend": "mac", "label": "shown", "pid": os.getpid()})["job_id"]
    c.progress(pubj, {"step": 1})
    c.finish_sleep(c.on_sleep())
    c.on_wake("test")
    snap = [e["msg"] for e in c.public_snapshot()["events"]]
    assert "Mac is going to sleep: paused 1 Mac job(s)" in snap and any("resumed 1 sleep-paused job(s)" in m for m in snap), snap
    assert not any("3 sleep" in m or "2 Mac" in m or "hidden" in m for m in snap), snap
    c = mk()
    sid = c.register_session({"name": "pub"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "shown", "pid": os.getpid()})["job_id"]
    c.progress(jid, {"step": 1})
    c.finish_sleep(c.on_sleep())
    c.on_wake("test")
    ev = c.db.q("SELECT msg, private FROM events WHERE msg LIKE 'Mac %'")
    assert len(ev) == 2 and not any(e["private"] for e in ev), ev


# ---------------------------------------------------------------------------- the other throttlers on this Mac
def test_only_what_this_coordinator_stopped_or_backgrounded_is_undone():
    import signal
    stop, cont = int(signal.SIGSTOP), int(signal.SIGCONT)
    p, _ = _child()
    try:
        with _Heat() as h:
            # a pid is put into a slice plan and taken out again; no SIGSTOP ever went out
            c, sid = _heat_core("quiet")
            jid = _own_job(c, sid, p)
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3 and c.throttle_plan and not h.calls
            c._throttle_release(jid)
            assert not h.calls, "SIGCONT for a process this coordinator never stopped (the user may have): %s" % h.calls
            # a process that was at background priority before us is not ours to bring back
            was = getattr(core_mod, "proc_backgrounded", None)
            core_mod.proc_backgrounded = lambda pid: True
            try:
                c, sid = _heat_core("quiet")
                jid = _own_job(c, sid, p)
                del h.run.calls[:]
                t = _fan_drive(c, 2500, _clock(), 3)
                assert jid in c._throttled and c.heat["level"] == 3
                c.heat_release_all("test")
                assert ("-B", p.pid) not in h.policy(), "background priority somebody else had set was undone: %s" % h.policy()
                assert ("-b", p.pid) not in h.policy(), h.policy()
                core_mod.proc_backgrounded = lambda pid: None        # it cannot be told: not touched either
                c, sid = _heat_core("quiet")
                jid = _own_job(c, sid, p)
                del h.run.calls[:]
                t = _fan_drive(c, 2500, _clock(), 3)
                c.heat_release_all("test")
                assert not h.policy(), h.policy()
            finally:
                if was is None:
                    del core_mod.proc_backgrounded
                else:
                    core_mod.proc_backgrounded = was
    finally:
        _reap_kids()


def test_the_plan_is_enabled_only_with_a_watchdog_that_knows_each_process():
    import signal
    import psutil
    stop = int(signal.SIGSTOP)
    p, _ = _child()
    gone, _ = _child()
    try:
        status = lambda x: psutil.Process(x.pid).status()        # noqa
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            c.heat_live = True
            jid = _own_job(c, sid, p)
            real_spawn = c._watchdog_spawn
            c._watchdog_spawn = lambda *a_, **kw: (_ for _ in ()).throw(OSError("no more processes"))
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3 and jid in c._throttled
            assert c.throttle_plan is None and c._wd is None, "slicing is enabled although no watchdog could be armed: %s" % (c.throttle_plan,)
            assert c.throttle_cycle(sleep=lambda s_: None) is False and not h.calls
            assert c.throttle_of(jid) == 1, "(background priority stays)"
            # the next tick tries again; armed, the plan is enabled
            c._watchdog_spawn = real_spawn
            c.heat_tick(t + 1)
            wd1 = c._wd
            assert wd1 is not None and wd1.poll() is None and c.throttle_plan, (c._wd, c.throttle_plan)
            # a replacement that cannot be armed: the old watchdog is NOT retired, and nothing is sliced
            other, _ = _child()
            j2 = _own_job(c, sid, other, label="second")
            c._watchdog_spawn = lambda *a_, **kw: (_ for _ in ()).throw(OSError("no more processes"))
            c.heat_tick(t + 2)
            assert c._wd is wd1 and wd1.poll() is None, "the old watchdog was retired although its replacement failed"
            assert c.throttle_plan is None, "sliced without a watchdog for what is in the plan: %s" % (c.throttle_plan,)
            c._watchdog_spawn = real_spawn
            c.heat_tick(t + 3)
            assert c._wd is not wd1 and wd1.poll() == 0 and c._wd.poll() is None and len(c.throttle_plan[1]) == 2
            c.heat_shutdown()
            assert c._wd is None
        # it knows a process by pid and start time: a pid that belongs to another process now is not touched
        c = mk()
        started = core_mod.proc_started(p.pid)
        wd = c._watchdog_spawn([("pid", p.pid, started)], [(p.pid, started)])
        _kids.append(wd)
        script = wd.args[2]
        assert "lstart" in script and str(p.pid) in script, script
        c._watchdog_retire(wd)
        fake = script.replace(core_mod.ps_lstart([p.pid])[p.pid], "Thu Jan  1 00:00:00 1970".replace("  ", " "))
        assert fake != script
        os.kill(p.pid, signal.SIGSTOP)                           # this test's own child
        _until(lambda: status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        wd = subprocess.Popen(["/bin/sh", "-c", fake], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wd.stdin.close()
        wd.wait(timeout=10)
        time.sleep(0.3)
        assert status(p) == psutil.STATUS_STOPPED, "the watchdog signalled a pid whose start time is another one's"
        # (it continues only what a slice had stopped at that moment)
        wd = c._watchdog_spawn([("pid", p.pid, started)], [], stopped=[("pid", p.pid)])
        wd.stdin.close()
        wd.wait(timeout=10)
        _until(lambda: status(p) != psutil.STATUS_STOPPED or None, "the watchdog to continue the process it knows", 5)
        # a process that has exited: no watchdog can be armed for it (and so nothing is sliced), none of its pids is kept
        gpid, gstarted = gone.pid, core_mod.proc_started(gone.pid)
        gone.kill()
        gone.wait(timeout=5)
        try:
            c._watchdog_spawn([("pid", gpid, gstarted)], [])
            raise AssertionError("a watchdog was armed for a process that no longer exists")
        except OSError:
            pass
        wd = c._watchdog_spawn([("pid", p.pid, started)], [(gpid, gstarted)])
        _kids.append(wd)
        assert str(gpid) not in wd.args[2], "an exited member is still in the watchdog: %s" % wd.args[2]
        c._watchdog_retire(wd)
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            jid = _own_job(c, sid, p)
            t = _fan_drive(c, 2500, _clock(), 3)
            rec = c._throttled[jid]
            rec["bg"].append((gpid, gstarted))
            c.heat_tick(t + 1)
            assert (gpid, gstarted) not in rec["bg"], "an exited member is kept"
    finally:
        try:
            os.kill(p.pid, signal.SIGCONT)
        except OSError:
            pass
        _reap_kids()


# ---------------------------------------------------------------------------- no fan readings
def _nofans(c, t, **line):
    c.fan_sample(dict({"ts": t, "fans": [], "thermal": "serious"}, **line), t=t)
    c.heat_tick(t)


def test_a_sensor_that_cannot_be_read_is_not_a_quiet_fan():
    p, _ = _child()
    try:
        # ({"ok": False, "fans_known": 0}: the monitor could not even read how many fans there are; not a Mac without fans)
        for how in ({"ok": False, "fans_known": 2}, {"fans_known": 2}, {"ok": False}, {"ok": False, "fans_known": 0}, {}):
            with _Heat() as h:
                c, sid = _heat_core("quiet")
                jid = _own_job(c, sid, p)
                held = c.create_job({"session_id": sid, "backend": "mac", "label": "heat-paused"})["job_id"]
                c.progress(held, {"step": 1})
                t = _fan_drive(c, 2500, _clock(), 3)
                assert c.heat["level"] == 3 and c.heat["status"] == "over"
                c.request_pause(held, "heat")
                c.report_state(held, {"state": "paused", "reason": "heat"})
                c._heat["paused"] = True
                # SMC stops answering, the monitor sends an empty list. Six minutes of it.
                del h.calls[:]
                for _ in range(72):
                    t += 5
                    _nofans(c, t, **how)
                assert c.heat["level"] == 3 and jid in c._throttled and c.throttle_plan, \
                    "%s: an unreadable sensor counted as quiet fans: %s" % (how, c.heat)
                assert c.job(held)["desired"] == "paused" and c.job(held)["reason"] == "heat", "%s: a heat pause was resumed on it" % how
                assert c.heat["status"] == "no_readings", "%s: status %s" % (how, c.heat["status"])
                st = c.build_state()
                assert st["heat"]["status"] == "no_readings" and st["mac"]["fans"] is None and st["mac"]["thermal"] == "serious", st["mac"]
                assert "no_readings" not in snap_text(c)
                # readings return, still over: it goes on where it was, without a second "over" line
                n_over = len(c.db.q("SELECT id FROM events WHERE msg LIKE 'Fans over your limit%'"))
                _fans(c, 2500, t + 1)
                t = _fan_after(c, 2500, t + 1, core_mod.HEAT_OVER_S, 4)
                assert c.heat["status"] == "over", c.heat
                assert len(c.db.q("SELECT id FROM events WHERE msg LIKE 'Fans over your limit%'")) == n_over
                # HEAT_NODATA_S without readings: the limit is suspended, and that is said
                # (half a minute between two of them is enough on the way there; the end is checked in steps of 5 s)
                for step in [5] + [30] * (core_mod.HEAT_NODATA_S // 30 - 3) + [5] * 16:
                    t += step
                    _nofans(c, t, **how)
                assert c.heat["level"] == 4 and c.job(held)["desired"] == "paused", "suspended before HEAT_NODATA_S"
                for _ in range(3):
                    t += 5
                    _nofans(c, t, **how)
                assert c.heat["level"] == 0 and not c._throttled and c.throttle_plan is None, c.heat
                assert c.job(held)["desired"] == "running", "a heat pause is held for good by a limit that cannot be checked"
                ev = c.db.q("SELECT * FROM events WHERE msg LIKE 'Fan readings unavailable for 30 min; limit suspended%'")
                assert len(ev) == 1 and ev[0]["private"], [e["msg"] for e in ev]
                for _ in range(40):
                    t += 5
                    _nofans(c, t, **how)
                assert len(c.db.q("SELECT id FROM events WHERE msg LIKE 'Fan readings unavailable%'")) == 1 and c.heat["status"] == "no_readings"
                t = _fan_time(c, 1500, t, 10)
                assert c.heat["status"] == "ok", c.heat
        # a Mac without fans says so: that is a reading (0 RPM), not a failure
        with _Heat():
            c, sid = _heat_core("quiet")
            t = time.time()
            for _ in range(20):
                t += 5
                _nofans(c, t, ok=True, fans_known=0)
            assert c.heat["status"] == "ok" and c.build_state()["mac"]["fans"] == [], c.heat
            # ...and so does an older monitor on a Mac nothing is known about (as before)
            c, sid = _heat_core("quiet")
            for _ in range(20):
                t += 5
                _nofans(c, t)
            assert c.heat["status"] == "ok"
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- a limit the fans can get under
def test_the_release_threshold_follows_the_fans_minimum():
    p, _ = _child()
    try:
        with _Heat() as h:
            # the fans here idle at 1350 RPM. A custom limit of 1600: limit - 300 = 1300 is under what they ever reach.
            c, sid = _heat_core("custom", fan_max_rpm=1700)
            jid = _own_job(c, sid, p)
            fan = lambda c, rpm, t: _fans(c, rpm, t, mn=1350)    # noqa
            t = _fan_drive(c, 1900, _clock(), 3, feed=fan)
            fan(c, 1450, t + 1)                                  # idling just above their minimum: under 1350 + 150
            t += 1
            for level in (2, 1, 0):
                t = _fan_after(c, 1450, t, core_mod.HEAT_COOL_STEP_S, level, feed=fan)
            assert c.heat["status"] == "ok" and not c._throttled, \
                "never released: the release threshold is under the fans' own minimum: %s" % c.heat
            assert c.fan_min == 1350
            assert c.fan_release_rpm(1700) == 1500 and c.fan_release_rpm(3500) == 3200 and c.fan_release_rpm(1500) == 1500
            # a custom limit below minimum + 300 is refused, with the reason; one at it is taken
            e = raises(400, c.update_settings, {"fan_limit": "custom", "fan_max_rpm": 1600})
            assert "1350" in e.msg and "1650" in e.msg, e.msg
            assert c.settings()["fan_max_rpm"] == 1700 and c.fan_limit_rpm() == 1700
            c.update_settings({"fan_max_rpm": 1650})
            c.update_settings({"fan_limit": "quiet"})
            raises(400, c.update_settings, {"fan_limit": "custom", "fan_max_rpm": 1500})
            c.update_settings({"max_cpu_cores": 4})              # (another setting is not held up by a limit stored earlier)
            # the minimum is remembered across a restart, before the first reading
            c2 = Core(c.db)
            assert c2.fan_min == 1350
            raises(400, c2.update_settings, {"fan_limit": "custom", "fan_max_rpm": 1600})
            # a Mac whose fans nothing is known about: the bounds as before
            c3, _sid = _heat_core("custom", fan_max_rpm=1500)
            assert c3.fan_min is None and c3.fan_release_rpm(1500) == 1200
        with _Heat() as h:
            # fans that settle between limit - 300 and the limit: one level down per HEAT_ATLIMIT_S, and what
            # was paused for heat comes back
            c, sid = _heat_core("balanced")
            jid = _own_job(c, sid, p)
            held = c.create_job({"session_id": sid, "backend": "mac", "label": "heat-paused"})["job_id"]
            c.progress(held, {"step": 1})
            desired = lambda: c.job(held)["desired"]             # noqa
            atlimit = core_mod.HEAT_ATLIMIT_S
            t = _fan_drive(c, 3600, _clock(), 3)
            c.request_pause(held, "heat")
            c.report_state(held, {"state": "paused", "reason": "heat"})
            c._heat["paused"] = True
            _fans(c, 3400, t + 1)                                # the first reading at or under the limit starts the clock
            t += 1
            for level in (2, 1, 0):
                t = _fan_after(c, 3400, t, atlimit, level)
            assert c.heat["status"] == "cooling" and desired() == "paused"
            # HEAT_RESUME_S after the last step down; exactly at the limit counts
            t = _fan_after(c, 3500, t, core_mod.HEAT_RESUME_S, "running", what=desired)
            assert c.heat["status"] == "ok"
            # one reading over the limit starts the clock again
            t = _fan_drive(c, 3600, t, 3)
            for k in range(1, atlimit + 1):                      # one second short of a step down
                _fans(c, 3400, t + k)
            assert c.heat["level"] == 3, c.heat
            t += atlimit
            _fans(c, 3550, t + 1)
            _fans(c, 3400, t + 2)
            _fan_after(c, 3400, t + 2, atlimit, 2)
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- stopping the coordinator
def _own_instance(tag):
    """A coordinator of this test's own on a free port (its own MLP_HOME), with one SSE client connected.
    -> (Popen, port, home, the open stream)."""
    port = free_port()
    home = os.path.join(TMP, "inst-%s-%d" % (tag, port))
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ, MLP_PORT=str(port), MLP_HOME=home, MLP_DB=os.path.join(home, "inst.db"))
    log = open(os.path.join(home, "coordinator.out"), "ab")
    p = subprocess.Popen([PY, "-m", "coordinator"], cwd=INSTALL, env=env, stdout=log, stderr=log)
    _kids.append(p)
    base = "http://127.0.0.1:%d" % port
    _until(lambda: _try_get(base + "/health") == "ok" or None, "the coordinator on :%d to start" % port, 20)
    stream = requests.get(base + "/stream", stream=True, timeout=60)
    lines = stream.iter_lines()         # kept: dropping the iterator closes the connection, and then there is no client
    first = next(lines)
    assert first.startswith(b"retry") or first.startswith(b"event"), first
    stream.kept = lines
    return p, port, home, stream


def _try_get(url):
    try:
        return requests.get(url, timeout=1).text
    except Exception:
        return None


def _exited(p, within):
    try:
        p.wait(timeout=within)
        return True
    except subprocess.TimeoutExpired:
        return False


def test_sigterm_stops_the_coordinator_while_a_dashboard_is_connected():
    import signal
    p, port, home, stream = _own_instance("term")
    try:
        p.send_signal(signal.SIGTERM)                            # this test's own coordinator
        assert _exited(p, 8), "SIGTERM with an SSE client connected: the process is still there after 8 s"
        s_ = socket.socket()
        try:
            assert s_.connect_ex(("127.0.0.1", port)) != 0
        finally:
            s_.close()
    finally:
        stream.close()
        _reap_kids()


def test_on_the_way_out_dashboards_are_let_go_and_nothing_stays_slowed():
    import signal
    stop, cont = int(signal.SIGSTOP), int(signal.SIGCONT)
    a = app_mod()
    c = a.core
    assert hasattr(a, "request_shutdown"), "nothing tells the app that the coordinator is stopping"
    p, _ = _child()
    q = asyncio.Queue(maxsize=4)
    for i in range(4):
        q.put_nowait("event: sys\ndata: {}\n\n")                 # a slow client: its queue is full
    a.clients.add(q)
    saved = (c.heat["level"], dict(c._heat))
    try:
        with _Heat() as h:
            c.guard_tick(sample())
            c.update_settings({"fan_limit": "quiet"})
            sid = c.register_session({"name": "s110"})["session_id"]
            jid = _own_job(c, sid, p, label="slowed110")
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3 and jid in c._throttled and c.throttle_plan
            seen = []

            def mid(s_):
                if seen:
                    return
                assert h.calls == [("kill", p.pid, stop)]
                a.request_shutdown()                             # the exit signal arrives while the job is stopped in a slice
                a._on_stopping()                                 # (what the event loop runs for it)
                seen.append(list(h.calls))
            c.throttle_cycle(sleep=mid)
            assert seen[0] == [("kill", p.pid, stop), ("kill", p.pid, cont)], "not continued before the exit: %s" % seen
            assert not c._throttled and c.throttle_plan is None and ("-B", p.pid) in h.policy()
            # every stream is told to end, also one whose queue was full
            got = []
            while not q.empty():
                got.append(q.get_nowait())
            assert got and got[-1] is None, "an SSE client is not told to go: %s" % [type(x) for x in got]
            # ...and nothing is slowed again while it is on its way out
            del h.calls[:]
            _fans(c, 2500, t + 40)
            assert a.heat_step() is True
            t = time.time() + 400
            for i in range(30):
                c.fan_sample({"ts": t, "fans": [{"rpm": 2500, "min": 1200, "max": 6000}], "thermal": "fair"}, t=time.time())
                assert a.heat_step() is True
            assert not c._throttled and c.throttle_plan is None and not h.calls
    finally:
        a.clients.discard(q)
        a._stopping["v"] = False if hasattr(a, "_stopping") else None
        c.heat_release_all("test")
        c.update_settings({"fan_limit": "full"})
        c.cancel(jid) if "jid" in dir() else None
        _reap_kids()
    # uvicorn is given 3 s for what is still open, and the exit signal reaches the app first
    main = open(os.path.join(INSTALL, "coordinator", "__main__.py")).read()
    assert "timeout_graceful_shutdown=3" in main and "request_shutdown" in main, "the server would wait for open streams for good"


# ============================================================================ for the dashboard's board: ended_at, waiting_since, a relaunch count, job history
def test_board_jobs_say_when_they_ended_and_how_often_they_were_relaunched():
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s", "cwd": TMP})["session_id"]
        view = lambda jid: [j for j in c.build_state()["jobs"] if j["id"] == jid][0]  # noqa
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "ends"})["job_id"]
        assert view(jid).get("ended_at", 0) is None and view(jid).get("relaunches", None) == 0, \
            {k: view(jid).get(k, "missing") for k in ("ended_at", "relaunches")}
        t0 = time.time()
        c.report_state(jid, {"state": "finished"})
        assert t0 - 1 <= view(jid)["ended_at"] <= time.time() + 1
        ended = view(jid)["ended_at"]
        c.progress(jid, {"step": 9})                             # a late report does not move it
        c.report_state(jid, {"state": "finished"})
        assert view(jid)["ended_at"] == ended
        c.report_state(jid, {"state": "running"})                # started again: it has not ended
        assert view(jid)["ended_at"] is None
        c.cancel(jid)
        c.report_state(jid, {"state": "finished", "end_reason": "cancelled"})
        assert view(jid)["state"] == "finished" and view(jid)["ended_at"] >= ended
        # a job that finished before the column existed: the time of its last change stands in
        c.db.x("UPDATE jobs SET ended_at=NULL, updated_at=? WHERE id=?", (1234567.0, jid))
        assert c.job_view(c.job(jid))["ended_at"] == 1234567.0  # (too old for the state: GET /jobs/{id} and the paged list show it)
        assert "ended_at" not in json.dumps(c.public_snapshot()["jobs"]), "(local only)"
        # relaunches: every time the coordinator starts the job again itself, or hands the relaunch to its session
        mac, _l = _crashed_job(c, sid, "relaunched")
        assert view(mac)["relaunches"] == 0
        c.request_resume(mac)
        assert _adopt(c) == 1 and view(mac)["relaunches"] == 1
        os.killpg(c.job(mac)["pid"], 9)         # (the group: a shell may have started the command as a child)
        c.children[c.job(mac)["pid"]].wait(timeout=5)
        _until(lambda: not core_mod.group_members(c.job(mac)["pid"]) or None, "the whole group to end", 5)
        c.db.update("jobs", "id", mac, {"updated_at": time.time() - 600})
        c.check_jobs()
        c.request_resume(mac)
        assert view(mac)["relaunches"] == 2
        kg = _released_kaggle(c)
        c.request_resume(kg)
        assert view(kg)["relaunches"] == 0, "counted before the push went out"
        c.pending_kaggle.discard(kg)
        with _Kaggle():
            assert c.kaggle_push(kg)[0] is True
        assert view(kg)["relaunches"] == 1
        s2, co = _released_colab(c, label="board-colab")
        c.request_resume(co)
        assert view(co)["relaunches"] == 1 and len(_relaunches(c, s2)) == 1
    finally:
        _reap_kids()


def test_board_what_waits_says_since_when():
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s", "cwd": TMP})["session_id"]
        c.update_settings({"max_mac_jobs": 1})
        a = c.request_lease({"session_id": sid, "backend": "mac"})
        b = c.request_lease({"session_id": sid, "backend": "mac"})
        assert (a["status"], b["status"]) == ("granted", "queued")
        st = c.build_state()
        rows = {l["id"]: l for l in st["leases"]}
        created = c.db.one("SELECT created_at FROM leases WHERE id=?", (b["lease_id"],))["created_at"]
        assert rows[b["lease_id"]].get("waiting_since") == created and rows[a["lease_id"]].get("waiting_since", 0) is None, \
            (rows[a["lease_id"]].get("waiting_since", "missing"), rows[b["lease_id"]].get("waiting_since", "missing"))
        assert [q["waiting_since"] for q in st["queue"]] == [created]
        # a job whose relaunch waits for admission
        view = lambda jid: [j for j in c.build_state()["jobs"] if j["id"] == jid][0]  # noqa
        jid, _l = _crashed_job(c, sid, "waits")
        assert view(jid).get("waiting_since", 0) is None
        t0 = time.time()
        c.request_resume(jid)
        assert _waiting(c, jid) and _adopt(c) == 0
        since = view(jid)["waiting_since"]
        assert since is not None and t0 - 1 <= since <= time.time() + 1
        c.schedule()
        c.schedule()
        assert view(jid)["waiting_since"] == since, "it moves with every scheduling round"
        c.release_lease(b["lease_id"])
        c.release_lease(a["lease_id"])                           # its turn: it starts, and no longer waits
        assert _adopt(c) == 1 and view(jid)["waiting_since"] is None
        # paused while it waits: not waiting any more; resumed again: a new wait
        j2, _l = _crashed_job(c, sid, "waits again")
        c.request_resume(j2)
        first = view(j2)["waiting_since"]
        assert first is not None
        c.request_pause(j2, "user")
        assert view(j2)["waiting_since"] is None
        c.db.x("UPDATE jobs SET waiting_since=? WHERE id=?", (first - 500, j2))      # (as a path that missed clearing it would leave it)
        assert view(j2)["waiting_since"] is None, "shown for a job that is not waiting"
        c.request_resume(j2)
        assert view(j2)["waiting_since"] >= first, "an old wait's time is shown for a new wait"
    finally:
        _reap_kids()


def test_board_finished_jobs_can_be_paged_through():
    sid = api("POST", "/sessions", {"name": "history"})["session_id"]
    ids = []
    for i in range(5):
        jid = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "hist-%d" % i})["job_id"]
        api("POST", "/jobs/%s/state" % jid, {"state": "finished"})
        ids.append(jid)
        time.sleep(0.02)
    live = api("POST", "/jobs", {"session_id": sid, "backend": "mac", "label": "hist-live"})["job_id"]
    plain = api("GET", "/jobs")
    assert isinstance(plain, list) and live in [j["id"] for j in plain], "GET /jobs without parameters changed"
    page = api("GET", "/jobs?state=finished&limit=2")
    assert [j["id"] for j in page] == [ids[4], ids[3]], [j["label"] for j in page]
    assert all(j["state"] == "finished" and j["ended_at"] and "progress" in j and "throttle" in j for j in page), page[0]
    nxt = api("GET", "/jobs?state=finished&limit=2&before=%r" % page[-1]["ended_at"])
    assert [j["id"] for j in nxt] == [ids[2], ids[1]], [j["label"] for j in nxt]
    last = api("GET", "/jobs?state=finished&limit=2&before=%r" % nxt[-1]["ended_at"])
    mine = [j["id"] for j in last if j["id"] in ids]
    assert mine == [ids[0]], [j["label"] for j in last]
    assert live not in [j["id"] for j in api("GET", "/jobs?state=finished&limit=200")]
    assert [j["id"] for j in api("GET", "/jobs?state=running&limit=200") if j["id"] == live] == [live]
    api("GET", "/jobs?state=bogus", status=400)
    api("GET", "/jobs?state=finished&limit=0", status=400)
    api("GET", "/jobs?state=finished&limit=100000", status=400)
    # older than the 7 days the state shows
    c = mk()
    old = c.create_job({"backend": "mac", "label": "last month"})["job_id"]
    c.report_state(old, {"state": "finished"})
    c.db.x("UPDATE jobs SET ended_at=?, updated_at=? WHERE id=?", (time.time() - 30 * 86400, time.time() - 30 * 86400, old))
    assert old not in [j["id"] for j in c.build_state()["jobs"]]
    assert [j["id"] for j in c.jobs_page("finished", None, 10)] == [old]
    api("POST", "/jobs/%s/cancel" % live)


# ---------------------------------------------------------------------------- a detached job's reason
def test_a_detached_jobs_reason_names_no_other_job():
    p, _ = _child()
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        a = _own_job(c, sid, p, "public-a")
        c.create_job({"session_id": sid, "backend": "mac", "label": "secret-b-label", "private": True,
                      "pid": p.pid, "self_pid": True})
        ja = c.job(a)
        assert ja["state"] == "needs_relaunch" and "detached" in (ja["reason"] or ""), (ja["state"], ja["reason"])
        assert "secret-b-label" not in (ja["reason"] or ""), "the successor's label is in the detached job's reason: %s" % ja["reason"]
        assert "secret-b-label" not in snap_text(c)
        assert [e for e in c.db.q("SELECT * FROM events WHERE job_id=? AND private=1", (a,)) if "secret-b-label" in e["msg"]], \
            "the private event lost the successor's label"
        # a reason written by an older version still names the other job: sanitized when it is published
        c.db.update("jobs", "id", a, {"reason": "detached: its process now runs 'secret-b-label'"})
        snap = c.public_snapshot()
        assert "secret-b-label" not in json.dumps(snap)
        assert [j["reason"] for j in snap["jobs"] if j["id"] == a] == ["detached: its process now runs another job"], \
            [j["reason"] for j in snap["jobs"] if j["id"] == a]
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- what public anomaly flags are made of
def _loss(c, sid, run, step, value):
    c.add_metrics({"session_id": sid, "run": run, "name": "loss", "step": step, "value": value})


def test_a_public_anomaly_never_quotes_withheld_metrics():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    for i in range(12):
        _loss(c, sid, "r131", i, 1.0)
    # the round-5 boundary is drawn after these rows (as on a database that had them when that version started)
    c.boundary["metrics"] = c.db.one("SELECT MAX(id) AS m FROM metrics")["m"] + 1
    _loss(c, sid, "r131", 12, 10.0)
    snap = c.public_snapshot()
    assert len(snap["metrics"]["r131|loss"]["points"]) == 1, snap["metrics"]["r131|loss"]["points"]
    assert "rolling median" not in json.dumps(snap), "a public flag quotes the median of withheld rows: %s" % [
        f["msg"] for f in snap["flags"]]
    # once enough public rows are there, a spike is flagged in public as before
    for i in range(13, 25):
        _loss(c, sid, "r131", i, 1.0)
    _loss(c, sid, "r131", 25, 50.0)
    snap = c.public_snapshot()
    assert [f for f in snap["flags"] if "rolling median" in f["msg"]], "a spike over public rows is not flagged"
    assert [e for e in snap["events"] if "rolling median" in e["msg"]]
    # stall: the best value came from rows before the boundary
    c2 = mk()
    sid2 = c2.register_session({"name": "s"})["session_id"]
    for s in range(0, 101, 10):
        _loss(c2, sid2, "r131s", s, 0.1)
    c2.boundary["metrics"] = c2.db.one("SELECT MAX(id) AS m FROM metrics")["m"] + 1
    for s in range(600, 701, 10):
        _loss(c2, sid2, "r131s", s, 0.5)
    c2.periodic_checks()
    assert "has not improved" not in snap_text(c2), "a stall flag judged by withheld rows is public"


def test_flags_from_before_the_fix_and_from_withheld_inputs_are_withheld():
    c = mk()
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "j131"})["job_id"]
    t = time.time()
    # as an older version stored them: no record of what they were computed from
    old = "loss jumped to 9, over 3x its rolling median 0.12 (run 'old131')"
    c.db.insert("flags", {"session_id": sid, "job_id": jid, "rule": "loss_spike", "key": "old131|loss|spike", "msg": old,
                          "private": 0, "created_at": t})
    c.db.insert("events", {"session_id": sid, "job_id": jid, "msg": "Anomaly flag: " + old, "level": "warn",
                           "source": "claude", "private": 0, "created_at": t})
    stall = "acc in run 'old131' has not improved for 500 steps"
    c.db.insert("events", {"session_id": sid, "msg": "Anomaly flag: " + stall, "level": "warn", "source": "claude",
                           "private": 0, "created_at": t})
    vram = "VRAM above 90% (95%) on 'j131'"
    c.db.insert("events", {"session_id": sid, "msg": "Anomaly flag: " + vram, "level": "warn", "source": "claude",
                           "private": 0, "created_at": t})
    text_ = snap_text(c)
    assert "0.12" not in text_ and "has not improved" not in text_, "an old flag that quotes a withheld metric is published"
    assert vram in text_, "a flag that quotes no metric rows is withheld too"
    # computed from rows before the boundary while the user published them, then the user takes that back
    c2 = mk()
    sid2 = c2.register_session({"name": "s"})["session_id"]
    for i in range(12):
        _loss(c2, sid2, "pre131", i, 1.0)
    c2.boundary["metrics"] = c2.db.one("SELECT MAX(id) AS m FROM metrics")["m"] + 1
    c2.update_settings({"publish_unmarked": True})
    _loss(c2, sid2, "pre131", 12, 10.0)
    assert "rolling median" in snap_text(c2), "(with the old rows published, the flag over them is public)"
    c2.update_settings({"publish_unmarked": False})
    assert "rolling median" not in snap_text(c2), "the flag (or its line) still quotes rows that are withheld now"


# ---------------------------------------------------------------------------- signed links
def test_credentials_in_link_parameters_are_removed():
    c = mk()
    url = ("https://bucket.s3.amazonaws.com/runs/model.pt?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKXX%2F2026"
           "&x-amz-signature=0a1b2c&X-Goog-Signature=f00d&sig=abc123&se=2026-12-01&sp=r&sv=2024&sr=b&skoid=o1&sktid=t1"
           "&Signature=SiGnAtUrE&Policy=p0l&Key-Pair-Id=K9&code=c0de&password=hunter2&secret=s3&token=t0k&apikey=k1"
           "&api_key=k2&key=k3&auth=a1&access_token=at1&page=2&id=AbCdEfGh12345678IjKlMnOp90QrStUv")
    out = c.scrub("weights at %s (see above)" % url)
    for leaked in ("0a1b2c", "f00d", "abc123", "2026-12-01", "o1", "t1", "SiGnAtUrE", "p0l", "K9", "c0de", "hunter2",
                   "s3&", "t0k", "k1", "k2", "k3", "a1", "at1", "AKXX", "AbCdEfGh12345678IjKlMnOp90QrStUv"):
        assert leaked not in out, "%s is left in %s" % (leaked, out)
    assert out.startswith("weights at https://bucket.s3.amazonaws.com/runs/model.pt?") and "page=2" in out and \
        out.endswith(" (see above)"), out
    assert "sig=[secret]" in out and "X-Amz-Algorithm=[secret]" in out, out
    # a baseline's source_url and a comparison panel's row: the same in the public snapshot
    sid = c.register_session({"name": "s"})["session_id"]
    c.add_baseline({"session_id": sid, "metric": "acc", "value": 0.9, "source": "research",
                    "source_url": "https://example.org/paper.pdf?sig=SECRETSIG1&v=1"})
    c.upsert_panel({"session_id": sid, "panel_id": "p132", "title": "t", "kind": "comparison",
                    "spec": {"metric": "acc", "rows": [{"label": "x", "value": 1, "source": "research",
                                                        "source_url": "https://e.org/x?token=SECRETTOK2#access_token=SECRETFRAG3"}]}})
    text_ = snap_text(c)
    assert "SECRETSIG1" not in text_ and "SECRETTOK2" not in text_ and "SECRETFRAG3" not in text_, text_
    assert "https://example.org/paper.pdf?sig=[secret]&v=1" in text_


# ---------------------------------------------------------------------------- what the slices may stop
def _status(p):
    import psutil
    return psutil.Process(p.pid).status()


def _really(sig, pid):
    """A real signal to a process this test started (os.kill may be faked by _Heat meanwhile)."""
    _REAL_KILL(pid, sig)


_REAL_KILL = os.kill


def test_a_process_someone_else_stopped_is_never_sliced_or_continued():
    import signal
    import psutil
    p, _ = _child()
    try:
        _really(signal.SIGSTOP, p.pid)
        _until(lambda: _status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            jid = _own_job(c, sid, p)
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3 and jid in c._throttled
            assert not (c.throttle_plan and [x for x in c.throttle_plan[1] if x[1] == p.pid]), \
                "a process that was already stopped is in the slice plan: %s" % (c.throttle_plan,)
            c.throttle_cycle(sleep=lambda s_: None)
            assert not [x for x in h.calls if x[1] == p.pid], "signals to a process somebody else had stopped: %s" % h.calls
            # running again: sliced; stopped by somebody else right before a slice: neither stopped nor continued
            _really(signal.SIGCONT, p.pid)
            _until(lambda: _status(p) != psutil.STATUS_STOPPED or None, "the child to run", 5)
            c.heat_tick(t + 1)
            assert c.throttle_plan and [x for x in c.throttle_plan[1] if x[1] == p.pid], (c.throttle_plan,)
            _really(signal.SIGSTOP, p.pid)
            _until(lambda: _status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
            del h.calls[:]
            c.throttle_cycle(sleep=lambda s_: None)
            assert not [x for x in h.calls if x[1] == p.pid], "a stop that was not ours was continued: %s" % h.calls
            assert not c._stopped_now
    finally:
        try:
            _really(signal.SIGCONT, p.pid)
        except OSError:
            pass
        _reap_kids()


def test_a_group_with_a_stopped_member_is_never_sliced():
    import signal
    import psutil
    try:
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "fam", "resume_cmd": _py(FAMILY), "cwd": TMP})["job_id"]
            leader, words = _launch(c, jid)
            member = int(words[0])
            _really(signal.SIGSTOP, member)
            _until(lambda: psutil.Process(member).status() == psutil.STATUS_STOPPED or None, "the member to stop", 5)
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.heat["level"] == 3 and jid in c._throttled
            assert not c.throttle_plan, "a group with a stopped member is sliced: %s" % (c.throttle_plan,)
            c.throttle_cycle(sleep=lambda s_: None)
            assert not [x for x in h.calls if x[0] == "killpg"], h.calls
            _really(signal.SIGCONT, member)
            _until(lambda: psutil.Process(member).status() != psutil.STATUS_STOPPED or None, "the member to run", 5)
            c.heat_tick(t + 1)
            assert c.throttle_plan, "(running again: sliced)"
    finally:
        try:
            _really(signal.SIGCONT, member)
            os.killpg(leader.pid, signal.SIGKILL)       # the group this test's Core started
        except Exception:
            pass
        _reap_kids()


def test_only_private_memory_is_credited_against_a_reservation():
    # (the measure is the private memory footprint, proc_pid_rusage's
    # ri_phys_footprint, what Activity Monitor shows; macOS lets no process read another one's USS. USS only
    # where the footprint cannot be read and USS can; neither: nothing is credited)
    import psutil
    p, _ = _child()
    real_full, real_info = psutil.Process.memory_full_info, psutil.Process.memory_info
    real_fp = getattr(core_mod, "proc_footprint", None)
    gib = 1073741824

    class Full(object):
        def __init__(self, uss, rss):
            self.uss, self.rss = uss, rss
    try:
        c = mk()
        c.guard_tick(sample(avail=30))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = _own_job(c, sid, p)
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 24})["lease_id"]
        g = c.db.one("SELECT * FROM leases WHERE id=?", (lid,))
        # three workers mapping one 8 GiB dataset each show 8 GiB RSS; what is theirs alone is 1 GiB
        psutil.Process.memory_info = lambda self: Full(gib, 8 * gib) if self.pid == p.pid else real_info(self)
        psutil.Process.memory_full_info = lambda self: Full(3 * gib, 8 * gib) if self.pid == p.pid else real_full(self)
        core_mod.proc_footprint = lambda pid: gib if pid == p.pid else (real_fp(pid) if real_fp else None)
        c._rss.clear()
        assert abs(c._promised_gb(g) - 23.0) < 0.01, "credited something else than the private footprint: %s" % c._promised_gb(g)
        # the footprint cannot be read, USS can: USS
        core_mod.proc_footprint = lambda pid: None if pid == p.pid else (real_fp(pid) if real_fp else None)
        c._rss.clear()
        assert abs(c._promised_gb(g) - 21.0) < 0.01, c._promised_gb(g)
        # neither: nothing is credited, the whole reservation stays charged

        def denied(self):
            if self.pid == p.pid:
                raise psutil.AccessDenied(self.pid)
            return real_full(self)
        psutil.Process.memory_full_info = denied
        c._rss.clear()
        assert c._promised_gb(g) == 24.0, c._promised_gb(g)
    finally:
        psutil.Process.memory_full_info, psutil.Process.memory_info = real_full, real_info
        if real_fp is not None:
            core_mod.proc_footprint = real_fp
        elif hasattr(core_mod, "proc_footprint"):
            del core_mod.proc_footprint
        _reap_kids()


ALLOCATES = "import time; x = b'\\x01' * (300 * 1048576); print('ready', flush=True); time.sleep(300)"


def test_a_real_childs_footprint_is_read_and_credited():
    p, _ = _child(ALLOCATES)                                # it really holds 300 MiB of its own
    try:
        assert hasattr(core_mod, "proc_footprint"), "no private footprint reader"
        fp = core_mod.proc_footprint(p.pid)
        want = 300 * 1048576
        assert fp is not None and abs(fp - want) <= 0.2 * want, "footprint %r for a 300 MiB allocation" % fp
        c = mk()
        c.guard_tick(sample(avail=30))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = _own_job(c, sid, p)
        gb = c._job_rss_gb(c.job(jid))
        assert gb is not None and abs(gb - want / 1073741824.0) <= 0.2 * want / 1073741824.0, gb
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 4})["lease_id"]
        promised = c._promised_gb(c.db.one("SELECT * FROM leases WHERE id=?", (lid,)))
        assert 3.6 < promised < 3.8, "4 GB minus about 0.3 GB the job holds: %s" % promised
        # a process that has gone: no footprint
        p.kill()
        p.wait(timeout=5)
        assert core_mod.proc_footprint(p.pid) is None
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- a live group whose leader is gone
LEADER_EXITS = ("import subprocess, sys; k = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); "
                "print('ready %d' % k.pid, flush=True)")


def test_the_guard_stops_a_launched_group_whose_leader_has_exited():
    import signal
    leader = l2 = None
    try:
        c = mk()
        c.guard_tick(sample(swap=5000))
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "wrapper", "resume_cmd": _py(LEADER_EXITS), "cwd": TMP})["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 4, "cpu_cores": 1})["lease_id"]
        c.db.update("jobs", "id", jid, {"reported": 1})
        leader, words = _launch(c, jid)
        worker = int(words[0])
        _until(lambda: core_mod.proc_state(leader.pid, c.job(jid)["pid_started"]) == "dead" or None, "the leader to exit", 10)
        assert c._group_state(jid) == "alive" and core_mod.proc_state(worker, None) == "alive"
        # the swap grows while the worker allocates: the guard must not take that as the new baseline
        c.guard_tick(sample(swap=5300))
        c.guard_tick(sample(swap=5300))
        j = c.job(jid)
        assert c.guard["status"] == "tripped" and c.guard["swap_baseline_mb"] == 5000, \
            "the growth was absorbed while the group still runs: baseline %s" % c.guard["swap_baseline_mb"]
        assert j["exit_after_save"] and j["state"] == "pausing" and jid in c._stops and c._stops[jid]["kind"] == "group", \
            (j["state"], j["exit_after_save"], c._stops.get(jid))
        assert _lease_status(c, lid) == "granted", "the lease of a group that still runs was released"
        # it is stopped through the group gate
        with _FakeSignals() as fs:
            _grace_over(c, jid)
            c.guard_tick(sample(swap=5300))
            assert ("killpg", leader.pid, int(signal.SIGTERM)) in fs.calls, fs.calls
        # a Pause or Cancel of such a job does not take it to be stopped either
        c2 = mk()
        c2.guard_tick(sample())
        sid2 = c2.register_session({"name": "s"})["session_id"]
        jid2 = c2.create_job({"session_id": sid2, "backend": "mac", "label": "wrapper2", "resume_cmd": _py(LEADER_EXITS), "cwd": TMP})["job_id"]
        c2.db.update("jobs", "id", jid2, {"reported": 1})
        l2, w2 = _launch(c2, jid2)
        _until(lambda: core_mod.proc_state(l2.pid, c2.job(jid2)["pid_started"]) == "dead" or None, "the leader to exit", 10)
        c2.request_pause(jid2, "user")
        # Pause freezes the group in place: the member that is still running really is stopped
        j2 = c2.job(jid2)
        assert j2["state"] == "paused" and jid2 in c2._frozen and not j2["exited"], (j2["state"], j2["exited"])
        _until(lambda: core_mod.psutil.Process(int(w2[0])).status() == core_mod.psutil.STATUS_STOPPED or None,
               "the group member to be stopped", 5)
        c2.cancel(jid2)
        assert c2.job(jid2)["state"] != "finished", "cancelled at once although its group still runs"
    finally:
        for x in (leader, l2):
            if x is not None:
                try:
                    os.killpg(x.pid, signal.SIGKILL)        # the groups this test's Cores started
                except OSError:
                    pass
        _reap_kids()


def test_cancelling_a_frozen_job_ends_it():
    import psutil
    leader = c = None
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "frozen", "resume_cmd": _py(FAMILY), "cwd": TMP})["job_id"]
        c.db.update("jobs", "id", jid, {"reported": 1})
        leader, words = _launch(c, jid)
        member = psutil.Process(int(words[0]))
        c.request_pause(jid, "user")
        _until(lambda: member.status() == psutil.STATUS_STOPPED or None, "the group member to be stopped", 5)
        c.cancel(jid)
        # a stopped process can neither save nor exit: it has to be continued and told to end, or the Cancel never completes
        assert jid not in c._frozen

        def ended():
            c.guard_tick(sample())
            c.check_jobs()
            return c.job(jid)["state"] == "finished" or None
        _until(ended, "the cancelled job to finish (%s)" % c.job(jid)["state"], 10)
        assert c.job(jid)["end_reason"] == "cancelled" and not member.is_running(), (c.job(jid)["end_reason"], member)
    finally:
        if c is not None:
            c.heat_shutdown()                       # continues whatever is still stopped
        if leader is not None:
            try:
                os.killpg(leader.pid, 9)            # the group this test's Core started
            except OSError:
                pass
        _reap_kids()


# ---------------------------------------------------------------------------- a process that is still there after it exited
def test_a_kernel_that_stays_alive_after_exiting_keeps_its_lease():
    import signal
    p, _ = _child()                                         # stands in for the notebook kernel
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "nb", "pid": p.pid, "self_pid": True,
                            "resume_cmd": _py(PLAIN), "cwd": TMP})["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 4, "cpu_cores": 1})["lease_id"]
        c.progress(jid, {"step": 5, "pid": p.pid, "self_pid": True})
        c.request_pause(jid, "user")
        c.progress(jid, {"step": 5, "state": "paused", "reason": "user", "exited": True, "process_alive": True,
                         "pid": p.pid, "self_pid": True})
        assert _lease_status(c, lid) == "granted", "the lease of a kernel that still holds its memory was released"
        flags = [f["msg"] for f in c.db.q("SELECT msg FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,))]
        assert [m for m in flags if "still alive after it reported exiting" in m], flags
        for _ in range(2):
            c.check_jobs()
            c.reap()
        assert _lease_status(c, lid) == "granted"
        # Resume waits for it
        c.request_resume(jid)
        j = c.job(jid)
        assert j["state"] == "resuming" and "the old process is still running" in (j["reason"] or ""), (j["state"], j["reason"])
        assert _adopt(c) == 0
        # it ends: the lease goes, the flag is resolved, the relaunch goes ahead
        p.kill()
        p.wait(timeout=5)
        c.check_jobs()
        assert not c.db.q("SELECT id FROM flags WHERE job_id=? AND rule='lingering' AND resolved_at IS NULL", (jid,))
        assert _lease_status(c, lid) == "released"
        c.schedule()
        assert _adopt(c) == 1 and c.job(jid)["state"] == "resuming", c.job(jid)["state"]
    finally:
        _reap_kids()


def test_the_guard_ends_a_kernel_that_stays_after_its_stop():
    import signal
    p, _ = _child()
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "nb2", "pid": p.pid, "self_pid": True})["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 4, "cpu_cores": 1})["lease_id"]
        c.progress(jid, {"step": 5, "pid": p.pid, "self_pid": True})
        c.guard_tick(sample(avail=5))
        c.guard_tick(sample(avail=5))
        assert jid in c._stops and c.job(jid)["exit_after_save"]
        c.report_state(jid, {"state": "paused", "reason": "guard", "exited": True, "process_alive": True, "pid": p.pid,
                             "self_pid": True})
        c.guard_tick(sample(avail=5))
        assert jid in c._stops and _lease_status(c, lid) == "granted", "the stop counted as complete while the kernel lives"
        with _FakeSignals() as fs:
            _grace_over(c, jid)
            c.guard_tick(sample(avail=5))
            assert ("kill", p.pid, int(signal.SIGTERM)) in fs.calls, fs.calls
        assert [m for m in _forced(c) if "kernel" in m], _forced(c)
    finally:
        _reap_kids()


def test_an_ordinary_exit_releases_the_lease_once_the_process_is_gone():
    p, _ = _child()
    try:
        c = mk()
        c.guard_tick(sample())
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "plain", "pid": p.pid, "self_pid": True})["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 4, "cpu_cores": 1})["lease_id"]
        c.progress(jid, {"step": 5, "pid": p.pid, "self_pid": True})
        c.request_pause(jid, "user")
        # mlp.py says it exits and is still there for a moment
        c.report_state(jid, {"state": "paused", "reason": "user", "exited": True, "pid": p.pid, "self_pid": True})
        assert _lease_status(c, lid) == "granted", "released before the process that holds the memory has gone"
        c.check_jobs()
        assert not c.db.q("SELECT id FROM flags WHERE job_id=?", (jid,)), "flagged at once, without process_alive"
        c.db.update("jobs", "id", jid, {"linger_since": time.time() - 60})
        c.check_jobs()
        assert c.db.q("SELECT id FROM flags WHERE job_id=? AND rule='lingering' AND resolved_at IS NULL", (jid,)), \
            "still there a minute after it said it exited, and nobody is told"
        p.kill()
        p.wait(timeout=5)
        c.check_jobs()
        assert _lease_status(c, lid) == "released"
    finally:
        _reap_kids()


# ---------------------------------------------------------------------------- the last drain
def test_what_the_relay_holds_for_a_cancelled_cloud_job_is_still_collected():
    a = app_mod()
    c = a.core
    jid = c.create_job({"backend": "colab", "label": "late137"})["job_id"]
    r = _DrainRelay(a)
    try:
        r.post(jid, {"kind": "progress", "step": 40}, {"kind": "metrics", "metrics": [_m("loss137", 40, 0.5)]},
               {"kind": "event", "msg": "epoch 3 done (137)"}, {"kind": "progress", "state": "running", "step": 41})
        c.cancel(jid)                                       # nothing ever reached the Mac: finished at once
        assert c.job(jid)["state"] == "finished"
        assert jid in [j["id"] for j in a.cloud_jobs_live()], "a cancelled job left the drain population with items at the relay"
        _run(a.relay_drain())
        j = c.job(jid)
        assert (j["state"], j["end_reason"]) == ("finished", "cancelled"), "a late item changed the finished job's state"
        assert j["step"] == 41 and c.db.q("SELECT id FROM metrics WHERE job_id=? AND name='loss137'", (jid,)) and \
            c.db.q("SELECT id FROM events WHERE job_id=? AND msg='epoch 3 done (137)'", (jid,)), "the relay's backlog was lost"
        assert r.left(jid) == (0, 0)
        assert jid in [j["id"] for j in a.cloud_jobs_live()], "(only a drain that finds nothing more ends it)"
        _run(a.relay_drain())
        assert jid not in [j["id"] for j in a.cloud_jobs_live()], "a finished job stays in the drain population for good"
        # a failed drain proves nothing: a finished job with items left stays
        jid2 = c.create_job({"backend": "kaggle", "label": "late137b"})["job_id"]
        r.post(jid2, {"kind": "progress", "step": 7})
        c.cancel(jid2)
        r.fail = lambda p_: True
        _run(a.relay_drain())
        r.fail = None
        assert jid2 in [j["id"] for j in a.cloud_jobs_live()]
        _run(a.relay_drain())
        _run(a.relay_drain())
        assert c.job(jid2)["step"] == 7 and jid2 not in [j["id"] for j in a.cloud_jobs_live()]
    finally:
        r.close()


# ---------------------------------------------------------------------------- a cloud job's lease and the reaper
def test_a_relay_outage_does_not_release_a_live_cloud_jobs_lease():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "colab", "label": "c138"})["job_id"]
    lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "colab", "gpu": True})["lease_id"]
    assert _lease_status(c, lid) == "granted"
    c.progress(jid, {"step": 5}, via_relay=True)
    old = time.time() - 900
    c.db.update("jobs", "id", jid, {"last_progress_at": old, "running_since": old, "created_at": old})
    c.db.update("leases", "id", lid, {"granted_at": old})
    c.db.update("sessions", "id", sid, {"last_heartbeat": old})
    c.last_wake_at = old - 3600
    c.started_at = old - 3600
    c.drain_pass(False)                                     # the relay cannot be reached
    c.reap()
    assert _lease_status(c, lid) == "granted", "a stale session and a failed drain released a live cloud job's lease"
    c.reap()
    assert _lease_status(c, lid) == "granted"
    # two complete drains since its last report, and nothing from it for 15 minutes: presumed gone, released
    c.drain_pass(True, jobs=[jid])
    c.drain_pass(True, jobs=[jid])
    c.reap()
    assert _lease_status(c, lid) == "released"


# ---------------------------------------------------------------------------- min_restore_step
def test_control_docs_carry_the_lowest_step_a_job_may_resume_from():
    c = mk()
    for backend in ("mac", "kaggle"):
        jid = c.create_job({"backend": backend, "label": "n1-" + backend})["job_id"]
        doc = (lambda: c.control(c.job(jid))) if backend == "mac" else (lambda: c.relay_control_doc(c.job(jid)))
        assert "min_restore_step" in doc() and doc()["min_restore_step"] is None, "nothing is known yet: %s" % doc()
        c.db.update("jobs", "id", jid, {"step": 1000, "step_rate": 0.7})
        m = doc()["min_restore_step"]
        assert m == 370, m                                  # 1000 - 0.7 * 900 s
        # the same line as the coordinator's own hold
        assert c._check_resume(c.job(jid), m) is False
        assert c._check_resume(c.job(jid), m - 1) is True
        c.db.update("jobs", "id", jid, {"state": "running", "desired": "running", "older_pending": 0, "reason": None, "step": 1000})
        # without a rate, from steps per second of compute
        c.db.update("jobs", "id", jid, {"step_rate": None, "compute_s": 2000.0})
        assert doc()["min_restore_step"] == 550, doc()["min_restore_step"]      # 1000 - 0.5 * 900
        c.db.update("jobs", "id", jid, {"step_rate": 10.0})
        assert doc()["min_restore_step"] == 0                                   # 15 minutes is more than all of it
        c.db.update("jobs", "id", jid, {"step_rate": 0.7, "accept_older": 1})
        assert doc()["min_restore_step"] is None
        c.db.update("jobs", "id", jid, {"accept_older": 0, "fresh_start": 1})
        assert doc()["min_restore_step"] is None


# ---------------------------------------------------------------------------- watchdog, stopped processes, admission
def test_a_failed_sigcont_keeps_the_process_outstanding_until_it_is_continued():
    import signal
    p, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            jid = _own_job(c, sid, p)
            t = _fan_drive(c, 2500, _clock(), 3)
            assert c.throttle_plan
            real = c._throttle_signal
            c._throttle_signal = lambda kind, pid, started, sig: False if sig == signal.SIGCONT else real(kind, pid, started, sig)
            c.throttle_cycle(sleep=lambda s_: None)
            assert ("pid", p.pid) in c._stopped_now, "a process whose SIGCONT failed is forgotten"
            c._throttle_release(jid)
            assert ("pid", p.pid) in c._stopped_now
            c._throttle_signal = real
            del h.calls[:]
            c.update_settings({"fan_limit": "full"})
            c.heat_tick(t + 1)                              # every tick tries again, also with the limit off
            assert ("kill", p.pid, int(signal.SIGCONT)) in h.calls and not c._stopped_now, h.calls
            # a process that has verifiably exited needs nothing more
            c._stopped_now[("pid", 999999)] = 12345.0
            c.heat_tick(t + 2)
            assert not c._stopped_now
    finally:
        _reap_kids()


def test_the_watchdog_counts_only_while_its_helper_lives():
    p, _ = _child()
    try:
        with _Heat() as h:
            c, sid = _heat_core("quiet")
            c.heat_live = True
            jid = _own_job(c, sid, p)
            t = _fan_drive(c, 2500, _clock(), 3)
            wd = c._wd
            assert wd is not None and wd.poll() is None and c.throttle_plan
            _really(9, wd.pid)                              # (the watchdog this test's Core started)
            wd.wait(timeout=5)
            del h.calls[:]
            c.throttle_cycle(sleep=lambda s_: None)
            assert not h.calls, "sliced without a living watchdog: %s" % h.calls
            c.heat_tick(t + 1)
            assert c._wd is not wd and c._wd.poll() is None and c.throttle_plan, "a dead watchdog counts as armed"
            c.heat_shutdown()
    finally:
        _reap_kids()


def test_crash_recovery_continues_only_what_was_stopped_at_that_moment():
    import signal
    import psutil
    p, _ = _child()
    try:
        c = mk()
        started = core_mod.proc_started(p.pid)
        _really(signal.SIGSTOP, p.pid)                     # stopped by somebody else, not by a slice
        _until(lambda: _status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        wd = c._watchdog_spawn([("pid", p.pid, started)], [])
        _kids.append(wd)
        wd.stdin.close()                                    # the coordinator is gone
        wd.wait(timeout=10)
        time.sleep(0.3)
        assert _status(p) == psutil.STATUS_STOPPED, "the watchdog continued a process no slice had stopped"
        # stopped by a slice at that moment (marked before the SIGSTOP went out): continued
        wd = c._watchdog_spawn([("pid", p.pid, started)], [])
        _kids.append(wd)
        wd.stdin.write(b"s pid %d\n" % p.pid)
        wd.stdin.flush()
        wd.stdin.close()
        wd.wait(timeout=10)
        _until(lambda: _status(p) != psutil.STATUS_STOPPED or None, "the watchdog to continue it", 5)
        # ...and one whose SIGCONT had gone out already is not touched again
        _really(signal.SIGSTOP, p.pid)
        _until(lambda: _status(p) == psutil.STATUS_STOPPED or None, "the child to stop", 5)
        wd = c._watchdog_spawn([("pid", p.pid, started)], [], stopped=[("pid", p.pid)])
        _kids.append(wd)
        wd.stdin.write(b"c pid %d\n" % p.pid)
        wd.stdin.flush()
        wd.stdin.close()
        wd.wait(timeout=10)
        time.sleep(0.3)
        assert _status(p) == psutil.STATUS_STOPPED
    finally:
        try:
            _really(signal.SIGCONT, p.pid)
        except OSError:
            pass
        _reap_kids()


def test_a_relaunch_with_no_declared_resources_waits_while_a_cap_is_set():
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "s"})["session_id"]
    try:
        for cap in ({"max_ram_gb": 16}, {"max_cpu_cores": 4}, {"mac_gpu_slots": 0}):
            c.update_settings(dict({"max_ram_gb": 0, "max_cpu_cores": 0, "mac_gpu_slots": 1}, **cap))
            jid, _ = _crashed_job(c, sid, "undeclared-%s" % sorted(cap)[0])
            n0 = _adopt(c)
            c.request_resume(jid)
            j = c.job(jid)
            assert j["state"] == "resuming" and "declare its resources: POST /leases for this job first" in (j["reason"] or ""), \
                (cap, j["state"], j["reason"])
            assert not c.db.q("SELECT id FROM leases WHERE job_id=?", (jid,)) and _adopt(c) == n0, "a 0/0 lease under a cap"
            assert "declare its resources" not in snap_text(c)
            # declared: it goes ahead with that lease
            n = _adopt(c)
            c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "ram_gb": 2, "cpu_cores": 1})
            c.schedule()
            assert _adopt(c) == n + 1 and c.job(jid)["state"] == "resuming", c.job(jid)["reason"]
            c.cancel(jid)
        # a job whose sizes were never kept on it, but whose last lease row is still there: those sizes
        c.update_settings({"max_ram_gb": 16, "max_cpu_cores": 0, "mac_gpu_slots": 1})
        jid, lid = _crashed_job(c, sid, "old-lease", lease={"ram_gb": 3, "cpu_cores": 2})
        c.db.update("jobs", "id", jid, {"resources": None})
        c.request_resume(jid)
        new = c.db.one("SELECT * FROM leases WHERE job_id=? AND id != ?", (jid, lid))
        assert new and (new["ram_gb"], new["cpu_cores"]) == (3, 2), new
        assert (c.job(jid)["resources"] or {}).get("ram_gb") == 3
        c.cancel(jid)
        # no cap: a slot of 0 cores and 0 GB
        c.update_settings({"max_ram_gb": 0})
        jid, _ = _crashed_job(c, sid, "no-cap")
        c.request_resume(jid)
        assert c.db.q("SELECT id FROM leases WHERE job_id=?", (jid,)) and "declare" not in (c.job(jid)["reason"] or "")
        # ...and that 0/0 slot is no declaration: stopped again and resumed under a cap, it waits for one
        c.release_job_leases(jid, "test")
        c.db.update("jobs", "id", jid, {"state": "needs_relaunch", "exited": 1, "pid": 999999, "pid_started": None,
                                        "relaunch_wait": 0, "relaunch_lease": None})
        c.groups.pop(jid, None)
        c.update_settings({"max_ram_gb": 16})
        c.request_resume(jid)
        assert "declare its resources" in (c.job(jid)["reason"] or ""), c.job(jid)["reason"]
        assert not c.db.q("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,))
        c.cancel(jid)
    finally:
        _adopt(c)                   # (every process this test's Core launched is this test's to end)
        _reap_kids()



# ============================================================================ runner
def main():
    want = [a for a in sys.argv[1:] if not a.startswith("-")]
    tests = [(n, f) for n, f in sorted(globals().items(), key=lambda kv: kv[1].__code__.co_firstlineno
                                       if callable(kv[1]) and hasattr(kv[1], "__code__") else 0)
             if n.startswith("test_") and callable(f)]
    if want:                        # a full test name picks that test; any other word, every name that contains it
        names = {n for n, _ in tests}
        tests = [(n, f) for n, f in tests if n in want or any(w in n for w in want if w not in names)]
    failed = []
    for n, f in tests:
        t0 = time.time()
        try:
            f()
            print("PASS  %s%s" % (n, "  (%.0f s)" % (time.time() - t0) if time.time() - t0 > 3 else ""))
        except Exception as e:  # noqa
            failed.append(n)
            last = traceback.extract_tb(sys.exc_info()[2])[-1]
            print("FAIL  %s  [%s] %s (line %d)" % (n, type(e).__name__, str(e)[:300], last.lineno))
            if "-v" in sys.argv:
                traceback.print_exc()
    stop_instance()
    _reap_kids()
    shutil.rmtree(TMP, ignore_errors=True)
    print("\n%d/%d passed%s" % (len(tests) - len(failed), len(tests), "" if not failed else "; FAILED: " + ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
