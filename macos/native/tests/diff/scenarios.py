"""The scenarios of run.py: functions of a harness.Both. Every request goes to both sides; comparing is automatic.

Made-up home folders are written in two parts ("/" "Users/…"), so that a search for real ones in this repo finds nothing."""
import ast
import getpass
import glob
import json
import os
import signal

ALL = {}
KNOWN = {}      # scenarios of nothing but accepted differences (see "Known differences" in README.md): shown, but not in run.py's exit status
BIG = 10 ** 30
DEEP = "[" * 70 + "]" * 70
BEYOND = "whole numbers beyond 64 bits are doubles in the native one"
DEAF = "trap '' TERM; exec sleep 300"
HERE = os.path.dirname(os.path.abspath(__file__))


def scenario(fn=None, known=None, **env):
    def reg(f):
        ALL[f.__name__] = (f, env)
        if known:
            KNOWN[f.__name__] = known
        return f
    return reg(fn) if fn else reg


# ---------------------------------------------------------------------------------------------- small helpers
def ses(b, name="S", **kw):
    return b.post("/sessions", dict({"name": name, "task": "work of " + name, "priority": 2}, **kw))["session_id"]


def tab(b, s, title="Tab", **kw):
    return b.post("/tabs", dict({"session_id": s, "title": title}, **kw))["tab_id"]


def job(b, s, label="job", **kw):
    return b.post("/jobs", dict({"session_id": s, "label": label, "explanation": "Find out whether %s works as hoped." % label}, **kw))["job_id"]


def own(b, s, label="own", cmd="sleep 300", group=True, **kw):
    """A job whose process the coordinator may signal: its group (group=True) or its pid alone (as mlp.py reports itself)."""
    p = b.spawn(cmd)
    kw = dict({"pid": p, "self_pid": True}, **kw)
    if group:
        kw["self_pgid"] = True
    return p, job(b, s, label, **kw)


def lease(b, s, j=None, **kw):
    body = dict({"session_id": s, "backend": "mac", "cpu_cores": 1, "ram_gb": 1, "est_minutes": 30}, **kw)
    if j is not None:
        body["job_id"] = j
    return b.post("/leases", body)


def state(b, j, state, **kw):
    return b.post(f"/jobs/{j}/state", dict({"state": state}, **kw))


def beat(b, *ss):
    for s in ss:
        b.post(f"/sessions/{s}/heartbeat", {})


# ============================================================================================== sessions
@scenario
def sessions_inputs(b):
    for body in ({}, {"name": None, "task": None}, {"name": "", "priority": 0}, {"name": "x" * 500, "task": "t" * 2000, "priority": 9},
                 {"name": "p", "priority": "1"}, {"name": "p", "priority": "x"}, {"name": "p", "priority": 2.9}, {"name": "p", "priority": True},
                 {"name": "p", "priority": None}, {"name": "p", "priority": [1]}, {"name": {"a": [1, 2.5, None, True, "é"]}, "task": ["x", {"token": "abc"}]},
                 {"name": 12, "task": 1.5}, {"name": "src", "source": "research"}, {"name": "src", "source": "bogus"}, {"name": "src", "source": 5},
                 {"name": "Ünïcödé 🚀 \u2028 \"q\" \\ / \t", "task": "line\nbreak \x00 nul", "cwd": "/tmp"}, {"name": "priv", "private": True},
                 {"name": "priv", "private": "no"}, {"name": "priv", "private": 0}, {"name": "extra", "zzz": 1, "id": "s_1"}):
        b.post("/sessions", body)
    for bad in ({"priority": 1e400 if False else "1e400"}, {"priority": -5}, {"cwd": {"a": 1}}, {"cwd": 5}, {"cwd": ["x"]}):
        b.post("/sessions", bad)
    for raw in (b"[]", b"5", b'"x"', b"null", b"", b"  ", b"nonsense", b"true"):
        b.post("/sessions", raw=raw)
    b.get("/sessions")


@scenario
def sessions_lifecycle(b):
    a, c = ses(b, "alpha"), ses(b, "beta", priority=1)
    b.post(f"/sessions/{a}/heartbeat", {"holding": "the GPU"})
    b.post(f"/sessions/{a}/heartbeat", {"holding": {"x": 1}, "status": "whatever"})
    b.post(f"/sessions/{a}/heartbeat", {"holding": "h" * 400})
    b.post(f"/sessions/{a}/heartbeat")
    b.post(f"/sessions/{a}/heartbeat", raw=b'"text"')
    b.post(f"/sessions/{a}/heartbeat", [1, 2])
    b.delete(f"/sessions/{a}")
    b.delete(f"/sessions/{a}")
    b.post(f"/sessions/{a}/heartbeat", {})
    for m, p in (("POST", "/sessions/s_0/heartbeat"), ("DELETE", "/sessions/s_0"), ("POST", "/sessions/s_0/priority"), ("POST", "/sessions/s_0/notes"),
                 ("POST", "/sessions/s_0/commands"), ("POST", "/sessions/s_0/pause"), ("POST", "/sessions/s_0/resume"), ("GET", "/sessions/s_0/inbox"),
                 ("GET", "/sessions/s_0"), ("PUT", f"/sessions/{a}")):
        b.req(m, p, {} if m != "GET" else None)
    b.clock(130)
    b.post(f"/sessions/{a}/heartbeat", {})
    b.tick(6)                       # beta is stale (but only 180 s after the start: wake grace)
    b.clock(60)
    b.tick(5)
    b.post(f"/sessions/{c}/heartbeat", {})
    b.clock(121, tick=5)
    b.delete(f"/sessions/{c}")
    b.clock(200, tick=5)
    b.clock(90000)
    b.slow()                        # stale for a day and nothing left: ended
    b.check()
    b.post(f"/sessions/{a}/heartbeat", {})


@scenario
def sessions_inbox(b):
    s = ses(b)
    j = job(b, s)
    k = b.post("/jobs", {"session_id": s, "label": "no purpose"})["job_id"]
    b.post(f"/sessions/{s}/notes", {"text": "  hello  "})
    for bad in ({"text": ""}, {"text": "   "}, {}, {"text": None}, {"text": 0}, [], None):
        b.post(f"/sessions/{s}/notes", bad)
    b.post(f"/sessions/{s}/notes", {"text": 17})
    b.post(f"/sessions/{s}/notes", {"text": {"a": 1, "b": [True, None, 1.0]}})
    b.post(f"/sessions/{s}/notes", raw=b'"plain words"')
    b.post(f"/sessions/{s}/notes", raw=b' "not UTF-8: \xff, \xe2\x82, \xed\xa0\x80, \xc3\xa9" ')
    b.post(f"/sessions/{s}/notes", {"text": "x" * 5000})
    b.post(f"/jobs/{j}/pause", {})
    b.post(f"/sessions/{s}/commands", {"kind": "stop_after_save"})
    b.post(f"/sessions/{s}/heartbeat", {"keepalive": True})
    for q in ("", "?peek=1", "?peek=0", "?peek=1", "?peek=x", "?peek=2"):
        b.get(f"/sessions/{s}/inbox{q}")
    b.post(f"/jobs/{j}/resume")
    b.post(f"/sessions/{s}/heartbeat", {"keepalive": 1})
    b.post(f"/sessions/{s}/heartbeat", {"keepalive": 0})
    b.post(f"/sessions/{s}/heartbeat", {})
    b.put(f"/jobs/{k}/explanation", {"explanation": "See whether the reminder goes away."})
    b.post(f"/sessions/{s}/heartbeat", {})


@scenario
def sessions_priority_and_commands(b):
    s, o = ses(b), ses(b, "other")
    j = job(b, s)
    for v in ({"priority": 1}, {"priority": 7}, {"priority": -1}, {"priority": "3"}, {"priority": None}, {}, {"priority": "zz"}, {"priority": 1.7}, {"priority": []}):
        b.post(f"/sessions/{s}/priority", v)
    for raw in (b"1", b"3.0", b'"2"', b"[1]", b"true", b"x"):
        b.post(f"/sessions/{s}/priority", raw=raw)
    for kind in ("pause", "resume", "stop_after_epoch", "stop_after_save", "cancel", "set_priority", "explode", None, 5, ["pause"], {"a": 1}):
        b.post(f"/sessions/{s}/commands", {"kind": kind, "value": 3})
        b.post(f"/sessions/{o}/commands", {"kind": kind, "job_id": j})
        b.post(f"/sessions/{s}/commands", {"kind": kind, "job_id": "j_000000000000"})
    for kind in ("pause", "resume", "stop_after_epoch", "stop_after_save", "cancel", "pause"):
        b.post(f"/sessions/{s}/commands", {"kind": kind, "job_id": j})
    b.post(f"/sessions/{s}/commands", [1])
    b.post(f"/sessions/{s}/heartbeat", {})


@scenario
def sessions_pause_resume_all(b):
    s, o = ses(b), ses(b, "other", private=True)
    p, j1 = own(b, s, "grouped")
    q, j2 = own(b, s, "mlp", group=False)
    j3 = job(b, s, "by hand")
    j4 = job(b, s, "colab one", backend="colab")
    j5 = job(b, s, "gone", backend="kaggle", resume_cmd="user/nb")
    state(b, j5, "paused", released=True, reason="quota")
    j6 = job(b, o, "elsewhere")
    j7 = job(b, s, "ended")
    state(b, j7, "finished")
    b.post(f"/sessions/{s}/pause")
    state(b, j2, "paused", pid=q, self_pid=True)
    b.post(f"/sessions/{s}/pause", {})
    b.post(f"/sessions/{s}/resume")
    b.post("/pause-all")
    b.post("/pause-all", {"x": 1})
    b.post("/resume-all")
    b.tick(3)
    b.post(f"/jobs/{j6}/pause", {"reason": "guard"})
    b.post("/resume-all")
    b.post(f"/sessions/{s}/heartbeat", {})
    b.post(f"/sessions/{o}/heartbeat", {})


# ============================================================================================== tabs and records
@scenario
def tabs_all(b):
    s = ses(b)
    t = tab(b, s, "Does it work?", source="user")
    b.put(f"/tabs/{t}/idea", {"idea": "i", "why": "w", "success": "s", "source": "research"})
    b.put(f"/tabs/{t}/plan", [{"step": "a", "state": "done"}, {"step": "b", "state": "odd", "note": 5}, "just text", {"step": "p", "private": True, "source": "user"}])
    b.put(f"/tabs/{t}/health", [{"metric": "loss", "now": 0.5, "expected": "0.4-0.6", "verdict": "normal", "why": "ok"},
                                {"metric": "acc", "now": None, "expected": [1, 2], "verdict": "bad", "checked_at": 5}, {"now": True}])
    b.post(f"/tabs/{t}/recap", [{"msg": "one", "source": "claude"}, "two", {"msg": "three", "private": True}, {"msg": 4}, {"msg": "a fifth is dropped"}])
    b.put(f"/tabs/{t}/facts", [{"label": "GPU", "value": "T4", "source": "user"}, {"label": 1, "value": {"a": 1}}, {"value": 1.0}, 5, None])
    b.post("/decisions", {"tab_id": t, "what": "x", "why": "y", "source": "user"})
    b.post("/decisions", {"what": "no tab", "session_id": s, "private": True})
    b.post("/baselines", {"tab_id": t, "metric": "acc", "value": 0.93, "source_url": "https://arxiv.org/abs/1", "title": "P", "authors": ["A", "B"], "year": "2020", "comparable": 0, "zzz": 1})
    b.check()
    b.get(f"/tabs/{t}")
    b.get("/tabs/t_000000000000")
    b.put(f"/tabs/{t}/plan", {"plan": [{"step": "wrapped"}], "private": True})
    b.put(f"/tabs/{t}/health", {"health": [{"metric": "m", "now": 1}], "private": 1})
    b.put(f"/tabs/{t}/facts", {"facts": [{"label": "l", "value": 2}], "private": "yes"})
    b.post(f"/tabs/{t}/recap", {"items": ["w1", "w2"], "private": True})
    b.post(f"/tabs/{t}/recap", {"msg": "single object"})
    b.check()
    b.put(f"/tabs/{t}/plan", {"steps": ["s1"]})
    b.put(f"/tabs/{t}/health", {"rows": [{"metric": "r"}]})
    b.put(f"/tabs/{t}/plan", {})
    t2 = tab(b, s, "second", private=True)
    b.post("/panels", {"tab_id": t, "panel_id": "p1", "title": "x", "kind": "text", "spec": {"text": "hi"}})
    b.delete(f"/tabs/{t}")
    b.delete(f"/tabs/{t}")
    b.get(f"/tabs/{t2}")


@scenario
def tabs_malformed(b):
    s = ses(b)
    for body in ({}, {"title": ""}, {"title": "  "}, {"title": None}, {"title": 5}, {"title": ["a"]}, {"title": "x", "session_id": "s_nope"}, {"title": "x" * 300},
                 {"title": "no session"}, {"title": "ok", "session_id": None}, {"title": "ok", "session_id": 7}, {"title": "ok", "session_id": {"a": 1}}):
        b.post("/tabs", body)
    t = tab(b, s)
    for field in ("idea", "plan", "health", "facts"):
        for v in (None, 5, "text", [], {}, [5], ["x"], [[1]], [None], {"plan": 5}, {"health": "x"}, {"facts": {"a": 1}}, [{"step": {"token": "s3"}, "metric": {"key": 1}, "label": {"password": "x"}, "value": {"cookie": "c"}}]):
            b.put(f"/tabs/{t}/{field}", v)
        b.put(f"/tabs/t_none/{field}", [])
    for v in (None, 5, [], {}, [5], [None], "x", {"items": 5}, {"items": []}, [{"msg": {"secret": 1}}], [["x"]]):
        b.post(f"/tabs/{t}/recap", v)
    b.post("/tabs/t_none/recap", ["x"])
    for v in ({}, {"tab_id": "t_none"}, {"tab_id": t, "what": ["w"], "why": {"api_key": "zz", "ok": 1}}, {"tab_id": 5}, [], None):
        b.post("/decisions", v)
    b.put(f"/tabs/{t}/idea", {"idea": {"token": "abc", "n": [1, 2.0]}, "why": 5, "success": None, "private": []})
    b.put(f"/tabs/{t}/health", [{"metric": "m", "now": 1e300, "expected": -0.0, "checked_at": "x"}, {"metric": "m", "now": 12345678901234567890, "expected": 1e-7}])
    b.check()


@scenario
def records_versions_events(b):
    s = ses(b)
    t = tab(b, s)
    j = job(b, s)
    for body in ({"artifact": "model", "version": "v1", "kind": "model", "session_id": s, "tab_id": t, "where": "/" "Users/x/v1.pt", "metric": "acc 0.9", "change": "first", "source": "claude"},
                 {}, {"artifact": {"a": 1}, "version": 3, "where": ["x"], "metric": 0.5, "change": None, "private": True}, {"artifact": None, "kind": 7, "session_id": "s_gone"},
                 {"session_id": 5}, {"tab_id": {"x": 1}}):
        b.post("/versions", body)
    for body in ({"msg": "m", "session_id": s, "tab_id": t, "level": "warn", "source": "user"}, {}, {"msg": None}, {"msg": 5, "level": "loud", "source": "x"},
                 {"msg": {"token": "abc", "x": [1, {"password": 2}]}}, {"msg": "about the job", "job_id": j}, {"msg": "x", "job_id": 5}, {"msg": "x", "job_id": "j" * 200},
                 {"msg": "long " * 1000}, {"msg": "p", "private": True}, {"msg": "gone", "session_id": "s_nope"}, {"msg": "x", "session_id": ["a"]}, {"msg": "x", "level": ["warn"]}):
        b.post("/events", body)
    for q in ("", "?limit=3", "?limit=0", "?limit=-1", f"?tab_id={t}", f"?tab_id={t}&limit=1", "?tab_id=", "?tab_id=none", "?limit=x", "?limit=1.5", "?limit=99999999999999999999", "?limit=%203"):
        b.get("/events" + q)
    for body in ({}, {"metric": {"a": 1}, "value": [1], "comparable": "x", "year": 2020, "note": None}, {"metric": "m", "value": None, "tab_id": t, "session_id": s, "source": "claude"},
                 {"metric": "m", "value": "0.5", "title": "x" * 3000, "comparable": None}, {"source": "user", "private": True, "value": True}):
        b.post("/baselines", body)
    b.check()


