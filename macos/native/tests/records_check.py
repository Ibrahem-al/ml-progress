"""Core records (src/records.cpp) against coordinator/core.py: the same calls on the same database, in both
languages; compares every answer and every table. Ids are numbered in order of appearance, times become minutes.
Usage: records_check.py [--keep] [a state.db to compare the metric series on, see sample_db.py]     (B=<object dir>)"""
import glob
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="records_check_")
os.environ.update(MLP_HOME=TMP, MLP_PORT="7802", MLP_DB=os.path.join(TMP, "unused.db"))
sys.path.insert(0, os.path.join(ROOT, "..", ".."))
from coordinator import core as core_mod  # noqa: E402
from coordinator.db import DB  # noqa: E402

core_mod.LOG.disabled = True
T0 = time.time()
clock = {"add": 0.0}
core_mod.now = lambda: time.time() + clock["add"]


def build():
    """Every module that compiles; stubs.cpp for the rest."""
    b = os.environ.get("B") or os.path.join(tempfile.gettempdir(), "build_records_check")
    os.makedirs(b, exist_ok=True)
    heads = max(os.path.getmtime(p) for p in glob.glob(os.path.join(ROOT, "src", "*.h")) + glob.glob(os.path.join(ROOT, "src", "*.inc")))
    jobs, objs = [], []
    for c in [os.path.join(HERE, "records_check.cpp")] + sorted(glob.glob(os.path.join(ROOT, "src", "*.cpp"))):
        if os.path.basename(c) == "main.cpp":
            continue
        o = os.path.join(b, os.path.basename(c)[:-4] + ".o")
        objs.append(o)
        if not os.path.exists(o) or os.path.getmtime(o) < max(heads, os.path.getmtime(c)):
            if os.path.exists(o):
                os.remove(o)
            jobs.append((c, subprocess.Popen(["clang++", "-std=c++20", "-Os", "-fno-rtti", "-Wall", "-Wno-misleading-indentation",
                                              "-Wno-unused-function", "-ffunction-sections", "-c", c, "-o", o], stderr=subprocess.PIPE, text=True)))
    for c, p in jobs:
        err = p.communicate()[1]
        if p.returncode:
            print("left out (does not compile now): %s: %s" % (os.path.basename(c), err.splitlines()[0]))
    objs = [o for o in objs if os.path.exists(o)]
    exe = os.path.join(b, "records_check")
    if os.path.exists(exe):         # (macOS kills a program whose signed file was written over in place)
        os.remove(exe)
    subprocess.run(["clang++", "-o", exe] + objs + ["-Wl,-dead_strip", "-lsqlite3", "-framework", "IOKit", "-framework", "CoreFoundation"], check=True)
    return exe


# ---------------------------------------------------------------- the script
NAN, INF = float("nan"), float("inf")
J1, J2, J3, J4 = "j_00000000000%d" % 1, "j_00000000000%d" % 2, "j_00000000000%d" % 3, "j_00000000000%d" % 4


def job(jid, sid, tid=None, **kw):
    f = dict({"id": jid, "session_id": sid, "tab_id": tid, "backend": "mac", "label": "run " + jid[-1], "state": "running",
              "desired": "running", "created_at": T0, "updated_at": T0, "running_since": T0}, **kw)
    return ["sql", "INSERT INTO jobs (%s) VALUES (%s)" % (",".join(f), ",".join("?" * len(f))), list(f.values())]


