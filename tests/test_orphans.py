"""Orphan cleanup and the reversible archive (coordinator/lifecycle.py, Core.archive_orphans / restore_archived).

    venv/bin/python tests/test_orphans.py            # everything
    venv/bin/python tests/test_orphans.py restore    # only tests whose name contains "restore"

Self-contained and isolated: every Core runs in-process on its own temp DB (MLP_HOME / MLP_DB in a temp dir,
MLP_PORT never 7777). Nothing here talks to the live coordinator, starts a server, or signals anything but the
`sleep` processes it starts itself.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import warnings

warnings.filterwarnings("ignore")

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="mlp-orphans-")
LIVE = os.path.realpath(os.path.expanduser("~/.ml-progress"))
assert not os.path.realpath(TMP).startswith(LIVE + os.sep), "temp dir must not be inside the live home"
for k in ("MLP_ALLOW_KEYCHAIN", "MLP_ALLOW_KAGGLE", "MLP_DEV", "MLP_NO_AUTO_ARCHIVE"):
    os.environ.pop(k, None)
os.environ.update(MLP_HOME=os.path.join(TMP, "home"), MLP_DB=os.path.join(TMP, "app.db"), MLP_PORT="7799",
                  MLP_NO_SLEEPWATCH="1")
sys.path.insert(0, INSTALL)
from coordinator import lifecycle  # noqa: E402
from coordinator.core import Core, ApiError  # noqa: E402
from coordinator.db import DB  # noqa: E402

DAY = 86400.0
_n = [0]
_kids = []


def mk(settled=True):
    """A fresh Core on its own temp DB; settled: it has been up and awake long enough for the sweep."""
    _n[0] += 1
    path = os.path.join(TMP, "c%d.db" % _n[0])
    assert os.path.realpath(path).startswith(os.path.realpath(TMP))
    c = Core(DB(path))
    if settled:
        c.started_at = c.last_wake_at = time.time() - 3600
    return c


def session(c, status="ended", hb_ago=3 * DAY, ended_ago=3 * DAY):
    sid = c.register_session({"name": "agent", "task": "t"})["session_id"]
    t = time.time()
    c.db.update("sessions", "id", sid, {"status": status, "last_heartbeat": t - hb_ago,
                                        "ended_at": t - ended_ago if status == "ended" else None})
    return sid


def job(c, sid, backend="mac", age=3 * DAY, **f):
    jid = c.create_job({"session_id": sid, "backend": backend, "label": "j-%s" % backend,
                        "resume_cmd": "python train.py", "checkpoint_dir": "/tmp/ck"})["job_id"]
    t = time.time() - age
    row = {"created_at": t, "updated_at": t, "last_progress_at": t, "running_since": t}
    row.update(f)
    c.db.update("jobs", "id", jid, row)
    return jid


def orphan(c, backend="mac", age=3 * DAY, **f):
    """The common case on the live board: a Mac job taken to be gone, its session ended days ago."""
    sid = session(c)
    base = {"state": "needs_relaunch", "desired": "running", "exited": 1, "presumed_gone": 1}
    base.update(f)
    return sid, job(c, sid, backend, age, **base)


def spawn(new_group=False):
    p = subprocess.Popen(["sleep", "60"], start_new_session=new_group)
    _kids.append(p)
    time.sleep(0.05)
    return p


def dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def kept(c, jid):
    r = c.archive_orphans(dry_run=True)
    assert jid not in r["job_ids"], r
    return r


def archived(c, jid):
    r = c.archive_orphans()
    assert jid in r["job_ids"], r
    return r


# ============================================================================ schema
def test_schema_columns_and_indexes_are_additive_and_idempotent():
    c = mk()
    cols = {r["name"] for r in c.db.q("PRAGMA table_info(jobs)")}
    assert {"archived_at", "archive_reason", "restored_at"} <= cols, cols
    idx = {r["name"] for r in c.db.q("PRAGMA index_list(jobs)")}
    assert {"jobs_archived", "jobs_state_archived"} <= idx, idx
    DB(c.db.path)       # opening again applies nothing twice and does not fail


# ============================================================================ archive: the basic case
def test_orphan_is_archived_with_its_row_and_history_untouched():
    c = mk()
    sid, jid = orphan(c, reason="user", desired="paused", state="paused")
    c.flag("silent", "%s|silent" % jid, "x went silent", session_id=sid, job_id=jid, cooldown=0)
    before = c.job(jid)
    n_events = c.db.one("SELECT COUNT(*) AS n FROM events")["n"]
    dry = c.archive_orphans(dry_run=True)
    assert dry["dry_run"] and dry["count"] == 1 and dry["job_ids"] == [jid] and not c.job(jid)["archived_at"], dry
    assert c.db.one("SELECT COUNT(*) AS n FROM events")["n"] == n_events, "a dry run writes nothing"
    r = c.archive_orphans()
    assert r["count"] == 1 and r["job_ids"] == [jid] and r["jobs"][0]["reason"].startswith("orphaned"), r
    after = c.job(jid)
    assert after["archived_at"] and "session ended" in after["archive_reason"], after
    for k in ("state", "desired", "reason", "resume_cmd", "checkpoint_dir", "step", "label", "updated_at", "exited"):
        assert after[k] == before[k], (k, before[k], after[k])
    assert jid not in [j["id"] for j in c.active_jobs()]
    assert jid in [j["id"] for j in c.active_jobs(include_archived=True)]
    assert not c.db.q("SELECT id FROM flags WHERE job_id=? AND resolved_at IS NULL", (jid,)), "its flags are resolved"
    assert c.db.q("SELECT id FROM flags WHERE job_id=?", (jid,)), "...not deleted"
    assert c.db.q("SELECT id FROM events WHERE job_id=?", (jid,)), "its history stays"
    ev = c.db.q("SELECT msg FROM events WHERE msg LIKE 'Archived %'")
    assert len(ev) == 1 and "restored" in ev[0]["msg"], ev
    assert c.archive_orphans()["count"] == 0, "nothing twice"


def test_many_orphans_one_summary_event():
    c = mk()
    ids = [orphan(c)[1] for _ in range(30)]
    r = c.archive_orphans()
    assert sorted(r["job_ids"]) == sorted(ids), r
    assert len(c.db.q("SELECT id FROM events WHERE msg LIKE 'Archived %'")) == 1


def test_private_jobs_counted_in_a_private_line_only():
    c = mk()
    orphan(c)
    sid = session(c)
    c.db.update("sessions", "id", sid, {"private": 1})
    job(c, sid, state="needs_relaunch", desired="running", exited=1, presumed_gone=1)
    c.archive_orphans()
    pub = c.db.q("SELECT msg FROM events WHERE msg LIKE 'Archived %' AND private=0")
    prv = c.db.q("SELECT msg FROM events WHERE msg LIKE 'Archived %' AND private=1")
    assert len(pub) == 1 and "Archived 1 " in pub[0]["msg"] and len(prv) == 1 and "Archived 2 " in prv[0]["msg"], (pub, prv)


# ============================================================================ when the sweep may run
def test_sweep_blocked_until_settled_and_while_guard_or_heat_act():
    c = mk(settled=False)
    _, jid = orphan(c)
    r = c.archive_orphans()
    assert r["blocked"] and r["count"] == 0 and not c.job(jid)["archived_at"], r
    c.started_at = time.time() - 3600
    c.last_wake_at = time.time() - 60                   # just woke up: sessions have not had time to come back
    assert c.archive_orphans()["blocked"]
    c.last_wake_at = time.time() - 3600
    c.mac_awake = False
    assert "asleep" in c.archive_orphans()["blocked"]
    c.mac_awake = True
    c.guard["status"] = "tripped"
    assert "guard" in c.archive_orphans()["blocked"]
    c.guard["status"] = "ok"
    c.heat["status"] = "over"
    assert "fans" in c.archive_orphans()["blocked"]
    c.heat["status"] = "ok"
    assert c.archive_orphans()["job_ids"] == [jid]


def test_reap_runs_the_sweep_throttled_and_can_be_switched_off():
    c = mk()
    _, a = orphan(c)
    c.auto_archive = False
    c.reap()
    assert not c.job(a)["archived_at"]
    c.auto_archive = True
    os.environ["MLP_NO_AUTO_ARCHIVE"] = "1"
    try:
        c.reap()
        assert not c.job(a)["archived_at"], "kill switch"
    finally:
        os.environ.pop("MLP_NO_AUTO_ARCHIVE")
    c.reap()
    assert c.job(a)["archived_at"], "reap runs the sweep"
    _, b = orphan(c)
    c.reap()
    assert not c.job(b)["archived_at"], "at most every ARCHIVE_EVERY_S"
    c._archive_at = time.time() - lifecycle.ARCHIVE_EVERY_S - 1
    c.reap()
    assert c.job(b)["archived_at"]


# ============================================================================ owners and idle time
def test_recent_activity_keeps_a_job():
    c = mk()
    sid, jid = orphan(c, age=0.5 * DAY)
    assert kept(c, jid)["kept"].get("recent_activity") == 1
    # the owner's last sign counts too: a session that ended an hour ago gives its job a day from then
    c.db.update("jobs", "id", jid, {k: time.time() - 5 * DAY for k in ("created_at", "updated_at", "last_progress_at",
                                                                      "running_since")})
    c.db.update("sessions", "id", sid, {"ended_at": time.time() - 3600})
    kept(c, jid)
    c.db.update("sessions", "id", sid, {"ended_at": time.time() - 2 * DAY})
    archived(c, jid)


def test_session_less_and_missing_session_jobs():
    c = mk()
    a = job(c, None, state="needs_relaunch", desired="running", exited=1, presumed_gone=1)
    sid = session(c)
    b = job(c, sid, state="paused", desired="paused", reason="user", exited=1)
    c.db.x("DELETE FROM sessions WHERE id=?", (sid,))
    r = c.archive_orphans()
    assert set(r["job_ids"]) == {a, b}, r
    assert "no session" in c.job(a)["archive_reason"] and "no longer exists" in c.job(b)["archive_reason"]


def test_stale_owner_counts_as_gone_only_after_a_day_without_heartbeats():
    c = mk()
    sid = session(c, status="stale", hb_ago=2 * 3600)
    jid = job(c, sid, age=2 * DAY, state="needs_relaunch", desired="running", exited=1, presumed_gone=1)
    kept(c, jid)            # a stale owner seen 2 h ago gets the live-owner threshold (3 days)
    c.db.update("sessions", "id", sid, {"last_heartbeat": time.time() - 2 * DAY})
    archived(c, jid)


def test_abandoned_jobs_of_a_session_that_is_still_connected():
    """A keepalive bridge keeps the session 'active' long after its agent left: old jobs, also ones that were
    registered and never reported (an unreported start, still 'running'), go after 3 days; newer ones stay."""
    c = mk()
    sid = session(c, status="active", hb_ago=5)
    started = job(c, sid, age=4 * DAY)                                      # running, no pid, never reported
    pausing = job(c, sid, age=4 * DAY, state="pausing", desired="paused", reason="user")
    newer = job(c, sid, age=2 * DAY, state="paused", desired="paused", reason="user")
    fresh = job(c, sid, age=10 * DAY, last_progress_at=time.time() - 3600)  # old, but it reported an hour ago
    r = c.archive_orphans()
    assert set(r["job_ids"]) == {started, pausing}, r
    assert "never reported" in c.job(started)["archive_reason"] and "still connected" in c.job(started)["archive_reason"]
    assert c.job(started)["state"] == "running" and c.job(pausing)["state"] == "pausing"
    assert not c.job(newer)["archived_at"] and not c.job(fresh)["archived_at"]


# ============================================================================ evidence that something runs
def test_live_verified_pid_keeps_the_job_dead_pid_does_not():
    c = mk()
    p = spawn()
    _, jid = orphan(c, pid=p.pid, pid_started=__import__("psutil").Process(p.pid).create_time(), presumed_gone=0)
    assert kept(c, jid)["kept"].get("process_alive") == 1
    p.kill()
    p.wait()
    archived(c, jid)
    assert "pid %d) is gone" % p.pid in c.job(jid)["archive_reason"]


def test_unverifiable_pid_keeps_the_job():
    c = mk()
    p = spawn()
    _, jid = orphan(c, pid=p.pid, pid_started=None, presumed_gone=0)     # a pid without a creation time
    assert kept(c, jid)["kept"].get("process_unverifiable") == 1
    _, other = orphan(c, pid=dead_pid(), pid_started=None, presumed_gone=0)
    archived(c, other)      # (no process with that pid at all: gone)
    orig = lifecycle._C().proc_state
    lifecycle._C().proc_state = lambda pid, st: "unknown"                 # the process table cannot be read
    try:
        _, third = orphan(c, pid=12345, pid_started=1.0)
        assert kept(c, third)["kept"].get("process_unverifiable") == 2      # (with the first one)
    finally:
        lifecycle._C().proc_state = orig


def test_process_groups_keep_the_job():
    c = mk()
    p = spawn(new_group=True)
    _, a = orphan(c)
    c.groups[a] = {"pgid": p.pid, "started": None, "child": None, "adopted": True}
    assert kept(c, a)["kept"].get("process_group_running") == 1
    _, b = orphan(c, launch_pgid=p.pid, launch_started=1.0)              # on record only (not adopted)
    kept(c, b)
    p.kill()
    p.wait()
    r = c.archive_orphans()
    assert {a, b} <= set(r["job_ids"]), r


def test_lingering_process_keeps_the_job():
    c = mk()
    p = spawn()
    _, jid = orphan(c, pid=p.pid, pid_started=__import__("psutil").Process(p.pid).create_time(),
                    linger_since=time.time() - 5 * DAY)
    assert kept(c, jid)["kept"].get("lingering") == 1


def test_what_the_coordinator_holds_keeps_the_job():
    c = mk()
    ids = [orphan(c)[1] for _ in range(4)]
    c._frozen[ids[0]] = {"kind": "group", "pid": 1, "started": 1, "extra": [], "at": time.time()}
    c._throttled[ids[1]] = {}
    c._stops[ids[2]] = {"gen": 1, "asked_at": time.time(), "stage": "asked", "at": None}
    c._target = ids[3]
    r = c.archive_orphans()
    assert not set(ids) & set(r["job_ids"]) and r["kept"].get("coordinator_holds_it") == 4, r


def test_leases_and_waiters_keep_the_job():
    c = mk()
    sid, a = orphan(c)
    for st in ("granted", "queued"):
        c.db.insert("leases", {"id": "l_" + st, "session_id": sid, "job_id": a, "backend": "mac", "status": st,
                               "created_at": time.time()})
        assert kept(c, a)["kept"].get("holds_lease") == 1
        c.db.update("leases", "id", "l_" + st, {"status": "released"})
    _, b = orphan(c, relaunch_wait=1, state="resuming")
    _, d = orphan(c, resume_owed=1)
    _, e = orphan(c, "kaggle", released=1, launch_gen=2, dispatched_gen=1)
    _, f = orphan(c, "kaggle", released=1)
    c.pending_kaggle.add(f)
    _, g = orphan(c, state="resuming")
    _, h = orphan(c, fresh_pending=1, exited=0, state="paused", desired="paused")
    r = c.archive_orphans()
    assert r["job_ids"] == [a], r
    k = r["kept"]
    assert k.get("relaunch_in_progress") == 2 and k.get("resume_owed") == 1 and k.get("kaggle_push_pending") == 2 \
        and k.get("held_runtime_present") == 1, k


def test_a_stale_relaunch_lease_on_record_is_not_a_waiter():
    """Seen on the live board: relaunch_lease stays on the row after its relaunch, pointing at a lease that was
    released when the job stopped. That is not a relaunch in flight."""
    c = mk()
    sid, jid = orphan(c, relaunch_lease="l_old")
    c.db.insert("leases", {"id": "l_old", "session_id": sid, "job_id": jid, "backend": "mac", "status": "released",
                           "created_at": time.time() - 5 * DAY, "released_at": time.time() - 5 * DAY})
    archived(c, jid)


# ============================================================================ cloud
def test_cloud_needs_real_evidence_and_relay_drains():
    c = mk()
    # paused with its runtime kept warm: nothing says it is gone
    _, warm = orphan(c, "colab", state="paused", desired="paused", reason="user", exited=0, presumed_gone=0)
    # it said itself that its runtime was released, and nobody listens to the relay for it any more
    _, released = orphan(c, "colab", state="paused", desired="paused", reason="user", released=1, presumed_gone=0)
    # taken to be gone, still waiting for a relaunch (listened to at the relay): needs two drains since its last report
    _, silent = orphan(c, "kaggle", released=1)
    r = c.archive_orphans()
    assert r["job_ids"] == [released], r
    assert r["kept"].get("cloud_runtime_not_known_gone") == 1 and r["kept"].get("awaiting_relay_drains") == 1, r
    c.drain_pass(True, [silent])
    kept(c, silent)                                      # one drain is not enough
    c.drain_pass(True, [silent])
    archived(c, silent)
    assert "went silent" in c.job(silent)["archive_reason"]
    c.drain_pass(False)
    assert not c._drained_since(c.job(warm))


def test_listen_jobs_lists_recently_archived_cloud_jobs():
    c = mk()
    _, a = orphan(c, "colab", state="paused", desired="paused", reason="user", released=1, presumed_gone=0)
    _, m = orphan(c)
    c.archive_orphans()
    assert [j["id"] for j in c.archived_listen_jobs()] == [a]
    c.db.update("jobs", "id", a, {"archived_at": time.time() - lifecycle.ARCHIVE_LISTEN_S - 60})
    assert c.archived_listen_jobs() == []


# ============================================================================ excluded from everything that acts
def test_archived_jobs_are_left_out_of_actions_wake_and_flags():
    c = mk()
    sid, a = orphan(c, state="paused", desired="paused", reason="sleep")
    _, b = orphan(c, state="paused", desired="paused", reason="heat")
    _, d = orphan(c, state="paused", desired="paused", reason="user", resume_owed=0)
    c.archive_orphans()
    rows = {j: dict(c.job(j)) for j in (a, b, d)}
    c.on_wake("test")                                   # would resume a sleep-paused job
    assert c.pause_all()["jobs"] == 0 and c.resume_all()["jobs"] == 0
    c.pause_session(sid)
    c.resume_session(sid)
    assert c._heat_paused() == []
    c.check_jobs()                                      # (check_silent too)
    c.periodic_checks()
    c.relaunch_tick()
    for j, row in rows.items():
        now_ = c.job(j)
        for k in ("state", "desired", "reason", "archived_at", "exited"):
            assert now_[k] == row[k], (j, k, row[k], now_[k])
    assert not c.db.q("SELECT id FROM flags WHERE job_id IN (?,?,?) AND resolved_at IS NULL", (a, b, d))
    assert not c.db.q("SELECT id FROM leases WHERE job_id IN (?,?,?)", (a, b, d))
    for fn in (c.request_pause, c.request_resume, c.request_stop, c.cancel, c.stop_after_epoch):
        try:
            fn(a)
            raise AssertionError("%s on an archived job" % fn.__name__)
        except ApiError as e:
            assert e.status == 409 and "restore" in e.msg, e.msg


def test_pending_relaunch_command_is_never_delivered():
    c = mk()
    sid = session(c, status="active", hb_ago=0)
    jid = job(c, sid, "colab", age=5 * DAY, state="paused", desired="paused", reason="user", exited=1, released=1)
    c.request_resume(jid)                               # colab: its session is asked to relaunch it
    assert c.db.q("SELECT id FROM outbox WHERE kind='command' AND delivered_at IS NULL AND session_id=?", (sid,))
    old = time.time() - 5 * DAY
    c.db.update("jobs", "id", jid, {"updated_at": old, "last_progress_at": old})
    kept(c, jid)                                        # waiting for a relaunch: listened to at the relay...
    c.drain_pass(True, [jid])
    c.drain_pass(True, [jid])
    archived(c, jid)                                    # ...until two drains found nothing
    hb = c.heartbeat(sid, {})
    assert not [x for x in hb["commands"] if x.get("job_id") == jid], hb["commands"]
    c.restore_archived(jid)
    hb = c.heartbeat(sid, {})
    assert not [x for x in hb["commands"] if x.get("job_id") == jid], "a restore starts nothing: %s" % hb["commands"]
    assert c.job(jid)["state"] == "needs_relaunch"


# ============================================================================ restore
def test_restore_puts_it_back_held_and_starts_nothing():
    c = mk()
    _, user = orphan(c, state="paused", desired="paused", reason="user")
    _, sleep = orphan(c, state="paused", desired="paused", reason="sleep")
    _, nr = orphan(c)
    c.archive_orphans()
    for jid in (user, sleep, nr):
        before = c.job(jid)
        r = c.restore_archived(jid)
        assert r["ok"] and r["restored"] and not r["archived"] and r["grace_until"] > time.time(), r
        assert "job_token" not in r["job"] and "token_hash" not in r["job"], r["job"].keys()
        after = c.job(jid)
        assert not after["archived_at"] and not after["archive_reason"] and after["restored_at"], after
        assert after["state"] == before["state"] and not after["relaunch_wait"], after
    assert c.job(user)["reason"] == "user" and c.job(user)["desired"] == "paused"
    assert c.job(sleep)["reason"] == "user" and c.job(sleep)["desired"] == "paused", "a sleep pause comes back held"
    assert c.job(nr)["desired"] == "running" and c.job(nr)["state"] == "needs_relaunch"
    c.on_wake("test")
    c.relaunch_tick()
    c.schedule()
    assert c.job(sleep)["state"] == "paused", "the next wake does not resume it"
    assert not c.db.q("SELECT id FROM leases"), "nothing was admitted"
    c.last_wake_at = time.time() - 3600                 # (the wake above starts the settle time again)
    ev = c.db.q("SELECT msg FROM events WHERE msg LIKE '%restored from the archive%'")
    assert len(ev) == 3 and all("Nothing was started" in e["msg"] for e in ev), ev
    # the grace period: not archived again right away
    r = c.archive_orphans()
    assert r["count"] == 0 and r["kept"].get("restored_recently") == 3, r
    c.db.x("UPDATE jobs SET restored_at=?", (time.time() - lifecycle.RESTORE_GRACE_S - 1,))
    assert c.archive_orphans()["count"] == 3
    # an explicit Resume after a restore is accepted (here: the usual "confirm the old run has stopped" first step
    # for a job that was only taken to be gone and has no session; a second Resume would launch it)
    c.restore_archived(user)
    c.request_resume(user)
    assert c.job(user)["relaunch_confirm"] and c.job(user)["state"] == "paused", c.job(user)


def test_restore_of_a_job_that_is_not_archived():
    c = mk()
    _, jid = orphan(c)
    r = c.restore_archived(jid)
    assert r["ok"] and not r["restored"] and not r["archived"], r
    try:
        c.restore_archived("j_nope")
        raise AssertionError("unknown job")
    except ApiError as e:
        assert e.status == 404


# ============================================================================ late reports
def test_a_late_report_brings_the_job_back():
    c = mk()
    _, a = orphan(c, state="paused", desired="paused", reason="user")
    _, b = orphan(c)
    _, d = orphan(c, "colab", state="paused", desired="paused", reason="user", released=1, presumed_gone=0)
    c.archive_orphans()
    c.progress(a, {"step": 5})
    assert not c.job(a)["archived_at"] and c.job(a)["desired"] == "paused", "back, and still held by the user"
    c.report_state(b, {"state": "running"})
    assert not c.job(b)["archived_at"] and c.job(b)["state"] == "running"
    c.apply_relay_item(d, {"kind": "progress", "step": 9})
    assert not c.job(d)["archived_at"]
    assert c.job(d)["desired"] == "paused" and c.job(d)["state"] == "pausing"
    assert not c.job(d)["exited"] and not c.job(d)["released"]
    assert len(c.db.q("SELECT id FROM events WHERE msg LIKE '%back from the archive%'")) == 3


def test_late_progress_distinguishes_a_worker_from_a_final_report():
    c = mk()
    _, a = orphan(c, presumed_gone=0)
    _, b = orphan(c, presumed_gone=0)
    c.archive_orphans()
    assert c.job(a)["archived_at"] and c.job(b)["archived_at"]
    c.progress(a, {"step": 12})
    c.progress(b, {"step": 12, "exited": True})
    assert c.job(a)["state"] == "running" and not c.job(a)["exited"]
    assert c.job(b)["exited"] and c.job(b)["state"] == "needs_relaunch"


def test_a_lease_request_from_its_session_brings_it_back():
    c = mk()
    sid = session(c, status="active", hb_ago=0)
    jid = job(c, sid, age=5 * DAY, state="paused", desired="paused", reason="user", exited=1)
    archived(c, jid)
    c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    assert not c.job(jid)["archived_at"]


def test_a_job_that_changes_while_it_is_judged_is_not_archived():
    c = mk()
    _, jid = orphan(c)
    orig = lifecycle.candidates

    def racing(core, t, limit=lifecycle.ARCHIVE_MAX_PER_SWEEP):
        out = orig(core, t, limit)
        core.db.update("jobs", "id", jid, {"last_progress_at": time.time()})    # a report lands meanwhile
        return out
    lifecycle.candidates = racing
    try:
        r = c.archive_orphans()
    finally:
        lifecycle.candidates = orig
    assert r["count"] == 0 and not c.job(jid)["archived_at"], r


def test_disconnected_plain_commands_and_pending_launches_have_shorter_windows():
    c = mk()
    stale = session(c, status="stale", hb_ago=1800)
    active = session(c, status="active", hb_ago=5)
    missing = job(c, stale, age=1600, checkpoint_dir=None)
    early = job(c, stale, age=240, checkpoint_dir=None)
    attached = job(c, active, age=2000, checkpoint_dir=None)
    forgotten = job(c, active, age=3700, checkpoint_dir=None)
    saved = job(c, stale, age=8000, checkpoint_dir=None, last_checkpoint_at=time.time()-5000)
    verified = job(c, None, age=3700, checkpoint_dir=None, reported=1, pid=dead_pid())
    still_running = job(c, None, age=3700, checkpoint_dir=None, reported=1, pid=os.getpid())
    unknown = job(c, stale, age=1800, checkpoint_dir=None, reported=1)
    assert set(c.archive_orphans()["job_ids"]) == {missing, forgotten, verified}
    for jid in (early, attached, saved, still_running, unknown):
        assert not c.job(jid)["archived_at"]


def test_dry_run_leaves_dead_group_bookkeeping_alone():
    c = mk()
    pid = dead_pid()
    _, jid = orphan(c, launch_pgid=pid, launch_started=1.0)
    c.groups[jid] = {"pgid": pid, "started": 1.0, "child": None, "adopted": True}
    before = c.job(jid)
    assert c.archive_orphans(dry_run=True)["count"] == 1
    assert c.job(jid) == before and jid in c.groups


def test_restore_never_claims_an_abandoned_registration_is_running():
    c = mk()
    a = job(c, None, age=5 * DAY)
    b = job(c, None, age=5 * DAY, state="pausing", desired="paused", reason="user")
    assert c.archive_orphans()["count"] == 2
    c.restore_archived(a)
    c.restore_archived(b)
    c.check_jobs()
    c.relaunch_tick()
    assert not c.db.q("SELECT id FROM leases")
    assert c.job(a)["state"] == "needs_relaunch" and c.job(a)["presumed_gone"]
    assert c.job(b)["state"] == "paused" and c.job(b)["desired"] == "paused" and c.job(b)["exited"]
    c.request_resume(a)
    assert c.job(a)["relaunch_confirm"], c.job(a)


def test_stale_empty_sessions_retire_but_inboxes_and_work_survive():
    c = mk()
    old, unread, busy = [session(c, "stale", hb_ago=2 * DAY) for _ in range(3)]
    c.add_note(unread, "Remember to check the baseline")
    job(c, busy)
    c.housekeeping(force=True)
    assert c.session(old)["status"] == "ended"
    assert c.session(unread)["status"] == c.session(busy)["status"] == "stale"
    c.heartbeat(old, {"keepalive": True})
    assert c.session(old)["status"] == "active" and not c.session(old)["ended_at"]


def test_wrapper_can_correct_only_its_own_inferred_process_exit():
    c = mk()
    for mode in ("same", "other", "explicit", "held", "older"):
        pid = dead_pid()
        jid = job(c, None, age=10, checkpoint_dir=None, pid=pid, reported=1, managed_command=1)
        if mode == "explicit":
            c.report_state(jid, {"state": "needs_relaunch", "exited": True})
        c.check_jobs()
        assert c.job(jid)["state"] == "needs_relaunch"
        if mode == "held":
            c.request_pause(jid)
        if mode == "older":
            c.db.update("jobs", "id", jid, {"updated_at": time.time()-90})
        c.report_state(jid, {"state": "finished", "wrapper": True, "exited": True, "end_reason": "done",
                             "child_pid": pid + (mode == "other")})
        assert (c.job(jid)["state"] == "finished") == (mode == "same"), (mode, c.job(jid)["state"])


def test_plain_wrappers_do_not_generate_checkpoint_alerts_until_reporting_steps():
    c = mk()
    a = job(c, None, age=3000, checkpoint_dir=None, managed_command=1, reported=1, pid=os.getpid())
    b = job(c, None, age=3000, checkpoint_dir=None, managed_command=1, reported=1, pid=os.getpid(), step=1)
    c.periodic_checks()
    flags = c.db.q("SELECT job_id FROM flags WHERE rule='checkpoint' AND resolved_at IS NULL")
    assert [f["job_id"] for f in flags] == [b], (flags, a, b)


def test_only_active_training_gets_a_checkpoint_deadline():
    c = mk()
    sid = session(c, "active", hb_ago=1)
    plain = job(c, sid, age=3100, checkpoint_dir=None, managed_command=0, reported=1, pid=os.getpid())
    paused = job(c, sid, age=3100, state="paused", desired="paused", step=100)
    stopped = job(c, sid, age=3100, state="needs_relaunch", exited=1, step=100)
    training = job(c, sid, age=3100, checkpoint_dir=None, reported=1, pid_self=1, pid=os.getpid())
    queued = job(c, sid, age=3100)
    for jid in (plain, paused, stopped):
        c.flag("checkpoint", jid+"|ckpt", "Stale checkpoint alert", job_id=jid, session_id=sid)
    c._admit = lambda *args: (False, "waiting", False)
    c.request_lease({"session_id": sid, "job_id": queued, "backend":"mac", "ram_gb":1, "cpu_cores":1})
    def open_checkpoints():
        return {row["job_id"] for row in c.db.q("SELECT job_id FROM flags WHERE rule='checkpoint' AND resolved_at IS NULL")}
    c.periodic_checks()
    assert open_checkpoints() == {training}
    c._admit = lambda *args: (True, "fits", False)
    c.schedule()
    c.periodic_checks()
    assert open_checkpoints() == {training}
    c.report_state(training, {"state":"needs_relaunch", "exited":True})
    assert open_checkpoints() == set()


def test_a_late_launcher_attachment_respects_the_training_process():
    c = mk()
    jid = job(c, None, age=30, step=75, reported=1, managed_command=1, pid=os.getpid(), pid_self=1)
    c.progress(jid, {"wrapper": True, "pid": 123, "self_pid": True, "self_pgid": True})
    assert c.job(jid)["pid"] == os.getpid() and c.job(jid)["step"] == 75


def test_abandoned_queue_entry_requires_a_verified_dead_launcher():
    c = mk()
    sid = session(c, "active", hb_ago=2)
    c._admit = lambda *args: (False, "waiting", False)
    launcher = spawn()
    args = {"waiter_pid": launcher.pid, "session_id": sid, "backend": "mac", "ram_gb": 1, "cpu_cores": 1}
    tracked = job(c, sid, age=30, checkpoint_dir=None, managed_command=1)
    legacy = job(c, sid, age=30, checkpoint_dir=None)
    working = job(c, sid, age=30, reported=1, managed_command=1, pid=os.getpid())
    leases = {j: c.request_lease(dict(args, job_id=j))["lease_id"] for j in (tracked, legacy, working)}
    assert len(c.queue()) == 3
    launcher.terminate()
    launcher.wait(timeout=3)
    c.schedule()
    assert c.job(tracked)["state"] == "finished" and c.job(tracked)["end_reason"] == "cancelled"
    assert {l["id"] for l in c.queue()} == {leases[legacy], leases[working]}
    assert c.session(sid)["status"] == "active"
    assert c.job(working)["state"] == "running"


def test_pausing_a_waiter_preserves_its_place_without_blocking_others():
    c = mk()
    sid = session(c, "active", hb_ago=1)
    c._admit = lambda *args: (False, "waiting", False)
    a, b = [job(c, sid, age=30, checkpoint_dir=None, managed_command=1) for _ in range(2)]
    for jid in (a, b):
        c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1})
    c.request_pause(a)
    c._admit = lambda *args: (True, "fits", False)
    c.schedule()
    assert [(l["job_id"], l["reason"]) for l in c.queue()] == [(a, "paused while waiting")]
    assert c.db.one("SELECT status FROM leases WHERE job_id=?", (b,))["status"] == "granted"
    c.request_resume(a)
    c.schedule()
    assert not c.queue() and c.db.one("SELECT status FROM leases WHERE job_id=?", (a,))["status"] == "granted"


def test_dead_waiter_during_user_pause_releases_only_the_empty_place():
    c = mk()
    sid = session(c, "active", hb_ago=1)
    c._admit = lambda *args: (False, "waiting", False)
    launcher = spawn()
    jid = job(c, sid, age=30, checkpoint_dir=None, managed_command=1)
    c.request_lease({"session_id": sid, "job_id": jid, "backend": "mac", "cpu_cores": 1, "ram_gb": 1,
                     "waiter_pid": launcher.pid})
    c.request_pause(jid)
    launcher.terminate()
    launcher.wait(timeout=3)
    c.schedule()
    j = c.job(jid)
    assert not c.queue() and j["exited"] and j["state"] == "paused" and j["reason"] == "user"


def test_granted_lease_can_be_reclaimed_only_before_the_launcher_claims_it():
    c = mk()
    sid = session(c, "active", hb_ago=1)
    c._admit = lambda *args: (True, "fits", False)
    launcher = spawn()
    opts = dict(session_id=sid, backend="mac", cpu_cores=1, ram_gb=1, waiter_pid=launcher.pid)
    jobs = [job(c, sid, age=60, managed_command=1, checkpoint_dir=None) for _ in range(3)]
    grants = [c.request_lease(dict(opts, job_id=jid, claim_required=(i != 2))) for i,jid in enumerate(jobs)]
    assert all(g["status"] == "granted" for g in grants)
    assert grants[0]["claim_required"] and "claim_required" not in grants[2]
    lid = grants[1]["lease_id"]
    good = dict(opts, job_id=jobs[1])
    for wrong in (dict(good, waiter_pid=os.getpid()), dict(good, session_id="unrelated"), dict(good, job_id=jobs[2])):
        try:
            c.claim_lease(lid, wrong)
            assert False, "wrong waiter was allowed to claim the grant"
        except ApiError as exc:
            assert exc.status == 409
    assert c.claim_lease(lid, good)["claimed"]
    stamp = c.db.one("SELECT claimed_at FROM leases WHERE id=?", (lid,))["claimed_at"]
    assert stamp and c.claim_lease(lid, good)["claimed"]
    assert c.db.one("SELECT claimed_at FROM leases WHERE id=?", (lid,))["claimed_at"] == stamp
    launcher.terminate()
    launcher.wait(timeout=3)
    c = Core(DB(c.db.path))
    c.schedule()
    assert [c.db.one("SELECT status FROM leases WHERE job_id=?", (jid,))["status"] for jid in jobs] == [
        "released", "granted", "granted"]
    assert c.job(jobs[0])["end_reason"] == "cancelled"
    assert all(c.job(jid)["state"] == "running" for jid in jobs[1:])
    assert c.session(sid)["status"] == "active"


def test_pause_between_grant_and_claim_stops_launch_without_losing_position():
    c = mk()
    sid = session(c, "active", hb_ago=1)
    c._admit = lambda *args: (True, "fits", False)
    jid = job(c, sid, age=10, managed_command=1, checkpoint_dir=None)
    opts = dict(session_id=sid, job_id=jid, backend="mac", cpu_cores=1, ram_gb=1,
                waiter_pid=os.getpid(), claim_required=True)
    grant = c.request_lease(opts)
    lid = grant["lease_id"]
    assert grant["status"] == "granted"
    stamp = c.db.one("SELECT created_at FROM leases WHERE id=?", (lid,))["created_at"]
    c.request_pause(jid)
    c.schedule()
    assert c.claim_lease(lid, opts)["status"] == "queued"
    assert c.queue()[0]["created_at"] == stamp
    c.request_resume(jid)
    c.schedule()
    assert c.claim_lease(lid, opts)["claimed"]
    assert not c.queue()


def test_restart_does_not_release_a_group_when_only_the_leader_is_gone():
    c = mk()
    sid = session(c, "active", hb_ago=2)
    group = spawn(new_group=True)
    jid = c.create_job({"backend":"mac", "session_id":sid, "label":"Late worker",
                        "pid":group.pid, "self_pid":True, "self_pgid":True})["job_id"]
    c.db.insert("leases", {"id":"l_work", "job_id":jid, "session_id":sid, "backend":"mac",
                           "status":"granted", "created_at":time.time()})
    group.terminate()
    group.wait(timeout=3)
    from unittest.mock import patch
    C = lifecycle._C()
    with patch.object(C, "group_members", return_value=[12345]):
        restored = Core(DB(c.db.path))
        restored.check_jobs()
        assert restored._authority(restored.job(jid))[0] is None
        assert restored.job(jid)["state"] == "running"
        assert restored.db.one("SELECT status FROM leases WHERE id='l_work'")["status"] == "granted"
    with patch.object(C, "group_members", return_value=[]):
        restored.check_jobs()
        assert restored.job(jid)["state"] == "needs_relaunch"
        assert restored.db.one("SELECT status FROM leases WHERE id='l_work'")["status"] == "released"


# ============================================================================ runner
def main():
    want = [a for a in sys.argv[1:] if not a.startswith("-")]
    tests = [(n, f) for n, f in sorted(globals().items(), key=lambda kv: kv[1].__code__.co_firstlineno
                                       if callable(kv[1]) and hasattr(kv[1], "__code__") else 0)
             if n.startswith("test_") and callable(f)]
    if want:
        tests = [(n, f) for n, f in tests if any(w in n for w in want)]
    failed = []
    for n, f in tests:
        try:
            f()
            print("PASS  %s" % n)
        except Exception as e:  # noqa
            failed.append(n)
            last = traceback.extract_tb(sys.exc_info()[2])[-1]
            print("FAIL  %s  [%s] %s (line %d)" % (n, type(e).__name__, str(e)[:300], last.lineno))
            if "-v" in sys.argv:
                traceback.print_exc()
    for p in _kids:
        if p.poll() is None:
            p.kill()
            p.wait()
    shutil.rmtree(TMP, ignore_errors=True)
    print("\n%d/%d passed%s" % (len(tests) - len(failed), len(tests), "" if not failed else "; FAILED: " + ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
