"""Tests for unified fast throttling, CPU-% cap, instant freeze-Pause, Stop, boot re-adoption,
Tier 1 descendant walk, keepalive heartbeat, and AST/privacy invariants."""
import ast
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["MLP_PORT"] = "7799"
TMP = tempfile.mkdtemp(prefix="mlp_fast_test_")
os.environ["MLP_HOME"] = TMP
os.environ["MLP_DB"] = os.path.join(TMP, "state.db")

from coordinator import core as core_mod  # noqa: E402
from coordinator.core import ApiError, Core  # noqa: E402
from coordinator.db import DB  # noqa: E402

core_mod.oslayer.FANS = True        # the fan limit is tested on every system, with readings from the tests

_KIDS = []


def mk(db_path=None):
    p = db_path or tempfile.mktemp(suffix=".db", dir=TMP)
    c = Core(DB(p))
    return c


def spawn_sleeper(setsid=True, with_child=False):
    if with_child:
        code = ("import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "print(p.pid, flush=True)\n"
                "time.sleep(60)\n")
    else:
        code = ("import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
                "print('ready', flush=True)\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         start_new_session=setsid)
    _KIDS.append(p)
    kid_pid = None
    if not with_child:
        p.stdout.readline()     # its SIGTERM handler is installed (a SIGTERM before that would kill it with -15)
    if with_child:
        line = p.stdout.readline().decode().strip()
        kid_pid = int(line)
    return p, kid_pid


def cleanup_kids():
    while _KIDS:
        p = _KIDS.pop()
        try:
            os.killpg(p.pid, signal.SIGCONT)
        except OSError:
            pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            try:
                p.kill()
            except OSError:
                pass
        try:
            p.wait(timeout=2)
        except Exception:
            pass


def sample(cpu_pct=50.0, cores=10, avail_gb=24.0):
    return {"cpu_pct": cpu_pct, "cores": cores, "ram_total_gb": 64.0, "ram_available_gb": avail_gb,
            "ram_used_pct": 60.0, "pressure": "normal", "swap_used_mb": 0.0, "swap_total_mb": 2048.0,
            "gpu_pct": 0, "ts": time.time()}


def test_01_signal_gate_ast_invariant():
    src_dir = os.path.join(ROOT, "coordinator")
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
    assert found and all(f[0] == "core.py" and f[1] in gates for f in found), f"signals outside gates: {found}"
    assert sorted(f[2] for f in found) == sorted(["kill", "killpg"] * 2), found
    core_src = open(os.path.join(src_dir, "core.py")).read()
    assert core_src.count("self._signal_job(") == 2, f"expected 2 _signal_job calls, got {core_src.count('self._signal_job(')}"


def test_02_settings_validation_and_public_scrub():
    c = mk()
    assert c.settings()["cpu_cap_pct"] == 0
    assert c.settings()["throttle_agent_children"] is True
    assert c.settings()["throttle_agent_duty"] is False
    c.update_settings({"cpu_cap_pct": 30, "throttle_agent_children": False, "throttle_agent_duty": True})
    s = c.settings()
    assert (s["cpu_cap_pct"], s["throttle_agent_children"], s["throttle_agent_duty"]) == (30, False, True)
    for bad in ({"cpu_cap_pct": -1}, {"cpu_cap_pct": 5}, {"cpu_cap_pct": 96}, {"cpu_cap_pct": 30.5},
                {"cpu_cap_pct": True}, {"cpu_cap_pct": "30%"}):
        try:
            c.update_settings(bad)
            raise AssertionError(f"should reject {bad}")
        except ApiError as e:
            assert e.status == 400
    pub = json.dumps(c.public_snapshot()).lower()
    for secret_word in ("cpu_cap", "throttle_agent", "frozen"):
        assert secret_word not in pub, f"{secret_word} leaked into public_snapshot"


def test_03_fast_fan_limit_cut_fast_recover_slowly():
    c = mk()
    c.guard_tick(sample(80.0))
    c.update_settings({"fan_limit": "quiet"})
    t = 1000.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 2500, "min": 1200, "max": 6000}], "thermal": "fair"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 0
    # 6 s over limit -> immediately jumps to level 3 (50% duty + bg priority)
    t += 6.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 2500, "min": 1200, "max": 6000}], "thermal": "fair"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 3, c.heat
    # +12 s -> level 4 (35% duty)
    t += 12.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 2500, "min": 1200, "max": 6000}], "thermal": "fair"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 4, c.heat
    # +12 s -> level 5 (20% duty) in 30 s total!
    t += 12.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 2500, "min": 1200, "max": 6000}], "thermal": "fair"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 5, c.heat
    # Recover slowly: 15 s below release threshold is NOT enough
    t += 15.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 1500, "min": 1200, "max": 6000}], "thermal": "nominal"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 5, c.heat
    # 30 s below release threshold -> steps down 1 level to 4
    t += 30.0
    c.fan_sample({"ts": t, "fans": [{"rpm": 1500, "min": 1200, "max": 6000}], "thermal": "nominal"}, t=t)
    c.heat_tick(t)
    assert c.heat["level"] == 4, c.heat