def script():
    o = []
    add = o.append
    add(["settings"]); add(["attr", "lines"]); add(["attr", "boundary"]); add(["attr", "heat"]); add(["attr", "cpu_cap"])
    add(["attr", "gpu_cap"]); add(["attr", "guard"]); add(["attr", "publish"]); add(["attr", "fan_min"]); add(["attr", "_process_db"])
    # sessions: @0 plain, @1 private, @2 odd fields
    add(["register_session", {"name": "First", "task": "train a thing", "priority": 3, "cwd": "/tmp/x", "source": "user"}])
    add(["register_session", {"name": "Hidden", "task": "secret work", "private": True, "priority": "1"}])
    add(["register_session", {"name": ["a", {"token": "abc"}], "task": {"k": 1}, "priority": 99.7, "source": "nobody", "private": 0}])
    add(["register_session", {}])
    for b in ({"priority": -5}, {"priority": "x"}, {"priority": 1e300}, {"priority": 2.9}, {"priority": True}, {"name": "", "task": None}, {"name": 0},
              {"cwd": {"a": 1}}, {"cwd": 5}, {"name": "é" * 300, "task": "日本" * 900}, {"private": "false"}, {"priority": NAN}):
        add(["register_session", b])
    # tabs: "@N" ids follow (13 sessions that worked + 3 above): looked up through the tables below
    add(["q", "SELECT id, name, task, priority, private, source FROM sessions ORDER BY rowid"])
    add(["create_tab", {"session_id": "@0", "title": "  Tab one \n", "source": "research"}])       # T1
    add(["create_tab", {"session_id": "@1", "title": "Tab of the private one"}])                   # T2
    add(["create_tab", {"title": "x" * 500, "private": 1}])                                        # T3
    for b in ({}, {"title": "  "}, {"title": None}, {"title": 5}, {"title": ["a"]}, {"title": "a", "session_id": "s_nope"},
              {"title": "b", "session_id": ""}, {"title": "c", "session_id": []}, {"title": "d", "session_id": {"a": 1}}, {"title": "e", "session_id": 0}, {"title": "\u00a0 nb \u2003"}):
        add(["create_tab", b])
    n_ok = 15       # sessions made above (one of the 16 is refused: its cwd is an object)
    T1, T2, T3 = "@%d" % n_ok, "@%d" % (n_ok + 1), "@%d" % (n_ok + 2)
    add(["tab", T1]); add(["tab", "t_nope"]); add(["session", "s_nope"]); add(["job", "nope"]); add(["session", {"a": 1}]); add(["job", None])
    for idea in ({"idea": "try it", "why": "because", "success": "acc > 0.9", "private": True, "source": "user"}, "text", None, [1], {}, {"idea": {"password": "x"}, "why": 3.0, "success": [1, None, True]}):
        add(["set_idea", T1, idea])
    add(["set_idea", "t_nope", {}])
    for plan in (["a", {"step": "b", "state": "done", "note": 5}, {"state": "bogus", "private": True}], {"plan": ["x"], "private": True}, {"steps": [{"step": "y"}]},
                 {"plan": [], "steps": ["z"]}, {}, [], None, "str", 5, [5], [None], [["a"]], {"plan": "abc"}, {"plan": {"a": 1}}, {"private": True, "plan": [{"step": "p", "private": False}]}):
        add(["set_plan", T1, plan]); add(["q", "SELECT plan, plan_at, health_checked_at FROM tabs WHERE rowid=1"])
    for h in ([{"metric": "loss", "now": 0.5, "expected": "<1", "verdict": "normal", "why": "fine"}], {"health": [{"metric": "acc", "now": NAN, "verdict": "odd", "private": "yes"}], "private": False},
              {"rows": [{"metric": 1, "now": True, "expected": None}], "private": 1}, [{"now": {"token": "zzz", "a": [1.5]}, "checked_at": 5}], {}, None, "x", ["x"], {"health": 5}, []):
        add(["set_health", T1, h]); add(["q", "SELECT health FROM tabs WHERE rowid=1"])
    for fa in ([{"label": "params", "value": 12}, "skipped", {"label": None, "value": [1, 2]}], {"facts": [{"label": "l", "value": "v"}], "private": True}, {}, "x", None, {"facts": 7}, [{"private": 1, "source": "user"}]):
        add(["set_facts", T1, fa]); add(["q", "SELECT facts, facts_at FROM tabs WHERE rowid=1"])
    for rc in ("one", ["a", "b", {"msg": "c", "source": "research"}, "d", "e"], {"msg": "single"}, {"items": ["i1", {"msg": "i2", "private": True}], "private": False}, {"items": ["w"], "private": 1},
               {"items": []}, {"items": "str"}, [5], ["ok then bad", None], None, []):
        add(["add_recap", T1, rc])
    add(["add_recap", "t_nope", ["a"]])
    for d in ({"tab_id": T1, "session_id": "@0", "what": "use Adam", "why": "faster"}, {"tab_id": "t_nope"}, {}, {"what": {"cookie": "c"}, "why": ["x"], "private": 1}, {"session_id": [1]}, {"tab_id": [1]}):
        add(["add_decision", d])
    # jobs (rows: create_job is another module's)
    add(job(J1, "@0", T1)); add(job(J2, "@1", backend="colab")); add(job(J3, "@0", T2, backend="kaggle", state="paused", desired="paused", reason="user"))
    add(job(J4, "@0", None, private=1, state="needs_relaunch", launch_gen=3))
    add(["session", "@0"]); add(["job", J4])
    for a in ([None, None, None], [True, None], [False, None], [None, "kaggle"], [True, "mac"], [False, "mac"], [None, "", True]):
        add(["active_jobs"] + a)
    for a in (["@0", None, None], ["@1", None, None], [None, T2, None], [None, T1, None], [None, T3, None], [None, None, J1], [None, None, J2], [None, None, J3], [None, None, J4],
              [None, None, "nope"], ["", "", ""], [5, 6, 7], [[1], None, None], [None, {"a": 1}, None], [None, None, [1]], ["@0", T1, J1]):
        add(["_private_owner"] + a)
    # events
    for e in ({"msg": "plain", "session_id": "@0", "tab_id": T1}, {"msg": "err", "level": "error", "source": "research"}, {"msg": None}, {}, {"msg": {"api_key": "k", "x": 1}, "level": "loud", "level2": 1},
              {"msg": "about j2", "job_id": J2}, {"msg": "about j3", "job_id": J3}, {"msg": "number", "job_id": 12}, {"msg": "long", "job_id": "j" * 200}, {"msg": "x" * 3000, "private": "0"},
              {"msg": "bad", "session_id": {"a": 1}}, {"msg": "bad", "session_id": {"a": 1}, "private": True}, {"msg": "lvl", "level": None, "source": None}, {"msg": "lvl", "level": ["info"]}, {"msg": 5.0, "job_id": True},
              {"msg": "line\u0000nul \U0001f600 \"q\""}):
        add(["add_event", e])
    add(["event", "direct", "warn", "user", "@0", T1, False, J1, 7])
    # notes, commands, heartbeats, inbox
    for n in ("hello", "  ", "", None, 5, 0, {"a": "b", "n": None, "t": True, "f": 1.0}, ["x", 1.5], "n" * 5000, " é \n", "\u00a0\u3000 x\u2003y \u2028\x1f", "\u00a0"):
        add(["add_note", "@0", n])
    add(["add_note", "s_nope", "x"])
    add(["heartbeat", "@0", {"keepalive": True}])
    add(["inbox", "@0", True]); add(["inbox", "@0", False]); add(["inbox", "@0", True]); add(["inbox", "s_nope", True])
    for c in ({"kind": "bogus"}, {}, {"kind": ["pause"]}, {"kind": "stop_after_epoch"}, {"kind": "cancel"}, {"kind": "stop_after_save"}, {"kind": "pause", "job_id": "nope"}, {"kind": "pause", "job_id": J2}):
        add(["add_command", "@0", c])
    add(["outbox", "@0", "relaunch", {"a": 1}]); add(["outbox", None, "note", {}]); add(["outbox", "", "note", {}])
    for p in ({"kind": "relaunch", "job_id": J4, "launch_gen": 3}, {"kind": "relaunch", "job_id": J4, "launch_gen": 2}, {"kind": "relaunch", "job_id": J1}, {"kind": "relaunch", "job_id": "gone"},
              {"kind": "relaunch"}, {"kind": "relaunch", "job_id": J4}, {"kind": "stop_job", "job_id": J1}, {"kind": "stop_job", "job_id": J3, "reason": "heat"}, {"kind": "stop_job", "job_id": J3, "stop_gen": 0},
              {"kind": "other", "job_id": J1}, "text", None, [1]):
        add(["_superseded", p]); add(["outbox", "@0", "command", p])
    add(["sql", "UPDATE jobs SET desired='paused', exit_after_save=1, stop_gen=2 WHERE id=?", [J1]])
    for p in ({"kind": "stop_job", "job_id": J1, "stop_gen": 2}, {"kind": "stop_job", "job_id": J1, "stop_gen": 1}, {"kind": "stop_job", "job_id": J1}, {"kind": "stop_job", "job_id": J1, "reason": "heat"}):
        add(["_superseded", p])
    add(["sql", "UPDATE jobs SET reason='heat' WHERE id=?", [J1]]); add(["_superseded", {"kind": "stop_job", "job_id": J1, "reason": "heat"}])
    add(["sql", "UPDATE jobs SET exited=1 WHERE id=?", [J1]]); add(["_superseded", {"kind": "stop_job", "job_id": J1, "reason": "heat"}]); add(["_superseded", {"kind": "stop_job", "job_id": J1, "stop_gen": 2}])
    add(["sql", "UPDATE jobs SET archived_at=1 WHERE id=?", [J4]]); add(["_superseded", {"kind": "relaunch", "job_id": J4, "launch_gen": 3}])
    add(["sql", "UPDATE jobs SET archived_at=NULL WHERE id=?", [J4]])
    add(["sql", "UPDATE jobs SET exited=0, exit_after_save=0, desired='running', reason=NULL WHERE id=?", [J1]])
    for k in ("job_change", "lease_change", "flag", "odd"):
        add(["outbox", "@0", k, {"n": k}])
    for b in ({"keepalive": 1}, {"holding": "the lock", "keepalive": True}, {"holding": {"token": "t"}}, "text", None, [1, 2], {"holding": ""}, {}):
        add(["heartbeat", "@0", b]); add(["q", "SELECT holding, status, last_heartbeat FROM sessions WHERE rowid=1"])
    add(["heartbeat", "s_nope", {}])
    for b in ({"capacity": {"backend": "colab", "gpu": "T4", "vram_total_gb": 16, "vram_used_gb": 15.2, "junk": 1}}, {"capacity": [{"backend": "nope"}, 5, None, {"backend": "kaggle", "gpu": "P100", "private": True, "runtime_left_min": 0}]},
              {"capacity": "x"}, {"capacity": {"backend": ["kaggle"]}}, {"capacity": {"backend": "kaggle", "vram_total_gb": "12", "vram_used_gb": "11.9", "private": 1, "session_id": "other"}}, {"capacity": {"backend": "kaggle", "vram_total_gb": 0, "vram_used_gb": 5}},
              {"capacity": {"backend": "colab", "vram_total_gb": [1], "vram_used_gb": 5}}):
        add(["heartbeat", "@0", b]); add(["q", "SELECT * FROM capacity ORDER BY backend"])
    add(["set_capacity", {"backend": "colab"}]); add(["set_capacity", {}]); add(["set_capacity", {"backend": "colab", "session_id": {"x": 1}}])
    add(["sql", "UPDATE sessions SET status='stale' WHERE rowid=1"]); add(["heartbeat", "@0", {}])
    add(["sql", "UPDATE sessions SET status='ended', ended_at=5 WHERE rowid=1"]); add(["heartbeat", "@0", {}]); add(["q", "SELECT status, ended_at FROM sessions WHERE rowid=1"])
    # flags
    add(["flag", "vram", "k1", "message", "@0", None, T1]); add(["flag", "vram", "k1", "message", "@0"]); add(["resolve_flags", None, None, "k1"]); add(["flag", "vram", "k1", "again within the cooldown"])
    add(["clock", 700]); add(["flag", "vram", "k1", "again", None, J2, None, 600, False, "error", 12]); add(["resolve_flags", J2, "other"]); add(["resolve_flags", J2, "vram"]); add(["resolve_flags"])
    for a in ([None, 1, 1], [5, 1, 1], [5, 0, 0], [0, 0, 1], [10 ** 6, 1, 0], [10 ** 6, 0, 0], [1.5, 0, 1]):
        add(["_inputs_public"] + a)
    # metrics
    add(["_visible_sql"])
    for m in ({"name": "acc", "value": 0.5, "step": 1, "run": "r", "session_id": "@0", "tab_id": T1, "job_id": J1}, [{"name": "acc", "value": "0.75", "step": "2", "run": "r"}, {"value": 1}, {"name": None}],
              {"metrics": [{"name": "loss", "value": 1}, {"name": "loss", "value": 2, "session_id": "@1"}], "session_id": "@0", "private": False}, {"metrics": [{"name": "p", "value": True}], "private": "yes", "job_id": J2},
              {"metrics": "x"}, "x", None, 5, ["x"], [], {}, {"name": "nan loss", "value": NAN, "step": 3}, {"name": "acc", "value": "inf", "step": 1e6, "run": "r"}, {"name": "acc", "value": [1], "run": {"a": 1}, "version": "v1"},
              {"name": "acc", "value": 1, "version": {"a": 1}}, {"name": "acc", "value": 1, "session_id": ["a"]}, {"name": 5, "value": -1e-7, "step": 2.5, "run": 7, "source": "user"}, {"name": "", "value": 0, "run": ""},
              {"metrics": [{"name": "good", "value": 1}, {"name": "bad", "version": [1]}, {"name": "never", "value": 1}]}, {"name": "a|b", "run": "c", "value": 1}, {"name": "b", "run": "c|a", "value": 2}, {"name": "n" * 1500, "value": 3}):
        add(["add_metrics", m])
    # loss spikes: public, private and mixed series; medians of odd and even counts
    for i in range(14):
        add(["add_metrics", [{"name": "Train_Loss", "run": "spike", "step": i, "value": 1 + 0.01 * i, "session_id": "@0"}, {"name": "Train_Loss", "run": "spike", "step": i, "value": 100 + i, "session_id": "@1"}]])
    add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 14, "value": 3.15, "session_id": "@0"}]); add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 15, "value": 3.3, "session_id": "@0"}])
    add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 15, "value": 330, "session_id": "@1", "job_id": J2}]); add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 16, "value": 9000, "session_id": "@0"}])
    add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 17, "value": NAN, "session_id": "@0", "job_id": J1}]); add(["add_metrics", {"name": "Train_Loss", "run": "spike", "step": 18, "value": "nan", "session_id": "@0", "job_id": J1}])
    add(["add_metrics", {"metrics": [{"name": "val_loss", "run": "long", "step": i, "value": 5.0 / (1 + i) + 0.3 * math.sin(i)} for i in range(120)]}]); add(["add_metrics", {"name": "val_loss", "run": "long", "step": 120, "value": 7.77}])
    # downsampling: 399, 400, 401, 801 points, equal and unordered steps, nulls at the end
    for n in (399, 400, 401, 801, 1201):
        add(["add_metrics", {"metrics": [{"name": "acc%d" % n, "run": "down", "step": (i * 7919) % n // 2, "value": NAN if i % 50 == 7 or i > n - 3 else (i * 31 % 97) / 97, "tab_id": T1 if i % 3 else None, "job_id": J1,
                                          "source": "user" if i == 5 else None} for i in range(n)]}])
    add(["keys_since", 0]); add(["metric_series"]); add(["public_metric_series"])
    add(["add_metrics", [{"name": "acc", "value": 9, "run": "r", "step": 0}, {"name": "acc399", "run": "down", "step": 1e9, "value": 2}, {"name": "acc", "value": 9, "run": "r", "step": 0}]]); add(["q", "SELECT MAX(id) AS m FROM metrics"])
    add(["keys_since", 1500]); add(["keys_since", 10 ** 9]); add(["metric_series"])
    for m in ({"job_id": J1, "value": 50}, {"job_id": J1, "tab_id": "zz", "value": -50, "source": "research"}, {"value": NAN, "step": -1}, {"job_id": J2, "value": 1, "step": 1e7}):
        add(["add_metrics", dict({"name": "acc1201", "run": "down", "step": 600}, **m)]); add(["metric_series"]); add(["public_metric_series"])
    # stalled series
    add(["periodic_checks"]); add(["q", "SELECT rule, key, msg, private, resolved_at, inputs_from FROM flags ORDER BY id"])
    for i in range(12):
        add(["add_metrics", {"metrics": [{"name": "loss", "run": "flat", "step": i * 100, "value": 1.0, "job_id": J1}, {"name": "acc", "run": "flat", "step": i * 100, "value": 0.1 * i}, {"name": "loss", "run": "flat", "step": i * 90, "value": 2.0, "session_id": "@1"},
                                         {"name": "acc", "run": "up then flat", "step": i * 100, "value": min(i, 3)}]}])
    add(["periodic_checks"]); add(["q", "SELECT rule, key, msg, private, resolved_at, inputs_from, job_id FROM flags ORDER BY id"]); add(["periodic_checks"])
    add(["clock", 1200]); add(["add_metrics", {"name": "loss", "run": "flat", "step": 1200, "value": 0.5}]); add(["periodic_checks"]); add(["q", "SELECT rule, key, resolved_at FROM flags ORDER BY id"])
    add(["clock", 900]); add(["periodic_checks"]); add(["add_metrics", [{"name": "acc", "run": "up then flat", "step": s, "value": 1} for s in (1300, 2000)]]); add(["periodic_checks"])
    add(["clock", -3000]); add(["periodic_checks"]); add(["clock", 3000]); add(["periodic_checks"])
    add(["q", "SELECT rule, key, resolved_at FROM flags ORDER BY id"])
    # settings
    for p in ({}, [], None, "x", {"unknown": 1}, {"publish_auto_minutes": 5}, {"guard_mode": "x"}, {"guard_mode": "strict", "backends": {"mac": 0, "colab": "x", "tpu": True}}, {"backends": 5}, {"backends": {}}, {"fan_limit": "loud"}, {"fan_limit": ["full"]},
              {"fan_limit": "custom", "fan_max_rpm": 1500}, {"fan_max_rpm": 1499}, {"fan_max_rpm": 7001}, {"fan_max_rpm": 2000.5}, {"fan_max_rpm": "2500"}, {"fan_max_rpm": True}, {"max_cpu_cores": -1}, {"max_cpu_cores": 4.0, "guard_mode": "nope"}, {"max_cpu_cores": NAN},
              {"cpu_cap_pct": 5}, {"cpu_cap_pct": 0}, {"gpu_cap_pct": 96}, {"cpu_cap_pct": -1}, {"max_mac_jobs": "x"}, {"mac_gpu_slots": None}, {"swap_growth_mb": -1}, {"swap_growth_mb": "128"}, {"swap_growth_mb": True}, {"max_ram_gb": -0.5}, {"stall_steps": None}, {"stall_steps": "abc"},
              {"publish_unmarked": "false"}, {"publish_unmarked": 0}, {"public_site_url": "http://a.b"}, {"public_site_url": "https://"}, {"public_site_url": "https:///x"}, {"public_site_url": "  HTTPS://Example.com/a/b//  "}, {"public_site_url": "https://u@x.y"},
              {"public_site_url": "https://x.y/@me"}, {"public_site_url": "https://x.y?q"}, {"public_site_url": "https://x.y/a b"}, {"public_site_url": "https://x.y/#"}, {"public_site_url": "\u00a0https://x.y\u2003/"}, {"public_site_url": "\u00a0https://x.y\u2003"}, {"public_site_url": 5}, {"public_site_url": {"a": 1}}, {"public_site_url": None},
              {"wake_grace_s": 60, "pause_cloud_on_sleep": 1}, {"keep_warm_minutes": "7.5"}, {"ram_headroom_gb": INF}, {"throttle_agent_children": "", "throttle_agent_duty": "no", "wake_grace_s": 0}):
        add(["update_settings", p])
    add(["settings"]); add(["public_settings_for_sessions"]); add(["attr", "relay_dirty"]); add(["attr", "cpu_cap"]); add(["attr", "gpu_cap"]); add(["attr", "heat"])
    add(["set_attr", "fan_min", 1350.0])
    for p in ({"fan_limit": "custom", "fan_max_rpm": 1600}, {"fan_limit": "custom", "fan_max_rpm": 1650}, {"wake_grace_s": 61}, {"fan_max_rpm": 1500}, {"fan_limit": "balanced", "fan_max_rpm": 1500}, {"cpu_cap_pct": 50, "gpu_cap_pct": "60", "guard_mode": "growth"}, {"publish_unmarked": True}):
        add(["update_settings", p]); add(["attr", "heat"])
    add(["attr", "cpu_cap"]); add(["attr", "gpu_cap"]); add(["q", "SELECT * FROM settings ORDER BY rowid"]); add(["_visible_sql"]); add(["public_metric_series"])
    add(["update_settings", {"stall_steps": 0}]); add(["periodic_checks"]); add(["update_settings", {"stall_steps": 250.0}]); add(["periodic_checks"])
    # checkpoint clock
    add(["sql", "UPDATE jobs SET state='running', reported=1, last_checkpoint_at=?, checkpoint_dir='/tmp/ck' WHERE id=?", [T0, J1]]); add(["periodic_checks"]); add(["sql", "UPDATE jobs SET last_checkpoint_at=NULL WHERE id=?", [J1]])
    add(["clock", 1000]); add(["periodic_checks"]); add(["q", "SELECT rule, key, msg, resolved_at FROM flags ORDER BY id"]); add(["sql", "UPDATE jobs SET state='paused' WHERE id=?", [J1]]); add(["periodic_checks"]); add(["clock", 30000]); add(["periodic_checks"])
    # versions, baselines, panels
    for x in ({"artifact": "m", "version": "v1", "kind": "model", "where": "/tmp/m", "metric": 0.5, "change": {"secret": "s"}}, {}, {"tab_id": [1]}, {"artifact": "a" * 5000, "private": True, "tab_id": T1}):
        add(["add_version", x])
    for x in ({"tab_id": T1, "metric": "acc", "value": 0.9, "comparable": 1, "year": "2020", "authors": ["a", "b"], "junk": 1}, {}, {"value": {"token": "x"}, "comparable": None, "source": "claude"}, {"source": "zzz", "note": "n" * 2500}, {"session_id": {}}):
        add(["add_baseline", x])
    for x in ({"panel_id": " p1 ", "title": "T", "kind": "line", "spec": {"series": [{"name": 1, "points": "x"}, 5], "x_label": 3}, "tab_id": T1}, {"panel_id": "p1", "kind": "comparison", "spec": {"rows": [{"label": "a", "value": [1]}]}}, {}, {"panel_id": " "}, {"panel_id": 5, "kind": 5, "zone": ""},
              {"panel_id": "p2", "kind": "k" * 80, "zone": "é" * 80, "spec": "x"}, {"panel_id": "q" * 300, "kind": "table", "spec": {"columns": ["a", 1], "rows": [[1, {"a": 1}], 5]}}, {"panel_id": "p3", "tab_id": {"a": 1}}, {"panel_id": "p4", "kind": "bar", "spec": {"bars": [{"label": 1, "value": NAN}]}, "private": 1, "source": "user"}):
        add(["upsert_panel", x])
    # the two properties
    add(["_guard_target"]); add(["set_attr", "_stops", {J1: {"asked_at": 5}}]); add(["set_attr", "_guard_target", [J1, 9]]); add(["_guard_target"]); add(["set_attr", "_guard_target", [J2, 9]]); add(["_guard_target"])
    add(["set_attr", "_guard_target", None]); add(["_guard_target"]); add(["set_attr", "_drain_seen", {J2: [1, 2]}]); add(["set_attr", "drains_ok", 2]); add(["drains_ok"]); add(["attr", "_drain_seen"]); add(["set_attr", "drains_ok", 0]); add(["drains_ok"]); add(["attr", "_drain_seen"])
    # commands that reach other modules
    add(["set_priority", "@0", "3"]); add(["set_priority", "@0", None]); add(["set_priority", "@0", 0]); add(["set_priority", "s_nope", 1]); add(["add_command", "@0", {"kind": "set_priority", "value": 1.9}])
    add(["sql", "INSERT INTO leases (id, session_id, job_id, backend, cpu_cores, ram_gb, status, created_at, granted_at) VALUES ('l_000000000001', ?, ?, 'colab', 1, 1, 'granted', ?, ?)", ["@0", J3, T0, T0]])
    add(["add_command", "@0", {"kind": "pause", "job_id": J1}]); add(["add_command", "@0", {"kind": "stop_after_save", "job_id": J1}]); add(["add_command", "@0", {"kind": "cancel", "job_id": J1}])
    add(["add_command", "@1", {"kind": "pause"}]); add(["add_command", "@1", {"kind": "resume"}]); add(["resume_session", "@1"]); add(["end_session", "@0"]); add(["end_session", "s_nope"])
    return o