PANELS = [
    {"panel_id": "line", "title": "loss", "kind": "line", "spec": {"x_label": "step", "y_label": 5, "series": [
        {"name": "ours", "source": "claude", "run": "r1", "metric": "loss", "extra": 1}, {"name": "lit", "points": [[0, 1], [1, 0.5, 9], ["a", None], 5, [1]], "private": True},
        {"name": "lit2", "points": [[0, 1], [1, 0.5, 9], ["a", None], 5, [1]]}, {"points": "no"}, 7]}},
    {"panel_id": "bar", "title": "bars", "kind": "bar", "spec": {"y_label": "%", "bars": [{"label": "a", "value": 1, "source": "claude"}, {"label": {"x": 1}, "value": [1]}, None, {"value": 2, "private": 1}]}},
    {"panel_id": "table", "title": "t", "kind": "table", "spec": {"columns": ["a", 1, None, {"b": 1}], "rows": [["x", 1, 2.0, None, True], "no", [{"token": "x"}]], "note": "undocumented"}},
    {"panel_id": "table2", "kind": "table", "spec": {"columns": "no", "rows": {"a": 1}}},
    {"panel_id": "stat", "title": "s", "kind": "stat", "spec": {"value": 0.93, "label": "acc", "sub": ["x"], "unit": 5}, "zone": "tiles"},
    {"panel_id": "text", "title": {"t": 1}, "kind": "text", "spec": {"text": "see /" "Users/someone/x and a@b.co"}, "zone": "research"},
    {"panel_id": "cmp", "title": "c", "kind": "comparison", "spec": {"metric": "acc", "higher_is_better": 1, "rows": [
        {"label": "x", "value": 0.1, "source": "research", "source_url": "https://e.org/x?token=TT#access_token=UU", "note": "n", "zz": 1}, {"label": "p", "private": True}]}},
    {"panel_id": "odd", "title": "o", "kind": "hologram", "spec": {"a": {"b": [1, 2]}, "series": [{"name": 1}], "bars": 5}},
    {"panel_id": "nokind", "spec": "x"}, {"panel_id": "nokind2", "kind": 5, "zone": 5, "spec": None}, {"panel_id": "k" * 300, "kind": "k" * 80, "zone": "z" * 80},
    {"panel_id": 17, "title": None}, {"panel_id": "  spaced  "}, {"panel_id": "priv", "private": True, "kind": "text", "spec": {"text": "hidden"}}, {"panel_id": ""}, {}, {"panel_id": None}]


@scenario
def records_panels(b):
    s = ses(b)
    t = tab(b, s)
    for i, p in enumerate(PANELS):
        b.post("/panels", dict(p, session_id=s) if i % 2 else dict(p, tab_id=t))
    b.post("/panels", raw=b'{"panel_id":"nan","kind":"stat","spec":{"value":NaN,"label":Infinity,"sub":-Infinity}}')
    b.check()
    b.post("/panels", {"panel_id": "line", "title": "replaced", "kind": "text", "spec": {"text": "now text"}})
    b.delete("/panels/line")
    b.delete("/panels/line")
    b.delete("/panels/with%20space%2Fslash")
    b.check()


@scenario
def metrics_and_flags(b):
    s, ps = ses(b), ses(b, "private one", private=True)
    t = tab(b, s)
    j = job(b, s, "trainer")
    b.post("/metrics", [{"session_id": s, "tab_id": t, "job_id": j, "run": "r", "step": i, "name": "loss", "value": 1.0 / (i + 1)} for i in range(20)])
    b.post("/metrics", {"session_id": s, "tab_id": t, "run": "r", "step": 21, "name": "loss", "value": 50})
    b.post("/metrics", {"session_id": s, "run": "r", "step": 22, "name": "loss", "value": "nan"})
    b.post("/metrics", {"session_id": s, "run": "r", "step": 23, "name": "acc", "value": "inf"})
    b.post("/metrics", raw=b'{"run":"r2","step":1,"name":"val_loss","value":NaN}')
    b.post("/metrics", {"run": "r2", "step": "7", "name": "val_loss", "value": "0.25", "version": "v3", "source": "research"})
    for bad in ({}, [], None, 5, [5], {"name": None}, {"name": "x"}, {"name": 5, "value": True}, {"name": {"a": 1}, "value": [1]}, {"metrics": 5, "name": "n", "value": 1},
                {"metrics": [{"name": "m", "value": 1}, 5]}, {"name": "v", "version": {"a": 1}}, {"name": "r", "run": ["x"], "value": 1, "step": "zz"}):
        b.post("/metrics", bad)
    b.post("/metrics", {"private": True, "session_id": s, "job_id": j, "metrics": [{"name": "loss", "run": "priv", "value": 1, "step": 1}, {"name": "loss", "run": "priv", "value": "nan", "step": 2, "session_id": ps}]})
    b.post("/metrics", [{"session_id": ps, "run": "r", "step": 30 + i, "name": "loss", "value": 0.1} for i in range(12)])
    b.post("/metrics", {"session_id": ps, "run": "r", "step": 50, "name": "loss", "value": 9.75})
    b.check()
    b.post("/metrics", {"metrics": [{"run": "flat", "step": i * 100, "name": "acc", "value": 0.5} for i in range(8)], "tab_id": t})
    b.post("/metrics", {"metrics": [{"run": "good", "step": i * 100, "name": "train_err", "value": 1.0 / (i + 1)} for i in range(8)]})
    b.tick(30)                      # periodic checks: "has not improved for 500 steps"
    b.check()
    b.post("/metrics", {"run": "flat", "step": 900, "name": "acc", "value": 0.75, "tab_id": t})
    b.tick(30)
    for q in ("?run=r", "?name=loss", "?run=r&name=loss&limit=5", f"?tab_id={t}", "?limit=0", "?run=none", "?limit=x", "?run="):
        b.get("/metrics" + q)
    b.put("/settings", {"stall_steps": 0})
    b.clock(30000)
    b.tick(30)                      # flags are resolved after 6 hours
    b.check()


@scenario
def metrics_long_series(b):
    s = ses(b)
    b.post("/metrics", [{"session_id": s, "run": "long", "step": i, "name": "acc", "value": round(0.5 + (i % 97) / 1000.0, 6)} for i in range(1000)])
    b.post("/metrics", [{"session_id": s, "run": "long", "step": 5000 - i, "name": "ppl", "value": i / 7.0} for i in range(401)])
    b.post("/metrics", [{"session_id": s, "run": "a|b", "name": "c", "step": 1, "value": 1}, {"session_id": s, "run": "a", "name": "b|c", "step": 1, "value": 2}])
    b.check()
    b.post("/metrics", {"session_id": s, "run": "long", "step": 1000.5, "name": "acc", "value": 0.99})
    b.post("/metrics", {"session_id": s, "run": "long", "step": 1000.5, "name": "acc", "value": None})
    b.check()


@scenario
def structured_values_are_redacted(b):
    s = ses(b)
    t = tab(b, s)
    v = {"cookie": "C1", "Token": "T1", " Password ": {"x": 1}, "nested": [{"api_key": 5, "fine": "ok"}], "url": "https://u:p@h.org/x?sig=1"}
    b.post("/events", {"msg": v, "session_id": s})
    b.post("/events", {"msg": json.dumps(v), "session_id": s})
    b.post("/events", {"msg": str(v), "session_id": s})
    b.post("/decisions", {"tab_id": t, "what": v, "why": [v]})
    b.put(f"/tabs/{t}/idea", {"idea": v, "why": str(v), "success": json.dumps(v)[:60]})
    b.put(f"/tabs/{t}/facts", [{"label": "f", "value": v}, {"label": "g", "value": json.dumps(v)}])
    b.post("/versions", {"artifact": v, "change": [v], "session_id": s})
    b.post("/panels", {"panel_id": "x", "title": v, "kind": "text", "spec": {"text": v}, "session_id": s})
    b.post("/panels", {"panel_id": "y", "title": "keys", "kind": "table", "spec": {"columns": ["c"], "rows": [[v]], "/" "Users/a/b": 1, "token=KKKKKKKK": 2}, "session_id": s})
    b.post("/baselines", {"metric": v, "value": v, "note": str(v), "session_id": s})
    job(b, s, "x", explanation=str(v))
    b.check()


def corpus():
    """Every string of the Python tests: paths, tokens, headers, links, addresses, texts that must stay as they are."""
    out = []
    for f in sorted(glob.glob(os.path.join(HERE, "..", "..", "..", "..", "tests", "test_*.py"))):
        for n in ast.walk(ast.parse(open(f).read())):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and 6 <= len(n.value) <= 1500:
                out.append(n.value)
    return sorted(set(out))


ME = getpass.getuser()          # (the name of the account is blanked out as well)
SCRUB = ["x\\ y /" "Users/a/My\\ Dir/file name.txt end", "\"/" "Users/x/My Project/final cut.mov\" tail", "at /tmp/a b/c d/e.txt, then", "~/x", "~", "/", "//", "(/etc/passwd)",
         "C:\\Users\\me\\a file.txt rest", "C:/" "Users/me/x", "x:/ no", "D:\\\\data\\\\runs", "/Applications/Final Cut Pro.app/Contents/MacOS/x y", "/System/Applications/Mail.app",
         "me@example.com, you@x.y.z.", "a@b", "10.0.0.1:8080 and 8.8.8.8", "1.2.3.4.5 10.1.2.3.4", "010.0.0.1", "fe80::1%en0", "::1", "[::1]:80", "::ffff:10.0.0.1", "2001:db8::1", "1:2:3:4:5:6:7:8",
         "Bearer abcdefgh", "bearer abc", "BEARER  abcdefghijk.lmn", "eyJabcdef.ghijkl", "eyJabcdefgh.ijklmnop.qrst", "sk-abcdefghijklmnop", "AKIAABCDEFGHIJKLMNOP", "hf_abcdefghijklmnopqrst",
         "xoxb-1234567890-abcdef", "token=abc", "token : 'a b c' d", "API-KEY=\"q r\" s", "apikey = x", "secret \"x y\"", "Password 'z'", "password: [secret]", "the token is here", "a" * 32, "0" * 40, "0123456789abcdef" * 2,
         "aB3" * 11, "aB3-_" * 8, "ResNet50" * 5, "Authorization: Basic dXNlcjpwYXNz", "proxy-authorization=digest abc", "Cookie: a=b; c=d\nnext line", "Set-Cookie: x", "{'cookie': 'a', \"token\": [1, 2, {'x': ']'}], 'k': 1}",
         '{"token": "a\\"b", "x": {"password": {"deep": [1]}}, "key": 12, "open": "', '{\\"secret\\": \\"v\\"}', "[{\"auth\": null}]", "https://user:pw@host.org/p?x=1&sig=abc#frag", "http://h/?a=b&token=%20x&c",
         "https://h/#access_token=zzz&x=1", "https://h/#section", "https://h/p?" + "q" * 40, "https://h/p?id=AbCdEfGh12345678IjKlMnOp90QrStUv.", "https://hooks.slack.com/services/T0/B0/xyz!", "https://a.discord.com/api/webhooks/1/x",
         "HTTPS://EXAMPLE.ORG/" "Users/x", "file:///" "Users/me/x", "s3://bucket/key", "é/" "Users/é/ü ö.txt ß", "日本語/tmp/日本 語.txt", "🚀 /" "Users/🚀/x", "tab\t/" "Users/x\ty", "/" "Users/x\n/" "Users/y", "", " ", ME, ME.capitalize() + "'s Mac", "x" + ME + "x", "_" + ME + "_", ME.upper() + "."]


@scenario
def scrub_corpus(b):
    s = ses(b)
    words = SCRUB + corpus()
    for k in range(0, len(words), 400):
        b.post("/panels", {"panel_id": "c%d" % k, "session_id": s, "title": "corpus", "kind": "table", "spec": {"columns": ["w"], "rows": [[w] for w in words[k:k + 400]]}}, state=False)
    b.fetch("/publish/preview")
    b.report()


@scenario
def explanation_corpus(b):
    s = ses(b)
    j = job(b, s, "the label")
    words = SCRUB + ["python train.py", "Python3.11 -m x", "bash run.sh now", "npm run build", "uv run x", "cargo run --release", "node a.js", "sh -c 'x'", "zsh  x.sh", "why a && b", "a || b", "$(x)", "use --flag here",
                     "use --flag=1", "end --flag", "a -- b", "python is a nice language", "The Label", " the   LABEL ", "x\x00y", "line one\nline two", "w " * 400, "é" * 700, "STRASSE straße", "ﬁne"] + corpus()[::9]
    for w in words:
        b.put(f"/jobs/{j}/explanation", {"explanation": w}, state=False)
    for v in (None, 5, [], {}, True, "  "):
        b.put(f"/jobs/{j}/explanation", {"explanation": v})
    b.put(f"/jobs/{j}/explanation", {"explanation": "Fine words.", "session_id": "s_other"})
    b.put(f"/jobs/{j}/explanation", {"explanation": "Fine words.", "session_id": s})
    b.put(f"/jobs/{j}/explanation", {"explanation": "Fine words.", "session_id": None})
    b.put(f"/jobs/{j}/explanation", [])
    b.put("/jobs/j_none/explanation", {"explanation": "Fine words."})


# ============================================================================================== jobs
@scenario
def jobs_create_inputs(b):
    s = ses(b)
    t = tab(b, s)
    for kw in ({}, {"label": ""}, {"label": None}, {"label": 5}, {"label": "x" * 400}, {"label": {"a": 1}}, {"label": "  s  "}, {"backend": "gpu"}, {"backend": ""}, {"backend": None}, {"backend": 5},
               {"backend": ["mac"]}, {"tab_id": t}, {"tab_id": "t_nope"}, {"tab_id": 5}, {"pid": 999999}, {"pid": "999999"}, {"pid": "x"}, {"pid": 0}, {"pid": None}, {"pid": 999999.7}, {"pid": [1]},
               {"total_steps": 100}, {"total_steps": "50"}, {"total_steps": 0}, {"total_steps": 2.9}, {"total_steps": "x"}, {"total_steps": -5}, {"resume_cmd": "echo hi", "checkpoint_dir": "/tmp/x", "cwd": "/tmp"},
               {"cwd": "relative"}, {"cwd": "/" + "x" * 1000}, {"cwd": 5}, {"cwd": ""}, {"needs_mac": True}, {"needs_mac": False}, {"private": True}, {"source": "user"}, {"source": "zz"}, {"managed_command": True}, {"managed_command": 1},
               {"resume_cmd": 5}, {"checkpoint_dir": True}, {"self_pid": True, "pid": 999999}, {"self_pid": True, "self_pgid": True, "pid": 999999}, {"job_id": "j_mine", "state": "finished"}):
        b.post("/jobs", dict({"session_id": s, "label": "L"}, **kw))
    for kw in ({"resume_cmd": {"a": 1}}, {"checkpoint_dir": [1]}, {"pid": True}, {"tab_id": {"a": 1}}):
        b.post("/jobs", dict({"session_id": s, "label": "L"}, **kw))
    for backend in ("colab", "kaggle"):
        for kw in ({}, {"needs_mac": True}, {"needs_mac": "x"}, {"pid": 999999, "self_pid": True}, {"managed_command": True}, {"private": True}):
            b.post("/jobs", dict({"session_id": s, "label": "L", "backend": backend}, **kw))
    for sid in (None, "", "s_nope", 5, 0):
        b.post("/jobs", {"session_id": sid, "label": "x"})
    b.post("/jobs", {})
    for e in ("Good words about why.", "L", " l ", "", None, 5, ["x"], "python x.py", "a --flag b", "z" * 5000, "to /" "Users/me/x"):
        b.post("/jobs", {"session_id": s, "label": "L", "explanation": e})
        b.post("/jobs", {"session_id": s, "label": e if isinstance(e, str) else "L", "explanation": e, "label_from_explanation": True})
    b.check()