def test_04_cpu_cap_and_pausing_job_throttled():
    p, _ = spawn_sleeper(setsid=True)
    try:
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "sim",
                            "pid": p.pid, "self_pid": True, "self_pgid": True})["job_id"]
        # Put job into 'pausing' with reason='user' -> _throttle_ok must still be True!
        c.db.update("jobs", "id", jid, {"state": "pausing", "desired": "paused", "reason": "user"})
        assert c._throttle_ok(c.job(jid)) is True
        c.update_settings({"cpu_cap_pct": 30})
        t = 2000.0
        c.guard_tick(sample(cpu_pct=85.0, cores=10))
        c.heat_tick(t)
        assert c.cpu_cap["active"] is True
        assert c.cpu_cap["duty"] < 1.0 and c.cpu_cap["duty"] >= core_mod.CPU_DUTY_FLOOR
        assert c.throttle_of(jid) >= 2
        assert c.throttle_plan is not None and c.throttle_plan[0] == c.cpu_cap["duty"]
        # Recover slowly when CPU drops below 30%
        c.guard_tick(sample(cpu_pct=15.0, cores=10))
        d0 = c.cpu_cap["duty"]
        c.heat_tick(t + 1.0)
        assert c.cpu_cap["duty"] == d0  # hasn't waited 3 s / 5 s yet
        c.heat_tick(t + 6.0)
        assert c.cpu_cap["duty"] > d0   # stepped up by +0.10
        # Turn cap off
        c.update_settings({"cpu_cap_pct": 0})
        c.heat_tick(t + 7.0)
        assert c.cpu_cap["active"] is False and c.throttle_plan is None
    finally:
        cleanup_kids()


def test_05_pause_freeze_resume_stop_and_boot_readoption():
    p, _ = spawn_sleeper(setsid=True)
    try:
        db_path = tempfile.mktemp(suffix=".db", dir=TMP)
        c1 = mk(db_path)
        sid = c1.register_session({"name": "s"})["session_id"]
        jid = c1.create_job({"session_id": sid, "backend": "mac", "label": "solver",
                             "pid": p.pid, "self_pid": True, "self_pgid": True,
                             "resume_cmd": "echo hi", "cwd": TMP})["job_id"]
        assert c1._authority(c1.job(jid))[0] == "group"

        # Simulate coordinator restart: fresh Core(DB(db_path)) re-adopts the live group!
        c2 = mk(db_path)
        assert c2._authority(c2.job(jid))[0] == "group", "failed to re-adopt process group after restart"

        # Pause -> instant SIGSTOP freeze
        c2.request_pause(jid, "user")
        j = c2.job_view(c2.job(jid))
        assert j["state"] == "paused" and j["frozen"] is True
        time.sleep(0.1)
        assert psutil.Process(p.pid).status() == psutil.STATUS_STOPPED

        # _continue_leftovers must NOT unfreeze an intentionally frozen job
        c2._continue_leftovers()
        time.sleep(0.05)
        assert psutil.Process(p.pid).status() == psutil.STATUS_STOPPED

        # Resume -> instant SIGCONT unfreeze
        c2.request_resume(jid)
        j = c2.job_view(c2.job(jid))
        assert j["state"] == "running" and j["frozen"] is False
        time.sleep(0.1)
        assert psutil.Process(p.pid).status() != psutil.STATUS_STOPPED

        # Freeze again, then Stop -> SIGTERM + SIGCONT kills it cleanly
        c2.request_pause(jid, "user")
        time.sleep(0.1)
        assert psutil.Process(p.pid).status() == psutil.STATUS_STOPPED
        c2.request_stop(jid, "user")
        p.wait(timeout=3)
        assert p.returncode == 0
    finally:
        cleanup_kids()