def old_db(path):
    """A database an older version left behind: rows from before every boundary, a removed setting, a cap."""
    d = DB(path)
    for i in range(1, 6):
        d.insert("events", {"msg": "old %d" % i, "created_at": T0 - 5000 + i, "job_id": "j_x" if i == 4 else None})
        d.insert("metrics", {"run": "old", "name": "loss", "step": i, "value": i * 1.5, "created_at": T0 - 4000})
        d.insert("recaps", {"tab_id": "t", "msg": "m", "created_at": T0 - 4000})
    d.insert("baselines", {"tab_id": "t", "session_id": "s", "data": {}, "created_at": T0 - 4999})
    for k, v in (("publish_auto_minutes", 30), ("cpu_cap_pct", 40), ("fan_limit", "custom"), ("fan_max_rpm", 2222), ("backends", {"kaggle": False}), ("gone", 1), ("public_site_url", "https://x.y")):
        d.insert("settings", {"key": k, "value": v})
    for k, v in (("fan_min_rpm", 1350), ("last_wake_at", T0 - 100), ("publish_status", {"last_at": 5, "last_ok": True}), ("visibility_boundary", {"at": None, "metrics": "3"})):
        d.kv_set(k, v)


# ---------------------------------------------------------------- both sides
def run_py(path, ops, only):
    db = DB(path)
    clock["add"] = 0.0
    c = core_mod.Core(db)
    ids, out = [], []

    def sub(x):
        if isinstance(x, str):
            return ids[int(x[1:])] if re.match(r"@\d+$", x) else x
        return [sub(y) for y in x] if isinstance(x, list) else {k: sub(v) for k, v in x.items()} if isinstance(x, dict) else x

    def call(name, *a):
        if name == "clock":
            clock["add"] += a[0]
        elif name == "sql":
            db.x(a[0], a[1] if len(a) > 1 else ())
        elif name == "q":
            return db.q(a[0], a[1] if len(a) > 1 else ())
        elif name == "keys_since":
            top = db.one("SELECT MAX(id) AS m FROM metrics")["m"] or 0
            return [[[r["run"], r["name"]] for r in db.q("SELECT DISTINCT run, name FROM metrics WHERE id > ? AND id <= ?", (a[0], top))], top]
        elif name == "one":
            return c._series(c.rdb, a[0], a[1])
        elif name == "attr":
            if a[0] == "lines":
                return [c.legacy_events_before, c.legacy_rows_before, c.legacy_metrics_before, c.quoted_events_before, c.last_wake_at]
            v = getattr(c, a[0])
            return sorted(v) if isinstance(v, set) else dict(v) if isinstance(v, dict) else v
        elif name == "set_attr":
            setattr(c, a[0], a[1])
        elif name in ("_guard_target", "drains_ok"):
            return getattr(c, name)
        else:
            return getattr(c, name)(*a)

    for op in ops:
        # (as a request body arrives: NaN and Infinity are read as null, see app.body)
        op = sub(json.loads(json.dumps(op), parse_constant=lambda _: None))
        try:
            r = call(*op)
            if op[0] in ("register_session", "create_tab"):
                ids.append(r["session_id" if op[0] == "register_session" else "tab_id"])
            r = {"ok": r}
        except core_mod.ApiError as e:
            r = {"api": [e.status, e.msg]}
        except (TypeError, ValueError, OverflowError, sqlite3.InterfaceError) as e:
            r = {"bad": str(e)}
        except Exception as e:
            r = {"err": repr(e)}
        out.append(json.loads(json.dumps(r)))
    for t in db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%' ORDER BY name"):
        if only and t["name"] not in only:
            continue
        out += [[t["name"], json.loads(json.dumps(r))] for r in db.q("SELECT * FROM %s ORDER BY rowid" % t["name"])]
    return out