DRIVE = {       # how to bring a job into each state
    "running": lambda b, j, k: None,
    "reported": lambda b, j, k: b.post(f"/jobs/{j}/progress", {"step": 10, "total_steps": 100, "compute_s": 50}),
    "pausing": lambda b, j, k: (b.post(f"/jobs/{j}/progress", {"step": 10}), b.post(f"/jobs/{j}/pause", {"reason": "sleep"})),
    "paused": lambda b, j, k: (b.post(f"/jobs/{j}/progress", {"step": 10}), b.post(f"/jobs/{j}/pause", {}), state(b, j, "paused")),
    "paused_exited": lambda b, j, k: (b.post(f"/jobs/{j}/pause", {"reason": "quota"}), state(b, j, "paused", exited=True, released=k != "mac")),
    "resuming": lambda b, j, k: (b.post(f"/jobs/{j}/progress", {"step": 10}), b.post(f"/jobs/{j}/pause", {}), b.post(f"/jobs/{j}/resume")),
    "needs_relaunch": lambda b, j, k: state(b, j, "needs_relaunch"),
    "finished": lambda b, j, k: state(b, j, "finished", end_reason="stopped"),
    "cancelling": lambda b, j, k: (b.post(f"/jobs/{j}/progress", {"step": 10}), b.post(f"/jobs/{j}/cancel")),
    "stopping": lambda b, j, k: (b.post(f"/jobs/{j}/progress", {"step": 10}), b.post(f"/jobs/{j}/stop-after-save")),
}
REPORTS = [{"state": "running"}, {"state": "paused"}, {"state": "paused", "reason": "sleep"}, {"state": "paused", "exited": True, "reason": "guard"}, {"state": "paused", "released": True},
           {"state": "paused", "exited": True}, {"state": "pausing"}, {"state": "resuming"}, {"state": "needs_relaunch"}, {"state": "finished"}, {"state": "finished", "end_reason": "failed", "exited": True},
           {"state": "finished", "end_reason": "cancelled"}]
ACTIONS = [("pause", {}), ("pause", {"reason": "guard"}), ("pause", {"reason": "zz"}), ("stop", {}), ("resume", None), ("cancel", None), ("stop-after-save", None), ("stop-after-epoch", None)]


def matrix(b, backend, make, second, only=None):
    s = ses(b, backend)
    for name, drive in DRIVE.items():
        for i, act in enumerate(second):
            j = make(b, s, "%s %d" % (name, i))
            drive(b, j, backend)
            act(b, j)
        beat(b, s)
        b.tick(3)


def reports(b, j_body):
    return [lambda b, j, r=r: state(b, j, **r) for r in j_body]


def actions():
    return [lambda b, j, a=a: b.post(f"/jobs/{j}/{a[0]}", a[1]) for a in ACTIONS]


@scenario
def matrix_mac_reports(b):
    matrix(b, "mac", lambda b, s, l: job(b, s, l), reports(b, REPORTS))


@scenario
def matrix_mac_actions(b):
    matrix(b, "mac", lambda b, s, l: job(b, s, l), actions())


@scenario
def matrix_colab_reports(b):
    matrix(b, "colab", lambda b, s, l: job(b, s, l, backend="colab"), reports(b, REPORTS))


@scenario
def matrix_colab_actions(b):
    matrix(b, "colab", lambda b, s, l: job(b, s, l, backend="colab", needs_mac=True), actions())


@scenario
def matrix_kaggle_reports(b):
    matrix(b, "kaggle", lambda b, s, l: job(b, s, l, backend="kaggle", resume_cmd="user/nb"), reports(b, REPORTS))


@scenario
def matrix_kaggle_actions(b):
    matrix(b, "kaggle", lambda b, s, l: job(b, s, l, backend="kaggle", resume_cmd="user/nb"), actions())


def deadpid(b, s, l):       # a process on record that is gone
    return job(b, s, l, pid=999999, self_pid=True, resume_cmd="true")


@scenario
def matrix_dead_process_reports(b):
    matrix(b, "mac", deadpid, reports(b, REPORTS[:9]))


@scenario
def matrix_dead_process_actions(b):
    matrix(b, "mac", deadpid, actions())


@scenario
def matrix_live_process(b):
    """mlp.py's own process: reports and actions in every state."""
    s = ses(b)
    ps = [b.spawn("sleep 300") for _ in range(3)]
    n = 0
    for name, drive in DRIVE.items():
        for act in [lambda b, j, r=r: state(b, j, **r) for r in (REPORTS[0], REPORTS[1], REPORTS[3], REPORTS[8])] + actions()[:1] + actions()[4:7]:
            p = ps[n % 3]
            n += 1
            j = job(b, s, "%s %d" % (name, n), pid=p, self_pid=True, resume_cmd="true")
            drive(b, j, "mac")
            act(b, j)


@scenario
def state_report_inputs(b):
    s = ses(b)
    j = job(b, s)
    for raw in (b"running", b'"paused"', b'"running"', b"paused", b"nonsense", b"", b"null", b"5", b"[]", b'{"state": null}', b'{"state": "RUNNING"}', b'{"state": ["running"]}', b'{"state": {"a": 1}}', b"{broken"):
        b.post(f"/jobs/{j}/state", raw=raw)
    for kw in ({"pid": "abc"}, {"pid": 0}, {"pid": -5}, {"pid": 999998}, {"cwd": "/tmp"}, {"cwd": "rel"}, {"cwd": 5}, {"exited": "yes"}, {"reason": ["x"]}, {"reason": "x"}):
        state(b, j, "running", **kw)
        state(b, j, "paused", **kw)
    for er in ("done", "failed", "zz", None, 5, ["done"]):
        k = job(b, s, "end")
        state(b, k, "finished", end_reason=er)
        state(b, k, "finished", end_reason="failed")
        state(b, k, "paused")
    state(b, "j_nope", "running")
    b.post(f"/jobs/{j}/state", {"state": "running", "pid": [1]})


@scenario
def wrapper_reports(b):
    """`mlp run` (managed_command) and its exit reports."""
    s = ses(b)
    for kw in ({"exit_code": 3}, {"exit_code": 0}, {"exit_code": 300}, {"exit_code": True}, {"exit_code": "3"}, {"failure_stage": "lease"}, {"failure_stage": "spawn"}, {"failure_stage": "odd"}, {"failure_stage": 5},
               {"exit_code": 2, "wrapper": 1}):
        j = job(b, s, "w", managed_command=True)
        state(b, j, **dict({"state": "finished", "end_reason": "failed", "wrapper": True}, **kw))
    p = b.spawn()
    j = job(b, s, "crash seen first", managed_command=True)
    b.post(f"/jobs/{j}/progress", {"pid": p, "wrapper": True, "self_pid": True, "self_pgid": True})
    b.kill(p)
    b.tick(3)
    state(b, j, "finished", wrapper=True, child_pid=p, end_reason="failed", exit_code=9)
    q = b.spawn()
    k = job(b, s, "somebody else's exit", managed_command=True, pid=q)
    b.kill(q)
    b.tick(3)
    state(b, k, "finished", wrapper=True, child_pid=999999, end_reason="done")
    b.clock(31)
    state(b, k, "finished", wrapper=True, child_pid=q, end_reason="done")
    r = b.spawn()
    m = job(b, s, "held", managed_command=True, pid=r)
    b.post(f"/jobs/{m}/pause", {})
    state(b, m, "paused", exited=True)
    state(b, m, "finished", wrapper=True, child_pid=r, end_reason="done")
    state(b, m, "finished")


@scenario
def progress_inputs(b):
    s = ses(b)
    j = job(b, s, "p", total_steps=100)
    for body in ({"step": 5}, {"step": "7", "total_steps": "50"}, {"step": 7.9}, {"step": "x"}, {"step": None}, {"step": True}, {"step": -3}, {"step": 4}, {"epoch": 1.5, "vram_pct": 50, "compute_s": 12},
                 {"epoch": "2", "vram_pct": 95}, {"vram_pct": 91.0}, {"compute_s": "nan"}, {"last_checkpoint_at": 5}, {"metrics": {"loss": 1.0, "acc": "0.5", "bad": "x", "lr": 1e-5}, "step": 9},
                 {"metrics": [1]}, {"metrics": {"loss": {"a": 1}}}, {"metrics": {"loss": 3}, "run": "other", "private": True}, {"run": ["x"], "metrics": {"loss": 3}}, {"state": "paused"}, {"state": "zz"}, {"state": "running"},
                 {"paused": True, "step": 10}, {"exited": True}, {"state": "finished", "step": 11, "end_reason": "failed"}, {"step": 12, "metrics": {"loss": 1}}, {"state": "running"}, {}):
        b.post(f"/jobs/{j}/progress", body)
    for raw in (b"", b"[]", b"5", b'"x"', b"null"):
        b.post(f"/jobs/{j}/progress", raw=raw)
    b.post("/jobs/j_nope/progress", {"step": 1})
    k = job(b, s, "large numbers")
    for body in ({"epoch": 1e300}, {"step": 9007199254740993}, {"step": 2 ** 63 - 1}, {"total_steps": 2 ** 62}):
        b.post(f"/jobs/{k}/progress", body)
    b.get(f"/jobs/{k}")


HUGE = (BIG, -BIG, 2 ** 63, -2 ** 63 - 1, 2 ** 64, "1e30", 10 ** 400)


@scenario(known=BEYOND)
def huge_numbers_in_jobs(b):
    s = ses(b)
    j = job(b, s)
    for v in HUGE:
        for f in ("pid", "total_steps"):
            b.post("/jobs", {"session_id": s, "label": "L", f: v})
        b.post(f"/jobs/{j}/state", {"state": "running", "pid": v})
        for f in ("step", "total_steps", "epoch", "compute_s", "vram_pct", "last_checkpoint_at", "resumed_from_step", "pid"):
            b.post(f"/jobs/{j}/progress", {f: v})


@scenario(known=BEYOND)
def huge_numbers_elsewhere(b):
    s = ses(b)
    t = tab(b, s)
    for v in HUGE:
        for k in ("fan_max_rpm", "max_cpu_cores", "max_mac_jobs", "mac_gpu_slots", "cpu_cap_pct", "gpu_cap_pct", "ram_headroom_gb", "swap_growth_mb", "keep_warm_minutes", "stall_steps", "wake_grace_s", "max_ram_gb"):
            b.put("/settings", {k: v}, state=False)
        for k in ("cpu_cores", "ram_gb", "vram_gb", "est_minutes"):
            b.post("/leases", {"session_id": s, k: v})
        b.post(f"/sessions/{s}/priority", {"priority": v})
        b.post("/metrics", {"name": "loss", "run": "r", "step": v, "value": v})
        b.post("/capacity", {"backend": "colab", "gpu_count": v, "vram_total_gb": v, "vram_used_gb": 1, "weekly_quota_left_h": v})
        b.put(f"/tabs/{t}/health", [{"metric": "m", "now": v}])
        b.post("/panels", {"panel_id": "p", "kind": "stat", "spec": {"value": v}})
        b.post("/events", {"msg": v})


@scenario
def progress_resume_checks(b):
    """Older checkpoints, fresh starts, the lowest step a relaunch may resume from."""
    s = ses(b)
    for backend in ("mac", "colab"):
        j = job(b, s, "older " + backend, backend=backend)
        b.post(f"/jobs/{j}/progress", {"step": 1000, "compute_s": 1000, "total_steps": 9000})
        b.post(f"/jobs/{j}/progress", {"step": 5000, "compute_s": 1800, "last_checkpoint_at": 1000.5})
        b.get(f"/jobs/{j}/control")
        state(b, j, "needs_relaunch")
        b.post(f"/jobs/{j}/resume")
        b.post(f"/jobs/{j}/progress", {"step": 100, "resumed_from_step": 100})
        b.post(f"/jobs/{j}/progress", {"step": 100, "resumed_from_step": 100})
        b.post(f"/jobs/{j}/progress", {"step": 120, "paused": True})
        b.post(f"/jobs/{j}/resume")
        b.post(f"/jobs/{j}/progress", {"step": 130, "compute_s": 1900})
        b.post(f"/jobs/{j}/progress", {"step": 140, "last_checkpoint_at": 2000})
        state(b, j, "needs_relaunch")
        b.post(f"/jobs/{j}/resume")
        b.post(f"/jobs/{j}/progress", {"resumed_from_step": 0, "exited": True})
        b.post(f"/jobs/{j}/progress", {"resumed_from_step": 0})
        b.post(f"/jobs/{j}/progress", {"step": 1})
        state(b, j, "running")
        b.post(f"/jobs/{j}/resume")
        b.post(f"/jobs/{j}/progress", {"resumed_from_step": 0, "step": 0})
        b.post(f"/jobs/{j}/progress", {"step": 3, "resumed_from_step": -1})
        b.post(f"/jobs/{j}/progress", {"step": 3, "resumed_from_step": 2})
        b.post(f"/jobs/{j}/progress", {"step": 4, "last_checkpoint_at": 3000, "resumed_from_step": "3"})
        b.get(f"/jobs/{j}")
    j = job(b, s, "small loss")
    b.post(f"/jobs/{j}/progress", {"step": 1000, "compute_s": 10})
    b.post(f"/jobs/{j}/progress", {"resumed_from_step": 990})
    b.check()


@scenario
def checkpoint_deadline(b):
    s = ses(b)
    a = job(b, s, "trains", total_steps=10)
    c = job(b, s, "plain command")
    d = job(b, s, "has a folder", checkpoint_dir="/tmp/ck")
    p, e = own(b, s, "mlp", group=False)
    f = job(b, s, "waits for its lease", checkpoint_dir="/tmp/ck")
    b.put("/settings", {"max_mac_jobs": 1})
    l = lease(b, s, d)
    lease(b, s, f)
    b.clock(901)
    beat(b, s)
    b.tick(30)
    b.post(f"/jobs/{a}/progress", {"step": 1, "last_checkpoint_at": 5})
    b.post(f"/jobs/{d}/pause", {})
    b.clock(60)
    beat(b, s)
    b.tick(30)
    b.post(f"/jobs/{d}/resume", {})
    b.post(f"/sessions/{s}/heartbeat", {})
    b.delete(f"/leases/{l['lease_id']}")
    b.clock(1000)
    beat(b, s)
    b.tick(30)
    state(b, e, "finished")
    b.check()


@scenario
def job_freeze_and_resume(b):
    """Pause of a group the coordinator may signal freezes it; Resume continues it."""
    s = ses(b)
    p, j = own(b, s, "tree", "sleep 300 & sleep 301 & sleep 302")
    lease(b, s, j, ram_gb=2)
    b.post(f"/jobs/{j}/pause", {"reason": "user"})
    b.expect(p, "stopped")
    b.tick(3)
    b.clock(300)
    b.tick(6)
    b.get(f"/jobs/{j}/control")
    b.post(f"/jobs/{j}/pause", {})
    b.post(f"/jobs/{j}/resume")
    b.expect(p, "runs")
    b.post(f"/jobs/{j}/pause", {"reason": "heat"})
    b.expect(p, "stopped")
    b.post(f"/jobs/{j}/stop-after-save")
    b.post(f"/jobs/{j}/resume")
    b.expect(p, "runs")
    b.kill(p)
    b.tick(3)
    b.post(f"/jobs/{j}/cancel")


@scenario
def job_freeze_then_cancel(b):
    """A frozen process can neither save nor exit: Cancel continues it and tells it to end."""
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "tree", "sleep 300 & sleep 301 & sleep 302")
    q, k = own(b, s, "deaf", DEAF, resume_cmd="true", cwd=b.dir)
    lease(b, s, j, ram_gb=2)
    for x, y in ((p, j), (q, k)):
        b.post(f"/jobs/{y}/pause", {"reason": "user"})
        b.expect(x, "stopped")
        b.post(f"/jobs/{y}/cancel")
    b.expect(p, "gone")
    b.expect(q, "runs")
    b.tick(3)
    b.get(f"/jobs/{j}/control")
    b.clock(31, tick=2)
    b.expect(q, "gone")
    b.tick(3)
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{k}/cancel")
    b.check()