def test_06_tier1_descendants_and_pausing_90s_freeze():
    p, kid_pid = spawn_sleeper(setsid=True, with_child=True)
    try:
        c = mk()
        sid = c.register_session({"name": "s"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "mlp-with-worker",
                            "pid": p.pid, "self_pid": True})["job_id"]
        c.update_settings({"cpu_cap_pct": 30})
        c.guard_tick(sample(cpu_pct=90.0))
        c.heat_tick(3000.0)
        plan_pids = {x[1] for x in c.throttle_plan[1]}
        assert p.pid in plan_pids and kid_pid in plan_pids, f"child worker missing from plan: {plan_pids}"
        c.update_settings({"cpu_cap_pct": 0})
        c.heat_tick(3001.0)

        # Stuck mlp.py pausing for 95 s -> auto-freezes parent + child
        c.request_pause(jid, "user")
        assert c.job(jid)["state"] == "pausing"
        c.db.update("jobs", "id", jid, {"updated_at": time.time() - 95})
        c.check_jobs()
        assert c.job(jid)["state"] == "paused" and jid in c._frozen
        time.sleep(0.1)
        assert psutil.Process(p.pid).status() == psutil.STATUS_STOPPED
        assert psutil.Process(kid_pid).status() == psutil.STATUS_STOPPED
        c.request_resume(jid)
        time.sleep(0.1)
        assert psutil.Process(p.pid).status() != psutil.STATUS_STOPPED
        assert psutil.Process(kid_pid).status() != psutil.STATUS_STOPPED
    finally:
        cleanup_kids()


def test_07_keepalive_heartbeat_and_inbox_peek():
    c = mk()
    sid = c.register_session({"name": "rna"})["session_id"]
    c.add_note(sid, "please lower the solver to 3 cores")
    # Background bridge sends keepalive=True -> does NOT consume note
    hb1 = c.heartbeat(sid, {"keepalive": True, "holding": "solver"})
    assert hb1["notes"] == [] and hb1["unread_notes"] == 1
    # Peek does NOT consume note
    pk = c.inbox(sid, peek=True)
    assert len(pk["notes"]) == 1 and "solver" in pk["notes"][0]["text"]
    # Real agent heartbeat consumes it
    hb2 = c.heartbeat(sid, {})
    assert len(hb2["notes"]) == 1
    hb3 = c.heartbeat(sid, {})
    assert hb3["notes"] == []


def _lease_status(c, lid):
    return c.db.q("SELECT status FROM leases WHERE id=?", (lid,))[0]["status"]


def _kill_relaunch(c, jid):
    g = c.groups.get(jid)
    if g is not None:
        for sig in (signal.SIGCONT, signal.SIGKILL):
            try:
                os.killpg(g["pgid"], sig)
            except OSError:
                pass
        if g.get("child") is not None:
            try:
                g["child"].wait(timeout=3)
            except Exception:
                pass


