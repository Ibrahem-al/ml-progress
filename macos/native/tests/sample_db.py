"""Writes a made-up state.db with a bit of everything, for the checks that compare both servers on a filled database.

    <venv python> sample_db.py <new file>

The records are made by the Python coordinator's own code, on a clock that starts 20 days ago."""
import math
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time

sys.dont_write_bytecode = True
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))


def fill(path):
    from coordinator import core as cm
    from coordinator.db import DB
    cm.LOG.disabled = True
    end, rnd = time.time(), random.Random(7)
    clock = [end - 20 * 86400]
    cm.now = lambda: clock[0]
    db = DB(path)
    c = cm.Core(db)

    def later(s):
        clock[0] = min(end - 30, clock[0] + s)

    names = ["Speech model", "Image encoder", "Data cleaning", "Dashboard tests", "Vidéo – rendu", "Private notes"]
    sessions, tabs, jobs = [], [], []
    for i, name in enumerate(names):
        hidden = name.startswith("Private")
        s = c.register_session({"name": name, "task": "Work on: " + name.lower(), "priority": 1 + i % 3, "cwd": "/tmp", "private": hidden})["session_id"]
        t = c.create_tab({"session_id": s, "title": name + " results", "private": hidden})["tab_id"]
        sessions.append(s)
        tabs.append(t)
        later(600)
        c.set_idea(t, {"idea": "A smaller model with more data", "why": "It is limited by the data", "success": "accuracy > 0.9"})
        c.set_plan(t, [{"step": "prepare", "state": "done"}, {"step": "train", "state": "doing", "note": "two runs"}, "compare"])
        c.set_health(t, [{"metric": "loss", "now": 0.4, "expected": "< 0.5", "verdict": "normal", "why": "still falling"}])
        c.set_facts(t, [{"label": "parameters", "value": "12 M"}, {"label": "data", "value": "é 3 GB"}])
        for k in range(4):
            c.add_recap(t, {"msg": "Recap %d of %s" % (k, name)})
        c.add_decision({"tab_id": t, "session_id": s, "what": "use a cosine schedule", "why": "steadier"})
        c.add_baseline({"tab_id": t, "session_id": s, "metric": "accuracy", "value": 0.8 + i / 100, "title": "Baseline %d" % i, "year": 2020 + i})
        c.add_version({"artifact": "model-%d" % i, "version": "v%d" % (i + 1), "kind": "model", "session_id": s, "tab_id": t, "metric": "acc 0.8", "change": "more data"})
        c.upsert_panel({"panel_id": "table-%d" % i, "tab_id": t, "title": "Table", "kind": "table", "spec": {"columns": ["run", "accuracy"], "rows": [["a", 0.8], ["b", 0.9]]}})
        c.upsert_panel({"panel_id": "line-%d" % i, "tab_id": t, "title": "Line", "kind": "line", "spec": {"series": [{"name": "a", "points": [[1, 2], [2, 3]]}]}})
        c.add_note(s, "How is it going?")
    c.set_capacity({"backend": "colab", "session_id": sessions[0], "gpu": "T4", "remaining_h": 5})

    def job(n, steps, points):
        i = n % len(names)
        backend = ("mac", "colab", "mac", "kaggle")[n % 4]
        label = "%s run %d" % (("voice", "encoder", "clean A", "test", "rendu é", "notes")[i], n)
        j = c.create_job({"session_id": sessions[i], "tab_id": tabs[i], "backend": backend, "label": label, "total_steps": steps,
                          "explanation": "Finds out whether setting %d is better than the last one." % n, "private": i == 5,
                          "resume_cmd": "python3 train.py --setting %d %s" % (n, "--more " * (n % 40)), "cwd": "/tmp"})["job_id"]
        jobs.append(j)
        c.request_lease({"session_id": sessions[i], "job_id": j, "backend": backend, "cpu_cores": 1, "ram_gb": 0.5, "est_minutes": 10})
        for k in range(0, points, 250):
            later(60)
            rows = []
            for step in range(k + 1, min(points, k + 250) + 1):
                rows += [{"run": label, "name": "loss", "step": step, "value": 3 * math.exp(-step / 200) + rnd.random() / 10},
                         {"run": label, "name": "accuracy", "step": step, "value": 1 - math.exp(-step / 300) - rnd.random() / 20}]
            c.add_metrics({"job_id": j, "session_id": sessions[i], "tab_id": tabs[i], "metrics": rows})
            c.progress(j, {"step": min(steps, k + 250), "last_checkpoint_at": clock[0]})
        return j

    for n in range(70):
        j = job(n, 1000, 250 if n % 5 else 500)
        for k in range(n % 7):
            c.add_event({"session_id": sessions[n % 6], "job_id": j, "msg": "Note %d about run %d" % (k, n), "level": ("info", "warn", "error")[k % 3]})
        later(1800)
        c.report_state(j, {"state": "finished", "exited": True, "end_reason": ("done", "failed", "stopped")[n % 3]})
        later(3600)
    for j in jobs[:25]:
        db.x("UPDATE jobs SET state='needs_relaunch', archived_at=?, archive_reason='Its process and its session are gone.' WHERE id=?", (clock[0], j))
    long_run = job(100, 9000, 6000)
    others = [job(n, 500, 20) for n in range(101, 108)]
    c.report_state(others[0], {"state": "paused", "exited": True, "released": True})
    c.report_state(others[1], {"state": "needs_relaunch", "exited": True})
    c.report_state(others[2], {"state": "finished", "exited": True, "end_reason": "done"})
    c.request_pause(others[3])
    for x in ("nan", "stalled"):
        db.insert("flags", {"session_id": sessions[0], "job_id": long_run, "tab_id": tabs[0], "rule": x, "key": "k-" + x, "msg": "Look at " + x, "created_at": clock[0]})
    db.insert("quarantine", {"job_id": others[0], "kind": "metrics", "item": "{}", "error": "not a number", "created_at": clock[0]})
    for i in range(3):
        c.end_session(sessions[i + 1]) if i else None
    db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.conn.close()


def main(path):
    path = os.path.abspath(path)
    if os.path.exists(path):
        sys.exit("%s exists" % path)
    home = tempfile.mkdtemp(prefix="mlp_sample_")
    for k in [k for k in os.environ if k.startswith("MLP_")]:
        del os.environ[k]
    os.environ.update(MLP_HOME=home, MLP_DB=os.path.join(home, "state.db"), MLP_PORT="7805")
    sys.path.insert(0, REPO)
    try:
        fill(os.path.join(home, "state.db"))
        db = sqlite3.connect(os.path.join(home, "state.db"))
        db.execute("PRAGMA journal_mode=DELETE")        # (one file, which can be opened read-only)
        db.close()
        shutil.move(os.path.join(home, "state.db"), path)
    finally:
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1])