@scenario
def job_freeze_fallback(b):
    """mlp.py does not confirm a pause within 90 s: frozen, with its children."""
    s = ses(b)
    p, j = own(b, s, "stuck", "sleep 300 & sleep 301", group=False)
    q, k = own(b, s, "confirms", group=False)
    h = b.spawn()
    m = job(b, s, "by hand", pid=h)
    for x in (j, k, m):
        b.post(f"/jobs/{x}/progress", {"step": 3})
        b.post(f"/jobs/{x}/pause", {})
    state(b, k, "paused", pid=q, self_pid=True)
    b.clock(80, tick=3)
    beat(b, s)
    b.clock(15, tick=3)
    b.expect(p, "stopped")
    b.post(f"/jobs/{j}/resume")
    b.expect(p, "runs")
    b.post(f"/jobs/{j}/pause", {})
    b.clock(95, tick=3)
    b.kill(p)
    b.tick(3)
    b.post(f"/jobs/{m}/resume")


@scenario
def job_user_stop(b):
    s = ses(b)
    p, j = own(b, s, "obeys")
    lease(b, s, j)
    b.post(f"/jobs/{j}/stop", {})
    b.expect(p, "gone")
    b.tick(1)
    b.post(f"/jobs/{j}/stop", {})
    q, k = own(b, s, "deaf", DEAF, resume_cmd="true")
    lease(b, s, k)
    b.post(f"/jobs/{k}/stop", {"reason": "user"})
    b.tick(3)
    b.clock(20, tick=2)
    b.expect(q, "runs")
    b.clock(11, tick=1)
    b.expect(q, "gone")
    b.tick(3)
    r, m = own(b, s, "frozen, then stopped", group=True)
    b.post(f"/jobs/{m}/pause", {})
    b.expect(r, "stopped")
    b.post(f"/jobs/{m}/stop")
    b.expect(r, "gone")
    b.tick(2)
    h = b.spawn()
    n = job(b, s, "by hand", pid=h)
    b.post(f"/jobs/{n}/stop", {})
    b.tick(2)
    b.post(f"/sessions/{s}/heartbeat", {})
    c = job(b, s, "cloud", backend="colab")
    b.post(f"/jobs/{c}/stop", {"reason": "quota"})
    x = job(b, s, "never reported")
    b.post(f"/jobs/{x}/stop", raw=b"")
    b.post(f"/jobs/{x}/stop", raw=b'"zz"')
    b.tick(1)
    b.post("/jobs/j_nope/stop", {})


@scenario
def job_stop_then_resume(b):
    """Resume after the SIGTERM: the job is relaunched once its process is gone."""
    s = ses(b, cwd=b.dir)
    q, k = own(b, s, "deaf", DEAF, resume_cmd="sleep 305", cwd=b.dir)
    lease(b, s, k, ram_gb=2)
    b.post(f"/jobs/{k}/stop", {})
    b.post(f"/jobs/{k}/resume")
    b.post(f"/jobs/{k}/resume")
    state(b, k, "finished", wrapper=True, child_pid=q)
    b.tick(2)
    b.kill(q)
    b.tick(3)
    b.tick(1)
    b.post(f"/jobs/{k}/cancel")
    p, j = own(b, s, "cancelled while stopping", DEAF, resume_cmd="sleep 305", cwd=b.dir)
    b.post(f"/jobs/{j}/stop", {})
    b.post(f"/jobs/{j}/cancel")
    state(b, j, "needs_relaunch")
    b.kill(p)
    b.tick(2)
    b.check()


@scenario
def job_stop_after_save(b):
    s = ses(b)
    p, j = own(b, s, "group")
    b.post(f"/jobs/{j}/progress", {"step": 5, "last_checkpoint_at": 100})
    b.post(f"/jobs/{j}/stop-after-save")
    b.post(f"/jobs/{j}/progress", {"step": 6, "last_checkpoint_at": 100})
    b.post(f"/jobs/{j}/progress", {"step": 7, "last_checkpoint_at": 200})
    b.expect(p, "gone")
    b.tick(2)
    q, k = own(b, s, "mlp", group=False)
    b.post(f"/jobs/{k}/stop-after-epoch")
    b.post(f"/jobs/{k}/progress", {"step": 7, "last_checkpoint_at": 200, "pid": q, "self_pid": True})
    state(b, k, "paused", exited=True, reason="user")
    b.kill(q)
    b.tick(3)
    m = job(b, s, "cooperative")
    b.post(f"/jobs/{m}/stop-after-save")
    b.post(f"/jobs/{m}/progress", {"step": 7, "last_checkpoint_at": 200})
    state(b, m, "paused", exited=True)
    b.post(f"/jobs/{m}/resume")
    c = job(b, s, "cloud", backend="kaggle")
    b.post(f"/jobs/{c}/stop-after-save")
    b.post(f"/jobs/{c}/progress", {"step": 7, "last_checkpoint_at": 200})
    state(b, c, "paused", released=True)
    b.post(f"/sessions/{s}/heartbeat", {})
    b.post("/jobs/j_nope/stop-after-save")
    state(b, m, "finished")
    b.post(f"/jobs/{m}/stop-after-save")


@scenario
def job_crash_and_relaunch(b):
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "crashes", group=False, resume_cmd="sleep 306", cwd=b.dir)
    lease(b, s, j, ram_gb=2, cpu_cores=2)
    b.post(f"/jobs/{j}/progress", {"step": 50, "last_checkpoint_at": 100})
    b.kill(p)
    b.tick(3)
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{j}/resume")
    b.tick(3)
    b.post(f"/jobs/{j}/progress", {"step": 50, "resumed_from_step": 50})
    b.post(f"/jobs/{j}/pause", {})
    b.tick(3)
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{j}/stop", {})
    b.tick(1)
    b.check()
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{j}/cancel")
    b.tick(3)
    for cmd, cwd in (("sleep 306", "/nonexistent/folder"), ("exit 3", b.dir), ("nonexistent_command_xyz", b.dir), ("cd / && sleep 306", b.dir)):
        k = job(b, s, "relaunch: " + cmd, resume_cmd=cmd, cwd=cwd)
        state(b, k, "needs_relaunch")
        b.post(f"/jobs/{k}/resume")
        b.tick(1)
        b.clock(61, tick=3)
        beat(b, s)
        b.post(f"/jobs/{k}/cancel")
    o = ses(b, "no folder")
    k = job(b, o, "nowhere to start", resume_cmd="sleep 306")
    state(b, k, "needs_relaunch")
    b.post(f"/jobs/{k}/resume")
    k = job(b, o, "no command")
    state(b, k, "needs_relaunch")
    b.post(f"/jobs/{k}/resume")
    b.post(f"/jobs/{k}/resume")
    b.post(f"/sessions/{o}/heartbeat", {})


@scenario
def relaunch_admission(b):
    s = ses(b, cwd=b.dir)
    mk = lambda l, **kw: job(b, s, l, resume_cmd="sleep 307", cwd=b.dir, **kw)  # noqa
    holder = lease(b, s, job(b, s, "holder"), cpu_cores=8)
    j = mk("needs cores")
    lease(b, s, j, cpu_cores=1)
    state(b, j, "needs_relaunch")
    k = mk("declared big")
    l = lease(b, s, k, cpu_cores=2)
    state(b, k, "needs_relaunch")
    b.put("/settings", {"backends": {"mac": False}})
    b.post(f"/jobs/{j}/resume")
    b.put("/settings", {"backends": {"mac": True}})
    b.put("/settings", {"max_mac_jobs": 1})
    b.post(f"/jobs/{k}/resume")
    b.tick(1)
    b.put("/settings", {"max_mac_jobs": 0})
    b.post(f"/jobs/{k}/pause", {})
    b.post(f"/jobs/{k}/resume")
    b.delete(f"/leases/{holder['lease_id']}")
    b.tick(2)
    b.check()
    m = mk("no declaration")
    state(b, m, "needs_relaunch")
    b.put("/settings", {"max_ram_gb": 20})
    b.post(f"/jobs/{m}/resume")
    b.tick(1)
    lease(b, s, m, ram_gb=3)
    b.tick(1)
    n = mk("too big for the cap")
    lease(b, s, n, ram_gb=10)
    state(b, n, "needs_relaunch")
    b.put("/settings", {"max_ram_gb": 5})
    b.post(f"/jobs/{n}/resume")
    b.tick(1)
    o = mk("private one", private=True)
    lease(b, s, o, ram_gb=1, private=True)
    state(b, o, "needs_relaunch")
    b.post(f"/jobs/{o}/resume")
    b.tick(1)
    b.check()


@scenario
def relaunch_waits_for_the_old_process(b):
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "still there", group=False, resume_cmd="sleep 308", cwd=b.dir)
    state(b, j, "paused", exited=True, pid=p, self_pid=True)
    b.post(f"/jobs/{j}/resume")
    b.tick(3)
    b.clock(31)
    b.tick(3)
    b.kill(p)
    b.tick(3)
    b.check()
    b.post(f"/jobs/{j}/cancel")


@scenario
def job_detached_by_another(b):
    s, ps = ses(b), ses(b, "private", private=True)
    p, j = own(b, s, "first", group=False, resume_cmd="sleep 309")
    lease(b, s, j)
    k = job(b, s, "second", pid=p, self_pid=True)
    b.post(f"/jobs/{k}/progress", {"step": 1, "pid": p, "self_pid": True})
    b.post(f"/jobs/{k}/pause", {})
    m = job(b, ps, "third (private)", pid=p, self_pid=True)
    b.post(f"/jobs/{j}/pause", {})
    state(b, j, "running", pid=p, self_pid=True)
    q, g = own(b, s, "grouped")
    n = job(b, s, "takes the group's process", pid=q, self_pid=True)
    b.tick(3)
    b.check()
    b.post(f"/jobs/{g}/resume")
    b.post(f"/jobs/{m}/cancel")
    b.post(f"/jobs/{n}/stop", {})
    b.expect(q, "gone")
    b.tick(3)


@scenario
def job_lingering_kernel(b):
    """A notebook kernel: the job says it exited, its process stays and keeps the lease."""
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "kernel", group=False, resume_cmd="sleep 310")
    lease(b, s, j, ram_gb=4)
    state(b, j, "paused", exited=True, process_alive=True, pid=p, self_pid=True)
    b.tick(3)
    b.post(f"/jobs/{j}/resume")
    b.tick(3)
    b.kill(p)
    b.tick(3)
    b.post(f"/jobs/{j}/cancel")
    q, k = own(b, s, "ends slowly", group=False)
    lease(b, s, k, ram_gb=4)
    state(b, k, "finished", pid=q, self_pid=True)
    b.tick(3)
    b.clock(31, tick=3)
    beat(b, s)
    b.kill(q)
    b.tick(3)
    h = b.spawn()
    m = job(b, s, "by hand", pid=h)
    lease(b, s, m)
    state(b, m, "paused", exited=True)
    r, n = own(b, s, "stopped while it lingers", group=False)
    state(b, n, "paused", exited=True, pid=r, self_pid=True)
    b.post(f"/jobs/{n}/stop", {})
    b.expect(r, "runs")
    b.tick(3)
    b.check()


@scenario
def job_pid_changes(b):
    s = ses(b)
    p, q = b.spawn(), b.spawn()
    j = job(b, s, "attaches")
    b.post(f"/jobs/{j}/progress", {"step": 1, "pid": p})
    b.post(f"/jobs/{j}/progress", {"step": 2, "pid": p, "self_pid": True})
    b.post(f"/jobs/{j}/progress", {"step": 2, "pid": q, "wrapper": True})
    b.post(f"/jobs/{j}/progress", {"step": 3, "pid": q, "self_pid": True, "self_pgid": True})
    b.post(f"/jobs/{j}/progress", {"step": 4, "pid": 999999, "self_pid": True, "self_pgid": True})
    b.tick(3)
    b.post(f"/jobs/{j}/progress", {"step": 5, "pid": q})
    b.tick(3)
    state(b, j, "running", pid=p, self_pid=True)
    state(b, j, "finished", pid=p, self_pid=True)
    state(b, j, "running", pid=p, self_pid=True)
    state(b, j, "running", pid=q, self_pid=True)
    b.post(f"/jobs/{j}/cancel")
    b.post(f"/jobs/{j}/pause", {})
    state(b, j, "paused", exited=True)
    b.tick(3)


@scenario
def job_quiet_and_presumed_gone(b):
    """Jobs without a process whose session is gone; taken to be gone after 10 minutes, and heard again."""
    s, o = ses(b, cwd=b.dir), ses(b, "stays")
    j = job(b, s, "left behind", resume_cmd="sleep 311", cwd=b.dir)
    b.post(f"/jobs/{j}/progress", {"step": 5})
    k = job(b, s, "paused by the user later")
    b.post(f"/jobs/{k}/progress", {"step": 5})
    m = job(b, s, "cancelled later")
    b.post(f"/jobs/{m}/progress", {"step": 5})
    n = job(b, o, "with its session")
    b.post(f"/jobs/{n}/progress", {"step": 5})
    c = job(b, s, "cloud, never heard", backend="colab")
    b.delete(f"/sessions/{s}")
    b.post(f"/jobs/{k}/pause", {})
    b.post(f"/jobs/{m}/cancel")
    b.clock(601)
    beat(b, o)
    b.tick(3)
    b.check()
    b.post(f"/jobs/{j}/resume")         # asks first
    b.get(f"/jobs/{j}")
    b.post(f"/jobs/{j}/resume")         # the user's word
    b.tick(3)
    b.post(f"/jobs/{j}/cancel")
    b.post(f"/jobs/{k}/progress", {"step": 6})
    b.post(f"/jobs/{c}/cancel")
    q = job(b, None, "of nobody")
    b.post(f"/jobs/{q}/progress", {"step": 1})
    b.clock(700, tick=3)
    state(b, q, "running")
    b.post(f"/jobs/{q}/progress", {"step": 2})
    b.clock(700, tick=3)
    b.post(f"/jobs/{q}/progress", {"step": 3, "state": "finished"})
    b.clock(200, tick=5)
    b.post(f"/jobs/{n}/cancel")


@scenario
def cloud_jobs(b):
    s = ses(b)
    c = job(b, s, "colab", backend="colab", needs_mac=True)
    k = job(b, s, "kaggle", backend="kaggle", resume_cmd="user/notebook")
    f = job(b, s, "kaggle folder", backend="kaggle", resume_cmd="kaggle kernels push -p /nonexistent/folder")
    lease(b, s, k, backend="kaggle", gpu=True)
    for j in (c, k, f):
        b.post(f"/jobs/{j}/progress", {"step": 10, "total_steps": 20, "compute_s": 5})
        b.post(f"/jobs/{j}/pause", {})
        state(b, j, "paused", released=True)
        state(b, j, "paused", released=True)
    b.put("/settings", {"backends": {"kaggle": False}})
    for j in (c, k, f):
        b.post(f"/jobs/{j}/resume")
    b.post(f"/sessions/{s}/heartbeat", {})
    b.put("/settings", {"backends": {"kaggle": True}})
    b.tick(1)
    b.check()
    b.post(f"/jobs/{k}/pause", {})
    b.post(f"/jobs/{k}/resume")
    state(b, k, "running")
    state(b, c, "running")
    b.post(f"/jobs/{c}/pause", {"reason": "sleep"})
    state(b, c, "paused", reason="sleep", released=True)
    b.post(f"/jobs/{c}/resume")
    b.post(f"/sessions/{s}/heartbeat", {})
    b.post(f"/jobs/{c}/pause", {})
    b.post(f"/sessions/{s}/heartbeat", {})
    b.post(f"/jobs/{f}/cancel")
    b.post(f"/jobs/{c}/cancel")
    b.put("/settings", {"keep_warm_minutes": 5, "pause_cloud_on_sleep": True})
    b.check()