def test_09_stop_after_save_signal_authority_job():
    """Non-mlp.py, coordinator-signalable setsid job: arm, an unchanged save keeps it running, a NEW save stops it
    (SIGTERM + SIGCONT), and it lands paused/user/exited with its lease released; Resume relaunches it."""
    p, _ = spawn_sleeper(setsid=True)
    c = mk()
    jid = None
    try:
        c.guard_tick(sample())
        sid = c.register_session({"name": "solver"})["session_id"]
        jid = c.create_job({"session_id": sid, "backend": "mac", "label": "solver-sas", "pid": p.pid,
                            "self_pid": True, "self_pgid": True, "resume_cmd": "sleep 30", "cwd": TMP})["job_id"]
        lid = c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})["lease_id"]
        assert _lease_status(c, lid) == "granted"
        assert c._authority(c.job(jid))[0] == "group" and not c.job(jid).get("pid_self")
        t0 = time.time() - 600
        c.progress(jid, {"step": 10, "last_checkpoint_at": t0})
        ctl = c.stop_after_save(jid)
        assert ctl["stop_after_save"] is True and ctl["stop_after_epoch"] is True
        assert c.relay_control_doc(c.job(jid))["stop_after_save"] is True
        assert any("will stop after its next save" in e["msg"] for e in c.db.q("SELECT msg FROM events"))
        # same save reported again (mlp-style repeat): nothing happens
        c.progress(jid, {"step": 20, "last_checkpoint_at": t0})
        j = c.job(jid)
        assert j["state"] == "running" and j["stop_after_epoch"], dict(j)
        assert p.poll() is None
        # a NEW save -> request cleared, SIGTERM + SIGCONT sent at once
        c.progress(jid, {"step": 30, "last_checkpoint_at": t0 + 300})
        j = c.job(jid)
        assert not j["stop_after_epoch"] and j["desired"] == "paused" and j["reason"] == "user", dict(j)
        p.wait(timeout=3)
        assert p.returncode == 0, p.returncode
        c._stops_tick(False)
        j = c.job(jid)
        assert (j["state"], j["reason"], j["desired"], bool(j["exited"])) == ("paused", "user", "paused", True), dict(j)
        assert not j["exit_after_save"] and not j["stop_after_epoch"]
        assert _lease_status(c, lid) != "granted", _lease_status(c, lid)
        msgs = [e["msg"] for e in c.db.q("SELECT msg FROM events")]
        assert any("stopped (RAM freed); Resume relaunches it from its last save." in m for m in msgs), msgs[-5:]
        assert not any("force-stopped by the guard" in m or "stopped unexpectedly" in m for m in msgs)
        assert jid not in c._stops
        # Resume relaunches the paused + exited job from resume_cmd
        c.request_resume(jid)
        j = c.job(jid)
        assert j["state"] in ("resuming", "running") and j["desired"] == "running", dict(j)
        assert not j["stop_after_epoch"]
    finally:
        if jid:
            _kill_relaunch(c, jid)
        cleanup_kids()


def test_10_stop_after_save_cooperative_job():
    """Non-mlp.py job the coordinator may not signal (it was started elsewhere): a NEW save asks its holder to save
    and stop (desired paused, exit_after_save, reason user) and clears the request."""
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "bridge"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "other-sim"})["job_id"]
    c.heartbeat(sid, {"keepalive": True})
    c.progress(jid, {"step": 1, "last_checkpoint_at": 1000.0})
    assert c._authority(c.job(jid))[0] is None
    c.add_command(sid, {"kind": "stop_after_save", "job_id": jid})
    assert c.job(jid)["stop_after_epoch"]
    c.progress(jid, {"step": 2, "last_checkpoint_at": 1000.0})
    assert c.job(jid)["state"] == "running" and c.job(jid)["stop_after_epoch"]
    ctl = c.progress(jid, {"step": 3, "last_checkpoint_at": 2000.0})
    j = c.job(jid)
    assert (j["desired"], bool(j["exit_after_save"]), j["reason"]) == ("paused", True, "user"), dict(j)
    assert not j["stop_after_epoch"] and ctl["exit_after_save"] is True and ctl["stop_after_save"] is False
    assert j["state"] in ("pausing", "paused"), j["state"]
    # its holder confirms: paused + exited lands paused/user and stays paused (no relaunch)
    c.report_state(jid, {"state": "paused", "reason": "user", "exited": True})
    j = c.job(jid)
    assert (j["state"], j["reason"], bool(j["exited"])) == ("paused", "user", True), dict(j)


