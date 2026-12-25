"""Orphan cleanup: a reversible archive for jobs that nobody runs or owns any more.

Agents come and go; the jobs they registered stay behind in needs_relaunch, paused or pausing (or even
"running", for a job that was registered and never reported) long after the agent, its process and its
session are gone. Hundreds of them crowd the active board. Core.archive_orphans takes such a job off the
board by setting jobs.archived_at (and the evidence in jobs.archive_reason). Nothing else on the row
changes: not its state, desired state, pause reason, resume command, checkpoint, metrics, events or flags
history. Nothing is signalled, released, relaunched or deleted. Core.restore_archived undoes it.

An archived job is out of everything that acts on jobs: Core.active_jobs (so the scheduler's relaunches,
the guard, the fan limit, the CPU cap, check_jobs/check_silent, sleep/wake, relay pushes), session-wide and
global Pause/Resume, the owed-Resume and heat-resume paths, the "no checkpoint" flag, and the outbox
(a relaunch command still waiting for its session is not delivered). Per-job actions on it are refused
with 409 until it is restored. A late report from the job itself (state or progress, direct or relayed)
or a lease request for it from its session is evidence that it is alive: it brings the job back at once
(revive), and the report is then handled as usual.

When is a job an orphan? All of the following, each one checked on real evidence (see orphan_verdict):
- the sweep may run at all: the Mac is awake and has been for ARCHIVE_SETTLE_S since the last wake and
  since the coordinator started (sessions have had time to send heartbeats, jobs to report, relay drains
  to run), and neither the swap/RAM guard nor the fan limit is acting;
- nothing is in flight for the job: no relaunch (state resuming, waiting for admission, an owed Resume, a
  queued Kaggle push), no granted or queued lease, nothing the coordinator holds (frozen, slowed, a stop
  under way, the guard's target), no process that stays after it said it exited (lingering), no held
  relaunch whose runtime is present and waiting for the user's word;
- Mac: no process group of the coordinator's still has a member (none unknown either); the pid on record,
  if any, is verifiably dead (by pid and creation time; a pid without a creation time counts only if no
  process has that pid at all; "unknown" never counts);
- cloud: the runtime is known to be gone (presumed_gone from check_silent's relay-drain evidence, or the
  job itself reported its runtime released), and, while the relay is still listened to for it, two complete
  drains since its last report found nothing (Core._drained_since);
- nobody has touched it for long: no report, change, checkpoint, pause or restore for ARCHIVE_IDLE_S (one
  day) when its owner is gone (no session, session ended, or stale for STALE_EXPIRE_S), counted from the
  owner's last sign too; ARCHIVE_IDLE_LIVE_OWNER_S (three days) when its session is still connected (a
  keepalive bridge keeps a session "active" long after the agent abandoned the job);
- it was not restored within RESTORE_GRACE_S.

Plain Mac commands with no steps or checkpoint context have shorter windows. An abandoned
registration that never reported a process can leave after 15 minutes without its owner or
one hour with an active owner. A reported command needs positive evidence of exit. The same
process, group, lease and control checks apply in all cases.
"""
import logging
import os

from . import oslayer

LOG = logging.getLogger("mlp")

ARCHIVE_IDLE_S = 24 * 3600              # idle this long with its owner gone: an orphan
ARCHIVE_IDLE_LIVE_OWNER_S = 72 * 3600   # ...with its session still connected (abandoned in a live session)
ARCHIVE_SETTLE_S = 3 * 60               # at least one heartbeat timeout and two relay cycles
ARCHIVE_EVERY_S = 60
REGISTRATION_IDLE_S = 15 * 60
COMMAND_IDLE_S = 3600
CONNECTED_COMMAND_IDLE_S = 6 * 3600
RESTORE_GRACE_S = 7 * 86400             # a restored (or revived) job is left alone this long
ARCHIVE_LISTEN_S = 7 * 86400            # an archived cloud job's relay lists may hold items this long (relay LIST_TTL)
ARCHIVE_MAX_PER_SWEEP = 1000
# Pauses the coordinator ends by itself (wake, end of a guard trip, quiet fans). A restored job paused for one
# of them comes back as the user's hold instead, so that nothing starts it but an explicit Resume.
AUTO_RESUME_REASONS = ("sleep", "guard", "heat", "quota")