def run_cc(exe, path, ops, only):
    f = path + ".script"
    with open(f, "w") as h:
        h.writelines(json.dumps(o) + "\n" for o in ops)
    p = subprocess.run([exe, path, f] + ([only] if only else []), capture_output=True, text=True)
    if p.returncode:
        raise SystemExit("records_check died: %d\n%s" % (p.returncode, p.stderr[-2000:]))
    if "-v" in sys.argv:
        print(p.stderr)
    return [json.loads(x) for x in p.stdout.splitlines()]


def norm(rows, path, began):
    # (the two sides run one after the other: what each wrote during its own run is "now", however long the other one took)
    names, st, ended = {}, os.stat(path), time.time()

    def s(x):
        if x == "%d-%d" % (st.st_dev, st.st_ino):
            return "<this database>"
        return re.sub(r"\b[stlj]_[0-9a-f]{12}\b", lambda m: names.setdefault(m.group(0), "<%s%d>" % (m.group(0)[0], len(names))), x)

    def n(x):
        if isinstance(x, str):
            return s(x)
        if isinstance(x, float) and 1.6e9 < x < 2.1e9:
            return "now" if began <= x <= ended else "T%+d" % round((x - T0) / 60)
        return [n(y) for y in x] if isinstance(x, list) else [[s(k), n(v)] for k, v in x.items()] if isinstance(x, dict) else x
    return [n(r) for r in rows]