def test_11_direct_request_stop_lands_paused():
    """Stop (request_stop by the user) lands paused/user/exited, never needs_relaunch: via _stops_tick, via
    check_jobs seeing the group gone first, and via an `mlp run` wrapper reporting 'finished'."""
    for path in ("stops_tick", "check_jobs", "wrapper_finished"):
        p, _ = spawn_sleeper(setsid=True)
        try:
            c = mk()
            c.guard_tick(sample())
            sid = c.register_session({"name": "s"})["session_id"]
            jid = c.create_job({"session_id": sid, "backend": "mac", "label": "stop-" + path, "pid": p.pid,
                                "self_pid": True, "self_pgid": True, "resume_cmd": "true", "cwd": TMP})["job_id"]
            c.stop_after_save(jid)      # armed too: the Stop must clear it
            c.request_stop(jid, "user")
            p.wait(timeout=3)
            if path == "stops_tick":
                c._stops_tick(False)
            elif path == "check_jobs":
                c.check_jobs()
            else:
                c.report_state(jid, {"state": "finished", "exited": True, "end_reason": "done"})
            j = c.job(jid)
            assert (j["state"], j["reason"], j["desired"], bool(j["exited"])) == ("paused", "user", "paused", True), \
                (path, dict(j))
            assert not j["stop_after_epoch"] and not j["exit_after_save"] and j["end_reason"] is None, (path, dict(j))
            # a late tick changes nothing
            c._stops_tick(False)
            c.check_jobs()
            assert c.job(jid)["state"] == "paused", path
        finally:
            cleanup_kids()


def test_12_mlp_job_stop_after_save_is_client_side():
    """An mlp.py job (pid_self): the coordinator never signals it for stop-after-save and keeps the request
    until mlp.py reports paused + exited; that report lands paused (not relaunched, not finished)."""
    c = mk()
    c.guard_tick(sample())
    sid = c.register_session({"name": "train"})["session_id"]
    jid = c.create_job({"session_id": sid, "backend": "mac", "label": "train-sas"})["job_id"]
    c.progress(jid, {"step": 1, "last_checkpoint_at": 1000.0, "pid": os.getpid(), "self_pid": True})
    assert c.job(jid)["pid_self"]
    c.stop_after_save(jid)
    c.progress(jid, {"step": 2, "last_checkpoint_at": 2000.0, "pid": os.getpid(), "self_pid": True})
    j = c.job(jid)
    assert j["state"] == "running" and j["stop_after_epoch"] and j["desired"] == "running", dict(j)
    assert jid not in c._stops
    c.report_state(jid, {"state": "paused", "reason": "user", "exited": True, "pid": os.getpid(), "self_pid": True})
    j = c.job(jid)
    assert (j["state"], j["reason"], j["desired"], bool(j["exited"])) == ("paused", "user", "paused", True), dict(j)
    assert not j["stop_after_epoch"]
    msgs = [e["msg"] for e in c.db.q("SELECT msg FROM events")]
    assert any("stopped after its save (RAM freed)" in m for m in msgs), msgs[-4:]
    # the public snapshot carries none of it
    pub = json.dumps(c.public_snapshot()).lower()
    for w in ("stop_after", "stop-after", "exit_after_save"):
        assert w not in pub, w


def _client(d):
    sys.path.insert(0, os.path.join(ROOT, "client"))
    import mlp as mlp_client
    ctl = mlp_client.Controller(label="sas", checkpoint_dir=d, offline=True)
    ctl._stop.set()
    sent, reports = [], []
    ctl._send = lambda state=None, extra=None, poller=False: sent.append((state, extra)) or ctl.control
    ctl._report = lambda state, **kw: reports.append((state, kw)) or ctl.control
    return ctl, sent, reports