# why a job was kept on the board (the keys of archive_orphans()["kept"])
KEPT_WORDS = {
    "relaunch_in_progress": "a relaunch is in progress or waiting for admission",
    "resume_owed": "a Resume is owed to it",
    "kaggle_push_pending": "a Kaggle push is queued for it",
    "coordinator_holds_it": "the coordinator is holding it (frozen, slowed, stopping or the guard's target)",
    "holds_lease": "it holds a granted or queued lease",
    "lingering": "its process stayed after it said it exited",
    "held_runtime_present": "it is held for your word and its runtime is there",
    "process_group_running": "a process of its group is running (or cannot be inspected)",
    "process_alive": "its process is alive",
    "process_unverifiable": "its pid is in use and cannot be verified as gone",
    "cloud_runtime_not_known_gone": "nothing proves that its cloud runtime is gone",
    "awaiting_relay_drains": "the relay has not been drained for it since its last report",
    "restored_recently": "it was restored recently",
    "recent_activity": "it was active recently",
}


def _C():
    from . import core      # (lazy: core imports this module)
    return core


def _ago(s):
    s = max(0, s)
    if s >= 2 * 86400:
        return "%d days" % (s // 86400)
    if s >= 3600:
        return "%d h" % (s // 3600)
    return "%d min" % (s // 60)


def sweep_blocked(core, t):
    """Why the sweep may not run now, or None."""
    if not core.mac_awake:
        return oslayer.words("the Mac is asleep")
    since = max(core.last_wake_at or 0, core.started_at or 0)
    settle = max(ARCHIVE_SETTLE_S, core.settings()["wake_grace_s"])
    if t - since < settle:
        return oslayer.words("the Mac woke up or the coordinator started less than %d min ago") % ((settle + 59) // 60)
    if core.guard.get("status") == "tripped":
        return "the swap/RAM guard is active"
    if core.heat.get("status") == "over":
        return "the fans are over your limit"
    return None


def _owner(j, ses, t):
    """-> (gone, words, last sign of the owner or None)."""
    C = _C()
    if not j.get("session_id"):
        return True, "it has no session", None
    if ses is None:
        return True, "its session no longer exists", None
    if ses["status"] == "ended":
        at = ses.get("ended_at") or ses.get("last_heartbeat")
        return True, "its session ended %s ago" % _ago(t - (at or 0)) if at else "its session ended", at
    hb = ses.get("last_heartbeat") or 0
    if ses["status"] == "stale":
        return t - hb >= C.STALE_EXPIRE_S, "its session has sent no heartbeat for %s" % _ago(t - hb), hb
    return False, "its session is still connected", None


def _last_activity(j):
    return max(j.get(k) or 0 for k in ("created_at", "updated_at", "last_progress_at", "running_since", "paused_at",
                                       "last_checkpoint_at", "restored_at", "linger_since", "waiting_since", "ended_at"))


def checkpoint_context(j):
    return j["backend"] != "mac" or any(j.get(k) for k in (
        "checkpoint_dir", "last_checkpoint_at", "step", "total_steps", "epoch", "fresh_pending", "older_pending"))


def idle_limit(j, ses, gone):
    if not checkpoint_context(j):
        connected = ses and ses["status"] == "active"
        if not j.get("reported") and not j.get("pid") and not j.get("launch_pgid"):
            return COMMAND_IDLE_S if connected else REGISTRATION_IDLE_S
        if j.get("exited") or j.get("pid"):
            return CONNECTED_COMMAND_IDLE_S if connected else COMMAND_IDLE_S
    return ARCHIVE_IDLE_S if gone else ARCHIVE_IDLE_LIVE_OWNER_S


def orphan_verdict(core, j, ses, leased, t):
    """-> (True, archive_reason) or (False, kept key). ses: the job's session row (or None); leased: job ids
    that hold a granted or queued lease. Cheap checks first; processes are looked at last."""
    C = _C()
    jid = j["id"]
    if j["state"] == "finished" or j.get("archived_at"):
        return False, "finished"
    # --- in flight
    # (relaunch_lease alone proves nothing: it stays on record after the relaunch it was for, pointing at a lease that
    # was released when the job stopped. A lease that is still granted or queued is caught by `leased` below.)
    if j["state"] == "resuming" or j.get("relaunch_wait") or jid in core._relaunch_why:
        return False, "relaunch_in_progress"
    if j.get("resume_owed"):
        return False, "resume_owed"
    if jid in core.pending_kaggle or (j["backend"] == "kaggle" and
                                      int(j.get("dispatched_gen") or 0) < int(j.get("launch_gen") or 0)):
        return False, "kaggle_push_pending"
    if jid in core._frozen or jid in core._throttled or jid in core._stops or jid == core._target:
        return False, "coordinator_holds_it"
    if jid in leased:
        return False, "holds_lease"
    if (j.get("fresh_pending") or j.get("older_pending")) and not (j["exited"] or j["released"]):
        return False, "held_runtime_present"
    # --- idle (cheap, before any process is looked at)
    if j.get("restored_at") and t - j["restored_at"] < RESTORE_GRACE_S:
        return False, "restored_recently"
    gone, owner_words, owner_last = _owner(j, ses, t)
    last = max(_last_activity(j), owner_last or 0)
    idle = t - last
    if idle < idle_limit(j, ses, gone):
        return False, "recent_activity"
    # --- evidence that nothing of it runs
    if j["backend"] == "mac":
        if j.get("linger_since") and j["pid"] and core._liveness(j) != "dead":
            return False, "lingering"
        # _group_state also reaps children and clears the database. A preview must be read-only.
        tracked = core.groups.get(jid) or {}
        for lpg in {tracked.get("pgid"), j.get("launch_pgid")} - {None, 0}:
            left = C.group_members(int(lpg))
            if left is None or left:
                # (a group number can be given out again: members that cannot be told apart from the job's own keep it)
                return False, "process_group_running"
        if j["pid"]:
            st = C.proc_state(j["pid"], j.get("pid_started"))
            if st == "unknown":
                return False, "process_unverifiable"
            if st == "alive":
                return False, "process_alive" if j.get("pid_started") is not None else "process_unverifiable"
            proc_words = "its process (pid %d) is gone" % int(j["pid"])
        else:
            proc_words = "it has no process on record" + (" and never reported" if not j.get("reported") else "")
    else:
        if not (j.get("presumed_gone") or (j["released"] and j["exited"])):
            return False, "cloud_runtime_not_known_gone"
        # still listened to at the relay (app.cloud_jobs_live): only with fresh proof that nothing is on its way
        listened = (not j["released"] or j["desired"] == "running"
                    or (j.get("presumed_gone") and (j["updated_at"] or 0) > t - 86400))
        if listened and not core._drained_since(j):
            return False, "awaiting_relay_drains"
        proc_words = ("its %s runtime went silent and is taken to be gone" if j.get("presumed_gone")
                      else "its %s runtime was released") % j["backend"].capitalize()
    reason = "orphaned after %s without activity. %s. %s." % (
        _ago(idle), owner_words.capitalize(), proc_words[0].upper() + proc_words[1:])
    return True, reason[:300]


def candidates(core, t, limit=ARCHIVE_MAX_PER_SWEEP):
    """-> ([(job row, reason)], {kept key: count})."""
    rows = core.db.q("SELECT * FROM jobs WHERE state != 'finished' AND archived_at IS NULL ORDER BY created_at")
    sessions = {s["id"]: s for s in core.db.q("SELECT * FROM sessions WHERE id IN "
                                                 "(SELECT DISTINCT session_id FROM jobs WHERE state != 'finished' "
                                                 "AND archived_at IS NULL)")}
    leased = {r["job_id"] for r in core.db.q("SELECT DISTINCT job_id FROM leases WHERE status IN ('granted','queued') "
                                              "AND COALESCE(job_id,'') != ''")}
    out, kept = [], {}
    for j in rows:
        try:
            ok, why = orphan_verdict(core, j, sessions.get(j["session_id"]), leased, t)
        except Exception:       # a job that cannot be judged stays
            LOG.exception("orphan check of %s", j["id"])
            ok, why = False, "process_unverifiable"
        if ok and len(out) < limit:
            out.append((j, why))
        elif not ok:
            kept[why] = kept.get(why, 0) + 1
    return out, kept


def _void_commands(core, j, t):
    """A relaunch (or guard stop) command still waiting in the outbox for this job is never delivered: a
    session that heartbeats later, or after a restore, must not start the job because of it."""
    if not j.get("session_id"):
        return
    for r in core.db.q("SELECT id, payload FROM outbox WHERE session_id=? AND kind='command' AND delivered_at IS NULL",
                       (j["session_id"],)):
        p = r["payload"]
        if isinstance(p, dict) and p.get("job_id") == j["id"] and p.get("kind") in ("relaunch", "stop_job"):
            core.db.x("UPDATE outbox SET delivered_at=? WHERE id=? AND delivered_at IS NULL", (t, r["id"]))


def archive_orphans(core, dry_run=False):
    C = _C()
    t = C.now()
    out = {"ok": True, "dry_run": bool(dry_run), "count": 0, "job_ids": [], "jobs": [], "kept": {}, "blocked": None}
    why = sweep_blocked(core, t)
    if why:
        out["blocked"] = why
        return out
    found, kept = candidates(core, t)
    out["kept"] = kept
    if dry_run:
        out["job_ids"] = [j["id"] for j, _ in found]
    else:
        with core.db.write_tx():
            for j, reason in found:
                # compare-and-set: anything that happened to the job since it was judged keeps it on the board
                core.db.x("UPDATE jobs SET archived_at=?, archive_reason=? WHERE id=? AND archived_at IS NULL AND state=? "
                          "AND COALESCE(updated_at,0)=? AND COALESCE(last_progress_at,0)=? AND COALESCE(relaunch_wait,0)=0 "
                          "AND COALESCE(resume_owed,0)=0 AND NOT EXISTS (SELECT 1 FROM leases WHERE job_id=jobs.id AND "
                          "status IN ('granted','queued'))",
                          (t, reason, j["id"], j["state"], j["updated_at"] or 0, j["last_progress_at"] or 0))
                if not core.db.one("SELECT changes() AS n")["n"]:
                    kept["recent_activity"] = kept.get("recent_activity", 0) + 1
                    continue
                core.resolve_flags(job_id=j["id"])      # (resolved, not deleted: the flag history stays)
                _void_commands(core, j, t)
                out["job_ids"].append(j["id"])
        for jid in out["job_ids"]:
            core._relaunch_why.pop(jid, None)
            core.pending_kaggle.discard(jid)
            core._doc_step.pop(jid, None)
    reasons = {j["id"]: (j, r) for j, r in found}
    out["jobs"] = [{"job_id": jid, "label": reasons[jid][0]["label"], "state": reasons[jid][0]["state"],
                    "backend": reasons[jid][0]["backend"], "reason": reasons[jid][1]} for jid in out["job_ids"]]
    out["count"] = len(out["job_ids"])
    if out["count"] and not dry_run:
        # one line per sweep, not one per job (a first sweep can archive hundreds, and would push every other line
        # out of the dashboard's event list); each job's own evidence is in its archive_reason
        n, shown = out["count"], len(core._publishable(out["job_ids"]))
        def words(count):
            return "Archived %d abandoned %s. All can be restored from History." % (
                count, "job" if count == 1 else "jobs")
        if shown:
            core.event(words(shown), source="claude")
        if shown != n:
            core.event(words(n) + " (%d private)" % (n - shown), source="claude", private=True)
        LOG.info("archived %d orphaned job(s)", n)
        core.changed()
    return out


def retire_dead_waiter(core, lease):
    """A verified mlp run process died before it could take up its lease.

    This can happen even in a session kept alive by a second launcher. A grant
    is protected unless a launcher explicitly agreed to confirm before spawning,
    and the confirmation never arrived. Any sign of a worker protects the lease.
    """
    pid, started = lease.get("waiter_pid"), lease.get("waiter_started")
    if lease["status"] != "queued" and not (lease["status"] == "granted" and
                                            lease.get("claim_required") and lease.get("claimed_at") is None):
        return False
    if not pid or started is None or lease["backend"] != "mac":
        return False
    C = _C()
    if C.proc_state(pid, started) != "dead":
        return False
    j = core.job(lease["job_id"], must=False)
    if not j or not j.get("managed_command"):
        return False
    paused = j["desired"] == "paused" and j["state"] == "paused"
    if not paused and (j["state"] != "running" or j["desired"] != "running"):
        return False
    if any(j.get(k) for k in ("reported", "pid", "launch_pgid", "archived_at", "relaunch_wait",
                              "relaunch_lease", "relaunches", "resume_owed", "exited", "cancel_requested")):
        return False
    if j["id"] in core.groups or j["id"] in core._stops or j["id"] == core._target:
        return False
    reason = ("The launcher exited while waiting for resources." if lease["status"] == "queued"
              else "The launcher exited before confirming its grant.")
    t = C.now()
    with core.db.write_tx():
        core.db.x("UPDATE leases SET status='released',released_at=?,reason=? WHERE id=? AND "
                  "(status='queued' OR (status='granted' AND claim_required=1 AND claimed_at IS NULL)) "
                  "AND NOT EXISTS (SELECT 1 FROM leases x WHERE x.job_id=? AND x.id!=? "
                  "AND x.status IN ('granted','queued'))",
                  (t, reason, lease["id"], j["id"], lease["id"]))
        if not core.db.one("SELECT changes() AS n")["n"]:
            return False
        core._lease_local.pop(lease["id"], None)
        core.outbox(lease["session_id"], "lease_change", {"lease_id": lease["id"], "status": "released",
                                                         "reason": reason, "at": t})
        if paused:
            core._job_update(j, {"exited": 1}, "'%s' remains paused. %s" % (j["label"], reason),
                             private=bool(lease["private"]))
        else:
            core._job_update(j, {"state": "finished", "end_reason": "cancelled", "exited": 1},
                             "Cancelled '%s'. %s" % (j["label"], reason), private=bool(lease["private"]))
    return True


def archive_tick(core):
    """From Core.reap: the automatic sweep, at most every ARCHIVE_EVERY_S (MLP_NO_AUTO_ARCHIVE=1, or
    core.auto_archive = False, switches it off; explicit calls of archive_orphans still work)."""
    C = _C()
    if not getattr(core, "auto_archive", True) or os.environ.get("MLP_NO_AUTO_ARCHIVE") == "1":
        return None
    t = C.now()
    if t - getattr(core, "_archive_at", 0) < ARCHIVE_EVERY_S or sweep_blocked(core, t):
        return None
    core._archive_at = t
    try:
        return archive_orphans(core)
    except Exception:
        LOG.exception("orphan archive")
        return None


def _public_job(j):
    keys = ("id", "label", "backend", "state", "desired", "reason", "session_id", "tab_id", "archived_at",
            "archive_reason", "restored_at", "explanation", "step", "total_steps")
    return {k: j.get(k) for k in keys}


def restore_archived(core, jid, actor="user"):
    """Put an archived job back on the board exactly as it was. Nothing is started, resumed, signalled or sent:
    a job that was paused stays paused, and one paused for a reason the coordinator would end by itself (sleep,
    the guard, the fan limit, quota) comes back as the user's hold, so that only an explicit Resume starts it.
    A job in needs_relaunch stays there until Resume. restored_at starts a grace period of RESTORE_GRACE_S
    during which the sweep leaves it alone."""
    C = _C()
    j = core.job(jid)
    if not j.get("archived_at"):
        return {"ok": True, "job_id": jid, "restored": False, "archived": False, "job": _public_job(j)}
    t = C.now()
    f = {"archived_at": None, "archive_reason": None, "restored_at": t, "relaunch_wait": 0, "relaunch_lease": None,
         "resume_owed": 0}
    held = None
    if j["state"] in ("running", "pausing"):
        # An archived registration has no running process to resume in place.
        paused = j["desired"] == "paused" or j["state"] == "pausing"
        f.update(state="paused" if paused else "needs_relaunch", exited=1, running_since=None,
                 desired="paused" if paused else "running", relaunch_confirm=0)
        if paused:
            f.update(reason="user", paused_at=j.get("paused_at") or t)
        if not j.get("pid") and not j.get("released"):
            f["presumed_gone"] = 1
    if j["state"] != "finished" and j["reason"] in AUTO_RESUME_REASONS:
        held = j["reason"]
        f["reason"] = "user"
        if j["state"] in ("paused", "pausing"):
            f["desired"] = "paused"
    sets = ",".join("%s=?" % k for k in f)
    with core.db.write_tx():
        core.db.x("UPDATE jobs SET %s WHERE id=? AND archived_at=?" % sets, list(f.values()) + [jid, j["archived_at"]])
        done = core.db.one("SELECT changes() AS n")["n"]
    nj = core.job(jid)
    if not done:        # restored (or revived) by someone else meanwhile
        return {"ok": True, "job_id": jid, "restored": False, "archived": bool(nj.get("archived_at")), "job": _public_job(nj)}
    if nj["backend"] != "mac":
        core.relay_dirty.add(jid)       # (its control doc says the same as before; pushed again so the relay has it)
    state = {"paused": "paused", "pausing": "paused", "needs_relaunch": "waiting for Resume to relaunch it"}.get(
        nj["state"], nj["state"])
    core.event("'%s' restored from the archive%s. It is %s%s. Nothing was started" % (
        nj["label"], "" if actor == "user" else " (%s)" % actor, state,
        " and now held by you (it had been paused for %s)" % core.reason_words(held) if held else ""),
        source="user" if actor == "user" else "claude", session_id=nj["session_id"], tab_id=nj["tab_id"], job_id=jid)
    core.changed()
    return {"ok": True, "job_id": jid, "restored": True, "archived": False, "held": bool(held) or nj["desired"] == "paused",
            "grace_until": t + RESTORE_GRACE_S, "job": _public_job(nj)}


def revive(core, j, why):
    """A sign of life from an archived job (its own report, or its session asking for a lease for it): it is
    back on the board at once, as it was, and what brought it back is then handled as usual."""
    if not j or not j.get("archived_at"):
        return j
    C = _C()
    t = C.now()
    core.db.x("UPDATE jobs SET archived_at=NULL, archive_reason=NULL, restored_at=? WHERE id=? AND archived_at IS NOT NULL",
              (t, j["id"]))
    core.event("'%s' %s, so it is back from the archive" % (j["label"], why), level="warn",
               session_id=j["session_id"], tab_id=j["tab_id"], job_id=j["id"])
    core.changed()
    return core.job(j["id"])


def listen_jobs(core):
    """Archived cloud jobs whose relay lists may still hold items (archived within ARCHIVE_LISTEN_S): for the
    relay drain (app.cloud_jobs_live), so that a late report revives the job instead of expiring unread."""
    C = _C()
    return core.db.q("SELECT * FROM jobs WHERE archived_at IS NOT NULL AND archived_at > ? AND state != 'finished' "
                     "AND backend IN ('colab','kaggle') ORDER BY created_at", (C.now() - ARCHIVE_LISTEN_S,))