def compare(what, exe, path, ops, only=None):
    a, b = os.path.join(TMP, what + "_py.db"), os.path.join(TMP, what + "_cc.db")
    for p in (a, b):
        if path:
            with sqlite3.connect(path) as src, sqlite3.connect(p) as dst:
                src.backup(dst)
    t = time.time()
    x = norm(run_py(a, ops, only), a, t)
    t1 = time.time()
    y = norm(run_cc(exe, b, ops, only), b, t1)
    bad = 0
    for i in range(max(len(x), len(y))):
        p, q = x[i] if i < len(x) else None, y[i] if i < len(y) else None
        # an exception that becomes a 500 has no text to compare
        same = json.dumps(p) == json.dumps(q) or (i < len(ops) and ops[i][0] == "_visible_sql") or (p and q and p[0][0] == "err" and q[0][0] == "err")
        if not same:
            bad += 1
            if bad <= int(os.environ.get("SHOW", "15")):
                print("%s #%d %s\n   py %s\n   cc %s" % (what, i, json.dumps(ops[i])[:160] if i < len(ops) else "(table)", *cut(json.dumps(p), json.dumps(q))))
    print("%s: %d answers and rows, %d differ (py %.2f s, cc %.2f s)" % (what, len(x), bad, t1 - t, time.time() - t1))
    return bad