def test_13_mlp_client_stop_after_save():
    base = tempfile.mkdtemp(dir=TMP)
    armed = {"desired": "running", "stop_after_save": True}
    # (a) timed checkpoint inside step()
    ctl, sent, reports = _client(os.path.join(base, "a"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = dict(armed)
    ctl.interval = 0.0
    try:
        ctl.step(st)
        raise AssertionError("step() should have exited after the save")
    except SystemExit as e:
        assert e.code == 0
    assert ctl.checkpoints(), "no checkpoint written"
    assert reports == [("paused", {"reason": "user", "exited": True})], reports
    assert not any(s == "finished" for s, _ in sent), sent
    # (b) epoch_end(), with the older coordinator's field only
    ctl, sent, reports = _client(os.path.join(base, "b"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = {"desired": "running", "stop_after_epoch": True}
    try:
        ctl.epoch_end(st, metric=0.5)
        raise AssertionError("epoch_end() should have exited after the save")
    except SystemExit as e:
        assert e.code == 0
    assert ctl.checkpoints() and reports == [("paused", {"reason": "user", "exited": True})], reports
    assert not any(s == "finished" for s, _ in sent), sent
    # (c) checkpoint_if_due()
    ctl, sent, reports = _client(os.path.join(base, "c"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = dict(armed)
    ctl.interval = 0.0
    try:
        ctl.checkpoint_if_due(st)
        raise AssertionError("checkpoint_if_due() should have exited after the save")
    except SystemExit as e:
        assert e.code == 0
    assert reports == [("paused", {"reason": "user", "exited": True})], reports
    # (d) not armed: a save is just a save
    ctl, sent, reports = _client(os.path.join(base, "d"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.interval = 0.0
    ctl.step(st)
    ctl.epoch_end(st)
    assert ctl.checkpoints() and reports == [] and not ctl._finishing
    # (e) the save of a pause (exit_after_save) does not recurse into stop-after-save
    ctl, sent, reports = _client(os.path.join(base, "e"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = dict(armed, desired="paused", reason="user", exit_after_save=True)
    try:
        ctl._pause(st)
        raise AssertionError("_pause() with exit_after_save should exit")
    except SystemExit as e:
        assert e.code == 0
    assert len(reports) == 1 and reports[0][0] == "paused" and not ctl._finishing, reports
    # (f) finish() saves without stop-after-save and reports finished
    ctl, sent, reports = _client(os.path.join(base, "f"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = dict(armed)
    ctl.finish(st)
    assert reports == [] and any(s == "finished" for s, _ in sent), (reports, sent)
    assert ctl.checkpoints()
    # (g) H2 client: cancel takes priority over armed stop-after-save during save()
    ctl, sent, reports = _client(os.path.join(base, "g"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = dict(armed, cancel=True)
    ctl.save(st)            # must NOT exit as paused while cancel=True
    assert reports == [] and not ctl._finishing
    # (h) L1 client: stale control before save, fresh control returned by post-save _send() triggers stop
    ctl, sent, reports = _client(os.path.join(base, "h"))
    st = {"step": 0}
    ctl.restore(st)
    ctl.control = {"desired": "running", "stop_after_save": False, "stop_after_epoch": False}
    orig_send = ctl._send
    def send_arms(state=None, extra=None):
        ctl.control = dict(armed)
        return orig_send(state=state, extra=extra)
    ctl._send = send_arms
    try:
        ctl.epoch_end(st)
        raise AssertionError("epoch_end() should re-check fresh control after _send()")
    except SystemExit as e:
        assert e.code == 0
    assert reports == [("paused", {"reason": "user", "exited": True})], reports


def test_14_wrapper_finished_does_not_override_paused_or_owed_resume():
    """H1a/H1b/M3: wrapper finished report never clobbers a paused landing or owed relaunch."""
    p1, _ = spawn_sleeper(setsid=True)
    p2, _ = spawn_sleeper(setsid=True)
    try:
        c = mk()
        sid = c.register_session({"name": "wrap"})["session_id"]
        # H1a/H1b: job already landed paused+exited -> late wrapper finished is ignored
        j1 = c.create_job({"session_id": sid, "backend": "mac", "label": "hybrid",
                           "pid": p1.pid, "self_pid": True, "self_pgid": True})["job_id"]
        c.stop_after_save(j1)
        c.report_state(j1, {"state": "paused", "reason": "user", "exited": True})
        assert c.job(j1)["state"] == "paused" and c.job(j1)["exited"] == 1
        c.report_state(j1, {"state": "finished", "exited": True, "wrapper": True, "end_reason": "done"})
        assert c.job(j1)["state"] == "paused", f"wrapper finished clobbered paused: {c.job(j1)['state']}"

        # M3: Stop then Resume on an mlp run job -> wrapper finished triggers owed relaunch, not finished
        j2 = c.create_job({"session_id": sid, "backend": "mac", "label": "stop-then-resume",
                           "pid": p2.pid, "self_pid": True, "self_pgid": True,
                           "resume_cmd": "echo relaunched", "cwd": TMP})["job_id"]
        c.request_stop(j2, "user")
        c.request_resume(j2)
        assert c.job(j2)["resume_owed"] == 1 and c.job(j2)["desired"] == "running"
        p2.wait(timeout=4)
        c.report_state(j2, {"state": "finished", "exited": True, "wrapper": True, "end_reason": "done"})
        assert c.job(j2)["state"] in ("resuming", "running"), f"expected owed relaunch, got {c.job(j2)['state']}"
    finally:
        cleanup_kids()


def test_15_cancel_wins_over_user_stop_and_paused_exited():
    """H2: Cancel during an in-flight user Stop or paused+exited lands finished(cancelled), never stuck."""
    p, _ = spawn_sleeper(setsid=True)
    try:
        c = mk()
        sid = c.register_session({"name": "can"})["session_id"]
        j1 = c.create_job({"session_id": sid, "backend": "mac", "label": "cancel-during-stop",
                           "pid": p.pid, "self_pid": True, "self_pgid": True})["job_id"]
        c.request_stop(j1, "user")
        c.cancel(j1)
        p.wait(timeout=4)
        c._stops_tick(False)
        row = c.job(j1)
        assert row["state"] == "finished" and row["end_reason"] == "cancelled", (row["state"], row["end_reason"])

        j2 = c.create_job({"session_id": sid, "backend": "mac", "label": "cancel-before-paused"})["job_id"]
        c.progress(j2, {"step": 1})
        c.cancel(j2)
        c.report_state(j2, {"state": "paused", "reason": "user", "exited": True})
        row2 = c.job(j2)
        assert row2["state"] == "finished" and row2["end_reason"] == "cancelled", (row2["state"], row2["end_reason"])
    finally:
        cleanup_kids()


def test_16_request_stop_edge_cases_m1_m2_m4():
    """M1 (does not advance unrelated guard stop), M2 (plain mlp.py pid stop lands paused), M4 (exited job)."""
    p_a, _ = spawn_sleeper(setsid=True)
    p_b, _ = spawn_sleeper(setsid=True)
    p_mlp, _ = spawn_sleeper(setsid=True)
    try:
        c = mk()
        sid = c.register_session({"name": "edge"})["session_id"]
        # M1: job A has an expired-grace guard stop while guard is NOT bad (act=False)
        ja = c.create_job({"session_id": sid, "backend": "mac", "label": "guard-a",
                           "pid": p_a.pid, "self_pid": True, "self_pgid": True})["job_id"]
        c.request_pause(ja, "guard", exit_after_save=True)
        ra = c._stop_open(c.job(ja))
        ra["asked_at"] = time.time() - 999  # grace elapsed, but guard is not acting now
        jb = c.create_job({"session_id": sid, "backend": "mac", "label": "user-b",
                           "pid": p_b.pid, "self_pid": True, "self_pgid": True})["job_id"]
        c.request_stop(jb, "user")
        p_b.wait(timeout=4)
        assert p_a.poll() is None and c._stops[ja]["stage"] == "asked", "M1 regression: job A was signalled!"

        # M2: plain mlp.py pid job receiving SIGTERM reports needs_relaunch -> lands paused, not needs_relaunch
        jm = c.create_job({"session_id": sid, "backend": "mac", "label": "plain-mlp",
                           "pid": p_mlp.pid, "self_pid": True})["job_id"]
        c.request_stop(jm, "user")
        p_mlp.wait(timeout=4)
        c.report_state(jm, {"state": "needs_relaunch", "exited": True})
        assert c.job(jm)["state"] == "paused" and c.job(jm)["reason"] == "user", c.job(jm)

        # M4: request_stop on an already-exited job does not stick in pausing
        je = c.create_job({"session_id": sid, "backend": "mac", "label": "already-gone"})["job_id"]
        c.db.update("jobs", "id", je, {"state": "needs_relaunch", "exited": 1})
        c.request_stop(je, "user")
        assert c.job(je)["state"] in ("paused", "needs_relaunch") and c.job(je)["desired"] == "paused" and c.job(je)["reason"] == "user", c.job(je)
    finally:
        cleanup_kids()


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in tests:
        fn()
        print("PASS:", fn.__name__)
    print(f"ALL {len(tests)} FAST-THROTTLE TESTS PASSED")