# ============================================================================================== leases
@scenario
def leases_inputs(b):
    s = ses(b)
    j, c, f = job(b, s), job(b, s, "cloud", backend="colab"), job(b, s, "over")
    state(b, f, "finished")
    gone = ses(b, "gone")
    b.delete(f"/sessions/{gone}")
    for body in ({}, {"session_id": "s_nope"}, {"session_id": gone}, {"session_id": s, "backend": "tpu"}, {"session_id": s, "job_id": "j_nope"}, {"session_id": s, "job_id": c}, {"session_id": s, "job_id": f},
                 {"session_id": s, "job_id": j, "backend": "colab"}, {"session_id": ses(b, "o"), "job_id": j}, {"session_id": 5}):
        b.post("/leases", body)
    for k in ("cpu_cores", "ram_gb", "vram_gb", "est_minutes"):
        for v in (-1, "x", "2", " 3 ", "nan", "inf", True, None, [1], {"a": 1}, 0, 1.5, "1_0", "0x10", "1e1", 1e308):
            r = b.post("/leases", {"session_id": s, k: v})
            if r.status == 200:
                b.delete(f"/leases/{r['lease_id']}")
    lease(b, s, ram_gb=60)
    lease(b, s, ram_gb=56)
    lease(b, s, cpu_cores=11)
    lease(b, s, cpu_cores=10.5, private=True)
    lease(b, s, gpu="yes", backend=None)
    lease(b, s, est_minutes=None, ram_gb=None, cpu_cores=None)
    for raw in (b"[]", b"x", b"null"):
        b.post("/leases", raw=raw)
    b.delete("/leases/l_nope")
    b.post("/leases/l_nope/claim", {})
    b.check()


@scenario
def leases_queue_and_priorities(b):
    lo, mid, hi = ses(b, "low", priority=3), ses(b, "mid"), ses(b, "high", priority=1)
    a = lease(b, mid, cpu_cores=8)
    q1 = lease(b, lo, cpu_cores=4)
    q2 = lease(b, mid, cpu_cores=4)
    q3 = lease(b, hi, cpu_cores=4)
    q4 = lease(b, hi, cpu_cores=1)          # would fit, but may not overtake
    b.check()
    b.post(f"/sessions/{lo}/priority", {"priority": 1})
    b.delete(f"/leases/{a['lease_id']}")
    b.tick(1)
    b.get("/leases")
    b.delete(f"/leases/{q3['lease_id']}")
    b.delete(f"/leases/{q3['lease_id']}")
    b.delete(f"/leases/{q1['lease_id']}")
    j = job(b, lo, "waits paused")
    b.sample(ram_available_gb=12.0, tick=1)
    w = lease(b, lo, j, ram_gb=5)
    x = lease(b, mid, ram_gb=6)
    b.post(f"/jobs/{j}/pause", {})
    b.tick(1)
    b.post(f"/jobs/{j}/resume")
    b.sample(ram_available_gb=40.0, tick=1)
    b.check()
    b.post(f"/sessions/{hi}/heartbeat", {})
    b.delete(f"/sessions/{mid}")
    b.delete(f"/sessions/{lo}")
    for q in (q2, q4, w, x):
        b.delete(f"/leases/{q['lease_id']}")


@scenario
def leases_caps(b):
    s = ses(b)
    b.put("/settings", {"max_cpu_cores": 4, "max_ram_gb": 6.5, "max_mac_jobs": 3})
    ls = [lease(b, s, cpu_cores=2, ram_gb=2), lease(b, s, cpu_cores=5), lease(b, s, ram_gb=7), lease(b, s, cpu_cores=2, ram_gb=3), lease(b, s, cpu_cores=1, ram_gb=1)]
    b.check()
    b.put("/settings", {"max_cpu_cores": 0})
    b.tick(1)
    lease(b, s, cpu_cores=1, ram_gb=0.5)
    b.put("/settings", {"max_ram_gb": 0})
    b.put("/settings", {"max_mac_jobs": 1})
    lease(b, s, cpu_cores=9)
    b.put("/settings", {"max_cpu_cores": 3})        # what waits can never fit any more: refused
    b.put("/settings", {"max_mac_jobs": 0, "mac_gpu_slots": 1})
    g1, g2 = lease(b, s, gpu=True), lease(b, s, gpu=True)
    b.put("/settings", {"mac_gpu_slots": 2})
    b.put("/settings", {"mac_gpu_slots": 0})
    lease(b, s, gpu=True, private=True)
    b.check()
    for x in ls + [g1, g2]:
        b.delete(f"/leases/{x['lease_id']}")


@scenario
def leases_claims(b):
    s = ses(b)
    w = b.spawn()
    mk = lambda l, p, claim=True, **kw: (lambda j: (j, b.post("/leases", dict({"session_id": s, "job_id": j, "backend": "mac", "cpu_cores": 4, "ram_gb": 1, "waiter_pid": p, "claim_required": claim}, **kw))["lease_id"]))(  # noqa
        job(b, s, l, managed_command=True))
    j, l = mk("claims", w)
    claim = lambda l, j, p, **kw: b.post(f"/leases/{l}/claim", dict({"session_id": s, "job_id": j, "waiter_pid": p}, **kw))  # noqa
    claim(l, j, 999999)
    claim(l, j, w, session_id="s_x")
    claim(l, j, None)
    b.post(f"/leases/{l}/claim", {})
    b.post(f"/leases/{l}/claim", [])
    claim(l, j, w)
    claim(l, j, w)
    w2, w3, w4 = b.spawn(), b.spawn(), b.spawn()
    j2, l2 = mk("paused between grant and claim", w2)
    b.post(f"/jobs/{j2}/pause", {})
    claim(l2, j2, w2)
    b.post(f"/jobs/{j2}/resume")
    claim(l2, j2, w2)
    j3, l3 = mk("queued, its launcher dies", w3)
    claim(l3, j3, w3)
    b.kill(w3)
    b.tick(1)
    j4, l4 = mk("granted, its launcher dies before the claim", w4, cpu_cores=1)
    b.kill(w4)
    claim(l4, j4, w4)
    b.tick(1)
    claim(l4, j4, w4)
    b.kill(w)
    b.tick(2)                               # claimed: stays
    j5, l5 = mk("dead from the start", 999999, cpu_cores=0)
    j6, l6 = mk("without a claim", b.spawn(), claim=False, cpu_cores=0)
    claim(l6, j6, 5)
    j7, l7 = mk("odd pid", "77", cpu_cores=0)
    j8, l8 = mk("odd pid", True, cpu_cores=0)
    b.post(f"/jobs/{j}/cancel")
    claim(l, j, w)
    w9, w10 = b.spawn(), b.spawn()
    j9, l9 = mk("paused, then its launcher dies", w9, cpu_cores=9)
    b.post(f"/jobs/{j9}/pause", {})
    b.kill(w9)
    b.tick(1)
    b.check()


@scenario
def leases_cloud_quota(b):
    s, p = ses(b), ses(b, "private", private=True)
    cap = lambda **kw: b.post("/capacity", dict({"session_id": s, "backend": "kaggle"}, **kw))  # noqa
    lease(b, s, backend="kaggle", gpu=True)
    cap(gpu="T4 x2", gpu_count=2, vram_total_gb=30, vram_used_gb=2, weekly_quota_left_h=2, weekly_quota_total_h=30, runtime_left_min=100)
    lease(b, s, backend="kaggle", gpu=True, est_minutes=60)
    x = lease(b, s, backend="kaggle", gpu=True, est_minutes=90)
    cap(gpu_count=5, weekly_quota_left_h="25")
    b.tick(1)
    cap(gpu_count=0)
    lease(b, s, backend="kaggle", gpu=True)
    cap(gpu_count="3")
    b.tick(1)
    cap(gpu_count="x", weekly_quota_left_h=0.5)
    b.post("/capacity", {"session_id": p, "backend": "kaggle", "gpu_count": 1, "weekly_quota_left_h": 0.1})
    b.check()
    lease(b, s, backend="colab", gpu=True)
    lease(b, s, backend="colab")
    b.post("/capacity", {"backend": "colab", "gpu_count": 1, "private": True, "vram_total_gb": 10, "vram_used_gb": 9.5})
    lease(b, s, backend="colab", gpu=True)
    b.put("/settings", {"backends": {"colab": False}})
    lease(b, s, backend="colab")
    b.delete(f"/leases/{x['lease_id']}")
    for body in ({}, {"backend": "mac"}, {"backend": "kaggle", "gpu": {"a": 1}, "gpu_count": [1], "vram_total_gb": "x"}, {"backend": "kaggle", "vram_total_gb": 0, "vram_used_gb": 5},
                 {"backend": "colab", "vram_total_gb": "10", "vram_used_gb": "9.9", "session_id": s}, [], {"backend": ["kaggle"]}):
        b.post("/capacity", body)
    b.post(f"/sessions/{s}/heartbeat", {"capacity": [{"backend": "colab", "gpu": "A100"}, 5, {"backend": "x"}, {"backend": "kaggle", "vram_total_gb": 5, "vram_used_gb": 5}]})
    b.post(f"/sessions/{s}/heartbeat", {"capacity": {"backend": "colab", "gpu": "L4"}})
    b.post(f"/sessions/{s}/heartbeat", {"capacity": "x"})
    b.check()


@scenario
def leases_are_reaped(b):
    a, c, d = ses(b, "goes quiet"), ses(b, "ends"), ses(b, "stays")
    p, j = own(b, a, "alive")
    lease(b, a, j)
    lease(b, a)
    k = job(b, a, "reported")
    lease(b, a, k, private=True)
    m = job(b, c, "of the ended", pid=b.spawn())
    lease(b, c, m)
    lease(b, c)
    lease(b, d)
    b.delete(f"/sessions/{c}")
    b.clock(200)
    beat(b, d)
    b.tick(5)
    b.post(f"/jobs/{k}/progress", {"step": 1})
    lease(b, a)                             # a stale session asks again
    b.tick(5)
    b.clock(125)
    beat(b, d)
    b.tick(5)
    b.kill(p)
    b.tick(6)
    state(b, m, "finished")
    b.check()
    b.post(f"/sessions/{a}/heartbeat", {})


@scenario
def leases_ram_promise(b):
    s = ses(b)
    b.sample(ram_available_gb=20.0, tick=1)
    a = lease(b, s, ram_gb=6)               # promised until it is released
    p, j = own(b, s, "measured", "sleep 300 & sleep 301")
    lease(b, s, j, ram_gb=5)
    lease(b, s, ram_gb=3)
    b.tick(1)
    b.sample(ram_available_gb=23.9, tick=1)
    b.clock(6, tick=1)
    lease(b, s, ram_gb=0.5)
    b.delete(f"/leases/{a['lease_id']}")
    b.put("/settings", {"ram_headroom_gb": 12.5})
    b.tick(1)
    lease(b, s, ram_gb=2.25)
    b.put("/settings", {"ram_headroom_gb": 0})
    b.check()


# ============================================================================================== the swap/RAM guard
@scenario
def guard_ram_with_hand_run_jobs(b):
    s, q = ses(b), ses(b, "low", priority=3)
    a, c, d = job(b, s, "older"), job(b, q, "newer"), job(b, q, "reported")
    b.post(f"/jobs/{d}/progress", {"step": 1})
    b.sample(ram_available_gb=9.5, tick=1)          # watch
    b.sample(ram_available_gb=6.0, tick=1)          # one bad sample is not enough
    b.tick(1)                                       # trips, asks one
    b.post(f"/sessions/{q}/heartbeat", {})
    lease(b, s)
    b.clock(46)
    beat(b, s, q)
    b.tick(1, one_by_one=True)
    b.tick(2, one_by_one=True)
    state(b, d, "paused", exited=True)
    b.clock(46)
    beat(b, s, q)
    b.tick(3, one_by_one=True)
    b.sample(ram_available_gb=8.5, tick=2)          # not bad any more, not roomy either
    b.sample(ram_available_gb=30.0)
    b.tick(4, one_by_one=True)
    b.post(f"/sessions/{q}/heartbeat", {})
    b.check()
    b.post(f"/jobs/{c}/resume")
    b.post(f"/jobs/{a}/cancel")


@scenario
def guard_swap_growth(b):
    s = ses(b)
    b.sample(swap_used_mb=5000.0, tick=1)
    b.tick(3, one_by_one=True)
    b.sample(swap_used_mb=5100.0)
    b.tick(3, one_by_one=True)
    lease(b, s)
    j = job(b, s, "by hand")
    b.sample(swap_used_mb=5300.5)
    b.tick(3, one_by_one=True)
    b.clock(50, tick=1)
    b.tick(3, one_by_one=True)
    state(b, j, "paused")
    b.tick(2, one_by_one=True)
    b.sample(swap_used_mb=100.0, tick=2)
    b.sample(swap_used_mb=150.0, tick=2)
    b.put("/settings", {"swap_growth_mb": 10})
    b.tick(3, one_by_one=True)
    b.check()


@scenario
def guard_strict_and_pressure(b):
    s = ses(b)
    j = job(b, s, "x")
    b.put("/settings", {"guard_mode": "strict"})
    b.sample(swap_used_mb=10.0)
    b.tick(3, one_by_one=True)
    b.sample(swap_used_mb=0.0)
    b.tick(2, one_by_one=True)
    b.put("/settings", {"guard_mode": "growth"})
    b.sample(pressure="warn")
    b.tick(2, one_by_one=True)
    b.sample(pressure="critical")
    b.tick(3, one_by_one=True)
    b.sample(pressure="normal")
    b.tick(4, one_by_one=True)
    b.get(f"/jobs/{j}/control")
    b.check()


@scenario
def guard_force_stops_own_process(b):
    """asked -> SIGTERM after 45 s -> SIGKILL after 60 s more -> relaunch by Resume."""
    s = ses(b)
    p, j = own(b, s, "deaf", DEAF, group=False, resume_cmd="true")
    lease(b, s, j, ram_gb=10)
    q, k = own(b, s, "obeys", group=False, resume_cmd="true")
    h, m = b.spawn(), None
    m = job(b, ses(b, "important", priority=1), "by hand", pid=h)
    b.sample(ram_available_gb=3.0)
    b.tick(3, one_by_one=True)
    b.clock(20, tick=1)
    b.expect(q, "runs")
    b.clock(26, tick=1)                             # the newest one first: SIGTERM
    b.expect(q, "gone")
    b.tick(4, one_by_one=True)
    b.clock(46)
    b.tick(2, one_by_one=True)
    b.expect(p, "runs")
    b.clock(50, tick=1)
    b.clock(11, tick=1)
    b.expect(p, "gone")
    b.tick(4, one_by_one=True)
    b.clock(46)
    b.tick(3, one_by_one=True)
    b.expect(h, "runs")
    b.check()
    b.sample(ram_available_gb=40.0)
    b.tick(4, one_by_one=True)
    b.post(f"/jobs/{m}/resume")
    b.check()


@scenario
def guard_force_stops_a_launched_group(b):
    s = ses(b, cwd=b.dir)
    b.tick(1)                                       # (so that the tick of the SIGKILL is not one that also looks for exits)
    j = job(b, s, "relaunched", resume_cmd="trap '' TERM; sleep 312 & exec sleep 313", cwd=b.dir)
    state(b, j, "needs_relaunch")
    b.post(f"/jobs/{j}/resume")
    b.tick(1)
    b.sample(ram_available_gb=3.0)
    b.tick(2)
    b.clock(46, tick=1)
    b.clock(61, tick=1)
    b.tick(3, one_by_one=True)
    b.clock(11, tick=3)
    b.sample(ram_available_gb=40.0)
    b.tick(4, one_by_one=True)
    b.check()


@scenario
def guard_recovers_in_time(b):
    s = ses(b)
    p, j = own(b, s, "mlp", group=False)
    q, k = own(b, s, "user paused", group=False)
    b.post(f"/jobs/{k}/pause", {})
    state(b, k, "paused", pid=q, self_pid=True)
    b.sample(ram_available_gb=3.0)
    b.tick(3, one_by_one=True)
    b.sample(ram_available_gb=40.0)
    b.tick(4, one_by_one=True)                      # withdrawn: nothing is signalled
    b.clock(200, tick=1)
    b.expect(p, "runs")
    b.expect(q, "runs")
    b.sample(ram_available_gb=3.0)
    b.tick(2)
    b.post(f"/jobs/{j}/resume")                     # kept until the trip is over
    b.post(f"/jobs/{k}/resume")
    b.sample(ram_available_gb=40.0)
    b.tick(4, one_by_one=True)
    b.check()