def cut(p, q, w=260):
    i = next((i for i, (c, d) in enumerate(zip(p, q)) if c != d), min(len(p), len(q)))
    a = max(0, i - 80)
    return p[a:a + w], q[a:a + w]


if __name__ == "__main__":
    exe = build()
    bad = compare("fresh", exe, None, script())
    old = os.path.join(TMP, "old.db")
    old_db(old)
    look = [["attr", x] for x in ("lines", "boundary", "publish", "fan_min", "heat", "cpu_cap", "gpu_cap")]
    bad += compare("old", exe, old, look + [["settings"], ["_visible_sql"], ["metric_series"], ["public_metric_series"], ["update_settings", {"fan_max_rpm": 1500}]])
    for big in [a for a in sys.argv[1:] if not a.startswith("-")]:
        ops = [["keys_since", 0], ["metric_series"], ["public_metric_series"], ["update_settings", {"publish_unmarked": True}], ["public_metric_series"], ["periodic_checks"], ["periodic_checks"]]
        with sqlite3.connect(big) as c:         # new points of the longest series, as a running job sends them
            run, name, step, jid = c.execute("SELECT run, name, MAX(step), MAX(job_id) FROM metrics GROUP BY 1, 2 ORDER BY COUNT(*) DESC, name LIMIT 1").fetchone()
        for i in range(4):
            ops += [["add_metrics", [{"run": run, "name": x, "step": step + k + i * 25, "value": 3 + k % 5, "job_id": jid} for k in range(25) for x in (name, "train_loss")]], ["metric_series"], ["periodic_checks"]]
        ops.append(["one", run, name, 100])
        bad += compare("big", exe, big, ops, "flags settings kv")
    if "--keep" in sys.argv:
        print(TMP)
    else:
        shutil.rmtree(TMP)
    sys.exit(1 if bad else 0)