@scenario
def guard_and_a_resume_during_the_trip(b):
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "saves and exits", group=False, resume_cmd="sleep 314", cwd=b.dir)
    lease(b, s, j, ram_gb=1)
    b.sample(ram_available_gb=3.0)
    b.tick(2)
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{j}/resume")
    b.tick(1)
    state(b, j, "paused", exited=True, reason="guard", pid=p, self_pid=True)
    b.kill(p)
    b.tick(3, one_by_one=True)
    b.post(f"/jobs/{j}/resume")
    b.tick(1)
    b.sample(ram_available_gb=40.0)
    b.tick(4, one_by_one=True)
    b.check()
    b.post(f"/jobs/{j}/cancel")


@scenario
def guard_and_frozen_jobs(b):
    s = ses(b)
    p, j = own(b, s, "frozen, cannot be started again")
    q, k = own(b, s, "frozen, can be", resume_cmd="true")
    for x in (j, k):
        b.post(f"/jobs/{x}/pause", {})
    b.expect(p, "stopped")
    b.expect(q, "stopped")
    b.sample(ram_available_gb=3.0)
    b.tick(2)
    b.clock(46, tick=1)
    b.expect(q, "gone")
    b.tick(3, one_by_one=True)
    b.expect(p, "stopped")
    b.check()


@scenario
def guard_and_a_session_that_went_quiet(b):
    s = ses(b)
    j = job(b, s, "no pid")
    b.post(f"/jobs/{j}/progress", {"step": 1})
    n = job(b, None, "no session")
    b.clock(200, tick=5)
    b.sample(ram_available_gb=3.0)
    b.tick(3, one_by_one=True)
    b.clock(46)
    b.tick(3, one_by_one=True)
    b.clock(601)
    b.tick(3, one_by_one=True)
    b.check()
    b.post(f"/jobs/{j}/pause", {})
    b.sample(ram_available_gb=40.0)
    b.tick(4)
    b.post(f"/jobs/{n}/cancel")
    b.check()


@scenario
def guard_new_process_attaches(b):
    s = ses(b)
    p, j = own(b, s, "restarts itself", group=False)
    b.sample(ram_available_gb=3.0)
    b.tick(2)
    b.clock(30, tick=1)
    q = b.spawn()
    b.post(f"/jobs/{j}/progress", {"step": 1, "pid": q, "self_pid": True})
    b.tick(1)
    b.clock(30, tick=1)
    b.expect(q, "runs")
    b.clock(16, tick=1)
    b.expect(q, "gone")
    b.expect(p, "runs")
    b.tick(3)
    b.nap(500)


# ============================================================================================== fans, CPU and GPU limits
@scenario
def fan_limit_up_and_back(b):
    s, o = ses(b), ses(b, "low", priority=3)
    p, j = own(b, s, "grouped")
    q, k = own(b, o, "mlp", "sleep 300 & sleep 301", group=False)
    h = job(b, o, "by hand")
    b.fan(1300, 1310)
    b.put("/settings", {"fan_limit": "balanced"})
    b.fan(4000, 3000, tick=1)
    b.clock(7)
    b.fan(4100, tick=1)                     # over: straight to level 3
    b.get(f"/jobs/{k}/control")
    lease(b, s)
    for _ in range(2):
        b.clock(12)
        b.fan(4200, tick=1)
    for _ in range(3):                      # still over at level 5: one job after the other is paused
        b.clock(28)
        b.fan(4200, tick=1)
        b.clock(28)
        b.fan(4200, tick=1)
        b.clock(6)
        b.fan(4200, tick=1)
    b.post(f"/sessions/{o}/heartbeat", {})
    b.check()
    b.fan(3400, tick=1)                     # at the limit
    b.clock(29)
    b.fan(3400, tick=1)
    b.clock(29)
    b.fan(3400, tick=1)
    b.clock(5)
    b.fan(3400, tick=1)
    for _ in range(14):                     # quiet: one level down every 30 s, then the jobs come back
        b.clock(25)
        beat(b, s, o)
        b.fan(1500, tick=1)
    b.check()
    b.expect(p, "runs")
    b.expect(q, "runs")
    b.post(f"/jobs/{h}/cancel")


@scenario
def fan_limit_switched_off(b):
    s = ses(b)
    p, j = own(b, s, "a")
    q, k = own(b, s, "b", group=False)
    b.put("/settings", {"fan_limit": "quiet"})
    b.fan(5000, tick=1)
    b.clock(7)
    b.fan(5000, tick=1)
    b.put("/settings", {"fan_limit": "custom", "fan_max_rpm": 4000})
    b.tick(1)
    b.post(f"/jobs/{j}/pause", {})          # frozen while it is being slowed
    b.expect(p, "stopped")
    b.tick(1)
    b.post(f"/jobs/{k}/cancel")
    b.put("/settings", {"fan_limit": "full"})
    b.tick(2)
    b.expect(q, "runs")
    b.expect(p, "stopped")
    b.post(f"/jobs/{j}/resume")
    b.expect(p, "runs")
    b.check()


@scenario
def fan_readings(b):
    s = ses(b)
    p, j = own(b, s, "a", group=False)
    b.put("/settings", {"fan_limit": "balanced"})
    b.tick(1)
    b.fan(5000, tick=1)
    b.clock(7)
    b.fan(5000, tick=1)
    b.fan(ok=False, known=2, tick=1)        # a sensor that cannot be read is not a quiet fan
    b.clock(31, tick=1)
    b.clock(1801, tick=1)                   # suspended
    b.expect(p, "runs")
    b.fan(5000, tick=1)
    b.clock(7)
    b.fan(5000, tick=1)
    b.fan(0, thermal="serious", tick=1)
    for f in (None, 5, [], {}, {"fans": 5}, {"fans": []}, {"fans": [], "fans_known": 0}, {"fans": [5]}, {"fans": [{"rpm": "x"}]}, {"fans": [{"rpm": -5}]}, {"fans": [{"rpm": "2000.5", "min": "1200.4", "max": 0}]},
              {"fans": [{"rpm": 2500.5, "min": 1500, "max": 6000}, {"rpm": 3500.5}], "thermal": "odd"}, {"fans": [{"rpm": 1}] * 30, "ok": None, "fans_known": "2"}):
        b.test(fan=f, tick=1)
    b.put("/settings", {"fan_limit": "custom", "fan_max_rpm": 1700})        # below what the fans can do
    b.put("/settings", {"fan_limit": "custom", "fan_max_rpm": 1900})
    b.fan(1850, min=1500, tick=1)
    b.fan(1650, min=1500, tick=1)
    b.nap(100)
    b.check()


@scenario
def fan_pause_of_a_hand_run_job(b):
    s = ses(b)
    j = job(b, s, "reported")
    b.post(f"/jobs/{j}/progress", {"step": 3})
    k = job(b, s, "never reported", private=True)
    b.put("/settings", {"fan_limit": "quiet"})
    for w in (0, 7, 12, 12, 30, 31, 30, 31, 30, 31):
        b.clock(w)
        b.fan(5000, tick=1)
    b.post(f"/sessions/{s}/heartbeat", {})
    state(b, j, "paused", reason="heat")
    b.check()
    b.post(f"/jobs/{k}/pause", {})          # the user takes it over
    b.put("/settings", {"fan_limit": "full"})
    b.tick(1)
    b.post(f"/sessions/{s}/heartbeat", {})
    b.check()


@scenario
def cpu_cap(b):
    s = ses(b)
    p, j = own(b, s, "grouped")
    q, k = own(b, s, "mlp", group=False)
    b.sample(cpu_pct=60.0, tick=1)
    b.put("/settings", {"cpu_cap_pct": 40})
    b.tick(3, one_by_one=True)
    b.get(f"/jobs/{j}")
    b.sample(cpu_pct=36.0)                  # near the cap
    b.tick(2, one_by_one=True)
    for _ in range(5):
        b.clock(6, tick=1)
    b.sample(cpu_pct=95.0, tick=1)
    b.post(f"/jobs/{k}/pause", {})
    b.tick(1)
    b.put("/settings", {"cpu_cap_pct": 0})
    b.tick(2)
    b.expect(p, "runs")
    b.expect(q, "runs")
    b.sample(cpu_pct=None, tick=1)
    b.put("/settings", {"cpu_cap_pct": 95})
    b.tick(1)
    b.check()


@scenario
def gpu_cap(b):
    s = ses(b)
    p, j = own(b, s, "trains")
    q, k = own(b, s, "cpu only")
    b.put("/settings", {"gpu_cap_pct": 50})
    b.sample(gpu_pct=90)
    b.tick(1)
    lease(b, s, j, gpu=True, ram_gb=1)
    lease(b, s, k, ram_gb=1)
    b.tick(2, one_by_one=True)
    b.clock(4, tick=1)
    b.clock(4, tick=1)
    b.get(f"/jobs/{j}")
    b.expect(q, "runs")
    b.sample(gpu_pct=None, tick=1)
    b.sample(gpu_pct=100, tick=1)
    b.clock(4, tick=1)
    b.sample(gpu_pct=5)
    for _ in range(4):
        b.clock(5, tick=1)
    b.sample(gpu_pct=101, tick=1)
    b.sample(gpu_pct=True, tick=1)
    b.sample(gpu_pct=99.5, tick=1)
    b.put("/settings", {"gpu_cap_pct": 20, "cpu_cap_pct": 10})
    b.sample(cpu_pct=80, tick=2)
    b.post(f"/jobs/{j}/cancel")
    b.tick(1)
    b.put("/settings", {"gpu_cap_pct": 0, "cpu_cap_pct": 0})
    b.tick(1)
    b.expect(p, "runs")
    b.check()


# ============================================================================================== sleep and wake
@scenario
def sleep_and_wake(b):
    s, ps = ses(b), ses(b, "p", private=True)
    j = job(b, s, "by hand")
    b.post(f"/jobs/{j}/progress", {"step": 1})
    k = job(b, s, "never reported")
    u = job(b, s, "paused by the user")
    b.post(f"/jobs/{u}/pause", {})
    p, g = own(b, s, "grouped, never reported")
    x = job(b, ps, "private")
    c = job(b, s, "cloud", backend="colab", needs_mac=True)
    state(b, g, "paused")                   # (else /system/sleep waits 20 s for it)
    state(b, g, "running")
    state(b, g, "paused", exited=True)
    b.post("/system/sleep")
    b.post("/system/sleep", {})
    b.tick(6)
    b.check()
    b.post("/system/wake")
    b.post("/system/wake")
    b.post(f"/jobs/{j}/progress", {"step": 2})
    b.put("/settings", {"pause_cloud_on_sleep": True})
    b.post("/system/sleep")
    state(b, c, "paused", reason="sleep")
    b.clock(61, tick=1)                     # no wake notification for a minute: awake all the same
    b.clock(200, tick=5)
    b.check()


@scenario
def sleep_waits_for_checkpoints(b):
    s = ses(b)
    p, j = own(b, s, "saves", group=False)
    q, k = own(b, s, "grouped")
    b.post(f"/jobs/{j}/progress", {"step": 1, "pid": p, "self_pid": True})
    r = b.later("POST", "/system/sleep")
    import time
    time.sleep(0.6)
    b.get(f"/jobs/{j}/control", state=False)
    state(b, j, "paused", reason="sleep", pid=p, self_pid=True)
    state(b, k, "paused", reason="sleep")
    r.join()
    b.post("/system/wake")
    b.expect(p, "runs")
    b.expect(q, "runs")
    b.check()


@scenario
def clock_gaps(b):
    s = ses(b)
    j = job(b, s, "x")
    lease(b, s, j)
    b.nap(15)
    b.nap(21)
    b.nap(3600)
    b.tick(5)
    b.clock(100, tick=5)                    # wake grace: nothing is released yet
    b.clock(100, tick=5)
    b.post(f"/jobs/{j}/pause", {"reason": "sleep"})
    b.nap(500)
    b.clock(130, tick=5)
    b.check()


# ============================================================================================== archive and history
@scenario
def archive_windows(b):
    live, gone = ses(b, "live"), ses(b, "gone")
    J = [job(b, gone, "registered only"), job(b, gone, "command", pid=999999), job(b, gone, "trains", total_steps=10), job(b, live, "live: registered only"),
         job(b, live, "live: command", pid=999999), job(b, live, "live: trains", checkpoint_dir="/tmp/c"), job(b, None, "of nobody"), job(b, gone, "private", private=True)]
    w = job(b, gone, "alive", pid=b.spawn())
    c = job(b, gone, "cloud", backend="colab")
    c2 = job(b, gone, "cloud released", backend="kaggle")
    state(b, c2, "paused", released=True)
    held = job(b, gone, "leased")
    lease(b, gone, held)
    b.post("/jobs/cleanup", {})
    b.delete(f"/sessions/{gone}")
    for s_ in (200, 800, 3000, 20000, 63000, 180000):
        b.clock(s_)
        b.post(f"/sessions/{live}/heartbeat", {"keepalive": True})
        b.post("/jobs/cleanup", {})
        if s_ == 3000:
            b.post("/jobs/cleanup", {"apply": True})
            b.check()
    b.tick(3)
    b.post("/jobs/cleanup", {"apply": True})
    b.check()
    for v in ({"apply": "true"}, {"apply": 1}, {"apply": None}, {"dry_run": False}, [], None):
        b.post("/jobs/cleanup", v)
    for x in J[:3]:
        b.post(f"/jobs/{x}/restore")
    b.post(f"/jobs/{J[0]}/restore", {})
    b.post("/jobs/j_nope/restore")
    b.clock(90000)
    b.post("/jobs/cleanup", {})
    b.clock(7 * 86400)
    b.post("/jobs/cleanup", {})
    b.get(f"/jobs/{w}")
    b.get(f"/jobs/{c}")


@scenario
def archive_sweep_and_revival(b):
    s = ses(b)
    J = [job(b, s, "j%d" % i, total_steps=5) for i in range(5)]
    b.post(f"/jobs/{J[1]}/pause", {"reason": "guard"})
    state(b, J[2], "needs_relaunch")
    b.post(f"/jobs/{J[2]}/resume")          # a relaunch command waits in the outbox
    b.post(f"/jobs/{J[3]}/progress", {"step": 3, "vram_pct": 99})
    b.clock(300, tick=5)
    b.clock(90000)
    b.slow()
    b.tick(5)                               # reap: the automatic sweep
    b.check()
    for a in ("pause", "resume", "stop", "stop-after-save", "cancel", "state", "control", "details"):
        b.req("GET" if a in ("control", "details") else "POST", f"/jobs/{J[0]}/{a}", {} if a not in ("control", "details") else None)
    b.post("/pause-all")
    b.post("/resume-all")
    b.post(f"/sessions/{s}/heartbeat", {})
    b.post(f"/jobs/{J[0]}/progress", {"step": 4})
    b.post(f"/jobs/{J[1]}/restore")
    state(b, J[3], "running")
    lease(b, s, J[2])
    lease(b, s, J[4], ram_gb=-1)
    lease(b, s, J[4])
    b.check()
    b.post(f"/jobs/{J[1]}/resume")


@scenario(MLP_NO_AUTO_ARCHIVE="1")
def archive_switched_off(b):
    s = ses(b)
    job(b, s, "x")
    b.delete(f"/sessions/{s}")
    b.clock(90000)
    b.tick(5)
    b.check()
    b.post("/jobs/cleanup", {})
    b.post("/jobs/cleanup", {"apply": True})


@scenario
def history_pages(b):
    s = ses(b, "Résumé session")
    t = tab(b, s, "Tab title")
    for i in range(33):
        j = job(b, s, ["Alpha run", "beta RUN", "Γάμμα", "100% _done_"][i % 4] + " %02d" % i, **({"tab_id": t} if i % 3 == 0 else {}))
        b.post(f"/jobs/{j}/state", {"state": "finished", "end_reason": ("done", "failed", "cancelled", "stopped")[i % 4]}, state=False)
    r = b.get("/job-history")
    n = 0
    while r["next"] and n < 9:
        r = b.get(f"/job-history?limit=7&cursor={r['next']}" if n else f"/job-history?limit=7&cursor={r['next']}")
        n += 1
    for q in ("?q=alpha", "?q=RUN&limit=3", "?q=%CE%93%CE%AC%CE%BC", "?q=%CE%B3%CE%AC%CE%BC", "?q=100%25", "?q=_done_", "?q=resume", "?q=R%C3%A9sum", "?q=tab%20TITLE", "?q=%20%20", "?q=mac", "?outcome=done", "?outcome=refused",
              "?outcome=odd", "?kind=archived", "?kind=archived&outcome=done", "?kind=zz", f"?tab_id={t}", f"?tab_id={t}&outcome=failed&q=run", "?tab_id=none", "?limit=0", "?limit=101", "?limit=100", "?limit=x", "?cursor=x",
              "?cursor=nan:j", "?cursor=5:", "?cursor=5:j_x", "?cursor=99999999999:zz", "?q=" + "x" * 201, "?q=" + "x" * 200, "?cursor=1e400:x"):
        b.get("/job-history" + q)
    r = b.get("/jobs?limit=5&state=finished")
    last = r[4]["ended_at"]
    for q in ("?state=finished", f"?before={last}&limit=3", "?state=zz", "?state=", "?limit=0", "?limit=201", "?limit=200", "?limit=x", "?before=x", "?before=0", "?before=nan", "?before=inf", "?before=1e12", "?state=running&limit=5", "?limit="):
        b.get("/jobs" + q)
    b.get("/state?compact=1")
    b.get("/state?compact=true")
    b.get("/state?compact=no")
    b.get("/state?compact=2")
    b.clock(8 * 86400)
    b.check()


@scenario
def job_details_pages(b):
    s = ses(b)
    j = job(b, s, "detailed", resume_cmd="python x.py --token=abcdef123 /" "Users/me/x " + "y" * 5000, cwd="/tmp", checkpoint_dir="/tmp/ck")
    k = job(b, s, "detailed")
    for i in range(30):
        b.post("/events", {"msg": "event %d" % i, "job_id": j if i % 5 else k, "session_id": s}, state=False)
    for name in ("a", "b", "loss", "d", "e"):
        b.post("/metrics", [{"job_id": x, "run": "same", "name": name, "step": i, "value": i * n} for i in range(3) for n, x in ((1, j), (10, k))], state=False)
    r = b.get(f"/jobs/{j}/details")
    b.get(f"/jobs/{j}/details?before={r['next']}")
    for q in ("?limit=1", "?limit=100", "?limit=0", "?limit=101", "?before=0", "?before=1", "?before=-3", "?before=9223372036854775807", "?before=x", "?limit=2&before=20"):
        b.get(f"/jobs/{j}/details{q}")
    b.get("/jobs/j_nope/details")
    b.get("/jobs/j_nope")
    b.get("/jobs/j_nope/control")
    b.get(f"/jobs/{k}/details")


# ============================================================================================== settings
@scenario
def settings_all(b):
    ints = ("fan_max_rpm", "max_cpu_cores", "max_mac_jobs", "mac_gpu_slots", "cpu_cap_pct", "gpu_cap_pct")
    nums = ("ram_headroom_gb", "swap_growth_mb", "keep_warm_minutes", "stall_steps", "wake_grace_s", "max_ram_gb")
    for k in ints + nums:
        for v in (0, 1, 9, 10, 95, 96, 2000, 7001, -1, 1.5, "20", "x", None, True, [], {}, "30.0", "nan"):
            b.put("/settings", {k: v}, state=False)
        b.put("/settings", {k: 20 if k != "fan_max_rpm" else 3000})
    for k in ("pause_cloud_on_sleep", "throttle_agent_children", "throttle_agent_duty", "publish_unmarked"):
        for v in (True, False, 0, 1, "false", "", None, [], [0]):
            b.put("/settings", {k: v}, state=False)
    for v in ("growth", "strict", "x", None, 5, ["growth"]):
        b.put("/settings", {"guard_mode": v})
    for v in ("quiet", "balanced", "full", "custom", "x", None, 5, ["quiet"]):
        b.put("/settings", {"fan_limit": v})
    for v in ({"mac": False}, {"mac": 1, "tpu": True}, {}, None, 5, "x", {"colab": "", "kaggle": None}):
        b.put("/settings", {"backends": v})
    for v in ("https://x.example.app", "https://x.example.app/", " https://X.y/p/ ", "http://x.y", "https://u@x.y", "https://x.y?q", "https://x y", "HTTPS://A.B", "https://", "", None, 5, ["https://a.b"], "https://a.b/c//", "ftp://x", "https://é.org/ü"):
        b.put("/settings", {"public_site_url": v})
    b.post("/publish")
    b.put("/settings", {"public_site_url": ""})
    b.post("/publish", {})
    b.check()


@scenario
def settings_all_or_nothing(b):
    s = ses(b)
    lease(b, s)
    for v in ({"ram_headroom_gb": 9, "guard_mode": "bad"}, {"max_ram_gb": 5, "publish_auto_minutes": 5}, {"publish_auto_minutes": 0}, {"unknown": 1}, {}, {"unknown": 1, "stall_steps": 100}, {"fan_limit": "custom", "fan_max_rpm": 1000},
              {"fan_limit": "custom"}, {"fan_max_rpm": 2500, "ram_headroom_gb": 10.5, "keep_warm_minutes": 3, "cpu_cap_pct": 50, "gpu_cap_pct": 60}, {"cpu_cap_pct": 0, "gpu_cap_pct": 0}):
        b.put("/settings", v)
        b.get("/settings")
    for raw in (b"[]", b"5", b"null", b"", b"x", b'"a"'):
        b.put("/settings", raw=raw)
    b.restart()
    b.get("/settings")
    b.check()


# ============================================================================================== privacy
@scenario
def privacy_of_owners(b):
    s, ps = ses(b, "public"), ses(b, "PRIV-S", private=True, task="PRIV-TASK")
    t, pt = tab(b, s, "tab"), tab(b, s, "PRIV-TAB", private=True)
    pst = tab(b, ps, "TAB-OF-PRIV")
    own_ = {"plain": {"session_id": s, "tab_id": t}, "ptab": {"session_id": s, "tab_id": pt}, "psess": {"session_id": ps}, "psesstab": {"tab_id": pst}, "nobody": {}}
    jobs = {k: b.post("/jobs", dict(o, label="job " + k))["job_id"] for k, o in own_.items() if k != "psesstab"}
    jobs["private"] = job(b, s, "PRIV-JOB", private=True)
    b.check()
    owners = list(own_.items()) + [("job " + k, {"job_id": j}) for k, j in jobs.items()] + [("gone", {"session_id": "s_gone"}), ("flagged", {"private": True})]
    for k, o in owners:
        b.post("/events", dict(o, msg="event " + k), state=False)
        b.post("/metrics", [dict(o, run="run " + k, name="loss", step=i, value=1) for i in range(11)] + [dict(o, run="run " + k, name="loss", step=12, value=77), dict(o, run="run " + k, name="loss", step=13, value="nan")], state=False)
        o2 = {a: v for a, v in o.items() if a != "job_id"}
        b.post("/versions", dict(o2, artifact="version " + k, version="1"), state=False)
        b.post("/baselines", dict(o2, metric="base " + k, value=1), state=False)
        b.post("/panels", dict(o2, panel_id="panel " + k, title="panel " + k, kind="text", spec={"text": k}), state=False)
        b.post("/decisions", dict(o2, what="decision " + k), state=False)
    b.check()
    for k, j in jobs.items():
        b.post("/leases", {"session_id": ps if k == "psess" else s if k != "nobody" else None, "job_id": j, "backend": "mac", "cpu_cores": 3, "ram_gb": 1, "private": k == "ptab"})
        b.post(f"/jobs/{j}/progress", {"step": 1, "vram_pct": 97, "metrics": {"loss": 1.5}})
        b.post(f"/jobs/{j}/pause", {})
    b.check()
    b.post("/capacity", {"session_id": ps, "backend": "colab", "gpu": "PRIV-GPU", "gpu_count": 1})
    b.post("/capacity", {"session_id": s, "backend": "kaggle", "gpu": "T4", "vram_total_gb": 10, "vram_used_gb": 9.9})
    b.delete(f"/tabs/{t}")
    b.check()
    b.post(f"/sessions/{ps}/priority", {"priority": 1})
    b.delete(f"/sessions/{ps}")
    b.check()


@scenario
def privacy_of_the_queue(b):
    s, ps = ses(b, "public"), ses(b, "hidden", private=True)
    lease(b, ps, cpu_cores=5)
    lease(b, s, cpu_cores=4)
    lease(b, ps, cpu_cores=4)
    lease(b, s, cpu_cores=4)
    lease(b, s, cpu_cores=2)
    j = job(b, s, "paused")
    lease(b, s, j, cpu_cores=1)
    b.post(f"/jobs/{j}/pause", {})
    b.post("/capacity", {"session_id": ps, "backend": "kaggle", "weekly_quota_left_h": 0.1})
    lease(b, s, backend="kaggle", gpu=True)
    lease(b, s, backend="kaggle", gpu=True)
    b.post("/capacity", {"session_id": s, "backend": "colab", "gpu_count": 0})
    lease(b, s, backend="colab", gpu=True)
    b.check()
    b.put("/settings", {"max_cpu_cores": 7})
    b.tick(1)
    b.check()
    b.sample(ram_available_gb=2.0, tick=3)
    b.check()


@scenario
def privacy_of_older_rows(b):
    """Rows as earlier versions wrote them: withheld from the public snapshot until the user includes them."""
    s, ps = ses(b), ses(b, "hidden", private=True)
    t = tab(b, s)
    j, pj = job(b, s, "public job"), job(b, ps, "hidden job")
    b.put(f"/tabs/{t}/plan", ["old plan"])
    b.put(f"/tabs/{t}/health", [{"metric": "old health", "now": 1}])
    b.put(f"/tabs/{t}/facts", [{"label": "old fact", "value": 1}])
    b.post(f"/tabs/{t}/recap", ["old recap"])
    b.post("/metrics", [{"run": "old", "name": "loss", "step": i, "value": 1, "session_id": s} for i in range(12)] + [{"run": "old", "name": "loss", "step": 20, "value": 50, "session_id": s}, {"run": "nobody", "name": "loss", "step": 20, "value": "nan"}])
    b.post("/events", {"msg": "'hidden job' is mentioned", "session_id": s})
    b.post("/events", {"msg": "'x' will be relaunched; waiting: its lease is queued (Kaggle)", "session_id": s})
    b.post("/panels", {"panel_id": "old", "kind": "text", "spec": {"text": "old panel of nobody"}})
    b.post("/baselines", {"metric": "old baseline of nobody", "value": 1})
    old = "UPDATE %s SET %s = %s - 1000"
    b.restart(sql=["DELETE FROM kv WHERE key IN ('legacy_events_before','legacy_rows_before','legacy_metrics_before','quoted_events_before','visibility_boundary')",
                   "UPDATE events SET job_id = NULL", old % ("events", "created_at", "created_at"), old % ("panels", "updated_at", "updated_at"), old % ("baselines", "created_at", "created_at"),
                   old % ("flags", "created_at", "created_at"), "UPDATE flags SET inputs_from = NULL", "UPDATE events SET inputs_from = NULL",
                   old % ("tabs", "health_checked_at", "health_checked_at"), "UPDATE tabs SET plan_at = NULL, facts_at = NULL",
                   ("INSERT INTO settings (key, value) VALUES ('publish_auto_minutes', '5')", ()), ("INSERT OR REPLACE INTO settings (key, value) VALUES ('stall_steps', '12.5')", ())])
    b.check()
    b.post("/events", {"msg": "new event", "job_id": j})
    b.put(f"/tabs/{t}/plan", ["new plan"])
    b.post("/metrics", [{"run": "old", "name": "loss", "step": 30, "value": 1, "session_id": s}])
    b.check()
    b.put("/settings", {"publish_unmarked": True})
    b.check()
    state(b, pj, "finished")


@scenario
def privacy_inline(b):
    s = ses(b)
    t = tab(b, s)
    b.put(f"/tabs/{t}/idea", {"idea": "HIDDEN-IDEA", "private": True})
    b.put(f"/tabs/{t}/plan", [{"step": "shown"}, {"step": "HIDDEN", "private": True}])
    b.put(f"/tabs/{t}/health", [{"metric": "shown", "now": "10.0.0.7"}, {"metric": "HIDDEN", "private": True}])
    c = job(b, s, "cloud", backend="colab", cwd="/tmp")
    b.get(f"/jobs/{c}")
    tok = b.get(f"/jobs/{c}")["job_token"]
    b.post("/events", {"msg": f"polling https://x.app/api/{tok} and {tok} end", "session_id": s})
    b.post("/panels", {"panel_id": "tk", "kind": "text", "title": f"{tok}", "spec": {"text": f"a {tok}"}, "session_id": s})
    import getpass
    import socket
    me, host = getpass.getuser(), socket.gethostname()
    for w in (me, me.upper(), "x%sx" % me, "%s's" % me, host, host.split(".")[0], host.lower() + "!"):
        b.post("/events", {"msg": "run by %s today" % w, "session_id": s})
    b.check()


# ============================================================================================== HTTP
ROUTES = [("POST", "/sessions"), ("POST", "/sessions/{s}/heartbeat"), ("POST", "/sessions/{s}/priority"), ("POST", "/sessions/{s}/notes"), ("POST", "/sessions/{s}/commands"), ("POST", "/capacity"), ("POST", "/tabs"),
          ("PUT", "/tabs/{t}/idea"), ("PUT", "/tabs/{t}/plan"), ("PUT", "/tabs/{t}/health"), ("PUT", "/tabs/{t}/facts"), ("POST", "/tabs/{t}/recap"), ("POST", "/decisions"), ("POST", "/jobs"), ("POST", "/jobs/cleanup"),
          ("PUT", "/jobs/{j}/explanation"), ("POST", "/jobs/{j}/pause"), ("POST", "/jobs/{j}/stop"), ("POST", "/jobs/{j}/state"), ("POST", "/jobs/{j}/progress"), ("POST", "/leases"), ("POST", "/leases/{l}/claim"),
          ("POST", "/events"), ("POST", "/metrics"), ("POST", "/versions"), ("POST", "/baselines"), ("POST", "/panels"), ("PUT", "/settings")]


def objects(b):
    s = ses(b)
    j = job(b, s)
    return {"s": s, "t": tab(b, s), "j": j, "l": lease(b, s, j)["lease_id"]}


@scenario
def http_malformed_bodies(b):
    o = objects(b)
    for m, p in ROUTES:
        p = p.format(**o)
        for raw in (b"{", b"[1,", b'{"a" 1}', b"\xff\xfe", b'{"name": "\xff"}', b'{"a":"\\ud800"}', b"\xef\xbb\xbf{}", b"{} x", b"'x'", b"NaN", b"-Infinity", DEEP.encode(), b'{"a":' + DEEP.encode() + b"}", b"[" * 64 + b"]" * 64, b"1e999",
                    b'{"a":1,"a":2}', b"\t\n", b"01", b'"\t"'):
            b.req(m, p, raw=raw, state=False)
    b.check()


@scenario
def http_wrong_types(b):
    wrong_types(b, ([], {}, 1e308, "\u0000", True, [[{}]], {"a": {"b": None}}, "😀" * 10, 9223372036854775807))


@scenario(known=BEYOND)
def http_huge_numbers(b):
    wrong_types(b, (BIG, -BIG, 9223372036854775808))


def wrong_types(b, values):
    o = objects(b)
    fields = ["name", "label", "title", "text", "msg", "session_id", "tab_id", "job_id", "step", "value", "pid", "state", "reason", "kind", "backend", "panel_id", "spec", "priority", "run", "metrics", "capacity", "holding"]
    for v in values:
        for m, p in ROUTES:
            if "/leases" in p and v is True:
                continue
            body = {f: v for f in fields}
            b.req(m, p.format(**o), body, state=False)
            b.req(m, p.format(**o), {"name": "n", "title": "t", "panel_id": "p", "msg": "m", "session_id": o["s"], "tab_id": o["t"], "state": "running", "step": 1, "value": v, "run": v, "version": v, "job_id": v, "metric": v, "what": v,
                                     "spec": {"value": v, "rows": v}, "kind": "stat"}, state=False)
    b.check()


@scenario
def http_sizes(b):
    o = objects(b)
    big = lambda n: b'{"msg": "' + b"x" * n + b'"}'  # noqa
    b.post("/events", raw=big(2 * 1024 * 1024 - 11), state=False)          # exactly 2 MB
    b.post("/events", raw=big(2 * 1024 * 1024 - 10), state=False)          # one more
    b.post("/events", raw=big(3 * 1024 * 1024), state=False)
    b.post("/events", raw=big(10), state=False)
    b.req("DELETE", f"/tabs/{o['t']}", raw=big(3 * 1024 * 1024), state=False)
    b.req("GET", "/health", raw=big(3 * 1024 * 1024), state=False)
    b.req("GET", "/health", raw=b"{}", state=False)
    b.post("/panels", {"panel_id": "wide", "kind": "table", "spec": {"columns": ["c"] * 50, "rows": [[i * j for j in range(50)] for i in range(400)]}}, state=False)
    b.post("/panels", {"panel_id": "text", "kind": "text", "spec": {"text": "é" * 30000}}, state=False)
    b.get("/health")
    b.check()


@scenario
def http_who_may_ask(b):
    for h in ({"Host": "localhost:{PORT}"}, {"Host": "LOCALHOST:{PORT}"}, {"Host": "evil.com"}, {"Host": "127.0.0.1"}, {"Host": "127.0.0.1:7777"}, {"Host": ""}, {"Host": "[::1]:{PORT}"}, {"Host": "127.0.0.1:{PORT}."},
              {"Origin": "http://127.0.0.1:{PORT}"}, {"Origin": "http://localhost:{PORT}"}, {"Origin": "https://127.0.0.1:{PORT}"}, {"Origin": "http://evil.com"}, {"Origin": "null"}, {"Origin": ""}, {"Origin": "http://localhost:5173"},
              {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
              {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"}, {"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost:{PORT}"}, {"origin": "HTTP://LOCALHOST:{PORT}"}):
        b.get("/health", headers=h)
        b.get("/settings", headers=h)
        b.post("/sessions", {"name": "x"}, headers=h)
        b.get("/nope", headers=h)


@scenario(MLP_DEV="1")
def http_dev_origin(b):
    for h in ({"Origin": "http://localhost:5173"}, {"Origin": "http://127.0.0.1:5173", "Sec-Fetch-Site": "cross-site"}, {"Origin": "http://localhost:5174"}, {"Sec-Fetch-Site": "cross-site"}):
        b.get("/settings", headers=h)
        b.post("/sessions", {"name": "x"}, headers=h)


@scenario
def http_on_the_wire(b):
    s = ses(b)
    H = b"Host: 127.0.0.1:{PORT}\r\n"
    ev = b'{"msg": "on the wire"}'
    post = lambda extra, body, v=b"1.1": b"POST /events HTTP/" + v + b"\r\n" + H + extra + b"\r\n" + body  # noqa
    n = b"Content-Length: %d\r\n" % len(ev)
    get = b"GET /health HTTP/1.1\r\n" + H + b"\r\n"
    b.wire(get)
    b.wire(get, parts=9)
    b.wire(get + get + b"GET /leases HTTP/1.1\r\n" + H + b"\r\n")           # pipelined
    b.wire(post(n, ev) + get)
    b.wire(post(n, ev), parts=12)
    b.wire(post(b"Transfer-Encoding: chunked\r\n", b"5\r\n" + ev[:5] + b"\r\n%x;x=1\r\n" % (len(ev) - 5) + ev[5:] + b"\r\n0\r\n\r\n") + get)
    b.wire(post(b"Transfer-Encoding: chunked\r\n", b"5\r\n" + ev[:5] + b"\r\n%X\r\n" % (len(ev) - 5) + ev[5:] + b"\r\n0\r\nX-Trailer: 1\r\n\r\n"), parts=15)
    b.wire(post(b"Transfer-Encoding: chunked\r\n", b"zz\r\n" + ev))
    b.wire(post(n + b"Expect: 100-continue\r\n", ev))
    b.wire(post(n, ev, b"1.0"))
    b.wire(b"GET /health HTTP/1.0\r\n" + H + b"\r\n")
    b.wire(b"GET /health HTTP/1.0\r\n" + H + b"Connection: keep-alive\r\n\r\n")
    b.wire(b"GET /health HTTP/1.1\r\n" + H + b"Connection: close\r\n\r\n")
    b.wire(b"GET /health HTTP/1.1\r\nhOsT:   127.0.0.1:{PORT}  \r\n\r\n")
    b.wire(b"GET /health HTTP/1.1\r\n\r\n")                                    # no Host
    b.wire(post(b"Content-Length: x\r\n", ev))
    b.wire(post(b"Content-Length: -1\r\n", ev))
    b.wire(b"nonsense\r\n\r\n")
    b.wire(b"GET /health\r\n\r\n")
    b.wire(b"GET http://127.0.0.1:{PORT}/health HTTP/1.1\r\n" + H + b"\r\n")
    b.wire(post(b"", b""))                                                     # neither a length nor a body
    b.post(f"/sessions/{s}/heartbeat", {})


@scenario
def http_routes_and_methods(b):
    o = objects(b)
    for p in ("/health", "/state", "/sessions", "/tabs", "/jobs", "/leases", "/events", "/metrics", "/settings", "/job-history", "/jobs/cleanup", "/pause-all", "/panels", "/panels/x", "/system/sleep", "/publish", "/publish/preview", "/decisions",
              f"/jobs/{o['j']}", f"/jobs/{o['j']}/control", f"/jobs/{o['j']}/pause", f"/tabs/{o['t']}", f"/tabs/{o['t']}/idea", f"/sessions/{o['s']}", f"/leases/{o['l']}", f"/leases/{o['l']}/claim", "/nope", "/docs", "/openapi.json", 
              "/jobs//control", "//health", "/jobs/%2e%2e/control", "/jobs/a%20b", "/jobs/%zz", "/Health"):
        for m in ("GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"):
            if (m, p) in (("GET", "/nope"),) or m == "DELETE" and p.startswith(("/panels/", "/tabs/", "/leases/", "/sessions/")) and p.count("/") == 2:
                continue
            if m == "PUT" and p in ("/settings", f"/tabs/{o['t']}/idea"):
                continue
            b.req(m, p, state=False)
    b.get("/health?x=1&y=%20&z")
    b.get("/settings", headers={"Accept": "text/html", "User-Agent": "x" * 500})
    b.check()


@scenario
def http_query_values(b):
    s = ses(b)
    for i in range(4):
        b.post("/events", {"msg": "e%d" % i, "session_id": s}, state=False)
    for q in ("?limit=2&limit=3", "?limit=+2", "?limit=2%20", "?limit=2.0", "?limit=2e0", "?limit=0x2", "?limit=1_0", "?limit=%D9%A2", "?limit=", "?limit", "?LIMIT=1", "?limit=9223372036854775807", "?limit=9223372036854775808", "?limit=-9223372036854775809",
              "?limit=2;x=1", "?limit=2&", "?&limit=2", "?limit=2#f", "?tab_id=%00", "?tab_id=%FF", "?tab_id=a+b", "?=5", "?limit=true", "?limit=007"):
        if "#" in q:
            continue
        b.get("/events" + q)
        b.get("/metrics" + q)
    for v in ("1", "0", "true", "False", "yes", "off", "ON", "t", "n", "", "2", "maybe", "%201", "None"):
        b.get("/state?compact=" + v)
    for v in ("1", "1.5", "1e3", "-1", "nan", "Infinity", "", "x", " 1"):
        b.get("/jobs?before=" + v.replace(" ", "%20"))


@scenario(known="two query values nobody sends")
def query_values_nobody_sends(b):
    j = job(b, ses(b))
    b.get("/jobs?before=1_000")
    b.get(f"/jobs/{j}/details?before=9223372036854775808")


@scenario
def streams(b):
    s = ses(b)
    j = job(b, s, "watched")
    full, small = b.stream("/stream"), b.stream("/stream?compact=1")
    full.frame()
    small.frame()
    b.post(f"/jobs/{j}/pause", {})
    full.frame(last=True)
    small.frame(last=True)
    b.tick(1)
    full.frame("sys")
    small.frame("sys")
    b.post("/events", {"msg": "é \u2028 \"quoted\"", "session_id": s})
    full.frame(last=True)
    full.close()
    b.post("/panels", {"panel_id": "x", "kind": "text", "spec": {"text": "y"}})
    small.frame(last=True)
    small.close()
    b.tick(1)
    b.get("/stream?compact=maybe")


# ============================================================================================== upkeep and restarts
@scenario
def housekeeping(b):
    s, o = ses(b), ses(b, "leaves")
    j = job(b, s, "x")
    lease(b, s, j)
    l = lease(b, s)
    b.delete(f"/leases/{l['lease_id']}")
    lease(b, s, ram_gb=100)
    b.post(f"/sessions/{o}/notes", {"text": "never read"})
    b.post(f"/jobs/{j}/progress", {"vram_pct": 99})
    state(b, j, "finished")
    b.post(f"/sessions/{s}/heartbeat", {})
    b.delete(f"/sessions/{o}")
    for d in (10, 5, 16, 65):
        b.clock(d * 86400)
        b.slow()
        b.post(f"/sessions/{s}/heartbeat", {})
        b.check()
    b.tick(30)
    b.slow(2)


@scenario
def restart_with_work_in_progress(b):
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "grouped", resume_cmd="true")
    q, k = own(b, s, "mlp", group=False)
    r, f = own(b, s, "frozen")
    h = b.spawn()
    m = job(b, s, "by hand", pid=h)
    c = job(b, s, "cloud", backend="kaggle", resume_cmd="user/nb")
    state(b, c, "paused", released=True)
    b.post(f"/jobs/{c}/resume")
    for x in (j, k, m):
        lease(b, s, x)
    lease(b, s)
    b.post(f"/jobs/{f}/pause", {})
    b.expect(r, "stopped")
    b.post("/system/sleep") if False else None
    b.restart()                             # what was frozen runs again: nothing is left stopped
    b.expect(r, "runs")
    b.check()
    b.tick(6)
    b.post(f"/jobs/{j}/pause", {})          # its group is adopted again
    b.expect(p, "stopped")
    b.post(f"/jobs/{j}/resume")
    b.post(f"/jobs/{k}/stop", {})
    b.expect(q, "gone")
    b.tick(2)
    b.post(f"/jobs/{m}/stop", {})
    b.post(f"/jobs/{f}/resume")
    b.expect(h, "runs")
    b.check()


@scenario
def restart_after_a_crash(b):
    s = ses(b, cwd=b.dir)
    p, j = own(b, s, "frozen when it crashed", "sleep 300 & sleep 301")
    q, k = own(b, s, "slowed when it crashed", group=False)
    x = job(b, s, "relaunched", resume_cmd="sleep 315", cwd=b.dir)
    state(b, x, "needs_relaunch")
    b.post(f"/jobs/{x}/resume")
    b.post(f"/jobs/{j}/pause", {})
    b.expect(p, "stopped")
    b.put("/settings", {"fan_limit": "quiet"})
    b.fan(5000, tick=1)
    b.clock(7)
    b.fan(5000, tick=1)
    b.restart(crash=True)                   # the watchdog continues what was stopped
    b.expect(p, "runs")
    b.expect(q, "runs")
    b.tick(3)
    b.post(f"/jobs/{x}/stop", {})
    b.tick(2)
    b.check()


@scenario
def restart_with_older_rows(b):
    """Rows no current client writes: leases of nobody, jobs without the newer columns, odd values."""
    s = ses(b)
    j, k = job(b, s, "old mac"), job(b, s, "old kaggle", backend="kaggle", resume_cmd="user/nb")
    l = lease(b, s, j, ram_gb=3)["lease_id"]
    l2 = lease(b, s)["lease_id"]
    l3 = lease(b, s, ram_gb=2)["lease_id"]
    b.post(f"/jobs/{j}/progress", {"step": 5})
    b.restart(sql=[("UPDATE leases SET session_id=NULL WHERE id=?", (l2,)), ("UPDATE leases SET session_id='s_gone' WHERE id=?", (l3,)), ("UPDATE jobs SET resources=NULL, stop_gen=NULL, launch_gen=NULL, relaunches=NULL WHERE id=?", (j,)),
                   ("UPDATE jobs SET state='resuming', desired='running', released=1, exited=1, launch_gen=NULL, dispatched_gen=NULL WHERE id=?", (k,)),
                   ("UPDATE jobs SET desired=NULL, step=NULL, private=NULL WHERE id=?", (j,)), "UPDATE sessions SET priority=NULL, private=NULL",
                   "INSERT INTO tabs (id, title, plan, health, facts, idea) VALUES ('t_old', 'old tab', '[5, {\"step\": {\"token\": 1}}]', 'not json', '{\"a\": 1}', '\"text\"')",
                   "INSERT INTO panels (panel_id, title, kind, spec) VALUES ('old', '{\"a\": 1}', 'line', '[1]')", "INSERT INTO baselines (data) VALUES (NULL)", "INSERT INTO baselines (data, created_at) VALUES ('{\"value\": [1]}', 5)",
                   "INSERT INTO metrics (run, name, step, value) VALUES ('nulls', 'loss', NULL, NULL)", "INSERT INTO metrics (run, name, step, value) VALUES (NULL, NULL, 1, 2)",
                   "INSERT INTO capacity (backend, data) VALUES ('kaggle', NULL)", "INSERT INTO kv (key, value) VALUES ('last_wake_at', '12.5')"])
    b.check()
    b.tick(6)
    b.post(f"/jobs/{j}/pause", {})
    b.post(f"/jobs/{j}/resume")
    b.delete(f"/leases/{l}")
    b.tick(1)
    b.check()


@scenario
def loops_running_by_themselves(b):
    """Two rounds of the real 2 s loop with real samples: nothing but the sample itself may differ."""
    import time
    s = ses(b)
    p, j = own(b, s, "x", group=False)
    lease(b, s, j)
    b.test(auto=True)
    time.sleep(4.5)
    b.kill(p)
    time.sleep(6.5)
    b.test(auto=False, sample=b.cur, tick=1)
    b.get(f"/jobs/{j}")


@scenario
def long_day(b):
    """An ordinary day, one thing after the other."""
    s, o = ses(b, "train", cwd=b.dir), ses(b, "eval", priority=1)
    t = tab(b, s, "Can we beat the baseline?")
    p, j = own(b, s, "train v1", group=False, tab_id=t, total_steps=1000, resume_cmd="sleep 316", cwd=b.dir, checkpoint_dir="/tmp/ck")
    lease(b, s, j, cpu_cores=4, ram_gb=8, gpu=True)
    for i in range(1, 6):
        b.clock(60)
        beat(b, s, o)
        b.post(f"/jobs/{j}/progress", {"step": i * 50, "compute_s": i * 60, "pid": p, "self_pid": True, "epoch": i / 10, "metrics": {"loss": 1.0 / i, "acc": i / 10}})
        b.tick(3)
    k = job(b, o, "eval", tab_id=t)
    lease(b, o, k, gpu=True)
    b.post(f"/jobs/{j}/pause", {})
    state(b, j, "paused", exited=True, pid=p, self_pid=True)
    b.kill(p)
    b.tick(3)
    b.post(f"/jobs/{k}/progress", {"step": 1})
    b.post(f"/jobs/{j}/resume")
    b.tick(1)
    state(b, k, "finished", end_reason="done")
    b.tick(1)
    b.post(f"/jobs/{j}/progress", {"step": 250, "resumed_from_step": 250})
    b.post(f"/tabs/{t}/recap", ["trained", "evaluated"])
    b.post("/system/sleep") if False else None
    b.clock(130, tick=5)
    b.check()
    b.post(f"/jobs/{j}/cancel")
    b.tick(3)
    b.delete(f"/sessions/{s}")
